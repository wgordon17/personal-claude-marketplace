---
name: safe-clean
description: Create, inspect, and remove session-owned scratch directories via safe-scratch without invoking raw rm -rf. Use when you need temporary workspace files, scratch build outputs, or safe cleanup of your own session's scratch directories.
allowed-tools: Bash Read
---

# Safe Clean (`safe-scratch`)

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

## Inspecting Your Scratch Entries

- Look up a scratch entry's canonical path:
  ```bash
  safe-scratch path sc-0123456789ab
  ```
- List your session's scratch entries:
  ```bash
  safe-scratch list
  ```
- Preview expired or ended-session scratch entries (read-only):
  ```bash
  safe-scratch gc --dry-run
  ```

## Rules

- Never pass `--cap-token`, `--session-id`, `--thread-id`, or `--human` yourself when running inside an agent session (`dev-guard`'s PreToolUse hook injects session identity and single-use capability tokens automatically; interactive humans run with `--human` in a TTY).
- Never run `safe-scratch gc --apply` or `safe-clean init-policy` from an agent session — those require interactive human execution in a TTY.
- Never use `rm -rf` to delete a scratch directory; always use `safe-scratch remove <id>` or `safe-scratch clean`.
