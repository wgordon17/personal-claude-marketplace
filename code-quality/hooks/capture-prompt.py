#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""UserPromptSubmit hook: capture typed prompts for review-feedback learning.

Stdlib-only, fail-closed, silent (zero stdout/stderr, always exits 0).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

_MAX_STDIN_BYTES = 262_144
_MAX_GIT_FILE_BYTES = 4_096
_MAX_GIT_HOPS = 64
_MAX_BRANCH_LEN = 255

# Automated T3 and cross-session prompt prefixes
_T3_AUTO_PREFIXES = (
    "[T3 Code: scheduled task ",
    "[T3 Code: the agent in T3 thread ",
)


def _is_private_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_uid != os.getuid():
        return False
    return (stat.S_IMODE(st.st_mode) & 0o077) == 0


def _check_regular_if_exists(path: Path) -> Literal["missing", "ok", "insecure"]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "insecure"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "insecure"
    if st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        return "insecure"
    return "ok"


def _load_redact_module() -> ModuleType | None:
    redact_path = (
        Path(__file__).resolve().parents[1] / "review-rules" / "src" / "review_rules" / "redact.py"
    )
    try:
        st = os.lstat(redact_path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    spec = importlib.util.spec_from_file_location("review_rules_redact", redact_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_small_regular_nofollow(path: Path, max_bytes: int = _MAX_GIT_FILE_BYTES) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, max_bytes + 1 - total)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def _resolve_git_branch(cwd: str | None) -> str | None:
    if not cwd:
        return None
    cur = Path(os.path.abspath(cwd))
    head_path: Path | None = None

    for _ in range(_MAX_GIT_HOPS):
        dot_git = cur / ".git"
        try:
            st = os.lstat(dot_git)
        except OSError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                return None
            if stat.S_ISDIR(st.st_mode):
                head_path = dot_git / "HEAD"
                break
            if stat.S_ISREG(st.st_mode):
                git_text = _read_small_regular_nofollow(dot_git)
                if not git_text:
                    return None
                first_line = git_text.splitlines()[0].strip()
                if not first_line.startswith("gitdir:"):
                    return None
                gitdir_raw = first_line[len("gitdir:") :].strip()
                if not gitdir_raw or "\x00" in gitdir_raw:
                    return None
                gitdir = Path(gitdir_raw)
                if not gitdir.is_absolute():
                    gitdir = cur / gitdir
                head_path = Path(os.path.abspath(gitdir)) / "HEAD"
                break
            return None
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent

    if head_path is None:
        return None

    head_text = _read_small_regular_nofollow(head_path)
    if not head_text:
        return None
    first_line = head_text.splitlines()[0].strip()
    prefix = "ref: refs/heads/"
    if not first_line.startswith(prefix):
        return None
    branch = first_line[len(prefix) :]
    if (
        not branch
        or branch == "HEAD"
        or len(branch) > _MAX_BRANCH_LEN
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in branch)
    ):
        return None
    return branch


