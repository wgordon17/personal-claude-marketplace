"""Settle-time proof-based cleanup engine (`safe-clean on-settle`, schema v1)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from safe_clean_lib.audit import (
    AuditError,
    acquire_cleaner_lock,
    append_audit_record,
    generate_run_id,
)
from safe_clean_lib.fs_safety import (
    DELETING_DIR_NAME,
    OpenPathsFn,
    SafetyError,
    has_open_fds_under,
    inspect_entry_lease,
    safe_remove_scratch_dir,
    snapshot_open_paths,
    staged_entry_ids_in_deleting,
)
from safe_clean_lib.policy import Policy, PolicyError, load_policy
from safe_clean_lib.proofs import (
    ApplyResult,
    ProofCandidate,
    ProofError,
    ProofWalkError,
    apply_branch_delete,
    apply_docker_delete,
    apply_worktree_delete,
    default_t3_db_path,
    prove_branch,
    prove_docker,
    prove_worktree,
    resolve_main_repo_for_worktree,
    walk_size_and_max_mtime,
)
from safe_clean_lib.registry import (
    DB_FILENAME,
    NotEligibleError,
    RegistryError,
    ScratchEntry,
    claim_thread_scratch_entry,
    connect_registry,
    default_scratch_root,
    default_state_dir,
    get_session_ended_at,
    parse_iso,
    validate_entry_id,
    validate_session_id,
    validate_thread_id,
)

SETTLE_SCHEMA_VERSION = 1


class SettleError(RuntimeError):
    """Raised on invalid input or fail-closed runtime/config error during on-settle."""


def _action(
    *,
    kind: str,
    target: str,
    status: str,
    proof: str = "",
    bytes_freed: int = 0,
    backup_ref: str | None = None,
    skip_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "target": target,
        "proof": proof,
        "status": status,
        "bytes_freed": int(bytes_freed),
        "backup_ref": backup_ref,
        "skip_reason": skip_reason,
    }


def _sessions_from_scratch_db(state_dir: Path, thread_id: str) -> set[str]:
    db_path = state_dir / DB_FILENAME
    if not db_path.exists() and not db_path.is_symlink():
        return set()
    session_ids: set[str] = set()
    conn = connect_registry(state_dir, create=False)
    try:
        rows = conn.execute(
            "SELECT session_id FROM sessions WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        for row in rows:
            with contextlib.suppress(RegistryError):
                session_ids.add(validate_session_id(str(row["session_id"])))
    except sqlite3.Error as exc:
        raise SettleError(f"Failed querying scratch.db sessions: {exc}") from exc
    finally:
        conn.close()
    return session_ids


def _extract_native_thread_id(raw_payload: object, thread_id: str) -> str | None:
    if raw_payload is None:
        return None
    try:
        payload = json.loads(str(raw_payload))
    except json.JSONDecodeError as exc:
        raise SettleError(
            f"Malformed payload_json in provider_threads for {thread_id}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise SettleError(f"Non-object payload_json in provider_threads for {thread_id}")
    native_ref = payload.get("nativeThreadRef")
    if not isinstance(native_ref, dict):
        return None
    native_id = native_ref.get("nativeId")
    if isinstance(native_id, str) and native_id.strip():
        return native_id.strip()
    return None


def _sessions_from_t3_db(t3_db_path: Path, thread_id: str) -> set[str]:
    if not t3_db_path.exists() and not t3_db_path.is_symlink():
        return set()
    uri = f"file:{t3_db_path}?mode=ro"
    try:
        t3_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise SettleError(f"Failed opening T3 state DB {t3_db_path}: {exc}") from exc

    t3_conn.row_factory = sqlite3.Row
    session_ids: set[str] = set()
    try:
        t3_conn.execute("PRAGMA busy_timeout = 5000")
        table_row = t3_conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name = 'orchestration_v2_projection_provider_threads'
            """
        ).fetchone()
        if table_row is None:
            raise SettleError(
                "T3 state DB missing orchestration_v2_projection_provider_threads table "
                "(fail-closed on unrecognized schema)"
            )
        cols = {
            str(r["name"])
            for r in t3_conn.execute(
                "PRAGMA table_info(orchestration_v2_projection_provider_threads)"
            ).fetchall()
        }
        select_cols = [c for c in ("provider_session_id", "payload_json") if c in cols]
        if "thread_id" not in cols or not select_cols:
            raise SettleError(
                "T3 provider_threads table missing required columns "
                "(fail-closed on unrecognized schema)"
            )
        query = (
            f"SELECT {', '.join(select_cols)} "
            "FROM orchestration_v2_projection_provider_threads "
            "WHERE thread_id = ?"
        )
        for row in t3_conn.execute(query, (thread_id,)).fetchall():
            if "provider_session_id" in cols and row["provider_session_id"]:
                with contextlib.suppress(RegistryError):
                    session_ids.add(validate_session_id(str(row["provider_session_id"])))
            if "payload_json" in cols:
                native_id = _extract_native_thread_id(row["payload_json"], thread_id)
                if native_id is not None:
                    with contextlib.suppress(RegistryError):
                        session_ids.add(validate_session_id(native_id))
    except sqlite3.Error as exc:
        raise SettleError(f"T3 provider_threads query error (fail-closed): {exc}") from exc
    finally:
        t3_conn.close()
    return session_ids


