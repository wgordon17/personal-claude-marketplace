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
    _db_path, _spool_path = _setup_store(tmp_path, monkeypatch)
    empty_root = tmp_path / "empty_root"
    empty_root.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "fake_home"))

    rc = cli.main(["ingest", "all", "--root", str(empty_root)])
    assert rc == 0
    out = capsys.readouterr().out
    for src in ("claude_code", "t3", "claude_mem", "omp", "cursor", "dev_guard", "hook"):
        assert src in out
