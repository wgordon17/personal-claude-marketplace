# safe-clean

Fail-closed session-owned scratch CLI (`safe-scratch`), user-local policy schema (`policy.json`), version-resilient `~/.local/bin/` launchers, and symlink-safe `dir_fd` deletion for coding agents.

Pure Python 3.13+ standard library — zero third-party runtime dependencies.

## Components

- **Skill:** `/safe-clean:safe-clean` — agent workflow for creating, inspecting, and deleting session-owned scratch directories without raw `rm -rf`
- **CLIs:**
  - `safe-clean/scripts/safe_scratch.py` (`safe-scratch`) — session-owned scratch lifecycle (`create`, `path`, `list`, `remove`, `clean`, `gc`)
  - `safe-clean/scripts/safe_clean.py` (`safe-clean`) — policy initialization (`init-policy`) and launcher installation (`install-launchers`)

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
| `safe-scratch gc [--dry-run \| --apply --human]` | Inspect or remove expired / `session_ended` scratch entries and orphaned `.deleting/<id>-<16hex>` crash leftovers (`--apply` requires `--human` and an interactive TTY) |

### Two-Step Agent Workflow

Agents invoke `safe-scratch create <label>` as a standalone command in one Bash call, read the printed `id` and `path`, and pass the literal path to subsequent commands. Never wrap `safe-scratch` in command substitution (`$(safe-scratch create ...)`) or compound shell chains (`&&`, `;`, `|`).

## Policy File (`~/.config/safe-clean/policy.json`)

Schema version `1` (`"schema_version": 1`). The loader enforces `0700` on `~/.config/safe-clean` and `0600` on `policy.json`, failing closed if the file is missing, malformed, group/world-writable, or carries an unsupported schema version.

Protected Docker prefixes and local paths live exclusively in this user-local file — never in the repository.

Key fields:

- `schema_version`: `1`
- `protected_docker_prefixes`: list of Docker name/image/volume prefixes that must never be deleted
- `protected_docker_labels`: list of `key=value` labels that must never be deleted (default `["keep=true"]`)
- `protected_cache_names`: top-level `~/.cache` tool cache directories that must never be deleted
- `disposable_ignored_globs`: explicit allowlist of disposable gitignored entries
- `protected_branch_patterns`: branch patterns that must never be deleted (default `["main", "master", "develop", "release/*"]`)
- `worktree_idle_hours`, `branch_idle_hours`, `cache_idle_hours` (default `48`), `docker_until_hours` (default `168`), `backup_ref_ttl_days` (default `14`)
- `max_items_per_run` (default `20`), `max_gb_per_run` (default `30.0`)
- `synology_sync_roots`: local sync roots where deletions propagate to remote storage

## Security Guarantees

- **Fail-closed identifier validation:** `session_id` (`^[A-Za-z0-9_-]{1,64}$`), entry `id` (`^sc-[0-9a-f]{12}$`), and `label` (`^[A-Za-z0-9._-]{1,48}$`) reject empty strings, `..`, `/`, spaces, and globs.
- **No env-var state/config redirection:** Production CLI entrypoints ignore `SAFE_CLEAN_STATE_DIR` and `SAFE_CLEAN_CONFIG_DIR` environment variables.
- **Single-use capability tokens & TTY gates:** `remove` and `clean` require either an atomic single-use capability token from `scratch.db` (`UPDATE ... RETURNING session_id`) or interactive `--human` TTY confirmation. `gc --apply` and `init-policy` require `--human` and an interactive TTY (`sys.stdin.isatty()`).
- **Symlink-safe, `dir_fd`-pinned deletion:** `safe_remove_scratch_dir` opens the scratch root, session directory, entry directory, and `.deleting` staging directory step-by-step with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`, acquires a non-blocking `flock(LOCK_EX | LOCK_NB)` on `.lease.lock`, checks open file descriptors via a single `lsof -nP -F pfn` snapshot (excluding its own PID) both before and after atomic `os.rename(..., src_dir_fd=..., dst_dir_fd=...)` (failing closed on `EXDEV`, rolling back on post-rename FD detection), and unlinks recursively relative to the already-open pinned `entry_fd` without ever calling `shutil.rmtree` or following symlinks.
- **Crash recovery:** If a process is killed after staging into `.deleting/<id>-<16hex>`, `safe-scratch gc` detects and safely sweeps orphaned `.deleting/<id>-<16hex>` entries once open-FD checks pass.
