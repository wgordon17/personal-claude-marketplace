"""Tests for review_rules.ingest.spool and `review-rules ingest all` CLI."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from review_rules import cli, db
from review_rules.ingest.spool import ingest_spool
from review_rules.paths import StoreInsecure


def _setup_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    store = tmp_path / "store"
    db_path = store / "review.db"
    spool_path = store / "spool.jsonl"
    monkeypatch.setenv("REVIEW_RULES_DB", str(db_path))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(spool_path))
    conn = db.connect()
    conn.close()
    return db_path, spool_path


def test_spool_drain_resolves_repo_and_preserves_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db_path, spool_path = _setup_store(tmp_path, monkeypatch)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "add", "origin", "git@github.com:org/app.git"],
        check=True,
        capture_output=True,
    )

    lines = [
        json.dumps(
            {
                "source": "hook",
                "native_id": "s1:p1",
                "session_id": "s1",
                "ts": "2026-11-20T10:00:00Z",
                "cwd": str(repo_dir),
                "branch": "feat/spool",
                "author_class": "unknown",
                "kind": "queued",
                "text": "Queued task prompt",
            }
        ),
        json.dumps(
            {
                "source": "claude_code",
                "native_id": "spoof",
                "session_id": "s1",
                "ts": "2026-11-20T10:00:00Z",
                "author_class": "owner",
                "kind": "prompt",
                "text": "spoof",
            }
        ),
        "{bad-json",
    ]
    spool_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(spool_path, 0o600)

    conn = db.connect()
    try:
        stats = ingest_spool(conn, config={})
        assert stats.kept == 1
        assert stats.skipped_malformed == 2
        assert not spool_path.exists()
        assert not (spool_path.with_name("spool.jsonl.draining")).exists()

        row = conn.execute("SELECT repo, branch, author_class, kind, text FROM events").fetchone()
        assert row["repo"] == "org/app"
        assert row["branch"] == "feat/spool"
        assert row["author_class"] == "unknown"
        assert row["kind"] == "queued"
        assert row["text"] == "Queued task prompt"
    finally:
        conn.close()


def test_spool_interrupted_draining_recovery_without_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db_path, spool_path = _setup_store(tmp_path, monkeypatch)
    draining_path = spool_path.with_name("spool.jsonl.draining")

    draining_path.write_text(
        json.dumps(
            {
                "source": "hook",
                "native_id": "s1:old",
                "session_id": "s1",
                "ts": "2026-11-20T09:00:00Z",
                "author_class": "owner",
                "kind": "prompt",
                "text": "From interrupted drain",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(draining_path, 0o600)

    spool_path.write_text(
        json.dumps(
            {
                "source": "hook",
                "native_id": "s1:new",
                "session_id": "s1",
                "ts": "2026-11-20T10:00:00Z",
                "author_class": "owner",
                "kind": "prompt",
                "text": "From new spool",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(spool_path, 0o600)

    conn = db.connect()
    try:
        stats = ingest_spool(conn, config={})
        assert stats.kept == 2
        assert not draining_path.exists()
        assert not spool_path.exists()
    finally:
        conn.close()


def test_spool_refuses_insecure_mode_and_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db_path, spool_path = _setup_store(tmp_path, monkeypatch)
    spool_path.write_text("{}", encoding="utf-8")
    os.chmod(spool_path, 0o644)

    conn = db.connect()
    try:
        with pytest.raises(StoreInsecure):
            ingest_spool(conn, config={})

        spool_path.unlink()
        target = tmp_path / "real.jsonl"
        target.write_text("{}", encoding="utf-8")
        os.symlink(target, spool_path)
        with pytest.raises(StoreInsecure):
            ingest_spool(conn, config={})
    finally:
        conn.close()


def test_cli_ingest_all_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _spool_path = _setup_store(tmp_path, monkeypatch)
    cfg_path = db_path.parent / "config.toml"
    cfg_path.write_text("github_orgs = []\n", encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    monkeypatch.setenv("REVIEW_RULES_CONFIG", str(cfg_path))
    empty_root = tmp_path / "empty_root"
    empty_root.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "fake_home"))

    rc = cli.main(["ingest", "all", "--root", str(empty_root)])
    assert rc == 0
    out = capsys.readouterr().out
    for src in ("claude_code", "t3", "claude_mem", "omp", "cursor", "dev_guard", "github", "hook"):
        assert src in out
    assert out.index("github") < out.index("hook")


def test_cli_ingest_invalid_since_exits_2() -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["ingest", "all", "--since", "2026-02-30"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info2:
        cli.main(["ingest", "all", "--since", "2026-W01-1"])
    assert exc_info2.value.code == 2


def test_spool_lock_and_drain_lock_created_0600_and_rejects_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    _db_path, spool_path = _setup_store(tmp_path, monkeypatch)
    spool_path.write_text(
        json.dumps(
            {
                "source": "hook",
                "native_id": "s1:p1",
                "session_id": "s1",
                "ts": "2026-11-20T10:00:00Z",
                "author_class": "owner",
                "kind": "prompt",
                "text": "Lock test",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(spool_path, 0o600)

    conn = db.connect()
    try:
        stats = ingest_spool(conn, config={})
        assert stats.kept == 1
        for lock_name in ("spool.lock", "spool.drain.lock"):
            lp = spool_path.with_name(lock_name)
            assert lp.is_file()
            assert stat.S_IMODE(os.lstat(lp).st_mode) == 0o600

        # Symlinked spool.drain.lock must raise StoreInsecure
        drain_lock = spool_path.with_name("spool.drain.lock")
        drain_lock.unlink()
        target = tmp_path / "target_lock"
        target.write_text("", encoding="utf-8")
        os.symlink(target, drain_lock)
        spool_path.write_text(
            json.dumps(
                {
                    "source": "hook",
                    "native_id": "s1:p2",
                    "session_id": "s1",
                    "ts": "2026-11-20T10:00:00Z",
                    "author_class": "owner",
                    "kind": "prompt",
                    "text": "Lock test 2",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(spool_path, 0o600)
        with pytest.raises(StoreInsecure):
            ingest_spool(conn, config={})
    finally:
        conn.close()


def test_spool_refuses_insecure_draining_and_spool_lock_and_rejects_invalid_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Insecure (0644 and symlink) spool.jsonl.draining raises StoreInsecure
    for mode_kind in ("world_readable", "symlink"):
        sub = tmp_path / f"draining_{mode_kind}"
        _db_path, spool_path = _setup_store(sub, monkeypatch)
        draining = spool_path.with_name("spool.jsonl.draining")
        if mode_kind == "world_readable":
            draining.write_text("{}\n", encoding="utf-8")
            os.chmod(draining, 0o644)
        else:
            target = sub / "target_draining"
            target.write_text("{}\n", encoding="utf-8")
            os.symlink(target, draining)
        conn = db.connect()
        try:
            with pytest.raises(StoreInsecure):
                ingest_spool(conn, config={})
        finally:
            conn.close()

    # 2. Symlinked spool.lock raises StoreInsecure
    sub_lock = tmp_path / "spool_lock_sym"
    _db_path2, spool_path2 = _setup_store(sub_lock, monkeypatch)
    spool_path2.write_text("{}\n", encoding="utf-8")
    os.chmod(spool_path2, 0o600)
    target_lock = sub_lock / "target_spool_lock"
    target_lock.write_text("", encoding="utf-8")
    os.symlink(target_lock, spool_path2.with_name("spool.lock"))
    conn2 = db.connect()
    try:
        with pytest.raises(StoreInsecure):
            ingest_spool(conn2, config={})
    finally:
        conn2.close()

    # 3. Invalid row fields in spool.jsonl are counted as malformed and skipped
    sub_rows = tmp_path / "invalid_rows"
    _db_path3, spool_path3 = _setup_store(sub_rows, monkeypatch)
    base_row = {
        "source": "hook",
        "native_id": "s1:p1",
        "session_id": "s1",
        "ts": "2026-11-20T10:00:00Z",
        "author_class": "owner",
        "kind": "prompt",
        "text": "Valid text",
    }
    bad_rows: list[object] = [
        ["not-a-dict"],
        {**base_row, "author_class": "member"},
        {**base_row, "kind": "bash"},
        {**base_row, "native_id": "   "},
        {**base_row, "session_id": ""},
        {**base_row, "ts": 12345},
        {**base_row, "text": ""},
    ]
    spool_path3.write_text(
        "\n".join(json.dumps(r) for r in [*bad_rows, base_row]) + "\n",
        encoding="utf-8",
    )
    os.chmod(spool_path3, 0o600)
    conn3 = db.connect()
    try:
        stats = ingest_spool(conn3, config={})
        assert stats.skipped_malformed == len(bad_rows)
        assert stats.kept == 1
    finally:
        conn3.close()