def resolve_thread_sessions(
    thread_id: str,
    *,
    state_dir: Path,
    t3_db_path: Path,
) -> set[str]:
    """Resolve `thread_id` -> set of `session_id`s from scratch.db and T3 statev2.sqlite."""
    validate_thread_id(thread_id)
    return _sessions_from_scratch_db(state_dir, thread_id) | _sessions_from_t3_db(
        t3_db_path, thread_id
    )


def _filter_ended_thread_sessions(
    state_dir: Path,
    thread_id: str,
    session_ids: set[str],
) -> set[str]:
    """Exclude sessions still active (`ended_at IS NULL`) or reassigned to another thread."""
    if not session_ids:
        return set()
    db_path = state_dir / DB_FILENAME
    if not db_path.exists() and not db_path.is_symlink():
        return set(session_ids)
    conn = connect_registry(state_dir, create=False)
    try:
        placeholders = ", ".join("?" for _ in session_ids)
        rows = conn.execute(
            f"""
            SELECT session_id, thread_id, ended_at FROM sessions
            WHERE session_id IN ({placeholders})
            """,
            tuple(sorted(session_ids)),
        ).fetchall()
    except sqlite3.Error as exc:
        raise SettleError(f"Failed querying sessions: {exc}") from exc
    finally:
        conn.close()

    excluded: set[str] = set()
    for row in rows:
        sid = str(row["session_id"])
        row_tid = str(row["thread_id"]) if row["thread_id"] is not None else None
        if row["ended_at"] is None or (row_tid is not None and row_tid != thread_id):
            excluded.add(sid)
    return session_ids - excluded


