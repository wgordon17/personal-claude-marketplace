"""Two-phase fsync'd JSONL audit log, dry-run plan store, and blast-radius caps."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import secrets
import sqlite3
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from safe_clean_lib import (
    ensure_private_dir_nofollow,
    make_reject_non_finite_json,
    verify_private_fd,
)
from safe_clean_lib.policy import Policy
from safe_clean_lib.registry import default_state_dir, format_iso, parse_iso, utc_now

AUDIT_FILENAME = "audit.jsonl"
CLEANER_LOCK_FILENAME = "cleaner.lock"
PLAN_ID_RE = re.compile(r"^plan-[0-9a-f]{16}$")
VALID_AUDIT_STATUSES = frozenset({"pending", "deleted", "failed"})

STANDARD_PLAN_TTL_SECONDS = 300
BACKLOG_PLAN_TTL_SECONDS = 1800


class AuditError(RuntimeError):
    """Base error for audit logging, plan persistence, and cap checks."""


class CapExceededError(AuditError):
    """Raised when an apply plan exceeds effective item or byte blast-radius caps."""


@dataclass(frozen=True)
class DryRunPlan:
    plan_id: str
    mode: str
    created_at: str
    expires_at: str
    items: tuple[dict[str, Any], ...]
    scope: dict[str, Any] | None = None


_reject_non_finite_json = make_reject_non_finite_json(AuditError)


@contextlib.contextmanager
def acquire_cleaner_lock(state_dir: Path | None = None) -> Generator[None]:
    """Acquire an exclusive non-blocking flock serializing concurrent apply runs."""
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    ensure_private_dir_nofollow(resolved_dir, label="State directory", error_cls=AuditError)
    lock_path = resolved_dir / CLEANER_LOCK_FILENAME
    try:
        fd = os.open(
            os.fspath(lock_path),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise AuditError(f"Failed to open cleaner lock {lock_path}: {exc}") from exc

    try:
        verify_private_fd(fd, lock_path, is_dir=False, label="Cleaner lock", error_cls=AuditError)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AuditError(
                f"Another safe-clean apply is already running (lock held: {lock_path})"
            ) from exc
        except OSError as exc:
            raise AuditError(f"Failed to lock {lock_path}: {exc}") from exc
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def generate_run_id() -> str:
    return f"run-{secrets.token_hex(8)}"


def generate_plan_id() -> str:
    return f"plan-{secrets.token_hex(8)}"


def audit_log_path(state_dir: Path | None = None) -> Path:
    resolved_dir = default_state_dir() if state_dir is None else Path(state_dir)
    return resolved_dir / AUDIT_FILENAME


def append_audit_record(
    state_dir: Path | None = None,
    *,
    run_id: str,
    kind: str,
    target: str,
    status: str,
    bytes_freed: int = 0,
    proof: str = "",
    backup_ref: str | None = None,
    expires_at: str | None = None,
    error: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append one fsync'd JSONL record to audit.jsonl (0700 dir, 0600 file, O_NOFOLLOW)."""
    if status not in VALID_AUDIT_STATUSES:
        raise AuditError(f"Invalid audit status {status!r}")

    log_path = audit_log_path(state_dir)
    ensure_private_dir_nofollow(log_path.parent, label="State directory", error_cls=AuditError)

    record: dict[str, Any] = {
        "ts": format_iso(utc_now(now)),
        "run_id": run_id,
        "kind": kind,
        "target": target,
        "bytes_freed": int(bytes_freed),
        "proof": proof,
        "backup_ref": backup_ref,
        "expires_at": expires_at,
        "status": status,
        "error": error,
    }
    payload = (json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")

    try:
        fd = os.open(
            os.fspath(log_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise AuditError(f"Failed to open audit log {log_path}: {exc}") from exc

    try:
        verify_private_fd(fd, log_path, is_dir=False, label="Audit log", error_cls=AuditError)
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise AuditError(f"Short write to audit log {log_path}")
            written += n
        os.fsync(fd)
    except OSError as exc:
        raise AuditError(f"Failed to write audit log {log_path}: {exc}") from exc
    finally:
        os.close(fd)

    return record


def read_audit_records(state_dir: Path | None = None) -> list[dict[str, Any]]:
    """Read all JSONL records from audit.jsonl with O_NOFOLLOW and 0600 verification."""
    log_path = audit_log_path(state_dir)
    if not log_path.exists() and not log_path.is_symlink():
        return []

    ensure_private_dir_nofollow(log_path.parent, label="State directory", error_cls=AuditError)
    try:
        fd = os.open(os.fspath(log_path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AuditError(f"Failed to open audit log {log_path}: {exc}") from exc

    try:
        verify_private_fd(fd, log_path, is_dir=False, label="Audit log", error_cls=AuditError)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_lines = fh.readlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise AuditError(f"Failed to read audit log {log_path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(raw_lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped, parse_constant=_reject_non_finite_json)
        except json.JSONDecodeError as exc:
            raise AuditError(f"Corrupt audit log {log_path}:{lineno}: {exc}") from exc
        if not isinstance(obj, dict):
            raise AuditError(f"Corrupt audit log {log_path}:{lineno}: expected JSON object")
        records.append(obj)
    return records


def incomplete_pending_entries(state_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return `pending` audit records that lack a matching terminal `deleted`/`failed` record."""
    records = read_audit_records(state_dir)
    pending_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for rec in records:
        key = (str(rec.get("run_id", "")), str(rec.get("kind", "")), str(rec.get("target", "")))
        status = rec.get("status")
        if status == "pending":
            pending_by_key.setdefault(key, []).append(rec)
        elif status in ("deleted", "failed"):
            queue = pending_by_key.get(key)
            if queue:
                queue.pop(0)

    orphans: list[dict[str, Any]] = []
    for queue in pending_by_key.values():
        orphans.extend(queue)
    return orphans


def save_dry_run_plan(
    conn: sqlite3.Connection,
    *,
    mode: str,
    items: Sequence[dict[str, Any]],
    scope: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> DryRunPlan:
    """Persist a dry-run plan with TTL, scope metadata, and per-target precondition digests."""
    if mode not in ("standard", "backlog"):
        raise AuditError(f"Unsupported dry-run plan mode: {mode!r}")
    ttl = (
        (BACKLOG_PLAN_TTL_SECONDS if mode == "backlog" else STANDARD_PLAN_TTL_SECONDS)
        if ttl_seconds is None
        else ttl_seconds
    )
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
        raise AuditError(f"ttl_seconds must be a positive integer, got {ttl!r}")

    created_dt = utc_now(now)
    expires_dt = created_dt + timedelta(seconds=ttl)
    plan_id = generate_plan_id()
    created_s = format_iso(created_dt)
    expires_s = format_iso(expires_dt)
    items_list = [dict(item) for item in items]
    stored_payload: Any = (
        {"scope": dict(scope), "items": items_list} if scope is not None else items_list
    )
    items_json = json.dumps(stored_payload, allow_nan=False, separators=(",", ":"))

    try:
        conn.execute(
            """
            INSERT INTO dry_run_plans (plan_id, mode, created_at, expires_at, items_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (plan_id, mode, created_s, expires_s, items_json),
        )
        conn.commit()
    except sqlite3.Error as exc:
        raise AuditError(f"Failed to persist dry-run plan: {exc}") from exc

    return DryRunPlan(
        plan_id=plan_id,
        mode=mode,
        created_at=created_s,
        expires_at=expires_s,
        items=tuple(items_list),
        scope=dict(scope) if scope is not None else None,
    )


def _decode_plan_row(
    row: sqlite3.Row,
    plan_id: str,
    *,
    expected_mode: str | None,
    expected_scope: dict[str, Any] | None,
    now: datetime | None,
) -> DryRunPlan:
    mode = str(row["mode"])
    if expected_mode is not None and mode != expected_mode:
        raise AuditError(f"Dry-run plan {plan_id} has mode {mode!r}, expected {expected_mode!r}")

    created_s = str(row["created_at"])
    expires_s = str(row["expires_at"])
    created_dt = parse_iso(created_s)
    expires_dt = parse_iso(expires_s)
    now_dt = utc_now(now)
    if created_dt is None or expires_dt is None:
        raise AuditError(f"Dry-run plan {plan_id} has unparseable timestamps")
    if created_dt > now_dt:
        raise AuditError(f"Dry-run plan {plan_id} has future created_at (fail-closed)")
    if expires_dt <= now_dt:
        raise AuditError(
            f"Dry-run plan {plan_id} expired at {expires_s}; "
            "re-run --dry-run to generate a new plan"
        )

    try:
        raw_payload = json.loads(str(row["items_json"]), parse_constant=_reject_non_finite_json)
    except json.JSONDecodeError as exc:
        raise AuditError(f"Dry-run plan {plan_id} has corrupt items_json: {exc}") from exc

    scope: dict[str, Any] | None = None
    if isinstance(raw_payload, dict):
        raw_scope = raw_payload.get("scope")
        raw_items = raw_payload.get("items")
        if raw_scope is not None and not isinstance(raw_scope, dict):
            raise AuditError(f"Dry-run plan {plan_id} scope must be a JSON object")
        scope = raw_scope
    else:
        raw_items = raw_payload

    if not isinstance(raw_items, list) or not all(isinstance(x, dict) for x in raw_items):
        raise AuditError(f"Dry-run plan {plan_id} items_json must be a list of objects")

    if expected_scope is not None:
        if scope is None:
            raise AuditError(f"Dry-run plan {plan_id} lacks recorded scope metadata")
        for key, expected_val in expected_scope.items():
            if expected_val is not None and scope.get(key) != expected_val:
                raise AuditError(
                    f"Dry-run plan {plan_id} scope mismatch on {key!r}: "
                    f"plan has {scope.get(key)!r}, CLI specified {expected_val!r}"
                )

    return DryRunPlan(
        plan_id=str(row["plan_id"]),
        mode=mode,
        created_at=created_s,
        expires_at=expires_s,
        items=tuple(raw_items),
        scope=scope,
    )


def load_dry_run_plan(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    expected_mode: str | None = None,
    expected_scope: dict[str, Any] | None = None,
    consume: bool = False,
    now: datetime | None = None,
) -> DryRunPlan:
    """Load and validate a non-expired dry-run plan (optionally consuming it atomically)."""
    if not isinstance(plan_id, str) or not PLAN_ID_RE.fullmatch(plan_id):
        raise AuditError(f"Invalid plan_id {plan_id!r}: must match {PLAN_ID_RE.pattern}")

    if consume:
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT plan_id, mode, created_at, expires_at, items_json "
                "FROM dry_run_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise AuditError(f"Dry-run plan not found or already consumed: {plan_id}")
            plan = _decode_plan_row(
                row,
                plan_id,
                expected_mode=expected_mode,
                expected_scope=expected_scope,
                now=now,
            )
            cur = conn.execute("DELETE FROM dry_run_plans WHERE plan_id = ?", (plan_id,))
            if cur.rowcount != 1:
                conn.rollback()
                raise AuditError(f"Dry-run plan already consumed concurrently: {plan_id}")
            conn.commit()
            return plan
        except AuditError:
            if conn.in_transaction:
                conn.rollback()
            raise
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            raise AuditError(f"Failed to consume dry-run plan {plan_id}: {exc}") from exc

    try:
        row = conn.execute(
            "SELECT plan_id, mode, created_at, expires_at, items_json "
            "FROM dry_run_plans WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise AuditError(f"Failed to read dry-run plan {plan_id}: {exc}") from exc

    if row is None:
        raise AuditError(f"Dry-run plan not found: {plan_id}")

    return _decode_plan_row(
        row,
        plan_id,
        expected_mode=expected_mode,
        expected_scope=expected_scope,
        now=now,
    )


def effective_caps(
    policy: Policy,
    *,
    max_items: int | None = None,
    max_gb: float | None = None,
) -> tuple[int, float]:
    """Compute effective caps: CLI flags may only tighten (never raise) policy.json caps."""
    eff_items = policy.max_items_per_run
    if max_items is not None:
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items <= 0:
            raise AuditError(f"--max-items must be a positive integer, got {max_items!r}")
        eff_items = min(max_items, policy.max_items_per_run)

    eff_gb = policy.max_gb_per_run
    if max_gb is not None:
        if (
            isinstance(max_gb, bool)
            or not isinstance(max_gb, (int, float))
            or not math.isfinite(max_gb)
            or max_gb <= 0
        ):
            raise AuditError(f"--max-gb must be a positive finite number, got {max_gb!r}")
        eff_gb = min(float(max_gb), policy.max_gb_per_run)

    return eff_items, eff_gb


def check_blast_radius(
    item_count: int,
    total_bytes: int,
    policy: Policy,
    *,
    max_items: int | None = None,
    max_gb: float | None = None,
    allow_large: bool = False,
) -> None:
    """Refuse apply before deleting anything if item_count or total_bytes exceeds caps."""
    if allow_large:
        return
    eff_items, eff_gb = effective_caps(policy, max_items=max_items, max_gb=max_gb)
    if item_count > eff_items:
        raise CapExceededError(
            f"Plan has {item_count} items, exceeding cap of {eff_items} "
            "(pass --allow-large to override)"
        )
    max_bytes = eff_gb * 1e9
    if total_bytes > max_bytes:
        actual_gb = total_bytes / 1e9
        raise CapExceededError(
            f"Plan totals {actual_gb:.2f} GB, exceeding cap of {eff_gb:.2f} GB "
            "(pass --allow-large to override)"
        )
