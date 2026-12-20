"""Tests for review_rules.ingest.claude_code and cc-human-turns.jq parity."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from review_rules import db
from review_rules.ingest.claude_code import ingest_claude_code

_JQ_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ingest" / "cc-human-turns.jq"


def _build_cc_fixture_lines() -> list[str]:
    sys_open = "<" + "system-reminder>"
    sys_close = "</" + "system-reminder>"
    cmd_msg_open = "<" + "command-message>"
    cmd_msg_close = "</" + "command-message>"
    cmd_name_open = "<" + "command-name>"
    cmd_name_close = "</" + "command-name>"
    cmd_args_open = "<" + "command-args>"
    cmd_args_close = "</" + "command-args>"
    bash_open = "<" + "bash-input>"
    bash_close = "</" + "bash-input>"
    task_notif = "<" + "task-notification>done</" + "task-notification>"

    records: list[object] = [
        # 1. Normal prompt with system-reminder & HEAD gitBranch
        {
            "type": "user",
            "uuid": "u-prompt-1",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:00:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "HEAD",
            "message": {
                "role": "user",
                "content": f"{sys_open}ignore me{sys_close}Review the auth handler",
            },
        },
        # 2. Built-in command-name-first slash command without args
        {
            "type": "user",
            "uuid": "u-slash-builtin",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:01:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "main",
            "message": {
                "role": "user",
                "content": f"{cmd_name_open}/pr-review{cmd_name_close}",
            },
        },
        # 3. Plugin command-message-first slash command with args
        {
            "type": "user",
            "uuid": "u-slash-plugin",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:02:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "feat/x",
            "message": {
                "role": "user",
                "content": (
                    f"{cmd_msg_open}code-quality:fix{cmd_msg_close}\n"
                    f"{cmd_name_open}/fix{cmd_name_close}\n"
                    f"{cmd_args_open}  --all  {cmd_args_close}"
                ),
            },
        },
        # 4. Bash input
        {
            "type": "user",
            "uuid": "u-bash-1",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:03:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "feat/x",
            "message": {
                "role": "user",
                "content": f"{bash_open}git status{bash_close}",
            },
        },
        # 5. Queued human command attachment
        {
            "type": "attachment",
            "uuid": "u-queued-1",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:04:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "feat/x",
            "attachment": {
                "type": "queued_command",
                "prompt": "Run tests next",
                "origin": {"kind": "human"},
            },
        },
        # 6. queue-operation ignored
        {
            "type": "queue-operation",
            "operation": "enqueue",
            "timestamp": "2026-11-20T10:04:30Z",
            "content": "Should be ignored",
        },
        # 7. Noise & meta & sidechain & peer & system excluded
        {
            "type": "user",
            "uuid": "u-noise",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:05:00Z",
            "message": {"role": "user", "content": task_notif},
        },
        {
            "type": "user",
            "uuid": "u-meta",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:05:01Z",
            "isMeta": True,
            "message": {"role": "user", "content": "meta"},
        },
        {
            "type": "user",
            "uuid": "u-peer",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:05:02Z",
            "turnOrigin": "peer",
            "message": {"role": "user", "content": "peer message"},
        },
        # 8. viaT3 sdk prompt kept
        {
            "type": "user",
            "uuid": "u-sdk-1",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:06:00Z",
            "promptSource": "sdk",
            "message": {"role": "user", "content": [{"type": "text", "text": "From T3 SDK"}]},
        },
        # 9. AskUserQuestion single-select (option label skipped) + multi-select (mixed) + free-text
        {
            "type": "user",
            "uuid": "u-ask-1",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:07:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "feat/x",
            "toolUseResult": {
                "questions": [
                    {
                        "question": "Secret single question?",
                        "multiSelect": False,
                        "options": [{"label": "Yes"}, {"label": "No"}],
                    },
                    {
                        "question": "Secret multi question?",
                        "multiSelect": True,
                        "options": [{"label": "OptA"}, {"label": "OptB"}],
                    },
                    {
                        "question": "Secret free-text question?",
                        "multiSelect": False,
                        "options": [{"label": "Default"}],
                    },
                ],
                "answers": {
                    "Secret single question?": "Yes",
                    "Secret multi question?": "OptA, custom note",
                    "Secret free-text question?": "Use strict lstat checks",
                },
            },
        },
        # 10. Non-AskUserQuestion toolUseResult excerpt ignored
        {
            "type": "user",
            "uuid": "u-tool-excerpt",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:08:00Z",
            "toolUseResult": {"filePath": "foo.py", "content": "def f(): pass"},
            "message": {"role": "user", "content": "tool excerpt"},
        },
        # 11. origin: {"kind": null} treated as human (jq // "human" parity)
        {
            "type": "user",
            "uuid": "u-origin-null",
            "sessionId": "sess-1",
            "timestamp": "2026-11-20T10:09:00Z",
            "cwd": "/tmp/proj",
            "gitBranch": "feat/x",
            "origin": {"kind": None},
            "message": {"role": "user", "content": "Origin null turn"},
        },
    ]

    lines = [json.dumps(r) for r in records]
    # Insert malformed line mid-file
    lines.insert(4, "{not-valid-json")
    return lines


def test_claude_code_ingest_filters_and_ask_user_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))

    projects_root = tmp_path / "projects"
    proj_dir = projects_root / "repo-a"
    proj_dir.mkdir(parents=True)
    main_jsonl = proj_dir / "sess-1.jsonl"
    main_jsonl.write_text("\n".join(_build_cc_fixture_lines()) + "\n", encoding="utf-8")

    # Excluded files/dirs: subagents, t3code-claude-title, symlink
    sub_dir = proj_dir / "subagents"
    sub_dir.mkdir()
    (sub_dir / "sub.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u-sub",
                "sessionId": "s-sub",
                "timestamp": "2026-11-20T10:00:00Z",
                "message": {"role": "user", "content": "subagent turn"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    title_dir = projects_root / "t3code-claude-title-1"
    title_dir.mkdir()
    (title_dir / "title.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u-title",
                "sessionId": "s-title",
                "timestamp": "2026-11-20T10:00:00Z",
                "message": {"role": "user", "content": "title turn"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.symlink(main_jsonl, proj_dir / "symlinked.jsonl")

    conn = db.connect()
    try:
        stats = ingest_claude_code(conn, config={}, roots=[projects_root])
        assert stats.files == 1
        assert stats.skipped_malformed == 1

        rows = conn.execute(
            "SELECT native_id, kind, text, branch FROM events ORDER BY rowid"
        ).fetchall()
        got = [(r["native_id"], r["kind"], r["text"], r["branch"]) for r in rows]
        assert got == [
            ("u-prompt-1", "prompt", "Review the auth handler", None),
            ("u-slash-builtin", "slash", "/pr-review", "main"),
            ("u-slash-plugin", "slash", "/fix --all", "feat/x"),
            ("u-bash-1", "bash", "git status", "feat/x"),
            ("u-queued-1", "queued", "Run tests next", "feat/x"),
            ("u-sdk-1", "prompt", "From T3 SDK", None),
            ("u-ask-1:1", "answer", "custom note", "feat/x"),
            ("u-ask-1:2", "answer", "Use strict lstat checks", "feat/x"),
            ("u-origin-null", "prompt", "Origin null turn", "feat/x"),
        ]
        # Question text must never be stored
        all_text = " ".join(r["text"] for r in rows)
        assert "Secret single question" not in all_text
        assert "Secret multi question" not in all_text
        assert "Secret free-text question" not in all_text
    finally:
        conn.close()


def test_claude_code_jq_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jq_bin = shutil.which("jq")
    if jq_bin is None:
        pytest.skip("jq not installed")

    store = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store / "review.db"))

    projects_root = tmp_path / "projects"
    proj_dir = projects_root / "repo-a"
    proj_dir.mkdir(parents=True)
    jsonl_path = proj_dir / "sess-1.jsonl"
    raw_content = "\n".join(_build_cc_fixture_lines()) + "\n"
    jsonl_path.write_text(raw_content, encoding="utf-8")

    # Run jq filter
    p1 = subprocess.run(
        [jq_bin, "-cR", "fromjson? // empty"],
        input=raw_content,
        text=True,
        capture_output=True,
        check=True,
    )
    p2 = subprocess.run(
        [jq_bin, "-c", "-f", str(_JQ_FIXTURE)],
        input=p1.stdout,
        text=True,
        capture_output=True,
        check=True,
    )
    jq_tuples = [
        (obj["uuid"], obj["kind"], obj["text"])
        for line in p2.stdout.splitlines()
        if line.strip()
        for obj in [json.loads(line)]
    ]

    conn = db.connect()
    try:
        ingest_claude_code(conn, config={}, roots=[projects_root])
        py_rows = conn.execute(
            "SELECT native_id, kind, text FROM events WHERE kind != 'answer' ORDER BY rowid"
        ).fetchall()
        py_tuples = [(r["native_id"], r["kind"], r["text"]) for r in py_rows]
        assert py_tuples == jq_tuples
    finally:
        conn.close()


def test_claude_code_incremental_rerun_append_truncation_and_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))

    projects_root = tmp_path / "projects"
    proj_dir = projects_root / "repo-inc"
    proj_dir.mkdir(parents=True)
    jsonl_path = proj_dir / "sess-inc.jsonl"
    old_path = proj_dir / "sess-old.jsonl"

    def _turn(uid: str, text: str) -> str:
        return json.dumps(
            {
                "type": "user",
                "uuid": uid,
                "sessionId": "s-inc",
                "timestamp": "2026-11-20T10:00:00Z",
                "message": {"role": "user", "content": text},
            }
        )

    jsonl_path.write_text(_turn("u-1", "First turn") + "\n", encoding="utf-8")
    old_path.write_text(_turn("u-old", "Old turn") + "\n", encoding="utf-8")
    os.utime(old_path, (1577836800, 1577836800))  # 2020-01-01

    conn = db.connect()
    try:
        # 1. --since skips old-mtime file and ingests recent file
        st1 = ingest_claude_code(conn, config={}, roots=[projects_root], since="2026-01-01")
        assert st1.files == 1
        assert st1.kept == 1

        # 2. Unchanged re-run hits fast-skip (zero lines read)
        st2 = ingest_claude_code(conn, config={}, roots=[projects_root], since="2026-01-01")
        assert st2.read == 0
        assert st2.kept == 0

        # 3. Appending a new line ingests only the appended turn
        with jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(_turn("u-2", "Second turn") + "\n")
        st3 = ingest_claude_code(conn, config={}, roots=[projects_root], since="2026-01-01")
        assert st3.read == 1
        assert st3.kept == 1

        # 4. Truncating/replacing the file resets byte_offset and ingests the new content
        jsonl_path.write_text(_turn("u-3", "Reset") + "\n", encoding="utf-8")
        st4 = ingest_claude_code(conn, config={}, roots=[projects_root], since="2026-01-01")
        assert st4.read == 1
        assert st4.kept == 1

        ids = {r[0] for r in conn.execute("SELECT native_id FROM events").fetchall()}
        assert ids == {"u-1", "u-2", "u-3"}
    finally:
        conn.close()
