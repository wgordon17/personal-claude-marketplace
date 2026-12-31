"""Tests for safe-scratch, registry, policy, dynamic launchers, and dir_fd deletion."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import safe_clean  # noqa: E402
import safe_scratch  # noqa: E402
from safe_clean_lib.fs_safety import (  # noqa: E402
    DELETING_DIR_NAME,
    CrossDeviceError,
    OpenFdError,
    SafetyError,
    create_scratch_dir,
    safe_remove_scratch_dir,
    snapshot_open_paths,
    sweep_orphaned_deleting,
)
from safe_clean_lib.launcher import (  # noqa: E402
    PLUGIN_KEY,
    LauncherError,
    install_launchers,
    resolve_plugin_root,
)
from safe_clean_lib.policy import (  # noqa: E402
    PolicyError,
    default_config_dir,
    init_policy,
    load_policy,
)
from safe_clean_lib.registry import (  # noqa: E402
    DB_FILENAME,
    LEASE_FILENAME,
    CapabilityError,
    LeaseHeldError,
    RegistryError,
    ValidationError,
    acquire_lease,
    connect_registry,
    consume_capability,
    default_state_dir,
    get_entry,
    list_gc_candidates,
    mark_session_ended,
    mint_capability,
    register_entry,
    upsert_session,
    validate_entry_id,
    validate_label,
    validate_session_id,
    validate_thread_id,
)


def _make_dirs(tmp_path: Path) -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    scratch_root = tmp_path / "scratch"
    return state_dir, scratch_root


def _parse_create_output(stdout: str) -> tuple[str, Path]:
    entry_id = ""
    path_str = ""
    for line in stdout.splitlines():
        if line.startswith("id: "):
            entry_id = line[4:].strip()
        elif line.startswith("path: "):
            path_str = line[6:].strip()
    assert entry_id.startswith("sc-"), f"Unexpected create output: {stdout!r}"
    assert path_str, f"Missing path in create output: {stdout!r}"
    return entry_id, Path(path_str)


class TestScratchLifecycle:
    def test_create_path_list_remove_and_subagent_distinct_ids(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)

        assert (
            safe_scratch.main(
                ["create", "build-one", "--session-id", "sess_alpha", "--thread-id", "thr-1"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        id1, path1 = _parse_create_output(capsys.readouterr().out)
        (path1 / "artifact.txt").write_text("hello", encoding="utf-8")

        # Subagent in the same session creates a second distinct entry.
        assert (
            safe_scratch.main(
                ["create", "subagent-two", "--session-id", "sess_alpha"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        id2, path2 = _parse_create_output(capsys.readouterr().out)
        assert id1 != id2
        (path2 / "keep.txt").write_text("keep", encoding="utf-8")

        # `path` returns canonical path for owner, refuses other sessions without leaking path.
        assert (
            safe_scratch.main(
                ["path", id1, "--session-id", "sess_alpha"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        assert capsys.readouterr().out.strip() == str(path1)

        assert (
            safe_scratch.main(
                ["path", id1, "--session-id", "sess_fork"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 1
        )
        fork_captured = capsys.readouterr()
        assert str(path1) not in fork_captured.out
        assert str(path1) not in fork_captured.err

        # `list` shows both active entries.
        assert (
            safe_scratch.main(
                ["list", "--session-id", "sess_alpha"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        listed = capsys.readouterr().out
        assert id1 in listed and id2 in listed

        # Mint capability token for id1 and remove only id1.
        conn = connect_registry(state_dir, create=False)
        try:
            tok = mint_capability(conn, op="remove", target_id=id1, session_id="sess_alpha")
        finally:
            conn.close()

        assert (
            safe_scratch.main(
                ["remove", id1, "--cap-token", tok],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            == 0
        )
        capsys.readouterr()
        assert not path1.exists()
        assert (path2 / "keep.txt").read_text(encoding="utf-8") == "keep"

        # Default list omits removed; --include-removed includes it.
        assert (
            safe_scratch.main(
                ["list", "--session-id", "sess_alpha"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        out_default = capsys.readouterr().out
        assert id1 not in out_default and id2 in out_default

        assert (
            safe_scratch.main(
                ["list", "--session-id", "sess_alpha", "--include-removed"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        out_all = capsys.readouterr().out
        assert id1 in out_all and id2 in out_all

    def test_clear_and_resume_retains_ownership_while_fork_is_denied(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)

        assert (
            safe_scratch.main(
                ["create", "resume-test", "--session-id", "sess_main"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)

        # Simulate SessionEnd (/clear or exit): active -> session_ended, sessions.ended_at set.
        conn = connect_registry(state_dir, create=False)
        try:
            changed = mark_session_ended(conn, "sess_main")
            assert changed == 1
            sess_row = conn.execute(
                "SELECT ended_at FROM sessions WHERE session_id = ?", ("sess_main",)
            ).fetchone()
            assert sess_row is not None and sess_row["ended_at"] is not None

            # Forked session with a different session_id cannot remove it.
            fork_tok = mint_capability(
                conn, op="remove", target_id=entry_id, session_id="sess_fork"
            )
        finally:
            conn.close()

        assert (
            safe_scratch.main(
                ["remove", entry_id, "--cap-token", fork_tok],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            == 1
        )
        assert entry_path.exists()

        # Resumed session with the SAME session_id clears ended_at on upsert and CAN remove it.
        conn = connect_registry(state_dir, create=False)
        try:
            upsert_session(conn, "sess_main")
            sess_row = conn.execute(
                "SELECT ended_at FROM sessions WHERE session_id = ?", ("sess_main",)
            ).fetchone()
            assert sess_row is not None and sess_row["ended_at"] is None
            resume_tok = mint_capability(
                conn, op="remove", target_id=entry_id, session_id="sess_main"
            )
        finally:
            conn.close()

        assert (
            safe_scratch.main(
                ["remove", entry_id, "--cap-token", resume_tok],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            == 0
        )
        assert not entry_path.exists()

    def test_resume_reactivates_unexpired_entries_and_gc_spares_active_session(
        self, tmp_path: Path
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        live_id, expired_id = "sc-00000000000a", "sc-00000000000b"

        conn = connect_registry(state_dir, create=True)
        try:
            for entry_id, ttl_hours in ((live_id, 48.0), (expired_id, 1.0)):
                register_entry(
                    conn,
                    entry_id=entry_id,
                    session_id="sess_resume",
                    thread_id=None,
                    label="resume",
                    canonical_path=scratch_root / "sess_resume" / entry_id,
                    ttl_hours=ttl_hours,
                    now=t0,
                )
            mark_session_ended(conn, "sess_resume", now=t0)
            assert {c.id for c in list_gc_candidates(conn, now=t1)} == {live_id, expired_id}

            upsert_session(conn, "sess_resume", now=t1)
            live, expired = get_entry(conn, live_id), get_entry(conn, expired_id)
            assert live is not None and live.state == "active"
            assert expired is not None and expired.state == "session_ended"
            assert list_gc_candidates(conn, now=t1) == []
            # Even past its TTL, an entry is never collected while its session is active.
            assert list_gc_candidates(conn, now=t0 + timedelta(hours=49)) == []
            mark_session_ended(conn, "sess_resume", now=t1)
            assert {c.id for c in list_gc_candidates(conn, now=t1)} == {live_id, expired_id}
        finally:
            conn.close()

    @pytest.mark.parametrize("resume_on_call", [1, 2])
    def test_gc_apply_spares_entry_resumed_during_open_file_snapshot(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], resume_on_call: int
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "race", "--session-id", "sess_race"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        (entry_path / "work.txt").write_text("keep", encoding="utf-8")
        conn = connect_registry(state_dir, create=False)
        calls = 0

        def resume_during_snapshot() -> set[str]:
            nonlocal calls
            calls += 1
            if calls == resume_on_call:
                upsert_session(conn, "sess_race", now=t1)
            return set()

        try:
            mark_session_ended(conn, "sess_race", now=t0)
            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=resume_during_snapshot,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert rc == 0
        assert f"skip {entry_id}: " in capsys.readouterr().out
        assert (entry_path / "work.txt").read_text(encoding="utf-8") == "keep"
        assert entry is not None and entry.state == "active"

    def test_gc_spares_stale_session_ended_row_of_active_session(self, tmp_path: Path) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        entry_id = "sc-00000000000c"

        conn = connect_registry(state_dir, create=True)
        try:
            register_entry(
                conn,
                entry_id=entry_id,
                session_id="sess_stale",
                thread_id=None,
                label="stale",
                canonical_path=scratch_root / "sess_stale" / entry_id,
                now=t0,
            )
            # Row left behind by a resume that cleared only sessions.ended_at.
            conn.execute("UPDATE scratch_entries SET state = 'session_ended'")
            conn.commit()

            assert list_gc_candidates(conn, now=t0 + timedelta(hours=2)) == []
            assert list_gc_candidates(conn, now=t0 + timedelta(hours=49)) == []
        finally:
            conn.close()

    def test_gc_orphan_sweep_spares_rollback_failed_active_entry(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If a resumed session recreates the dir during staging, orphan sweep keeps originals."""
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "recreated", "--session-id", "sess_recreate"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        (entry_path / "original.txt").write_text("precious", encoding="utf-8")
        conn = connect_registry(state_dir, create=False)
        calls = 0

        def resume_and_recreate_during_staging() -> set[str]:
            nonlocal calls
            calls += 1
            if calls == 2:
                # Session resumes and recreates the entry dir while original is in .deleting/.
                upsert_session(conn, "sess_recreate", now=t1)
                entry_path.mkdir(parents=True, exist_ok=True)
                (entry_path / "new.txt").write_text("new", encoding="utf-8")
            return set()

        try:
            mark_session_ended(conn, "sess_recreate", now=t0)
            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=resume_and_recreate_during_staging,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert rc == 1
        assert entry is not None and entry.state == "active"
        out = capsys.readouterr()
        assert "entry is still active in scratch.db" in out.out
        # Original staged files must NOT have been deleted by orphan sweep.
        staged_dirs = list((scratch_root / ".deleting").glob(f"{entry_id}-*"))
        assert len(staged_dirs) == 1
        assert (staged_dirs[0] / "original.txt").read_text(encoding="utf-8") == "precious"

    def test_gc_does_not_mark_removed_when_dir_staged_in_deleting(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Concurrent GC seeing a staged-away dir must not mark the entry removed."""
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "staged", "--session-id", "sess_staged"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        # Simulate another GC holding the lease while entry_path is staged in `.deleting/`.
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        staged = deleting_dir / f"{entry_id}-{'a' * 16}"
        entry_path.rename(staged)
        import fcntl

        lease_path = staged / ".lease.lock"
        lease_fd = os.open(os.fspath(lease_path), os.O_RDWR)
        fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_staged", now=t0)
            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
            os.close(lease_fd)
        assert rc == 0
        assert entry is not None and entry.state == "session_ended"

    def test_gc_absent_dir_skips_when_session_resumed_before_claim(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If a session resumes before claim_gc_entry on an absent dir, GC skips it."""
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "absent-race", "--session-id", "sess_absent_race"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        # Remove the entry directory on disk (without staging it in `.deleting/`).
        for child in entry_path.iterdir():
            child.unlink()
        entry_path.rmdir()

        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_absent_race", now=t0)

            def _resume_during_open_paths() -> set[str]:
                upsert_session(conn, "sess_absent_race", now=t1)
                return set()

            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=_resume_during_open_paths,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        out = capsys.readouterr().out
        assert rc == 0
        assert f"skip {entry_id}:" in out
        assert entry is not None and entry.state == "active"

    def test_gc_orphan_sweep_spares_entry_resumed_mid_sweep(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If a session resumes after candidate loop during orphan sweep, orphan is spared."""
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "orphan-race", "--session-id", "sess_orphan_race"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        (entry_path / "data.txt").write_text("precious", encoding="utf-8")
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        staged = deleting_dir / f"{entry_id}-{'c' * 16}"
        entry_path.rename(staged)

        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_orphan_race", now=t0)
            calls = 0

            def _resume_during_orphan_lsof() -> set[str]:
                nonlocal calls
                calls += 1
                # Call 1 is candidate loop open_paths; call 2 is inside _sweep_single_orphan.
                if calls >= 2:
                    upsert_session(conn, "sess_orphan_race", now=t1)
                return set()

            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=_resume_during_orphan_lsof,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        out = capsys.readouterr().out
        assert rc == 0
        assert "entry is still active in scratch.db" in out
        assert (staged / "data.txt").read_text(encoding="utf-8") == "precious"
        assert entry is not None and entry.state == "active"

    def test_orphan_sweep_fails_closed_when_is_entry_active_raises(self, tmp_path: Path) -> None:
        _, scratch_root = _make_dirs(tmp_path)
        entry_id = "sc-112233445566"
        scratch_root.mkdir(mode=0o700, exist_ok=True)
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        staged = deleting_dir / f"{entry_id}-{'d' * 16}"
        staged.mkdir(mode=0o700)
        (staged / ".lease.lock").write_text("", encoding="utf-8")
        (staged / "keep.txt").write_text("safe", encoding="utf-8")

        def _boom(_eid: str) -> bool:
            raise sqlite3.OperationalError("database is locked")

        results = sweep_orphaned_deleting(
            scratch_root,
            dry_run=False,
            open_paths_fn=set,
            is_entry_active=_boom,
        )
        assert len(results) == 1
        assert results[0]["status"] == "skipped"
        assert "cannot verify scratch.db state" in str(results[0]["reason"])
        assert (staged / "keep.txt").read_text(encoding="utf-8") == "safe"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores chmod 0o000")
    def test_gc_fails_closed_when_deleting_dir_unreadable(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "unreadable-del", "--session-id", "sess_unreadable_del"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        for child in entry_path.iterdir():
            child.unlink()
        entry_path.rmdir()
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)

        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_unreadable_del", now=t0)
            deleting_dir.chmod(0o000)
            try:
                rc = safe_scratch.main(
                    ["gc", "--apply", "--human"],
                    state_dir=state_dir,
                    scratch_root=scratch_root,
                    stdin_isatty=lambda: True,
                    open_paths_fn=set,
                    now=t1,
                )
            finally:
                deleting_dir.chmod(0o700)
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        out = capsys.readouterr().out
        assert rc == 1
        assert f"skip {entry_id}:" in out
        assert entry is not None and entry.state == "session_ended"

    def test_gc_does_not_mark_removed_when_dir_rolled_back_during_deleting_scan(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=2)
        assert (
            safe_scratch.main(
                ["create", "rollback-race", "--session-id", "sess_rb_race"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        (entry_path / "keep.txt").write_text("rolled-back", encoding="utf-8")
        # Stage dir away so `not entry_path.exists()` is True, then restore during scan.
        tmp_staged = tmp_path / "staged-away"
        entry_path.rename(tmp_staged)

        def _restore_during_scan(_root: Path) -> set[str]:
            tmp_staged.rename(entry_path)
            return set()

        monkeypatch.setattr(safe_scratch, "_staged_entry_ids_in_deleting", _restore_during_scan)
        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_rb_race", now=t0)
            rc = safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
                now=t1,
            )
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert rc == 0
        assert entry is not None and entry.state == "session_ended"
        assert (entry_path / "keep.txt").read_text(encoding="utf-8") == "rolled-back"

    def test_claim_orphan_entry_atomically_prevents_post_claim_reactivation(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from safe_clean_lib.registry import claim_orphan_entry

        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(hours=1)
        assert (
            safe_scratch.main(
                ["create", "atomic-orphan", "--session-id", "sess_atomic_orph"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        conn = connect_registry(state_dir, create=False)
        try:
            # Active entry cannot be claimed.
            assert claim_orphan_entry(conn, entry_id) is False
            # Ended session entry whose canonical path still exists on disk cannot be claimed.
            mark_session_ended(conn, "sess_atomic_orph", now=t0)
            assert claim_orphan_entry(conn, entry_id) is False
            # Once canonical path is absent (staged in .deleting/), orphan is atomically claimed.
            for child in entry_path.iterdir():
                child.unlink()
            entry_path.rmdir()
            assert claim_orphan_entry(conn, entry_id) is True
            # Subsequent resume cannot reactivate a claimed (removed) entry.
            upsert_session(conn, "sess_atomic_orph", now=t1)
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert entry is not None and entry.state == "removed"

    def test_human_scratch_is_never_auto_deleted_by_gc(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        t_expired = t0 + timedelta(hours=49)
        assert (
            safe_scratch.main(
                ["create", "human-tmp", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                now=t0,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        (entry_path / "notes.txt").write_text("keep", encoding="utf-8")
        rc = safe_scratch.main(
            ["gc", "--dry-run"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            open_paths_fn=set,
            now=t_expired,
        )
        assert rc == 0
        assert f"would_remove {entry_id}" not in capsys.readouterr().out

        rc_apply = safe_scratch.main(
            ["gc", "--apply", "--human"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
            now=t_expired,
        )
        assert rc_apply == 0
        assert (entry_path / "notes.txt").read_text(encoding="utf-8") == "keep"
        conn = connect_registry(state_dir, create=False)
        try:
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert entry is not None and entry.state == "active"

    def test_sweep_orphaned_deleting_respects_claim_orphan_false_and_error(
        self, tmp_path: Path
    ) -> None:
        _, scratch_root = _make_dirs(tmp_path)
        scratch_root.mkdir(mode=0o700, exist_ok=True)
        deleting_dir = scratch_root / ".deleting"
        deleting_dir.mkdir(mode=0o700, exist_ok=True)
        staged = deleting_dir / f"sc-abcdef123456-{'1' * 16}"
        staged.mkdir(mode=0o700)
        (staged / ".lease.lock").write_text("", encoding="utf-8")
        (staged / "keep.txt").write_text("safe", encoding="utf-8")

        res_false = sweep_orphaned_deleting(
            scratch_root, dry_run=False, open_paths_fn=set, claim_orphan=lambda _eid: False
        )
        assert res_false[0]["status"] == "skipped"
        assert (staged / "keep.txt").exists()

        def _boom(_eid: str) -> bool:
            raise sqlite3.OperationalError("busy")

        res_err = sweep_orphaned_deleting(
            scratch_root, dry_run=False, open_paths_fn=set, claim_orphan=_boom
        )
        assert res_err[0]["status"] == "skipped"
        assert "cannot verify scratch.db state" in str(res_err[0]["reason"])
        assert (staged / "keep.txt").exists()

    def test_gc_spares_scratch_modified_after_session_ended(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        assert (
            safe_scratch.main(
                ["create", "two-terms", "--session-id", "sess_two_terms"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_two_terms")
        finally:
            conn.close()
        # Second terminal writes a file after first terminal ended the session.
        f = entry_path / "live.txt"
        f.write_text("still-working", encoding="utf-8")
        future_epoch = time.time() + 10.0
        os.utime(f, (future_epoch, future_epoch))

        rc = safe_scratch.main(
            ["gc", "--apply", "--human"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
        )
        assert rc == 1
        assert f.read_text(encoding="utf-8") == "still-working"

    def test_gc_same_run_orphan_sweep_spares_failed_rollback_original(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If mtime check fails and rollback fails due to recreated dir, same GC spares staged."""
        state_dir, scratch_root = _make_dirs(tmp_path)
        assert (
            safe_scratch.main(
                ["create", "rb-fail", "--session-id", "sess_rb_fail"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)
        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_rb_fail")
        finally:
            conn.close()
        orig = entry_path / "orig.txt"
        orig.write_text("original-work", encoding="utf-8")
        future_epoch = time.time() + 10.0
        os.utime(orig, (future_epoch, future_epoch))

        calls = 0

        def _recreate_during_staging() -> set[str]:
            nonlocal calls
            calls += 1
            # Call 2 is post-rename lsof inside safe_remove_scratch_dir; recreate canonical dir.
            if calls == 2 and not entry_path.exists():
                entry_path.mkdir(mode=0o700)
                (entry_path / "new.txt").write_text("replacement", encoding="utf-8")
            return set()

        rc = safe_scratch.main(
            ["gc", "--apply", "--human"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            stdin_isatty=lambda: True,
            open_paths_fn=_recreate_during_staging,
        )
        assert rc == 1
        staged_dirs = list((scratch_root / ".deleting").glob(f"{entry_id}-*"))
        assert len(staged_dirs) == 1
        assert (staged_dirs[0] / "orig.txt").read_text(encoding="utf-8") == "original-work"
        assert (entry_path / "new.txt").read_text(encoding="utf-8") == "replacement"
        conn = connect_registry(state_dir, create=False)
        try:
            entry = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert entry is not None and entry.state == "session_ended"

        # Even after the temporary replacement canonical dir is removed, a follow-up GC run
        # still spares the stranded `.deleting/` orphan because its mtime is after `ended_at`.
        (entry_path / "new.txt").unlink()
        entry_path.rmdir()
        capsys.readouterr()
        rc2 = safe_scratch.main(
            ["gc", "--apply", "--human"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            stdin_isatty=lambda: True,
            open_paths_fn=set,
        )
        out2 = capsys.readouterr().out
        assert rc2 == 0
        assert "orphan modified after session ended" in out2
        assert (staged_dirs[0] / "orig.txt").read_text(encoding="utf-8") == "original-work"
        conn = connect_registry(state_dir, create=False)
        try:
            entry2 = get_entry(conn, entry_id)
        finally:
            conn.close()
        assert entry2 is not None and entry2.state == "session_ended"

    def test_keyboard_interrupt_during_staging_rolls_back_scratch_dir(self, tmp_path: Path) -> None:
        from safe_clean_lib.fs_safety import safe_remove_scratch_dir

        _, scratch_root = _make_dirs(tmp_path)
        entry_path = create_scratch_dir(scratch_root, "sess_kb", "sc-1234567890ab")
        (entry_path / "keep.txt").write_text("safe", encoding="utf-8")
        calls = 0

        def _interrupt_on_second() -> set[str]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt()
            return set()

        with pytest.raises(KeyboardInterrupt):
            safe_remove_scratch_dir(
                scratch_root, "sess_kb", "sc-1234567890ab", open_paths_fn=_interrupt_on_second
            )
        assert (entry_path / "keep.txt").read_text(encoding="utf-8") == "safe"

    def test_clean_removes_all_non_removed_entries_for_session(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)

        ids: list[tuple[str, Path]] = []
        for label in ("one", "two"):
            assert (
                safe_scratch.main(
                    ["create", label, "--session-id", "sess_clean"],
                    state_dir=state_dir,
                    scratch_root=scratch_root,
                )
                == 0
            )
            ids.append(_parse_create_output(capsys.readouterr().out))

        # Another session's entry must remain untouched.
        assert (
            safe_scratch.main(
                ["create", "other", "--session-id", "sess_other"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        _, other_path = _parse_create_output(capsys.readouterr().out)

        conn = connect_registry(state_dir, create=False)
        try:
            tok = mint_capability(conn, op="clean", target_id="*", session_id="sess_clean")
        finally:
            conn.close()

        assert (
            safe_scratch.main(
                ["clean", "--cap-token", tok],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            == 0
        )
        for _, p in ids:
            assert not p.exists()
        assert other_path.exists()

    def test_gc_refuses_non_tty_and_future_created_at_and_cleans_expired(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        base_now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

        # Create an expired entry (created 72h ago, ttl 24h).
        assert (
            safe_scratch.main(
                ["create", "old", "--session-id", "sess_gc", "--ttl-hours", "24"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=base_now - timedelta(hours=72),
            )
            == 0
        )
        old_id, old_path = _parse_create_output(capsys.readouterr().out)

        # Create an entry with a future created_at (clock skew) — must fail closed.
        assert (
            safe_scratch.main(
                ["create", "future", "--session-id", "sess_gc", "--ttl-hours", "1"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                now=base_now + timedelta(hours=5),
            )
            == 0
        )
        future_id, future_path = _parse_create_output(capsys.readouterr().out)

        conn = connect_registry(state_dir, create=False)
        try:
            mark_session_ended(conn, "sess_gc", now=base_now)
        finally:
            conn.close()

        # --apply without --human or without TTY must refuse and delete nothing.
        assert (
            safe_scratch.main(
                ["gc", "--apply"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
                now=base_now,
            )
            == 1
        )
        assert (
            safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: False,
                open_paths_fn=set,
                now=base_now,
            )
            == 1
        )
        assert old_path.exists()
        assert future_path.exists()

        # --dry-run reports old_id without deleting.
        assert (
            safe_scratch.main(
                ["gc", "--dry-run"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
                now=base_now,
            )
            == 0
        )
        dry_out = capsys.readouterr().out
        assert f"would_remove {old_id}" in dry_out
        assert future_id not in dry_out
        assert old_path.exists()

        # --apply --human in TTY deletes only expired entry, preserves future entry.
        assert (
            safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
                now=base_now,
            )
            == 0
        )
        assert not old_path.exists()
        assert future_path.exists()

    def test_human_interactive_create_remove_and_clean(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)

        # --human create requires TTY.
        assert (
            safe_scratch.main(
                ["create", "manual", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: False,
            )
            == 1
        )
        assert (
            safe_scratch.main(
                ["create", "manual", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        entry_id, entry_path = _parse_create_output(capsys.readouterr().out)

        # Declining confirmation aborts and leaves directory intact.
        assert (
            safe_scratch.main(
                ["remove", entry_id, "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda _prompt: False,
                open_paths_fn=set,
            )
            == 1
        )
        assert entry_path.exists()

        # Accepting confirmation removes directory.
        assert (
            safe_scratch.main(
                ["remove", entry_id, "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda _prompt: True,
                open_paths_fn=set,
            )
            == 0
        )
        assert not entry_path.exists()


class TestSymlinksAndTraversal:
    def test_symlinked_entry_dir_refuses_and_preserves_outside_victim(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        victim_dir = tmp_path / "outside_victim"
        victim_dir.mkdir()
        victim_file = victim_dir / "precious.txt"
        victim_file.write_text("do not delete", encoding="utf-8")

        session_dir = scratch_root / "sess_sym"
        session_dir.mkdir(parents=True)
        entry_id = "sc-001122334455"
        os.symlink(victim_dir, session_dir / entry_id)

        with pytest.raises(SafetyError):
            safe_remove_scratch_dir(scratch_root, "sess_sym", entry_id, open_paths_fn=set)

        assert victim_file.read_text(encoding="utf-8") == "do not delete"

    def test_symlinked_session_dir_and_root_refuse(self, tmp_path: Path) -> None:
        victim_dir = tmp_path / "victim_root"
        victim_dir.mkdir()
        (victim_dir / "keep.txt").write_text("safe", encoding="utf-8")

        # Symlinked scratch root.
        sym_root = tmp_path / "sym_root"
        os.symlink(victim_dir, sym_root)
        with pytest.raises(SafetyError):
            safe_remove_scratch_dir(sym_root, "sess_a", "sc-001122334455", open_paths_fn=set)

        # Symlinked session dir.
        real_root = tmp_path / "real_root"
        real_root.mkdir()
        os.symlink(victim_dir, real_root / "sess_sym")
        with pytest.raises(SafetyError):
            safe_remove_scratch_dir(real_root, "sess_sym", "sc-001122334455", open_paths_fn=set)
        assert (victim_dir / "keep.txt").read_text(encoding="utf-8") == "safe"

    def test_symlinks_inside_scratch_unlinked_without_following(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = tmp_path / "outside.txt"
        outside_file.write_text("outside file intact", encoding="utf-8")
        outside_nested = outside_dir / "nested.txt"
        outside_nested.write_text("outside dir intact", encoding="utf-8")

        entry_id = "sc-abcdef012345"
        entry_path = create_scratch_dir(scratch_root, "sess_inner", entry_id)
        (entry_path / "normal.txt").write_text("12345", encoding="utf-8")
        os.symlink(outside_file, entry_path / "link_to_file")
        os.symlink(outside_dir, entry_path / "link_to_dir")

        bytes_freed = safe_remove_scratch_dir(
            scratch_root, "sess_inner", entry_id, open_paths_fn=set
        )
        assert bytes_freed == 5
        assert not entry_path.exists()
        assert outside_file.read_text(encoding="utf-8") == "outside file intact"
        assert outside_nested.read_text(encoding="utf-8") == "outside dir intact"

    @pytest.mark.parametrize(
        ("session_id", "entry_id"),
        [
            ("", "sc-001122334455"),
            ("sess_a", ""),
            ("../escape", "sc-001122334455"),
            ("sess_a", "../escape"),
            ("sess/a", "sc-001122334455"),
            ("sess_a", "sc-00112233445*"),
            ("sess a", "sc-001122334455"),
            ("sess_a", "not-an-entry-id"),
        ],
    )
    def test_traversal_empty_and_malformed_identifiers_rejected(
        self, tmp_path: Path, session_id: str, entry_id: str
    ) -> None:
        scratch_root = tmp_path / "scratch"
        scratch_root.mkdir()
        with pytest.raises(ValidationError):
            safe_remove_scratch_dir(scratch_root, session_id, entry_id, open_paths_fn=set)


class TestSwappedFoldersAndCrossVolume:
    def test_folder_swap_before_inode_check_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-111122223333"
        entry_path = create_scratch_dir(scratch_root, "sess_swap", entry_id)
        (entry_path / "orig.txt").write_text("original", encoding="utf-8")

        victim_dir = tmp_path / "swapped_in_victim"
        victim_dir.mkdir()
        (victim_dir / "victim.txt").write_text("precious", encoding="utf-8")

        # Simulate a race where the path is swapped to victim_dir after entry_fd was opened.
        real_lstat = os.lstat

        def swapped_lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if not args and not kwargs and str(path) == str(entry_path):
                return real_lstat(victim_dir)
            return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "lstat", swapped_lstat)

        with pytest.raises(SafetyError, match="Directory swap detected"):
            safe_remove_scratch_dir(scratch_root, "sess_swap", entry_id, open_paths_fn=set)

        assert (entry_path / "orig.txt").read_text(encoding="utf-8") == "original"
        assert (victim_dir / "victim.txt").read_text(encoding="utf-8") == "precious"

    def test_staged_folder_swap_never_deletes_swapped_victim(self, tmp_path: Path) -> None:
        """Even if an attacker swaps `.deleting/<staged>` after rename, pinned entry_fd
        unlinks ONLY the original pinned directory contents and never the swapped victim."""
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-444455556666"
        entry_path = create_scratch_dir(scratch_root, "sess_stage", entry_id)
        (entry_path / "scratch.txt").write_text("temp", encoding="utf-8")

        victim_dir = tmp_path / "victim_dir"
        victim_dir.mkdir()
        victim_file = victim_dir / "important.txt"
        victim_file.write_text("must survive", encoding="utf-8")

        calls = {"count": 0}
        displaced_path = tmp_path / "displaced_orig"

        def swap_during_post_check() -> set[str]:
            calls["count"] += 1
            if calls["count"] == 2:
                # Post-rename window: swap `.deleting/<staged>` with a symlink/dir to victim_dir.
                deleting_dir = scratch_root / DELETING_DIR_NAME
                staged_entries = list(deleting_dir.iterdir())
                assert len(staged_entries) == 1
                staged = staged_entries[0]
                os.rename(staged, displaced_path)
                os.symlink(victim_dir, staged)
            return set()

        # os.rmdir on the symlink fails with ENOTDIR, proving we never traversed victim_dir.
        with pytest.raises(OSError) as exc_info:
            safe_remove_scratch_dir(
                scratch_root, "sess_stage", entry_id, open_paths_fn=swap_during_post_check
            )
        assert exc_info.value.errno == errno.ENOTDIR

        assert victim_file.read_text(encoding="utf-8") == "must survive"
        # Original pinned scratch contents were unlinked (not victim's!).
        assert not (displaced_path / "scratch.txt").exists()

    def test_exdev_cross_volume_fails_closed_without_moving(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-777788889999"
        entry_path = create_scratch_dir(scratch_root, "sess_exdev", entry_id)
        (entry_path / "data.txt").write_text("stay put", encoding="utf-8")

        def raise_exdev(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        monkeypatch.setattr(os, "rename", raise_exdev)

        with pytest.raises(CrossDeviceError, match="EXDEV"):
            safe_remove_scratch_dir(scratch_root, "sess_exdev", entry_id, open_paths_fn=set)

        assert (entry_path / "data.txt").read_text(encoding="utf-8") == "stay put"

    def test_cross_device_subdirectory_mount_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-aaaa1111bbbb"
        entry_path = create_scratch_dir(scratch_root, "sess_mount", entry_id)
        nested = entry_path / "mounted_sub"
        nested.mkdir()
        (nested / "mount_file.txt").write_text("other volume", encoding="utf-8")

        nested_ino = os.lstat(nested).st_ino
        real_fstat = os.fstat

        class FakeStat:
            def __init__(self, orig: os.stat_result) -> None:
                self._orig = orig
                self.st_dev = orig.st_dev + 999
                self.st_ino = orig.st_ino
                self.st_mode = orig.st_mode
                self.st_uid = orig.st_uid
                self.st_size = orig.st_size

        def fake_fstat(fd: int) -> object:
            st = real_fstat(fd)
            if st.st_ino == nested_ino:
                return FakeStat(st)
            return st

        monkeypatch.setattr(os, "fstat", fake_fstat)

        with pytest.raises(CrossDeviceError, match="another filesystem"):
            safe_remove_scratch_dir(scratch_root, "sess_mount", entry_id, open_paths_fn=set)

        # File inside the mounted subdirectory must still exist!
        deleting_dir = scratch_root / DELETING_DIR_NAME
        matches = list(deleting_dir.rglob("mount_file.txt"))
        assert len(matches) == 1
        assert matches[0].read_text(encoding="utf-8") == "other volume"


class TestConcurrencyLsofAndCrashRecovery:
    def test_real_unmocked_snapshot_open_paths_does_not_self_block(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-010203040506"
        entry_path = create_scratch_dir(scratch_root, "sess_real_lsof", entry_id)
        (entry_path / "file.txt").write_text("abc", encoding="utf-8")

        # Uses real snapshot_open_paths() with default exclude_pids={os.getpid()}.
        freed = safe_remove_scratch_dir(scratch_root, "sess_real_lsof", entry_id)
        assert freed == 3
        assert not entry_path.exists()

    def test_real_external_process_open_fd_blocks_before_rename(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-060504030201"
        entry_path = create_scratch_dir(scratch_root, "sess_ext_fd", entry_id)
        held_file = entry_path / "held.txt"
        held_file.write_text("busy", encoding="utf-8")

        # Hold an open file descriptor in a separate child process.
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sys, time; "
                    "f = open(sys.argv[1], 'r'); "
                    "print('READY', flush=True); "
                    "time.sleep(15)"
                ),
                str(held_file),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None
            ready = child.stdout.readline().strip()
            assert ready == "READY"

            open_paths = snapshot_open_paths()
            assert str(held_file.resolve()) in open_paths

            with pytest.raises(OpenFdError):
                safe_remove_scratch_dir(scratch_root, "sess_ext_fd", entry_id)
            # Pre-rename check must leave the directory undisturbed in its original location.
            assert held_file.exists()
        finally:
            child.terminate()
            child.wait(timeout=5)

        # Once the external process exits, removal succeeds.
        freed = safe_remove_scratch_dir(scratch_root, "sess_ext_fd", entry_id)
        assert freed == 4
        assert not entry_path.exists()

    def test_post_rename_open_fd_rolls_back_cleanly(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-998877665544"
        entry_path = create_scratch_dir(scratch_root, "sess_rollback", entry_id)
        (entry_path / "important.txt").write_text("rollback me", encoding="utf-8")

        calls = {"n": 0}

        def post_rename_busy() -> set[str]:
            calls["n"] += 1
            if calls["n"] == 1:
                return set()
            deleting_dir = scratch_root.resolve() / DELETING_DIR_NAME
            staged = next(deleting_dir.iterdir())
            return {str(staged / "important.txt")}

        with pytest.raises(OpenFdError, match="rolled back"):
            safe_remove_scratch_dir(
                scratch_root, "sess_rollback", entry_id, open_paths_fn=post_rename_busy
            )

        assert (entry_path / "important.txt").read_text(encoding="utf-8") == "rollback me"
        assert list((scratch_root / DELETING_DIR_NAME).iterdir()) == []

    def test_orphaned_deleting_crash_recovery_via_gc(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        deleting_dir = scratch_root / DELETING_DIR_NAME
        orphan_name = "sc-deadbeef0001-1234567890abcdef"
        orphan = deleting_dir / orphan_name
        orphan.mkdir(parents=True)
        (orphan / "leftover.txt").write_text("orphan data", encoding="utf-8")
        (orphan / LEASE_FILENAME).write_text("", encoding="utf-8")

        # Also plant a symlink inside `.deleting` that must be skipped, never followed.
        victim = tmp_path / "victim_outside"
        victim.mkdir()
        (victim / "safe.txt").write_text("untouched", encoding="utf-8")
        os.symlink(victim, deleting_dir / "evil_symlink")

        # Dry-run sees the orphan without deleting it.
        assert (
            safe_scratch.main(
                ["gc", "--dry-run"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            == 0
        )
        out = capsys.readouterr().out
        assert f"would_remove_orphan {orphan_name}" in out
        assert "skip_orphan evil_symlink" in out
        assert orphan.exists()

        # Apply sweeps the real orphan and leaves victim untouched.
        assert (
            safe_scratch.main(
                ["gc", "--apply", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
            )
            == 0
        )
        assert not orphan.exists()
        assert (victim / "safe.txt").read_text(encoding="utf-8") == "untouched"

    def test_active_flock_blocks_removal_and_orphan_sweep(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-121212121212"
        entry_path = create_scratch_dir(scratch_root, "sess_lock", entry_id)
        (entry_path / "locked.txt").write_text("held", encoding="utf-8")

        entry_fd = os.open(str(entry_path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        lease_fd = acquire_lease(entry_fd)
        try:
            with pytest.raises(LeaseHeldError):
                safe_remove_scratch_dir(scratch_root, "sess_lock", entry_id, open_paths_fn=set)
            assert (entry_path / "locked.txt").exists()
        finally:
            os.close(lease_fd)
            os.close(entry_fd)

        # Also verify held flock blocks sweep_orphaned_deleting.
        orphan = scratch_root / DELETING_DIR_NAME / "sc-343434343434-aaaabbbbccccdddd"
        orphan.mkdir(parents=True)
        (orphan / "a.txt").write_text("x", encoding="utf-8")
        ofd = os.open(str(orphan), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        lfd = acquire_lease(ofd)
        try:
            results = sweep_orphaned_deleting(scratch_root, dry_run=False, open_paths_fn=set)
            assert any(
                r["status"] == "skipped" and "lease" in str(r["reason"]).lower() for r in results
            )
            assert (orphan / "a.txt").exists()
        finally:
            os.close(lfd)
            os.close(ofd)

    def test_two_concurrent_runs_same_token_only_one_succeeds(self, tmp_path: Path) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        entry_id = "sc-565656565656"
        create_scratch_dir(scratch_root, "sess_race", entry_id)

        conn = connect_registry(state_dir, create=True)
        try:
            token = mint_capability(conn, op="remove", target_id=entry_id, session_id="sess_race")
        finally:
            conn.close()

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            c = connect_registry(state_dir, create=False)
            try:
                barrier.wait(timeout=5)
                try:
                    sid = consume_capability(c, token=token, op="remove", target_id=entry_id)
                    result = f"ok:{sid}"
                except CapabilityError:
                    result = "denied"
                with lock:
                    outcomes.append(result)
            finally:
                c.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert sorted(outcomes) == ["denied", "ok:sess_race"]

    def test_two_concurrent_removals_same_directory_are_safe(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        entry_id = "sc-787878787878"
        entry_path = create_scratch_dir(scratch_root, "sess_race_rm", entry_id)
        (entry_path / "payload.txt").write_text("concurrent", encoding="utf-8")

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait(timeout=5)
            try:
                freed = safe_remove_scratch_dir(
                    scratch_root, "sess_race_rm", entry_id, open_paths_fn=set
                )
                result = f"ok:{freed}"
            except (LeaseHeldError, SafetyError):
                result = "blocked"
            with lock:
                outcomes.append(result)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert sorted(outcomes) == ["blocked", "ok:10"]
        assert not entry_path.exists()
        assert list((scratch_root / DELETING_DIR_NAME).iterdir()) == []


class TestTokensEnvAndSchema:
    def test_capability_token_reuse_expiry_wrong_op_and_wrong_target_fail_closed(
        self, tmp_path: Path
    ) -> None:
        state_dir, _ = _make_dirs(tmp_path)
        conn = connect_registry(state_dir, create=True)
        try:
            now_epoch = time.time()
            tok_rm = mint_capability(
                conn,
                op="remove",
                target_id="sc-000000000001",
                session_id="sess_tok",
                ttl_seconds=30.0,
                now_epoch=now_epoch,
            )

            # Wrong op fails without consuming the token.
            with pytest.raises(CapabilityError):
                consume_capability(
                    conn, token=tok_rm, op="clean", target_id="*", now_epoch=now_epoch
                )

            # Wrong target fails.
            with pytest.raises(CapabilityError):
                consume_capability(
                    conn,
                    token=tok_rm,
                    op="remove",
                    target_id="sc-000000000002",
                    now_epoch=now_epoch,
                )

            # Expired fails.
            with pytest.raises(CapabilityError):
                consume_capability(
                    conn,
                    token=tok_rm,
                    op="remove",
                    target_id="sc-000000000001",
                    now_epoch=now_epoch + 60.0,
                )

            # Wildcard target for remove is rejected.
            with pytest.raises(ValidationError):
                mint_capability(conn, op="remove", target_id="*", session_id="sess_tok")

            # Valid consumption succeeds once, second reuse fails closed.
            assert (
                consume_capability(
                    conn,
                    token=tok_rm,
                    op="remove",
                    target_id="sc-000000000001",
                    now_epoch=now_epoch + 5.0,
                )
                == "sess_tok"
            )
            with pytest.raises(CapabilityError):
                consume_capability(
                    conn,
                    token=tok_rm,
                    op="remove",
                    target_id="sc-000000000001",
                    now_epoch=now_epoch + 6.0,
                )
        finally:
            conn.close()

    def test_env_vars_do_not_redirect_state_or_config_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_state = tmp_path / "hijack_state"
        fake_config = tmp_path / "hijack_config"
        monkeypatch.setenv("SAFE_CLEAN_STATE_DIR", str(fake_state))
        monkeypatch.setenv("SAFE_CLEAN_CONFIG_DIR", str(fake_config))

        assert default_state_dir() == Path.home() / ".local" / "share" / "safe-clean"
        assert default_config_dir() == Path.home() / ".config" / "safe-clean"
        assert default_state_dir() != fake_state
        assert default_config_dir() != fake_config

    def test_registry_user_version_and_permission_fail_closed(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        conn = connect_registry(state_dir, create=True)
        conn.close()

        # Unknown higher user_version fails closed.
        db_path = state_dir / DB_FILENAME
        raw = sqlite3.connect(str(db_path))
        raw.execute("PRAGMA user_version = 99")
        raw.commit()
        raw.close()
        with pytest.raises(RegistryError, match="user_version=99"):
            connect_registry(state_dir, create=False)

        # Reset version, then test overly permissive file mode.
        raw = sqlite3.connect(str(db_path))
        raw.execute("PRAGMA user_version = 1")
        raw.commit()
        raw.close()
        os.chmod(db_path, 0o644)
        with pytest.raises(RegistryError, match="overly permissive mode"):
            connect_registry(state_dir, create=False)

        # Restore file mode, test overly permissive dir mode.
        os.chmod(db_path, 0o600)
        os.chmod(state_dir, 0o755)
        with pytest.raises(RegistryError, match="overly permissive mode"):
            connect_registry(state_dir, create=False)

        # Test get_entry after restoring valid mode.
        os.chmod(state_dir, 0o700)
        conn = connect_registry(state_dir, create=False)
        try:
            assert get_entry(conn, "sc-000000000001") is None
        finally:
            conn.close()


class TestPolicy:
    def test_init_policy_requires_human_and_tty_and_sets_0700_0600(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config"

        # Refuses without --human or without TTY.
        assert (
            safe_clean.main(
                ["init-policy"],
                config_dir=config_dir,
                stdin_isatty=lambda: True,
            )
            == 1
        )
        assert (
            safe_clean.main(
                ["init-policy", "--human"],
                config_dir=config_dir,
                stdin_isatty=lambda: False,
            )
            == 1
        )
        assert not (config_dir / "policy.json").exists()

        # Succeeds with --human in interactive TTY.
        assert (
            safe_clean.main(
                ["init-policy", "--human"],
                config_dir=config_dir,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        policy_path = config_dir / "policy.json"
        assert stat.S_IMODE(os.lstat(config_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(policy_path).st_mode) == 0o600

        policy = load_policy(config_dir)
        assert policy.schema_version == 1
        assert "uv" in policy.protected_cache_names
        assert ".pytest_cache/" in policy.disposable_ignored_globs
        assert "main" in policy.protected_branch_patterns

        # Refuses Docker deletion when protected_docker_prefixes is empty.
        with pytest.raises(PolicyError, match="protected_docker_prefixes"):
            load_policy(config_dir, require_docker_prefixes=True)

        # Refuses to overwrite without --overwrite.
        with pytest.raises(PolicyError, match="already exists"):
            init_policy(config_dir, overwrite=False)

    def test_policy_loader_fails_closed_on_mode_schema_json_and_symlink(
        self, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "config"
        policy_path = init_policy(config_dir)

        # Group-readable file fails closed.
        os.chmod(policy_path, 0o640)
        with pytest.raises(PolicyError, match="overly permissive mode"):
            load_policy(config_dir)
        os.chmod(policy_path, 0o600)

        # Group-accessible directory fails closed.
        os.chmod(config_dir, 0o750)
        with pytest.raises(PolicyError, match="overly permissive mode"):
            load_policy(config_dir)
        os.chmod(config_dir, 0o700)

        # Unsupported schema version (and bool True!) fails closed.
        for bad_version in (2, "1", True, None):
            data = json.loads(policy_path.read_text(encoding="utf-8"))
            data["schema_version"] = bad_version
            policy_path.write_text(json.dumps(data), encoding="utf-8")
            with pytest.raises(PolicyError, match="schema_version"):
                load_policy(config_dir)

        # Malformed JSON fails closed.
        policy_path.write_text("{not json", encoding="utf-8")
        with pytest.raises(PolicyError, match="Failed to parse"):
            load_policy(config_dir)

        # Symlinked policy.json fails closed.
        other_file = tmp_path / "other.json"
        other_file.write_text('{"schema_version": 1}', encoding="utf-8")
        os.chmod(other_file, 0o600)
        policy_path.unlink()
        os.symlink(other_file, policy_path)
        with pytest.raises(PolicyError, match="symlink"):
            load_policy(config_dir)


class TestLaunchers:
    def test_install_launchers_resolves_installed_plugins_dynamically(self, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        plugins_json = tmp_path / "installed_plugins.json"

        plugin_v1 = tmp_path / "cache" / "0.1.0"
        (plugin_v1 / "scripts").mkdir(parents=True)
        (plugin_v1 / "scripts" / "safe_scratch.py").write_text("print('v1')\n", encoding="utf-8")
        (plugin_v1 / "scripts" / "safe_clean.py").write_text("print('v1')\n", encoding="utf-8")

        plugin_v2 = tmp_path / "cache" / "0.2.0"
        (plugin_v2 / "scripts").mkdir(parents=True)
        (plugin_v2 / "scripts" / "safe_scratch.py").write_text("print('v2')\n", encoding="utf-8")
        (plugin_v2 / "scripts" / "safe_clean.py").write_text("print('v2')\n", encoding="utf-8")

        plugins_json.write_text(
            json.dumps({"plugins": {PLUGIN_KEY: [{"installPath": str(plugin_v1)}]}}),
            encoding="utf-8",
        )

        installed = install_launchers(bin_dir=bin_dir, installed_plugins_path=plugins_json)
        assert [p.name for p in installed] == ["safe-scratch", "safe-clean"]
        for launcher in installed:
            assert stat.S_IMODE(os.lstat(launcher).st_mode) == 0o700

        assert (
            resolve_plugin_root("safe_scratch.py", installed_plugins_path=plugins_json)
            == plugin_v1.resolve()
        )

        # Run generated launcher pointing to v1.
        r1 = subprocess.run(
            [str(bin_dir / "safe-scratch")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r1.returncode == 0, r1.stderr
        assert r1.stdout.strip() == "v1"

        # Update installed_plugins.json to v2: same launcher resolves v2 with no reinstall!
        plugins_json.write_text(
            json.dumps({"plugins": {PLUGIN_KEY: [{"installPath": str(plugin_v2)}]}}),
            encoding="utf-8",
        )
        r2 = subprocess.run(
            [str(bin_dir / "safe-scratch")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r2.returncode == 0, r2.stderr
        assert r2.stdout.strip() == "v2"

        # Pointing to the real repo safe-clean plugin runs `--help` cleanly.
        repo_plugin = Path(__file__).resolve().parents[1]
        plugins_json.write_text(
            json.dumps({"plugins": {PLUGIN_KEY: [{"installPath": str(repo_plugin)}]}}),
            encoding="utf-8",
        )
        r_help = subprocess.run(
            [str(bin_dir / "safe-clean"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert r_help.returncode == 0, r_help.stderr
        assert "init-policy" in r_help.stdout
        assert "install-launchers" in r_help.stdout

    def test_install_launchers_refuses_symlink_bin_or_launcher(self, tmp_path: Path) -> None:
        real_dir = tmp_path / "real_bin"
        real_dir.mkdir()
        sym_bin = tmp_path / "sym_bin"
        os.symlink(real_dir, sym_bin)
        with pytest.raises(LauncherError, match="symlink directory"):
            install_launchers(bin_dir=sym_bin)

        # Symlink launcher target refused.
        target_file = tmp_path / "target"
        target_file.write_text("keep", encoding="utf-8")
        os.symlink(target_file, real_dir / "safe-scratch")
        with pytest.raises(LauncherError, match="symlink launcher"):
            install_launchers(bin_dir=real_dir)
        assert target_file.read_text(encoding="utf-8") == "keep"


class TestHardeningAndEdgeCases:
    """Adversarial hardening, concurrency, ENOSPC, symlink, and CLI edge-case tests."""

    @pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0])
    def test_nan_inf_and_nonpositive_ttl_rejected(self, tmp_path: Path, bad_val: float) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        conn = connect_registry(state_dir, create=True)
        try:
            with pytest.raises(ValidationError):
                register_entry(
                    conn,
                    entry_id="sc-000011112222",
                    session_id="sess_ttl",
                    thread_id=None,
                    label="bad-ttl",
                    canonical_path=scratch_root / "sess_ttl" / "sc-000011112222",
                    ttl_hours=bad_val,
                )
            with pytest.raises(ValidationError):
                mint_capability(
                    conn,
                    op="remove",
                    target_id="sc-000011112222",
                    session_id="sess_ttl",
                    ttl_seconds=bad_val,
                )
        finally:
            conn.close()

        # CLI rejects --ttl-hours nan/inf cleanly without creating any directory.
        rc = safe_scratch.main(
            ["create", "bad", "--session-id", "sess_ttl", f"--ttl-hours={bad_val}"],
            state_dir=state_dir,
            scratch_root=scratch_root,
        )
        assert rc == 1
        assert not (scratch_root / "sess_ttl").exists()

    @pytest.mark.parametrize(
        "raw_json",
        [
            '{"schema_version": 1, "max_gb_per_run": NaN}',
            '{"schema_version": 1, "max_gb_per_run": Infinity}',
            '{"schema_version": 1, "max_gb_per_run": -Infinity}',
            '{"schema_version": 1, "max_gb_per_run": -5}',
            '{"schema_version": 1, "max_gb_per_run": true}',
            '{"schema_version": 1, "worktree_idle_hours": 0}',
            '{"schema_version": 1, "worktree_idle_hours": true}',
            '{"schema_version": 1, "protected_docker_prefixes": [""]}',
        ],
    )
    def test_policy_rejects_nan_inf_and_invalid_fields(self, tmp_path: Path, raw_json: str) -> None:
        config_dir = tmp_path / "cfg"
        config_dir.mkdir(mode=0o700)
        os.chmod(config_dir, 0o700)
        pfile = config_dir / "policy.json"
        pfile.write_text(raw_json, encoding="utf-8")
        os.chmod(pfile, 0o600)
        with pytest.raises(PolicyError):
            load_policy(config_dir)

    def test_clean_human_and_remove_human_edge_cases(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)

        # Create two human entries.
        assert (
            safe_scratch.main(
                ["create", "h1", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        e1_id, e1_path = _parse_create_output(capsys.readouterr().out)
        assert (
            safe_scratch.main(
                ["create", "h2", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        _e2_id, e2_path = _parse_create_output(capsys.readouterr().out)

        # remove --human without TTY fails closed.
        assert (
            safe_scratch.main(
                ["remove", e1_id, "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: False,
                open_paths_fn=set,
            )
            == 1
        )
        assert Path(e1_path).is_dir()

        # remove --human on missing ID fails cleanly.
        assert (
            safe_scratch.main(
                ["remove", "sc-ffffffffffff", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                open_paths_fn=set,
            )
            == 1
        )

        # clean --human without TTY fails closed.
        assert (
            safe_scratch.main(
                ["clean", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: False,
                open_paths_fn=set,
            )
            == 1
        )

        # clean --human declined leaves both entries intact.
        assert (
            safe_scratch.main(
                ["clean", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda _prompt: False,
                open_paths_fn=set,
            )
            == 1
        )
        assert Path(e1_path).is_dir() and Path(e2_path).is_dir()

        # clean --human accepted removes both entries.
        assert (
            safe_scratch.main(
                ["clean", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda _prompt: True,
                open_paths_fn=set,
            )
            == 0
        )
        assert not Path(e1_path).exists() and not Path(e2_path).exists()

        # clean --human on empty session returns 0.
        capsys.readouterr()
        assert (
            safe_scratch.main(
                ["clean", "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda _prompt: False,
                open_paths_fn=set,
            )
            == 0
        )
        assert "removed 0 entries" in capsys.readouterr().out

    def test_concurrent_create_on_fresh_db_succeeds(self, tmp_path: Path) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        barrier = threading.Barrier(2)
        results: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait(timeout=5)
            rc = safe_scratch.main(
                ["create", f"race-{idx}", "--session-id", f"sess_{idx}"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            with lock:
                results.append(rc)

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert results == [0, 0]

    def test_corrupted_db_and_unexpected_schema_states_fail_closed(self, tmp_path: Path) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        state_dir.mkdir(mode=0o700)
        os.chmod(state_dir, 0o700)
        db_path = state_dir / DB_FILENAME

        # 1. Garbage bytes in scratch.db -> clean exit 1, no traceback.
        db_path.write_bytes(b"not a valid sqlite database at all")
        os.chmod(db_path, 0o600)
        with pytest.raises(RegistryError):
            connect_registry(state_dir, create=False)
        assert safe_scratch.main(["list", "--session-id", "s1"], state_dir=state_dir) == 1

        # 2. Empty SQLite DB (user_version=0) opened with create=False fails closed.
        db_path.unlink()
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.close()
        os.chmod(db_path, 0o600)
        with pytest.raises(RegistryError, match="uninitialized"):
            connect_registry(state_dir, create=False)

        # 3. Tables present with user_version == 0 fails closed even with create=True.
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.execute("CREATE TABLE stray (id TEXT)")
        raw_conn.commit()
        raw_conn.close()
        with pytest.raises(RegistryError, match="user_version == 0"):
            connect_registry(state_dir, create=True)

    def test_gc_edge_cases_and_readonly_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)

        # Create 3 entries: session_ended, absent dir, and held-lease expired.
        for lbl in ("ended", "absent", "locked"):
            assert (
                safe_scratch.main(
                    ["create", lbl, "--session-id", f"s_{lbl}", "--ttl-hours", "1"],
                    state_dir=state_dir,
                    scratch_root=scratch_root,
                    now=t0,
                )
                == 0
            )
        conn = connect_registry(state_dir, create=False)
        try:
            for lbl in ("ended", "absent", "locked"):
                mark_session_ended(conn, f"s_{lbl}", now=t0)
            rows = {
                r["label"]: (r["id"], Path(r["canonical_path"]))
                for r in conn.execute("SELECT id, label, canonical_path FROM scratch_entries")
            }
            # Insert a corrupted-timestamp row (must be skipped fail-closed).
            conn.execute(
                """
                INSERT INTO scratch_entries (
                    id, session_id, thread_id, label,
                    canonical_path, created_at, expires_at, state
                ) VALUES (
                    'sc-bad000000001', 's_corrupt', NULL, 'c',
                    '/x', 'not-a-date', 'not-a-date', 'active'
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Remove the absent entry's directory externally.
        absent_dir = rows["absent"][1]
        (absent_dir / LEASE_FILENAME).unlink()
        absent_dir.rmdir()

        # Remove .lease.lock from ended entry to verify dry-run does NOT recreate it.
        ended_dir = rows["ended"][1]
        (ended_dir / LEASE_FILENAME).unlink()

        # Hold flock on locked entry.
        locked_fd = os.open(str(rows["locked"][1]), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        lease_fd = acquire_lease(locked_fd)
        try:
            capsys.readouterr()
            assert (
                safe_scratch.main(
                    ["gc", "--dry-run"],
                    state_dir=state_dir,
                    scratch_root=scratch_root,
                    open_paths_fn=set,
                    now=t0 + timedelta(hours=2),
                )
                == 0
            )
            out = capsys.readouterr().out
            assert f"would_remove {rows['ended'][0]} (session_ended)" in out
            assert f"would_mark_removed {rows['absent'][0]}" in out
            assert f"skip {rows['locked'][0]}: lease held" in out
            assert "sc-bad000000001" not in out
            # Dry-run MUST NOT mutate disk by recreating .lease.lock.
            assert not (ended_dir / LEASE_FILENAME).exists()
        finally:
            os.close(lease_fd)
            os.close(locked_fd)

        # Broken symlink scratch_root fails closed in sweep_orphaned_deleting.
        broken_root = tmp_path / "broken_root"
        os.symlink(tmp_path / "nonexistent_target", broken_root)
        with pytest.raises(SafetyError):
            sweep_orphaned_deleting(broken_root, dry_run=True, open_paths_fn=set)

    def test_hard_links_inside_scratch_preserve_outside_target(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch"
        outside_file = tmp_path / "outside_important.txt"
        outside_file.write_text("must survive hardlink unlink", encoding="utf-8")

        entry_id = "sc-112233445566"
        entry_path = create_scratch_dir(scratch_root, "sess_hl", entry_id)
        os.link(outside_file, entry_path / "hardlink.txt")

        safe_remove_scratch_dir(scratch_root, "sess_hl", entry_id, open_paths_fn=set)
        assert not entry_path.exists()
        assert outside_file.read_text(encoding="utf-8") == "must survive hardlink unlink"

    @pytest.mark.parametrize(
        "bad_value",
        [
            "valid\n",
            "val\nid",
            "val\rid",
            "val\x00id",
            "аbc",  # Cyrillic 'а'
            "foo\u200bbar",  # zero-width space
            "foo／bar",  # fullwidth slash
        ],
    )
    def test_line_breaks_null_bytes_and_unicode_confusables_rejected(self, bad_value: str) -> None:
        with pytest.raises(ValidationError):
            validate_session_id(bad_value)
        with pytest.raises(ValidationError):
            validate_entry_id(bad_value)
        with pytest.raises(ValidationError):
            validate_label(bad_value)
        with pytest.raises(ValidationError):
            validate_thread_id(bad_value)

    def test_enospc_and_write_failure_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 1. init_policy cleans up temp file on ENOSPC.
        cfg_dir = tmp_path / "cfg_enospc"
        real_fsync = os.fsync

        def fail_fsync(_fd: int) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "fsync", fail_fsync)
        with pytest.raises(OSError) as exc_info:
            init_policy(cfg_dir)
        assert exc_info.value.errno == errno.ENOSPC
        monkeypatch.setattr(os, "fsync", real_fsync)
        assert list(cfg_dir.iterdir()) == []

        # 2. _cmd_create with bad state_dir leaves ZERO orphan scratch dirs.
        bad_state = tmp_path / "bad_state"
        bad_state.mkdir(mode=0o755)
        os.chmod(bad_state, 0o755)
        scratch_root = tmp_path / "scratch_no_orphan"
        assert (
            safe_scratch.main(
                ["create", "orphan-test", "--session-id", "sess_no_orphan"],
                state_dir=bad_state,
                scratch_root=scratch_root,
            )
            == 1
        )
        assert not scratch_root.exists()

        # 3. _cmd_create logs warning to stderr if rollback itself fails.
        good_state = tmp_path / "good_state"

        def fail_register(*_args: object, **_kwargs: object) -> None:
            raise sqlite3.OperationalError("database or disk is full")

        def fail_remove(*_args: object, **_kwargs: object) -> int:
            raise SafetyError("simulated rollback lsof failure")

        monkeypatch.setattr(safe_scratch, "register_entry", fail_register)
        monkeypatch.setattr(safe_scratch, "safe_remove_scratch_dir", fail_remove)
        capsys.readouterr()
        assert (
            safe_scratch.main(
                ["create", "rb-warn", "--session-id", "sess_rb"],
                state_dir=good_state,
                scratch_root=scratch_root,
            )
            == 1
        )
        err = capsys.readouterr().err
        assert "rollback warning" in err

    def test_rename_toctou_swap_and_rollback_collision_fail_closed(self, tmp_path: Path) -> None:
        # 1. Swap entry_id with a real non-empty victim dir during pre-rename lsof window.
        scratch_root = tmp_path / "scratch_swap"
        entry_id = "sc-aaaa11112222"
        entry_path = create_scratch_dir(scratch_root, "sess_swap", entry_id)
        (entry_path / "orig.txt").write_text("orig", encoding="utf-8")

        victim_dir = tmp_path / "real_victim"
        victim_dir.mkdir()
        (victim_dir / "precious.txt").write_text("do not delete", encoding="utf-8")
        moved_orig = tmp_path / "moved_orig"

        def swap_before_rename() -> set[str]:
            os.rename(entry_path, moved_orig)
            os.rename(victim_dir, entry_path)
            return set()

        with pytest.raises(SafetyError, match="swap detected during staging rename"):
            safe_remove_scratch_dir(
                scratch_root, "sess_swap", entry_id, open_paths_fn=swap_before_rename
            )
        # Victim file survived intact (neither unlinked nor rmdir'd) and orig was not unlinked!
        staged_dirs = list((scratch_root / DELETING_DIR_NAME).iterdir())
        assert len(staged_dirs) == 1
        assert (staged_dirs[0] / "precious.txt").read_text(encoding="utf-8") == "do not delete"
        assert (moved_orig / "orig.txt").read_text(encoding="utf-8") == "orig"

        # 2. Rollback refuses to overwrite a new directory created at entry_id.
        scratch_root2 = tmp_path / "scratch_rb"
        entry_id2 = "sc-bbbb33334444"
        entry_path2 = create_scratch_dir(scratch_root2, "sess_rb2", entry_id2)
        calls = {"n": 0}

        def post_busy_with_recreate() -> set[str]:
            calls["n"] += 1
            if calls["n"] == 2:
                # Recreate an empty directory at entry_path2 before rollback runs.
                entry_path2.mkdir()
                return {str(entry_path2 / "busy.txt")}
            return set()

        with pytest.raises(SafetyError, match="Refusing rollback rename"):
            safe_remove_scratch_dir(
                scratch_root2, "sess_rb2", entry_id2, open_paths_fn=post_busy_with_recreate
            )
        assert entry_path2.is_dir()

    def test_symlinked_state_db_config_lease_and_deleting_refused(self, tmp_path: Path) -> None:
        # Symlinked state_dir
        real_state = tmp_path / "real_state"
        real_state.mkdir(mode=0o700)
        os.chmod(real_state, 0o700)
        sym_state = tmp_path / "sym_state"
        os.symlink(real_state, sym_state)
        with pytest.raises(RegistryError, match="symlink"):
            connect_registry(sym_state, create=True)

        # Symlinked scratch.db
        db_state = tmp_path / "db_state"
        db_state.mkdir(mode=0o700)
        os.chmod(db_state, 0o700)
        real_db = tmp_path / "other.db"
        real_db.write_bytes(b"")
        os.chmod(real_db, 0o600)
        os.symlink(real_db, db_state / DB_FILENAME)
        with pytest.raises(RegistryError, match="symlink"):
            connect_registry(db_state, create=True)

        # Symlinked config_dir and symlinked policy.json on init_policy
        real_cfg = tmp_path / "real_cfg"
        real_cfg.mkdir(mode=0o700)
        os.chmod(real_cfg, 0o700)
        sym_cfg = tmp_path / "sym_cfg"
        os.symlink(real_cfg, sym_cfg)
        with pytest.raises(PolicyError, match="symlink"):
            init_policy(sym_cfg)

        target_p = tmp_path / "target_policy.json"
        target_p.write_text("{}", encoding="utf-8")
        os.symlink(target_p, real_cfg / "policy.json")
        with pytest.raises(PolicyError, match="symlink"):
            init_policy(real_cfg, overwrite=True)

        # Symlinked .lease.lock
        scratch_root = tmp_path / "scratch_sym_lease"
        entry_id = "sc-cccc55556666"
        entry_path = create_scratch_dir(scratch_root, "sess_sl", entry_id)
        (entry_path / LEASE_FILENAME).unlink()
        outside_lock = tmp_path / "outside.lock"
        outside_lock.write_text("", encoding="utf-8")
        os.symlink(outside_lock, entry_path / LEASE_FILENAME)
        with pytest.raises(RegistryError):
            safe_remove_scratch_dir(scratch_root, "sess_sl", entry_id, open_paths_fn=set)

        # Symlinked .deleting directory
        scratch_root_del = tmp_path / "scratch_sym_del"
        scratch_root_del.mkdir(mode=0o700)
        real_del = tmp_path / "real_del"
        real_del.mkdir(mode=0o700)
        os.symlink(real_del, scratch_root_del / DELETING_DIR_NAME)
        with pytest.raises(SafetyError):
            sweep_orphaned_deleting(scratch_root_del, dry_run=True, open_paths_fn=set)

    def test_snapshot_open_paths_errors_and_split_newline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def raise_timeout(*_args: object, **_kwargs: object) -> object:
            raise subprocess.TimeoutExpired(cmd=["lsof"], timeout=1.0)

        monkeypatch.setattr(subprocess, "run", raise_timeout)
        with pytest.raises(SafetyError, match="lsof"):
            snapshot_open_paths(timeout=1.0)

        def return_rc2(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args=["lsof"], returncode=2, stdout="", stderr="err")

        monkeypatch.setattr(subprocess, "run", return_rc2)
        with pytest.raises(SafetyError, match="status 2"):
            snapshot_open_paths()

        def return_rc1_empty(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args=["lsof"], returncode=1, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", return_rc1_empty)
        with pytest.raises(SafetyError, match="empty output"):
            snapshot_open_paths()

        # Embedded \r in a filename must NOT split a record into fake p/n lines.
        def return_cr_path(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["lsof"],
                returncode=0,
                stdout="p999999\nn/tmp/foo\rn/bar\n",
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", return_cr_path)
        parsed = snapshot_open_paths(exclude_pids=set())
        assert "/tmp/foo\rn/bar" in parsed
        assert "/bar" not in parsed

    def test_deep_tree_iterative_unlink_and_empty_deleting_skips_lsof(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch_deep"
        entry_id = "sc-dddd77778888"
        entry_path = create_scratch_dir(scratch_root, "sess_deep", entry_id)

        # Build a 60-level nested tree (exceeds _MAX_OPEN_DEPTH_FDS=32 to exercise FD capping).
        cur = entry_path
        for i in range(60):
            cur = cur / f"d{i}"
            cur.mkdir()
        (cur / "leaf.txt").write_text("deep", encoding="utf-8")

        freed = safe_remove_scratch_dir(scratch_root, "sess_deep", entry_id, open_paths_fn=set)
        assert freed == 4
        assert not entry_path.exists()

        # Empty .deleting/ must NOT invoke lsof at all.
        lsof_calls = {"n": 0}

        def count_lsof() -> set[str]:
            lsof_calls["n"] += 1
            return set()

        assert sweep_orphaned_deleting(scratch_root, dry_run=True, open_paths_fn=count_lsof) == []
        assert lsof_calls["n"] == 0

        # Unrecognized directory name inside .deleting/ (even with .lease.lock) MUST be skipped.
        stray_dir = scratch_root / DELETING_DIR_NAME / "not-a-staged-dir"
        stray_dir.mkdir(parents=True)
        (stray_dir / LEASE_FILENAME).write_text("", encoding="utf-8")
        (stray_dir / "keep.txt").write_text("must survive", encoding="utf-8")
        res = sweep_orphaned_deleting(scratch_root, dry_run=False, open_paths_fn=set)
        assert any(
            r["name"] == "not-a-staged-dir"
            and r["status"] == "skipped"
            and "unrecognized" in str(r["reason"])
            for r in res
        )
        assert (stray_dir / "keep.txt").read_text(encoding="utf-8") == "must survive"

    def test_cross_device_entry_fd_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scratch_root = tmp_path / "scratch_xdev_entry"
        entry_id = "sc-eeee99990000"
        entry_path = create_scratch_dir(scratch_root, "sess_xdev", entry_id)
        (entry_path / "keep.txt").write_text("stay", encoding="utf-8")

        real_fstat = os.fstat
        call_count = {"n": 0}

        class _FakeStat:
            def __init__(self, orig: os.stat_result, dev: int) -> None:
                self._orig = orig
                self.st_dev = dev

            def __getattr__(self, name: str) -> object:
                return getattr(self._orig, name)

        def fake_fstat(fd: int) -> object:
            st = real_fstat(fd)
            call_count["n"] += 1
            # 1st fstat: root_fd, 2nd: session_fd, 3rd: entry_fd -> simulate different st_dev.
            if call_count["n"] == 3:
                return _FakeStat(st, st.st_dev + 1)
            return st

        monkeypatch.setattr(os, "fstat", fake_fstat)
        with pytest.raises(CrossDeviceError, match="different filesystem"):
            safe_remove_scratch_dir(scratch_root, "sess_xdev", entry_id, open_paths_fn=set)
        assert (entry_path / "keep.txt").read_text(encoding="utf-8") == "stay"

    def test_tampered_canonical_path_rejected_in_path_and_ignored_in_prompt(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        assert (
            safe_scratch.main(
                ["create", "tamp", "--session-id", "sess_tamp"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        created_id, created_path = _parse_create_output(capsys.readouterr().out)

        conn = connect_registry(state_dir, create=False)
        try:
            conn.execute(
                "UPDATE scratch_entries SET canonical_path = '/etc/passwd' WHERE id = ?",
                (created_id,),
            )
            conn.commit()
        finally:
            conn.close()

        # `path` refuses tampered canonical_path mismatch.
        assert (
            safe_scratch.main(
                ["path", created_id, "--session-id", "sess_tamp"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 1
        )

        # `remove --human` prompt shows derived real path, never tampered `/etc/passwd`.
        prompts: list[str] = []
        assert (
            safe_scratch.main(
                ["remove", created_id, "--human"],
                state_dir=state_dir,
                scratch_root=scratch_root,
                stdin_isatty=lambda: True,
                confirm_fn=lambda p: prompts.append(p) or False,
                open_paths_fn=set,
            )
            == 1
        )
        assert len(prompts) == 1
        assert "/etc/passwd" not in prompts[0]
        assert str(created_path) in prompts[0]

    def test_launcher_corrupt_utf8_and_cli_install_launchers(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bin_dir = tmp_path / "bin"
        plugins_json = tmp_path / "installed_plugins.json"
        plugins_json.write_bytes(b"\xff\xfe invalid utf-8")

        assert (
            safe_clean.main(
                ["install-launchers"],
                bin_dir=bin_dir,
                installed_plugins_path=plugins_json,
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "installed launcher:" in out
        assert resolve_plugin_root("safe_scratch.py", installed_plugins_path=plugins_json) is None

        # Generated launcher on invalid UTF-8 prints INSTALL_HINT and exits 1 (no traceback).
        proc = subprocess.run(
            [str(bin_dir / "safe-scratch")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 1
        assert "safe-clean plugin is not installed" in proc.stderr

        # `list` on missing DB exits 0 with empty stdout.
        capsys.readouterr()
        assert (
            safe_scratch.main(
                ["list", "--session-id", "sess_missing_db"],
                state_dir=tmp_path / "no_such_state",
                scratch_root=tmp_path / "no_such_scratch",
            )
            == 0
        )
        assert capsys.readouterr().out == ""

    def test_orphan_missing_lease_and_open_fd_guards(self, tmp_path: Path) -> None:
        scratch_root = tmp_path / "scratch_orphan_guards"
        deleting_dir = scratch_root / DELETING_DIR_NAME
        deleting_dir.mkdir(parents=True, mode=0o700)

        # 1. Non-empty valid-named orphan without .lease.lock MUST be skipped fail-closed.
        nonempty = deleting_dir / "sc-111122223333-aaaa1111bbbb2222"
        nonempty.mkdir(mode=0o700)
        (nonempty / "data.txt").write_text("keep", encoding="utf-8")

        # 2. Empty valid-named orphan without .lease.lock (post-unlink crash) IS removed.
        empty_orphan = deleting_dir / "sc-111122223334-aaaa1111bbbb2223"
        empty_orphan.mkdir(mode=0o700)

        # 3. Valid-named orphan with .lease.lock and open FD is skipped in both dry-run and apply.
        busy_orphan = deleting_dir / "sc-111122223335-aaaa1111bbbb2224"
        busy_orphan.mkdir(mode=0o700)
        (busy_orphan / LEASE_FILENAME).write_text("", encoding="utf-8")
        (busy_orphan / "in_use.txt").write_text("active", encoding="utf-8")
        busy_path = str((busy_orphan / "in_use.txt").resolve())

        dry = sweep_orphaned_deleting(scratch_root, dry_run=True, open_paths_fn=lambda: {busy_path})
        by_name_dry = {str(r["name"]): r for r in dry}
        assert by_name_dry[busy_orphan.name]["status"] == "skipped"
        assert "open file descriptors" in str(by_name_dry[busy_orphan.name]["reason"])

        applied = sweep_orphaned_deleting(
            scratch_root, dry_run=False, open_paths_fn=lambda: {busy_path}
        )
        by_name = {str(r["name"]): r for r in applied}
        assert by_name[nonempty.name]["status"] == "skipped"
        assert ".lease.lock" in str(by_name[nonempty.name]["reason"])
        assert (nonempty / "data.txt").read_text(encoding="utf-8") == "keep"
        assert by_name[empty_orphan.name]["status"] == "removed"
        assert not empty_orphan.exists()
        assert by_name[busy_orphan.name]["status"] == "skipped"
        assert (busy_orphan / "in_use.txt").read_text(encoding="utf-8") == "active"

    def test_clean_partial_failure_continues_and_exits_nonzero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        assert (
            safe_scratch.main(
                ["create", "ok-entry", "--session-id", "sess_part"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        ok_id, ok_path = _parse_create_output(capsys.readouterr().out)
        assert (
            safe_scratch.main(
                ["create", "busy-entry", "--session-id", "sess_part"],
                state_dir=state_dir,
                scratch_root=scratch_root,
            )
            == 0
        )
        busy_id, busy_path = _parse_create_output(capsys.readouterr().out)

        conn = connect_registry(state_dir, create=False)
        try:
            tok = mint_capability(conn, op="clean", target_id="*", session_id="sess_part")
        finally:
            conn.close()

        busy_fd = os.open(str(busy_path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        lease_fd = acquire_lease(busy_fd)
        try:
            rc = safe_scratch.main(
                ["clean", "--cap-token", tok],
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths_fn=set,
            )
            captured = capsys.readouterr()
        finally:
            os.close(lease_fd)
            os.close(busy_fd)

        assert rc == 1
        assert f"failed {busy_id}:" in captured.err
        assert "removed 1 entries" in captured.out
        assert not ok_path.exists()
        assert busy_path.is_dir()
        conn = connect_registry(state_dir, create=False)
        try:
            ok_row = get_entry(conn, ok_id)
            busy_row = get_entry(conn, busy_id)
            assert ok_row is not None and ok_row.state == "removed"
            assert busy_row is not None and busy_row.state == "active"
        finally:
            conn.close()

    def test_gc_apply_marked_removed_symlink_refusal_and_open_fd_skip(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state_dir, scratch_root = _make_dirs(tmp_path)
        t0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)

        ids: dict[str, tuple[str, Path]] = {}
        for lbl in ("absent", "sym", "busy"):
            assert (
                safe_scratch.main(
                    ["create", lbl, "--session-id", f"s_gc_{lbl}", "--ttl-hours", "1"],
                    state_dir=state_dir,
                    scratch_root=scratch_root,
                    now=t0,
                )
                == 0
            )
            ids[lbl] = _parse_create_output(capsys.readouterr().out)

        conn = connect_registry(state_dir, create=False)
        try:
            for lbl in ids:
                mark_session_ended(conn, f"s_gc_{lbl}", now=t0)
        finally:
            conn.close()

        # Absent dir -> marked_removed on --apply.
        (ids["absent"][1] / LEASE_FILENAME).unlink()
        ids["absent"][1].rmdir()

        # Symlinked entry -> skipped with error, outside target untouched.
        outside = tmp_path / "outside_gc_victim"
        outside.mkdir()
        (outside / "safe.txt").write_text("intact", encoding="utf-8")
        (ids["sym"][1] / LEASE_FILENAME).unlink()
        ids["sym"][1].rmdir()
        os.symlink(outside, ids["sym"][1])

        # Open FD entry -> skipped cleanly.
        busy_file = ids["busy"][1] / "open.txt"
        busy_file.write_text("busy", encoding="utf-8")
        busy_str = str(busy_file.resolve())

        rc = safe_scratch.main(
            ["gc", "--apply", "--human"],
            state_dir=state_dir,
            scratch_root=scratch_root,
            stdin_isatty=lambda: True,
            open_paths_fn=lambda: {busy_str},
            now=t0 + timedelta(hours=2),
        )
        captured = capsys.readouterr()
        assert rc == 1
        assert f"marked_removed {ids['absent'][0]}" in captured.out
        assert f"skip {ids['busy'][0]}: open FDs" in captured.out
        assert f"skip {ids['sym'][0]}: symlink detected" in captured.err
        assert (outside / "safe.txt").read_text(encoding="utf-8") == "intact"
        assert busy_file.read_text(encoding="utf-8") == "busy"
        conn = connect_registry(state_dir, create=False)
        try:
            absent_row = get_entry(conn, ids["absent"][0])
            assert absent_row is not None and absent_row.state == "removed"
        finally:
            conn.close()

    def test_init_policy_overwrite_replaces_existing_file_atomically(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "cfg_overwrite"
        assert (
            safe_clean.main(
                ["init-policy", "--human"],
                config_dir=config_dir,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        policy_path = config_dir / "policy.json"
        policy_path.write_text(
            json.dumps({"schema_version": 1, "max_items_per_run": 5}), encoding="utf-8"
        )
        os.chmod(policy_path, 0o600)
        assert load_policy(config_dir).max_items_per_run == 5

        assert (
            safe_clean.main(
                ["init-policy", "--human", "--overwrite"],
                config_dir=config_dir,
                stdin_isatty=lambda: True,
            )
            == 0
        )
        assert load_policy(config_dir).max_items_per_run == 20
        assert stat.S_IMODE(os.lstat(policy_path).st_mode) == 0o600
        assert [p.name for p in config_dir.iterdir()] == ["policy.json"]