def _write_spool(spool_path: Path, db_dir: Path, row: dict[str, Any]) -> None:
    if spool_path.parent != db_dir and not _is_private_dir(spool_path.parent):
        return
    if _check_regular_if_exists(spool_path) == "insecure":
        return
    data = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
    lock_path = spool_path.with_name("spool.lock")
    if _check_regular_if_exists(lock_path) == "insecure":
        return
    lock_flags = (
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        lock_fd = os.open(lock_path, lock_flags, 0o600)
    except OSError:
        return
    try:
        lst = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(lst.st_mode)
            or lst.st_uid != os.getuid()
            or (stat.S_IMODE(lst.st_mode) & 0o077) != 0
        ):
            return
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            fd = os.open(spool_path, flags, 0o600)
        except OSError:
            return
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or (stat.S_IMODE(st.st_mode) & 0o077) != 0
            ):
                return
            view = memoryview(data)
            written = 0
            while written < len(data):
                n = os.write(fd, view[written:])
                if n <= 0:
                    break
                written += n
        except OSError:
            return
        finally:
            os.close(fd)
    except OSError:
        return
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _run() -> None:
    os.umask(0o077)
    if os.environ.get("REVIEW_RULES_CAPTURE") == "0":
        return

    raw_db = os.environ.get("REVIEW_RULES_DB")
    db_path = (
        Path(os.path.abspath(os.path.expanduser(raw_db)))
        if raw_db
        else Path.home() / ".local" / "share" / "review-rules" / "review.db"
    )
    if not _is_private_dir(db_path.parent):
        return

    raw_spool = os.environ.get("REVIEW_RULES_SPOOL")
    spool_path = (
        Path(os.path.abspath(os.path.expanduser(raw_spool)))
        if raw_spool
        else db_path.parent / "spool.jsonl"
    )

    raw_stdin = sys.stdin.buffer.read(_MAX_STDIN_BYTES + 1)
    if not raw_stdin or len(raw_stdin) > _MAX_STDIN_BYTES:
        return

    payload = json.loads(raw_stdin.decode("utf-8"))
    if not isinstance(payload, dict):
        return
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return

    if payload.get("isMeta") or payload.get("isCompactSummary") or payload.get("isSidechain"):
        return

    raw_session_id = payload.get("session_id")
    session_id = raw_session_id if isinstance(raw_session_id, str) and raw_session_id else "unknown"
    raw_prompt_id = payload.get("prompt_id")
    prompt_id = raw_prompt_id if isinstance(raw_prompt_id, str) and raw_prompt_id else None
    raw_cwd = payload.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else None

    redact_mod = _load_redact_module()
    if redact_mod is None:
        return

    if redact_mod.CC_NOISE_RE.match(prompt) is not None:
        return
    if prompt.lstrip().startswith(_T3_AUTO_PREFIXES):
        return

    origin = payload.get("origin")
    turn_origin = payload.get("turnOrigin") or payload.get("turn_origin")
    prompt_source = payload.get("promptSource") or payload.get("prompt_source")
    non_human = (
        (isinstance(origin, dict) and (origin.get("kind") or "human") != "human")
        or turn_origin in ("peer", "scheduled", "task_notification")
        or prompt_source == "system"
    )

    fenced = redact_mod.convert_pasted_content(prompt)
    redacted = redact_mod.redact_event(fenced)
    hform = redact_mod.hash_form(fenced)
    if redacted.action == "drop" or not redacted.text.strip() or not hform:
        return

    branch = _resolve_git_branch(cwd)
    text_sha256 = hashlib.sha256(hform.encode("utf-8")).hexdigest()
    prompt_hash_16 = hashlib.sha256(redacted.text.encode("utf-8")).hexdigest()[:16]
    native_id = f"{session_id}:{prompt_id or prompt_hash_16}"
    event_id = "ev-" + hashlib.sha256(f"hook:{native_id}".encode()).hexdigest()[:16]
    kind = "queued" if non_human else ("slash" if redacted.text.startswith("/") else "prompt")
    now_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    author_class = "unknown" if non_human else "owner"

    row: dict[str, Any] = {
        "event_id": event_id,
        "source": "hook",
        "native_id": native_id,
        "session_id": session_id,
        "ts": now_utc,
        "cwd": cwd,
        "repo": None,
        "branch": branch,
        "pr_url": None,
        "author": None,
        "author_class": author_class,
        "kind": kind,
        "text": redacted.text,
        "text_sha256": text_sha256,
        "thread_state": None,
        "ingested_at": now_utc,
    }

    db_status = _check_regular_if_exists(db_path)
    wal_status = _check_regular_if_exists(Path(f"{db_path}-wal"))
    shm_status = _check_regular_if_exists(Path(f"{db_path}-shm"))
    if "insecure" in (db_status, wal_status, shm_status):
        return

    if db_status == "missing":
        _write_spool(spool_path, db_path.parent, row)
        return

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=rw", uri=True, timeout=0.2)
        if _check_regular_if_exists(db_path) != "ok":
            return
        ver_row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if ver_row is None or str(ver_row[0]) != "1":
            conn.close()
            conn = None
            _write_spool(spool_path, db_path.parent, row)
            return
        conn.execute(
            """
            INSERT OR IGNORE INTO events (
                event_id, source, native_id, session_id, ts, cwd, repo, branch,
                pr_url, author, author_class, kind, text, text_sha256, thread_state, ingested_at
            )
            SELECT
                :event_id, :source, :native_id, :session_id, :ts, :cwd, :repo, :branch,
                :pr_url, :author, :author_class, :kind, :text, :text_sha256,
                :thread_state, :ingested_at
            WHERE NOT EXISTS (
                SELECT 1 FROM event_aliases
                WHERE source = :source AND native_id = :native_id
            )
            """,
            row,
        )
        conn.commit()
    except sqlite3.Error:
        _write_spool(spool_path, db_path.parent, row)
    finally:
        if conn is not None:
            conn.close()


def main() -> None:
    with contextlib.suppress(BaseException):
        _run()
    sys.exit(0)


if __name__ == "__main__":
    main()
