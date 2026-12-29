"""SQLite WAL scratch registry, capability tokens, and flock lease helpers."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from safe_clean_lib import DB_USER_VERSION

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENTRY_ID_RE = re.compile(r"^sc-[0-9a-f]{12}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

LEASE_FILENAME = ".lease.lock"
DB_FILENAME = "scratch.db"

CapabilityOp = Literal["remove", "clean"]


class RegistryError(RuntimeError):
    """Base error for fail-closed registry operations."""


class ValidationError(RegistryError):
    """Raised when an identifier or parameter fails strict validation."""


class CapabilityError(RegistryError):
    """Raised when a capability token is missing, invalid, expired, or reused."""


class LeaseHeldError(RegistryError):
    """Raised when a scratch entry's flock lease is currently held."""


@dataclass(frozen=True)
class ScratchEntry:
    id: str
    session_id: str
    thread_id: str | None
    label: str
    canonical_path: str
    created_at: str
    expires_at: str
    state: str


def default_state_dir() -> Path:
    """Return the fixed user-local state directory (never reads env vars)."""
    return Path.home() / ".local" / "share" / "safe-clean"


def default_scratch_root() -> Path:
    """Return the fixed user-local scratch root (never reads env vars)."""
    return Path.home() / ".cache" / "agent-scratch"


def validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise ValidationError(
            f"Invalid session_id {session_id!r}: must match {SESSION_ID_RE.pattern}"
        )
    return session_id


def validate_entry_id(entry_id: str) -> str:
    if not isinstance(entry_id, str) or not ENTRY_ID_RE.fullmatch(entry_id):
        raise ValidationError(f"Invalid entry id {entry_id!r}: must match {ENTRY_ID_RE.pattern}")
    return entry_id


def validate_label(label: str) -> str:
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise ValidationError(f"Invalid label {label!r}: must match {LABEL_RE.pattern}")
    return label


def validate_thread_id(thread_id: str | None) -> str | None:
    if thread_id is None:
        return None
    if not isinstance(thread_id, str) or not THREAD_ID_RE.fullmatch(thread_id):
        raise ValidationError(f"Invalid thread_id {thread_id!r}: must match {THREAD_ID_RE.pattern}")
    return thread_id


