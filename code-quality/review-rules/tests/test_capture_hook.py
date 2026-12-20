"""Subprocess, security, and timing tests for code-quality/hooks/capture-prompt.py."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import statistics
import subprocess
import time
from pathlib import Path

import pytest

from review_rules.db import connect
from tests.conftest import GitRepoFactory

REPO_ROOT = Path(__file__).resolve().parents[3]
HOOK_PATH = REPO_ROOT / "code-quality" / "hooks" / "capture-prompt.py"
REDACT_PATH = REPO_ROOT / "code-quality" / "review-rules" / "src" / "review_rules" / "redact.py"


UV_BIN = shutil.which("uv", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin") or "uv"


def _run_hook(
    stdin_data: str | bytes,
    *,
    db_path: Path,
    spool_path: Path | None = None,
    extra_env: dict[str, str] | None = None,
    hook_path: Path = HOOK_PATH,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    for var in ("VIRTUAL_ENV", "UV", "UV_RUN_RECURSION_DEPTH"):
        env.pop(var, None)
    if "PATH" in env:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if ".venv" not in p)
    env["REVIEW_RULES_DB"] = str(db_path)
    if spool_path is not None:
        env["REVIEW_RULES_SPOOL"] = str(spool_path)
    else:
        env.pop("REVIEW_RULES_SPOOL", None)
    env.pop("REVIEW_RULES_CAPTURE", None)
    if extra_env:
        env.update(extra_env)
    payload = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
    return subprocess.run(
        [UV_BIN, "run", "--script", str(hook_path)],
        input=payload,
        env=env,
        capture_output=True,
        timeout=15,
    )


def _init_db(tmp_path: Path) -> Path:
    store_dir = tmp_path / "store"
    store_dir.mkdir(parents=True, mode=0o700)
    os.chmod(store_dir, 0o700)
    db_path = store_dir / "review.db"
    conn = connect(db_path)
    conn.close()
    return db_path


def _fetch_events(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM events").fetchall()
    finally:
        conn.close()


@pytest.fixture(scope="session", autouse=True)
def _warm_uv_script_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    tmp_dir = tmp_path_factory.mktemp("hook_warmup")
    res = _run_hook(
        "{}",
        db_path=tmp_dir / "review.db",
        extra_env={"REVIEW_RULES_CAPTURE": "0"},
    )
    assert res.returncode == 0
    assert res.stdout == b""


def test_normal_prompt_in_git_checkout_and_slash_kind(
    tmp_path: Path, init_git_repo: GitRepoFactory
) -> None:
    db_path = _init_db(tmp_path)
    repo_dir = tmp_path / "repo"
    init_git_repo(repo_dir, branch="feat/capture-test")

    res = _run_hook(
        json.dumps(
            {
                "session_id": "sess-123",
                "prompt_id": "p-1",
                "cwd": str(repo_dir),
                "prompt": "Please check the error handling here.",
            }
        ),
        db_path=db_path,
    )
    assert res.returncode == 0
    assert res.stdout == b""

    res2 = _run_hook(
        json.dumps(
            {
                "session_id": "sess-123",
                "prompt_id": "p-2",
                "cwd": str(repo_dir),
                "prompt": "/pr-review 42",
            }
        ),
        db_path=db_path,
    )
    assert res2.returncode == 0
    assert res2.stdout == b""

    rows = _fetch_events(db_path)
    assert len(rows) == 2
    by_native = {r["native_id"]: r for r in rows}

    r1 = by_native["sess-123:p-1"]
    assert re.fullmatch(r"ev-[0-9a-f]{16}", r1["event_id"])
    assert r1["source"] == "hook"
    assert r1["branch"] == "feat/capture-test"
    assert r1["kind"] == "prompt"
    assert r1["author_class"] == "owner"
    assert r1["repo"] is None
    assert r1["author"] is None

    r2 = by_native["sess-123:p-2"]
    assert r2["kind"] == "slash"
    assert r2["text"] == "/pr-review 42"


def test_detached_head_worktree_and_symlink_dot_git(
    tmp_path: Path, init_git_repo: GitRepoFactory
) -> None:
    db_path = _init_db(tmp_path)

    # Detached HEAD
    detached_repo = tmp_path / "detached"
    init_git_repo(detached_repo, branch="main")
    subprocess.run(
        ["git", "-C", str(detached_repo), "checkout", "--detach"],
        check=True,
        capture_output=True,
    )
    res = _run_hook(
        json.dumps(
            {"session_id": "s1", "prompt_id": "d1", "cwd": str(detached_repo), "prompt": "hi"}
        ),
        db_path=db_path,
    )
    assert res.returncode == 0
    assert res.stdout == b""

    # Worktree .git file
    wt_dir = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(detached_repo), "worktree", "add", "-b", "wt-branch", str(wt_dir)],
        check=True,
        capture_output=True,
    )
    assert (wt_dir / ".git").is_file()
    res_wt = _run_hook(
        json.dumps({"session_id": "s1", "prompt_id": "w1", "cwd": str(wt_dir), "prompt": "wt msg"}),
        db_path=db_path,
    )
    assert res_wt.returncode == 0
    assert res_wt.stdout == b""

    # Symlinked .git is ignored safely (branch=None)
    sym_repo = tmp_path / "sym_repo"
    sym_repo.mkdir()
    (sym_repo / ".git").symlink_to(detached_repo / ".git")
    res_sym = _run_hook(
        json.dumps(
            {"session_id": "s1", "prompt_id": "sym1", "cwd": str(sym_repo), "prompt": "sym"}
        ),
        db_path=db_path,
    )
    assert res_sym.returncode == 0
    assert res_sym.stdout == b""

    by_native = {r["native_id"]: r for r in _fetch_events(db_path)}
    assert by_native["s1:d1"]["branch"] is None
    assert by_native["s1:w1"]["branch"] == "wt-branch"
    assert by_native["s1:sym1"]["branch"] is None


def test_secret_redaction_and_pasted_content_truncation(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path)
    synthetic_ghp = "gh" + "p_" + "A1b2C3d4E5f6" * 3

    res = _run_hook(
        json.dumps({"session_id": "s-sec", "prompt_id": "sec1", "prompt": f"Use {synthetic_ghp}"}),
        db_path=db_path,
    )
    assert res.returncode == 0
    assert res.stdout == b""

    paste_lines = "\n".join(f"2026-12-19 10:00:{i:02d} INFO line {i}" for i in range(300))
    pasted_prompt = (
        f"Check this log:\n<pasted_content id='1'>\n{paste_lines}\n</pasted_content>\n"
        "Why did it fail?"
    )
    res2 = _run_hook(
        json.dumps({"session_id": "s-sec", "prompt_id": "paste1", "prompt": pasted_prompt}),
        db_path=db_path,
    )
    assert res2.returncode == 0
    assert res2.stdout == b""

    by_native = {r["native_id"]: r for r in _fetch_events(db_path)}
    assert synthetic_ghp not in by_native["s-sec:sec1"]["text"]
    assert "[REDACTED:github]" in by_native["s-sec:sec1"]["text"]

    pasted_text = by_native["s-sec:paste1"]["text"]
    assert "Check this log:" in pasted_text
    assert "Why did it fail?" in pasted_text
    assert "[PASTE: 280 more lines truncated]" in pasted_text


def test_ignores_malformed_oversize_empty_noise_and_meta(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path)

    bad_inputs: list[str] = [
        "not json at all {{{",
        json.dumps(["not", "a", "dict"]),
        json.dumps({"session_id": "s1", "prompt": "   \n\t  "}),
        json.dumps({"session_id": "s1", "prompt": "x" * 263_000}),
        json.dumps({"session_id": "s1", "prompt": "<" + "local-command-caveat>foo"}),
        json.dumps({"session_id": "s1", "prompt": "<" + "task-notification>done"}),
        json.dumps({"session_id": "s1", "prompt": "[Request interrupted by user]"}),
        json.dumps({"session_id": "s1", "prompt": "[T3 Code: scheduled task daily] run"}),
        json.dumps({"session_id": "s1", "prompt": "[T3 Code: the agent in T3 thread x] hi"}),
        json.dumps({"session_id": "s1", "prompt": "real text", "isMeta": True}),
        json.dumps({"session_id": "s1", "prompt": "real text", "isCompactSummary": True}),
        json.dumps({"session_id": "s1", "prompt": "real text", "isSidechain": True}),
    ]
    for raw in bad_inputs:
        res = _run_hook(raw, db_path=db_path)
        assert res.returncode == 0
        assert res.stdout == b""

    assert _fetch_events(db_path) == []


def test_non_human_origin_and_missing_session_id(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path)

    res1 = _run_hook(
        json.dumps(
            {
                "session_id": "s-q",
                "prompt_id": "q1",
                "origin": {"kind": "peer"},
                "prompt": "Peer message",
            }
        ),
        db_path=db_path,
    )
    res2 = _run_hook(
        json.dumps(
            {
                "session_id": "s-q",
                "prompt_id": "q2",
                "turnOrigin": "scheduled",
                "prompt": "Scheduled turn",
            }
        ),
        db_path=db_path,
    )
    res3 = _run_hook(
        json.dumps({"prompt": "No session id here"}),
        db_path=db_path,
    )
    for res in (res1, res2, res3):
        assert res.returncode == 0
        assert res.stdout == b""

    rows = _fetch_events(db_path)
    assert len(rows) == 3
    by_native = {r["native_id"]: r for r in rows}
    assert by_native["s-q:q1"]["kind"] == "queued"
    assert by_native["s-q:q1"]["author_class"] == "unknown"
    assert by_native["s-q:q2"]["kind"] == "queued"
    assert by_native["s-q:q2"]["author_class"] == "unknown"

    unknown_rows = [r for r in rows if r["native_id"].startswith("unknown:")]
    assert len(unknown_rows) == 1
    assert unknown_rows[0]["author_class"] == "owner"


def test_refuses_insecure_store_dir_db_sidecar_and_spool(tmp_path: Path) -> None:
    payload = json.dumps({"session_id": "s-sec", "prompt": "Should not write"})

    # 1. Missing store dir
    missing_db = tmp_path / "missing" / "review.db"
    res = _run_hook(payload, db_path=missing_db)
    assert res.returncode == 0 and res.stdout == b""
    assert not (tmp_path / "missing").exists()

    # 2. 0755 store dir
    open_dir = tmp_path / "open_dir"
    open_dir.mkdir(mode=0o755)
    os.chmod(open_dir, 0o755)
    res = _run_hook(payload, db_path=open_dir / "review.db")
    assert res.returncode == 0 and res.stdout == b""
    assert not (open_dir / "spool.jsonl").exists()

    # 3. Symlinked store dir
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o700)
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    res = _run_hook(payload, db_path=sym_dir / "review.db")
    assert res.returncode == 0 and res.stdout == b""
    assert not (real_dir / "spool.jsonl").exists()

    # 4. 0644 review.db -> refuse BOTH db and spool
    db_0644 = _init_db(tmp_path / "case4")
    os.chmod(db_0644, 0o644)
    res = _run_hook(payload, db_path=db_0644)
    assert res.returncode == 0 and res.stdout == b""
    assert not (db_0644.parent / "spool.jsonl").exists()

    # 5. Symlinked review.db -> refuse BOTH db and spool
    case5 = tmp_path / "case5"
    target_db = _init_db(case5 / "target")
    link_store = case5 / "link_store"
    link_store.mkdir(mode=0o700)
    (link_store / "review.db").symlink_to(target_db)
    res = _run_hook(payload, db_path=link_store / "review.db")
    assert res.returncode == 0 and res.stdout == b""
    assert _fetch_events(target_db) == []
    assert not (link_store / "spool.jsonl").exists()

    # 6. 0644 -wal sidecar -> refuse BOTH db and spool
    db_wal = _init_db(tmp_path / "case6")
    wal_file = Path(f"{db_wal}-wal")
    wal_file.write_bytes(b"")
    os.chmod(wal_file, 0o644)
    res = _run_hook(payload, db_path=db_wal)
    assert res.returncode == 0 and res.stdout == b""
    assert _fetch_events(db_wal) == []
    assert not (db_wal.parent / "spool.jsonl").exists()

    # 7. 0644 spool.jsonl, symlinked spool.jsonl, FIFO spool.jsonl, 0755 custom spool parent
    for label, setup_fn in (
        ("mode0644", lambda p: (p.write_text("", encoding="utf-8"), os.chmod(p, 0o644))),
        ("symlink", lambda p: p.symlink_to(tmp_path / "missing_target")),
        ("fifo", lambda p: os.mkfifo(p, 0o600)),
    ):
        case_dir = tmp_path / f"spool_{label}"
        case_dir.mkdir(mode=0o700)
        spool_p = case_dir / "spool.jsonl"
        setup_fn(spool_p)
        res = _run_hook(payload, db_path=case_dir / "review.db", spool_path=spool_p)
        assert res.returncode == 0 and res.stdout == b""
        if label == "mode0644":
            assert spool_p.read_text(encoding="utf-8") == ""

    bad_spool_parent = tmp_path / "bad_spool_parent"
    bad_spool_parent.mkdir(mode=0o755)
    os.chmod(bad_spool_parent, 0o755)
    good_store = tmp_path / "good_store"
    good_store.mkdir(mode=0o700)
    res = _run_hook(
        payload,
        db_path=good_store / "review.db",
        spool_path=bad_spool_parent / "spool.jsonl",
    )
    assert res.returncode == 0 and res.stdout == b""
    assert not (bad_spool_parent / "spool.jsonl").exists()


def test_spools_on_schema_mismatch_and_exclusive_lock(tmp_path: Path) -> None:
    payload = json.dumps({"session_id": "s-spool", "prompt_id": "sp1", "prompt": "Spool me"})

    # Schema mismatch
    db_mismatch = _init_db(tmp_path / "mismatch")
    conn = sqlite3.connect(db_mismatch)
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    res = _run_hook(payload, db_path=db_mismatch)
    assert res.returncode == 0 and res.stdout == b""
    spool_m = db_mismatch.parent / "spool.jsonl"
    assert spool_m.is_file()
    assert stat.S_IMODE(os.lstat(spool_m).st_mode) == 0o600
    lines = spool_m.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["native_id"] == "s-spool:sp1"

    # Exclusive lock held
    db_locked = _init_db(tmp_path / "locked")
    lock_conn = sqlite3.connect(db_locked, isolation_level=None)
    lock_conn.execute("BEGIN EXCLUSIVE")
    try:
        res_lock = _run_hook(payload, db_path=db_locked)
        assert res_lock.returncode == 0 and res_lock.stdout == b""
    finally:
        lock_conn.rollback()
        lock_conn.close()

    spool_l = db_locked.parent / "spool.jsonl"
    assert spool_l.is_file()
    assert stat.S_IMODE(os.lstat(spool_l).st_mode) == 0o600
    assert len(spool_l.read_text(encoding="utf-8").splitlines()) == 1


def test_redact_load_relative_to_file_and_capture_opt_out(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path)
    payload = json.dumps({"session_id": "s-rel", "prompt_id": "r1", "prompt": "Hello world"})

    # Standalone hook copy without redact.py must drop even if CLAUDE_PLUGIN_ROOT is set
    standalone_hook = tmp_path / "isolated" / "hooks" / "capture-prompt.py"
    standalone_hook.parent.mkdir(parents=True)
    shutil.copy2(HOOK_PATH, standalone_hook)
    res_iso = _run_hook(
        payload,
        db_path=db_path,
        hook_path=standalone_hook,
        extra_env={"CLAUDE_PLUGIN_ROOT": str(REPO_ROOT / "code-quality")},
    )
    assert res_iso.returncode == 0 and res_iso.stdout == b""
    assert _fetch_events(db_path) == []

    # Pair copy works regardless of CLAUDE_PLUGIN_ROOT
    pair_root = tmp_path / "pair"
    pair_hook = pair_root / "hooks" / "capture-prompt.py"
    pair_redact = pair_root / "review-rules" / "src" / "review_rules" / "redact.py"
    pair_hook.parent.mkdir(parents=True)
    pair_redact.parent.mkdir(parents=True)
    shutil.copy2(HOOK_PATH, pair_hook)
    shutil.copy2(REDACT_PATH, pair_redact)
    res_pair = _run_hook(
        payload,
        db_path=db_path,
        hook_path=pair_hook,
        extra_env={"CLAUDE_PLUGIN_ROOT": "/nonexistent/plugin/root"},
    )
    assert res_pair.returncode == 0 and res_pair.stdout == b""
    assert len(_fetch_events(db_path)) == 1

    # REVIEW_RULES_CAPTURE=0 is a no-op (must write neither DB row nor spool entry)
    res_off = _run_hook(
        json.dumps({"session_id": "s-rel", "prompt_id": "r2", "prompt": "Disabled"}),
        db_path=db_path,
        extra_env={"REVIEW_RULES_CAPTURE": "0"},
    )
    assert res_off.returncode == 0 and res_off.stdout == b""
    assert len(_fetch_events(db_path)) == 1
    assert not (db_path.parent / "spool.jsonl").exists()


def test_missing_db_spools_0600_insecure_spool_lock_and_redaction_drop(tmp_path: Path) -> None:
    # 1. Missing DB inside valid 0700 store dir spools to 0600 spool.jsonl
    store_missing = tmp_path / "missing_db_store"
    store_missing.mkdir(mode=0o700)
    os.chmod(store_missing, 0o700)
    missing_db = store_missing / "review.db"
    res = _run_hook(
        json.dumps({"session_id": "s-miss", "prompt_id": "m1", "prompt": "Spool without DB"}),
        db_path=missing_db,
    )
    assert res.returncode == 0 and res.stdout == b""
    spool = store_missing / "spool.jsonl"
    assert spool.is_file()
    assert stat.S_IMODE(os.lstat(spool).st_mode) == 0o600
    lines = [json.loads(line) for line in spool.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    assert lines[0]["native_id"] == "s-miss:m1"
    assert lines[0]["text"] == "Spool without DB"

    # 2. Insecure spool.lock (0644 and symlink) refuses to write spool.jsonl
    for mode_kind in ("world_readable", "symlink"):
        bad_dir = tmp_path / f"bad_lock_{mode_kind}"
        bad_dir.mkdir(mode=0o700)
        os.chmod(bad_dir, 0o700)
        lock_file = bad_dir / "spool.lock"
        if mode_kind == "world_readable":
            lock_file.write_text("", encoding="utf-8")
            os.chmod(lock_file, 0o644)
        else:
            target = tmp_path / f"lock_target_{mode_kind}"
            target.write_text("", encoding="utf-8")
            os.symlink(target, lock_file)
        res_bad = _run_hook(
            json.dumps({"session_id": "s-bad", "prompt_id": "b1", "prompt": "Should not spool"}),
            db_path=bad_dir / "review.db",
        )
        assert res_bad.returncode == 0 and res_bad.stdout == b""
        assert not (bad_dir / "spool.jsonl").exists()

    # 3. Redaction action=='drop' (high-entropy unknown token) inserts zero rows
    db_drop = _init_db(tmp_path / "case_drop")
    high_entropy = "".join(
        [
            "aB3$kL9!mN2@pQ7#",
            "rS5%tU8^vW1&xY4*",
            "zA6(cD0)eF9_gH2+",
        ]
    )
    res_drop = _run_hook(
        json.dumps({"session_id": "s-drop", "prompt_id": "d1", "prompt": f"use {high_entropy}"}),
        db_path=db_drop,
    )
    assert res_drop.returncode == 0 and res_drop.stdout == b""
    assert _fetch_events(db_drop) == []
    assert not (db_drop.parent / "spool.jsonl").exists()


def test_origin_kind_none_treated_as_human_and_alias_disjointness(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path / "case_origin")
    res = _run_hook(
        json.dumps(
            {
                "session_id": "s-orig",
                "prompt_id": "o1",
                "origin": {"kind": None},
                "prompt": "Human prompt with null origin kind",
            }
        ),
        db_path=db_path,
    )
    assert res.returncode == 0 and res.stdout == b""
    rows = _fetch_events(db_path)
    assert len(rows) == 1
    assert rows[0]["kind"] == "prompt"
    assert rows[0]["author_class"] == "owner"

    # Disjointness: if (hook, s-orig:o2) is already in event_aliases, hook must NOT insert
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO events (
            event_id, source, native_id, session_id, ts, author_class, kind,
            text, text_sha256, ingested_at
        ) VALUES (
            'ev-winner', 'claude_code', 'cc-win', 's-orig', '2026-11-20T10:00:00Z',
            'owner', 'prompt', 'Aliased prompt', 'sha', '2026-11-20T10:00:00Z'
        )
        """
    )
    conn.execute(
        "INSERT INTO event_aliases (source, native_id, event_id) "
        "VALUES ('hook', 's-orig:o2', 'ev-winner')"
    )
    conn.commit()
    conn.close()

    res2 = _run_hook(
        json.dumps(
            {
                "session_id": "s-orig",
                "prompt_id": "o2",
                "prompt": "Aliased prompt",
            }
        ),
        db_path=db_path,
    )
    assert res2.returncode == 0 and res2.stdout == b""
    rows_after = _fetch_events(db_path)
    assert len(rows_after) == 2
    assert {r["native_id"] for r in rows_after} == {"s-orig:o1", "cc-win"}


@pytest.mark.timing
def test_warm_median_wall_time_under_400ms(tmp_path: Path) -> None:
    db_path = _init_db(tmp_path)
    timings: list[float] = []
    for idx in range(5):
        payload = json.dumps(
            {"session_id": "s-time", "prompt_id": f"t-{idx}", "prompt": f"Prompt {idx}"}
        )
        t0 = time.perf_counter()
        res = _run_hook(payload, db_path=db_path)
        elapsed = time.perf_counter() - t0
        assert res.returncode == 0 and res.stdout == b""
        timings.append(elapsed)

    median_s = statistics.median(timings)
    assert median_s < 0.400, f"Warm median {median_s:.3f}s >= 0.400s (runs: {timings})"
