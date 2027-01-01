# CLAUDE.md

## Development Commands

```bash
make all                     # Lint + test + typecheck (CI runs this)
make format                  # Auto-fix: uv run ruff format . && uv run ruff check --fix . + make format-standup
make test                    # uv run pytest + make test-review-rules + make test-standup
make lint-review-rules       # uv lock --check + ruff check/format for code-quality/review-rules
make lint-standup            # uv lock --check + ruff check/format for standup
make typecheck-review-rules  # Pyright typecheck for code-quality/review-rules
make typecheck-standup       # Pyright typecheck for standup
make test-review-rules       # Run isolated uv project tests in code-quality/review-rules/tests/
make codex-skills            # Rebuild codex/ (Codex copy of the skills); never edit codex/ by hand
make test-standup            # Run standup plugin tests (cd standup && uv run --group dev pytest)
```

Python 3.13+. Ruff line-length 100, select `E,W,F,I,UP,B,SIM`. Tests live in per-plugin `tests/` directories (see `pyproject.toml` `testpaths`): `dev-guard/tests/`, `chai-bot/tests/`, `feature-delivery/tests/`, `tech-radar/tests/`, and `safe-clean/tests/`, plus `code-quality/review-rules/tests/` (`make test-review-rules`) and `standup/tests/` (`make test-standup`) in their isolated `uv` projects (both wired into `make test` and `make all`).

## Critical Rules

