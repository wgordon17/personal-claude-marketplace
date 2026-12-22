"""Tests for review_rules.ingest.t3."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from review_rules import db
from review_rules.ingest import t3 as t3_mod
from review_rules.ingest.common import ingest_event, open_readonly_sqlite
from review_rules.ingest.t3 import ingest_t3


def _create_t3_db(db_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(db_path)
    c.executescript(
        """
        CREATE TABLE projection_projects (
            project_id TEXT PRIMARY KEY,
            workspace_root TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            project_id TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            role TEXT NOT NULL,
            streaming INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            thread_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    return c


def test_t3_ingest_filtering_backfill_and_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))

    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    t3_db = tmp_path / "statev2.sqlite"
    src = _create_t3_db(t3_db)
    try:
        src.execute(
            "INSERT INTO projection_projects VALUES ('proj-1', ?)",
            (str(workspace_dir),),
        )
        # Main thread: null worktreePath -> falls back to workspace_root; initially no PR
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-1', 'proj-1', ?)",
            (
                json.dumps(
                    {
                        "branch": "feat/t3",
                        "worktreePath": None,
                        "pullRequests": [],
                    }
                ),
            ),
        )
        # Fork thread: kept, has 2 provider sessions -> session_id stays t3:thr-fork
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-fork', 'proj-1', ?)",
            (
                json.dumps(
                    {
                        "branch": "HEAD",
                        "lineage": {"relationshipToParent": "fork"},
                        "pullRequests": [{"url": "https://github.com/org/repo/pull/99"}],
                    }
                ),
            ),
        )
        # Subagent thread: excluded
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-sub', 'proj-1', ?)",
            (
                json.dumps(
                    {
                        "lineage": {"relationshipToParent": "subagent"},
                    }
                ),
            ),
        )
        # Provider sessions
        prov_sql = (
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, 'claudeAgent', ?)"
        )
        src.execute(
            prov_sql,
            ("thr-1", json.dumps({"nativeThreadRef": {"nativeId": "cc-uuid-1"}})),
        )
        src.execute(
            prov_sql,
            ("thr-fork", json.dumps({"nativeThreadRef": {"nativeId": "cc-uuid-f1"}})),
        )
        src.execute(
            prov_sql,
            ("thr-fork", json.dumps({"nativeThreadRef": {"nativeId": "cc-uuid-f2"}})),
        )

        # Messages: web user (kept), mobile slash (kept), server user (excluded),
        # assistant (excluded), subagent user (excluded)
        # Note $.context must never be stored
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-web",
                "thr-1",
                "user",
                0,
                "2026-11-20T10:00:00Z",
                json.dumps(
                    {
                        "text": "Fix the ingest query",
                        "createdBy": "user",
                        "creationSource": "web",
                        "context": "SENSITIVE_CONTEXT_NEVER_STORE",
                    }
                ),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-fork",
                "thr-fork",
                "user",
                0,
                "2026-11-20T10:01:00Z",
                json.dumps(
                    {
                        "text": "/pr-review",
                        "createdBy": "user",
                        "creationSource": "mobile",
                    }
                ),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-server",
                "thr-1",
                "user",
                0,
                "2026-11-20T10:02:00Z",
                json.dumps(
                    {
                        "text": "Server generated",
                        "createdBy": "user",
                        "creationSource": "server",
                    }
                ),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-asst",
                "thr-1",
                "assistant",
                0,
                "2026-11-20T10:03:00Z",
                json.dumps({"text": "Done", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-sub",
                "thr-sub",
                "user",
                0,
                "2026-11-20T10:04:00Z",
                json.dumps({"text": "Subagent msg", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.commit()
    finally:
        src.close()

    conn = db.connect()
    try:
        stats1 = ingest_t3(conn, config={}, roots=[t3_db])
        assert stats1.files == 1
        assert stats1.kept == 2

        rows = conn.execute(
            "SELECT native_id, session_id, kind, cwd, branch, pr_url, text FROM events ORDER BY ts"
        ).fetchall()
        assert [
            (
                r["native_id"],
                r["session_id"],
                r["kind"],
                r["cwd"],
                r["branch"],
                r["pr_url"],
                r["text"],
            )
            for r in rows
        ] == [
            (
                "m-web",
                "cc-uuid-1",
                "prompt",
                str(workspace_dir),
                "feat/t3",
                None,
                "Fix the ingest query",
            ),
            (
                "m-fork",
                "t3:thr-fork",
                "slash",
                str(workspace_dir),
                None,
                "https://github.com/org/repo/pull/99",
                "/pr-review",
            ),
        ]
        assert "SENSITIVE_CONTEXT" not in " ".join(r["text"] for r in rows)

        # Also test merging a transcript from either of thr-fork's two sessions
        with db.transaction(conn):
            res = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "cc-fork-turn",
                    "session_id": "cc-uuid-f2",
                    "ts": "2026-11-20T10:01:02Z",
                    "kind": "slash",
                    "text": "/pr-review",
                },
            )
        assert res == "merged"

        # Second run: add PR link to thr-1 + add new message -> backfill + watermark
        src2 = sqlite3.connect(t3_db)
        try:
            src2.execute(
                "UPDATE orchestration_v2_projection_threads "
                "SET payload_json = ? WHERE thread_id = 'thr-1'",
                (
                    json.dumps(
                        {
                            "branch": "feat/t3",
                            "pullRequests": [{"url": "https://github.com/org/repo/pull/101"}],
                        }
                    ),
                ),
            )
            src2.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "m-web-2",
                    "thr-1",
                    "user",
                    0,
                    "2026-11-20T10:05:00Z",
                    json.dumps(
                        {"text": "Second turn", "createdBy": "user", "creationSource": "web"}
                    ),
                ),
            )
            src2.commit()
        finally:
            src2.close()

        stats2 = ingest_t3(conn, config={}, roots=[t3_db])
        assert stats2.read == 2
        assert stats2.kept == 1
        m_web = conn.execute("SELECT pr_url FROM events WHERE native_id = 'm-web'").fetchone()
        assert m_web["pr_url"] == "https://github.com/org/repo/pull/101"
    finally:
        conn.close()


