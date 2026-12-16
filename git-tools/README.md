# Git Tools Plugin

Git workflow tools: dynamic SessionStart git instructions, history manipulation, commit review, and CONTRIBUTING.md generation.

## Skills (1)

| Skill | Description |
|-------|-------------|
| `/git-history` | Non-interactive git history manipulation (git-branchless) |

## Commands (2)

| Command | Description |
|---------|-------------|
| `/git-tools:review-commits` | AI-assisted commit review for PR readiness |
| `/git-tools:contributing` | Generate or update CONTRIBUTING.md |

## Git Hook Scripts

Defense-in-depth hook scripts for use with pre-commit framework and Git 2.54+ additive global hooks:
- `git-hooks/pre-commit.sh` — Sets success marker after all pre-commit hooks pass
- `git-hooks/prepare-commit-msg.sh` — Unbypassable safety validator (branch protection, conflict detection)
- `git-hooks/betterleaks-hook.sh` — Unbypassable (`prepare-commit-msg`) Betterleaks v1/v2 staged secret scanner with `--confidence medium` and auto-recompilation across `v1` → `v2` upgrades. On v2, pipes `git diff --cached --text` into `betterleaks stdin --git-diff --validate=false --analyze=false` and honors `.betterleaksignore` (SHA-256 value fingerprints only; `.gitleaksignore` is v1-only)
- `scripts/sync-betterleaks-overlay.py` — PEP-723 `uv run` compiler that merges curated LeakTK (`leaktk/patterns`) and Google OSV-SCALIBR Veles (`mongodb/kingfisher` `veles.yml`) rules — fetched from immutable commit-SHA-pinned URLs over HTTPS-only `curl` and verified against hardcoded SHA-256 digests — with `# notsecret` line filtering into `~/.config/betterleaks/{overlay-v2,betterleaks-unified}.toml`

### Global Betterleaks Hook Setup (Git 2.54+)

`scripts/git-instructions.sh` automatically installs and syncs the hook on every `SessionStart` when `betterleaks` is installed (emitting a warning and skipping `hook.betterleaks.*` wiring if `betterleaks` is missing):
- Atomically copies `git-hooks/betterleaks-hook.sh` → `~/.config/betterleaks/git-hook.sh` and `scripts/sync-betterleaks-overlay.py` → `~/.config/betterleaks/sync_overlay.py` whenever plugin files change (avoiding dangling symlinks across versioned plugin cache updates)
- Ensures `hook.betterleaks.event = prepare-commit-msg`, `hook.betterleaks.parallel = true`, and `hook.betterleaks.command = ~/.config/betterleaks/git-hook.sh` are set in `~/.gitconfig`
- Pre-compiles or refreshes `~/.config/betterleaks/betterleaks-unified.toml` in the background when missing or older than `sync_overlay.py` (upstream rule feed pins are tracked by Renovate in `renovate.json` under the monthly non-automerged `betterleaks-overlay-feeds` group, requiring SHA-256 digest audit before merge)

## Requirements

- **git-branchless**: `brew install git-branchless` — Required by `/git-history` skill and `/git-tools:review-commits` command. Without it, history manipulation and commit review are non-functional.
- **betterleaks**: `brew install betterleaks` — Required by `git-hooks/betterleaks-hook.sh` and `scripts/sync-betterleaks-overlay.py` for staged secret scanning and rule-overlay validation.
- **Git 2.54+**: `brew install git` — Required for additive global `hook.betterleaks.*` configuration.
- **pre-commit**: `uv tool install pre-commit` — Required by the defense-in-depth git hook scripts.
- **uv**: Required for pre-commit installation, hook management, and running `scripts/sync-betterleaks-overlay.py`.

## Installation

```bash
claude plugin install git-tools@personal-claude-marketplace
```

## OMP Compatibility

Also ships an `omp-extension.ts` bridge (`package.json` declares it via `omp.extensions`) so the SessionStart hook works under [OMP](https://omp.sh) too: it shells out to the same `scripts/git-instructions.sh`, unchanged, and injects its output into context. No mapping table needed — see `dev-guard/OMP-COMPAT.md` for the marketplace's full OMP compatibility reference.
