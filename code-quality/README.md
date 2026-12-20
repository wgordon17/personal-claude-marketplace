# Code Quality Plugin

Code quality agents, development utilities, and orchestration skills: architecture, security, QA, performance, test execution, code review, code simplification, plan adherence, LSP navigation, uv-python, incremental planning (with issue tracking and PR boundary markers), roadmap lifecycle management, session management, deep-research (with Bridged mode), business-panel, file-audit, bug-investigation, unfuck, swarm, quality-gate, pr-review, plan-review, map-reduce, speculative, reflect, fix, index-repo, summarize, and test-plan.

**Prerequisite for `/swarm` and `/unfuck`:** these skills spawn multiple named teammates that
communicate via `SendMessage`, which requires `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` to be set
in the environment or `settings.json`.

## Agents (8)

| Agent | Purpose | Model |
|-------|---------|-------|
| `code-quality:architect` | System architecture design and evaluation | Opus |
| `code-quality:security` | Application security review (OWASP) | Sonnet |
| `code-quality:qa` | Code quality, test strategy, tech debt | Sonnet |
| `code-quality:performance` | Performance profiling and optimization | Sonnet |
| `code-quality:test-runner` | Efficient test execution specialist | Haiku |
| `code-quality:code-reviewer` | Plan alignment, code quality, convention compliance, doc accuracy | Sonnet |
| `code-quality:code-simplifier` | Dead code removal, unnecessary abstraction cleanup, clarity improvement | Sonnet |
| `code-quality:plan-adherence` | Plan file verification, task completion tracking, file structure reconciliation | Opus |

## Skills (21)

| Skill | Description | Type |
|-------|-------------|------|
| `/deep-research` | Multi-hop research (40+ sources) with Bridged mode for internal+external analysis | Manual |
| `/business-panel` | Multi-stakeholder business analysis | Manual |
| `/file-audit` | Deep code quality audit system | Manual |
| `/bug-investigation` | Interactive bug hunting with background agents | PROACTIVE |
| `/unfuck` | Comprehensive one-shot repo cleanup | Manual |
| `/swarm` | Full agent team implementation | Manual |
| `/quality-gate` | Multi-pass review with adversarial lenses, fresh-context subagents, and blocking gates | PROACTIVE |
| `/pr-review` | Multi-agent PR review with finding verification | Manual |
| `/plan-review` | Multi-agent plan review with independent fresh-context reviewers | Manual |
| `/map-reduce` | Parallelized workload processing with chunking, mapper agents, and reducer synthesis | Manual |
| `/speculative` | Competing implementations in isolated worktrees with judge selection | Manual |
| `/incremental-planning` | Planning workflow with per-task review, assumption surfacing, and incremental PR boundary markers | Manual |
| `/roadmap` | Stateful multi-plan phase sequencing with roadmap lifecycle management: detect existing roadmaps, update, cleanup completed work, status/drift report, or fresh creation | Manual |
| `/lsp-navigation` | Semantic code navigation via LSP | PROACTIVE |
| `/uv-python` | Python tooling enforcement (uv over pip) | PROACTIVE |
| `/test-runner` | Efficient test execution patterns | Manual |
| `/fix` | Comprehensive finding fixer with spike execution for plan-review Research Gaps | Manual |
| `/reflect` | Mid-task self-reflection checkpoint via Serena metacognitive tools | Manual |
| `/index-repo` | Repository indexing for token-efficient codebase orientation | Manual |
| `/summarize` | Distills project-memory artifacts and PRs into human-readable summaries; optionally audits and archives | Manual |
| `/test-plan` | User-guided test plan generation with personas, Given/When/Then scenarios, manual UAT steps, and optional BDD .feature files | Manual |

## Commands (6)

| Command | Description |
|---------|-------------|
| `/code-quality:session-start` | Load project context or initialize new project |
| `/code-quality:session-end` | Sync project memory before ending |
| `/code-quality:review-project` | Comprehensive TODO validation |
| `/code-quality:lsp-status` | Check LSP server status |
| `/code-quality:rules-review` | Review, approve, edit, or retire learned review rules |
| `/code-quality:rules-stats` | Show effectiveness counters, overdue reviews, and retirement suggestions for learned review rules |

## Hooks (1)

| Hook | Event | Script | Purpose |
|------|-------|--------|---------|
| Prompt capture | `UserPromptSubmit` | `hooks/capture-prompt.py` | Best-effort, stdlib-only live prompt capture (`timeout: 5s`, silent exit `0`); redacts via `review_rules.redact` (fail-closed), writes to `review.db` or `spool.jsonl` (`0600`). Set `REVIEW_RULES_CAPTURE=0` to opt out. |

## `review-rules` CLI

The isolated Python package in `code-quality/review-rules/` provides the `review-rules` CLI for managing the local private store, selecting/recording learned review rules from the pinned `origin/main` commit of the private rules repository, and managing the rule lifecycle:

```bash
UV_PROJECT_ENVIRONMENT="${REVIEW_RULES_VENV:-$HOME/.cache/review-rules/venv}" \
  uv run --frozen --project code-quality/review-rules review-rules <command>
```

