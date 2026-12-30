---
name: safe-clean
description: Create, inspect, and remove session-owned scratch directories via safe-scratch, preview proof-based cleanup with safe-clean --dry-run, restore 14-day Git backup refs, and run settle-time cleanup via on-settle. Use when you need temporary workspace files, read-only cleanup previews, backup restoration, or thread settle cleanup.
allowed-tools: Bash Read
---

# Safe Clean (`safe-scratch` & `safe-clean`)

Use `safe-scratch` whenever you need a temporary directory outside the current repository. Do not write to `/tmp` or run `rm -rf` on external paths.

## Two-Step Scratch Workflow

Always invoke `safe-scratch` as a standalone single command — never inside `$(...)`, backticks, pipes, or compound chains (`&&`, `||`, `;`).

1. **Create a scratch directory in its own Bash call:**
   ```bash
   safe-scratch create build-artifacts
   ```
   Read the printed `id` (`sc-<12hex>`) and canonical `path` (`~/.cache/agent-scratch/<session_id>/sc-<12hex>`) from stdout.

2. **Use the literal printed path in subsequent commands:**
   Write temporary files, logs, or test outputs inside that literal directory path.

3. **Remove the scratch directory when finished:**
   ```bash
   safe-scratch remove sc-0123456789ab
   ```
   Or remove all scratch directories owned by the current session:
   ```bash
   safe-scratch clean
   ```

## Inspecting Scratch & Cleanup Previews

Agents may run read-only previews freely:

```bash
safe-scratch path sc-0123456789ab
safe-scratch list
safe-scratch gc --dry-run
safe-clean run --kind docker --dry-run
safe-clean run --kind all --repo <repo-path> --dry-run
safe-clean run --mode backlog --dry-run
safe-clean expire-refs --repo <repo-path> --dry-run
```

To restore a branch or stash deleted by `safe-clean` within its 14-day backup window:

```bash
safe-clean restore --repo <repo-path> refs/safe-clean/<YYYY-MM-DD>/branch/<name>
```

## Settle-Time Orchestrator Cleanup (`on-settle`)

Orchestrator threads and cleanup sweepers invoke `safe-clean on-settle` using the schema-v1 JSON and exit-code contract in [settle-interface.md](../../references/settle-interface.md):

```bash
safe-clean on-settle --thread <thread_id> [--worktree <path>] [--branch <name>] --dry-run --json
```

## Rules

- Never pass `--cap-token`, `--session-id`, `--thread-id`, or `--human` yourself when running inside an agent session (`dev-guard`'s PreToolUse hook injects session identity and single-use capability tokens automatically; interactive humans run with `--human` in a TTY).
- Never run `safe-scratch gc --apply`, `safe-clean run --apply`, `safe-clean expire-refs --apply`, or `safe-clean init-policy` from an agent session — those require interactive human execution in a TTY.
- Never use `rm -rf` to delete a scratch directory; always use `safe-scratch remove <id>` or `safe-scratch clean`.
