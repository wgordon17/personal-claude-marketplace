"""SQLite WAL scratch registry, capability tokens, and flock lease helpers."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import math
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

from safe_clean_lib import (
    DB_USER_VERSION,
    ensure_private_dir_nofollow,
    verify_private_path,
)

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


class NotEligibleError(RegistryError):
    """Raised when a scratch entry stopped being GC-eligible before deletion."""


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


def validate_ttl_hours(ttl_hours: float) -> float:
    if (
        isinstance(ttl_hours, bool)
        or not isinstance(ttl_hours, (int, float))
        or not math.isfinite(ttl_hours)
        or ttl_hours <= 0
    ):
        raise ValidationError(f"ttl_hours must be a positive finite number, got {ttl_hours!r}")
    return float(ttl_hours)


def _validate_capability_target(op: str, target_id: str) -> None:
    if op == "clean":
        if target_id != "*":
            raise ValidationError("Capability target_id for op='clean' must be '*'")
    elif op == "remove":
        validate_entry_id(target_id)
    else:
        raise ValidationError(f"Unsupported capability op {op!r}")


def utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(ts: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _ensure_private_dir(path: Path) -> None:
    ensure_private_dir_nofollow(path, label="State directory", error_cls=RegistryError, mode=0o700)


def _verify_private_file(path: Path) -> None:
    verify_private_path(path, is_dir=False, label="Registry database", error_cls=RegistryError)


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


def _prepare_db_file(resolved_dir: Path, db_path: Path, *, create: bool) -> None:
    if not create:
        if not resolved_dir.exists() and not resolved_dir.is_symlink():
            raise RegistryError(f"Scratch registry does not exist: {db_path}")
        _ensure_private_dir(resolved_dir)
        if not db_path.exists() and not db_path.is_symlink():
            raise RegistryError(f"Scratch registry does not exist: {db_path}")
        _verify_private_file(db_path)
        return

    _ensure_private_dir(resolved_dir)
    if db_path.exists() or db_path.is_symlink():
        _verify_private_file(db_path)
        return

    try:
        fd = os.open(
            os.fspath(db_path),
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
    except FileExistsError:
        _verify_private_file(db_path)
        return
    except OSError as exc:
        raise RegistryError(f"Failed to create registry database {db_path}: {exc}") from exc

    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _init_or_verify_schema(conn: sqlite3.Connection, *, create: bool) -> None:
    version_row = conn.execute("PRAGMA user_version").fetchone()
    user_version = int(version_row[0]) if version_row is not None else -1

    if user_version == DB_USER_VERSION:
        return
    if user_version != 0:
        raise RegistryError(
            f"Unsupported scratch.db user_version={user_version}; expected {DB_USER_VERSION}"
        )

    if not create:
        existing_tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        if existing_tables:
            raise RegistryError(
                "Scratch registry has tables but PRAGMA user_version == 0; refusing to proceed"
            )
        raise RegistryError("Scratch registry is uninitialized (user_version == 0)")

    # Serialize first-time schema creation + user_version update in a single transaction
    # so concurrent creators do not race and a crash cannot leave tables with version 0.
    conn.execute("BEGIN EXCLUSIVE")
    try:
        recheck_row = conn.execute("PRAGMA user_version").fetchone()
        recheck_version = int(recheck_row[0]) if recheck_row is not None else -1
        if recheck_version == DB_USER_VERSION:
            conn.rollback()
            return
        if recheck_version != 0:
            raise RegistryError(
                f"Unsupported scratch.db user_version={recheck_version}; expected {DB_USER_VERSION}"
            )
        existing_tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        if existing_tables:
            raise RegistryError(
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


def connect_registry(state_dir: Path | None = None, *, create: bool = True) -> sqlite3.Connection:
    """Open scratch.db with WAL mode, 0700/0600 checks, and user_version == 1."""
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_dir / DB_FILENAME
    _prepare_db_file(resolved_dir, db_path, create=create)

    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error as exc:
        raise RegistryError(f"Failed to open scratch registry {db_path}: {exc}") from exc

    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        # Concurrent first-open WAL mode transitions can raise SQLITE_BUSY immediately
        # despite busy_timeout; retry briefly before failing closed.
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
        raise RegistryError(f"Scratch registry error ({db_path}): {exc}") from exc
    except Exception:
        conn.close()
        raise

    _tighten_wal_sidecars(db_path)
    return conn


def _upsert_session_row(
    conn: sqlite3.Connection,
    session_id: str,
    thread_id: str | None,
    ts: str,
) -> None:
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


def upsert_session(
    conn: sqlite3.Connection,
    session_id: str,
    thread_id: str | None = None,
    *,
    now: datetime | None = None,
) -> None:
    validate_session_id(session_id)
    validate_thread_id(thread_id)
    ts = format_iso(utc_now(now))
    _upsert_session_row(conn, session_id, thread_id, ts)
    conn.commit()


def mark_session_ended(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    now: datetime | None = None,
) -> int:
    validate_session_id(session_id)
    ts = format_iso(utc_now(now))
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
    valid_ttl = validate_ttl_hours(ttl_hours)

    created_dt = utc_now(now)
    try:
        expires_dt = created_dt + timedelta(hours=valid_ttl)
    except OverflowError as exc:
        raise ValidationError(f"ttl_hours out of range: {ttl_hours!r}") from exc
    created_s = format_iso(created_dt)
    expires_s = format_iso(expires_dt)
    canon_s = str(canonical_path)

    _upsert_session_row(conn, session_id, thread_id, created_s)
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


def _is_entry_gc_eligible(entry: ScratchEntry, now_dt: datetime) -> bool:
    """Return True if `entry` has valid non-future timestamps and is ended or expired."""
    created_dt = parse_iso(entry.created_at)
    expires_dt = parse_iso(entry.expires_at)
    if created_dt is None or expires_dt is None:
        return False
    if created_dt > now_dt:
        # Future created_at (clock skew or tampering): fail closed.
        return False
    return entry.state == "session_ended" or expires_dt < now_dt


def get_session_ended_at(conn: sqlite3.Connection, session_id: str) -> str | None:
    """Return `sessions.ended_at` for `session_id`, or None if active/absent."""
    row = conn.execute(
        "SELECT ended_at FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None or row["ended_at"] is None:
        return None
    return str(row["ended_at"])


def list_gc_candidates(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> list[ScratchEntry]:
    """Return entries eligible for GC (session_ended or expired, owning session not active).

    The `human` session has no `SessionEnd` hook, so expired `human` entries remain eligible.
    Entries with unparseable timestamps or future created_at are skipped fail-closed.
    """
    now_dt = utc_now(now)
    rows = conn.execute(
        """
        SELECT * FROM scratch_entries
        WHERE state IN ('active', 'session_ended')
            AND NOT EXISTS (
                SELECT 1 FROM sessions
                WHERE sessions.session_id = scratch_entries.session_id
                    AND sessions.ended_at IS NULL
                    AND sessions.session_id != 'human'
            )
        ORDER BY created_at ASC
        """
    ).fetchall()
    return [entry for row in rows if _is_entry_gc_eligible(entry := _row_to_entry(row), now_dt)]


def list_active_entry_ids(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> set[str]:
    """Return entry IDs that are still active or owned by an active non-human session.

    Expired `human` entries are excluded so interrupted deletions in `.deleting/` can be recovered.
    """
    now_dt = utc_now(now)
    rows = conn.execute(
        """
        SELECT * FROM scratch_entries
        WHERE state = 'active'
            OR (
                state = 'session_ended'
                AND EXISTS (
                    SELECT 1 FROM sessions
                    WHERE sessions.session_id = scratch_entries.session_id
                        AND sessions.ended_at IS NULL
                        AND sessions.session_id != 'human'
                )
            )
        """
    ).fetchall()
    active_ids: set[str] = set()
    for row in rows:
        entry = _row_to_entry(row)
        if entry.session_id == "human" and _is_entry_gc_eligible(entry, now_dt):
            continue
        active_ids.add(entry.id)
    return active_ids


def is_entry_active(conn: sqlite3.Connection, entry_id: str) -> bool:
    """Return True if `entry_id` is currently active or owned by an active non-human session."""
    row = conn.execute(
        """
        SELECT 1 FROM scratch_entries
        WHERE id = ?
            AND (
                state = 'active'
                OR (
                    state = 'session_ended'
                    AND EXISTS (
                        SELECT 1 FROM sessions
                        WHERE sessions.session_id = scratch_entries.session_id
                            AND sessions.ended_at IS NULL
                            AND sessions.session_id != 'human'
                    )
                )
            )
        LIMIT 1
        """,
        (entry_id,),
    ).fetchone()
    return row is not None


def claim_gc_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    *,
    now: datetime | None = None,
) -> None:
    """Atomically re-check GC eligibility and mark the entry removed.

    The write lock serializes this with a concurrent session resume: either the resume
    lands first and this raises `NotEligibleError`, or the entry is already `removed`.
    """
    now_dt = utc_now(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """
            SELECT * FROM scratch_entries
            WHERE id = ?
                AND state IN ('active', 'session_ended')
                AND NOT EXISTS (
                    SELECT 1 FROM sessions
                    WHERE sessions.session_id = scratch_entries.session_id
                        AND sessions.ended_at IS NULL
                        AND sessions.session_id != 'human'
                )
            """,
            (entry_id,),
        ).fetchone()
        if row is None or not _is_entry_gc_eligible(_row_to_entry(row), now_dt):
            raise NotEligibleError(f"Scratch entry {entry_id} is no longer eligible for GC")
        mark_entry_removed(conn, entry_id)
    except Exception:
        conn.rollback()
        raise


def claim_orphan_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Atomically verify an orphaned `.deleting/` entry is not active and mark it removed.

    Serialized under `BEGIN IMMEDIATE` against concurrent session resumes: if the entry is
    active (other than an expired `human` entry) or owned by an active non-human session,
    returns False without modifying state; if it is `session_ended` for an ended session or an
    expired `human` entry, transitions it to `removed` so a subsequent resume cannot reactivate
    it, then returns True; if absent or already `removed`, returns True.
    """
    now_dt = utc_now(now)
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM scratch_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if row is None or str(row["state"]) == "removed":
            conn.rollback()
            return True
        entry = _row_to_entry(row)
        if entry.state == "active":
            if entry.session_id == "human" and _is_entry_gc_eligible(entry, now_dt):
                mark_entry_removed(conn, entry_id)
                return True
            conn.rollback()
            return False
        if entry.state != "session_ended":
            conn.rollback()
            return False
        active_sess = conn.execute(
            """
            SELECT 1 FROM sessions
            WHERE session_id = ? AND ended_at IS NULL AND session_id != 'human'
            LIMIT 1
            """,
            (entry.session_id,),
        ).fetchone()
        if active_sess is not None:
            conn.rollback()
            return False
        mark_entry_removed(conn, entry_id)
        return True
    except Exception:
        conn.rollback()
        raise


