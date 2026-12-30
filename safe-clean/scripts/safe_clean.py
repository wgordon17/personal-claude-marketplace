#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Proof-based cleaner, policy initializer, launcher installer, and on-settle CLI (`safe-clean`)."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from safe_clean_lib import require_human_tty  # noqa: E402
from safe_clean_lib.audit import (  # noqa: E402
    AuditError,
    CapExceededError,
    acquire_cleaner_lock,
    check_blast_radius,
    generate_run_id,
    incomplete_pending_entries,
    load_dry_run_plan,
    save_dry_run_plan,
)
from safe_clean_lib.fs_safety import (  # noqa: E402
    OpenPathsFn,
    SafetyError,
    snapshot_open_paths,
)
from safe_clean_lib.launcher import LauncherError, install_launchers  # noqa: E402
from safe_clean_lib.policy import Policy, PolicyError, init_policy, load_policy  # noqa: E402
from safe_clean_lib.proofs import (  # noqa: E402
    ApplyResult,
    ProofCandidate,
    ProofError,
    apply_branch_delete,
    apply_docker_delete,
    apply_legacy_cache_delete,
    apply_scratch_cache_delete,
    apply_stash_delete,
    apply_worktree_delete,
    discover_branches,
    discover_stashes,
    discover_worktrees,
    expire_backup_refs,
    find_local_helper_image,
    prove_docker,
    prove_legacy_caches,
    prove_scratch_caches,
    prove_worktree,
    prune_worktrees,
    restore_backup_ref,
)
from safe_clean_lib.registry import (  # noqa: E402
    RegistryError,
    connect_registry,
    default_state_dir,
)
from safe_clean_lib.settle import run_on_settle  # noqa: E402

IsattyFn = Callable[[], bool]


def _require_human_tty(human: bool, stdin_isatty: IsattyFn, action: str) -> None:
    require_human_tty(human, stdin_isatty, action, error_cls=PolicyError)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="safe-clean",
        description="Fail-closed proof-based cleaner, policy manager, and settle-cleanup CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init-policy",
        help="Create starter ~/.config/safe-clean/policy.json (mode 0600, requires --human + TTY)",
    )
    p_init.add_argument("--human", action="store_true", default=False)
    p_init.add_argument("--overwrite", action="store_true", default=False)

    sub.add_parser(
        "install-launchers",
        help="Install dynamic ~/.local/bin/safe-scratch and ~/.local/bin/safe-clean launchers",
    )

    p_run = sub.add_parser(
        "run",
        help="Scan and clean verified targets (--dry-run default; --apply requires TTY)",
    )
    p_run.add_argument(
        "--kind",
        choices=("worktree", "branch", "stash", "cache", "docker", "all"),
        default=None,
    )
    p_run.add_argument(
        "--mode",
        choices=("standard", "backlog"),
        default="standard",
    )
    p_run.add_argument(
        "--repo", action="append", default=[], help="Git repository path (repeatable)"
    )
    p_run.add_argument(
        "--worktree", action="append", default=[], help="Explicit worktree path (repeatable)"
    )
    run_mode = p_run.add_mutually_exclusive_group()
    run_mode.add_argument("--dry-run", action="store_true", default=False)
    run_mode.add_argument("--apply", action="store_true", default=False)
    p_run.add_argument("--plan", dest="plan_id", default=None, help="Dry-run plan ID for --apply")
    p_run.add_argument("--human", action="store_true", default=False)
    p_run.add_argument("--max-items", dest="max_items", type=int, default=None)
    p_run.add_argument("--max-gb", dest="max_gb", type=float, default=None)
    p_run.add_argument("--allow-large", action="store_true", default=False)
    p_run.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_restore = sub.add_parser(
        "restore",
        help="Restore a 14-day Git backup ref (refs/safe-clean/<YYYY-MM-DD>/<branch|stash>/...)",
    )
    p_restore.add_argument("--repo", required=True, help="Git repository path")
    p_restore.add_argument("backup_ref", help="Backup ref name under refs/safe-clean/")
    p_restore.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_expire = sub.add_parser(
        "expire-refs",
        help="Prune backup refs older than backup_ref_ttl_days (--apply requires --human + TTY)",
    )
    p_expire.add_argument("--repo", required=True, help="Git repository path")
    expire_mode = p_expire.add_mutually_exclusive_group()
    expire_mode.add_argument("--dry-run", action="store_true", default=False)
    expire_mode.add_argument("--apply", action="store_true", default=False)
    p_expire.add_argument("--human", action="store_true", default=False)
    p_expire.add_argument("--json", dest="as_json", action="store_true", default=False)

    p_settle = sub.add_parser(
        "on-settle",
        help="Machine-readable settle-time cleanup for orchestrator threads (schema v1)",
    )
    p_settle.add_argument("--thread", dest="thread_id", required=True)
    p_settle.add_argument("--worktree", default=None)
    p_settle.add_argument("--branch", default=None)
    p_settle.add_argument("--repo", default=None)
    settle_mode = p_settle.add_mutually_exclusive_group()
    settle_mode.add_argument("--dry-run", action="store_true", default=False)
    settle_mode.add_argument("--apply", action="store_true", default=False)
    p_settle.add_argument("--json", dest="as_json", action="store_true", default=False)

    return parser