def _validate_capability_target(op: str, target_id: str) -> None:
    if op == "clean":
        if target_id != "*":
            raise ValidationError("Capability target_id for op='clean' must be '*'")
    elif op == "remove":
        validate_entry_id(target_id)
    else:
        raise ValidationError(f"Unsupported capability op {op!r}")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(ts: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _ensure_private_dir(path: Path) -> None:
    if path.exists() or path.is_symlink():
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise RegistryError(f"Refusing symlink state directory: {path}")
        if not stat.S_ISDIR(st.st_mode):
            raise RegistryError(f"State path is not a directory: {path}")
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise RegistryError(f"State directory not owned by current user: {path}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise RegistryError(
                f"State directory {path} has overly permissive mode "
                f"{oct(stat.S_IMODE(st.st_mode))}; expected 0o700"
            )
        return

    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RegistryError(f"State directory verification failed: {path}")


def _verify_private_file(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RegistryError(f"Refusing symlink registry database: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise RegistryError(f"Registry database is not a regular file: {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise RegistryError(f"Registry database not owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise RegistryError(
            f"Registry database {path} has overly permissive mode {oct(stat.S_IMODE(st.st_mode))}; "
            "expected 0o600"
        )


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scratch_entries (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    thread_id TEXT,
    label TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active', 'session_ended', 'removed'))
);

CREATE INDEX IF NOT EXISTS idx_scratch_entries_session_state
    ON scratch_entries (session_id, state);

CREATE TABLE IF NOT EXISTS capability_tokens (
    token TEXT PRIMARY KEY,
    op TEXT NOT NULL,
    target_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    thread_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE TABLE IF NOT EXISTS dry_run_plans (
    plan_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    items_json TEXT NOT NULL
);
"""


def connect_registry(state_dir: Path | None = None, *, create: bool = True) -> sqlite3.Connection:
    """Open scratch.db with WAL mode, 0700/0600 checks, and user_version == 1."""
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_dir / DB_FILENAME

    if not create:
        if not resolved_dir.exists() or not db_path.exists():
            raise RegistryError(f"Scratch registry does not exist: {db_path}")
        _ensure_private_dir(resolved_dir)
        _verify_private_file(db_path)
    else:
        _ensure_private_dir(resolved_dir)
        if db_path.exists() or db_path.is_symlink():
            _verify_private_file(db_path)
        else:
            fd = os.open(
                str(db_path),
                os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
            )
            os.close(fd)
            os.chmod(db_path, 0o600)

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")

        version_row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(version_row[0]) if version_row is not None else -1

        if user_version == 0:
            existing_tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            if existing_tables:
                raise RegistryError(
                    "Scratch registry has tables but PRAGMA user_version == 0; refusing to proceed"
                )
            if not create:
                raise RegistryError("Scratch registry is uninitialized (user_version == 0)")
            conn.executescript(_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {DB_USER_VERSION}")
            conn.commit()
        elif user_version != DB_USER_VERSION:
            raise RegistryError(
                f"Unsupported scratch.db user_version={user_version}; expected {DB_USER_VERSION}"
            )
    except Exception:
        conn.close()
        raise

    # Tighten WAL/SHM sidecars if created under a looser umask.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists() and not sidecar.is_symlink():
            with contextlib.suppress(OSError):
                os.chmod(sidecar, 0o600)

    return conn


def upsert_session(
    conn: sqlite3.Connection,
    session_id: str,
    thread_id: str | None = None,
    *,
    now: datetime | None = None,
) -> None:
    validate_session_id(session_id)
    validate_thread_id(thread_id)
    ts = _format_iso(_utc_now(now))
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
    conn.commit()


def mark_session_ended(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    now: datetime | None = None,
) -> int:
    validate_session_id(session_id)
    ts = _format_iso(_utc_now(now))
    conn.execute(
        """
        INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
        VALUES (?, NULL, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET ended_at = excluded.ended_at
        """,
        (session_id, ts, ts),
    )
    cur = conn.execute(
        """
        UPDATE scratch_entries
        SET state = 'session_ended'
        WHERE session_id = ? AND state = 'active'
        """,
        (session_id,),
    )
    conn.commit()
    return cur.rowcount


def generate_entry_id() -> str:
    return f"sc-{secrets.token_hex(6)}"


def register_entry(
    conn: sqlite3.Connection,
    *,
    entry_id: str,
    session_id: str,
    thread_id: str | None,
    label: str,
    canonical_path: Path,
    ttl_hours: float = 48.0,
    now: datetime | None = None,
) -> ScratchEntry:
    validate_entry_id(entry_id)
    validate_session_id(session_id)
    validate_thread_id(thread_id)
    validate_label(label)
    if ttl_hours <= 0:
        raise ValidationError(f"ttl_hours must be positive, got {ttl_hours!r}")

    created_dt = _utc_now(now)
    expires_dt = created_dt + timedelta(hours=ttl_hours)
    created_s = _format_iso(created_dt)
    expires_s = _format_iso(expires_dt)
    canon_s = str(canonical_path)

    conn.execute(
        """
        INSERT INTO sessions (session_id, thread_id, started_at, ended_at)
        VALUES (?, ?, ?, NULL)
        ON CONFLICT(session_id) DO UPDATE SET
            thread_id = COALESCE(excluded.thread_id, sessions.thread_id),
            ended_at = NULL
        """,
        (session_id, thread_id, created_s),
    )
    conn.execute(
        """
        INSERT INTO scratch_entries
            (id, session_id, thread_id, label, canonical_path, created_at, expires_at, state)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
        """,
        (entry_id, session_id, thread_id, label, canon_s, created_s, expires_s),
    )
    conn.commit()
    return ScratchEntry(
        id=entry_id,
        session_id=session_id,
        thread_id=thread_id,
        label=label,
        canonical_path=canon_s,
        created_at=created_s,
        expires_at=expires_s,
        state="active",
    )


def _row_to_entry(row: sqlite3.Row) -> ScratchEntry:
    return ScratchEntry(
        id=str(row["id"]),
        session_id=str(row["session_id"]),
        thread_id=str(row["thread_id"]) if row["thread_id"] is not None else None,
        label=str(row["label"]),
        canonical_path=str(row["canonical_path"]),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
        state=str(row["state"]),
    )


def get_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    *,
    session_id: str | None = None,
) -> ScratchEntry | None:
    validate_entry_id(entry_id)
    if session_id is not None:
        validate_session_id(session_id)
        row = conn.execute(
            "SELECT * FROM scratch_entries WHERE id = ? AND session_id = ?",
            (entry_id, session_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM scratch_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
    return _row_to_entry(row) if row is not None else None


def list_entries(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    include_removed: bool = False,
) -> list[ScratchEntry]:
    validate_session_id(session_id)
    if include_removed:
        rows = conn.execute(
            "SELECT * FROM scratch_entries WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM scratch_entries
            WHERE session_id = ? AND state IN ('active', 'session_ended')
            ORDER BY created_at ASC
            """,
            (session_id,),
        ).fetchall()
    return [_row_to_entry(r) for r in rows]


def mark_entry_removed(conn: sqlite3.Connection, entry_id: str) -> None:
    validate_entry_id(entry_id)
    conn.execute(
        "UPDATE scratch_entries SET state = 'removed' WHERE id = ?",
        (entry_id,),
    )
    conn.commit()


def list_gc_candidates(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> list[ScratchEntry]:
    """Return entries eligible for GC (session_ended or expired).

    Entries with unparseable timestamps or future created_at are skipped fail-closed.
    """
    now_dt = _utc_now(now)
    rows = conn.execute(
        """
        SELECT * FROM scratch_entries
        WHERE state IN ('active', 'session_ended')
        ORDER BY created_at ASC
        """
    ).fetchall()
    candidates: list[ScratchEntry] = []
    for row in rows:
        entry = _row_to_entry(row)
        created_dt = _parse_iso(entry.created_at)
        expires_dt = _parse_iso(entry.expires_at)
        if created_dt is None or expires_dt is None:
            continue
        if created_dt > now_dt:
            # Future created_at (clock skew or tampering): fail closed.
            continue
        if entry.state == "session_ended" or expires_dt < now_dt:
            candidates.append(entry)
    return candidates


def mint_capability(
    conn: sqlite3.Connection,
    *,
    op: CapabilityOp,
    target_id: str,
    session_id: str,
    ttl_seconds: float = 30.0,
    now_epoch: float | None = None,
) -> str:
    """Mint a single-use capability token bound to (op, target_id, session_id)."""
    _validate_capability_target(op, target_id)
    validate_session_id(session_id)
    if ttl_seconds <= 0:
        raise ValidationError(f"ttl_seconds must be positive, got {ttl_seconds!r}")
    token = secrets.token_hex(32)
    expires_at = (time.time() if now_epoch is None else now_epoch) + ttl_seconds
    conn.execute(
        """
        INSERT INTO capability_tokens (token, op, target_id, session_id, expires_at, used)
        VALUES (?, ?, ?, ?, ?, 0)
        """,
        (token, op, target_id, session_id, expires_at),
    )
    conn.commit()
    return token


def consume_capability(
    conn: sqlite3.Connection,
    *,
    token: str,
    op: CapabilityOp,
    target_id: str,
    now_epoch: float | None = None,
) -> str:
    """Atomically consume a single-use capability token and return its trusted session_id."""
    if not isinstance(token, str) or not token.strip():
        raise CapabilityError("Missing capability token")
    _validate_capability_target(op, target_id)
    now_ts = time.time() if now_epoch is None else now_epoch

    row = conn.execute(
        """
        UPDATE capability_tokens
        SET used = 1
        WHERE token = ? AND op = ? AND target_id = ? AND used = 0 AND expires_at > ?
        RETURNING session_id
        """,
        (token, op, target_id, now_ts),
    ).fetchone()
    conn.commit()
    if row is None:
        raise CapabilityError("Invalid, expired, mismatched, or already-used capability token")
    return validate_session_id(str(row["session_id"]))


def acquire_lease(entry_dir_fd: int) -> int:
    """Acquire a non-blocking exclusive flock on .lease.lock inside entry_dir_fd.

    Returns the open file descriptor holding the lock; caller must close it.
    """
    try:
        fd = os.open(
            LEASE_FILENAME,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=entry_dir_fd,
        )
    except OSError as exc:
        raise RegistryError(f"Failed to open {LEASE_FILENAME}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RegistryError(f"{LEASE_FILENAME} is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise LeaseHeldError("Scratch entry lease is currently held by another process") from exc
    except Exception:
        os.close(fd)
        raise
    return fd


def check_lease_free(entry_dir_fd: int) -> bool:
    """Return True if .lease.lock can be exclusively locked without blocking."""
    try:
        fd = acquire_lease(entry_dir_fd)
    except LeaseHeldError:
        return False
    os.close(fd)
    return True
