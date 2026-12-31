#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Fail-closed session-owned scratch CLI (`safe-scratch`)."""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from safe_clean_lib import require_human_tty  # noqa: E402
from safe_clean_lib.audit import AuditError, acquire_cleaner_lock  # noqa: E402
from safe_clean_lib.fs_safety import (  # noqa: E402
    DELETING_DIR_NAME,
    OpenPathsFn,
    SafetyError,
    create_scratch_dir,
    filter_open_paths_under,
    has_open_fds_under,
    inspect_entry_lease,
    safe_remove_scratch_dir,
    snapshot_open_paths,
    staged_entry_ids_in_deleting,
    sweep_orphaned_deleting,
)
from safe_clean_lib.registry import (  # noqa: E402
    DB_FILENAME,
    NotEligibleError,
    RegistryError,
    ScratchEntry,
    claim_gc_entry,
    claim_orphan_entry,
    connect_registry,
    consume_capability,
    default_scratch_root,
    default_state_dir,
    generate_entry_id,
    get_entry,
    get_session_ended_at,
    list_active_entry_ids,
    list_entries,
    list_gc_candidates,
    mark_entry_removed,
    parse_iso,
    register_entry,
    validate_entry_id,
    validate_label,
    validate_session_id,
    validate_thread_id,
    validate_ttl_hours,
)

IsattyFn = Callable[[], bool]
ConfirmFn = Callable[[str], bool]


def _default_confirm(prompt: str) -> bool:
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _require_human_tty(human: bool, stdin_isatty: IsattyFn, action: str) -> None:
    require_human_tty(human, stdin_isatty, action, error_cls=RegistryError)


def _derived_entry_path(scratch_root: Path, entry: ScratchEntry) -> Path:
    validate_session_id(entry.session_id)
    validate_entry_id(entry.id)
    base = scratch_root.resolve() if scratch_root.exists() else scratch_root
    return base / entry.session_id / entry.id


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="safe-scratch",
        description="Fail-closed session-owned scratch directory CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a registered scratch directory")
    p_create.add_argument("label", help="Short label (^[A-Za-z0-9._-]{1,48}$)")
    p_create.add_argument("--session-id", dest="session_id", default=None)
    p_create.add_argument("--thread-id", dest="thread_id", default=None)
    p_create.add_argument("--ttl-hours", dest="ttl_hours", type=float, default=48.0)
    p_create.add_argument("--human", action="store_true", default=False)

    p_path = sub.add_parser("path", help="Print canonical path of a scratch entry")
    p_path.add_argument("entry_id", help="Scratch entry ID (sc-<12hex>)")
    p_path.add_argument("--session-id", dest="session_id", required=True)

    p_list = sub.add_parser("list", help="List scratch entries for a session")
    p_list.add_argument("--session-id", dest="session_id", required=True)
    p_list.add_argument("--include-removed", action="store_true", default=False)

    p_remove = sub.add_parser("remove", help="Remove a single registered scratch entry")
    p_remove.add_argument("entry_id", help="Scratch entry ID (sc-<12hex>)")
    remove_auth = p_remove.add_mutually_exclusive_group(required=True)
    remove_auth.add_argument("--cap-token", dest="cap_token", default=None)
    remove_auth.add_argument("--human", action="store_true", default=False)

    p_clean = sub.add_parser("clean", help="Remove all scratch entries owned by a session")
    clean_auth = p_clean.add_mutually_exclusive_group(required=True)
    clean_auth.add_argument("--cap-token", dest="cap_token", default=None)
    clean_auth.add_argument("--human", action="store_true", default=False)

    p_gc = sub.add_parser("gc", help="Garbage-collect expired/ended scratch and .deleting orphans")
    gc_mode = p_gc.add_mutually_exclusive_group()
    gc_mode.add_argument("--dry-run", action="store_true", default=False)
    gc_mode.add_argument("--apply", action="store_true", default=False)
    p_gc.add_argument("--human", action="store_true", default=False)

    return parser