def _bucket_for_kind(kind: str) -> str:
    if kind == "worktree":
        return "worktrees"
    if kind in ("branch", "stash"):
        return "git_refs"
    if kind in ("cache", "legacy_cache"):
        return "caches"
    if kind == "docker":
        return "docker"
    return kind


def _build_backlog_summary(candidates: Sequence[ProofCandidate]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {
        "worktrees": {"eligible_count": 0, "reclaimable_bytes": 0, "retained_count": 0},
        "git_refs": {"eligible_count": 0, "reclaimable_bytes": 0, "retained_count": 0},
        "caches": {"eligible_count": 0, "reclaimable_bytes": 0, "retained_count": 0},
        "docker": {"eligible_count": 0, "reclaimable_bytes": 0, "retained_count": 0},
    }
    for cand in candidates:
        b = buckets.setdefault(
            _bucket_for_kind(cand.kind),
            {"eligible_count": 0, "reclaimable_bytes": 0, "retained_count": 0},
        )
        if cand.eligible:
            b["eligible_count"] += 1
            b["reclaimable_bytes"] += int(cand.bytes_estimate)
        else:
            b["retained_count"] += 1
    return buckets


def _format_gb(num_bytes: int) -> str:
    return f"{num_bytes / 1e9:.3f} GB"


def _resolve_effective_kind(args: argparse.Namespace) -> str:
    mode = str(args.mode)
    if mode == "backlog":
        if args.kind is not None and args.kind != "all":
            raise AuditError(
                f"--mode backlog always scans all buckets; cannot combine with --kind {args.kind}"
            )
        return "all"
    return "all" if args.kind is None else str(args.kind)


def _canonical_scope(args: argparse.Namespace, effective_kind: str) -> dict[str, Any]:
    return {
        "kind": effective_kind,
        "repos": sorted(os.path.realpath(r) for r in args.repo),
        "worktrees": sorted(os.path.realpath(w) for w in args.worktree),
    }


def _scan_candidates(
    args: argparse.Namespace,
    policy: Policy,
    *,
    effective_kind: str,
    state_dir: Path | None,
    scratch_root: Path | None,
    cache_root: Path | None,
    t3_db_path: Path | None,
    open_paths: set[str],
    docker_bin: str,
    cwd: Path | None,
    now: datetime | None,
    now_epoch: float | None,
) -> list[ProofCandidate]:
    mode = str(args.mode)
    kind = effective_kind
    want_worktree = kind in ("all", "worktree")
    want_branch = kind in ("all", "branch")
    want_stash = kind in ("all", "stash")
    want_cache = kind in ("all", "cache")
    want_docker = kind in ("all", "docker")

    repos = [Path(r) for r in args.repo]
    explicit_wts = [Path(w) for w in args.worktree]
    candidates: list[ProofCandidate] = []

    if want_worktree:
        seen_wt: set[str] = set()
        for repo in repos:
            for cand in discover_worktrees(
                repo,
                policy,
                open_paths=open_paths,
                t3_db_path=t3_db_path,
                cwd=cwd,
                now_epoch=now_epoch,
            ):
                if cand.target not in seen_wt:
                    seen_wt.add(cand.target)
                    candidates.append(cand)
        for wt in explicit_wts:
            cand = prove_worktree(
                wt,
                policy,
                open_paths=open_paths,
                t3_db_path=t3_db_path,
                cwd=cwd,
                now_epoch=now_epoch,
            )
            if cand.target not in seen_wt:
                seen_wt.add(cand.target)
                candidates.append(cand)

    if want_branch:
        for repo in repos:
            candidates.extend(discover_branches(repo, policy, now_epoch=now_epoch))

    if want_stash:
        for repo in repos:
            candidates.extend(discover_stashes(repo))

    if want_cache:
        candidates.extend(
            prove_scratch_caches(
                policy,
                state_dir=state_dir,
                scratch_root=scratch_root,
                open_paths=open_paths,
                now=now,
            )
        )
        if mode == "backlog":
            candidates.extend(
                prove_legacy_caches(
                    policy,
                    cache_root=cache_root,
                    open_paths=open_paths,
                    now_epoch=now_epoch,
                )
            )

    if want_docker:
        candidates.extend(
            prove_docker(
                policy,
                state_dir=state_dir,
                docker_bin=docker_bin,
                now_epoch=now_epoch,
            )
        )

    return candidates


def _apply_sort_key(item: dict[str, Any]) -> tuple[int, int]:
    kind = str(item.get("kind", ""))
    if kind == "stash":
        idx = int(item.get("precondition", {}).get("stash_index", 0))
        return (1, -idx)
    if kind == "docker":
        dtype = str(item.get("precondition", {}).get("docker_type", ""))
        order = {"container": 0, "image": 1, "volume": 2, "build_cache": 3}
        return (2, order.get(dtype, 9))
    if kind == "worktree":
        return (0, 0)
    if kind == "branch":
        return (3, 0)
    return (4, 0)


def _cmd_run(
    args: argparse.Namespace,
    *,
    config_dir: Path | None,
    state_dir: Path | None,
    scratch_root: Path | None,
    cache_root: Path | None,
    t3_db_path: Path | None,
    stdin_isatty: IsattyFn,
    open_paths_fn: OpenPathsFn | None,
    docker_bin: str,
    cwd: Path | None,
    now: datetime | None,
    now_epoch: float | None,
) -> int:
    resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
    mode = str(args.mode)
    kind = _resolve_effective_kind(args)
    require_docker = kind in ("all", "docker")

    if args.apply:
        _require_human_tty(bool(args.human), stdin_isatty, "safe-clean run --apply")
        if not args.plan_id:
            raise AuditError("safe-clean run --apply requires --plan <plan_id>")

        expected_scope: dict[str, Any] | None = None
        if args.kind is not None or args.repo or args.worktree:
            expected_scope = {
                "kind": str(args.kind) if args.kind is not None else None,
                "repos": sorted(os.path.realpath(r) for r in args.repo) if args.repo else None,
                "worktrees": (
                    sorted(os.path.realpath(w) for w in args.worktree) if args.worktree else None
                ),
            }

        with acquire_cleaner_lock(resolved_state):
            conn = connect_registry(resolved_state, create=False)
            try:
                plan = load_dry_run_plan(
                    conn,
                    args.plan_id,
                    expected_mode=mode,
                    expected_scope=expected_scope,
                    consume=False,
                    now=now,
                )
            finally:
                conn.close()

            plan_needs_docker = any(str(i.get("kind")) == "docker" for i in plan.items)
            policy = load_policy(config_dir, require_docker_prefixes=plan_needs_docker)

            total_est = sum(int(i.get("bytes_estimate", 0)) for i in plan.items)
            check_blast_radius(
                len(plan.items),
                total_est,
                policy,
                max_items=args.max_items,
                max_gb=args.max_gb,
                allow_large=bool(args.allow_large),
            )

            # Atomically consume the plan only after policy & blast-radius checks pass.
            conn = connect_registry(resolved_state, create=False)
            try:
                plan = load_dry_run_plan(
                    conn,
                    args.plan_id,
                    expected_mode=mode,
                    expected_scope=expected_scope,
                    consume=True,
                    now=now,
                )
            finally:
                conn.close()

            run_id = generate_run_id()
            ordered_items = sorted(plan.items, key=_apply_sort_key)
            results: list[ApplyResult] = []
            affected_main_repos: set[str] = set()
            docker_helper_resolved: tuple[str | None] | None = None
            for item in ordered_items:
                ikind = str(item.get("kind", ""))
                if ikind == "worktree":
                    wt_res = apply_worktree_delete(
                        item,
                        policy,
                        run_id=run_id,
                        state_dir=resolved_state,
                        t3_db_path=t3_db_path,
                        open_paths_fn=open_paths_fn,
                        cwd=cwd,
                        now=now,
                        now_epoch=now_epoch,
                        prune=False,
                    )
                    results.append(wt_res)
                    if wt_res.status == "removed":
                        main_repo = str(item.get("precondition", {}).get("main_repo", ""))
                        if main_repo:
                            affected_main_repos.add(main_repo)
                elif ikind == "branch":
                    results.append(
                        apply_branch_delete(
                            item,
                            policy,
                            run_id=run_id,
                            state_dir=resolved_state,
                            now=now,
                            now_epoch=now_epoch,
                        )
                    )
                elif ikind == "stash":
                    results.append(
                        apply_stash_delete(
                            item,
                            policy,
                            run_id=run_id,
                            state_dir=resolved_state,
                            now=now,
                        )
                    )
                elif ikind == "cache":
                    results.append(
                        apply_scratch_cache_delete(
                            item,
                            run_id=run_id,
                            policy=policy,
                            state_dir=resolved_state,
                            open_paths_fn=open_paths_fn,
                            now=now,
                        )
                    )
                elif ikind == "legacy_cache":
                    results.append(
                        apply_legacy_cache_delete(
                            item,
                            policy,
                            run_id=run_id,
                            state_dir=resolved_state,
                            open_paths_fn=open_paths_fn,
                            now=now,
                            now_epoch=now_epoch,
                        )
                    )
                elif ikind == "docker":
                    if docker_helper_resolved is None:
                        pre = item.get("precondition", {})
                        if pre.get("docker_type") == "volume" and not pre.get("session_id"):
                            docker_helper_resolved = (find_local_helper_image(docker_bin),)
                    docker_kwargs: dict[str, Any] = {}
                    if docker_helper_resolved is not None:
                        docker_kwargs["helper_image"] = docker_helper_resolved[0]
                    results.append(
                        apply_docker_delete(
                            item,
                            policy,
                            run_id=run_id,
                            state_dir=resolved_state,
                            docker_bin=docker_bin,
                            now=now,
                            now_epoch=now_epoch,
                            **docker_kwargs,
                        )
                    )
                else:
                    results.append(
                        ApplyResult(
                            ikind,
                            str(item.get("target", "")),
                            "skipped",
                            skip_reason="unknown kind",
                        )
                    )

            for main_repo in sorted(affected_main_repos):
                prune_worktrees(main_repo)

        removed = [r for r in results if r.status == "removed"]
        skipped = [r for r in results if r.status == "skipped"]
        failed = [r for r in results if r.status == "failed"]
        total_freed = sum(r.bytes_freed for r in removed)

        payload = {
            "mode": mode,
            "action": "apply",
            "plan_id": plan.plan_id,
            "run_id": run_id,
            "removed_count": len(removed),
            "skipped_count": len(skipped),
            "failed_count": len(failed),
            "total_bytes_freed": total_freed,
            "results": [
                {
                    "kind": r.kind,
                    "target": r.target,
                    "status": r.status,
                    "bytes_freed": r.bytes_freed,
                    "backup_ref": r.backup_ref,
                    "skip_reason": r.skip_reason,
                    "error": r.error,
                }
                for r in results
            ],
        }
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"applied {plan.plan_id} (run {run_id}): "
                f"removed={len(removed)} skipped={len(skipped)} failed={len(failed)} "
                f"freed={_format_gb(total_freed)}"
            )
            for r in results:
                extra = f" backup={r.backup_ref}" if r.backup_ref else ""
                reason = f" ({r.skip_reason or r.error})" if (r.skip_reason or r.error) else ""
                print(f"  [{r.status}] {r.kind}: {r.target}{extra}{reason}")
        return 1 if failed else 0

    # Dry-run mode (default).
    policy = load_policy(config_dir, require_docker_prefixes=require_docker)
    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    open_paths = get_open_paths()

    candidates = _scan_candidates(
        args,
        policy,
        effective_kind=kind,
        state_dir=resolved_state,
        scratch_root=scratch_root,
        cache_root=cache_root,
        t3_db_path=t3_db_path,
        open_paths=open_paths,
        docker_bin=docker_bin,
        cwd=cwd,
        now=now,
        now_epoch=now_epoch,
    )
    eligible = [c for c in candidates if c.eligible]
    retained = [c for c in candidates if not c.eligible]
    total_reclaimable = sum(c.bytes_estimate for c in eligible)
    incomplete = incomplete_pending_entries(resolved_state)

    conn = connect_registry(resolved_state, create=True)
    try:
        plan = save_dry_run_plan(
            conn,
            mode=mode,
            items=[c.to_plan_item() for c in eligible],
            scope=_canonical_scope(args, kind),
            now=now,
        )
    finally:
        conn.close()

    buckets = _build_backlog_summary(candidates) if mode == "backlog" else None
    payload_dry: dict[str, Any] = {
        "mode": mode,
        "action": "dry-run",
        "plan_id": plan.plan_id,
        "expires_at": plan.expires_at,
        "eligible_count": len(eligible),
        "retained_count": len(retained),
        "reclaimable_bytes": total_reclaimable,
        "incomplete_pending_count": len(incomplete),
        "eligible": [c.to_plan_item() for c in eligible],
        "retained": [
            {
                "kind": c.kind,
                "target": c.target,
                "skip_reason": c.skip_reason,
                "bytes_estimate": c.bytes_estimate,
            }
            for c in retained
        ],
    }
    if buckets is not None:
        payload_dry["buckets"] = buckets

    if args.as_json:
        print(json.dumps(payload_dry, indent=2))
    else:
        print(f"plan_id: {plan.plan_id} (mode={mode}, expires_at={plan.expires_at})")
        if incomplete:
            print(
                f"WARNING: {len(incomplete)} incomplete pending audit entries "
                "from an earlier interrupted run"
            )
        if buckets is not None:
            print("| Bucket | Eligible | Reclaimable | Retained (no proof) |")
            print("|---|---:|---:|---:|")
            for bname, stats in buckets.items():
                print(
                    f"| {bname} | {stats['eligible_count']} | "
                    f"{_format_gb(stats['reclaimable_bytes'])} | {stats['retained_count']} |"
                )
        else:
            print(
                f"eligible: {len(eligible)} ({_format_gb(total_reclaimable)}), "
                f"retained: {len(retained)}"
            )
        for c in eligible:
            warn = f" WARNING: {'; '.join(c.warnings)}" if c.warnings else ""
            size_str = _format_gb(c.bytes_estimate)
            print(f"  [would_remove] {c.kind}: {c.target} ({size_str}) — {c.proof}{warn}")
        for c in retained:
            print(f"  [retained] {c.kind}: {c.target} — {c.skip_reason}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    result = restore_backup_ref(Path(args.repo), args.backup_ref)
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"{result['status']} {result['kind']} {result['target']} at {result['oid']}")
    return 0


