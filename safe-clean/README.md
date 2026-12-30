# safe-clean

Fail-closed session-owned scratch CLI (`safe-scratch`), proof-based cleaner (`safe-clean`), 14-day Git backup refs, backlog cleanup, settle-time orchestrator interface (`on-settle`), user-local policy schema (`policy.json`), version-resilient `~/.local/bin/` launchers, and symlink-safe `dir_fd` deletion for coding agents.

Pure Python 3.13+ standard library — zero third-party runtime dependencies.

## Components

- **Skill:** `/safe-clean:safe-clean` — agent workflow for session-owned scratch directories, read-only cleanup previews, and `on-settle` integration
- **Reference:** [settle-interface.md](references/settle-interface.md) — versioned JSON and exit-code contract (`schema_version: 1`) for `safe-clean on-settle`
- **CLIs:**
  - `safe-clean/scripts/safe_scratch.py` (`safe-scratch`) — session-owned scratch lifecycle (`create`, `path`, `list`, `remove`, `clean`, `gc`)
  - `safe-clean/scripts/safe_clean.py` (`safe-clean`) — proof-based cleaner (`run`, `restore`, `expire-refs`, `on-settle`), policy initialization (`init-policy`), and launcher installation (`install-launchers`)

## Setup

Install the plugin, then install the `~/.local/bin/` launchers and initialize your local policy file from an interactive terminal:

```bash
# Install version-resilient launchers at ~/.local/bin/safe-scratch and ~/.local/bin/safe-clean
uv run --script <plugin-install-path>/scripts/safe_clean.py install-launchers

# Initialize ~/.config/safe-clean/policy.json (mode 0600; requires interactive TTY)
safe-clean init-policy --human
```

The launchers resolve `safe-clean@personal-claude-marketplace`'s current `installPath` dynamically from `~/.claude/plugins/installed_plugins.json`, so plugin updates never leave stale symlinks behind.

## `safe-scratch` Lifecycle

Scratch directories are created under `~/.cache/agent-scratch/<session_id>/<id>/` (`0700`) and tracked in an SQLite WAL registry at `~/.local/share/safe-clean/scratch.db` (`PRAGMA user_version = 1`, directory `0700`, database `0600`).

| Command | Purpose |
|---------|---------|
| `safe-scratch create <label> --session-id <sid> [--thread-id <tid>] [--ttl-hours 48]` | Create a registered scratch directory (`sc-<12hex>`) and print its ID and canonical path (humans may pass `--human` in an interactive TTY, defaulting `session_id` to `human`) |
| `safe-scratch path <id> --session-id <sid>` | Print the canonical path of a registered scratch entry for `<sid>` |
| `safe-scratch list --session-id <sid> [--include-removed]` | List `active` and `session_ended` entries (plus `removed` with `--include-removed`) for `<sid>` |
| `safe-scratch remove <id> (--cap-token <tok> \| --human)` | Remove a single scratch entry after ownership, `flock`, `lsof`, and `O_NOFOLLOW` verification |
| `safe-scratch clean (--cap-token <tok> \| --human)` | Remove all non-removed scratch entries owned by the token's session (or `human` in an interactive TTY) |
| `safe-scratch gc [--dry-run \| --apply --human]` | Inspect or remove expired / `session_ended` scratch entries whose session is not active, and orphaned `.deleting/<id>-<16hex>` crash leftovers (`--apply` requires `--human` and an interactive TTY) |

### Two-Step Agent Workflow

Agents invoke `safe-scratch create <label>` as a standalone command in one Bash call, read the printed `id` and `path`, and pass the literal path to subsequent commands. Never wrap `safe-scratch` in command substitution (`$(safe-scratch create ...)`) or compound shell chains (`&&`, `;`, `|`).

## Proof-Based Cleaner (`safe-clean`)

Every deletion requires a per-kind proof, an approved dry-run plan (persisted in `scratch.db` with a 5-minute TTL, or 30 minutes for `--mode backlog`), interactive `--human` TTY confirmation, blast-radius cap checks, and immediate pre-delete TOCTOU re-verification. Missing, stale, or contradictory proof always keeps the target.

| Command | Purpose |
|---------|---------|
| `safe-clean run [--kind worktree\|branch\|stash\|cache\|docker\|all] [--mode standard\|backlog] [--repo <path>] [--worktree <path>] [--dry-run \| --apply --plan <id> --human] [--max-items N] [--max-gb G] [--allow-large] [--json]` | Scan targets, persist a dry-run plan, or apply an approved plan after re-verifying every precondition |
| `safe-clean restore --repo <path> <backup-ref>` | Restore a 14-day Git backup ref (`refs/safe-clean/<YYYY-MM-DD>/<branch\|stash>/...`) |
| `safe-clean expire-refs --repo <path> [--dry-run \| --apply --human]` | Preview or prune Git backup refs older than `backup_ref_ttl_days` (default 14 days) |
| `safe-clean on-settle --thread <thread_id> [--worktree <path>] [--branch <name>] [--repo <path>] [--dry-run \| --apply] [--json]` | Machine-readable settle-time cleanup for orchestrators (see [settle-interface.md](references/settle-interface.md)) |

