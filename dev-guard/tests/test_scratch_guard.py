"""Tests for `dev-guard/hooks/scratch_guard.py` and its hook wiring.

Covers unit behavior and end-to-end PreToolUse / SessionEnd execution through
`dev-guard/hooks/tool-selection-guard.py` using isolated temporary HOME directories
and SQLite databases. Never touches live user state or deletes real files.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
SCRIPT = HOOKS / "tool-selection-guard.py"

SCHEMA_SQL = """
CREATE TABLE scratch_entries (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT,
    label TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active', 'session_ended', 'removed'))
);
CREATE TABLE capability_tokens (
    token TEXT PRIMARY KEY,
    op TEXT NOT NULL,
    target_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    thread_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT
);
CREATE TABLE dry_run_plans (
    plan_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    items_json TEXT NOT NULL
);
PRAGMA user_version = 1;
"""


def _init_scratch_db(fake_home: Path, *, user_version: int = 1) -> Path:
    state_dir = fake_home / ".local" / "share" / "safe-clean"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    db_path = state_dir / "scratch.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA_SQL)
        if user_version != 1:
            conn.execute(f"PRAGMA user_version = {user_version}")
        conn.commit()
    finally:
        conn.close()
    os.chmod(db_path, 0o600)
    return db_path


def _seed_entry(
    db_path: Path,
    *,
    entry_id: str,
    session_id: str,
    state: str = "active",
    label: str = "work",
    thread_id: str | None = None,
    canonical_path: str | None = None,
    expires_at: str = "2026-12-31T00:00:00.000000Z",
) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        path = canonical_path or f"/fake/home/.cache/agent-scratch/{session_id}/{entry_id}"
        conn.execute(
            """
            INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
            VALUES (?, ?, '2026-12-29T00:00:00.000000Z', ?)
            ON CONFLICT(session_id) DO UPDATE SET ended_at = excluded.ended_at
            """,
            (
                session_id,
                thread_id,
                "2026-12-29T01:00:00.000000Z" if state == "session_ended" else None,
            ),
        )
        conn.execute(
            """
            INSERT INTO scratch_entries
                (id, session_id, thread_id, label, canonical_path, created_at, expires_at, state)
            VALUES (?, ?, ?, ?, ?, '2026-12-29T00:00:00.000000Z', ?, ?)
            """,
            (entry_id, session_id, thread_id, label, path, expires_at, state),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def hook_env(tmp_path: Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    config = tmp_path / "dev-guard.json"
    config.write_text(json.dumps({"command_rules": []}))
    guard_db = tmp_path / "guard.db"

    def _run(
        tool_input: dict[str, object],
        *,
        session_id: str | None = "sess-alpha-1",
        extra_env: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("T3CODE_THREAD_ID", None)
        env.update(
            {
                "HOME": str(fake_home),
                "GUARD_DB_PATH": str(guard_db),
                "GUARD_LOG_LEVEL": "all",
                "DEV_GUARD_CONFIG": str(config),
                "COMMAND_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
                "URL_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
                "RTK_DISABLED": "1",
            }
        )
        if extra_env:
            env.update(extra_env)
        payload: dict[str, object] = {
            "tool_name": "Bash",
            "tool_input": tool_input,
            "permission_mode": "auto",
        }
        if session_id is not None:
            payload["session_id"] = session_id
        cmd = [sys.executable, str(SCRIPT), *(args or [])]
        return subprocess.run(
            cmd,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    return fake_home, guard_db, _run


class TestScratchGuardPreToolUse:
    def test_create_bootstraps_when_db_missing_and_preserves_tool_input(self, hook_env):
        _home, _guard_db, run = hook_env
        res = run(
            {
                "command": "safe-scratch create build-logs --ttl-hours 12",
                "description": "Create scratch dir",
                "timeout": 15000,
                "run_in_background": False,
            },
            session_id="sess-boot-1",
            extra_env={"T3CODE_THREAD_ID": "thread-xyz-9"},
        )
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        updated = hso["updatedInput"]
        assert updated["description"] == "Create scratch dir"
        assert updated["timeout"] == 15000
        assert updated["run_in_background"] is False
        argv = shlex.split(updated["command"])
        assert argv == [
            "safe-scratch",
            "create",
            "build-logs",
            "--ttl-hours",
            "12",
            "--session-id",
            "sess-boot-1",
            "--thread-id",
            "thread-xyz-9",
        ]

    def test_create_path_list_inject_session_id_and_reactivate_session(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(
            db_path,
            entry_id="sc-111111111111",
            session_id="sess-resume-1",
            state="session_ended",
        )

        res_path = run(
            {"command": "safe-scratch path sc-111111111111"},
            session_id="sess-resume-1",
            extra_env={"T3CODE_THREAD_ID": "thr-resumed"},
        )
        assert res_path.returncode == 0, res_path.stderr
        hso = json.loads(res_path.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert shlex.split(hso["updatedInput"]["command"]) == [
            "safe-scratch",
            "path",
            "sc-111111111111",
            "--session-id",
            "sess-resume-1",
        ]

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT thread_id, ended_at FROM sessions WHERE session_id = ?",
            ("sess-resume-1",),
        ).fetchone()
        conn.close()
        assert row == ("thr-resumed", None)

        res_list = run(
            {"command": "safe-scratch list --include-removed"},
            session_id="sess-resume-1",
        )
        assert res_list.returncode == 0, res_list.stderr
        hso_list = json.loads(res_list.stdout)["hookSpecificOutput"]
        assert shlex.split(hso_list["updatedInput"]["command"]) == [
            "safe-scratch",
            "list",
            "--include-removed",
            "--session-id",
            "sess-resume-1",
        ]

    def test_remove_owned_active_mints_token_and_redacts_log(self, hook_env):
        fake_home, guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(db_path, entry_id="sc-aabbccddeeff", session_id="sess-alpha-1", state="active")

        before = time.time()
        res = run(
            {
                "command": "safe-scratch remove sc-aabbccddeeff",
                "description": "Remove my scratch",
            },
            session_id="sess-alpha-1",
        )
        after = time.time()
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        updated = hso["updatedInput"]
        assert updated["description"] == "Remove my scratch"
        argv = shlex.split(updated["command"])
        assert argv[:3] == ["safe-scratch", "remove", "sc-aabbccddeeff"]
        assert argv[3] == "--cap-token"
        token = argv[4]
        assert len(token) == 64

        # Token is persisted in scratch.db with 30s TTL
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT op, target_id, session_id, expires_at, used "
            "FROM capability_tokens WHERE token = ?",
            (token,),
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "remove"
        assert row[1] == "sc-aabbccddeeff"
        assert row[2] == "sess-alpha-1"
        assert before + 25.0 <= row[3] <= after + 35.0
        assert row[4] == 0

        # Capability token is redacted from dev-guard audit DB
        gconn = sqlite3.connect(str(guard_db))
        logged_cmds = [r[0] for r in gconn.execute("SELECT command FROM events").fetchall()]
        gconn.close()
        assert logged_cmds, "expected audit log entry"
        for cmd in logged_cmds:
            assert token not in (cmd or ""), f"Raw capability token leaked into dev-guard.db: {cmd}"
        assert any("[REDACTED]" in (c or "") for c in logged_cmds)

    def test_remove_owned_session_ended_still_allowed(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(
            db_path,
            entry_id="sc-001122334455",
            session_id="sess-resume-2",
            state="session_ended",
        )
        res = run(
            {"command": "safe-scratch remove sc-001122334455"},
            session_id="sess-resume-2",
        )
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "--cap-token" in hso["updatedInput"]["command"]

    def test_remove_wrong_session_blocked_without_leaking_path(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        secret_path = "/secret/other-session/path/sc-deadbeef0001"
        _seed_entry(
            db_path,
            entry_id="sc-deadbeef0001",
            session_id="sess-victim",
            state="active",
            canonical_path=secret_path,
        )
        res = run(
            {"command": "safe-scratch remove sc-deadbeef0001"},
            session_id="sess-attacker",
        )
        assert res.returncode == 2
        assert secret_path not in res.stderr
        assert "sess-victim" not in res.stderr

    def test_remove_already_removed_blocked(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(db_path, entry_id="sc-deadbeef0002", session_id="sess-alpha-1", state="removed")
        res = run({"command": "safe-scratch remove sc-deadbeef0002"}, session_id="sess-alpha-1")
        assert res.returncode == 2

    def test_clean_mints_wildcard_capability_token(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        res = run({"command": "safe-scratch clean"}, session_id="sess-alpha-1")
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        argv = shlex.split(hso["updatedInput"]["command"])
        assert argv[:3] == ["safe-scratch", "clean", "--cap-token"]
        token = argv[3]
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT op, target_id, session_id FROM capability_tokens WHERE token = ?",
            (token,),
        ).fetchone()
        conn.close()
        assert row == ("clean", "*", "sess-alpha-1")

    def test_uv_run_script_form_supported(self, hook_env):
        _home, _guard_db, run = hook_env
        res = run(
            {"command": "uv run --no-project --script /opt/safe_scratch.py create test-run"},
            session_id="sess-uv-1",
        )
        assert res.returncode == 0, res.stderr
        hso = json.loads(res.stdout)["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "--session-id" in shlex.split(hso["updatedInput"]["command"])

    @pytest.mark.parametrize(
        "cmd",
        [
            "safe-scratch create foo &",
            "safe-scratch create foo && ls",
            "true || safe-scratch create foo",
            "safe-scratch create foo; id",
            "safe-scratch create foo | cat",
            "DIR=$(safe-scratch create foo)",
            "safe-scratch create `id`",
            "safe-scratch create foo\nid",
            "safe-scratch create foo\rid",
            "safe-scratch create foo \\",
            "safe-scratch create foo # comment",
            "safe-scratch create <(echo hi)",
            "safe-scratch create >(cat)",
            "safe-scratch create foo > out.txt",
            "safe-scratch create foo < in.txt",
            "safe-scratch create -- foo",
            "safe-scratch remove sc-111111111111 --cap-token deadbeef",
            "safe-scratch remove sc-111111111111 --cap-token=deadbeef",
            "safe-scratch create foo --session-id victim",
            "safe-scratch create foo --thread-id victim",
            "safe-scratch create foo --human",
            "CLAUDE_CODE_SESSION_ID=victim safe-scratch create foo",
            "T3CODE_THREAD_ID=victim safe-scratch create foo",
            "env safe-scratch create foo",
        ],
    )
    def test_smuggling_and_spoofing_blocked(self, hook_env, cmd: str):
        fake_home, _guard_db, run = hook_env
        _init_scratch_db(fake_home)
        res = run({"command": cmd}, session_id="sess-alpha-1")
        assert res.returncode == 2, (
            f"Expected exit 2 for {cmd!r}, got {res.returncode}: {res.stdout}"
        )

    def test_db_version_mismatch_fails_closed(self, hook_env):
        fake_home, _guard_db, run = hook_env
        _init_scratch_db(fake_home, user_version=99)
        res = run({"command": "safe-scratch remove sc-111111111111"}, session_id="sess-alpha-1")
        assert res.returncode == 2
        assert "user_version" in res.stderr or "fail-closed" in res.stderr

    def test_missing_db_fails_closed_on_remove_and_clean(self, hook_env):
        _home, _guard_db, run = hook_env
        for cmd in ("safe-scratch remove sc-111111111111", "safe-scratch clean"):
            res = run({"command": cmd}, session_id="sess-alpha-1")
            assert res.returncode == 2

    def test_gc_dry_run_allowed_and_gc_apply_blocked(self, hook_env):
        _home, _guard_db, run = hook_env
        res_dry = run({"command": "safe-scratch gc --dry-run"}, session_id="sess-alpha-1")
        assert res_dry.returncode == 0, res_dry.stderr
        res_apply = run({"command": "safe-scratch gc --apply"}, session_id="sess-alpha-1")
        assert res_apply.returncode == 2
        assert "[safe-clean-agent-apply]" in res_apply.stderr

    def test_negative_twins_and_tmp_path_message(self, hook_env):
        _home, _guard_db, run = hook_env
        res_grep = run({"command": 'grep "safe-scratch" README.md'}, session_id="sess-alpha-1")
        assert res_grep.returncode == 0, res_grep.stderr

        res_tmp = run({"command": "cp a.txt /tmp/out.txt"}, session_id="sess-alpha-1")
        assert res_tmp.returncode == 2
        assert "safe-scratch create" in res_tmp.stderr
        assert "hack/tmp/" in res_tmp.stderr


class TestScratchGuardSessionEnd:
    def test_session_end_marks_active_entries_and_stamps_sessions(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(db_path, entry_id="sc-aaaa00001111", session_id="sess-end-1", state="active")
        _seed_entry(db_path, entry_id="sc-bbbb00002222", session_id="sess-other", state="active")

        res = run({}, session_id="sess-end-1", args=["--session-end"])
        assert res.returncode == 0, res.stderr

        conn = sqlite3.connect(str(db_path))
        s1 = conn.execute(
            "SELECT state FROM scratch_entries WHERE id = 'sc-aaaa00001111'"
        ).fetchone()
        s2 = conn.execute(
            "SELECT state FROM scratch_entries WHERE id = 'sc-bbbb00002222'"
        ).fetchone()
        ended = conn.execute(
            "SELECT ended_at FROM sessions WHERE session_id = 'sess-end-1'"
        ).fetchone()
        conn.close()

        assert s1 == ("session_ended",)
        assert s2 == ("active",)
        assert ended is not None and ended[0] is not None

    @pytest.mark.parametrize(
        ("tool_input", "args"),
        [({"command": "safe-scratch path sc-aaaa00000001"}, []), ({}, ["--validate"])],
        ids=["scratch-command", "session-start"],
    )
    def test_resume_after_session_end_reactivates_only_own_unexpired_entries(
        self, hook_env, tool_input, args
    ):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        future, past = "2999-01-01T00:00:00.000000Z", "2000-01-01T00:00:00.000000Z"
        for entry_id, session_id, state, expires_at in (
            ("sc-aaaa00000001", "sess-resume-3", "active", future),
            ("sc-aaaa00000002", "sess-resume-3", "active", past),
            ("sc-aaaa00000003", "sess-resume-3", "removed", future),
            ("sc-aaaa00000004", "sess-other", "session_ended", future),
        ):
            _seed_entry(
                db_path,
                entry_id=entry_id,
                session_id=session_id,
                state=state,
                expires_at=expires_at,
            )

        res_end = run({}, session_id="sess-resume-3", args=["--session-end"])
        assert res_end.returncode == 0, res_end.stderr
        no_extra_rules = {"URL_GUARD_EXTRA_RULES": "", "COMMAND_GUARD_EXTRA_RULES": ""}
        res = run(tool_input, session_id="sess-resume-3", args=args, extra_env=no_extra_rules)
        assert res.returncode == 0, res.stderr

        conn = sqlite3.connect(str(db_path))
        states = dict(conn.execute("SELECT id, state FROM scratch_entries").fetchall())
        conn.close()
        assert states == {
            "sc-aaaa00000001": "active",
            "sc-aaaa00000002": "session_ended",
            "sc-aaaa00000003": "removed",
            "sc-aaaa00000004": "session_ended",
        }

    def test_resume_repairs_stuck_session_ended_row_when_ended_at_already_null(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        future = "2999-01-01T00:00:00.000000Z"
        _seed_entry(
            db_path,
            entry_id="sc-aaaa00000009",
            session_id="sess-stuck-1",
            state="session_ended",
            expires_at=future,
        )
        # Simulate ended_at already cleared while scratch_entries row stayed session_ended.
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE sessions SET ended_at = NULL WHERE session_id = 'sess-stuck-1'")
        conn.commit()
        conn.close()

        no_extra_rules = {"URL_GUARD_EXTRA_RULES": "", "COMMAND_GUARD_EXTRA_RULES": ""}
        res = run({}, session_id="sess-stuck-1", args=["--validate"], extra_env=no_extra_rules)
        assert res.returncode == 0, res.stderr

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT state FROM scratch_entries WHERE id = 'sc-aaaa00000009'"
        ).fetchone()
        conn.close()
        assert row == ("active",)

    def test_concurrent_session_resumes_succeed_without_lock_errors(self, hook_env, monkeypatch):
        import threading

        monkeypatch.syspath_prepend(str(HOOKS))
        import scratch_guard

        fake_home, _guard_db, _run = hook_env
        db_path = _init_scratch_db(fake_home)
        future, past = "2999-01-01T00:00:00.000000Z", "2000-01-01T00:00:00.000000Z"
        _seed_entry(
            db_path,
            entry_id="sc-aaaa00000010",
            session_id="sess-conc-1",
            state="session_ended",
            expires_at=future,
        )
        _seed_entry(
            db_path,
            entry_id="sc-aaaa00000011",
            session_id="sess-conc-1",
            state="session_ended",
            expires_at=past,
        )
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE sessions SET ended_at = started_at WHERE session_id = 'sess-conc-1'")
        conn.commit()
        conn.close()

        monkeypatch.setenv("HOME", str(fake_home))
        barrier = threading.Barrier(2)
        errors: list[Exception] = []

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                scratch_guard.upsert_session_record("sess-conc-1", create=False)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert not errors
        conn = sqlite3.connect(str(db_path))
        states = dict(
            conn.execute(
                "SELECT id, state FROM scratch_entries WHERE session_id = 'sess-conc-1'"
            ).fetchall()
        )
        ended = conn.execute(
            "SELECT ended_at FROM sessions WHERE session_id = 'sess-conc-1'"
        ).fetchone()
        conn.close()
        assert states == {"sc-aaaa00000010": "active", "sc-aaaa00000011": "session_ended"}
        assert ended == (None,)

    def test_resume_under_new_thread_updates_scratch_entry_thread_id(self, hook_env, monkeypatch):
        monkeypatch.syspath_prepend(str(HOOKS))
        import scratch_guard

        fake_home, _guard_db, _run = hook_env
        db_path = _init_scratch_db(fake_home)
        future = "2999-01-01T00:00:00.000000Z"
        _seed_entry(
            db_path,
            entry_id="sc-aaaa00000020",
            session_id="sess-rethread-hook",
            thread_id="thread-1",
            state="session_ended",
            expires_at=future,
        )
        monkeypatch.setenv("HOME", str(fake_home))
        scratch_guard.upsert_session_record(
            "sess-rethread-hook", thread_id="thread-2", create=False
        )
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT state, thread_id FROM scratch_entries WHERE id = 'sc-aaaa00000020'"
        ).fetchone()
        conn.close()
        assert row == ("active", "thread-2")

        # Already-active entry is reassigned when SessionStart runs with a new T3CODE_THREAD_ID.
        no_extra_rules = {"URL_GUARD_EXTRA_RULES": "", "COMMAND_GUARD_EXTRA_RULES": ""}
        res = _run(
            {},
            session_id="sess-rethread-hook",
            args=["--validate"],
            extra_env={**no_extra_rules, "T3CODE_THREAD_ID": "thread-3"},
        )
        assert res.returncode == 0, res.stderr
        conn = sqlite3.connect(str(db_path))
        row2 = conn.execute(
            "SELECT state, thread_id FROM scratch_entries WHERE id = 'sc-aaaa00000020'"
        ).fetchone()
        conn.close()
        assert row2 == ("active", "thread-3")


class TestScratchGuardRoundTripWithSafeScratch:
    """Verify dev-guard hook and safe_scratch.py share exact DB/token contracts."""

    def test_create_and_remove_round_trip(self, hook_env):
        fake_home, _guard_db, run = hook_env
        safe_scratch_script = (
            Path(__file__).resolve().parent.parent.parent
            / "safe-clean"
            / "scripts"
            / "safe_scratch.py"
        )
        assert safe_scratch_script.is_file()

        # 1. Hook rewrites create -> injects --session-id
        res_create_hook = run(
            {"command": f"uv run --no-project --script {safe_scratch_script} create roundtrip"},
            session_id="sess-rt-1",
            extra_env={"T3CODE_THREAD_ID": "thr-rt-1"},
        )
        assert res_create_hook.returncode == 0, res_create_hook.stderr
        rewritten_create = json.loads(res_create_hook.stdout)["hookSpecificOutput"]["updatedInput"][
            "command"
        ]
        create_argv = shlex.split(rewritten_create)
        script_idx = create_argv.index(str(safe_scratch_script))
        cli_args = create_argv[script_idx + 1 :]

        # 2. Execute safe_scratch.py in isolated fake_home
        env = os.environ | {"HOME": str(fake_home)}
        proc_create = subprocess.run(
            [sys.executable, str(safe_scratch_script), *cli_args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert proc_create.returncode == 0, proc_create.stderr
        lines = dict(line.split(": ", 1) for line in proc_create.stdout.strip().splitlines())
        entry_id = lines["id"]
        entry_path = Path(lines["path"])
        assert entry_path.is_dir()

        # 3. Hook authorizes remove -> mints single-use --cap-token
        res_rm_hook = run(
            {"command": f"uv run --no-project --script {safe_scratch_script} remove {entry_id}"},
            session_id="sess-rt-1",
        )
        assert res_rm_hook.returncode == 0, res_rm_hook.stderr
        rewritten_rm = json.loads(res_rm_hook.stdout)["hookSpecificOutput"]["updatedInput"][
            "command"
        ]
        rm_argv = shlex.split(rewritten_rm)
        rm_cli_args = rm_argv[rm_argv.index(str(safe_scratch_script)) + 1 :]

        # 4. Execute safe_scratch.py remove with minted token
        proc_rm = subprocess.run(
            [sys.executable, str(safe_scratch_script), *rm_cli_args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert proc_rm.returncode == 0, proc_rm.stderr
        assert not entry_path.exists()


class TestScratchGuardValidationAndEdgeCases:
    """Coverage for argument validation, DB permissions, aliases, and SessionEnd edge cases."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "safe-scratch",
            "safe-scratch create",
            "safe-scratch create --ttl-hours",
            "safe-scratch create work --ttl-hours abc",
            "safe-scratch create work --ttl-hours=0",
            "safe-scratch create work --ttl-hours=-5",
            "safe-scratch create work --ttl-hours=nan",
            "safe-scratch create work --ttl-hours=inf",
            "safe-scratch create work --bogus",
            "safe-scratch create work extra",
            "safe-scratch create ../escape",
            "safe-scratch path bad-id",
            "safe-scratch remove bad-id",
            "safe-scratch list --bogus",
            "safe-scratch clean extra",
            "safe-scratch gc --bogus",
            "safe-scratch bogus-subcmd",
        ],
    )
    def test_invalid_arguments_and_subcommands_blocked(self, hook_env, cmd: str):
        _home, _guard_db, run = hook_env
        res = run({"command": cmd}, session_id="sess-val-1")
        assert res.returncode == 2, f"Expected block for {cmd!r}: {res.stdout}"

    def test_ttl_hours_equals_and_invocation_aliases(self, hook_env):
        _home, _guard_db, run = hook_env
        for cmd in (
            "safe-scratch create work --ttl-hours=12",
            "python3 -m safe_scratch create work",
            "python3 -um safe_scratch create work",
            "uvx safe-scratch create work",
            "uv tool run safe-scratch create work",
        ):
            res = run({"command": cmd}, session_id="sess-alias-1")
            assert res.returncode == 0, f"Unexpectedly blocked {cmd!r}: {res.stderr}"
            hso = json.loads(res.stdout)["hookSpecificOutput"]
            assert hso["permissionDecision"] == "allow"
            assert "--session-id sess-alias-1" in hso["updatedInput"]["command"]

        # Combined -um with gc --apply must still be blocked by destructive_guard
        res_um_apply = run({"command": "python3 -um safe_scratch gc --apply"}, session_id="sess-1")
        assert res_um_apply.returncode == 2
        assert "safe-clean-agent-apply" in res_um_apply.stderr

        # gc --apply=true emits consistent safe-clean-agent-apply rule
        res_eq_apply = run({"command": "safe-scratch gc --apply=true"}, session_id="sess-1")
        assert res_eq_apply.returncode == 2
        assert "safe-clean-agent-apply" in res_eq_apply.stderr

        # Regression: substring SAFE_CLEAN_STATE_DIR=1 on another command, wrappers, and
        # GUARD_BYPASS=1 must never bypass safe-scratch session spoofing protection.
        for bypass_cmd in (
            "true SAFE_CLEAN_STATE_DIR=1 && safe-scratch list --session-id victim",
            "true SAFE_CLEAN_STATE_DIR=1 && safe-scratch create evil --session-id victim",
            "timeout 5 safe-scratch list --session-id victim",
            'env -S "safe-scratch list --session-id victim"',
            "env -iu FOO safe-scratch list --session-id victim",
            'zsh -c "safe-scratch list --session-id victim"',
            'eval "safe-scratch list --session-id victim"',
            "GUARD_BYPASS=1 safe-scratch list --session-id victim",
        ):
            res_bp = run({"command": bypass_cmd}, session_id="sess-1")
            assert res_bp.returncode == 2, f"Bypass not blocked: {bypass_cmd!r} -> {res_bp.stdout}"

    def test_invalid_or_missing_session_id_blocked(self, hook_env):
        _home, _guard_db, run = hook_env
        for bad_sid in ("", "bad/session", "has space"):
            res = run({"command": "safe-scratch create work"}, session_id=bad_sid)
            assert res.returncode == 2
            assert "safe-scratch-invalid-session" in res.stderr

    def test_permissive_or_corrupt_db_fails_closed(self, hook_env):
        fake_home, _guard_db, run = hook_env
        db_path = _init_scratch_db(fake_home)
        _seed_entry(db_path, entry_id="sc-112233445566", session_id="sess-perm-1")

        # Permissive DB file mode 0o644 -> fail closed
        os.chmod(db_path, 0o644)
        res_mode = run({"command": "safe-scratch remove sc-112233445566"}, session_id="sess-perm-1")
        assert res_mode.returncode == 2
        os.chmod(db_path, 0o600)

        # Permissive state dir mode 0o755 -> fail closed
        os.chmod(db_path.parent, 0o755)
        res_dir = run({"command": "safe-scratch remove sc-112233445566"}, session_id="sess-perm-1")
        assert res_dir.returncode == 2
        os.chmod(db_path.parent, 0o700)

        # DB with tables but user_version == 0 -> fail closed
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()
        res_v0 = run({"command": "safe-scratch remove sc-112233445566"}, session_id="sess-perm-1")
        assert res_v0.returncode == 2

        # Symlinked scratch.db -> fail closed (O_NOFOLLOW)
        real_db = fake_home / "real-scratch.db"
        real_db.write_bytes(db_path.read_bytes())
        os.chmod(real_db, 0o600)
        db_path.unlink()
        db_path.symlink_to(real_db)
        res_sym = run({"command": "safe-scratch remove sc-112233445566"}, session_id="sess-perm-1")
        assert res_sym.returncode == 2

    def test_session_end_missing_db_invalid_sid_and_preserves_removed(self, hook_env, monkeypatch):
        fake_home, _guard_db, _run = hook_env
        monkeypatch.syspath_prepend(str(HOOKS))
        import scratch_guard

        # Missing DB and invalid session_id are silent no-ops
        scratch_guard.mark_session_scratch_ended("sess-no-db", state_dir=fake_home / "missing")
        scratch_guard.mark_session_scratch_ended("bad/sid", state_dir=fake_home / "missing")

        # Already-removed entry stays 'removed' on SessionEnd
        db_path = _init_scratch_db(fake_home)
        _seed_entry(
            db_path,
            entry_id="sc-998877665544",
            session_id="sess-end-keep",
            state="removed",
        )
        scratch_guard.mark_session_scratch_ended("sess-end-keep", state_dir=db_path.parent)
        conn = sqlite3.connect(str(db_path))
        state = conn.execute(
            "SELECT state FROM scratch_entries WHERE id = 'sc-998877665544'"
        ).fetchone()[0]
        conn.close()
        assert state == "removed"