def _cmd_create(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    scratch_root: Path,
    stdin_isatty: IsattyFn,
    open_paths_fn: OpenPathsFn | None,
    now: datetime | None,
) -> int:
    if args.human:
        _require_human_tty(True, stdin_isatty, "safe-scratch create --human")
        session_id = args.session_id or "human"
    else:
        if not args.session_id:
            raise RegistryError("safe-scratch create requires --session-id (or --human in a TTY)")
        session_id = args.session_id

    validate_label(args.label)
    validate_session_id(session_id)
    validate_thread_id(args.thread_id)
    valid_ttl = validate_ttl_hours(args.ttl_hours)
    entry_id = generate_entry_id()

    # Open and verify the registry BEFORE creating any directory on disk.
    conn = connect_registry(state_dir, create=True)
    try:
        canonical = create_scratch_dir(scratch_root, session_id, entry_id)
        try:
            entry = register_entry(
                conn,
                entry_id=entry_id,
                session_id=session_id,
                thread_id=args.thread_id,
                label=args.label,
                canonical_path=canonical,
                ttl_hours=valid_ttl,
                now=now,
            )
        except Exception:
            try:
                safe_remove_scratch_dir(
                    scratch_root, session_id, entry_id, open_paths_fn=open_paths_fn
                )
            except Exception as rb_exc:
                print(
                    f"safe-scratch rollback warning: failed to remove unregistered "
                    f"directory {entry_id} ({canonical}): {rb_exc}",
                    file=sys.stderr,
                )
            raise
    finally:
        conn.close()

    print(f"id: {entry.id}")
    print(f"path: {entry.canonical_path}")
    return 0


def _cmd_path(args: argparse.Namespace, *, state_dir: Path, scratch_root: Path) -> int:
    validate_entry_id(args.entry_id)
    validate_session_id(args.session_id)
    conn = connect_registry(state_dir, create=False)
    try:
        entry = get_entry(conn, args.entry_id, session_id=args.session_id)
    finally:
        conn.close()

    if entry is None or entry.state == "removed":
        print(f"Scratch entry {args.entry_id} not found for session", file=sys.stderr)
        return 1
    derived = _derived_entry_path(scratch_root, entry)
    if entry.canonical_path != str(derived):
        raise RegistryError(
            f"Scratch entry {entry.id} registry path mismatch "
            "(refusing to emit unverified canonical_path)"
        )
    print(derived)
    return 0


def _cmd_list(args: argparse.Namespace, *, state_dir: Path, scratch_root: Path) -> int:
    validate_session_id(args.session_id)
    db_path = state_dir / DB_FILENAME
    if not db_path.exists() and not db_path.is_symlink():
        return 0

    conn = connect_registry(state_dir, create=False)
    try:
        entries = list_entries(conn, args.session_id, include_removed=args.include_removed)
    finally:
        conn.close()

    for entry in entries:
        derived = _derived_entry_path(scratch_root, entry)
        print(f"{entry.id}\t{entry.state}\t{entry.label}\t{derived}")
    return 0


def _cmd_remove(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    scratch_root: Path,
    stdin_isatty: IsattyFn,
    confirm_fn: ConfirmFn,
    open_paths_fn: OpenPathsFn | None,
    now_epoch: float | None,
) -> int:
    validate_entry_id(args.entry_id)
    conn = connect_registry(state_dir, create=False)
    try:
        if args.human:
            _require_human_tty(True, stdin_isatty, "safe-scratch remove --human")
            entry = get_entry(conn, args.entry_id)
            if entry is None or entry.state not in ("active", "session_ended"):
                print(f"Scratch entry {args.entry_id} is not removable", file=sys.stderr)
                return 1
            derived = _derived_entry_path(scratch_root, entry)
            if not confirm_fn(f"Remove scratch entry {entry.id} ({derived})? [y/N]: "):
                print("Aborted", file=sys.stderr)
                return 1
        else:
            trusted_sid = consume_capability(
                conn,
                token=args.cap_token,
                op="remove",
                target_id=args.entry_id,
                now_epoch=now_epoch,
            )
            entry = get_entry(conn, args.entry_id, session_id=trusted_sid)
            if entry is None or entry.state not in ("active", "session_ended"):
                print(
                    f"Scratch entry {args.entry_id} is not owned by this session "
                    "or already removed",
                    file=sys.stderr,
                )
                return 1

        bytes_freed = safe_remove_scratch_dir(
            scratch_root,
            entry.session_id,
            entry.id,
            open_paths_fn=open_paths_fn,
        )
        mark_entry_removed(conn, entry.id)
    finally:
        conn.close()

    print(f"removed {entry.id} ({bytes_freed} bytes)")
    return 0