def _list_thread_scratch_entries(
    state_dir: Path,
    thread_id: str,
    session_ids: set[str],
) -> list[ScratchEntry]:
    db_path = state_dir / DB_FILENAME
    if not db_path.exists() and not db_path.is_symlink():
        return []
    conn = connect_registry(state_dir, create=False)
    try:
        if session_ids:
            placeholders = ", ".join("?" for _ in session_ids)
            query = f"""
                SELECT e.* FROM scratch_entries AS e
                LEFT JOIN sessions AS s ON s.session_id = e.session_id
                WHERE e.state IN ('active', 'session_ended')
                  AND (e.thread_id = ? OR e.session_id IN ({placeholders}))
                  AND (e.thread_id IS NULL OR e.thread_id = ?)
                  AND (s.thread_id IS NULL OR s.thread_id = ?)
                  AND (s.session_id IS NULL OR s.ended_at IS NOT NULL)
                ORDER BY e.created_at ASC
            """
            rows = conn.execute(
                query, (thread_id, *sorted(session_ids), thread_id, thread_id)
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT e.* FROM scratch_entries AS e
                LEFT JOIN sessions AS s ON s.session_id = e.session_id
                WHERE e.state IN ('active', 'session_ended')
                  AND e.thread_id = ?
                  AND (s.thread_id IS NULL OR s.thread_id = ?)
                  AND (s.session_id IS NULL OR s.ended_at IS NOT NULL)
                ORDER BY e.created_at ASC
                """,
                (thread_id, thread_id),
            ).fetchall()
    except sqlite3.Error as exc:
        raise SettleError(f"Failed querying scratch_entries: {exc}") from exc
    finally:
        conn.close()

    return [
        ScratchEntry(
            id=str(r["id"]),
            session_id=str(r["session_id"]),
            thread_id=str(r["thread_id"]) if r["thread_id"] is not None else None,
            label=str(r["label"]),
            canonical_path=str(r["canonical_path"]),
            created_at=str(r["created_at"]),
            expires_at=str(r["expires_at"]),
            state=str(r["state"]),
        )
        for r in rows
    ]


def _clean_thread_scratch(
    entries: list[ScratchEntry],
    *,
    thread_id: str,
    apply: bool,
    run_id: str,
    state_dir: Path,
    scratch_root: Path,
    open_paths: set[str],
    open_paths_fn: OpenPathsFn | None,
    now: datetime | None,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for entry in entries:
        target = f"{entry.session_id}/{entry.id}"
        try:
            validate_session_id(entry.session_id)
            validate_entry_id(entry.id)
        except RegistryError as exc:
            actions.append(
                _action(kind="cache", target=target, status="skipped", skip_reason=str(exc))
            )
            continue

        entry_path = scratch_root / entry.session_id / entry.id
        if not entry_path.exists() and not entry_path.is_symlink():
            staged = staged_entry_ids_in_deleting(scratch_root)
            if (
                staged is None
                or entry.id in staged
                or entry_path.exists()
                or entry_path.is_symlink()
            ):
                actions.append(
                    _action(
                        kind="cache",
                        target=target,
                        status="skipped",
                        skip_reason=f"directory currently staged in {DELETING_DIR_NAME}",
                    )
                )
                continue
            if apply:
                try:
                    conn = connect_registry(state_dir, create=False)
                    try:
                        claim_thread_scratch_entry(conn, entry.id, thread_id)
                    finally:
                        conn.close()
                except NotEligibleError as exc:
                    actions.append(
                        _action(kind="cache", target=target, status="skipped", skip_reason=str(exc))
                    )
                    continue
                except (RegistryError, sqlite3.Error, OSError) as exc:
                    actions.append(
                        _action(kind="cache", target=target, status="error", skip_reason=str(exc))
                    )
                    continue
            actions.append(
                _action(
                    kind="cache",
                    target=target,
                    status="removed" if apply else "would_remove",
                    proof="thread-owned scratch directory already absent",
                )
            )
            continue

        try:
            lease_free, resolved_entry = inspect_entry_lease(
                scratch_root, entry.session_id, entry.id
            )
        except (RegistryError, SafetyError, OSError) as exc:
            actions.append(
                _action(kind="cache", target=target, status="skipped", skip_reason=str(exc))
            )
            continue

        if not lease_free:
            actions.append(
                _action(
                    kind="cache",
                    target=str(resolved_entry),
                    status="skipped",
                    skip_reason="flock lease held",
                )
            )
            continue

        busy = has_open_fds_under(resolved_entry, open_paths)
        if busy:
            actions.append(
                _action(
                    kind="cache",
                    target=str(resolved_entry),
                    status="skipped",
                    skip_reason=f"open file descriptors detected ({busy[0]})",
                )
            )
            continue

        try:
            bytes_est, _ = walk_size_and_max_mtime(resolved_entry)
        except ProofWalkError as exc:
            actions.append(
                _action(
                    kind="cache", target=str(resolved_entry), status="skipped", skip_reason=str(exc)
                )
            )
            continue

        proof = f"thread-owned scratch ({entry.session_id}/{entry.id}), flock free, 0 open FDs"
        if not apply:
            actions.append(
                _action(
                    kind="cache",
                    target=str(resolved_entry),
                    status="would_remove",
                    proof=proof,
                    bytes_freed=bytes_est,
                )
            )
            continue

        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="cache",
            target=str(resolved_entry),
            status="pending",
            proof=proof,
            now=now,
        )
        try:
            conn = connect_registry(state_dir, create=False)
            try:
                ended_at_raw = get_session_ended_at(conn, entry.session_id)
                ended_dt = parse_iso(ended_at_raw) if ended_at_raw else None
                max_allowed_mtime = (
                    ended_dt.timestamp() if ended_dt is not None and now is None else None
                )
                freed = safe_remove_scratch_dir(
                    scratch_root,
                    entry.session_id,
                    entry.id,
                    open_paths_fn=open_paths_fn,
                    before_unlink=lambda c=conn, eid=entry.id: claim_thread_scratch_entry(
                        c, eid, thread_id
                    ),
                    max_allowed_mtime=max_allowed_mtime,
                )
            finally:
                conn.close()
        except NotEligibleError as exc:
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="cache",
                target=str(resolved_entry),
                status="failed",
                proof=proof,
                error=str(exc),
                now=now,
            )
            actions.append(
                _action(
                    kind="cache",
                    target=str(resolved_entry),
                    status="skipped",
                    proof=proof,
                    skip_reason=str(exc),
                )
            )
            continue
        except (SafetyError, RegistryError, sqlite3.Error, OSError) as exc:
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="cache",
                target=str(resolved_entry),
                status="failed",
                proof=proof,
                error=str(exc),
                now=now,
            )
            actions.append(
                _action(
                    kind="cache",
                    target=str(resolved_entry),
                    status="error",
                    proof=proof,
                    skip_reason=str(exc),
                )
            )
            continue

        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="cache",
            target=str(resolved_entry),
            status="deleted",
            bytes_freed=freed,
            proof=proof,
            now=now,
        )
        actions.append(
            _action(
                kind="cache",
                target=str(resolved_entry),
                status="removed",
                proof=proof,
                bytes_freed=freed,
            )
        )
    return actions


def _apply_or_preview_candidate(
    cand: ProofCandidate,
    *,
    kind: str,
    apply: bool,
    apply_fn: Callable[[dict[str, Any]], ApplyResult],
    include_bytes: bool = True,
    include_backup_ref: bool = False,
) -> dict[str, Any]:
    if not cand.eligible:
        return _action(
            kind=kind, target=cand.target, status="skipped", skip_reason=cand.skip_reason
        )
    if not apply:
        return _action(
            kind=kind,
            target=cand.target,
            status="would_remove",
            proof=cand.proof,
            bytes_freed=cand.bytes_estimate if include_bytes else 0,
        )
    res = apply_fn(cand.to_plan_item())
    status_map = "error" if res.status == "failed" else res.status
    return _action(
        kind=kind,
        target=res.target,
        status=status_map,
        proof=res.proof,
        bytes_freed=res.bytes_freed if include_bytes else 0,
        backup_ref=res.backup_ref if include_backup_ref else None,
        skip_reason=res.skip_reason or res.error,
    )


def _settle_docker(
    session_ids: set[str],
    policy: Policy | None,
    policy_error: str | None,
    *,
    thread_id: str,
    apply: bool,
    run_id: str,
    state_dir: Path,
    docker_bin: str,
    now: datetime | None,
    now_epoch: float | None,
) -> list[dict[str, Any]]:
    if not session_ids:
        return []
    if policy is None or not policy.protected_docker_prefixes:
        return [
            _action(
                kind="docker",
                target="session-docker-objects",
                status="skipped",
                skip_reason=policy_error
                or "protected_docker_prefixes missing in policy.json (fail-closed)",
            )
        ]
    active_policy = policy
    try:
        docker_cands = prove_docker(
            active_policy,
            state_dir=state_dir,
            docker_bin=docker_bin,
            now_epoch=now_epoch,
            target_session_ids=session_ids,
            # Apply re-proves images/volumes after removing containers; preview that outcome.
            assume_containers_removed=not apply,
        )
    except (ProofError, PolicyError) as exc:
        return [
            _action(
                kind="docker",
                target="session-docker-objects",
                status="skipped",
                skip_reason=str(exc),
            )
        ]

    def _apply_docker(item: dict[str, Any]) -> ApplyResult:
        return apply_docker_delete(
            item,
            active_policy,
            run_id=run_id,
            state_dir=state_dir,
            docker_bin=docker_bin,
            now=now,
            now_epoch=now_epoch,
            target_session_ids=session_ids,
            expected_thread_id=thread_id,
        )

    order = {"container": 0, "image": 1, "volume": 2}
    docker_cands.sort(key=lambda c: order.get(str(c.metadata.get("docker_type")), 9))
    if not apply:
        return [
            _apply_or_preview_candidate(cand, kind="docker", apply=False, apply_fn=_apply_docker)
            for cand in docker_cands
        ]

    # Apply containers first, then re-prove images/volumes so objects freed by removing
    # this thread's own stopped containers are cleaned in the same settle call.
    actions: list[dict[str, Any]] = []
    removed_any_container = False
    for cand in docker_cands:
        if str(cand.metadata.get("docker_type")) != "container":
            continue
        act = _apply_or_preview_candidate(cand, kind="docker", apply=True, apply_fn=_apply_docker)
        actions.append(act)
        if act["status"] == "removed":
            removed_any_container = True

    remaining_cands = docker_cands
    if removed_any_container:
        try:
            remaining_cands = prove_docker(
                active_policy,
                state_dir=state_dir,
                docker_bin=docker_bin,
                now_epoch=now_epoch,
                target_session_ids=session_ids,
            )
            remaining_cands.sort(key=lambda c: order.get(str(c.metadata.get("docker_type")), 9))
        except (ProofError, PolicyError) as exc:
            actions.append(
                _action(
                    kind="docker",
                    target="session-docker-objects",
                    status="skipped",
                    skip_reason=str(exc),
                )
            )
            return actions

    for cand in remaining_cands:
        if str(cand.metadata.get("docker_type")) == "container":
            continue
        actions.append(
            _apply_or_preview_candidate(cand, kind="docker", apply=True, apply_fn=_apply_docker)
        )
    return actions


def _error_payload(thread_id: str, mode: str, err: str) -> tuple[int, dict[str, Any]]:
    return 1, {
        "schema_version": SETTLE_SCHEMA_VERSION,
        "thread_id": thread_id,
        "mode": mode,
        "error": err,
        "actions": [],
        "total_bytes_freed": 0,
        "skipped_count": 0,
    }


def run_on_settle(
    *,
    thread_id: str,
    worktree: Path | None = None,
    branch: str | None = None,
    repo: Path | None = None,
    apply: bool = False,
    state_dir: Path | None = None,
    scratch_root: Path | None = None,
    config_dir: Path | None = None,
    t3_db_path: Path | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    docker_bin: str = "docker",
    cwd: Path | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute `safe-clean on-settle` and return `(exit_code, payload_dict)`."""
    mode = "apply" if apply else "dry-run"
    resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
    resolved_root = default_scratch_root() if scratch_root is None else Path(scratch_root)
    resolved_t3_db = default_t3_db_path() if t3_db_path is None else Path(t3_db_path)

    try:
        validate_thread_id(thread_id)
    except RegistryError as exc:
        return _error_payload(thread_id, mode, str(exc))

    lock_cm = acquire_cleaner_lock(resolved_state) if apply else contextlib.nullcontext()
    try:
        with lock_cm:
            session_ids = resolve_thread_sessions(
                thread_id, state_dir=resolved_state, t3_db_path=resolved_t3_db
            )
            policy: Policy | None = None
            policy_error: str | None = None
            try:
                policy = load_policy(config_dir, require_docker_prefixes=False)
            except PolicyError as exc:
                policy_error = str(exc)

            get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
            open_paths = get_open_paths()

            run_id = generate_run_id()
            actions: list[dict[str, Any]] = []

            # Resolve main repo BEFORE removing worktree so --worktree + --branch work together.
            resolved_repo: Path | None = Path(os.path.realpath(repo)) if repo is not None else None
            if resolved_repo is None and worktree is not None and worktree.exists():
                resolved_repo = resolve_main_repo_for_worktree(worktree)

            # 1. Scratch entries owned by this thread/session.
            scratch_entries = _list_thread_scratch_entries(resolved_state, thread_id, session_ids)
            actions.extend(
                _clean_thread_scratch(
                    scratch_entries,
                    thread_id=thread_id,
                    apply=apply,
                    run_id=run_id,
                    state_dir=resolved_state,
                    scratch_root=resolved_root,
                    open_paths=open_paths,
                    open_paths_fn=open_paths_fn,
                    now=now,
                )
            )

            # 2. Docker objects labeled dev-guard.session=<sid> for ended sessions of this thread.
            docker_session_ids = _filter_ended_thread_sessions(
                resolved_state, thread_id, session_ids
            )
            actions.extend(
                _settle_docker(
                    docker_session_ids,
                    policy,
                    policy_error,
                    thread_id=thread_id,
                    apply=apply,
                    run_id=run_id,
                    state_dir=resolved_state,
                    docker_bin=docker_bin,
                    now=now,
                    now_epoch=now_epoch,
                )
            )

            # 3. Worktree (if provided).
            would_remove_wt_branch: str | None = None
            if worktree is not None:
                if policy is None:
                    actions.append(
                        _action(
                            kind="worktree",
                            target=str(worktree),
                            status="skipped",
                            skip_reason=policy_error or "policy.json missing or invalid",
                        )
                    )
                else:
                    wt_cand = prove_worktree(
                        worktree,
                        policy,
                        open_paths=open_paths,
                        t3_db_path=resolved_t3_db,
                        idle_hours=0,
                        exclude_thread_id=thread_id,
                        cwd=cwd,
                        now_epoch=now_epoch,
                    )
                    if not apply and wt_cand.eligible:
                        wt_br = wt_cand.metadata.get("branch")
                        if isinstance(wt_br, str) and wt_br:
                            would_remove_wt_branch = wt_br
                    actions.append(
                        _apply_or_preview_candidate(
                            wt_cand,
                            kind="worktree",
                            apply=apply,
                            apply_fn=lambda item: apply_worktree_delete(
                                item,
                                policy,
                                run_id=run_id,
                                state_dir=resolved_state,
                                t3_db_path=resolved_t3_db,
                                open_paths_fn=open_paths_fn,
                                idle_hours=0,
                                exclude_thread_id=thread_id,
                                cwd=cwd,
                                now=now,
                                now_epoch=now_epoch,
                            ),
                        )
                    )

            # 4. Branch (if provided).
            if branch is not None:
                if policy is None:
                    actions.append(
                        _action(
                            kind="branch",
                            target=branch,
                            status="skipped",
                            skip_reason=policy_error or "policy.json missing or invalid",
                        )
                    )
                elif resolved_repo is None:
                    actions.append(
                        _action(
                            kind="branch",
                            target=branch,
                            status="skipped",
                            skip_reason=(
                                "no --repo or valid --worktree provided to locate git repository"
                            ),
                        )
                    )
                else:
                    dry_checked_out: set[str] | None = None
                    if not apply and would_remove_wt_branch == branch:
                        dry_checked_out = set()
                    br_cand = prove_branch(
                        resolved_repo,
                        branch,
                        policy,
                        now_epoch=now_epoch,
                        checked_out=dry_checked_out,
                    )
                    actions.append(
                        _apply_or_preview_candidate(
                            br_cand,
                            kind="branch",
                            apply=apply,
                            apply_fn=lambda item: apply_branch_delete(
                                item,
                                policy,
                                run_id=run_id,
                                state_dir=resolved_state,
                                now=now,
                                now_epoch=now_epoch,
                            ),
                            include_bytes=False,
                            include_backup_ref=True,
                        )
                    )
    except (SettleError, AuditError, RegistryError, SafetyError, sqlite3.Error, OSError) as exc:
        return _error_payload(thread_id, mode, str(exc))

    total_bytes = sum(
        int(a["bytes_freed"]) for a in actions if a["status"] in ("removed", "would_remove")
    )
    skipped_count = sum(1 for a in actions if a["status"] == "skipped")
    error_count = sum(1 for a in actions if a["status"] == "error")

    payload: dict[str, Any] = {
        "schema_version": SETTLE_SCHEMA_VERSION,
        "thread_id": thread_id,
        "mode": mode,
        "actions": actions,
        "total_bytes_freed": total_bytes,
        "skipped_count": skipped_count,
    }
    if error_count > 0:
        exit_code = 1
    elif skipped_count > 0:
        exit_code = 2
    else:
        exit_code = 0
    return exit_code, payload