| Subcommand | Purpose |
|------------|---------|
| `init` | Create the `0700` store directory (`~/.local/share/review-rules/`), `0600` SQLite DB (`review.db`) and `config.toml`, and print permission guidance |
| `doctor` | Prune scratch dirs older than 1 day (without following symlinks), verify `0700`/`0600` modes via `lstat`, check `schema_version`, and report optional checks (`REVIEW_RULES_REPO`, `anthropic.key`, `gh auth status`, `spool.jsonl`) |
| `scratch` | Create and print a `0700` per-run scratch directory under `~/.local/share/review-rules/scratch/<uuid>/` |
| `lint` | Validate learned rule YAML files from pinned `refs/remotes/origin/main^{commit}` (`--no-fetch` skips `git fetch`), or locally via `--worktree` / `--dir PATH` |
| `select` | Select and rank active learned rules for `--skill`, `--files-from`, and `--reviewer`, record the run and loaded rules in `review.db`, and emit per-reviewer `~~~learned-rules` checklist blocks and `{rules_banner}` |
| `record` | Record verified findings from `--findings-file`, verify/redact source anchors, compute deterministic `finding_key`s, and mark findings suppressed by prior dismissals |
| `outcome` | Record finding outcomes (`accepted`, `dismissed`, `fixed`) via `--outcomes-file` or single-item flags (forcing `weak` strength on `fix` and `dev-guard` carry-overs) and update `suppressions` |
| `reconcile` | Infer weak `fixed` (`source=anchor-diff`) outcomes for earlier PR findings whose anchor line disappeared at the current `head_sha` |
| `merge-check` | Query merged PRs via `gh` and upgrade weak `source=fix` outcomes to strong `accepted` (`source=merge`) once the flagged anchor is absent on the merge commit |
| `finalize` | Mark a run `finalized` in `review.db` and safely remove its `0700` scratch directory |
| `stats` | Display per-rule effectiveness counters (`loaded`, `fired`, `verified`, `false_positive`, `accepted`, `dismissed`, `last_fired`) and operational warnings (`open_runs`, `never_fired`, `overdue_review`, `invalid_citations_30d`) |
| `show` | Inspect a rule's fields and current on-disk SHA-256 (`--no-fetch` optional) |
| `recent-auto` | List active rules auto-activated since the last manual lifecycle commit |
| `candidates` | List `candidate` rules enriched with DB evidence counts and `[EXCERPT-DATA]`-sanitized excerpts |
| `approve` | Approve a `candidate` rule to `active` (`--expect-sha256`, optional `--edits-file`), commit, and push |
| `edit` | Edit an `active` rule (or refresh `review_by` with `{}`) via `--edits-file`, commit, and push |
| `reject` | Reject a `candidate` rule to `retired` with `--reason` / `--reason-file`, commit, and push |
| `retire` | Retire an `active` rule with `--reason` / `--reason-file`, commit, and push |
| `graduate` | Graduate active `trial` rules with at least one strong acceptance to `trial: false` (`--dry-run` supported) |
| `suggestions` | Flag active rules with high dismissal/false-positive rates, unused loads, or overdue `review_by` dates |
| `auto-activate` | Evaluate `candidate` rules against local DB evidence when `auto_activate = true` in `config.toml` (`--dry-run` supported) |
| `seed list` | Walk a root directory (`os.walk(..., followlinks=False)` up to `--max-depth`), parse `LESSONS.md` entries, and emit redacted `seed-<16hex>` inventory |
| `seed manual` | Compute a redacted `seed-<16hex>` entry for a specific `--source` and `--line` (`--text` avoids requiring gitignored files on disk) |
| `seed commit` | Validate candidate rules from `--from-file` (plus optional `--message-file`), reject local paths/secrets/existing IDs, and commit/push via `lifecycle.commit_rule_changes` (`--dry-run` supported) |
| `ingest <source>` | Ingest typed feedback and decisions from local agent history (`claude-code`, `t3`, `claude-mem`, `omp`, `cursor`, `decisions`, `spool`, or `all`), supporting `--root PATH` (repeatable) and `--since YYYY-MM-DD` |

**Learned-rules skill integrations (`/pr-review`, `/plan-review`, `/quality-gate`, `/fix`):**

