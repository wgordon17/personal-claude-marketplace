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


def test_merge_excludes_existing_alias_and_picks_closest_in_time_and_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            # Two claude_code events with same text at T=10:00:00 and T=10:01:00
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-1",
                        "session_id": "s1",
                        "ts": "2026-11-20T10:00:00Z",
                        "kind": "prompt",
                        "text": "Repeated prompt",
                    },
                )
                == "kept"
            )
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-2",
                        "session_id": "s1",
                        "ts": "2026-11-20T10:01:00Z",
                        "kind": "prompt",
                        "text": "Repeated prompt",
                    },
                )
                == "kept"
            )
            # Incoming hook event at 10:00:55 -> closest to cc-2 (5s vs 55s)
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "hook",
                        "native_id": "hk-near-2",
                        "session_id": "s1",
                        "ts": "2026-11-20T10:00:55Z",
                        "kind": "prompt",
                        "text": "Repeated prompt",
                    },
                )
                == "merged"
            )
            # Second hook event at 10:00:58 -> cc-2 already has a 'hook' alias, so merges into cc-1
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "hook",
                        "native_id": "hk-near-1",
                        "session_id": "s1",
                        "ts": "2026-11-20T10:00:58Z",
                        "kind": "prompt",
                        "text": "Repeated prompt",
                    },
                )
                == "merged"
            )
            # Third hook event > 120s away from both -> NOT merged, kept as separate event
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "hook",
                        "native_id": "hk-far",
                        "session_id": "s1",
                        "ts": "2026-11-20T10:10:00Z",
                        "kind": "prompt",
                        "text": "Repeated prompt",
                    },
                )
                == "kept"
            )

        aliases = {
            r["native_id"]: r["event_id"]
            for r in conn.execute("SELECT native_id, event_id FROM event_aliases").fetchall()
        }
        cc1_id = conn.execute("SELECT event_id FROM events WHERE native_id = 'cc-1'").fetchone()[0]
        cc2_id = conn.execute("SELECT event_id FROM events WHERE native_id = 'cc-2'").fetchone()[0]
        assert aliases["hk-near-2"] == cc2_id
        assert aliases["hk-near-1"] == cc1_id
    finally:
        conn.close()


def test_ingest_event_converts_pasted_content_and_preserves_ts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        big_paste = "\n".join(f"log line {i}" for i in range(300))
        raw = (
            f"Check this log:\n<pasted_content id='1'>\n{big_paste}\n</pasted_content>\n"
            "Why did it fail?"
        )
        with db.transaction(conn):
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-paste",
                        "session_id": "s-paste",
                        "ts": None,
                        "kind": "prompt",
                        "text": raw,
                    },
                )
                == "kept"
            )
            # Lower-priority hook with ts fills missing ts on winner
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "hook",
                        "native_id": "hk-paste",
                        "session_id": "s-paste",
                        "ts": "2026-11-20T10:00:00Z",
                        "kind": "prompt",
                        "text": raw,
                    },
                )
                == "merged"
            )
        row = conn.execute("SELECT text, ts FROM events").fetchone()
        assert "[PASTE: 280 more lines truncated]" in row["text"]
        assert row["ts"] == "2026-11-20T10:00:00Z"
    finally:
        conn.close()


def test_set_file_state_monotonic_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_rules.ingest.common import get_file_state, set_file_state

    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            set_file_state(
                conn,
                path="/tmp/f.jsonl",
                source="omp",
                byte_offset=500,
                watermark="foreign_session_import",
            )
            # Normal call with smaller offset & None watermark must NOT regress or wipe
            set_file_state(
                conn,
                path="/tmp/f.jsonl",
                source="omp",
                byte_offset=100,
                watermark=None,
            )
        assert get_file_state(conn, "/tmp/f.jsonl") == (500, "foreign_session_import")

        with db.transaction(conn):
            set_file_state(
                conn,
                path="/tmp/f.jsonl",
                source="omp",
                byte_offset=42,
                watermark=None,
                reset=True,
            )
        assert get_file_state(conn, "/tmp/f.jsonl") == (42, None)
    finally:
        conn.close()


