"""Hook spool.jsonl / spool.jsonl.draining ingest adapter."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    ingest_event,
)
from review_rules.paths import (
    StoreInsecure,
    get_spool_path,
    get_store_dir,
    read_regular_nofollow,
    verify_private_path,
)

_VALID_AUTHOR_CLASSES = frozenset({"owner", "unknown"})
_VALID_KINDS = frozenset({"prompt", "slash", "queued"})


def _validate_spooled_row(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("source") != "hook":
        return None
    if obj.get("author_class") not in _VALID_AUTHOR_CLASSES:
        return None
    if obj.get("kind") not in _VALID_KINDS:
        return None
    for key in ("native_id", "session_id", "ts", "text"):
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            return None
    return obj


def _drain_file(
    conn: sqlite3.Connection,
    draining_path: Path,
    *,
    repo_resolver: RepoResolver,
    stats: IngestStats,
) -> None:
    verify_private_path(draining_path, is_dir=False)
    raw = read_regular_nofollow(draining_path, require_private=True)
    stats.files += 1

    rows: list[dict[str, Any]] = []
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        stats.read += 1
        stats.maybe_report_progress()
        try:
            obj = json.loads(raw_line.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            stats.skipped_malformed += 1
            continue
        validated = _validate_spooled_row(obj)
        if validated is None:
            stats.skipped_malformed += 1
            continue
        rows.append(validated)

    for row in rows:
        if row.get("repo") is None and isinstance(row.get("cwd"), str):
            row["repo"] = repo_resolver.resolve(row["cwd"])

    with db.transaction(conn):
        for row in rows:
            ingest_event(conn, row, stats=stats)

    os.unlink(draining_path)


def _path_exists_lstat(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False


def _open_private_lock(lock_path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            raise StoreInsecure(f"Refusing symlink lockfile: {lock_path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreInsecure(f"Expected regular lockfile, got non-regular: {lock_path}")
        uid = os.getuid()
        if st.st_uid != uid:
            raise StoreInsecure(f"Untrusted owner uid {st.st_uid} on {lock_path} (expected {uid})")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise StoreInsecure(
                f"Insecure permissions {oct(stat.S_IMODE(st.st_mode))} on {lock_path}"
            )
    except Exception:
        os.close(fd)
        raise
    return fd


def ingest_spool(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Drain spool.jsonl.draining and spool.jsonl into the events table."""
    _ = config, roots, since
    stats = IngestStats(source="hook")
    repo_resolver = resolver or RepoResolver()

    store_dir = get_store_dir()
    spool_path = get_spool_path()
    draining_path = spool_path.with_name(spool_path.name + ".draining")

    if _path_exists_lstat(store_dir):
        verify_private_path(store_dir, is_dir=True)
    if spool_path.parent != store_dir and _path_exists_lstat(spool_path.parent):
        verify_private_path(spool_path.parent, is_dir=True)

    if not _path_exists_lstat(draining_path) and not _path_exists_lstat(spool_path):
        return stats

    drain_lock_fd = _open_private_lock(spool_path.with_name("spool.drain.lock"))
    try:
        fcntl.flock(drain_lock_fd, fcntl.LOCK_EX)

        if _path_exists_lstat(draining_path):
            _drain_file(conn, draining_path, repo_resolver=repo_resolver, stats=stats)

        renamed = False
        if _path_exists_lstat(spool_path):
            spool_lock_fd = _open_private_lock(spool_path.with_name("spool.lock"))
            try:
                fcntl.flock(spool_lock_fd, fcntl.LOCK_EX)
                if _path_exists_lstat(spool_path):
                    verify_private_path(spool_path, is_dir=False)
                    os.rename(spool_path, draining_path)
                    renamed = True
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(spool_lock_fd, fcntl.LOCK_UN)
                os.close(spool_lock_fd)

        if renamed:
            _drain_file(conn, draining_path, repo_resolver=repo_resolver, stats=stats)
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(drain_lock_fd, fcntl.LOCK_UN)
        os.close(drain_lock_fd)

    return stats
