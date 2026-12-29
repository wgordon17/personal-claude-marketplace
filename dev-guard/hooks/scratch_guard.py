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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shell_wrappers import KEYWORDS, WRAPPERS

DB_USER_VERSION = 1
DB_FILENAME = "scratch.db"

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENTRY_ID_RE = re.compile(r"^sc-[0-9a-f]{12}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")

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

_CLAUSE_SPLIT_RE = re.compile(r"&&|\|\||<\(|>\(|\$\(|[;&|`\n\r(){}]")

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


def _verify_private_fd(fd: int, path: Path, *, is_dir: bool, label: str) -> None:
    st = os.fstat(fd)
    expected = "0o700" if is_dir else "0o600"
    if is_dir and not stat.S_ISDIR(st.st_mode):
        raise ScratchGuardError(f"{label} is not a directory: {path}")
    if not is_dir and not stat.S_ISREG(st.st_mode):
        raise ScratchGuardError(f"{label} is not a regular file: {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise ScratchGuardError(f"{label} not owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise ScratchGuardError(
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
        _verify_private_fd(fd, path, is_dir=is_dir, label=label)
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
        _verify_private_fd(fd, path, is_dir=True, label="State directory")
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

    try:
        conn = sqlite3.connect(str(db_path), timeout=timeout)
    except sqlite3.Error as exc:
        raise ScratchGuardError(f"Failed to open scratch registry {db_path}: {exc}") from exc

    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        conn.execute("PRAGMA foreign_keys = ON")
        for attempt in range(10):
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                _init_or_verify_schema(conn, create=create)
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except sqlite3.Error as exc:
        conn.close()
        raise ScratchGuardError(f"Scratch registry error ({db_path}): {exc}") from exc
    except Exception:
        conn.close()
        raise

    _tighten_wal_sidecars(db_path)
    return conn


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
        ts = _utc_now_iso()
        conn.execute(
            """
            INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
            VALUES (?, ?, ?, NULL)
            ON CONFLICT(session_id) DO UPDATE SET
                thread_id = COALESCE(excluded.thread_id, sessions.thread_id),
                ended_at = NULL
            """,
            (session_id, tid, ts),
        )
        conn.commit()
    finally:
        conn.close()


def _skip_flags(tokens: list[str], idx: int, value_flags: frozenset[str]) -> int:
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


def _basename(tok: str) -> str:
    return os.path.basename(tok.rstrip("/"))


def _match_scratch_invocation(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """Match direct `safe-scratch` or `uv run .../safe_scratch.py` invocations.

    Returns (prefix, args), or None when `tokens` is not a direct invocation.
    """
    if not tokens:
        return None
    head = _basename(tokens[0]).split("@", 1)[0]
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
            if ptok == "-m" and p_idx + 1 < n:
                if tokens[p_idx + 1].rsplit(".", 1)[-1] == "safe_scratch":
                    return (tokens[: p_idx + 2], tokens[p_idx + 2 :])
                return None
            if ptok.startswith("-m") and len(ptok) > 2:
                if ptok[2:].rsplit(".", 1)[-1] == "safe_scratch":
                    return (tokens[: p_idx + 1], tokens[p_idx + 1 :])
                return None
            if ptok in ("-c", "-W", "-X"):
                p_idx += 2
                continue
            p_idx += 1
        if p_idx < n and _basename(tokens[p_idx]) in ("safe-scratch", "safe_scratch.py"):
            return (tokens[: p_idx + 1], tokens[p_idx + 1 :])
        return None

    if head == "uvx":
        run_idx = _skip_flags(tokens, 1, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
        if run_idx < len(tokens) and _basename(tokens[run_idx]).split("@", 1)[0] in (
            "safe-scratch",
            "safe_scratch.py",
        ):
            return (tokens[: run_idx + 1], tokens[run_idx + 1 :])
        return None

    if head == "uv":
        uv_idx = _skip_flags(tokens, 1, _UV_GLOBAL_VALUE_FLAGS)
        if uv_idx < len(tokens) and tokens[uv_idx] == "run":
            run_idx = _skip_flags(tokens, uv_idx + 1, _UV_RUN_VALUE_FLAGS)
            if run_idx < len(tokens):
                sub_match = _match_scratch_invocation(tokens[run_idx:])
                if sub_match is not None:
                    sub_prefix, sub_args = sub_match
                    return (tokens[:run_idx] + sub_prefix, sub_args)
        if uv_idx + 1 < len(tokens) and tokens[uv_idx] == "tool" and tokens[uv_idx + 1] == "run":
            run_idx = _skip_flags(tokens, uv_idx + 2, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
            if run_idx < len(tokens) and _basename(tokens[run_idx]).split("@", 1)[0] in (
                "safe-scratch",
                "safe_scratch.py",
            ):
                return (tokens[: run_idx + 1], tokens[run_idx + 1 :])
    return None


def _peel_leading_assignments_and_wrappers(tokens: list[str]) -> list[str]:
    """Peel leading shell keywords, VAR=val assignments, and known wrappers."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok in KEYWORDS or _ENV_ASSIGN_RE.fullmatch(tok):
            idx += 1
            continue
        base = _basename(tok)
        if base in WRAPPERS:
            val_flags = WRAPPERS[base]
            idx = _skip_flags(tokens, idx + 1, val_flags)
            continue
        break
    return tokens[idx:]


def _command_invokes_safe_scratch(command: str) -> bool:
    """Return True if any clause in `command` invokes safe-scratch as a command."""
    for clause in _CLAUSE_SPLIT_RE.split(command):
        clause = clause.strip()
        if not clause:
            continue
        # Handle `VAR=$(safe-scratch ...)` where the outer clause is `VAR=`
        try:
            tokens = shlex.split(clause, comments=False, posix=True)
        except ValueError:
            # Unparseable quoting while mentioning safe-scratch: treat as invocation (fail closed).
            if "safe-scratch" in clause or "safe_scratch" in clause:
                return True
            continue
        peeled = _peel_leading_assignments_and_wrappers(tokens)
        if _match_scratch_invocation(peeled) is not None:
            return True
    return False


def _block(rule: str, reason: str) -> dict[str, Any]:
    return {"action": "block", "rule": rule, "reason": reason}


def _has_forbidden_caller_flag(args: list[str]) -> str | None:
    for tok in args:
        flag = tok.split("=", 1)[0]
        if flag in _FORBIDDEN_CALLER_FLAGS:
            return flag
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
        if tok == "--ttl-hours":
            if idx + 1 >= len(args):
                return "`safe-scratch create --ttl-hours` requires a numeric value."
            raw_ttl = args[idx + 1]
            try:
                val = float(raw_ttl)
            except ValueError:
                return f"Invalid --ttl-hours value: {raw_ttl!r}"
            if not math.isfinite(val) or val <= 0:
                return f"--ttl-hours must be positive and finite, got {raw_ttl!r}"
            out.extend(["--ttl-hours", raw_ttl])
            idx += 2
            continue
        if tok.startswith("--ttl-hours="):
            raw_ttl = tok.split("=", 1)[1]
            try:
                val = float(raw_ttl)
            except ValueError:
                return f"Invalid --ttl-hours value: {raw_ttl!r}"
            if not math.isfinite(val) or val <= 0:
                return f"--ttl-hours must be positive and finite, got {raw_ttl!r}"
            out.extend(["--ttl-hours", raw_ttl])
            idx += 1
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
        ts = _utc_now_iso()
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


def check_scratch_command(
    tool_input: dict[str, Any],
    session_id: str | None,
    *,
    state_dir: Path | None = None,
) -> dict[str, Any] | None:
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

    # Defer SAFE_CLEAN_STATE_DIR= / SAFE_CLEAN_CONFIG_DIR= to destructive_guard so
    # both normal and GUARD_BYPASS=1 paths emit the same `safe-clean-env-override` rule.
    if any(prefix in command for prefix in _DESTRUCTIVE_GUARD_ENV_PREFIXES):
        return None

    if not _command_invokes_safe_scratch(command):
        return None

    # Defer `safe-scratch gc --apply` to destructive_guard so both normal and
    # GUARD_BYPASS=1 paths emit the same `safe-clean-agent-apply` rule.
    try:
        raw_tokens = shlex.split(command, comments=False, posix=True)
    except ValueError:
        raw_tokens = []
    if raw_tokens:
        peeled_raw = _peel_leading_assignments_and_wrappers(raw_tokens)
        matched_raw = _match_scratch_invocation(peeled_raw)
        if matched_raw is not None:
            _, raw_args = matched_raw
            if raw_args and raw_args[0] == "gc" and "--apply" in raw_args[1:]:
                return None

    # Strict single-command metacharacter rejection (blocks compounds, subshells, pipes, #, etc.).
    meta = find_shell_metacharacter(command)
    if meta is not None:
        return _block(
            "safe-scratch-smuggling",
            f"`safe-scratch` must be run as a standalone simple command with no shell "
            f"metacharacters (found `{meta}`). Run `safe-scratch create <label>` in its own "
            "Bash call, then use the printed path in subsequent calls.",
        )

    try:
        tokens = shlex.split(command, comments=False, posix=True)
    except ValueError as exc:
        return _block(
            "safe-scratch-smuggling",
            f"Could not parse `safe-scratch` command safely ({exc}); blocking fail-closed.",
        )

    if "--" in tokens:
        return _block(
            "safe-scratch-smuggling",
            "`--` is not allowed in `safe-scratch` commands.",
        )

    # Reject inline session/thread env overrides before checking wrappers.
    for tok in tokens:
        if any(tok.startswith(prefix) for prefix in _BLOCKED_INLINE_ENV_PREFIXES):
            return _block(
                "safe-scratch-spoof",
                f"Overriding `{tok.split('=', 1)[0]}` on `safe-scratch` commands is not allowed.",
            )

    matched = _match_scratch_invocation(tokens)
    if matched is None:
        return _block(
            "safe-scratch-smuggling",
            "`safe-scratch` must be invoked directly (no shell wrappers or inline env overrides).",
        )

    prefix, args = matched
    if not args:
        return _block("safe-scratch-invalid", "`safe-scratch` requires a subcommand.")

    forbidden_flag = _has_forbidden_caller_flag(args)
    if forbidden_flag is not None:
        return _block(
            "safe-scratch-spoof",
            f"Caller-supplied `{forbidden_flag}` is not allowed; `dev-guard` injects session "
            "ownership and capability tokens automatically.",
        )

    if not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return _block(
            "safe-scratch-invalid-session",
            "Missing or invalid hook `session_id`; cannot authorize `safe-scratch` command.",
        )

    subcmd = args[0]
    sub_args = args[1:]
    thread_id = _validated_thread_id()
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_dir / DB_FILENAME

    if subcmd == "create":
        parsed = _parse_create_args(sub_args)
        if isinstance(parsed, str):
            return _block("safe-scratch-invalid", parsed)
        _, normalized = parsed
        if db_path.exists() or db_path.is_symlink():
            upsert_session_record(session_id, thread_id, state_dir=resolved_dir, create=False)
        extra = ["--session-id", session_id]
        if thread_id is not None:
            extra.extend(["--thread-id", thread_id])
        rewritten = shlex.join([*prefix, "create", *normalized, *extra])
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch create bound to hook session_id",
            "updatedInput": {**tool_input, "command": rewritten},
        }

    if subcmd == "path":
        if len(sub_args) != 1 or not ENTRY_ID_RE.fullmatch(sub_args[0]):
            return _block(
                "safe-scratch-invalid",
                "`safe-scratch path` requires a single valid entry ID (`sc-<12hex>`).",
            )
        if db_path.exists() or db_path.is_symlink():
            upsert_session_record(session_id, thread_id, state_dir=resolved_dir, create=False)
        rewritten = shlex.join([*prefix, "path", sub_args[0], "--session-id", session_id])
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch path bound to hook session_id",
            "updatedInput": {**tool_input, "command": rewritten},
        }

    if subcmd == "list":
        if any(a != "--include-removed" for a in sub_args):
            return _block(
                "safe-scratch-invalid",
                "`safe-scratch list` accepts only optional `--include-removed`.",
            )
        if db_path.exists() or db_path.is_symlink():
            upsert_session_record(session_id, thread_id, state_dir=resolved_dir, create=False)
        rewritten = shlex.join([*prefix, "list", *sub_args, "--session-id", session_id])
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch list bound to hook session_id",
            "updatedInput": {**tool_input, "command": rewritten},
        }

    if subcmd == "remove":
        if len(sub_args) != 1 or not ENTRY_ID_RE.fullmatch(sub_args[0]):
            return _block(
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
            return _block("safe-scratch-not-owned", err or "Scratch ownership check failed.")
        rewritten = shlex.join([*prefix, "remove", entry_id, "--cap-token", token])
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch remove authorized with capability token",
            "updatedInput": {**tool_input, "command": rewritten},
        }

    if subcmd == "clean":
        if sub_args:
            return _block("safe-scratch-invalid", "`safe-scratch clean` takes no arguments.")
        token, err = _mint_capability_and_verify(
            op="clean",
            target_id="*",
            session_id=session_id,
            thread_id=thread_id,
            state_dir=resolved_dir,
        )
        if err is not None or token is None:
            return _block("safe-scratch-not-owned", err or "Scratch clean authorization failed.")
        rewritten = shlex.join([*prefix, "clean", "--cap-token", token])
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch clean authorized with capability token",
            "updatedInput": {**tool_input, "command": rewritten},
        }

    if subcmd == "gc":
        if sub_args and sub_args != ["--dry-run"]:
            return _block(
                "safe-scratch-invalid",
                "`safe-scratch gc` only allows `--dry-run` for agents.",
            )
        if db_path.exists() or db_path.is_symlink():
            upsert_session_record(session_id, thread_id, state_dir=resolved_dir, create=False)
        return {
            "permissionDecision": "allow",
            "permissionDecisionReason": "safe-scratch gc dry-run allowed",
        }

    return _block(
        "safe-scratch-invalid",
        f"Unsupported `safe-scratch` subcommand: {subcmd!r}.",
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