def _cmd_expire_refs(
    args: argparse.Namespace,
    *,
    config_dir: Path | None,
    stdin_isatty: IsattyFn,
    now: datetime | None,
) -> int:
    apply_mode = bool(args.apply)
    if apply_mode:
        _require_human_tty(bool(args.human), stdin_isatty, "safe-clean expire-refs --apply")
    policy = load_policy(config_dir, require_docker_prefixes=False)
    results = expire_backup_refs(Path(args.repo), policy, dry_run=not apply_mode, now=now)
    if args.as_json:
        print(json.dumps({"mode": "apply" if apply_mode else "dry-run", "refs": results}, indent=2))
    else:
        for row in results:
            print(f"[{row['status']}] {row['ref']} ({row['reason']})")
    return 1 if any(r["status"] == "failed" for r in results) else 0


def _cmd_on_settle(
    args: argparse.Namespace,
    *,
    config_dir: Path | None,
    state_dir: Path | None,
    scratch_root: Path | None,
    t3_db_path: Path | None,
    open_paths_fn: OpenPathsFn | None,
    docker_bin: str,
    cwd: Path | None,
    now: datetime | None,
    now_epoch: float | None,
) -> int:
    exit_code, payload = run_on_settle(
        thread_id=args.thread_id,
        worktree=Path(args.worktree) if args.worktree else None,
        branch=args.branch,
        repo=Path(args.repo) if args.repo else None,
        apply=bool(args.apply),
        state_dir=state_dir,
        scratch_root=scratch_root,
        config_dir=config_dir,
        t3_db_path=t3_db_path,
        open_paths_fn=open_paths_fn,
        docker_bin=docker_bin,
        cwd=cwd,
        now=now,
        now_epoch=now_epoch,
    )
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"on-settle thread={payload['thread_id']} mode={payload['mode']} "
            f"freed={payload['total_bytes_freed']} skipped={payload['skipped_count']}"
        )
        for act in payload["actions"]:
            reason = f" ({act['skip_reason']})" if act.get("skip_reason") else ""
            print(f"  [{act['status']}] {act['kind']}: {act['target']}{reason}")
    return exit_code


