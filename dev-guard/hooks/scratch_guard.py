"""PreToolUse & SessionEnd ownership guard for `safe-scratch` commands.

Validates single-command `safe-scratch` invocations, rejects shell metacharacters,
env-var spoofing, and caller-supplied auth flags, records `(session_id, thread_id)`
in `~/.local/share/safe-clean/scratch.db` (`PRAGMA user_version = 1`), and mints
30-second single-use capability tokens for `remove` and `clean`.

Pure Python 3.13+ standard library — never imports `safe_clean_lib` across plugins
and never honors `SAFE_CLEAN_STATE_DIR` environment variables.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import secrets
import shlex
import sqlite3
import stat
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from shell_wrappers import KEYWORDS, WRAPPERS

DB_USER_VERSION = 1
DB_FILENAME = "scratch.db"

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENTRY_ID_RE = re.compile(r"^sc-[0-9a-f]{12}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


class AttributionResult(TypedDict, total=False):
    """Typed return contract shared by `scratch_guard` and `docker_attribution`."""

    action: str
    rule: str
    reason: str
    permissionDecision: str
    permissionDecisionReason: str
    updatedInput: dict[str, Any]


_BLOCKED_INLINE_ENV_PREFIXES: tuple[str, ...] = (
    "CLAUDE_CODE_SESSION_ID=",
    "T3CODE_THREAD_ID=",
)
_DESTRUCTIVE_GUARD_ENV_PREFIXES: tuple[str, ...] = (
    "SAFE_CLEAN_STATE_DIR=",
    "SAFE_CLEAN_CONFIG_DIR=",
)
_FORBIDDEN_CALLER_FLAGS: frozenset[str] = frozenset(
    {"--cap-token", "--session-id", "--thread-id", "--human"}
)

_UV_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--cache-dir",
        "--config-file",
        "--directory",
        "--project",
        "--python",
        "--python-preference",
        "--python-fetch",
        "-p",
        "-C",
    }
)
_UV_RUN_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--with",
        "--with-editable",
        "--with-requirements",
        "--python",
        "--directory",
        "--project",
        "--env-file",
        "--group",
        "--only-group",
        "--no-group",
        "--extra",
        "--package",
        "-p",
        "-m",
        "-C",
    }
)

# Shared strict single-command metacharacter tokens (also imported by docker_attribution.py).
_SHELL_METACHAR_TOKENS: tuple[str, ...] = (
    "&&",
    "||",
    "<(",
    ">(",
    "$(",
    "&",
    ";",
    "|",
    "`",
    "\n",
    "\r",
    "#",
    ">",
    "<",
)

CLAUSE_SPLIT_RE = re.compile(r"&&|\|\||<\(|>\(|\$\(|[;&|`\n\r(){}]")

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS scratch_entries (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        thread_id TEXT,
        label TEXT NOT NULL,
        canonical_path TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('active', 'session_ended', 'removed'))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_scratch_entries_session_state
        ON scratch_entries (session_id, state)
    """,
    """
    CREATE TABLE IF NOT EXISTS capability_tokens (
        token TEXT PRIMARY KEY,
        op TEXT NOT NULL,
        target_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        expires_at REAL NOT NULL,
        used INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        thread_id TEXT,
        started_at TEXT NOT NULL,
        ended_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dry_run_plans (
        plan_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        items_json TEXT NOT NULL
    )
    """,
)


class ScratchGuardError(RuntimeError):
    """Fail-closed error raised on registry, permission, or schema violations."""


def default_state_dir() -> Path:
    """Return the fixed user-local state directory (never reads env vars)."""
    return Path.home() / ".local" / "share" / "safe-clean"


def find_shell_metacharacter(command: str) -> str | None:
    """Return the first forbidden shell metacharacter found in `command`, or None."""
    for tok in _SHELL_METACHAR_TOKENS:
        if tok in command:
            return tok
    if command.rstrip(" \t").endswith("\\"):
        return "trailing \\"
    return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _validated_thread_id() -> str | None:
    raw = os.environ.get("T3CODE_THREAD_ID")
    if not raw:
        return None
    if THREAD_ID_RE.fullmatch(raw):
        return raw
    return None