def _cmd_clean(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    scratch_root: Path,
    stdin_isatty: IsattyFn,
    confirm_fn: ConfirmFn,
    open_paths_fn: OpenPathsFn | None,
    now_epoch: float | None,
) -> int:
    conn = connect_registry(state_dir, create=False)
    try:
        if args.human:
            _require_human_tty(True, stdin_isatty, "safe-scratch clean --human")
            trusted_sid = "human"
            entries = list_entries(conn, trusted_sid, include_removed=False)
            if not entries:
                print("removed 0 entries (0 bytes)")
                return 0
            if not confirm_fn(
                f"Remove {len(entries)} scratch entries for session {trusted_sid}? [y/N]: "
            ):
                print("Aborted", file=sys.stderr)
                return 1
        else:
            trusted_sid = consume_capability(
                conn,
                token=args.cap_token,
                op="clean",
                target_id="*",
                now_epoch=now_epoch,
            )
            entries = list_entries(conn, trusted_sid, include_removed=False)

        get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
        pre_open_paths: set[str] | None = None
        if entries and scratch_root.exists() and not scratch_root.is_symlink():
            pre_open_paths = filter_open_paths_under(
                scratch_root.resolve(strict=True), get_open_paths()
            )

        removed_count = 0
        total_bytes = 0
        had_errors = False
        for entry in entries:
            try:
                freed = safe_remove_scratch_dir(
                    scratch_root,
                    entry.session_id,
                    entry.id,
                    open_paths_fn=open_paths_fn,
                    pre_open_paths=pre_open_paths,
                )
                mark_entry_removed(conn, entry.id)
                removed_count += 1
                total_bytes += freed
            except (RegistryError, SafetyError, OSError) as exc:
                had_errors = True
                print(f"failed {entry.id}: {exc}", file=sys.stderr)
    finally:
        conn.close()

    print(f"removed {removed_count} entries ({total_bytes} bytes)")
    return 1 if had_errors else 0


_staged_entry_ids_in_deleting = staged_entry_ids_in_deleting


def _gc_single_entry(
    conn: sqlite3.Connection,
    entry: ScratchEntry,
    *,
    scratch_root: Path,
    apply_mode: bool,
    open_paths: set[str],
    open_paths_fn: OpenPathsFn | None,
    now: datetime | None,
) -> bool:
    """Process one GC candidate entry. Returns True if an error occurred."""
    try:
        validate_session_id(entry.session_id)
        validate_entry_id(entry.id)
    except RegistryError as exc:
        print(f"skip {entry.id}: {exc}", file=sys.stderr)
        return True

    entry_path = scratch_root / entry.session_id / entry.id
    if (
        scratch_root.is_symlink()
        or (scratch_root / entry.session_id).is_symlink()
        or entry_path.is_symlink()
    ):
        print(f"skip {entry.id}: symlink detected in scratch path", file=sys.stderr)
        return True

    if not entry_path.exists():
        staged = _staged_entry_ids_in_deleting(scratch_root)
        if staged is None or entry.id in staged or entry_path.exists() or entry_path.is_symlink():
            print(f"skip {entry.id}: directory currently staged in {DELETING_DIR_NAME}")
            return False
        if apply_mode:
            try:
                claim_gc_entry(conn, entry.id, now=now)
            except NotEligibleError as exc:
                print(f"skip {entry.id}: {exc}")
                return False
            print(f"marked_removed {entry.id} (directory already absent)")
        else:
            print(f"would_mark_removed {entry.id} (directory already absent)")
        return False

    try:
        lease_free, resolved_entry = inspect_entry_lease(scratch_root, entry.session_id, entry.id)
    except (RegistryError, SafetyError, OSError) as exc:
        print(f"skip {entry.id}: {exc}", file=sys.stderr)
        return True
    if not lease_free:
        print(f"skip {entry.id}: lease held")
        return False

    busy = has_open_fds_under(resolved_entry, open_paths)
    if busy:
        print(f"skip {entry.id}: open FDs ({busy[0]})")
        return False

    ended_at_raw = get_session_ended_at(conn, entry.session_id)
    ended_dt = parse_iso(ended_at_raw) if ended_at_raw else None
    max_allowed_mtime = ended_dt.timestamp() if ended_dt is not None and now is None else None

    if not apply_mode:
        print(f"would_remove {entry.id} ({entry.state}) {resolved_entry}")
        return False

    try:
        freed = safe_remove_scratch_dir(
            scratch_root,
            entry.session_id,
            entry.id,
            open_paths_fn=open_paths_fn,
            pre_open_paths=open_paths,
            before_unlink=lambda: claim_gc_entry(conn, entry.id, now=now),
            max_allowed_mtime=max_allowed_mtime,
        )
        print(f"removed {entry.id} ({freed} bytes)")
        return False
    except NotEligibleError as exc:
        print(f"skip {entry.id}: {exc}")
        return False
    except (RegistryError, SafetyError, OSError) as exc:
        print(f"failed {entry.id}: {exc}", file=sys.stderr)
        return True


def _report_orphan_results(orphan_results: Sequence[dict[str, object]]) -> None:
    for item in orphan_results:
        status = item["status"]
        name = item["name"]
        if status == "removed":
            print(f"removed_orphan {name} ({item['bytes_freed']} bytes)")
        elif status == "would_remove":
            print(f"would_remove_orphan {name}")
        else:
            print(f"skip_orphan {name}: {item['reason']}")