def test_dev_guard_redecision_then_new_claude_code_answer_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-1",
                        "session_id": "dg:/repo",
                        "ts": "2026-11-20T10:00:00Z",
                        "repo": "org/repo",
                        "kind": "decision",
                        "text": "Fix first",
                        "thread_state": '{"file":"a.py"}',
                    },
                    allow_redecision=True,
                )
                == "kept"
            )
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-ans-1",
                        "session_id": "cc-s1",
                        "ts": "2026-11-20T10:01:00Z",
                        "repo": "org/repo",
                        "kind": "answer",
                        "text": "Fix first",
                    },
                )
                == "merged"
            )
            # Re-decide via dev_guard with new text
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-1",
                        "session_id": "dg:/repo",
                        "ts": "2026-11-20T10:05:00Z",
                        "repo": "org/repo",
                        "kind": "decision",
                        "text": "Fix second",
                        "thread_state": '{"file":"b.py"}',
                    },
                    allow_redecision=True,
                )
                == "kept"
            )
            # New claude_code answer matching updated decision text must merge cleanly
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-ans-2",
                        "session_id": "cc-s2",
                        "ts": "2026-11-20T10:06:00Z",
                        "repo": "org/repo",
                        "kind": "answer",
                        "text": "Fix second",
                    },
                )
                == "merged"
            )

        ev = conn.execute("SELECT native_id, kind, thread_state FROM events").fetchone()
        assert ev["native_id"] == "cc-ans-2"
        assert ev["kind"] == "decision"
        assert ev["thread_state"] == '{"file":"b.py"}'
        aliases = {
            (r["source"], r["native_id"])
            for r in conn.execute("SELECT source, native_id FROM event_aliases").fetchall()
        }
        assert ("dev_guard", "dg-1") in aliases
        assert ("claude_code", "cc-ans-1") in aliases
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("cc_ts", "expected_status", "expected_count"),
    [
        ("2026-11-20T10:01:30Z", "merged", 1),  # delta = 90s <= 120s
        ("2026-11-20T10:03:00Z", "kept", 2),  # delta = 180s > 120s
        (None, "kept", 2),  # missing timestamp disables prefix fuzzy merge
    ],
)
def test_common_cross_source_prefix_fuzzy_merge_window_and_missing_ts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cc_ts: str | None,
    expected_status: str,
    expected_count: int,
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        prefix = "A" * 85
        with db.transaction(conn):
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "hook",
                        "native_id": "s-pfx:1",
                        "session_id": "s-pfx",
                        "ts": "2026-11-20T10:00:00Z",
                        "kind": "prompt",
                        "text": f"{prefix} hook-truncated-tail",
                    },
                )
                == "kept"
            )
            conn.execute(
                "INSERT INTO event_labels (event_id, label, prompt_version, labeled_at) "
                "SELECT event_id, 'noise', 'v1', '2026-11-20T10:00:01Z' FROM events"
            )
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-pfx-1",
                        "session_id": "s-pfx",
                        "ts": cc_ts,
                        "kind": "prompt",
                        "text": f"{prefix} transcript-different-tail",
                    },
                )
                == expected_status
            )
        rows = conn.execute("SELECT source, native_id FROM events").fetchall()
        assert len(rows) == expected_count
        if expected_status == "merged":
            assert rows[0]["source"] == "claude_code"
            assert rows[0]["native_id"] == "cc-pfx-1"
        # The merge replaced the text that the label described.
        labels = conn.execute("SELECT COUNT(*) FROM event_labels").fetchone()[0]
        assert labels == (0 if expected_status == "merged" else 1)
    finally:
        conn.close()