def test_t3_ingest_retries_three_attempts_on_locked_or_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))

    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    t3_db = tmp_path / "statev2.sqlite"
    src = _create_t3_db(t3_db)
    try:
        src.execute("INSERT INTO projection_projects VALUES ('proj-1', ?)", (str(workspace_dir),))
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-1', 'proj-1', ?)",
            (json.dumps({"branch": "main"}),),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-1",
                "thr-1",
                "user",
                0,
                "2026-11-20T10:00:00Z",
                json.dumps({"text": "Retry success", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.commit()
    finally:
        src.close()

    sleeps: list[float] = []
    # Rebind the module's name rather than time.sleep itself: subprocess polls with the global
    # time.sleep while reaping the git child that repo resolution spawns.
    monkeypatch.setattr(t3_mod, "time", SimpleNamespace(sleep=sleeps.append))

    # Case 1: fails twice during SELECT on locked/busy OperationalError, succeeds on attempt 3
    attempts = 0
    closed_count = 0

    class _FlakyConn:
        def __init__(self, inner: sqlite3.Connection, fail: bool) -> None:
            self._inner = inner
            self._fail = fail

        def execute(self, sql: str, params: object = ()) -> sqlite3.Cursor:
            if self._fail:
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, params)  # type: ignore[arg-type]

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1
            self._inner.close()

    def _flaky_open(path: Path, *, immutable: bool = False, retries: int = 1) -> object:
        nonlocal attempts
        attempts += 1
        real_conn = open_readonly_sqlite(path, immutable=immutable, retries=retries)
        return _FlakyConn(real_conn, fail=(attempts < 3))

    monkeypatch.setattr(t3_mod, "open_readonly_sqlite", _flaky_open)

    conn = db.connect()
    try:
        stats1 = ingest_t3(conn, config={}, roots=[t3_db])
        assert attempts == 3
        assert closed_count == 3
        assert sleeps == [pytest.approx(0.05), pytest.approx(0.10)]
        assert stats1.files == 1
        assert stats1.kept == 1

        # Case 2: fails all 3 attempts -> skips gracefully without raising
        attempts_always_fail = 0
        sleeps.clear()

        def _always_busy(path: Path, *, immutable: bool = False, retries: int = 1) -> object:
            nonlocal attempts_always_fail
            attempts_always_fail += 1
            raise sqlite3.OperationalError("database is busy")

        monkeypatch.setattr(t3_mod, "open_readonly_sqlite", _always_busy)
        stats2 = ingest_t3(conn, config={}, roots=[t3_db])
        assert attempts_always_fail == 3
        assert sleeps == [pytest.approx(0.05), pytest.approx(0.10)]
        assert stats2.files == 0
        assert stats2.kept == 0
    finally:
        conn.close()


def test_t3_same_timestamp_tie_and_streaming_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_rules.ingest.common import get_watermark

    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))

    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    t3_db = tmp_path / "statev2.sqlite"
    src = _create_t3_db(t3_db)
    try:
        src.execute("INSERT INTO projection_projects VALUES ('proj-1', ?)", (str(workspace_dir),))
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-1', 'proj-1', ?)",
            (json.dumps({"branch": "main", "worktreePath": str(workspace_dir)}),),
        )
        # T1 finalized, T2 streaming=1, T3 finalized
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-t1",
                "thr-1",
                "user",
                0,
                "2026-11-20T10:00:00Z",
                json.dumps({"text": "Turn 1", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-t2-stream",
                "thr-1",
                "user",
                1,
                "2026-11-20T10:01:00Z",
                json.dumps(
                    {"text": "Turn 2 streaming", "createdBy": "user", "creationSource": "web"}
                ),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-t3",
                "thr-1",
                "user",
                0,
                "2026-11-20T10:02:00Z",
                json.dumps({"text": "Turn 3", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.commit()
    finally:
        src.close()

    conn = db.connect()
    try:
        stats1 = ingest_t3(conn, config={}, roots=[t3_db])
        assert stats1.kept == 2
        # Watermark must be capped strictly below T2 streaming floor (so 10:00:00Z, not 10:02:00Z)
        assert get_watermark(conn, str(t3_db)) == "2026-11-20T10:00:00Z"

        # Now add a same-timestamp tie at 10:00:00Z and finalize m-t2-stream
        src2 = sqlite3.connect(t3_db)
        try:
            src2.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "m-t1-tie",
                    "thr-1",
                    "user",
                    0,
                    "2026-11-20T10:00:00Z",
                    json.dumps(
                        {"text": "Turn 1 tie", "createdBy": "user", "creationSource": "web"}
                    ),
                ),
            )
            src2.execute(
                "UPDATE orchestration_v2_projection_messages SET streaming = 0 "
                "WHERE message_id = 'm-t2-stream'"
            )
            src2.commit()
        finally:
            src2.close()

        stats2 = ingest_t3(conn, config={}, roots=[t3_db])
        assert stats2.kept == 2
        assert get_watermark(conn, str(t3_db)) == "2026-11-20T10:02:00Z"
        native_ids = {r[0] for r in conn.execute("SELECT native_id FROM events").fetchall()}
        assert native_ids == {"m-t1", "m-t1-tie", "m-t2-stream", "m-t3"}
    finally:
        conn.close()


def test_t3_stale_worktree_fallback_multi_pr_and_stderr_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))

    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    stale_worktree = tmp_path / "deleted-worktree"  # intentionally absent

    t3_db = tmp_path / "statev2.sqlite"
    src = _create_t3_db(t3_db)
    try:
        src.execute("INSERT INTO projection_projects VALUES ('p1', ?)", (str(workspace_root),))
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-m', 'p1', ?)",
            (
                json.dumps(
                    {
                        "branch": "feat/multi-pr",
                        "worktreePath": str(stale_worktree),
                        "pullRequests": [
                            {"url": "https://github.com/org/repo/pull/10"},
                            {"url": "https://github.com/org/repo/pull/20"},
                        ],
                    }
                ),
            ),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-multi",
                "thr-m",
                "user",
                0,
                "2026-11-20T10:00:00Z",
                json.dumps(
                    {"text": "Check latest PR", "createdBy": "user", "creationSource": "web"}
                ),
            ),
        )
        src.commit()
    finally:
        src.close()

    # Corrupt/schema-missing DB to verify query-error warning prints to stderr, not stdout
    broken_db = tmp_path / "broken.sqlite"
    bconn = sqlite3.connect(broken_db)
    bconn.execute("CREATE TABLE unrelated (id INTEGER)")
    bconn.commit()
    bconn.close()

    conn = db.connect()
    try:
        stats = ingest_t3(conn, config={}, roots=[t3_db, broken_db])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "[t3] skipping" in captured.err
        assert stats.files == 1
        assert stats.kept == 1
        row = conn.execute("SELECT cwd, pr_url FROM events WHERE native_id = 'm-multi'").fetchone()
        assert row["cwd"] == str(workspace_root)
        assert row["pr_url"] == "https://github.com/org/repo/pull/20"
    finally:
        conn.close()


