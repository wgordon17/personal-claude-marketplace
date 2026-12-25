# Code Quality Plugin

Code quality agents, development utilities, and orchestration skills: architecture, security, QA, performance, test execution, code review, code simplification, plan adherence, LSP navigation, uv-python, incremental planning (with issue tracking and PR boundary markers), roadmap lifecycle management, session management, deep-research (with Bridged mode), business-panel (multi-agent deliberation), file-audit, bug-investigation, unfuck, swarm, quality-gate, pr-review, plan-review, map-reduce, speculative, reflect, fix, index-repo, summarize, and test-plan.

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
| `/business-panel` | Multi-stakeholder business analysis with multi-agent deliberation | Manual |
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

## Commands (7)

| Command | Description |
|---------|-------------|
| `/code-quality:session-start` | Load project context or initialize new project |
| `/code-quality:session-end` | Sync project memory before ending |
| `/code-quality:review-project` | Comprehensive TODO validation |
| `/code-quality:lsp-status` | Check LSP server status |
| `/code-quality:rules-review` | Review, approve, edit, or retire learned review rules |
| `/code-quality:rules-stats` | Show effectiveness counters, overdue reviews, and retirement suggestions for learned review rules |
| `/code-quality:rules-refresh` | Ingest feedback, run `merge-check`, collect classification batches, and propose candidate rules (suggested weekly) |

## Hooks (1)

| Hook | Event | Script | Purpose |
|------|-------|--------|---------|
| Prompt capture | `UserPromptSubmit` | `hooks/capture-prompt.py` | Best-effort, stdlib-only live prompt capture (`timeout: 5s`, silent exit `0`); redacts via `review_rules.redact` (fail-closed), writes to `review.db` or `spool.jsonl` (`0600`). Set `REVIEW_RULES_CAPTURE=0` to opt out. |

## Learned Review Rules

The `code-quality` plugin includes an isolated Python package (`code-quality/review-rules/`) providing the `review-rules` CLI, a `UserPromptSubmit` prompt capture hook, GitHub and local history ingest, two-stage batch classification, and lifecycle commands for learning reusable review rules from past feedback.

### What Is Captured & Redaction

