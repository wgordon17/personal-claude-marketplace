"""Unit tests for review_rules.ingest.common."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from review_rules import db
from review_rules.ingest.common import (
    IngestStats,
    ingest_event,
    open_readonly_sqlite,
    read_incremental_jsonl_lines,
    upsert_thread_state,
)
from review_rules.paths import StoreInsecure


def _open_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))
    return db.connect()


def test_common_redaction_drop_not_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        stats = IngestStats(source="claude_code")
        # High-entropy mixed-alnum token (>=32 chars) triggers entropy drop
        high_entropy = "Xy9kLm2Pq8Rs4Tu7Vw1Za3Bc6De0Fg5Hj2Mn8"
        with db.transaction(conn):
            res = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "n1",
                    "session_id": "s1",
                    "ts": "2026-11-20T10:00:00Z",
                    "kind": "prompt",
                    "text": f"Here is a secret token {high_entropy}",
                },
                stats=stats,
            )
        assert res == "dropped"
        assert stats.dropped_by_redaction == 1
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        conn.close()


def test_common_same_source_prompts_within_120s_stay_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        prefix = "A" * 85
        with db.transaction(conn):
            r1 = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "u1",
                    "session_id": "sess-1",
                    "ts": "2026-11-20T10:00:00Z",
                    "kind": "prompt",
                    "text": prefix + " first",
                },
            )
            r2 = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "u2",
                    "session_id": "sess-1",
                    "ts": "2026-11-20T10:00:30Z",
                    "kind": "prompt",
                    "text": prefix + " second",
                },
            )
        assert r1 == "kept"
        assert r2 == "kept"
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
    finally:
        conn.close()


@pytest.mark.parametrize("hook_first", [True, False])
def test_common_hook_and_claude_code_merge_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_first: bool
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        hook_row = {
            "source": "hook",
            "native_id": "sess-1:h1",
            "session_id": "sess-1",
            "ts": "2026-11-20T10:00:00Z",
            "cwd": "/tmp/repo",
            "branch": "feat/x",
            "kind": "prompt",
            "text": "Fix the null check in parser",
        }
        cc_row = {
            "source": "claude_code",
            "native_id": "uuid-1",
            "session_id": "sess-1",
            "ts": "2026-11-20T10:00:02Z",
            "cwd": "/tmp/repo",
            "repo": "org/repo",
            "kind": "prompt",
            "text": "Fix the null check in parser",
        }
        first, second = (hook_row, cc_row) if hook_first else (cc_row, hook_row)
        with db.transaction(conn):
            assert ingest_event(conn, first) == "kept"
            assert ingest_event(conn, second) == "merged"

        rows = conn.execute("SELECT * FROM events").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["source"] == "claude_code"
        assert row["native_id"] == "uuid-1"
        assert row["branch"] == "feat/x"
        assert row["repo"] == "org/repo"
        alias = conn.execute(
            "SELECT event_id FROM event_aliases WHERE source = 'hook' AND native_id = 'sess-1:h1'"
        ).fetchone()
        assert alias is not None
        assert alias["event_id"] == row["event_id"]
    finally:
        conn.close()


@pytest.mark.parametrize("t3_first", [True, False])
def test_common_t3_and_claude_code_merge_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, t3_first: bool
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO t3_thread_sessions (thread_id, session_id) VALUES (?, ?)",
                ("thr1", "uuid1"),
            )
        t3_row = {
            "source": "t3",
            "native_id": "m1",
            "session_id": "t3:thr1",
            "ts": "2026-11-20T10:00:00Z",
            "pr_url": "https://github.com/org/repo/pull/42",
            "kind": "prompt",
            "text": "Check error handling in ingest",
        }
        cc_row = {
            "source": "claude_code",
            "native_id": "cc-u1",
            "session_id": "uuid1",
            "ts": "2026-11-20T10:00:05Z",
            "kind": "prompt",
            "text": "Check error handling in ingest",
        }
        first, second = (t3_row, cc_row) if t3_first else (cc_row, t3_row)
        with db.transaction(conn):
            assert ingest_event(conn, first) == "kept"
            assert ingest_event(conn, second) == "merged"

        row = conn.execute("SELECT * FROM events").fetchone()
        assert row["source"] == "claude_code"
        assert row["session_id"] == "uuid1"
        assert row["pr_url"] == "https://github.com/org/repo/pull/42"
    finally:
        conn.close()


@pytest.mark.parametrize("dg_first", [True, False])
def test_common_dev_guard_and_claude_code_answer_merge_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dg_first: bool
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        state = json.dumps({"file": "a.py", "category": "security", "description_snippet": "bad"})
        dg_row = {
            "source": "dev_guard",
            "native_id": "dg1",
            "session_id": "dg:/tmp/repo",
            "ts": "2026-11-20T12:00:00Z",
            "repo": "Org/Repo",
            "kind": "decision",
            "text": "Fix with strict validation",
            "thread_state": state,
        }
        cc_row = {
            "source": "claude_code",
            "native_id": "cc-ans-1",
            "session_id": "uuid1",
            "ts": "2026-11-20T12:01:00Z",
            "repo": "org/repo",
            "kind": "answer",
            "text": "Fix with strict validation",
        }
        first, second = (dg_row, cc_row) if dg_first else (cc_row, dg_row)
        with db.transaction(conn):
            assert ingest_event(conn, first) == "kept"
            assert ingest_event(conn, second) == "merged"

        row = conn.execute("SELECT * FROM events").fetchone()
        assert row["source"] == "claude_code"
        assert row["session_id"] == "uuid1"
        assert row["kind"] == "decision"
        assert row["thread_state"] == state
    finally:
        conn.close()


@pytest.mark.parametrize("hook_first", [True, False])
def test_common_unknown_author_class_sticky_against_claude_mem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_first: bool
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        hook_row = {
            "source": "hook",
            "native_id": "s1:h1",
            "session_id": "s1",
            "ts": "2026-11-20T10:00:00Z",
            "author_class": "unknown",
            "kind": "queued",
            "text": "Scheduled background prompt",
        }
        cm_row = {
            "source": "claude_mem",
            "native_id": "42",
            "session_id": "s1",
            "ts": "2026-11-20T10:00:05Z",
            "author_class": "owner",
            "kind": "prompt",
            "text": "Scheduled background prompt",
        }
        first, second = (hook_row, cm_row) if hook_first else (cm_row, hook_row)
        with db.transaction(conn):
            assert ingest_event(conn, first) == "kept"
            assert ingest_event(conn, second) == "merged"

        row = conn.execute("SELECT * FROM events").fetchone()
        assert row["author_class"] == "unknown"
    finally:
        conn.close()


def test_common_labelled_hook_row_preserves_event_labels_after_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "hook",
                    "native_id": "s1:h1",
                    "session_id": "s1",
                    "ts": "2026-11-20T10:00:00Z",
                    "kind": "prompt",
                    "text": "Always check lstat before open",
                },
            )
            ev_id = conn.execute("SELECT event_id FROM events").fetchone()[0]
            conn.execute(
                """
                INSERT INTO event_labels (
                    event_id, label, lesson, languages, paths, confidence,
                    model, prompt_version, labeled_at
                ) VALUES (
                    ?, 'preference', 'Check lstat', '["python"]', '[]', 0.9,
                    'm', 'v1', '2026-11-20T10:01:00Z'
                )
                """,
                (ev_id,),
            )
            res = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "cc-1",
                    "session_id": "s1",
                    "ts": "2026-11-20T10:00:01Z",
                    "kind": "prompt",
                    "text": "Always check lstat before open",
                },
            )
        assert res == "merged"
        row = conn.execute("SELECT event_id, source FROM events").fetchone()
        assert row["event_id"] == ev_id
        assert row["source"] == "claude_code"
        lbl = conn.execute("SELECT label FROM event_labels WHERE event_id = ?", (ev_id,)).fetchone()
        assert lbl["label"] == "preference"
    finally:
        conn.close()


def test_common_incremental_jsonl_partial_line_and_shrink_idempotence(tmp_path: Path) -> None:
    p = tmp_path / "transcript.jsonl"
    p.write_bytes(b'{"a":1}\n{"b":')
    lines, off1, _, _ = read_incremental_jsonl_lines(p, 0)
    assert lines == [b'{"a":1}']
    assert off1 == len(b'{"a":1}\n')

    # Complete the partial line
    p.write_bytes(b'{"a":1}\n{"b":2}\n')
    lines2, off2, _, _ = read_incremental_jsonl_lines(p, off1)
    assert lines2 == [b'{"b":2}']
    assert off2 == len(b'{"a":1}\n{"b":2}\n')

    # Shrink file -> resets offset to 0
    p.write_bytes(b'{"c":3}\n')
    lines3, off3, _, _ = read_incremental_jsonl_lines(p, off2)
    assert lines3 == [b'{"c":3}']
    assert off3 == len(b'{"c":3}\n')


def test_common_open_readonly_sqlite_special_chars_and_symlinks(tmp_path: Path) -> None:
    db_path = tmp_path / "weird?#%name.sqlite"
    c = sqlite3.connect(db_path)
    c.execute("CREATE TABLE t (x INTEGER)")
    c.execute("INSERT INTO t VALUES (1)")
    c.commit()
    c.close()

    ro = open_readonly_sqlite(db_path, immutable=True)
    try:
        assert ro.execute("SELECT x FROM t").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO t VALUES (2)")
    finally:
        ro.close()

    link = tmp_path / "link.sqlite"
    os.symlink(db_path, link)
    with pytest.raises(StoreInsecure):
        open_readonly_sqlite(link)


def test_common_upsert_thread_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "github",
                    "native_id": "gh-1",
                    "ts": "2026-11-20T10:00:00Z",
                    "kind": "review_comment",
                    "text": "Fix this",
                },
            )
            assert upsert_thread_state(conn, "github", "gh-1", "resolved") is True
            assert upsert_thread_state(conn, "github", "missing", "resolved") is False
        assert conn.execute("SELECT thread_state FROM events").fetchone()[0] == "resolved"
    finally:
        conn.close()
