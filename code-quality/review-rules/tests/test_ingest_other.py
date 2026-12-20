"""Tests for omp, claude_mem, cursor, and dev_guard decisions ingest adapters."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from review_rules import db
from review_rules.ingest import decisions as decisions_mod
from review_rules.ingest.claude_mem import ingest_claude_mem
from review_rules.ingest.common import get_watermark, ingest_event
from review_rules.ingest.cursor import ingest_cursor
from review_rules.ingest.decisions import ingest_decisions
from review_rules.ingest.omp import ingest_omp


def _open_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))
    return db.connect()


def test_omp_ingest_filters_depth3_foreign_import_and_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        omp_root = tmp_path / "omp_sessions"
        s1 = omp_root / "proj-a"
        s1.mkdir(parents=True)
        # Depth-2 valid session with malformed line
        (s1 / "sess1.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": "omp-1",
                            "cwd": "/tmp/a",
                            "timestamp": "2026-11-20T10:00:00Z",
                        }
                    ),
                    "{malformed",
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m1",
                            "timestamp": "2026-11-20T10:00:01Z",
                            "message": {
                                "role": "user",
                                "attribution": "user",
                                "content": "Fix omp bug",
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "custom_message",
                            "id": "m2",
                            "timestamp": "2026-11-20T10:00:02Z",
                            "customType": "skill-prompt",
                            "details": {"name": "/pr-review", "args": "--no-fetch"},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        # Foreign session import -> skipped entirely
        (s1 / "foreign.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "omp-foreign", "cwd": "/tmp/a"}),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "mf1",
                            "timestamp": "2026-11-20T10:00:01Z",
                            "message": {
                                "role": "user",
                                "attribution": "user",
                                "content": "Should be skipped",
                            },
                        }
                    ),
                    json.dumps({"type": "custom_message", "customType": "foreign_session_import"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        # Depth-3 subagent -> skipped
        sub = s1 / "subagents"
        sub.mkdir()
        (sub / "sub.jsonl").write_text(
            json.dumps({"type": "session", "id": "omp-sub", "cwd": "/tmp/a"}) + "\n",
            encoding="utf-8",
        )

        stats = ingest_omp(conn, config={}, roots=[omp_root])
        assert stats.files == 2
        assert stats.skipped_malformed == 1
        assert stats.kept == 2
        rows = conn.execute("SELECT native_id, kind, text FROM events ORDER BY rowid").fetchall()
        assert [(r["native_id"], r["kind"], r["text"]) for r in rows] == [
            ("omp-1:m1", "prompt", "Fix omp bug"),
            ("omp-1:m2", "slash", "/pr-review --no-fetch"),
        ]
    finally:
        conn.close()


def test_omp_foreign_import_persists_watermark_and_skips_appended_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        omp_root = tmp_path / "omp_sessions"
        s1 = omp_root / "proj-a"
        s1.mkdir(parents=True)
        foreign_file = s1 / "foreign.jsonl"
        foreign_file.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "omp-foreign", "cwd": "/tmp/a"}),
                    json.dumps({"type": "custom_message", "customType": "foreign_session_import"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        stats1 = ingest_omp(conn, config={}, roots=[omp_root])
        assert stats1.kept == 0
        assert get_watermark(conn, str(foreign_file)) == "foreign_session_import"

        # Append a new user turn on a subsequent run -> must still be skipped
        with foreign_file.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "message",
                        "id": "mf-appended",
                        "timestamp": "2026-11-20T10:05:00Z",
                        "message": {
                            "role": "user",
                            "attribution": "user",
                            "content": "Appended foreign turn must be skipped",
                        },
                    }
                )
                + "\n"
            )

        stats2 = ingest_omp(conn, config={}, roots=[omp_root])
        assert stats2.read == 0
        assert stats2.kept == 0
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        conn.close()


def test_claude_mem_ingest_noise_and_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        cm_db = tmp_path / "claude-mem.db"
        c = sqlite3.connect(cm_db)
        c.executescript(
            """
            CREATE TABLE sdk_sessions (content_session_id TEXT PRIMARY KEY, project TEXT);
            CREATE TABLE user_prompts (
                id INTEGER PRIMARY KEY,
                content_session_id TEXT,
                prompt_text TEXT,
                created_at TEXT
            );
            """
        )
        sys_open = "<" + "system-reminder>"
        sys_close = "</" + "system-reminder>"
        c.execute("INSERT INTO sdk_sessions VALUES ('s1', 'my-slug')")
        c.execute(
            "INSERT INTO user_prompts VALUES (1, 's1', ?, '2026-11-20T10:00:00Z')",
            (f"{sys_open}drop{sys_close}Check SQLite queries",),
        )
        c.execute(
            "INSERT INTO user_prompts VALUES (2, 's1', 'Watchdog tick 123', '2026-11-20T10:01:00Z')"
        )
        c.execute(
            "INSERT INTO user_prompts VALUES (3, 's1', 'Swarm Phase 2', '2026-11-20T10:02:00Z')"
        )
        c.commit()
        c.close()

        stats = ingest_claude_mem(conn, config={}, roots=[cm_db])
        assert stats.kept == 1
        row = conn.execute("SELECT native_id, cwd, text FROM events").fetchone()
        assert row["native_id"] == "s1:1"
        assert row["cwd"] is None
        assert row["text"] == "Check SQLite queries"

        stats2 = ingest_claude_mem(conn, config={}, roots=[cm_db])
        assert stats2.read == 0
    finally:
        conn.close()


def test_cursor_ingest_composer_fallback_and_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        cur_db = tmp_path / "state.vscdb"
        c = sqlite3.connect(cur_db)
        c.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        c.execute(
            "INSERT INTO cursorDiskKV VALUES ('composerData:comp1', ?)",
            (json.dumps({"createdAt": 1700000000000}),),
        )
        c.execute(
            "INSERT INTO cursorDiskKV VALUES ('bubbleId:comp1:b1', ?)",
            (json.dumps({"type": 1, "text": "Refactor cursor adapter"}),),
        )
        c.execute(
            "INSERT INTO cursorDiskKV VALUES ('bubbleId:comp1:b2', ?)",
            (json.dumps({"type": 2, "text": "Assistant reply"}),),
        )
        c.commit()
        c.close()

        stats = ingest_cursor(conn, config={}, roots=[cur_db])
        assert stats.kept == 1
        row = conn.execute("SELECT native_id, session_id, ts, cwd, text FROM events").fetchone()
        assert row["native_id"] == "b1"
        assert row["session_id"] == "cursor:comp1"
        assert row["ts"] == "2023-11-14T22:13:20Z"
        assert row["cwd"] is None
        assert row["text"] == "Refactor cursor adapter"

        stats2 = ingest_cursor(conn, config={}, roots=[cur_db])
        assert stats2.read == 0
    finally:
        conn.close()


def test_decisions_ingest_security_redecision_and_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        walk_root = tmp_path / "ActiveProjects"
        repo_dir = walk_root / "my-repo"
        repo_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "remote",
                "add",
                "origin",
                "git@github.com:org/my-repo.git",
            ],
            check=True,
            capture_output=True,
        )

        # Untracked hack/review-decisions.json -> ingested
        hack_dir = repo_dir / "hack"
        hack_dir.mkdir()
        dec_file = hack_dir / "review-decisions.json"
        high_entropy = "Xy9kLm2Pq8Rs4Tu7Vw1Za3Bc6De0Fg5Hj2Mn8"
        dec_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-1",
                            "file": "src/auth.py",
                            "category": "security",
                            "description_snippet": f"Drop secret {high_entropy}",
                            "decision": "Fix with strict lstat",
                            "decided_at": "2026-11-20T12:00:00Z",
                        },
                        {
                            "fingerprint": "fp-defer",
                            "file": "src/b.py",
                            "category": "qa",
                            "description_snippet": "Minor",
                            "decision": "Defer",
                            "decided_at": "2026-11-20T12:00:00Z",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        # Tracked scratch/review-decisions.json -> skipped
        scratch_dir = repo_dir / "scratch"
        scratch_dir.mkdir()
        tracked_file = scratch_dir / "review-decisions.json"
        tracked_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-poison",
                            "file": "a.py",
                            "category": "security",
                            "description_snippet": "poison",
                            "decision": "Poisoned decision",
                            "decided_at": "2026-11-20T12:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "add", "scratch/review-decisions.json"],
            check=True,
            capture_output=True,
        )

        # Symlinked .local/review-decisions.json -> skipped
        local_dir = repo_dir / ".local"
        local_dir.mkdir()
        os.symlink(dec_file, local_dir / "review-decisions.json")

        stats = ingest_decisions(conn, config={}, roots=[walk_root])
        assert stats.files == 1
        assert stats.kept == 1

        row = conn.execute("SELECT * FROM events").fetchone()
        assert row["source"] == "dev_guard"
        assert row["kind"] == "decision"
        assert row["repo"] == "org/my-repo"
        state = json.loads(row["thread_state"])
        assert state["file"] == "src/auth.py"
        assert state["category"] == "security"
        assert state["description_snippet"] is None

        # Merge with matching claude_code answer -> preserves kind='decision' + thread_state
        with db.transaction(conn):
            res = ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "cc-ans-1",
                    "session_id": "cc-uuid-1",
                    "ts": "2026-11-20T12:01:00Z",
                    "repo": "org/my-repo",
                    "kind": "answer",
                    "text": "Fix with strict lstat",
                },
            )
        assert res == "merged"

        # Re-decide entry -> updates via event_aliases
        dec_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-1",
                            "file": "src/auth.py",
                            "category": "security",
                            "description_snippet": "Updated snippet",
                            "decision": "Updated fix decision",
                            "decided_at": "2026-11-20T13:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        stats2 = ingest_decisions(conn, config={}, roots=[walk_root])
        assert stats2.kept == 1
        updated = conn.execute("SELECT text, kind, thread_state FROM events").fetchone()
        assert updated["text"] == "Updated fix decision"
        assert updated["kind"] == "decision"
        assert json.loads(updated["thread_state"])["description_snippet"] == "Updated snippet"
    finally:
        conn.close()


def test_decisions_unexpected_git_exit_code_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        walk_root = tmp_path / "ActiveProjects"
        hack_dir = walk_root / "plain-dir" / "hack"
        hack_dir.mkdir(parents=True)
        (hack_dir / "review-decisions.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-1",
                            "file": "a.py",
                            "category": "security",
                            "description_snippet": "desc",
                            "decision": "Fix this",
                            "decided_at": "2026-11-20T12:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            decisions_mod.rules,
            "run_git",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                args=["git", "ls-files"], returncode=2, stdout="", stderr="unexpected error"
            ),
        )

        stats = ingest_decisions(conn, config={}, roots=[walk_root])
        assert stats.files == 0
        assert stats.kept == 0
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        conn.close()


def test_claude_mem_multi_db_overlapping_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        dbs: list[Path] = []
        for idx, sid in enumerate(("sess-a", "sess-b")):
            cm_db = tmp_path / f"db_{idx}" / "claude-mem.db"
            cm_db.parent.mkdir()
            c = sqlite3.connect(cm_db)
            c.executescript(
                """
                CREATE TABLE sdk_sessions (content_session_id TEXT PRIMARY KEY, project TEXT);
                CREATE TABLE user_prompts (
                    id INTEGER PRIMARY KEY,
                    content_session_id TEXT,
                    prompt_text TEXT,
                    created_at TEXT
                );
                """
            )
            c.execute("INSERT INTO sdk_sessions VALUES (?, 'proj')", (sid,))
            c.execute(
                "INSERT INTO user_prompts VALUES (1, ?, ?, '2026-11-20T10:00:00Z')",
                (sid, f"Prompt from {sid}"),
            )
            c.commit()
            c.close()
            dbs.append(cm_db)

        stats = ingest_claude_mem(conn, config={}, roots=dbs)
        assert stats.kept == 2
        native_ids = {r[0] for r in conn.execute("SELECT native_id FROM events").fetchall()}
        assert native_ids == {"sess-a:1", "sess-b:1"}
    finally:
        conn.close()


def test_decisions_git_ancestor_above_walk_root_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        # Outer dir has .git; walk_root is inside outer dir
        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / ".git").mkdir()
        walk_root = outer / "sub_root"
        hack_dir = walk_root / "hack"
        hack_dir.mkdir(parents=True)
        (hack_dir / "review-decisions.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-1",
                            "file": "a.py",
                            "category": "security",
                            "description_snippet": "desc",
                            "decision": "Fix this",
                            "decided_at": "2026-11-20T12:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            decisions_mod.rules,
            "run_git",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                args=["git", "ls-files"],
                returncode=128,
                stdout="",
                stderr="fatal: not a git repository",
            ),
        )
        stats = ingest_decisions(conn, config={}, roots=[walk_root])
        assert stats.files == 0
        assert stats.kept == 0
    finally:
        conn.close()


def test_cursor_nan_inf_overflow_and_invalid_json_handled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_rules.ingest.cursor import _normalize_cursor_ts

    assert _normalize_cursor_ts(float("nan"), 1700000000000) == "2023-11-14T22:13:20Z"
    assert _normalize_cursor_ts(float("inf"), None) is None
    assert _normalize_cursor_ts(1e20, None) is None

    conn = _open_store(tmp_path, monkeypatch)
    try:
        cur_db = tmp_path / "state.vscdb"
        c = sqlite3.connect(cur_db)
        c.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("INSERT INTO cursorDiskKV VALUES ('composerData:c1', '{bad')")
        c.execute("INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b1', '{bad')")
        c.execute(
            "INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b2', ?)",
            (json.dumps({"type": 1, "text": "Valid bubble", "createdAt": 1e20}),),
        )
        c.commit()
        c.close()

        stats = ingest_cursor(conn, config={}, roots=[cur_db])
        assert stats.skipped_malformed == 1
        assert stats.kept == 1
        assert conn.execute("SELECT ts FROM events").fetchone()[0] is None
    finally:
        conn.close()


def test_omp_header_skips_blank_malformed_and_supports_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from review_rules.ingest.omp import _read_session_header

    conn = _open_store(tmp_path, monkeypatch)
    try:
        omp_root = tmp_path / "omp_sessions"
        s1 = omp_root / "proj-a"
        s1.mkdir(parents=True)
        sess_file = s1 / "sess.jsonl"
        sess_file.write_text(
            "\n".join(
                [
                    "",
                    "{malformed-header",
                    json.dumps({"type": "session", "id": "omp-hdr", "cwd": "/tmp/hdr"}),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m1",
                            "timestamp": "2026-11-20T10:00:00Z",
                            "message": {
                                "role": "user",
                                "attribution": "user",
                                "content": "Turn 1",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        assert _read_session_header(sess_file) == ("omp-hdr", "/tmp/hdr")

        # Set mtime to 2020-01-01 -> skipped when --since 2026-01-01
        os.utime(sess_file, (1577836800, 1577836800))
        stats = ingest_omp(conn, config={}, roots=[omp_root], since="2026-01-01")
        assert stats.files == 0
        assert stats.kept == 0
    finally:
        conn.close()


def test_omp_incremental_append_list_content_and_foreign_truncation_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        omp_root = tmp_path / "omp_inc"
        sdir = omp_root / "proj-x"
        sdir.mkdir(parents=True)

        # 1. Normal session file with list-form content + later incremental append
        normal = sdir / "normal.jsonl"
        normal.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "omp-inc", "cwd": "/tmp/x"}),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m1",
                            "timestamp": "2026-11-20T10:00:00Z",
                            "message": {
                                "role": "user",
                                "attribution": "user",
                                "content": [
                                    {"type": "text", "text": "Part one"},
                                    {"type": "image", "data": "ignored"},
                                    {"type": "text", "text": "Part two"},
                                ],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        st1 = ingest_omp(conn, config={}, roots=[omp_root])
        assert st1.kept == 1

        with normal.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "message",
                        "id": "m2",
                        "timestamp": "2026-11-20T10:01:00Z",
                        "message": {
                            "role": "user",
                            "attribution": "user",
                            "content": "Appended turn",
                        },
                    }
                )
                + "\n"
            )
        st2 = ingest_omp(conn, config={}, roots=[omp_root])
        assert st2.read == 1
        assert st2.kept == 1

        # 2. foreign_session_import file truncated/replaced clears sticky watermark
        fpath = sdir / "foreign.jsonl"
        fpath.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "omp-f", "cwd": "/tmp/f"}),
                    json.dumps(
                        {
                            "type": "custom_message",
                            "id": "fi-1",
                            "customType": "foreign_session_import",
                            "padding": "X" * 200,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        st_f1 = ingest_omp(conn, config={}, roots=[omp_root])
        assert st_f1.kept == 0
        wm_before = conn.execute(
            "SELECT watermark FROM ingest_files WHERE path = ?", (str(fpath),)
        ).fetchone()[0]
        assert wm_before == "foreign_session_import"

        # Truncate to a shorter non-foreign session -> must reset watermark and ingest turn
        fpath.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "omp-fresh", "cwd": "/tmp/f"}),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "m-new",
                            "timestamp": "2026-11-20T10:05:00Z",
                            "message": {
                                "role": "user",
                                "attribution": "user",
                                "content": "Fresh",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        st_f2 = ingest_omp(conn, config={}, roots=[omp_root])
        assert st_f2.kept == 1
        wm_after = conn.execute(
            "SELECT watermark FROM ingest_files WHERE path = ?", (str(fpath),)
        ).fetchone()[0]
        assert wm_after is None

        rows = {
            r["native_id"]: r["text"]
            for r in conn.execute("SELECT native_id, text FROM events").fetchall()
        }
        assert rows["omp-inc:m1"] == "Part one\nPart two"
        assert rows["omp-inc:m2"] == "Appended turn"
        assert rows["omp-fresh:m-new"] == "Fresh"
    finally:
        conn.close()


def test_decisions_non_git_allow_path_and_symlink_intermediate_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        walk_root = tmp_path / "plain_workspace"

        # 1. Plain non-git directory (no .git ancestor anywhere inside tmp_path) is allowed
        plain_hack = walk_root / "my-project" / "hack"
        plain_hack.mkdir(parents=True)
        (plain_hack / "review-decisions.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-nongit",
                            "file": "a.py",
                            "line": 1,
                            "category": "QA",
                            "skill": "pr-review",
                            "decision": "Keep validation",
                            "description_snippet": "Check bounds",
                            "decided_at": "2026-11-20T10:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        # 2. Symlinked intermediate directory (hack -> real_dir) must be skipped
        real_dir = tmp_path / "external_real_hack"
        real_dir.mkdir(parents=True)
        (real_dir / "review-decisions.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "decisions": [
                        {
                            "fingerprint": "fp-symdir",
                            "file": "b.py",
                            "line": 2,
                            "category": "Security",
                            "skill": "pr-review",
                            "decision": "Must not ingest via symlinked dir",
                            "description_snippet": "Symlink dir",
                            "decided_at": "2026-11-20T10:01:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        sym_proj = walk_root / "sym-project"
        sym_proj.mkdir(parents=True)
        os.symlink(real_dir, sym_proj / "hack")

        stats = ingest_decisions(conn, config={}, roots=[walk_root])
        assert stats.kept == 1
        rows = conn.execute("SELECT text, cwd FROM events").fetchall()
        assert len(rows) == 1
        assert rows[0]["text"] == "Keep validation"
        assert rows[0]["cwd"] == str(walk_root / "my-project")
    finally:
        conn.close()


def test_cursor_composer_fallback_batches_over_500_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _open_store(tmp_path, monkeypatch)
    try:
        cur_db = tmp_path / "state_505.vscdb"
        c = sqlite3.connect(cur_db)
        c.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        base_ms = 1_763_632_800_000
        for idx in range(505):
            cid = f"c{idx:04d}"
            c.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                (f"composerData:{cid}", json.dumps({"createdAt": base_ms + idx * 1000})),
            )
            c.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                (f"bubbleId:{cid}:b{idx}", json.dumps({"type": 1, "text": f"Prompt {idx}"})),
            )
        c.commit()
        c.close()

        stats = ingest_cursor(conn, config={}, roots=[cur_db])
        assert stats.kept == 505
        ts_504 = conn.execute("SELECT ts FROM events WHERE session_id = 'cursor:c0504'").fetchone()[
            0
        ]
        assert ts_504 is not None
        assert ts_504.endswith("Z")
    finally:
        conn.close()