- **Ingest sources (`review-rules ingest <source>`):**
  - `claude-code` — local Claude Code transcripts
  - `t3` — local T3 Code thread history
  - `claude-mem` — local claude-mem observations
  - `omp` — local OMP transcripts
  - `cursor` — local Cursor history
  - `decisions` — `dev-guard` `review-decisions.json` files (includes redacted finding context fields such as description snippet, file, and category; git-tracked `review-decisions.json` files are excluded via `git ls-files --error-unmatch`; re-decisions clear prior `event_labels` rows and remove the event from in-flight batches so updated events are re-labeled on the next Stage A batch)
  - `github` — read-only GitHub PR review threads and conversation comments via `gh` CLI (search + targeted GraphQL pagination, linear-time HTML/CodeRabbit comment cleaning, redacted `diffHunk` anchor extraction, and merged-file verification; supports mutually exclusive `--org ORG` or `--repo OWNER/REPO`, plus `--since YYYY-MM-DD`; advances `github_watermark:<org>` monotonically via `max(prev, run_started_date)` only on unfiltered org runs with zero search errors, no search truncation (`>= 1000` results), zero skipped PRs, and zero anchor-fetch errors; exits `1` when no search succeeds for the requested `--repo` targets; re-ingest preserves a previously verified boolean `anchor_gone_at_merge` on transient anchor-fetch errors while the merge commit, path, and anchor are unchanged; re-ingest refreshes `thread_state` and, when the redacted text of a comment was edited (`text_sha256` differs), stores the new text, discards its existing and in-flight labels so it is labelled again, and removes it from in-flight synthesis batches; rules that cite the old text keep their wording and status, but the comment stops counting as their evidence and its new lesson can support another rule (the cited version of the text is tracked in the local `review.db`, so for a rule written on another machine the first version stored locally counts as the cited one); an edit that leaves no usable text or is dropped by redaction blanks the stored text; events merged with another source keep that source's text)
  - `spool` — live prompts buffered in `spool.jsonl` when the DB was busy or unavailable
  - `all` — runs every adapter in sequence (running `github` before `spool`)
- **Live prompt capture hook (`hooks/capture-prompt.py`):** Registered on `UserPromptSubmit`, stdlib-only, silent exit `0`, fail-closed redaction before writing to `review.db` (or `spool.jsonl` at mode `0600`). Set `REVIEW_RULES_CAPTURE=0` to opt out.
- **Redaction guarantees & limits (`review_rules.redact`):** Applies a pre-slice cap (69,632 chars; max output 65,536 chars), strips secrets/PEM blocks/PII patterns, scrubs known values of 16+ chars from environment and settings, truncates large unfenced paste blocks (keeping the first 20 lines when >= 2,048 chars and >= 5 lines), and drops high-entropy tokens (>= 32 chars, or >= 20-char URL segments, above entropy threshold 4.3). Heuristic redaction cannot guarantee catching novel custom secret formats, secrets shorter than 16 chars, or obfuscated/encoded credentials; review candidate rules before approving.

### Where Data Lives & Store Permissions

- **Store directory:** `~/.local/share/review-rules/` (mode `0700`) and per-run scratch dirs under `~/.local/share/review-rules/scratch/` (mode `0700`, pruned after 1 day by `doctor`).
- **Private files (mode `0600`, checked via `os.lstat` / `O_NOFOLLOW`):** `review.db` (plus `-wal` / `-shm`), `config.toml`, `spool.jsonl`, `classify.lock`, and `anthropic.key` (`0600` or `0400`).
- **Rules repository (`REVIEW_RULES_REPO`):** Separate private git checkout holding YAML rule files; runtime selection reads pinned `refs/remotes/origin/main^{commit}` only.
- **Virtualenv (`REVIEW_RULES_VENV`):** Defaults to `~/.cache/review-rules/venv` and is passed as `UV_PROJECT_ENVIRONMENT` by skill/command `uv run --frozen --project` invocations so `uv` neither writes `.venv` into `~/.claude/plugins/cache/` nor pre-creates `~/.local/share/review-rules` with `0755` permissions.
- **Archive roots (`archive_roots`):** Optional list of additional local archive directories in `config.toml` scanned by transcript ingest adapters (no personal machine backup paths are hardcoded).
- **One-time scratch allow rule (`review-rules init`):** `init` prints an optional allow rule for `~/.claude/settings.json` `permissions.allow`:
  - `Edit(~/.local/share/review-rules/scratch/**)` — governs `Edit`, `Write`, `NotebookEdit`, and `MultiEdit`.
  - **Warning:** do **not** use `Write(~/.local/share/review-rules/scratch/**)` — `Write(path)` is a no-op that triggers a startup warning in Claude Code (v2.1.210+).
  - If `permissions.blockWritesOutsideWorkingDirectories: true` is enabled (Claude Code v2.1.314+), also add `~/.local/share/review-rules/scratch` to user or managed `permissions.additionalDirectories`.

### Rule Lifecycle & Outcome Strength

- **Lifecycle:** `candidate → active (trial) → active → retired`. Newly seeded or synthesized rules start as `candidate` with `review_by` set to 90 days from creation for periodic review.
- **Approval-only default:** `auto_activate` defaults to `false`. Candidates are promoted manually via `/code-quality:rules-review` (or `review-rules approve`). To enable automatic promotion when local DB evidence thresholds are met, set `auto_activate = true` in `~/.local/share/review-rules/config.toml` and run `review-rules auto-activate`.
- **Outcome strength & merge rule:**
  - `review-rules merge-check` queries merged PRs via `gh` and upgrades weak `source=fix` outcomes to strong `accepted` (`source=merge`) once the flagged anchor line is absent on the merge commit.
  - Chat feedback (`author_class = owner`) counts as strong evidence when labeled `correction`.
  - Human PR review comments (`author_class = owner` or `member`) count as strong when resolved or confirmed addressed by a human (`resolved_by_class == "human"` or `addressed_by_class == "human"`).
  - CodeRabbit findings (`author_class = coderabbit`) count as strong **only** when human-resolved or human-addressed **and** `merged = true` **and** `anchor_gone_at_merge = true`.
  - Generic bot findings (`author_class = bot`) count for nothing.

### Skill Integrations (`/pr-review`, `/plan-review`, `/quality-gate`, `/fix`)

- **Banner & graceful degradation:** Runs `select` into a `0700` scratch directory and prints `{rules_banner}` (`rules: <sha>, <n> loaded, run <run_id>` or `rules: unavailable (...)`), falling back without blocking the review if `review-rules` or `REVIEW_RULES_REPO` is unavailable. Review skills read learned rules from `REVIEW_RULES_REPO` rather than `LESSONS.md`; `LESSONS.md` is only read by `review-rules seed list` for one-time candidate seeding.
- **Merge-base project rules (`/pr-review`):** Reads `CLAUDE.md` and `CONTRIBUTING.md` exclusively from `{merge_base}` via `git cat-file -p` rather than from the untrusted PR head worktree.
- **Suppression & `▸fk:` suffix (`/pr-review`, `/plan-review`, `/quality-gate`):** Records findings before filtering (`record`), drops `suppressed: true` findings prior to fixing or `AskUserQuestion`, appends ` ▸fk:{finding_key}` to `/pr-review` and `/plan-review` finding lines, records `AskUserQuestion` answers (`outcome`), reconciles disappeared anchors (`reconcile` in `/pr-review`), and removes the scratch dir (`finalize`). `/quality-gate` passes `--worktree-anchors` during Layer 1.5 and records weak `source=fix` outcomes for fixed items.
- **Downstream fix tracking (`/fix`):** Parses ` ▸fk:{finding_key}` and `source_run_id` from upstream `/pr-review` or `/plan-review` output, runs `select --skill fix --reviewer investigator` for Standard investigators (never Spike), records weak `source=fix` outcomes for fixed items with a `finding_key`, and runs `finalize`.
- **`.txt` scratch payloads:** Changed-file lists, findings, outcomes, edits, and reasons are written with `.txt` extensions via `Write` (rather than `.json`/`.yaml` or shell interpolation) so `dev-guard`'s comment-narration guard does not block JSON payloads containing `#` or `https://`.
- **Known `finding_key` determinism limits:** `finding_key` is a 32-hex SHA-256 prefix over normalized `(repo, path, cls, anchor_part, occurrence)` where `cls` is the cited rule ID (or `reviewer:category`) and `anchor_part` is the verified source line (falling back to `desc_sha256` when `line` is `null` or unavailable). Editing the anchored line, changing the cited rule or verifier category, or rewording a description under the fallback path produces a new `finding_key`.

### Two-Stage Batch Classifier & Key File

- **Model & API:** Uses `claude-sonnet-5-5` via Anthropic Message Batches with GA Structured Outputs (`output_config.format` JSON Schema). Stage A (`classify label`) labels unlabelled countable events as `correction`, `preference`, or `noise`; Stage B (`classify synthesize`) clusters 180-day uncited lessons and proposes validated `candidate` rules (`refuse_existing=True`).
- **Safety, budget & retention:** Supports `--dry-run` (prints token and USD cost estimates without calling the API), `--yes`, and `--max-cost USD` (checked against `max_cost_usd`). Holds the private lockfile `~/.local/share/review-rules/classify.lock` (`0600`, 30s timeout) to serialize `prepare`/`submit`/`collect` and prevent duplicate billing, uses nonce-fenced prompts for untrusted text, and enforces the 29-day Message Batches retention window anchored to `batch.created_at`.
- **Anthropic key file:** Write your API key once to `~/.local/share/review-rules/anthropic.key` (mode `0600` or `0400`, verified via `os.lstat` / `O_NOFOLLOW`; override path with `REVIEW_RULES_ANTHROPIC_KEY_FILE`). Never set `ANTHROPIC_API_KEY` in the shell environment — doing so switches Claude Code itself to API billing.

### Slash Commands

- `/code-quality:rules-review` — interactively review, approve, edit, reject, or retire learned rules.
- `/code-quality:rules-stats` — display effectiveness counters, overdue `review_by` dates, and retirement suggestions.
- `/code-quality:rules-refresh` — run the resumable ingest → `merge-check` → collect → classify loop with explicit cost confirmation before submitting Stage A or Stage B batches (suggested weekly).

### Configuration Keys (`~/.local/share/review-rules/config.toml`)

| Key | Default | Purpose |
|-----|---------|---------|
| `auto_activate` | `false` | Allow `auto-activate` to promote qualifying candidates without manual approval |
| `max_rules_per_reviewer` | `15` | Maximum active learned rules injected per reviewer |
| `suppression_days` | `90` | Duration (days) to suppress findings matching a prior dismissal |
| `github_orgs` | `["osac-project"]` | Default GitHub orgs scanned by `review-rules ingest github` |
| `archive_roots` | `[]` | Additional local archive directories searched by transcript ingest adapters |
| `max_candidates_per_run` | `50` | Maximum synthesized candidate rules committed per Stage B batch |
| `price_in_per_mtok` | `null` | Input token price (USD per million tokens) required for classifier cost estimates |
| `price_out_per_mtok` | `null` | Output token price (USD per million tokens) required for classifier cost estimates |
| `max_cost_usd` | `null` | Maximum estimated USD spend allowed per classifier submission |

### Environment Variables

| Variable | Purpose |
|----------|---------|
| `REVIEW_RULES_DB` | Override path to `review.db` (default `~/.local/share/review-rules/review.db`) |
| `REVIEW_RULES_SPOOL` | Override path to `spool.jsonl` (default `~/.local/share/review-rules/spool.jsonl`) |
| `REVIEW_RULES_REPO` | Override path to the private rules git repository checkout |
| `REVIEW_RULES_CONFIG` | Override path to `config.toml` (default `~/.local/share/review-rules/config.toml`) |
| `REVIEW_RULES_NO_FETCH` | Skip `git fetch origin main` when loading rules from the pinned commit |
| `REVIEW_RULES_CAPTURE` | Set to `0` to disable live `UserPromptSubmit` prompt capture (`hooks/capture-prompt.py`) |
| `REVIEW_RULES_ANTHROPIC_KEY_FILE` | Override path to the `0600`/`0400` Anthropic key file (default `~/.local/share/review-rules/anthropic.key`) |
| `REVIEW_RULES_VENV` | Override virtualenv path (default `~/.cache/review-rules/venv`), passed as `UV_PROJECT_ENVIRONMENT` by skill/command `uv run --frozen --project` invocations |

## `review-rules` CLI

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
| `ingest <source>` | Ingest feedback and decisions from `claude-code`, `t3`, `claude-mem`, `omp`, `cursor`, `decisions`, `github`, `spool`, or `all` (`--root PATH`, `--since YYYY-MM-DD`; mutually exclusive `--org ORG` or `--repo OWNER/REPO`) |
| `classify label` | Stage A: submit/preview Message Batches job labeling unlabelled countable events as `correction`/`preference`/`noise` (`--dry-run`, `--yes`, `--max-cost USD`) |
| `classify synthesize` | Stage B: submit/preview Message Batches job synthesizing candidate rules from 180-day uncited lesson clusters (`--dry-run`, `--yes`, `--max-cost USD`) |
| `classify collect` | Poll and collect results from submitted/ended classification batches and commit validated candidates |
| `refresh` | Run the resumable ingest, `merge-check`, collect, and Stage A/B preview loop (`--confirm label|synthesize`, `--max-cost USD`) |

## Requirements

- **At least one LSP plugin** — Required for `/lsp-navigation` (pyright-uvx, vtsls-npx, gopls-go, etc.).
- **`uv` and `gh` CLI** — Required for running `review-rules` (`uv run --frozen`) and GitHub PR/auth/merge/ingest checks (`gh` in `review-rules doctor`, `review-rules merge-check`, `review-rules ingest github`, and `/pr-review`).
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