def main(
    argv: Sequence[str] | None = None,
    *,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    scratch_root: Path | None = None,
    cache_root: Path | None = None,
    t3_db_path: Path | None = None,
    bin_dir: Path | None = None,
    installed_plugins_path: Path | None = None,
    stdin_isatty: IsattyFn | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    docker_bin: str = "docker",
    cwd: Path | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> int:
    """Entrypoint for safe-clean. Never honors SAFE_CLEAN_CONFIG_DIR or SAFE_CLEAN_STATE_DIR."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    isatty_check = sys.stdin.isatty if stdin_isatty is None else stdin_isatty

    try:
        if args.command == "init-policy":
            _require_human_tty(bool(args.human), isatty_check, "safe-clean init-policy")
            policy_path = init_policy(config_dir=config_dir, overwrite=args.overwrite)
            print(f"initialized policy: {policy_path}")
            return 0

        if args.command == "install-launchers":
            paths = install_launchers(
                bin_dir=bin_dir,
                installed_plugins_path=installed_plugins_path,
            )
            for path in paths:
                print(f"installed launcher: {path}")
            return 0

        if args.command == "run":
            return _cmd_run(
                args,
                config_dir=config_dir,
                state_dir=state_dir,
                scratch_root=scratch_root,
                cache_root=cache_root,
                t3_db_path=t3_db_path,
                stdin_isatty=isatty_check,
                open_paths_fn=open_paths_fn,
                docker_bin=docker_bin,
                cwd=cwd,
                now=now,
                now_epoch=now_epoch,
            )

        if args.command == "restore":
            return _cmd_restore(args)

        if args.command == "expire-refs":
            return _cmd_expire_refs(
                args,
                config_dir=config_dir,
                stdin_isatty=isatty_check,
                now=now,
            )

        if args.command == "on-settle":
            return _cmd_on_settle(
                args,
                config_dir=config_dir,
                state_dir=state_dir,
                scratch_root=scratch_root,
                t3_db_path=t3_db_path,
                open_paths_fn=open_paths_fn,
                docker_bin=docker_bin,
                cwd=cwd,
                now=now,
                now_epoch=now_epoch,
            )
    except (
        PolicyError,
        LauncherError,
        AuditError,
        CapExceededError,
        ProofError,
        RegistryError,
        SafetyError,
        sqlite3.Error,
        OSError,
    ) as exc:
        print(f"safe-clean error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