def verify_private_fd(
    fd: int,
    path: Path,
    *,
    is_dir: bool,
    label: str,
    error_cls: type[Exception] = ScratchGuardError,
) -> None:
    st = os.fstat(fd)
    expected = "0o700" if is_dir else "0o600"
    if is_dir and not stat.S_ISDIR(st.st_mode):
        raise error_cls(f"{label} is not a directory: {path}")
    if not is_dir and not stat.S_ISREG(st.st_mode):
        raise error_cls(f"{label} is not a regular file: {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise error_cls(f"{label} not owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise error_cls(
            f"{label} {path} has overly permissive mode "
            f"{oct(stat.S_IMODE(st.st_mode))}; expected {expected}"
        )


def _verify_private_path(path: Path, *, is_dir: bool, label: str) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if is_dir else 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise ScratchGuardError(
            f"{label} missing, symlinked, or inaccessible: {path}: {exc}"
        ) from exc
    try:
        verify_private_fd(fd, path, is_dir=is_dir, label=label)
    finally:
        os.close(fd)


def _ensure_private_dir(path: Path) -> None:
    if path.exists() or path.is_symlink():
        _verify_private_path(path, is_dir=True, label="State directory")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        os.mkdir(os.fspath(path), 0o700)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise ScratchGuardError(f"Failed to create state directory {path}: {exc}") from exc
    fd = os.open(os.fspath(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if created:
            st = os.fstat(fd)
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                raise ScratchGuardError(f"State directory not owned by current user: {path}")
            if stat.S_IMODE(st.st_mode) & 0o077:
                os.fchmod(fd, 0o700)
        verify_private_fd(fd, path, is_dir=True, label="State directory")
    finally:
        os.close(fd)


def _tighten_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        try:
            fd = os.open(os.fspath(sidecar), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and (stat.S_IMODE(st.st_mode) & 0o077):
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def _init_or_verify_schema(conn: sqlite3.Connection, *, create: bool) -> None:
    row = conn.execute("PRAGMA user_version").fetchone()
    version = int(row[0]) if row is not None else -1
    if version == DB_USER_VERSION:
        return
    if version != 0:
        raise ScratchGuardError(
            f"Unsupported scratch.db user_version={version}; expected {DB_USER_VERSION}"
        )
    if not create:
        raise ScratchGuardError("Scratch registry is uninitialized (user_version == 0)")

    conn.execute("BEGIN EXCLUSIVE")
    try:
        recheck = conn.execute("PRAGMA user_version").fetchone()
        recheck_ver = int(recheck[0]) if recheck is not None else -1
        if recheck_ver == DB_USER_VERSION:
            conn.rollback()
            return
        if recheck_ver != 0:
            raise ScratchGuardError(
                f"Unsupported scratch.db user_version={recheck_ver}; expected {DB_USER_VERSION}"
            )
        existing = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        if existing:
            raise ScratchGuardError(
                "Scratch registry has tables but PRAGMA user_version == 0; refusing to proceed"
            )
        for stmt in _SCHEMA_STATEMENTS:
            conn.execute(stmt)
        conn.execute(f"PRAGMA user_version = {DB_USER_VERSION}")
        conn.commit()
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()
        raise


def connect_scratch_db(
    state_dir: Path | None = None,
    *,
    create: bool = False,
    timeout: float = 5.0,
) -> sqlite3.Connection:
    """Open scratch.db with 0700/0600 checks, WAL mode, and user_version == 1."""
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_dir / DB_FILENAME

    if not create:
        if not resolved_dir.exists() and not resolved_dir.is_symlink():
            raise ScratchGuardError(f"Scratch registry does not exist: {db_path}")
        _verify_private_path(resolved_dir, is_dir=True, label="State directory")
        if not db_path.exists() and not db_path.is_symlink():
            raise ScratchGuardError(f"Scratch registry does not exist: {db_path}")
        _verify_private_path(db_path, is_dir=False, label="Registry database")
    else:
        _ensure_private_dir(resolved_dir)
        if db_path.exists() or db_path.is_symlink():
            _verify_private_path(db_path, is_dir=False, label="Registry database")
        else:
            try:
                fd = os.open(
                    os.fspath(db_path),
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                )
            except FileExistsError:
                _verify_private_path(db_path, is_dir=False, label="Registry database")
            except OSError as exc:
                raise ScratchGuardError(
                    f"Failed to create registry database {db_path}: {exc}"
                ) from exc
            else:
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)

    deadline = time.monotonic() + max(timeout, 0.05)
    try:
        conn = sqlite3.connect(str(db_path), timeout=timeout)
    except sqlite3.Error as exc:
        raise ScratchGuardError(f"Failed to open scratch registry {db_path}: {exc}") from exc

    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        for attempt in range(10):
            remaining = deadline - time.monotonic()
            busy_ms = max(1, int(remaining * 1000))
            conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                _init_or_verify_schema(conn, create=create)
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 9:
                    raise
                sleep_for = min(0.02 * (attempt + 1), max(0.0, deadline - time.monotonic()))
                if sleep_for <= 0:
                    raise
                time.sleep(sleep_for)
        remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
        conn.execute(f"PRAGMA busy_timeout = {remaining_ms}")
    except sqlite3.Error as exc:
        conn.close()
        raise ScratchGuardError(f"Scratch registry error ({db_path}): {exc}") from exc
    except Exception:
        conn.close()
        raise

    _tighten_wal_sidecars(db_path)
    return conn


def _upsert_session_on_conn(
    conn: sqlite3.Connection,
    session_id: str,
    thread_id: str | None,
) -> bool:
    """Ensure `sessions` has an active (`ended_at IS NULL`) row; returns True if written."""
    existing = conn.execute(
        "SELECT thread_id, ended_at FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    ts = _utc_now_iso()
    if (
        existing is not None
        and existing["ended_at"] is None
        and (thread_id is None or existing["thread_id"] == thread_id)
    ):
        has_stuck = (
            conn.execute(
                """
                SELECT 1 FROM scratch_entries
                WHERE session_id = ?
                    AND (
                        (state = 'session_ended' AND expires_at >= ?)
                        OR (
                            ? IS NOT NULL
                            AND state = 'active'
                            AND (thread_id IS NULL OR thread_id != ?)
                        )
                    )
                LIMIT 1
                """,
                (session_id, ts, thread_id, thread_id),
            ).fetchone()
            is not None
        )
        if not has_stuck:
            return False
    conn.execute(
        """
        INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
        VALUES (?, ?, ?, NULL)
        ON CONFLICT(session_id) DO UPDATE SET
            thread_id = COALESCE(excluded.thread_id, sessions.thread_id),
            ended_at = NULL
        """,
        (session_id, thread_id, ts),
    )
    conn.execute(
        """
        UPDATE scratch_entries
        SET state = 'active',
            thread_id = COALESCE(?, thread_id)
        WHERE session_id = ? AND state = 'session_ended' AND expires_at >= ?
        """,
        (thread_id, session_id, ts),
    )
    if thread_id is not None:
        conn.execute(
            """
            UPDATE scratch_entries
            SET thread_id = ?
            WHERE session_id = ? AND state = 'active'
            """,
            (thread_id, session_id),
        )
    return True


def upsert_session_record(
    session_id: str,
    thread_id: str | None = None,
    *,
    state_dir: Path | None = None,
    create: bool = True,
) -> None:
    """Upsert `(session_id, thread_id, started_at, ended_at=NULL)` into `sessions`."""
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ScratchGuardError(f"Invalid session_id: {session_id!r}")
    tid = thread_id if (thread_id and THREAD_ID_RE.fullmatch(thread_id)) else None
    conn = connect_scratch_db(state_dir=state_dir, create=create)
    try:
        if _upsert_session_on_conn(conn, session_id, tid):
            conn.commit()
    finally:
        conn.close()


def skip_flags(tokens: Sequence[str], idx: int, value_flags: frozenset[str]) -> int:
    n = len(tokens)
    while idx < n and tokens[idx].startswith("-") and tokens[idx] != "-":
        tok = tokens[idx]
        if tok == "--":
            return idx + 1
        if "=" in tok:
            idx += 1
            continue
        if tok in value_flags and idx + 1 < n:
            idx += 2
            continue
        idx += 1
    return idx


def basename(tok: str) -> str:
    return os.path.basename(tok.rstrip("/"))


def _is_scratch_bin(tok: str) -> bool:
    return basename(tok).split("@", 1)[0] in ("safe-scratch", "safe_scratch.py")


def _match_scratch_invocation(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """Match direct `safe-scratch` or `uv run .../safe_scratch.py` invocations.

    Returns (prefix, args), or None when `tokens` is not a direct invocation.
    """
    if not tokens:
        return None
    head = basename(tokens[0]).split("@", 1)[0]
    if head in ("safe-scratch", "safe_scratch.py"):
        return (tokens[:1], tokens[1:])

    if _PYTHON_BIN_RE.fullmatch(head):
        p_idx = 1
        n = len(tokens)
        while p_idx < n and tokens[p_idx].startswith("-") and tokens[p_idx] != "-":
            ptok = tokens[p_idx]
            if ptok == "--":
                p_idx += 1
                break
            if (
                ptok.startswith("-")
                and not ptok.startswith("--")
                and len(ptok) >= 2
                and "m" in ptok[1:]
            ):
                m_pos = ptok.index("m", 1)
                rest = ptok[m_pos + 1 :]
                if rest:
                    if rest.rsplit(".", 1)[-1] == "safe_scratch":
                        return (tokens[: p_idx + 1], tokens[p_idx + 1 :])
                    return None
                if p_idx + 1 < n and tokens[p_idx + 1].rsplit(".", 1)[-1] == "safe_scratch":
                    return (tokens[: p_idx + 2], tokens[p_idx + 2 :])
                return None
            if ptok in ("-c", "-W", "-X"):
                p_idx += 2
                continue
            p_idx += 1
        if p_idx < n and basename(tokens[p_idx]) in ("safe-scratch", "safe_scratch.py"):
            return (tokens[: p_idx + 1], tokens[p_idx + 1 :])
        return None

    if head == "uvx":
        run_idx = skip_flags(tokens, 1, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
        if run_idx < len(tokens) and _is_scratch_bin(tokens[run_idx]):
            return (tokens[: run_idx + 1], tokens[run_idx + 1 :])
        return None

    if head == "uv":
        uv_idx = skip_flags(tokens, 1, _UV_GLOBAL_VALUE_FLAGS)
        if uv_idx < len(tokens) and tokens[uv_idx] == "run":
            run_idx = skip_flags(tokens, uv_idx + 1, _UV_RUN_VALUE_FLAGS)
            if run_idx < len(tokens):
                sub_match = _match_scratch_invocation(tokens[run_idx:])
                if sub_match is not None:
                    sub_prefix, sub_args = sub_match
                    return (tokens[:run_idx] + sub_prefix, sub_args)
        if uv_idx + 1 < len(tokens) and tokens[uv_idx] == "tool" and tokens[uv_idx + 1] == "run":
            run_idx = skip_flags(tokens, uv_idx + 2, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
            if run_idx < len(tokens) and _is_scratch_bin(tokens[run_idx]):
                return (tokens[: run_idx + 1], tokens[run_idx + 1 :])
    return None


def _peel_leading_assignments_and_wrappers(tokens: list[str]) -> list[str]:
    """Peel leading shell keywords, VAR=val assignments, and known wrappers."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok in KEYWORDS or ENV_ASSIGN_RE.fullmatch(tok):
            idx += 1
            continue
        base = basename(tok)
        if base in WRAPPERS:
            val_flags = WRAPPERS[base]
            idx = skip_flags(tokens, idx + 1, val_flags)
            continue
        break
    return tokens[idx:]


def _command_invokes_safe_scratch(command: str) -> bool:
    """Return True if any clause in `command` invokes safe-scratch as a command."""
    for clause in CLAUSE_SPLIT_RE.split(command):
        clause = clause.strip()
        if not clause:
            continue
        if "safe-scratch" not in clause and "safe_scratch" not in clause:
            stripped = clause.replace('"', "").replace("'", "").replace("\\", "")
            if "safe-scratch" not in stripped and "safe_scratch" not in stripped:
                continue
        # Handle `VAR=$(safe-scratch ...)` where the outer clause is `VAR=`
        try:
            tokens = shlex.split(clause, comments=False, posix=True)
        except ValueError:
            # Unparseable quoting while mentioning safe-scratch: treat as invocation (fail closed).
            return True
        peeled = _peel_leading_assignments_and_wrappers(tokens)
        if _match_scratch_invocation(peeled) is not None:
            return True
    return False


def block_result(rule: str, reason: str) -> AttributionResult:
    return {"action": "block", "rule": rule, "reason": reason}


def _has_forbidden_caller_flag(args: list[str]) -> str | None:
    for tok in args:
        flag = tok.split("=", 1)[0]
        if flag in _FORBIDDEN_CALLER_FLAGS:
            return flag
    return None


def _validate_ttl_hours(raw_ttl: str) -> str | None:
    try:
        val = float(raw_ttl)
    except ValueError:
        return f"Invalid --ttl-hours value: {raw_ttl!r}"
    if not math.isfinite(val) or val <= 0:
        return f"--ttl-hours must be positive and finite, got {raw_ttl!r}"
    return None


def _parse_create_args(args: list[str]) -> tuple[str, list[str]] | str:
    """Validate `safe-scratch create <label> [--ttl-hours N]` args.

    Returns (label, normalized_args) on success, or an error string.
    """
    label: str | None = None
    out: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--ttl-hours" or tok.startswith("--ttl-hours="):
            if tok == "--ttl-hours":
                if idx + 1 >= len(args):
                    return "`safe-scratch create --ttl-hours` requires a numeric value."
                raw_ttl = args[idx + 1]
                step = 2
            else:
                raw_ttl = tok.split("=", 1)[1]
                step = 1
            ttl_err = _validate_ttl_hours(raw_ttl)
            if ttl_err is not None:
                return ttl_err
            out.extend(["--ttl-hours", raw_ttl])
            idx += step
            continue
        if tok.startswith("-"):
            return f"Unsupported flag for `safe-scratch create`: {tok!r}"
        if label is not None:
            return f"Unexpected extra positional argument for `safe-scratch create`: {tok!r}"
        if not LABEL_RE.fullmatch(tok):
            return f"Invalid scratch label {tok!r}: must match {LABEL_RE.pattern}"
        label = tok
        out.append(tok)
        idx += 1
    if label is None:
        return "`safe-scratch create` requires a <label> argument."
    return (label, out)


def _mint_capability_and_verify(
    *,
    op: str,
    target_id: str,
    session_id: str,
    thread_id: str | None,
    state_dir: Path | None,
) -> tuple[str | None, str | None]:
    """Verify ownership (for remove), upsert session, and mint a 30s capability token.

    Returns (token, error_reason).
    """
    conn = connect_scratch_db(state_dir=state_dir, create=False)
    try:
        wrote_session = _upsert_session_on_conn(conn, session_id, thread_id)
        if op == "remove":
            row = conn.execute(
                "SELECT session_id, state FROM scratch_entries WHERE id = ?",
                (target_id,),
            ).fetchone()
            if (
                row is None
                or str(row["session_id"]) != session_id
                or str(row["state"]) not in ("active", "session_ended")
            ):
                if wrote_session:
                    conn.commit()
                return (
                    None,
                    f"Scratch entry `{target_id}` is not owned by this session "
                    "or has already been removed.",
                )
        token = secrets.token_hex(32)
        expires_at = time.time() + 30.0
        conn.execute(
            """
            INSERT INTO capability_tokens (token, op, target_id, session_id, expires_at, used)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (token, op, target_id, session_id, expires_at),
        )
        conn.commit()
        return (token, None)
    finally:
        conn.close()


def _maybe_upsert_session(resolved_dir: Path, session_id: str, thread_id: str | None) -> None:
    db_path = resolved_dir / DB_FILENAME
    if db_path.exists() or db_path.is_symlink():
        upsert_session_record(session_id, thread_id, state_dir=resolved_dir, create=False)


def _allow_rewritten(tool_input: dict[str, Any], rewritten: str, reason: str) -> AttributionResult:
    return {
        "permissionDecision": "allow",
        "permissionDecisionReason": reason,
        "updatedInput": {**tool_input, "command": rewritten},
    }


def _dispatch_scratch_subcommand(
    *,
    prefix: list[str],
    subcmd: str,
    sub_args: list[str],
    tool_input: dict[str, Any],
    session_id: str,
    thread_id: str | None,
    resolved_dir: Path,
) -> AttributionResult:
    if subcmd == "create":
        parsed = _parse_create_args(sub_args)
        if isinstance(parsed, str):
            return block_result("safe-scratch-invalid", parsed)
        _, normalized = parsed
        _maybe_upsert_session(resolved_dir, session_id, thread_id)
        extra = ["--session-id", session_id]
        if thread_id is not None:
            extra.extend(["--thread-id", thread_id])
        return _allow_rewritten(
            tool_input,
            shlex.join([*prefix, "create", *normalized, *extra]),
            "safe-scratch create bound to hook session_id",
        )

    if subcmd == "path":
        if len(sub_args) != 1 or not ENTRY_ID_RE.fullmatch(sub_args[0]):
            return block_result(
                "safe-scratch-invalid",
                "`safe-scratch path` requires a single valid entry ID (`sc-<12hex>`).",
            )
        _maybe_upsert_session(resolved_dir, session_id, thread_id)
        return _allow_rewritten(
            tool_input,
            shlex.join([*prefix, "path", sub_args[0], "--session-id", session_id]),
            "safe-scratch path bound to hook session_id",
        )

    if subcmd == "list":
        if any(a != "--include-removed" for a in sub_args):
            return block_result(
                "safe-scratch-invalid",
                "`safe-scratch list` accepts only optional `--include-removed`.",
            )
        _maybe_upsert_session(resolved_dir, session_id, thread_id)
        return _allow_rewritten(
            tool_input,
            shlex.join([*prefix, "list", *sub_args, "--session-id", session_id]),
            "safe-scratch list bound to hook session_id",
        )

    if subcmd == "remove":
        if len(sub_args) != 1 or not ENTRY_ID_RE.fullmatch(sub_args[0]):
            return block_result(
                "safe-scratch-invalid",
                "`safe-scratch remove` requires a single valid entry ID (`sc-<12hex>`).",
            )
        entry_id = sub_args[0]
        token, err = _mint_capability_and_verify(
            op="remove",
            target_id=entry_id,
            session_id=session_id,
            thread_id=thread_id,
            state_dir=resolved_dir,
        )
        if err is not None or token is None:
            return block_result("safe-scratch-not-owned", err or "Scratch ownership check failed.")
        return _allow_rewritten(
            tool_input,
            shlex.join([*prefix, "remove", entry_id, "--cap-token", token]),
            "safe-scratch remove authorized with capability token",
        )

    if subcmd == "clean":
        if sub_args:
            return block_result("safe-scratch-invalid", "`safe-scratch clean` takes no arguments.")
        token, err = _mint_capability_and_verify(
            op="clean",
            target_id="*",
            session_id=session_id,
            thread_id=thread_id,
            state_dir=resolved_dir,
        )
        if err is not None or token is None:
            return block_result(
                "safe-scratch-not-owned", err or "Scratch clean authorization failed."
            )
        return _allow_rewritten(
            tool_input,
            shlex.join([*prefix, "clean", "--cap-token", token]),
            "safe-scratch clean authorized with capability token",
        )

    if subcmd == "gc":
        if sub_args and sub_args != ["--dry-run"]:
            return block_result(
                "safe-scratch-invalid",
                "`safe-scratch gc` only allows `--dry-run` for agents.",
            )
        _maybe_upsert_session(resolved_dir, session_id, thread_id)
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch gc dry-run allowed",
        }

    return block_result(
        "safe-scratch-invalid",
        f"Unsupported `safe-scratch` subcommand: {subcmd!r}.",
    )


def check_scratch_command(
    tool_input: dict[str, Any],
    session_id: str | None,
    *,
    state_dir: Path | None = None,
) -> AttributionResult | None:
    """Validate and rewrite a `safe-scratch` Bash command.

    Returns:
      - None if the command does not invoke `safe-scratch` (or defers to destructive_guard).
      - {"action": "block", "rule": ..., "reason": ...} to hard-block (exit 2).
      - {"permissionDecision": "allow", "permissionDecisionReason": ..., "updatedInput": ...}
        to allow with canonical rewritten command (preserving all other tool_input fields).
    """
    raw_command = str(tool_input.get("command", ""))
    command = raw_command.strip(" \t")
    if not command:
        return None

    # Fast single-command path: parse once when there are no shell metacharacters.
    meta = find_shell_metacharacter(command)
    if meta is not None:
        if not _command_invokes_safe_scratch(command):
            return None
        return block_result(
            "safe-scratch-smuggling",
            f"`safe-scratch` must be run as a standalone simple command with no shell "
            f"metacharacters (found `{meta}`). Run `safe-scratch create <label>` in its own "
            "Bash call, then use the printed path in subsequent calls.",
        )

    try:
        tokens = shlex.split(command, comments=False, posix=True)
    except ValueError as exc:
        if "safe-scratch" in command or "safe_scratch" in command:
            return block_result(
                "safe-scratch-smuggling",
                f"Could not parse `safe-scratch` command safely ({exc}); blocking fail-closed.",
            )
        return None

    peeled = _peel_leading_assignments_and_wrappers(tokens)
    peeled_match = _match_scratch_invocation(peeled)
    if peeled_match is None:
        return None

    # Defer actual leading SAFE_CLEAN_STATE_DIR= / SAFE_CLEAN_CONFIG_DIR= assignments
    # (before the safe-scratch invocation) to destructive_guard so both normal and
    # GUARD_BYPASS=1 paths emit the same `safe-clean-env-override` rule.
    lead_count = len(tokens) - len(peeled)
    if any(
        tok.startswith(prefix)
        for tok in tokens[:lead_count]
        for prefix in _DESTRUCTIVE_GUARD_ENV_PREFIXES
    ):
        return None

    # Defer `safe-scratch gc --apply` (and `--apply=...`) to destructive_guard so both
    # normal and GUARD_BYPASS=1 paths emit the same `safe-clean-agent-apply` rule.
    _, peeled_args = peeled_match
    if (
        peeled_args
        and peeled_args[0] == "gc"
        and any(a == "--apply" or a.startswith("--apply=") for a in peeled_args[1:])
    ):
        return None

    if "--" in tokens:
        return block_result(
            "safe-scratch-smuggling",
            "`--` is not allowed in `safe-scratch` commands.",
        )

    # Reject inline session/thread env overrides before checking wrappers.
    for tok in tokens:
        if any(tok.startswith(prefix) for prefix in _BLOCKED_INLINE_ENV_PREFIXES):
            return block_result(
                "safe-scratch-spoof",
                f"Overriding `{tok.split('=', 1)[0]}` on `safe-scratch` commands is not allowed.",
            )

    matched = _match_scratch_invocation(tokens)
    if matched is None:
        return block_result(
            "safe-scratch-smuggling",
            "`safe-scratch` must be invoked directly (no shell wrappers or inline env overrides).",
        )

    prefix, args = matched
    if not args:
        return block_result("safe-scratch-invalid", "`safe-scratch` requires a subcommand.")

    forbidden_flag = _has_forbidden_caller_flag(args)
    if forbidden_flag is not None:
        return block_result(
            "safe-scratch-spoof",
            f"Caller-supplied `{forbidden_flag}` is not allowed; `dev-guard` injects session "
            "ownership and capability tokens automatically.",
        )

    if not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return block_result(
            "safe-scratch-invalid-session",
            "Missing or invalid hook `session_id`; cannot authorize `safe-scratch` command.",
        )

    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    return _dispatch_scratch_subcommand(
        prefix=prefix,
        subcmd=args[0],
        sub_args=args[1:],
        tool_input=tool_input,
        session_id=session_id,
        thread_id=_validated_thread_id(),
        resolved_dir=resolved_dir,
    )


def mark_session_scratch_ended(
    session_id: str,
    *,
    state_dir: Path | None = None,
) -> None:
    """Mark a session's active scratch entries as `session_ended` and stamp `sessions.ended_at`.

    Best-effort within the 1.5s SessionEnd hook budget; does not delete files.
    """
    if not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_dir / DB_FILENAME
    if not db_path.exists() and not db_path.is_symlink():
        return
    try:
        conn = connect_scratch_db(state_dir=resolved_dir, create=False, timeout=1.5)
    except (ScratchGuardError, sqlite3.Error, OSError):
        return
    try:
        ts = _utc_now_iso()
        conn.execute(
            """
            INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
            VALUES (?, NULL, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET ended_at = excluded.ended_at
            """,
            (session_id, ts, ts),
        )
        conn.execute(
            """
            UPDATE scratch_entries
            SET state = 'session_ended'
            WHERE session_id = ? AND state = 'active'
            """,
            (session_id,),
        )
        conn.commit()
    except (sqlite3.Error, OSError):
        pass
    finally:
        conn.close()