def test_t3_streaming_floor_ignores_subagent_and_non_user_streaming_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_rules.ingest.common import get_watermark

    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))

    t3_db = tmp_path / "statev2.sqlite"
    src = _create_t3_db(t3_db)
    try:
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-main', NULL, ?)",
            (json.dumps({"branch": "main"}),),
        )
        src.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('thr-sub', NULL, ?)",
            (json.dumps({"lineage": {"relationshipToParent": "subagent"}}),),
        )
        # Stuck streaming=1 row on a subagent thread older than main turn
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-sub-stuck",
                "thr-sub",
                "user",
                1,
                "2026-11-01T00:00:00Z",
                json.dumps(
                    {"text": "Subagent stuck", "createdBy": "user", "creationSource": "web"}
                ),
            ),
        )
        # Stuck streaming=1 row on main thread from server (non-human creationSource)
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-srv-stuck",
                "thr-main",
                "user",
                1,
                "2026-11-02T00:00:00Z",
                json.dumps(
                    {"text": "Server stuck", "createdBy": "server", "creationSource": "server"}
                ),
            ),
        )
        # Normal completed human message later on main thread
        src.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
            (
                "m-good",
                "thr-main",
                "user",
                0,
                "2026-11-20T10:00:00Z",
                json.dumps({"text": "Real turn", "createdBy": "user", "creationSource": "web"}),
            ),
        )
        src.commit()
    finally:
        src.close()

    conn = db.connect()
    try:
        stats = ingest_t3(conn, config={}, roots=[t3_db])
        assert stats.kept == 1
        assert get_watermark(conn, str(t3_db)) == "2026-11-20T10:00:00Z"
    finally:
        conn.close()
