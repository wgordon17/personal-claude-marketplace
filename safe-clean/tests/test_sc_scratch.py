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
    mark_session_ended,
    mint_capability,
    upsert_session,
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
        with pytest.raises(OSError):
            safe_remove_scratch_dir(
                scratch_root, "sess_stage", entry_id, open_paths_fn=swap_during_post_check
            )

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
        orphan = deleting_dir / "sc-deadbeef0001-12345678"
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
        assert "would_remove_orphan sc-deadbeef0001-12345678" in out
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
        orphan = scratch_root / DELETING_DIR_NAME / "sc-343434343434-aaaa"
        orphan.mkdir(parents=True)
        (orphan / "a.txt").write_text("x", encoding="utf-8")
        ofd = os.open(str(orphan), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        lfd = acquire_lease(ofd)
        try:
            results = sweep_orphaned_deleting(scratch_root, dry_run=False, open_paths_fn=set)
            assert any(r["status"] == "skipped" for r in results)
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