- **Never edit `~/.claude/plugins/` or `~/.claude/plugins/cache/`** — those directories contain installed/cached versions. Always edit this source repository. Changes in `~/.claude/plugins/` will be lost on update and are never committed.
- **Always bump plugin versions and synchronize descriptions across all three manifest files** when modifying a plugin's runtime files (nested `**/tests/` directories inside plugins and non-runtime root docs `README.md`, `OMP-COMPAT.md`, and `UPSTREAM.md` are exempt):
  - `<plugin>/.claude-plugin/plugin.json` (Claude Code manifest)
  - `<plugin>/plugin.json` (Agent Plugins v1 manifest — `uvx skillsaw@0.23.0 fix --no-plugins` via the `plugin-manifest-sync` custom rule in `.skillsaw.yaml`, or `uv run --no-project python -I .github/scripts/skillsaw_custom_rules.py --fix`, auto-syncs `version` and `description` across all three manifest files and auto-bumps patch versions on modified plugins; `skillsaw port --to agent-plugin .` only generates missing root manifests on initial creation)
  - `.claude-plugin/marketplace.json` (the plugin's entry, NOT `metadata.version`)
- The marketplace `metadata.version` is **informational only** — it does not control update detection. Bump it only for structural marketplace changes (adding/removing plugins, schema changes), not for individual plugin version bumps.

## Change Workflow

**CLAUDE.md-only changes** do not need a PR. Edit in place and leave uncommitted.

**All other changes** follow this workflow:

1. **Develop and test locally** — Run `make all` before committing.
2. **Branch, commit, push, PR** — Branch from `origin/main`. Conventional commits. Show the PR link to the user.
3. **Wait for CI** — `gh pr checks <number> --watch`. Do not merge on red. Four CI workflows run on every PR to `main`, with no path filters because their jobs are meant to be required checks: `ci.yml` (`make all`), `plugin-lint.yml` (`uvx skillsaw@0.23.0 lint --strict --no-plugins`, `ATLAS.md` staleness, ShellCheck, actionlint, link check, plus the advisory Skill Eval Coverage Check), `secrets-scan.yml` (Gitleaks, also on `push` to `main`), and `codex-skills.yml` (`codex/` is up to date, also on `push` to `main`).
4. **Wait for user to merge** — Do NOT merge automatically. Tell the user the PR is ready for review and wait for them to confirm the merge. Only proceed to step 5 after the user says it's merged.
5. **Update local plugin** — After merge, run these commands (do not hand them to the user).
   Claude Code blocks nested `claude` CLI invocations (since v2.1.39). Prefix with `CLAUDECODE=""` to bypass:
   ```bash
   git switch main && git pull origin main
   CLAUDECODE="" claude plugin marketplace update personal-claude-marketplace
   CLAUDECODE="" claude plugin update <plugin-name>@personal-claude-marketplace
   ```
6. **Reload and E2E verify** — Tell user to run `/reload-plugins` to pick up the updated plugin without restarting. E2E verification happens after reload.

## Repository Structure

Personal Claude Code plugin marketplace with 17 plugins. Master registry: `.claude-plugin/marketplace.json`.

- **LSP plugins (5):** `pyright-uvx`, `vtsls-npx`, `gopls-go`, `vscode-html-css-npx`, `rust-analyzer-rustup`
- **dev-guard/** — Tool selection guard, commit validation, subagent completion verification
- **code-quality/** — Agents (8: architect, security, QA, performance, test-runner, code-reviewer, code-simplifier, plan-adherence), skills (21), commands (7), 1 `UserPromptSubmit` hook (`capture-prompt.py`), `review-rules` CLI, and orchestration
- **git-tools/** — Git history, hooks, commit review, contributing guide; SessionStart git instructions
- **github-mcp/** — GitHub MCP server (HTTP, api.githubcopilot.com); full toolsets for PRs, issues, actions, code security
- **jira/** — Jira integration via Atlassian Rovo MCP server; OSAC defaults (project=OSAC); skill (`/jira:jira`) and spawnable agent (`jira:jira-agent`)
- **drawio/** — Vendored draw.io diagram generation skill from jgraph/drawio-mcp (Apache 2.0); weekly upstream sync via GHA
- **fetchaller-mcp/** — Pinned MCP fetch/search server for domains that block Claude Code's built-in WebFetch/WebSearch (Reddit and 15 other sites); commit-SHA pinned, never tracks main
- **chai-bot/** — Advisory SessionStart nudge (OSAC-repo-gated) + unrestricted `/chai-bot` command for offloading OSAC research/actions or general second-opinion questions to the Red Hat-internal Chai Bot MCP server; VPN-dependent
- **standup/** — Config-driven daily standup digest across git, PRs, Jira, Slack, Google Workspace, project memory, and coding transcripts; `/standup` and `/standup-preview` commands, `/standup-onboard` skill, 4 agents (`standup-draft`, `standup-pr-review`, `standup-priorities`, `standup-signals`), and `standup-tool` CLI
- **feature-delivery/** — Jira feature delivery across T3 Code threads (`/feature-delivery:feature-delivery`): orchestrator, single-cycle worker threads, tracker thread, e2e thread; `featctl` CLI in `feature-delivery/scripts/` owns state, events, gates and the tracker table; tests in `feature-delivery/tests/`
- **tech-radar/** — Scheduled personal tech radar (new features you could use, compromises, lifecycle risks, superior replacements, and relevant horizon tools across your machine, projects, and AI harness); PEP 723 CLI + `tech_radar` package, `/tech-radar:radar` skill, and hourly LLM-free launchd compromise check
- **safe-clean/** — Fail-closed session-owned scratch CLI (`safe-scratch`), user-local policy schema (`policy.json`), version-resilient `~/.local/bin/` launchers, and symlink-safe `dir_fd` deletion; stdlib-only scripts in `safe-clean/scripts/` and `/safe-clean:safe-clean` skill; tests in `safe-clean/tests/`

Each plugin ships dual manifests: `.claude-plugin/plugin.json` (Claude Code) and root `plugin.json` (Agent Plugins v1), registered in `.claude-plugin/marketplace.json` and `.agents/plugins/marketplace.json`. Hooks register in `hooks/hooks.json`. Skills live in `skills/*/SKILL.md`.

**Agent spawn convention:** spawn plugin agents with their full name, `subagent_type="plugin:agent-name"`. List the skills and commands that spawn an agent in its frontmatter as `spawned-by: [skill, /command]`, including any that do so in prose. The ATLAS health report flags mismatches, but it cannot tell a prose spawn from a mention: one that `spawned-by` leaves out shows only under "Named in".

## ATLAS.md

`ATLAS.md` is a generated inventory of every plugin, with a spawn graph, reference users and a health report. Never edit it by hand.

- **Regenerate:** `uv run .claude/commands/generate-atlas.py` (reads tracked files only, so `git add` new files first). The pre-commit hook does this too, and CI fails when the page is out of date. Version numbers alone may lag, because Renovate bumps them without regenerating: CI accepts that, and the hook leaves it for the next real change.
- **Workflow guide:** `docs/WORKFLOW.md` is written by hand and included at the top. Use no relative links in it.
- **Semantic check:** the pre-push hook asks Claude on Vertex AI whether changed skills and agents contradict their descriptions and whether changed references repeat a neighbour. It needs `ANTHROPIC_VERTEX_PROJECT_ID` and is skipped without it. Only a critical finding with real quotes, from texts the model saw uncut, blocks a push; `SKIP=atlas-health git push` overrides it. `--all` checks everything, `--dry-run` lists the calls.
- **Hooks:** `make prek-install` installs both.

## Codex skills

`codex/` is a generated copy of the code-quality and git-tools skills for Codex. The plugins stay the only source.

- **Never edit `codex/`.** Run `make codex-skills` and commit the result. The pre-commit hook does this too, and CI fails on any difference.
- **Converter:** `.github/scripts/codex_skills.py` converts every skill, command and agent with general rules. Fix a rule before you write an override for one skill.
- **Settings:** `.github/codex/skills.toml` has the `ready` list, the left-out skills and the overrides. `runtime.md` next to it is the guide that every converted skill makes Codex read first.
- **Publishing:** add a skill to `ready` only after it passed a test in a real Codex. A server installs `codex/` from `main` automatically, so a broken copy reaches it. Render untested skills with `uv run --no-project python .github/scripts/codex_skills.py --candidates --out <empty folder>`.
- **Override needs a look:** when CI says that a section changed, check that its replacement in `.github/codex/overrides/` still fits, then update `sha256`.
- **New Claude syntax** fails the check until the converter knows it, also for skills that aren't published: frontmatter keys, tools in `allowed-tools` or `tools`, agent types, and arguments of `Agent` and `SendMessage` calls. In running text only the tool names in `LEFTOVER_RE` are found, so list a new tool in the frontmatter too.

## CI

GitHub Actions on PRs to main. Four workflows: `ci.yml` (Python checks via `make all`, `uv sync --group dev`), `plugin-lint.yml` (plugin structure via `uvx skillsaw@0.23.0 lint --strict --no-plugins` configured in `.skillsaw.yaml`, the `ATLAS.md` staleness check, plus `actionlint` for workflow YAML validation), `secrets-scan.yml` (unfiltered Gitleaks secret scanning across git history on `pull_request` and `push` to `main`), and `codex-skills.yml` (`codex/` is up to date, also on `push` to `main`, because two PRs that are fine alone can leave it stale together).
