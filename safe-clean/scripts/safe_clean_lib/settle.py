"""Settle-time proof-based cleanup engine (`safe-clean on-settle`, schema v1)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from safe_clean_lib.audit import append_audit_record, generate_run_id
from safe_clean_lib.fs_safety import (
    OpenPathsFn,
    SafetyError,
    has_open_fds_under,
    inspect_entry_lease,
    safe_remove_scratch_dir,
    snapshot_open_paths,
)
from safe_clean_lib.policy import Policy, PolicyError, load_policy
from safe_clean_lib.proofs import (
    ProofError,
    ProofWalkError,
    apply_branch_delete,
    apply_docker_delete,
    apply_worktree_delete,
    default_t3_db_path,
    prove_branch,
    prove_docker,
    prove_worktree,
    walk_size_and_max_mtime,
)
from safe_clean_lib.registry import (
    DB_FILENAME,
    RegistryError,
    ScratchEntry,
    connect_registry,
    default_scratch_root,
    default_state_dir,
    mark_entry_removed,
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


def resolve_thread_sessions(
    thread_id: str,
    *,
    state_dir: Path,
    t3_db_path: Path,
) -> set[str]:
    """Resolve `thread_id` -> set of `session_id`s from scratch.db and T3 statev2.sqlite."""
    validate_thread_id(thread_id)
    session_ids: set[str] = set()

    db_path = state_dir / DB_FILENAME
    if db_path.exists() or db_path.is_symlink():
        conn = connect_registry(state_dir, create=False)
        try:
            rows = conn.execute(
                "SELECT session_id FROM sessions WHERE thread_id = ?", (thread_id,)
            ).fetchall()
            for row in rows:
                sid = str(row["session_id"])
                try:
                    session_ids.add(validate_session_id(sid))
                except RegistryError:
                    continue
        except sqlite3.Error as exc:
            raise SettleError(f"Failed querying scratch.db sessions: {exc}") from exc
        finally:
            conn.close()

    if t3_db_path.exists() or t3_db_path.is_symlink():
        uri = f"file:{t3_db_path}?mode=ro"
        try:
            t3_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            raise SettleError(f"Failed opening T3 state DB {t3_db_path}: {exc}") from exc
        t3_conn.row_factory = sqlite3.Row
        try:
            t3_conn.execute("PRAGMA busy_timeout = 5000")
            table_row = t3_conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name = 'orchestration_v2_projection_provider_threads'
                """
            ).fetchone()
            if table_row is not None:
                cols = {
                    str(r["name"])
                    for r in t3_conn.execute(
                        "PRAGMA table_info(orchestration_v2_projection_provider_threads)"
                    ).fetchall()
                }
                select_cols: list[str] = []
                if "provider_session_id" in cols:
                    select_cols.append("provider_session_id")
                if "payload_json" in cols:
                    select_cols.append("payload_json")
                if select_cols and "thread_id" in cols:
                    query = (
                        f"SELECT {', '.join(select_cols)} "
                        "FROM orchestration_v2_projection_provider_threads "
                        "WHERE thread_id = ?"
                    )
                    for row in t3_conn.execute(query, (thread_id,)).fetchall():
                        if "provider_session_id" in cols and row["provider_session_id"]:
                            raw_sid = str(row["provider_session_id"])
                            with contextlib.suppress(RegistryError):
                                session_ids.add(validate_session_id(raw_sid))
                        if "payload_json" in cols and row["payload_json"] is not None:
                            try:
                                payload = json.loads(str(row["payload_json"]))
                            except json.JSONDecodeError as exc:
                                raise SettleError(
                                    f"Malformed payload_json in provider_threads "
                                    f"for {thread_id}: {exc}"
                                ) from exc
                            if isinstance(payload, dict):
                                native_ref = payload.get("nativeThreadRef")
                                if isinstance(native_ref, dict):
                                    native_id = native_ref.get("nativeId")
                                    if isinstance(native_id, str) and native_id.strip():
                                        with contextlib.suppress(RegistryError):
                                            session_ids.add(validate_session_id(native_id.strip()))
        except sqlite3.Error as exc:
            raise SettleError(f"T3 provider_threads query error (fail-closed): {exc}") from exc
        finally:
            t3_conn.close()

    return session_ids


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
                SELECT * FROM scratch_entries
                WHERE state IN ('active', 'session_ended')
                  AND (thread_id = ? OR session_id IN ({placeholders}))
                ORDER BY created_at ASC
            """
            rows = conn.execute(query, (thread_id, *sorted(session_ids))).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM scratch_entries
                WHERE state IN ('active', 'session_ended') AND thread_id = ?
                ORDER BY created_at ASC
                """,
                (thread_id,),
            ).fetchall()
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


def _resolve_main_repo_for_worktree(worktree_path: Path) -> Path | None:
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            return Path(os.path.realpath(line[len("worktree ") :].strip()))
    return None