- **Banner & graceful degradation:** Runs `select` into a `0700` scratch directory and prints `{rules_banner}` (`rules: <sha>, N loaded, run <run_id>` or `rules: unavailable (...)`), falling back without blocking the review if `review-rules` or `REVIEW_RULES_REPO` is unavailable.
- **Merge-base project rules (`/pr-review`):** Reads `CLAUDE.md` and `CONTRIBUTING.md` exclusively from `{merge_base}` via `git cat-file -p` rather than from the untrusted PR head worktree.
- **Suppression & `▸fk:` suffix (`/pr-review`, `/plan-review`, `/quality-gate`):** Records findings before filtering (`record`), drops `suppressed: true` findings prior to fixing or `AskUserQuestion`, appends ` ▸fk:{finding_key}` to `/pr-review` and `/plan-review` finding lines, records `AskUserQuestion` answers (`outcome`), reconciles disappeared anchors (`reconcile` in `/pr-review`), and removes the scratch dir (`finalize`). `/quality-gate` passes `--worktree-anchors` during Layer 1.5 and records weak `source=fix` outcomes for fixed items.
- **Downstream fix tracking (`/fix`):** Parses ` ▸fk:{finding_key}` and `source_run_id` from upstream `/pr-review` or `/plan-review` output, runs `select --skill fix --reviewer investigator` for Standard investigators (never Spike), records weak `source=fix` outcomes for fixed items with a `finding_key`, and runs `finalize`.
- **`.txt` scratch payloads:** Changed-file lists, findings, outcomes, edits, and reasons are written with `.txt` extensions via `Write` (rather than `.json`/`.yaml` or shell interpolation) so `dev-guard`'s comment-narration guard does not block JSON payloads containing `#` or `https://`.
- **Configuration & opt-out:** Set `REVIEW_RULES_CAPTURE=0` in the environment to disable live `UserPromptSubmit` prompt capture (`hooks/capture-prompt.py`). Configure `archive_roots = [...]` in `~/.local/share/review-rules/config.toml` to include local archive directories for `ingest claude-code`, `ingest omp`, `ingest claude-mem`, and `ingest cursor`.
- **Known `finding_key` determinism limits:** `finding_key` is a 32-hex SHA-256 prefix over normalized `(repo, path, cls, anchor_part, occurrence)` where `cls` is the cited rule ID (or `reviewer:category`) and `anchor_part` is the verified source line (falling back to `desc_sha256` when `line` is `null` or unavailable). Editing the anchored line, changing the cited rule or verifier category, or rewording a description under the fallback path produces a new `finding_key`.

**Store security & permissions:**

- Store directory `~/.local/share/review-rules/` and `scratch/` are enforced at mode `0700`; `review.db` (`-wal`/`-shm`), `config.toml`, `spool.jsonl`, and `anthropic.key` are enforced at mode `0600` via `os.lstat` / `O_NOFOLLOW`.
- Keep the virtualenv outside the plugin cache via `REVIEW_RULES_VENV` (defaults to `~/.cache/review-rules/venv`) so `uv` does not pre-create `~/.local/share/review-rules` with `0755` permissions.
- `review-rules init` prints an optional allow rule for `~/.claude/settings.json` `permissions.allow`:
  - `Edit(~/.local/share/review-rules/scratch/**)` — governs `Edit`, `Write`, `NotebookEdit`, and `MultiEdit`.
  - **Do not use `Write(~/.local/share/review-rules/scratch/**)`** — `Write(path)` is a no-op that triggers a startup warning in Claude Code v2.1.210+.
  - If `permissions.blockWritesOutsideWorkingDirectories: true` is enabled (Claude Code v2.1.314+), also add `~/.local/share/review-rules/scratch` to `permissions.additionalDirectories`.

## Requirements

- **At least one LSP plugin** — Required for `/lsp-navigation` (pyright-uvx, vtsls-npx, gopls-go, etc.).
- **`uv` and `gh` CLI** — Required for running `review-rules` (`uv run --frozen`) and GitHub PR/auth/merge checks (`gh` in `review-rules doctor` and `review-rules merge-check`, as well as `/pr-review`).
- **Context7 MCP** — Required for `/file-audit` library validation (deprecated APIs, wrong signatures).
- **Serena MCP** — Optional. Enhances `/incremental-planning` Phase 1 and `/deep-research` Bridged mode with `get_symbols_overview`.
- **Sequential-Thinking MCP** — Optional. Used in `/incremental-planning` and `/roadmap` for scope boundary reasoning.
- **claude-mem MCP** — Optional. Searches past work and decisions in `/incremental-planning` Phase 1 and `/deep-research` Bridged mode.
- **Serena reflection tools** — Optional. Enables `/reflect` skill's metacognitive checkpoints (`think_about_task_adherence`, etc.). Enable via `included_optional_tools` in `~/.serena/serena_config.yml`.
- **`ripwire` CLI** — Optional (CLI-only, `PATH`-detected, no MCP server or hooks). Accelerates `/index-repo`, `/swarm`, `/unfuck`, `/quality-gate`, `/pr-review`, `/file-audit`, and `/bug-investigation` with clean fallback when absent. It must resolve via `command -v ripwire` in a **non-interactive** shell, as Claude Code's Bash tool uses one; otherwise it is silently skipped. `mise use -g github:redhat-et/ripwire` installs it, but mise shims and `mise activate` hooks may not be visible to Claude Code's Bash tool because shell profiles can strip the shims directory and activate hooks run only at an interactive prompt. Place the installed binary (or a link to it) in a directory already on the non-interactive `PATH`, such as `~/.local/bin`, and verify with `command -v ripwire` from Claude Code itself.

## Installation

```bash
claude plugin install code-quality@personal-claude-marketplace
```