def claim_thread_scratch_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    thread_id: str,
) -> None:
    """Atomically verify `entry_id` still belongs to ended `thread_id` and mark it removed."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            """
            SELECT e.id FROM scratch_entries AS e
            LEFT JOIN sessions AS s ON s.session_id = e.session_id
            WHERE e.id = ?
                AND e.state IN ('active', 'session_ended')
                AND (e.thread_id IS NULL OR e.thread_id = ?)
                AND (s.thread_id IS NULL OR s.thread_id = ?)
                AND (s.session_id IS NULL OR s.ended_at IS NOT NULL)
            """,
            (entry_id, thread_id, thread_id),
        ).fetchone()
        if row is None:
            raise NotEligibleError(
                f"Scratch entry {entry_id} is active or no longer owned by thread {thread_id}"
            )
        mark_entry_removed(conn, entry_id)
    except Exception:
        conn.rollback()
        raise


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
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, (int, float))
        or not math.isfinite(ttl_seconds)
        or ttl_seconds <= 0
    ):
        raise ValidationError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
    base_epoch = time.time() if now_epoch is None else now_epoch
    if not math.isfinite(base_epoch):
        raise ValidationError(f"now_epoch must be finite, got {base_epoch!r}")
    token = secrets.token_hex(32)
    expires_at = base_epoch + float(ttl_seconds)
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


def acquire_lease(entry_dir_fd: int, *, create: bool = True) -> int:
    """Acquire a non-blocking exclusive flock on .lease.lock inside entry_dir_fd.

    Returns the open file descriptor holding the lock; caller must close it.
    When `create=False`, raises `FileNotFoundError` if `.lease.lock` does not exist.
    """
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    try:
        fd = os.open(
            LEASE_FILENAME,
            flags,
            0o600,
            dir_fd=entry_dir_fd,
        )
    except OSError as exc:
        if not create and exc.errno == errno.ENOENT:
            raise FileNotFoundError(LEASE_FILENAME) from exc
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


def check_lease_free(entry_dir_fd: int, *, create: bool = False) -> bool:
    """Return True if .lease.lock can be exclusively locked without blocking.

    Defaults to `create=False` so read-only / dry-run inspection never mutates disk.
    """
    try:
        fd = acquire_lease(entry_dir_fd, create=create)
    except FileNotFoundError:
        return True
    except LeaseHeldError:
        return False
    os.close(fd)
    return True