def test_stream_incremental_jsonl_multichunk_crlf_and_early_stop(tmp_path: Path) -> None:
    from review_rules.ingest.common import stream_incremental_jsonl_lines

    # 1. Line exceeding 65,536-byte read chunk boundary + second line
    big_path = tmp_path / "big.jsonl"
    big_line = b"x" * 70_000
    second_line = b"after-big"
    big_path.write_bytes(big_line + b"\n" + second_line + b"\npartial")
    collected_big: list[bytes] = []
    emitted, off_big, size_big, _ = stream_incremental_jsonl_lines(
        big_path, 0, lambda line: collected_big.append(line)
    )
    assert emitted == 2
    assert collected_big == [big_line, second_line]
    assert off_big == len(big_line) + 1 + len(second_line) + 1
    assert size_big == off_big + len(b"partial")

    # 2. CRLF endings strip trailing \r while advancing offset past \r\n
    crlf_path = tmp_path / "crlf.jsonl"
    crlf_path.write_bytes(b"line1\r\nline2\r\n")
    collected_crlf: list[bytes] = []
    emitted2, off_crlf, _, _ = stream_incremental_jsonl_lines(
        crlf_path, 0, lambda line: collected_crlf.append(line)
    )
    assert emitted2 == 2
    assert collected_crlf == [b"line1", b"line2"]
    assert off_crlf == len(b"line1\r\nline2\r\n")
    with crlf_path.open("ab") as fh:
        fh.write(b"line3\r\n")
    collected_crlf2: list[bytes] = []
    emitted3, off_crlf2, _, _ = stream_incremental_jsonl_lines(
        crlf_path, off_crlf, lambda line: collected_crlf2.append(line)
    )
    assert emitted3 == 1
    assert collected_crlf2 == [b"line3"]
    assert off_crlf2 == len(b"line1\r\nline2\r\nline3\r\n")

    # 3. Early stop (on_line returning False) stops immediately with exact offset
    stop_path = tmp_path / "stop.jsonl"
    stop_path.write_bytes(b"one\ntwo\nthree\n")
    seen_stop: list[bytes] = []

    def _stop_on_second(line: bytes) -> bool:
        seen_stop.append(line)
        return len(seen_stop) < 2

    emitted_s, off_s, _, _ = stream_incremental_jsonl_lines(stop_path, 0, _stop_on_second)
    assert emitted_s == 2
    assert seen_stop == [b"one", b"two"]
    assert off_s == len(b"one\ntwo\n")


def test_unrelated_claude_code_answer_does_not_hijack_paired_dev_guard_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        with db.transaction(conn):
            # Pair dg-1 and cc-1 in sess-1
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-1",
                        "session_id": "dg:/repo",
                        "ts": "2026-11-20T10:00:00Z",
                        "repo": "org/repo",
                        "kind": "decision",
                        "text": "Use strict mode",
                        "thread_state": '{"file":"a.py"}',
                    },
                    allow_redecision=True,
                )
                == "kept"
            )
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-1",
                        "session_id": "sess-1",
                        "ts": "2026-11-20T10:00:05Z",
                        "repo": "org/repo",
                        "kind": "answer",
                        "text": "Use strict mode",
                    },
                )
                == "merged"
            )
            # 2 hours later in sess-2, another answer with the same custom text must NOT hijack E1
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "claude_code",
                        "native_id": "cc-2",
                        "session_id": "sess-2",
                        "ts": "2026-11-20T12:00:00Z",
                        "repo": "org/repo",
                        "kind": "answer",
                        "text": "Use strict mode",
                    },
                )
                == "kept"
            )
            # And dg-2 pairs cleanly with cc-2 instead of staying orphaned
            assert (
                ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-2",
                        "session_id": "dg:/repo",
                        "ts": "2026-11-20T12:00:05Z",
                        "repo": "org/repo",
                        "kind": "decision",
                        "text": "Use strict mode",
                        "thread_state": '{"file":"b.py"}',
                    },
                    allow_redecision=True,
                )
                == "merged"
            )

        rows = conn.execute(
            "SELECT native_id, session_id, kind, thread_state FROM events ORDER BY rowid"
        ).fetchall()
        assert len(rows) == 2
        assert (rows[0]["native_id"], rows[0]["session_id"], rows[0]["thread_state"]) == (
            "cc-1",
            "sess-1",
            '{"file":"a.py"}',
        )
        assert (rows[1]["native_id"], rows[1]["session_id"], rows[1]["thread_state"]) == (
            "cc-2",
            "sess-2",
            '{"file":"b.py"}',
        )
    finally:
        conn.close()


def test_discover_depth2_jsonl_files_skips_unreadable_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from review_rules.ingest.common import discover_depth2_jsonl_files

    root = tmp_path / "projects"
    good = root / "good"
    gone = root / "vanished"
    good.mkdir(parents=True)
    gone.mkdir(parents=True)
    (good / "a.jsonl").write_text("{}\n", encoding="utf-8")

    real_scandir = os.scandir

    def _flaky_scandir(path: object) -> object:
        if str(path) == str(gone):
            raise FileNotFoundError("removed concurrently")
        return real_scandir(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "scandir", _flaky_scandir)
    found = discover_depth2_jsonl_files([root])
    assert found == [good / "a.jsonl"]
