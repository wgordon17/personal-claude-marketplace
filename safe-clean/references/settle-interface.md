# `safe-clean on-settle` Interface Contract (Schema v1)

Stable CLI and JSON contract for external orchestrator threads and cleanup sweepers settling a completed thread.

## Command

```bash
safe-clean on-settle \
  --thread <thread_id> \
  [--worktree <path>] \
  [--branch <name>] \
  [--repo <path>] \
  [--dry-run | --apply] \
  [--json]
```

- `--dry-run` is the default when neither `--dry-run` nor `--apply` is passed.
- `--thread <thread_id>` is required and validated against `^[A-Za-z0-9._:-]{1,128}$`.
- `--apply` is the only non-interactive apply path in `safe-clean` (strict proof-only; never touches legacy `~/.cache/*`; gated as `ask`/trustable in `dev-guard` under rule `safe-clean-on-settle`).

## Resolution & Execution Order

1. **Session resolution:** Looks up all `session_id`s associated with `<thread_id>` from:
   - `~/.local/share/safe-clean/scratch.db` (`sessions WHERE thread_id = ?`), and
   - `~/.t3/userdata/statev2.sqlite` (`orchestration_v2_projection_provider_threads`, reading `provider_session_id` and `$.nativeThreadRef.nativeId`, opened read-only; any SQLite or JSON error fails closed with exit `1`).
2. **Thread scratch entries:** Removes `active` / `session_ended` `scratch_entries` owned by those `session_id`s or `thread_id` whose owning session has ended (`sessions.ended_at IS NOT NULL`) and has not been reassigned to another thread, once `flock`, `.deleting/` staging, and `lsof` open-FD checks pass (atomically verified under `BEGIN IMMEDIATE` before unlink).
3. **Thread Docker objects:** Removes stopped containers (without `-v`), then unreferenced images, then unattached anonymous volumes labeled `dev-guard.session=<sid>` for those `session_id`s when `~/.config/safe-clean/policy.json` is valid with non-empty `protected_docker_prefixes` and the object does not match protected prefixes/labels. Named volumes are always `skipped`, even with a session label. `--dry-run` previews images and volumes as if the removable containers were already gone.
4. **Worktree (`--worktree`):** Verifies clean status (only `disposable_ignored_globs` ignored files allowed, no `assume-unchanged`/`skip-worktree` files, no non-empty uninitialized submodules, no nested/bare Git repos or protected entries inside disposable dirs), pushed `HEAD`, zero open FDs, not locked/CWD/main, and zero *other* active/unsettled T3 threads sharing `worktreePath` (`idle_hours=0`, `exclude_thread_id=<thread_id>`). Before deletion, stages the worktree to a sibling `.safe-clean-wt-<16hex>` directory via `git worktree move`, re-verifies status and `lsof` on the moved copy (rolling back on mismatch and retaining unmovable worktrees such as initialized submodules), and then runs `git worktree remove` (never `--force`).
5. **Branch (`--branch`):** Verifies unprotected, not checked out in any worktree, merged or squash-merged (`git merge-tree --write-tree`) into the remote base ref, and passes the 0-commit age guard. Writes a 14-day backup ref under `refs/safe-clean/<YYYY-MM-DD>/branch/...` before atomic compare-and-swap deletion (`git update-ref -d`).

## JSON Output (`--json`)

```json
{
  "schema_version": 1,
  "thread_id": "thread-example-01",
  "mode": "dry-run",
  "actions": [
    {
      "kind": "cache",
      "target": "/path/to/scratch/entry",
      "proof": "thread-owned scratch (sid/sc-0123456789ab), flock free, 0 open FDs",
      "status": "would_remove",
      "bytes_freed": 4096,
      "backup_ref": null,
      "skip_reason": null
    }
  ],
  "total_bytes_freed": 4096,
  "skipped_count": 0
}
```

### Action `status` Values

- `would_remove`: eligible target in `--dry-run` mode
- `removed`: target deleted in `--apply` mode after pre-delete re-verification
- `skipped`: target kept for lack of proof (see `skip_reason`)
- `error`: runtime failure during deletion

## Exit Codes

| Code | Meaning | Caller Action |
|------|---------|---------------|
| `0` | All evaluated targets cleaned (or dry-run clean, `skipped_count == 0`) | Complete settle |
| `2` | One or more targets skipped for lack of proof (`skipped_count > 0`) | Record leftovers with owner from `actions[].skip_reason` |
| `1` | Runtime, validation, or config/DB error | Treat as failed settle cleanup; do not delete manually |