def _clean_thread_scratch(
    entries: list[ScratchEntry],
    *,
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
            if apply:
                conn = connect_registry(state_dir, create=False)
                try:
                    mark_entry_removed(conn, entry.id)
                finally:
                    conn.close()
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
            freed = safe_remove_scratch_dir(
                scratch_root, entry.session_id, entry.id, open_paths_fn=open_paths_fn
            )
            conn = connect_registry(state_dir, create=False)
            try:
                mark_entry_removed(conn, entry.id)
            finally:
                conn.close()
        except (SafetyError, RegistryError, OSError) as exc:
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
        return 1, {
            "schema_version": SETTLE_SCHEMA_VERSION,
            "thread_id": thread_id,
            "mode": mode,
            "error": str(exc),
            "actions": [],
            "total_bytes_freed": 0,
            "skipped_count": 0,
        }

    try:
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
    except (SettleError, RegistryError, SafetyError, OSError) as exc:
        return 1, {
            "schema_version": SETTLE_SCHEMA_VERSION,
            "thread_id": thread_id,
            "mode": mode,
            "error": str(exc),
            "actions": [],
            "total_bytes_freed": 0,
            "skipped_count": 0,
        }

    run_id = generate_run_id()
    actions: list[dict[str, Any]] = []

    # Resolve main repo BEFORE removing worktree so --worktree + --branch work together.
    resolved_repo: Path | None = Path(os.path.realpath(repo)) if repo is not None else None
    if resolved_repo is None and worktree is not None and worktree.exists():
        resolved_repo = _resolve_main_repo_for_worktree(worktree)

    # 1. Scratch entries owned by this thread/session.
    scratch_entries = _list_thread_scratch_entries(resolved_state, thread_id, session_ids)
    actions.extend(
        _clean_thread_scratch(
            scratch_entries,
            apply=apply,
            run_id=run_id,
            state_dir=resolved_state,
            scratch_root=resolved_root,
            open_paths=open_paths,
            open_paths_fn=open_paths_fn,
            now=now,
        )
    )

    # 2. Docker objects labeled dev-guard.session=<sid> for this thread's sessions.
    if session_ids:
        if policy is None or not policy.protected_docker_prefixes:
            actions.append(
                _action(
                    kind="docker",
                    target="session-docker-objects",
                    status="skipped",
                    skip_reason=policy_error
                    or "protected_docker_prefixes missing in policy.json (fail-closed)",
                )
            )
        else:
            try:
                docker_cands = prove_docker(
                    policy,
                    state_dir=resolved_state,
                    docker_bin=docker_bin,
                    now_epoch=now_epoch,
                    target_session_ids=session_ids,
                )
            except (ProofError, PolicyError) as exc:
                actions.append(
                    _action(
                        kind="docker",
                        target="session-docker-objects",
                        status="skipped",
                        skip_reason=str(exc),
                    )
                )
            else:
                # Containers first, then images, then volumes so stopped containers release refs.
                order = {"container": 0, "image": 1, "volume": 2}
                docker_cands.sort(key=lambda c: order.get(str(c.metadata.get("docker_type")), 9))
                for cand in docker_cands:
                    if not cand.eligible:
                        actions.append(
                            _action(
                                kind="docker",
                                target=cand.target,
                                status="skipped",
                                skip_reason=cand.skip_reason,
                            )
                        )
                    elif not apply:
                        actions.append(
                            _action(
                                kind="docker",
                                target=cand.target,
                                status="would_remove",
                                proof=cand.proof,
                                bytes_freed=cand.bytes_estimate,
                            )
                        )
                    else:
                        res = apply_docker_delete(
                            cand.to_plan_item(),
                            policy,
                            run_id=run_id,
                            state_dir=resolved_state,
                            docker_bin=docker_bin,
                            now=now,
                            target_session_ids=session_ids,
                        )
                        status_map = "error" if res.status == "failed" else res.status
                        actions.append(
                            _action(
                                kind="docker",
                                target=res.target,
                                status=status_map,
                                proof=res.proof,
                                bytes_freed=res.bytes_freed,
                                skip_reason=res.skip_reason or res.error,
                            )
                        )

    # 3. Worktree (if provided).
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
            if not wt_cand.eligible:
                actions.append(
                    _action(
                        kind="worktree",
                        target=wt_cand.target,
                        status="skipped",
                        skip_reason=wt_cand.skip_reason,
                    )
                )
            elif not apply:
                actions.append(
                    _action(
                        kind="worktree",
                        target=wt_cand.target,
                        status="would_remove",
                        proof=wt_cand.proof,
                        bytes_freed=wt_cand.bytes_estimate,
                    )
                )
            else:
                res = apply_worktree_delete(
                    wt_cand.to_plan_item(),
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
                )
                status_map = "error" if res.status == "failed" else res.status
                actions.append(
                    _action(
                        kind="worktree",
                        target=res.target,
                        status=status_map,
                        proof=res.proof,
                        bytes_freed=res.bytes_freed,
                        skip_reason=res.skip_reason or res.error,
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
                    skip_reason="no --repo or valid --worktree provided to locate git repository",
                )
            )
        else:
            br_cand = prove_branch(resolved_repo, branch, policy, now_epoch=now_epoch)
            if not br_cand.eligible:
                actions.append(
                    _action(
                        kind="branch",
                        target=br_cand.target,
                        status="skipped",
                        skip_reason=br_cand.skip_reason,
                    )
                )
            elif not apply:
                actions.append(
                    _action(
                        kind="branch",
                        target=br_cand.target,
                        status="would_remove",
                        proof=br_cand.proof,
                    )
                )
            else:
                res = apply_branch_delete(
                    br_cand.to_plan_item(),
                    policy,
                    run_id=run_id,
                    state_dir=resolved_state,
                    now=now,
                    now_epoch=now_epoch,
                )
                status_map = "error" if res.status == "failed" else res.status
                actions.append(
                    _action(
                        kind="branch",
                        target=res.target,
                        status=status_map,
                        proof=res.proof,
                        backup_ref=res.backup_ref,
                        skip_reason=res.skip_reason or res.error,
                    )
                )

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