### Per-Kind Proofs

- **Worktrees:** Must be a non-main, unlocked git worktree not containing `cwd`, with zero tracked/untracked changes, no `assume-unchanged` or `skip-worktree` tracked files, no non-empty uninitialized submodules, all ignored entries matching `disposable_ignored_globs` (default policy includes `.cache/` alongside `.pytest_cache/`, `.venv/`, `node_modules/`, etc., and supports precise sub-path globs like `.cache/uv/` inside collapsed ignored directories when narrowed in `policy.json`, while `.git`, `hack/`, `.env*`, `*.key`, `*_Conflict*` (case-insensitively), and unrecognized entries always block; disposable directories are inspected recursively without following symlinks, so a protected entry, nested Git repo, symlink, special file, or unreadable subdirectory at any depth inside one also blocks), zero unpushed commits, zero active/unsettled T3 threads in `~/.t3/userdata/statev2.sqlite`, zero open file descriptors (`lsof -nP -F pfn`), and idle age `>= worktree_idle_hours`. Before deletion, `apply` stages the worktree to a sibling `.safe-clean-wt-<16hex>` directory via `git worktree move`, re-verifies status and `lsof` on the moved copy (rolling back if anything changed or has open FDs, and retaining worktrees that cannot be moved such as initialized submodules), and then runs `git worktree remove` (never `--force`). *(Residual OS limit: a process that already held an open directory descriptor inside the worktree before staging and creates a file only after post-stage `lsof` and before `git worktree remove` cannot be prevented without OS-level directory freezing, though `lsof` on the staged copy catches open descriptors/cwds.)*
- **Local branches:** Must not match `protected_branch_patterns`, not be checked out in any worktree, and prove merge via `git merge-base --is-ancestor` or squash-merge via `git merge-tree --write-tree` against the remote base ref (with a `branch_idle_hours` guard against brand-new 0-commit/empty-commit branches). Creates and verifies `refs/safe-clean/<YYYY-MM-DD>/branch/<name>` before atomic CAS deletion (`git update-ref -d`).
- **Git stashes:** Auto-eligible only when `git diff` against the base commit is empty and no untracked files exist. Creates a backup ref under `refs/safe-clean/<YYYY-MM-DD>/stash/...` before dropping.
- **Scratch caches (`--kind cache`):** Standard mode only inspects `~/.cache/agent-scratch/*` and `.deleting/` orphans — never legacy `~/.cache/*`.
- **Legacy backlog caches (`--mode backlog`):** Scans top-level `~/.cache/*` lazily one folder at a time, skipping `agent-scratch`, all `protected_cache_names`, symlinks, open-FD directories, and directories with any nested file modified within `cache_idle_hours`, then removes approved entries via `O_NOFOLLOW` `dir_fd` traversal.
- **Docker:** Requires valid `policy.json` with non-empty `protected_docker_prefixes`. Never removes running containers, protected-prefix/label objects, images/volumes referenced by any running or stopped container, named volumes, or unused tagged images (reported as retained for manual review). Stopped session containers are removed without `-v` only when `sessions.ended_at IS NOT NULL`. Unattached anonymous volumes without an ended `dev-guard.session` label are removed only if verified empty via a labelled, read-only, networkless local helper container (`--pull=never`); if emptiness cannot be proven, the volume is retained. Containers that vanish mid-scan are skipped and noted while real Docker errors fail closed.

### Synology Drive & Audit Log

- **Synology Drive caveat:** Worktrees under `synology_sync_roots` are flagged `synology_synced=True` in dry-run output because deletion propagates to the NAS and is not recoverable from Synology's Recycle Bin.
- **Two-phase audit log:** Every deletion writes an `fsync`'d `pending` JSONL record to `~/.local/share/safe-clean/audit.jsonl` (`0600`) before deleting and a `deleted`/`failed` record afterward, surfacing interrupted runs on the next scan.

## Policy File (`~/.config/safe-clean/policy.json`)

Schema version `1` (`"schema_version": 1`). The loader enforces `0700` on `~/.config/safe-clean` and `0600` on `policy.json`, failing closed if the file is missing, malformed, group/world-writable, or carries an unsupported schema version.

Protected Docker prefixes and local paths live exclusively in this user-local file — never in the repository.

## Security Guarantees

- **Fail-closed identifier validation:** `session_id`, entry `id`, `label`, `thread_id`, and `plan_id` are strictly regex-validated.
- **No env-var state/config redirection:** Production CLI entrypoints ignore `SAFE_CLEAN_STATE_DIR` and `SAFE_CLEAN_CONFIG_DIR`.
- **Single-use capability tokens & TTY gates:** `safe-scratch remove`/`clean` require a single-use capability token or interactive `--human` TTY confirmation. `safe-scratch gc --apply`, `safe-clean run --apply`, `safe-clean expire-refs --apply`, and `safe-clean init-policy` all require `--human` and an interactive TTY (`sys.stdin.isatty()`).
- **Symlink-safe, `dir_fd`-pinned deletion:** All directory removals open components step-by-step with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`, verify `st_dev`/inode invariants, check `flock` and `lsof`, and unlink via `dir_fd` without ever calling `shutil.rmtree`.