def _cmd_gc(
    args: argparse.Namespace,
    *,
    state_dir: Path,
    scratch_root: Path,
    stdin_isatty: IsattyFn,
    open_paths_fn: OpenPathsFn | None,
    now: datetime | None,
) -> int:
    apply_mode = bool(args.apply)
    if apply_mode:
        _require_human_tty(bool(args.human), stdin_isatty, "safe-scratch gc --apply")

    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    had_errors = False
    db_path = state_dir / DB_FILENAME

    lock_cm = (
        acquire_cleaner_lock(state_dir)
        if apply_mode and state_dir.exists() and not state_dir.is_symlink()
        else contextlib.nullcontext()
    )
    active_entry_ids: set[str] = set()
    with lock_cm:
        conn: sqlite3.Connection | None = None
        if db_path.exists() or db_path.is_symlink():
            conn = connect_registry(state_dir, create=False)
        try:
            if conn is not None:
                candidates = list_gc_candidates(conn, now=now)
                if candidates and scratch_root.exists() and not scratch_root.is_symlink():
                    open_paths = filter_open_paths_under(
                        scratch_root.resolve(strict=True), get_open_paths()
                    )
                else:
                    open_paths = set()
                failed_entry_ids: set[str] = set()
                for entry in candidates:
                    if _gc_single_entry(
                        conn,
                        entry,
                        scratch_root=scratch_root,
                        apply_mode=apply_mode,
                        open_paths=open_paths,
                        open_paths_fn=open_paths_fn,
                        now=now,
                    ):
                        had_errors = True
                        failed_entry_ids.add(entry.id)
                active_entry_ids = list_active_entry_ids(conn, now=now) | failed_entry_ids

            def _orphan_max_mtime(eid: str) -> float | None:
                assert conn is not None
                row = get_entry(conn, eid)
                if row is None or row.state == "removed":
                    return None
                ended_raw = get_session_ended_at(conn, row.session_id)
                ended_dt = parse_iso(ended_raw) if ended_raw else None
                if ended_dt is None:
                    raise RegistryError(f"session {row.session_id} has no valid ended_at")
                return ended_dt.timestamp()

            orphan_results = sweep_orphaned_deleting(
                scratch_root,
                dry_run=not apply_mode,
                open_paths_fn=open_paths_fn,
                skip_entry_ids=active_entry_ids,
                claim_orphan=(lambda eid: claim_orphan_entry(conn, eid, now=now))
                if conn is not None
                else None,
                max_allowed_mtime_fn=_orphan_max_mtime
                if (conn is not None and now is None)
                else None,
            )
        finally:
            if conn is not None:
                conn.close()
    _report_orphan_results(orphan_results)
    return 1 if had_errors else 0


def main(
    argv: Sequence[str] | None = None,
    *,
    state_dir: Path | None = None,
    scratch_root: Path | None = None,
    stdin_isatty: IsattyFn | None = None,
    confirm_fn: ConfirmFn | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> int:
    """Entrypoint for safe-scratch. Never honors SAFE_CLEAN_STATE_DIR env vars."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
    resolved_root = default_scratch_root() if scratch_root is None else Path(scratch_root)
    isatty_check = sys.stdin.isatty if stdin_isatty is None else stdin_isatty
    confirm_check = _default_confirm if confirm_fn is None else confirm_fn

    try:
        if args.command == "create":
            return _cmd_create(
                args,
                state_dir=resolved_state,
                scratch_root=resolved_root,
                stdin_isatty=isatty_check,
                open_paths_fn=open_paths_fn,
                now=now,
            )
        if args.command == "path":
            return _cmd_path(args, state_dir=resolved_state, scratch_root=resolved_root)
        if args.command == "list":
            return _cmd_list(args, state_dir=resolved_state, scratch_root=resolved_root)
        if args.command == "remove":
            return _cmd_remove(
                args,
                state_dir=resolved_state,
                scratch_root=resolved_root,
                stdin_isatty=isatty_check,
                confirm_fn=confirm_check,
                open_paths_fn=open_paths_fn,
                now_epoch=now_epoch,
            )
        if args.command == "clean":
            return _cmd_clean(
                args,
                state_dir=resolved_state,
                scratch_root=resolved_root,
                stdin_isatty=isatty_check,
                confirm_fn=confirm_check,
                open_paths_fn=open_paths_fn,
                now_epoch=now_epoch,
            )
        if args.command == "gc":
            return _cmd_gc(
                args,
                state_dir=resolved_state,
                scratch_root=resolved_root,
                stdin_isatty=isatty_check,
                open_paths_fn=open_paths_fn,
                now=now,
            )
    except (AuditError, RegistryError, SafetyError, sqlite3.Error, OSError) as exc:
        print(f"safe-scratch error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
