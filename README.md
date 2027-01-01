# Personal Claude Marketplace

Personal Claude Code and Agent Plugins v1 marketplace with 17 plugins: LSP servers, code quality agents and orchestration skills, development policy guards, git tools, GitHub MCP integration, Jira issue tracking, draw.io diagramming, Fetchaller web fetching, Red Hat Chai Bot integration, daily standup digests, multi-thread feature delivery, a scheduled personal tech radar, and fail-closed session scratch management.

## Dual-Harness Support (Claude Code + OMP + Agent Plugins v1)

Four plugins — **dev-guard**, **git-tools**, **github-mcp**, and **chai-bot** — ship an additional
`omp-extension.ts` bridge so their `hooks/hooks.json`-based functionality also works under
[OMP](https://omp.sh) (`@oh-my-pi/pi-coding-agent`), without changing anything about how they
behave under Claude Code. Each bridge shells out to the plugin's existing, unchanged
Python/shell scripts — no enforcement or session logic is reimplemented in TypeScript. See
[`dev-guard/OMP-COMPAT.md`](dev-guard/OMP-COMPAT.md) for the full compatibility reference
(tool-name/field-name mapping, interactive `"ask"` trust approval, Bash `updatedInput` forwarding, MCP re-encoding, event mapping, and known limitations); git-tools,
github-mcp, and chai-bot cover their own single-hook bridges directly in their own READMEs.

New plugins that ship hooks are not required to ship an omp bridge; the four bridges above are maintained as-is.

All 17 plugins also ship dual manifests: Claude Code manifests in `<plugin>/.claude-plugin/plugin.json` (plus `.claude-plugin/marketplace.json`) and [Agent Plugins v1](https://agent-plugins.org) manifests in `<plugin>/plugin.json` (plus `<plugin>/mcp.json` and `.agents/plugins/marketplace.json`).

## Skills for Codex

`codex/` holds skills of Code Quality and Git Tools for OpenAI Codex, generated from the plugins. They are plain skills without hooks or MCP servers. `codex/manifest.json` lists them; only skills that passed a test in a real Codex are in it.

To install them, copy the **whole** `codex/` folder into a skills folder that Codex reads, such as `/etc/codex/skills/`, because the skills link to shared files next to them. Don't edit the copy: change the plugin and run `make codex-skills`.

## Plugins

[ATLAS.md](ATLAS.md) is a generated inventory of every skill, agent, command, hook and reference, with the recommended skill workflow and a health report.

### LSP Plugins

| Plugin | Description | Execution | Docs |
|--------|-------------|-----------|------|
| pyright-uvx | Python language server (requires pyright on PATH) | `pyright-langserver` | [README](pyright-uvx/README.md) |
| vtsls-npx | TypeScript/JavaScript language server (requires vtsls on PATH) | `vtsls` | [README](vtsls-npx/README.md) |
| gopls-go | Go language server (requires gopls on PATH) | system `gopls` | [README](gopls-go/README.md) |
| vscode-html-css-npx | HTML/CSS language servers (requires vscode-langservers-extracted on PATH) | `vscode-html-language-server`, `vscode-css-language-server` | [README](vscode-html-css-npx/README.md) |
| rust-analyzer-rustup | Rust language server (requires rust-analyzer via rustup) | `rustup` (always latest) | [README](rust-analyzer-rustup/README.md) |

### Code Quality

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| code-quality | Code quality agents, development utilities, learned review rules (CLI, `UserPromptSubmit` hook, local & GitHub ingest, batch classifier), and orchestration skills | 8 agents, 21 skills, 7 commands, 1 hook | [README](code-quality/README.md) |

**Prerequisite for `/swarm` and `/unfuck`:** these skills spawn multiple named teammates that
communicate via `SendMessage`, which requires `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` to be set
in the environment or `settings.json`.

**Agents:**
- `code-quality:architect` - System architecture specialist (design, technology choices, refactoring)
- `code-quality:security` - Application security specialist (OWASP, auth, vulnerability detection)
- `code-quality:qa` - Code quality & QA specialist (test strategy, maintainability, tech debt)
- `code-quality:performance` - Performance engineering specialist (profiling, optimization, bottlenecks)
- `code-quality:test-runner` - Efficient test execution specialist
- `code-quality:code-reviewer` - Plan alignment, code quality, convention compliance, doc accuracy
- `code-quality:code-simplifier` - Dead code removal, unnecessary abstraction cleanup, clarity improvement
- `code-quality:plan-adherence` - Plan file verification, task completion tracking, escalation

**Skills:**
- `/deep-research` - Multi-hop research (40+ sources) with Bridged mode for internal+external analysis
- `/business-panel` - Multi-stakeholder business analysis with multi-agent deliberation
- `/file-audit` - Deep code quality audit system
- `/bug-investigation` - PROACTIVE interactive bug hunting with background agents
- `/unfuck` - Comprehensive one-shot repo cleanup
- `/swarm` - Full agent team implementation
- `/quality-gate` - PROACTIVE multi-pass review with adversarial lenses, fresh-context subagents, and blocking gates
- `/pr-review` - Multi-agent PR review with finding verification
- `/plan-review` - Multi-agent plan review with finding verification
- `/map-reduce` - Parallelized workload processing with chunking, mapper agents, and reducer synthesis
- `/speculative` - Competing implementations in isolated worktrees with judge selection
- `/incremental-planning` - Incremental planning workflow with per-task review and assumption surfacing
- `/roadmap` - Stateful multi-plan phase sequencing with roadmap lifecycle management (update, cleanup, status/drift, fresh creation)
- `/lsp-navigation` - PROACTIVE semantic code navigation
- `/uv-python` - PROACTIVE Python tooling enforcement (uv over pip)
- `/test-plan` - User-guided test plans, UAT validation, acceptance criteria, and BDD feature files
- `/test-runner` - Efficient test execution patterns
- `/fix` - Comprehensive finding fixer with spike execution for plan-review Research Gaps
- `/reflect` - Mid-task self-reflection checkpoint via Serena metacognitive tools
- `/index-repo` - Repository indexing for token-efficient codebase orientation
- `/summarize` - Distills project-memory artifacts and PRs into human-readable summaries

**Commands:**
- `/code-quality:session-start` - Load project context or initialize
- `/code-quality:session-end` - Sync project memory before ending
- `/code-quality:review-project` - Comprehensive TODO validation
- `/code-quality:lsp-status` - Check LSP server status
- `/code-quality:rules-review` - Review, approve, edit, or retire learned review rules
- `/code-quality:rules-stats` - Show effectiveness counters, overdue reviews, and retirement suggestions for learned review rules
- `/code-quality:rules-refresh` - Ingest feedback, run `merge-check`, collect classification batches, and propose candidate rules

**Hooks:**
- **UserPromptSubmit: Prompt Capture** - Best-effort, stdlib-only live prompt capture (`capture-prompt.py`) for learned review rules (`REVIEW_RULES_CAPTURE=0` to opt out)

### Git Tools

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| git-tools | Git history, hooks, commit review, and contributing guide generation | 1 skill, 2 commands | [README](git-tools/README.md) |

**Skills:**
- `/git-history` - Git history manipulation (git-branchless)

**Commands:**
- `/git-tools:review-commits` - AI-assisted commit review for PRs
- `/git-tools:contributing` - Generate/update CONTRIBUTING.md

### GitHub MCP

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| github-mcp | GitHub MCP server with full toolsets for repository management, code security, and workflow automation | MCP server + SessionStart hint | [README](github-mcp/README.md) |

Requires `GITHUB_PERSONAL_ACCESS_TOKEN` environment variable. Enables `mcp__github__*` tools for PRs, issues, actions, code security, and more. Prefer MCP tools over `gh` CLI for GitHub operations.

**Enabled toolsets:** `default`, `actions`, `orgs`, `labels`, `notifications`, `discussions`, `gists`, `projects`, `code_security`, `secret_protection`, `dependabot`, `security_advisories`, `github_support_docs_search`

### Jira

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| jira | Jira integration via Atlassian Rovo MCP — OSAC defaults with full redhat.atlassian.net support | 1 skill, 1 agent, 3 reference files | [README](jira/README.md) |

Uses Atlassian Rovo MCP for all Jira operations. Defaults to OSAC scope (project=OSAC). Operates across any project on request.

**Skill:** `/jira:jira` — Interactive Jira queries, issue management, and CRUD

**Agent:** `jira:jira-agent` — Spawnable specialist for plan tasks and background Jira operations

### Draw.io

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| drawio | Draw.io diagram generation skill — creates native `.drawio` files with optional PNG/SVG/PDF export via draw.io Desktop CLI | 1 skill | [README](drawio/README.md) |

**Skill:** `/drawio:drawio` — Vendored from `jgraph/drawio-mcp` (Apache 2.0) and synced weekly via GitHub Actions.

### Fetchaller MCP

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| fetchaller-mcp | Pinned MCP fetch/search server for domains that block Claude's built-in WebFetch/WebSearch (Reddit and 15 other sites) | MCP server (commit-SHA pinned) | [README](fetchaller-mcp/README.md) |

### Chai Bot

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| chai-bot | Advisory `SessionStart` nudge (for OSAC repos) and unrestricted `/chai-bot` command for offloading OSAC research/actions or general second-opinion questions to the Red Hat-internal Chai Bot MCP server | MCP server, 1 command, 2 hooks | [README](chai-bot/README.md) |

### Standup

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| standup | Daily standup digest from git, PRs, Jira, Slack, Google Workspace, and project memory, with config-driven collectors and a Slack-ready draft | 2 commands, 1 skill, 4 agents | [README](standup/README.md) |

### Feature Delivery

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| feature-delivery | Feature delivery across T3 Code threads: one orchestrator, single-cycle worker threads, a tracker thread and an end-to-end test thread, backed by a state and gate CLI | 1 skill, 1 CLI | [README](feature-delivery/README.md) |

### Tech Radar

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| tech-radar | Scheduled personal tech radar: new features you could use, compromises, lifecycle risks, superior replacements and relevant new tools across your machine, projects and AI harness | 1 skill, 6 reference files, PEP 723 CLI + hourly LaunchAgent | [README](tech-radar/README.md) |

**Skill:** `/tech-radar:radar` — Scheduled daily/weekly/monthly radar runs, first-time bootstrap interview, and out-of-band notification-confirmed decision/feedback staging.

### Safe Clean

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| safe-clean | Fail-closed session-owned scratch CLI (`safe-scratch`), policy schema, dynamic launchers, and symlink-safe `dir_fd` deletion for coding agents | 1 skill, 2 stdlib CLIs (`safe-scratch`, `safe-clean`) | [README](safe-clean/README.md) |

**Skill:** `/safe-clean:safe-clean` — Two-step session-owned scratch directory workflow without raw `rm -rf`.

### Development Guard

| Plugin | Description | Components | Docs |
|--------|-------------|------------|------|
| dev-guard | Tool selection policies, commit validation, and subagent completion verification | 6 hooks, 2 commands | [README](dev-guard/README.md) |

> **⚠️ Important:** Dev-guard's `"ask"` action uses Claude Code's JSON `hookSpecificOutput` protocol. This correctly overrides `permissions.allow` auto-approve rules in the CLI but is [not supported in VS Code](https://github.com/anthropics/claude-code/issues/13339). See the [dev-guard README](dev-guard/README.md#action-field) for details.

**Hooks:**
- **SessionStart: Shared Behavioral Feedback** - Injects cross-project behavioral rules (anti-deferral guidance, scope ownership) into every session
- **SessionStart: Token Efficiency** - Injects a vendored token-efficiency ruleset (recon batching, keyhole reads, dependency pacing) into every session
- **PreToolUse: Tool Selection Guard** - Enforces native tool usage, Python/Rust tooling, git safety, URL fetch guard
- **PostToolUse: Commit Validation** - Conventional Commits format enforcement
- **PreToolUse/PostToolUse: AskUserQuestion Decision Persistence** - Auto-answers and records Fix/Defer review decisions across sessions
- **Stop:** Quality stop gate - Deterministic triage + LLM evaluation for completion claims and write activity
- **SubagentStop:** FixSummary validation - Structural completeness check for Fixer subagent outputs

## Installation

```bash
# Add marketplace
claude plugin marketplace add wgordon17/personal-claude-marketplace

# Install non-LSP plugins
claude plugin install dev-guard@personal-claude-marketplace
claude plugin install code-quality@personal-claude-marketplace
claude plugin install git-tools@personal-claude-marketplace
claude plugin install github-mcp@personal-claude-marketplace
claude plugin install jira@personal-claude-marketplace
claude plugin install drawio@personal-claude-marketplace
claude plugin install fetchaller-mcp@personal-claude-marketplace
claude plugin install chai-bot@personal-claude-marketplace
claude plugin install standup@personal-claude-marketplace
claude plugin install feature-delivery@personal-claude-marketplace
claude plugin install tech-radar@personal-claude-marketplace
claude plugin install safe-clean@personal-claude-marketplace

# Install LSP plugins (pick what you need)
claude plugin install pyright-uvx@personal-claude-marketplace
claude plugin install vtsls-npx@personal-claude-marketplace
claude plugin install gopls-go@personal-claude-marketplace
claude plugin install vscode-html-css-npx@personal-claude-marketplace
claude plugin install rust-analyzer-rustup@personal-claude-marketplace
```

## Prerequisites

### For All Non-LSP Plugins

- **uv**: `brew install uv` or `pip install uv` — Required by dev-guard and chai-bot (all hooks use `uv run`), code-quality (`capture-prompt.py` hook via `uv run --script`, `review-rules` CLI via `uv run --frozen`, `test-runner`, `uv-python`), git-tools (hook installation), fetchaller-mcp (`uvx --from git+`), standup (`standup-tool` CLI via `uv run`), feature-delivery (`uv run --script` for `featctl`), tech-radar (`uv run --script --locked --isolated`), and safe-clean (`uv run --no-project --script` for `safe-scratch` and `safe-clean`)

### For Tech Radar

- **gh CLI**: `brew install gh` and `gh auth login` — Required for read-only GitHub API queries (`procs.gh`).
- **Chrome for Testing**: Set `BROWSER_EXECUTABLE_PATH` in `~/.claude/settings.json`'s `env` block to a dedicated Chrome for Testing binary (`doctor` refuses `/Applications/Google Chrome.app`).
- **Xcode Command Line Tools**: Required for `/usr/bin/python3 -I -c` in the hourly LaunchAgent verifier. See [tech-radar/README.md](tech-radar/README.md) for the full bootstrap sequence.

### For GitHub MCP

- **GITHUB_PERSONAL_ACCESS_TOKEN**: Set in your environment — Required for MCP server authentication. Needs `repo`, `workflow`, `read:org` scopes (or broader) depending on toolsets used.

### For Jira (Atlassian Rovo MCP)

- **OAuth setup**: Run `/mcp` in Claude Code, authenticate the `mcp-atlassian-prod` server via Atlassian Rovo OAuth, and complete the OAuth flow in your browser. See [jira/README.md](jira/README.md) for details.

### For Fetchaller MCP

- **A dedicated, logged-out Chrome install**: Set `BROWSER_EXECUTABLE_PATH` in `~/.claude/settings.json`'s `env` block. See [fetchaller-mcp/README.md](fetchaller-mcp/README.md) for setup and the profile-isolation security warning.

### For LSP Plugins

- **pyright**: `uv tool install pyright` (for pyright-uvx). It also needs Node.js, and downloads its own copy on first launch if `node` is missing
- **Node.js/npm**: `npm install -g @vtsls/language-server vscode-langservers-extracted` (for vtsls-npx and vscode-html-css-npx)
- **Go**: `brew install go` (for gopls)
- **Rust/rustup**: `brew install rustup` (for rust-analyzer)

### For Git Tools

- **[git-branchless](https://github.com/arxanas/git-branchless)**: `brew install git-branchless` — Required by `/git-history` skill and `/git-tools:review-commits` command
- **[betterleaks](https://github.com/betterleaks/betterleaks)**: `brew install betterleaks` — Required by `git-tools/git-hooks/betterleaks-hook.sh` and `git-tools/scripts/sync-betterleaks-overlay.py`
- **[pre-commit](https://pre-commit.com/)**: `uv tool install pre-commit` — Required by git-tools defense-in-depth hook scripts

### Verification

```bash
uv --version           # uv (required for all non-LSP plugins)
command -v pyright-langserver  # pyright (for pyright-uvx)
node --version         # Node.js (for pyright-uvx, vtsls-npx, vscode-html-css-npx)
vtsls --version        # vtsls (for vtsls-npx)
go version             # go (for gopls)
rustup --version       # rustup (for rust-analyzer)
git branchless --help  # git-branchless (for git-tools)
pre-commit --version   # pre-commit (for git-tools hooks)
```

## LSP Benefits

These plugins start language servers that are already installed and on `PATH`:

- **Idle sessions can close**: launchers such as `uvx` and `npx`, when wrapped by a package-security proxy, stay running with an open port for as long as the server does, and T3 Code keeps a session loaded while anything in it is listening
- **Fewer processes**: no launcher stays running beside each server
- **Safer in untrusted repositories**: the plugins skip `PATH` entries that belong to the open project, so those can't supply the server that runs (Rust projects can still run code in other ways; see the [plugin's README](rust-analyzer-rustup/README.md))
- **Deliberate updates**: versions change when you run `uv tool upgrade pyright` or `npm update -g`, not when a session starts

## Troubleshooting

### LSP Server Not Starting

```bash
# Check debug logs
tail -f ~/.claude/debug/latest

# Test servers manually
command -v pyright-langserver
vtsls --version
gopls version
command -v vscode-html-language-server
command -v vscode-css-language-server
rust-analyzer --version
```

### Update Language Servers

```bash
uv tool upgrade pyright
npm update -g
```

## Ecosystem & Dependencies

Plugins in this marketplace have external tool requirements and optional MCP server integrations. This section documents what each plugin needs for full functionality.

### Plugin Dependencies

**code-quality** requires at least one **LSP plugin** — The `/lsp-navigation` skill depends on an installed LSP plugin (pyright-uvx, vtsls-npx, gopls-go, etc.) to function.

**feature-delivery** requires the **code-quality** and **jira** plugins (hard dependencies) — worker threads invoke `/code-quality:incremental-planning`, `/code-quality:plan-review`, `/code-quality:swarm`, `/code-quality:pr-review`, and `/code-quality:quality-gate`, and feature/story tracking uses the `jira` plugin's Jira conventions and MCP tools alongside the `jira` CLI.

**dev-guard** and **git-tools** are self-contained — no cross-plugin dependencies.

### External Tool Requirements

| Tool | Required By | Purpose |
|------|------------|---------|
| [`uv`](https://docs.astral.sh/uv/) | **All Python/MCP plugins** | dev-guard and chai-bot hooks (`uv run`), code-quality (`capture-prompt.py` hook via `uv run --script`, `review-rules` CLI via `uv run --frozen`, `test-runner`, `uv-python`), git-tools (hook installation), fetchaller-mcp (`uvx --from git+`), standup (`standup-tool` CLI via `uv run`), feature-delivery (`uv run --script` for `featctl`), tech-radar (`uv run --script --locked --isolated`), safe-clean (`uv run --no-project --script` for `safe-scratch` and `safe-clean`) |
| [`uv`](https://docs.astral.sh/uv/) | pyright-uvx | Installs Pyright (`uv tool install pyright`) |
| [`gh`](https://cli.github.com/) | code-quality | PR metadata in `/pr-review`, auth checks in `review-rules doctor`, merged-fix verification in `review-rules merge-check`, and PR review thread ingest in `review-rules ingest github` |
| [`gh`](https://cli.github.com/) | tech-radar | Read-only GitHub REST/GraphQL queries (`procs.gh`) for releases, advisories, repo metadata, and discovery |
| [`git-branchless`](https://github.com/arxanas/git-branchless) | git-tools | `/git-history` skill, `/git-tools:review-commits` command |
| [`betterleaks`](https://github.com/betterleaks/betterleaks) | git-tools | Global `prepare-commit-msg` secret scanner hook and rule-overlay compiler |
| [`pre-commit`](https://pre-commit.com/) | git-tools | Defense-in-depth git hook scripts |
| [Chrome / Chromium](https://www.google.com/chrome/) | fetchaller-mcp | Dedicated logged-out browser (`BROWSER_EXECUTABLE_PATH`) for bot-protected site fallback |
| [draw.io Desktop CLI](https://www.drawio.com/) | drawio (optional) | Optional PNG/SVG/PDF export from generated `.drawio` files |
| [Node.js/npm](https://nodejs.org/) | pyright-uvx, vtsls-npx, vscode-html-css-npx | Runs the language servers, and installs the npm ones |
| [Go](https://go.dev/) | gopls-go | Runs gopls language server |
| [Rust/rustup](https://rustup.rs/) | rust-analyzer-rustup | Runs rust-analyzer |
| T3 Code | feature-delivery | Multi-thread orchestration, schedules, pending requests, and inline tracker rendering |
| [`gh`](https://cli.github.com/) | feature-delivery | GitHub PR, check, review, and comment inspection and actions |
| `jira` CLI | feature-delivery | Reading and transitioning Jira issues |

### MCP Server Integrations

These MCP servers enhance functionality but are not required for core operation (except where noted):

| MCP Server | Plugin | Dependency | Purpose |
|------------|--------|------------|---------|
| **[GitHub MCP](https://github.com/github/github-mcp-server)** | github-mcp | **Hard** (plugin is the server) | Full GitHub API: PRs, issues, actions, code security, discussions, and more via `mcp__github__*` tools. |
| **[Atlassian Rovo MCP](https://www.atlassian.com/rovo)** | jira | **Hard** (OAuth required) | Full Jira API: issue query, create, update, transitions, comments, worklogs via `mcp__plugin_jira_mcp-atlassian-prod__*` tools. |
| **[Fetchaller MCP](fetchaller-mcp/README.md)** | fetchaller-mcp | **Hard** (plugin is the server) | Commit-SHA-pinned stdio MCP fetch/search server for Reddit and 15 other bot-blocked domains. |
| **[Chai Bot MCP](chai-bot/README.md)** | chai-bot | **Hard** (VPN + token required) | Red Hat-internal OSAC Chai Bot (`ask_persona`) via `${CHAI_BOT_BASE_URL}` and `${CHAI_TOKEN}`. |
| **[Context7](https://github.com/upstash/context7)** | code-quality | **Hard** (for `/file-audit` library validation) | Library usage validation — deprecated APIs, wrong signatures. Listed in `/file-audit` allowed-tools header. |
| **[Context7](https://github.com/upstash/context7)** | git-tools | Soft | Informational reference for git-branchless documentation in `/git-history` and `/git-tools:review-commits`. |
| **[Serena](https://github.com/Agentic-Coding/serena)** | code-quality | Soft | `get_symbols_overview` for component-level understanding in `/incremental-planning` Phase 1 and `/deep-research` Bridged mode. Alternative tools work. |
| **[Sequential-Thinking](https://github.com/modelcontextprotocol/servers/tree/main/src/sequentialthinking)** | code-quality | Soft | Reasoning about scope boundaries in `/incremental-planning` and `/roadmap`. Reasoning works without it. |
| **[claude-mem](https://github.com/pchaganti/gx-claude-mem)** | code-quality | Soft | Search past work, decisions, and learnings in `/incremental-planning` Phase 1 and `/deep-research` Bridged mode. Enhanced context, not required. |

### External Plugin Dependencies

No hard dependencies on external plugins remain. All previously referenced external capabilities have been internalized:

| Was | Now |
|-----|-----|
| `superpowers:code-reviewer` | `code-quality:code-reviewer` agent |
| `superpowers:verification-before-completion` | `code-quality:quality-gate` skill |
| `code-simplifier:code-simplifier` | `code-quality:code-simplifier` agent |
| `sc:reflect` | `code-quality:reflect` skill (Serena metacognitive tools) |
| `sc:analyze` | `code-quality:security` / `qa` / `performance` agents |
| `sc:improve` / `sc:cleanup` | `code-quality:code-simplifier` agent |
| `sc:index-repo` | `code-quality:index-repo` skill |

### Dependency Matrix

Rows = plugins, columns = dependencies. **HARD** = breaks without it. **soft** = degraded without it.

| Plugin | LSP plugins | Context7 | Serena | seq-thinking | claude-mem | uv | pre-commit | git-branchless | Rovo MCP |
|--------|-------------|----------|--------|-------------|-----------|-----|-----------|----------------|----------|
| **code-quality** | soft | HARD | soft | soft | soft | HARD | -- | -- | -- |
| **git-tools** | -- | soft | -- | -- | -- | HARD | soft | HARD | -- |
| **dev-guard** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **github-mcp** | -- | -- | -- | -- | -- | -- | -- | -- | -- |
| **jira** | -- | -- | -- | -- | -- | -- | -- | -- | HARD |
| **drawio** | -- | -- | -- | -- | -- | -- | -- | -- | -- |
| **fetchaller-mcp** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **chai-bot** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **standup** | -- | -- | -- | -- | -- | HARD | -- | -- | soft |
| **feature-delivery** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **tech-radar** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **safe-clean** | -- | -- | -- | -- | -- | HARD | -- | -- | -- |
| **LSP plugins** | -- | -- | -- | -- | -- | HARD* | -- | -- | -- |

*LSP plugins require their language server on `PATH`; see each plugin's README.

## License

MIT
