# Dev Guard Plugin

Development environment policy enforcement: tool selection guard, commit validation, URL fetch guard, trust management, oc/kubectl introspection, subagent completion verification, decision persistence, anti-deferral enforcement, shared behavioral feedback, path hallucination guard, narrative comment guard, token efficiency guidance, destructive command guard, session scratch and Docker attribution.

## Commands (2)

| Command | Description |
|---------|-------------|
| `/dev-guard:guard-stats` | Query dev-guard audit database for trigger trends, trust candidates, and noise signals |
| `/dev-guard:trust` | Manage dev-guard trust rules — list, add, remove, or clear trusted rules |

## Hooks

### PreToolUse: Tool Selection Guard

**tool-selection-guard.py** — Enforces tool and command best practices:
- **Native tool redirections** — Redirects `cat`/`head`/`tail`/`sed -i`/`awk`/redirections/heredocs to Read/Edit/Write tools
- **Auto-mode relaxation** — When Claude Code reports `permission_mode == "auto"`, skips legacy prompt-avoidance rules (`cat-file`, `head-file`, `tail-file`, `sed-i`, `awk-redir`, `echo-redir`, `cat-heredoc`, `echo-noop`, `printf-noop`, `process-substitution`, `multiline-python-c`, `cd-git-compound`) while keeping all safety, correctness, `git_trusted_dirs`, `commit-to-main`, worktree stash, and interactive-hang rules enforced
- **Scratch/tmp script exemptions** — Exempts `.claude/plugins/`, `.t3/scratch/`, `.cache/scratch/`, and `hack/tmp/` helper scripts from `bash-script`/`direct-script` (blocking `..` traversal and trailing-arg spoofing)
- **Python tooling** — Enforces `uv run`/`uvx` over bare `python`/`pip`
- **Git safety** — Blocks force pushes, branch deletions, commits to main, and other destructive operations
- **Destructive command guard** — Fail-closed (`onFailure: "block"` on `Bash` and `Monitor` coverage) deterministic blocks for bulk-wipe Docker/Podman/Colima/OrbStack/Tart/simctl/`tmutil deletelocalsnapshots` commands, protected `~/.config/safe-clean/` & `~/.local/share/safe-clean/` state writes, and bounded `ask` rules for `tmutil thinlocalsnapshots` and `safe-clean on-settle --apply`
- **SafeDep PMG bypass blocking** — Hard-blocks (`PMG_DENY_RULES`) setting any `PMG_*` config override (as `VAR=x cmd`, `env`, `export`/`declare -x`, fish `set -x`, `launchctl setenv`, or written to a file), except the stricter `PMG_PARANOID=true` and `PMG_PROXY_INSTALL_ONLY=false`; `--skip-dependency-cooldown` on PMG-guarded commands; package managers run by path outside the PMG shim and `~/.config/fish/bin` wrapper directories, or with `PATH` overridden; pip installs that skip PMG's bare-name `pip`/`pip3` shim (`python -m pip`, `.venv/bin/pip`, `pip3.12`, `uv run pip`); and `pmg remove`, `pmg setup remove`, `pmg setup cert uninstall`, and `pmg config set|edit`. Reading the variables (`grep`, `echo $VAR`, `printenv`) and `uv pip install`/`uv add` stay allowed
- **URL fetch guard** — Blocks or redirects WebFetch, WebSearch domain filters, and curl/wget for authenticated services and bot-blocked public sites (extensible via `URL_GUARD_EXTRA_RULES`)
- **Command guard** — User-defined command blocking rules (via `COMMAND_GUARD_EXTRA_RULES`)
- **Interactive command blocking** — Prevents `git rebase -i`, `git add -p`, and other interactive commands
- **Plan mode redirect** — Redirects `EnterPlanMode` to incremental-planning skill

### PreToolUse/PostToolUse: Commit Message Validation

**enforce-project-commit-format.sh** (PreToolUse, `Bash` matcher) and **validate-commit-message.sh** (PostToolUse, `Bash` matcher)
- Validates Conventional Commits format by default, or switches to **Project commit format** when `claude-code.commit-trailers-required=true` is set in the target repository's git config
- Enforces present indicative tense ("adds" not "add") and subject line length (<72 chars, warn >50) in Conventional Commits mode
- Blocks emoji and `Co-authored-by` attribution trailers in both modes
- **PreToolUse (`enforce-project-commit-format.sh`)** blocks non-compliant `git commit` calls before execution in project mode; **PostToolUse (`validate-commit-message.sh`)** validates `HEAD` after commit creation (including `-F`/`--file` commits deferred by PreToolUse)

#### Project commit format

When `claude-code.commit-trailers-required` is `true` in the target repository (resolved across leading global git flags such as `-C <path>`, `--git-dir`, `--work-tree`, `-c`, and `--no-pager`), both layers (`enforce-project-commit-format.sh` on PreToolUse and `validate-commit-message.sh` on PostToolUse, sharing `hooks/lib/project-commit-format.sh`) enforce three checks instead of Conventional Commits:
- **Subject prefix** — First line must match `claude-code.commit-subject-pattern` (defaults to `^([A-Z][A-Z0-9]+-[0-9]+|NO-ISSUE): `)
- **`Assisted-by:` trailer** — Must be present in the commit message or via `--trailer`
- **`Signed-off-by:` trailer** — Must be present in the commit message, via `--trailer`, or via `-s` / `--signoff`

Trailers must begin a line; the same words inside the subject do not count. The PreToolUse parser follows `cd`, `GIT_DIR=`/`GIT_WORK_TREE=` assignments, env/`command`/`time` wrappers, path-qualified `git`, pipelines, subshells, and git's global options, skips heredoc bodies, and checks every `git commit` in a command. Commits whose message is not readable from the command (`-F`, `-C`/`-c`, `--fixup`, `--amend` without `-m`, `$'...'` quoting, non-heredoc command substitution) and commits whose target repository depends on shell expansion (`-C "$DIR"`) are validated by the PostToolUse hook after they land, as are `bash -c` and `eval` commands that mention `git ... commit`. Git aliases are not covered by either hook. The PreToolUse hook fails closed when its helper library cannot be loaded, when an explicit `-C`/`--git-dir`/`--work-tree` path is missing, and when `jq` is absent for a command that mentions `git commit`.

### PreToolUse/PostToolUse: AskUserQuestion Decision Persistence

**decision-persistence.py** — Remembers Fix/Defer review decisions across sessions:
- **PreToolUse** — Checks stored decisions for `AskUserQuestion` calls tagged with `▸dp:` metadata and auto-answers via `updatedInput` when every question in the batch has a prior, non-stale decision
- **PostToolUse** — Captures new Fix/Defer (or multi-option) decisions from the user's actual answers, fingerprinted by file + category + line + skill
- **Staleness detection** — A code-hash window around the finding location invalidates a stored decision if the surrounding code has changed since it was made
- **Partial-batch limitation** — Auto-answering requires every question in a batch to have a prior decision; a mixed batch passes through entirely (no partial auto-answer, since `updatedInput` requires `permissionDecision` to take effect for the whole call)

### Stop: Quality Stop Gate

**stop-hook.py** — Fires on every Stop event, performing deterministic triage (loop guard, transcript parsing, git diff, signal detection, question classification) and delegating to an LLM evaluator when quality checks are warranted.
- **Zero-dependency fast triage** — Per-session state, transcript tail-read, git diff hash comparison
- **LLM delegation** — Only invokes LLM when write signals, completion claims, or research activity detected
- **Deferral detection** — Regex patterns scan recent assistant messages for self-scoping deferral (`v1/v2` framing, "future iteration," "out of scope") and fabricated user-deferral claims; LLM evaluator distinguishes active deferral from quoted references
- **Fail-open** — All errors exit 0 (allow stop) to avoid blocking legitimate exits

### SubagentStop: FixSummary Validation

**subagent-stop-hook.py** — Fires on every SubagentStop event. Validates FixSummary structural completeness when Fixer subagents stop.
- **Transcript-based detection** — Tail-reads 512KB of the subagent transcript to find FixSummary JSON
- **Structural validation** — Ensures `findings_fixed`, `needs_input_items`, and `user_deferred` arrays account for at least one finding
- **Loop guard** — After 3 consecutive blocks for the same subagent, fails open (approves) to prevent infinite retries
- **Fail-open** — All errors exit 0 (approve stop); best-effort enforcement only

### SessionStart: Shared Behavioral Feedback

**inject-reference.sh shared-feedback.md** — Injects cross-project behavioral rules from `references/shared-feedback.md` into every session. Rules include anti-deferral guidance (no v1/v2 self-scoping, no fabricated user deferral, scope decisions belong to user).

### SessionStart: Token Efficiency

**inject-reference.sh token-efficiency.md** — Injects a vendored, locally-patched copy of [JetBrains/benjamin-plus-skill](https://github.com/JetBrains/benjamin-plus-skill)'s token-efficiency ruleset from `references/token-efficiency.md` into every session. Rules cover recon batching, keyhole reads, dependency probing, treating the task's own check as the green signal, and pacing polling intervals.

## How Hooks Work

Hooks execute automatically when enabled:

1. **Install plugin** → hooks activate automatically
2. **No configuration needed** → works out of the box
3. **Merge with project hooks** → runs alongside local hooks
4. **Parallel execution** → doesn't block other hooks

## Validation Examples

### Good Commit Messages

```
feat(auth): adds password reset flow
fix(api): prevents null pointer in handler
docs: updates API documentation
```

### Bad Commit Messages (Blocked)

```
❌ "add feature"           → Use "adds feature"
❌ "Added cool stuff"      → No type/scope
❌ "feat: Add feature 🎉"  → No emoji
❌ "Very long subject..."  → >72 chars blocked
```

## Installation

```bash
claude plugin install dev-guard@personal-claude-marketplace
```

## Requirements

- Bash shell
- Git repository

## Built-in Rules

The guard includes approximately 90 built-in rules across several categories:
- **Command rules** (~33): Native tool redirections, Python tooling, git safety, interactive commands, project conventions
- **URL rules** (~26): GitHub, GitLab, Google, Atlassian, Slack authenticated URLs, plus bot-blocked and login-gated public sites (Reddit, Wikipedia, npm, Amazon, LinkedIn, and more) redirected to fetchaller-mcp — see `references/fetchaller-domain-rules.md`
- **Git deny rules** (19): Reset --hard, force push, branch deletion, filter-branch, unsafe operations (always enforced)
- **Git ask rules** (8): Stash drop, filter-repo, reflog delete/expire, remote removal, config modifications (can be trusted)
- **oc/kubectl introspection** (~4): Critical, high, medium, low risk assessments (dynamic)

All rule names and guidance messages are defined in the source file `dev-guard/hooks/tool-selection-guard.py`, those of the kill guard in `dev-guard/hooks/kill_guard.py`.

## Customization

Hooks use plugin-relative paths (`${CLAUDE_PLUGIN_ROOT}`) and work in any project without modification.

Both URL and command guard rules can be extended with user-defined rules via environment variables pointing to JSON files. Rules are loaded at startup, merged with built-ins, and checked by the same pipeline (chains, pipes, subshells, env prefix stripping). Bad config files are silently ignored.

### Custom URL Guard Rules

Block additional URLs beyond the built-in authenticated-service and bot-blocked-site rules.

Set `URL_GUARD_EXTRA_RULES` to a JSON file path:

```bash
export URL_GUARD_EXTRA_RULES="$HOME/.config/claude/url-guard-rules.json"
```

JSON format — array of rule objects with `name`, `pattern` (regex matched against the full URL), `message`, and optional `action` (`"block"` or `"ask"`, defaults to `"block"`):

```json
[
    {
        "name": "internal-gitlab",
        "pattern": "gitlab\\.internal\\.example\\.com",
        "message": "This URL is on internal GitLab. Use glab CLI instead."
    },
    {
        "name": "staging-api",
        "pattern": "staging\\.api\\.example\\.com",
        "message": "Staging API — confirm this is intentional.",
        "action": "ask"
    }
]
```

### Custom Command Guard Rules

Block specific command patterns while keeping the base command fully allowlisted in Claude's permissions. This is useful when you want Claude to use tools like `oc`, `gh`, or `kubectl` freely but need to prevent destructive subcommands.

Set `COMMAND_GUARD_EXTRA_RULES` to a JSON file path:

```bash
export COMMAND_GUARD_EXTRA_RULES="$HOME/.config/claude/command-guard-rules.json"
```

JSON format — array of rule objects with `name`, `pattern` (regex matched against the command), `message`, optional `exception` (regex — if the command also matches this, it is allowed), and optional `action` (`"block"` or `"ask"`, defaults to `"block"`):

```json
[
    {
        "name": "oc-delete",
        "pattern": "^\\s*oc\\s+delete\\b",
        "message": "oc delete is blocked. Use the OpenShift console for deletions.",
        "exception": "--dry-run"
    },
    {
        "name": "oc-scale-zero",
        "pattern": "^\\s*oc\\s+scale\\b.*--replicas=0",
        "message": "Scaling to zero — confirm this is intentional.",
        "action": "ask"
    },
    {
        "name": "gh-repo-delete",
        "pattern": "^\\s*gh\\s+repo\\s+delete\\b",
        "message": "gh repo delete is blocked. Delete repositories via the GitHub UI."
    }
]
```

Custom command rules inherit all built-in processing:
- Checked across chained commands (`&&`, `||`, `;`)
- Checked in pipe segments and subshells (`$()`, backticks)
- Environment variable prefixes are stripped before matching (`KUBECONFIG=x oc delete` matches `oc delete`)
- `GUARD_BYPASS=1` prefix overrides tool/command rules (git safety rules still enforced)

### Pipe Safety and Segment Checking

Pipes (`|`) are analyzed segment-by-segment to prevent dangerous patterns while allowing legitimate filtering:

- **Pipe-aware matching:** Commands connected by `|` are checked individually. The first segment is checked normally by all rules; subsequent segments are checked with limited context since they're processing piped output rather than reading files.
- **Skipped rules in pipes:** Certain rules like `cat-file` and `echo-noop` are skipped in pipe context because after `|` they're legitimate filtering operations. For example, `some-command | cat` doesn't trigger the cat redirect rule since it's filtering output, not doing the file operation that native tools would replace. Exception: `echo-noop` and `printf-noop` are enforced on the **terminal** (last) pipe segment, since that output goes to the user rather than feeding another command downstream.
- **Allow rules and pipes:** Even if the first segment matches an `action: "allow"` rule and would exit 0, dangerous subsequent pipe segments are still checked and can block or ask. Example: `safe-command | git reset --hard` is blocked on the git reset rule regardless of the first segment's allow status.
- **Processing order:** For each subcommand, pipes and subshells are checked **before** the full command rules. This ensures dangerous segments trigger deny/ask before any allow rule can short-circuit.

### Action Field

Both URL and command rules support an optional `action` field:

| Value | Mechanism | Behavior | Default |
|-------|-----------|----------|---------|
| `"block"` | Exit 2 + stderr | Hard deny — Claude cannot proceed | Yes |
| `"ask"` | JSON `hookSpecificOutput` + exit 0 | Prompts the user for confirmation | No |
| `"allow"` | JSON `hookSpecificOutput` + exit 0 | Explicitly allows the command via the hook, bypassing Claude's permission system. Exit code 0 with `permissionDecision: "allow"` JSON. | No |

`"block"` rules always take precedence (exiting 2 immediately across all subcommands, pipes, subshells, and URLs). Among non-block matches, untrusted `"ask"` rules take precedence over `"allow"` and trusted `"ask"` rules, and `"allow"` is only emitted on compound commands when every subcommand is covered.

The `"ask"` action outputs `permissionDecision: "ask"` via Claude Code's [PreToolUse hook JSON protocol](https://code.claude.com/docs/en/hooks#pretooluse-decision-control). Claude Code displays a permission prompt with the rule's `message` as the reason. This overrides `permissions.allow` auto-approve rules — even commands matching `Bash(git:*)` or `Bash(oc:*)` will prompt when a hook returns `"ask"`.

The `"allow"` action explicitly permits the command via `permissionDecision: "allow"` in the JSON response, bypassing Claude's default permission system. This is useful for commands that would normally be blocked but are safe in specific contexts.

> **⚠️ Important: `"ask"` and `"allow"` require the JSON `hookSpecificOutput` protocol**
>
> Both actions use `permissionDecision: "ask"` or `permissionDecision: "allow"` in a JSON object on stdout with exit code 0.
> They do **not** use `sys.exit(1)` — exit code 1 is a non-blocking error in Claude Code and the
> command will proceed silently. If you're writing custom hooks, use the JSON protocol:
>
> ```json
> {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "reason"}}
> ```
>
> **Known issue (VS Code):** The VS Code extension ignores `permissionDecision: "ask"` and `permissionDecision: "allow"` and falls back
> to permission rules ([#13339](https://github.com/anthropics/claude-code/issues/13339)). The CLI
> works correctly. Use `"block"` as a workaround if VS Code support is needed.

### Config Validation

Run `--validate` to check your config files for issues:

```bash
uv run dev-guard/hooks/tool-selection-guard.py --validate
```

This checks both `URL_GUARD_EXTRA_RULES` and `COMMAND_GUARD_EXTRA_RULES` files for:
- Missing files, invalid JSON, wrong types
- Missing required fields (`name`, `pattern`, `message`)
- Invalid regex patterns and exceptions
- Empty patterns (matches everything) or empty exceptions (disables rule)
- Invalid `action` values

Validation runs automatically on **session start** via the SessionStart hook. If your config has issues, you'll see them immediately when a new session begins. Built-in rules are always enforced regardless of config file state.

## Unified Audit Log

All hook decisions (blocked, asked, allowed, trusted) are logged to a SQLite database at `~/.claude/logs/dev-guard.db` with Write-Ahead Logging (WAL) for concurrent multi-session access.

**Database location:** `~/.claude/logs/dev-guard.db` (override with `GUARD_DB_PATH` environment variable)

**Logging verbosity** is controlled via the `GUARD_LOG_LEVEL` environment variable:
- `off` — No logging
- `actions` — Log only blocked, asked, trusted, and allowed decisions (default)
- `all` — Log all hook invocations including skipped rules and non-matching patterns

**Schema overview:** The audit log stores category, action, rule name, matched command, and timestamp for each entry.

**Credential redaction:** Commands logged to the audit database are automatically scrubbed of potential secrets (tokens, passwords, API keys, bearer auth) before storage. Patterns like `--token XXXX` or `password=XXXX` are replaced with `[REDACTED]`.

**Security note:** The audit log database file is created with `0o600` permissions (owner read/write only) because it may contain sensitive command-line data, including file paths or other operational details.

## Trust Management

Users can trust ask rules to auto-approve them without manual confirmation:

```bash
/dev-guard:trust add <rule-name> --scope session --session-id <id>                    # Add to session trust
/dev-guard:trust add <rule-name> --scope always                                       # Add to persistent trust (all sessions)
/dev-guard:trust add <rule-name> --match <pattern> --scope session --session-id <id>  # Trust only commands matching substring
/dev-guard:trust remove <rule-name>                                                   # Remove from trust
/dev-guard:trust list                                                                 # Show trusted rules
```

**Important:**
- Block rules are never trustable (only ask rules can be trusted)
- Trust entries are stored in SQLite alongside the audit log
- Session-scoped trust requires an explicit `--session-id <id>` (included in the trust hint on every `ask` prompt)
- Users receive a trust hint when prompted: "To trust this rule, run: `/dev-guard:trust add <rule> --scope always`"

**Workflow example:**
1. Run a command that triggers an ask rule
2. Receive permission prompt with trust hint
3. Approve the command
4. Run `/dev-guard:trust add remote-remove --scope always` to auto-approve in the future
5. Next session: same command auto-approves without prompting

## Processing Pipeline

The guard processes each command through a structured pipeline:

```
stdin JSON → parse → session state → hook dispatch (PreToolUse or PostToolUse) →
  tmp-path guards → plan-mode redirect →
  WebFetch URL check → Bash command analysis →
    split_commands (&&, ||, ;, newline) →
    per-subcmd: pipes → subshells → command rules → oc introspection →
    kill check on the whole command →
  passthrough exit(0)
```

**Key stages:**
1. **JSON parse:** Extracts tool_name, tool_input, session_id from stdin
2. **Session state:** Persists session ID to database for trust scope validation
3. **Early exits:** Non-Bash tools pass through; EnterPlanMode redirects to skill.
   tmp-path guards inspect Edit/Write/NotebookEdit paths, and the comment-narration
   guard inspects their content (skipping Markdown/text/doc and JSON/JSONL files), before dispatch.
4. **GUARD_BYPASS check:** If prefix present, enforce only GIT_DENY_RULES and PMG_DENY_RULES
5. **Fetch command check:** curl/wget commands checked against BLOCKED_URL_RULES
6. **Split commands:** Break on command delimiters (&&, ||, ;, newline)
7. **Per-subcommand analysis:**
   - Extract bash -c inner commands
   - Check pipe segments (skip native-tool rules)
   - Check subshells recursively
   - Check full subcommand against all rules
   - Introspect oc/kubectl commands for resource risk
8. **Kill check:** kill/killall/pkill anywhere in the command, checked against this session's processes
9. **Logging:** Audit events recorded to SQLite with category, action, rule, command

## RTK Compression

Automatically compresses CLI output using [rtk](https://github.com/rtk-ai/rtk) for commands that pass all guard rules. Deny rules fire first — blocked commands never reach RTK.

**Prerequisites:** `brew install fredrikaverpil/tap/rtk`. Graceful degradation if absent.

**How it works:**
1. All deny rules, git safety, and convention checks run first
2. Commands that pass all checks are sent to `rtk rewrite` for rewrite detection
3. If rtk supports the command, `updatedInput` rewrites it (e.g., `git log` → `rtk git log`)
4. If rtk doesn't support it, the command passes through unchanged
5. Only single, non-piped, non-subshell, non-multiline commands are eligible

**Supported commands:** RTK supports 40+ command families including git, cargo, docker, kubectl, pytest, go, ruff, curl, ls, grep, and more. See `rtk --help` for the full list. Dev-guard delegates to `rtk rewrite` which is the single source of truth.

**Config:** On session start, dev-guard creates/patches rtk's `config.toml` (path from `rtk config`):
- `[telemetry] enabled = false` — telemetry disabled
- `[tee] mode = "always"` — full uncompressed output always saved to rtk's tee directory (`~/Library/Application Support/rtk/tee/` on macOS, `~/.local/share/rtk/tee/` on Linux)

**Full output access:** When rtk compresses output, agents can read the uncompressed version from the tee directory. PostToolUse hooks on Read and Bash track when tee files are accessed (logged to `rtk_events` table).

**Analytics:** RTK compression events are logged to `rtk_events` in `~/.claude/logs/dev-guard.db`:

```sql
SELECT event_type, COUNT(*) FROM rtk_events GROUP BY event_type;
SELECT command, COUNT(*) as n FROM rtk_events
  WHERE event_type = 'compressed' GROUP BY command ORDER BY n DESC;
```

**Disabling:** Set `RTK_DISABLED=1` environment variable to skip all RTK rewrites.

## oc/kubectl Introspection

Mutating `oc` and `kubectl` commands receive automatic risk assessment based on the resource types being modified, with enhanced prompts showing detected security risks.

**Risk tiers and resource types:**

| Risk Level | Resource Types |
|------------|----------------|
| **Critical** | secret, clusterrole, clusterrolebinding, webhookconfigurations |
| **High** | namespace, project, node, persistentvolume, CRD, serviceaccount, networkpolicy |
| **Medium** | deployment, statefulset, daemonset, service, ingress, route, configmap, role, rolebinding, cronjob, job |
| **Low** | pod, event, resourcequota, limitrange, HPA, PDB |

**YAML manifest inspection:**
- Parses YAML files passed via stdin or files to detect resource kinds and security fields
- Uses regex-based parsing (no external dependencies)
- Detects security risk fields: `privileged`, `hostNetwork`, `hostPID`, `hostPath`, `runAsRoot`
- Handles pipe patterns: `cat file.yaml | oc apply -f -`

**Automatic allowances:**
- Commands with `--dry-run` are always allowed without prompting (safe preview mode)
- User-defined command rules take priority over built-in introspection

## Kill Command Guard

Checks every `kill`, `killall` and `pkill` in a command before it runs. Killing this session's own processes needs no question. If the command doesn't show what it would kill, the agent has to look up the PID first. The user is asked about processes that aren't known to be this session's, and about kills too broad to check, such as `kill -1`.

| Scenario | Behavior |
|----------|----------|
| All targets belong to this session | Allow silently |
| `$!` after `&`, `$$`, `$(jobs -p)`, `jobs -p \| xargs kill`, `pkill -P $$`, job references (`kill %1`) | Allow silently (started by the same command) |
| Informational flags (`kill -l`, `kill -L`) and signal 0 (`kill -0`, `kill -s 0`, `kill -n 0`), with any target | Allow silently |
| A known target isn't this session's, or can't be identified | Ask, listing the processes |
| The running processes can't be listed (`ps` or `pgrep` fails or takes more than 5 seconds) | Ask, saying so |
| `kill -1` (every process of the user), `kill 0`, more than 50 targets or 20 different `pkill`/`killall` searches | Ask |
| Filters by user, group, session or terminal (`pkill -u`, `pkill -g`, `killall -u`, ...), and `pkill -n` or `-o` without a name | Ask |
| The target can't be told from the command: `kill $(...)`, `xargs kill`, `kill $PID` with a PID from elsewhere, `kill "$1"` in a function, `pkill "$NAME"`, and on macOS options after the name (`pkill -f vite -9`), which its `pkill` takes as more names | Block, with the advice to look up the PID and run `kill <number>` |

One target that can't be told decides for the whole command.

**Which processes are this session's:**
- Descendants of the session's `claude` process.
- Processes that aren't descendants any more, because their parent is gone, if they were started with exactly this session's `CLAUDE_CODE_SESSION_ID`. Claude Code sets it for everything the Bash tool starts, subagents included.
- A process group, if every member is this session's.

The session ID doesn't count for `claude` and T3 processes, for helpers that several sessions share, or for anything running below one of those. These need to be descendants. Such helpers are, for example, `gpg-agent`, `ssh-agent`, `tmux`, `screen`, `adb`, Docker, `podman`, `ollama`, `pm2`, `bazel`, the Gradle daemon, MCP servers that listen on a port, and anything started with the argument `daemon`, such as `op daemon`. Installed macOS apps count as helpers too, because an app that `open` started passes the ID on to everything you run in it. The session's own `claude` process always asks.

**Processes of your own that still ask,** once the Bash call that started them has ended:
- On macOS, Apple's own programs (`/bin/sleep`, `/bin/sh` and the like), because macOS hides their environment. `npm run` keeps such an `sh` for a script with several commands (`tsc && node server.js`). A process group asks if one of these is in it.
- Programs started with a cleaned environment (`env -i`), and programs that write their title over their environment (`redis-server`).
- Programs started before `/clear`, or by the session that this one was forked from, because the session has another ID now.

**How commands are read:** the guard follows quotes, variables, `for` loops, pipes, subshells, functions, `eval`, `trap`, `sh -c`, here-documents fed to a shell, `find -exec`, `fd -x`, `xargs`, `parallel`, `su -c`, `watch`, awk code that hands a kill to a shell (`system("kill " $1)`, `print "kill " $1 | "sh"`), and wrappers such as `command`, `env`, `nohup`, `time`, `timeout`, `nice`, `flock` and `sudo`. A variable counts with every value that the command gives it anywhere, and as unknown if a sourced file, `eval "$(...)"` or `export $(...)` may have changed it. In fish text, `set NAME value` counts too. Unquoted file globs (`scripts/*.sh`) count as unknown too, so quote a pattern for `pkill`. `~` and `$HOME` are your home folder; other variables from outside the command, such as `$PWD`, count as unknown. Nothing in the command is run to find a value.

**What it can't see:** a command's text shows only the kills that are written in it. Everything else passes without a check, for example:
- Kills inside another program or language (apart from awk), such as `os.kill` in Python, `process.kill` in Node, or `kill` in Perl.
- Scripts, `make` targets and aliases that kill.
- Tools that kill under another name, such as `fuser -k`, `npx kill-port`, `launchctl kill` or `docker kill`.
- Processes that appear later: `sleep 600; pkill vite` is checked against what runs now, not in ten minutes.
- Commands for other machines and containers (`ssh host 'kill 1'`, `docker exec web kill 1`), which don't touch local processes.
- Commands whose program comes from a variable set elsewhere (`$RUN kill 1`, though `$SUDO kill 1` is understood), that run through a wrapper the guard doesn't know or a function of your own (`try() { "$@"; }; try kill 1`), or that are put together while the command runs, such as lines that a `while read` loop hands to `eval`.

**Custom rules:** a command rule that speaks up for a command takes the place of this check for each kill in it that the rule matches, unless its exception matches too. The ask can be trusted (`kill-non-claude-process`); the block (`kill-target-unclear`) can't. `GUARD_BYPASS=1` skips both.

## Destructive Command Guard

Deterministic, fail-closed PreToolUse guard (`hooks/destructive_guard.py`, wired into `tool-selection-guard.py`) that blocks unprotected bulk-wipe CLIs across `Bash` and `Monitor` shell commands, including under `GUARD_BYPASS=1` and `bypassPermissions` subagents. The `Bash|Monitor` matcher in `hooks/hooks.json` sets `"onFailure": "block"` so hook crashes or timeouts fail closed on both `Bash` and `Monitor` calls (`tool_input.command` for shell watches; WebSocket `Monitor` calls without `command` pass through), and unexpected parser/guard exceptions also exit `2`.

**Hard-blocked rules (`exit 2`, non-trustable, enforced even under `GUARD_BYPASS=1`):**

| Rule | What it blocks |
|------|----------------|
| `docker-system-prune` | `docker system prune` (any flags, including global `--context`/`-H` prefixes) |
| `docker-volume-destructive` | `docker volume rm`, `docker volume remove`, `docker volume prune` |
| `docker-bulk-prune` | `docker image prune -a/--all`, `docker container prune`, `docker builder`/`buildx prune -a/--all`, `docker network prune` |
| `docker-compose-volumes` | `docker compose down`/`rm` and `docker-compose down`/`rm` with `-v`/`--volumes` |
| `docker-nonliteral-rm` | `docker rm`/`rmi`/`container rm`/`image rm` with subshells (`$(...)`, `` `...` ``), variables (`$...`), globs (`*`, `?`, `[...]`), or via `xargs`/`find -exec`/`parallel` |
| `docker-object-destructive` | Unverified `docker rm`/`rmi`/`container rm`/`image rm` (including literal IDs in compounds, wrappers, `GUARD_BYPASS=1`, or objects not owned by this session) |
| `docker-daemon-override` | Inline `DOCKER_HOST`/`DOCKER_CONTEXT`/`DOCKER_CONFIG` or `-H`/`--host`/`-c`/`--context`/`--config` on attributed Docker create commands (enforced by `docker_attribution.py`; delete overrides emit `docker-object-destructive` / `docker-volume-destructive`) |
| `docker-session-label-spoof` | Caller-supplied `dev-guard.session` labels (`--label`/`-l`) or `--label-file` on Docker create/build commands |
| `docker-socket-mutate` | Mutating `curl` (`-X POST`/`DELETE`/`PUT`, `-d`/`--data`, etc.) or raw `socat`/`nc` against `docker.sock` |
| `alt-runtime-destructive` | `podman system prune`, `podman volume rm`/`prune`, `colima delete`, `orbctl delete`, `tart delete` |
| `simctl-delete` | `xcrun simctl delete`/`erase` and `simctl delete`/`erase` |
| `tmutil-delete-snapshots` | `tmutil deletelocalsnapshots` (deletes across all volumes) |
| `tmutil-thin-unbounded` | `tmutil thinlocalsnapshots` outside strict bounds (`mount == /`, literal integer `0 < bytes <= 50_000_000_000`, optional literal urgency `1` or `2`) |
| `safe-clean-env-override` | Setting `SAFE_CLEAN_STATE_DIR` or `SAFE_CLEAN_CONFIG_DIR` via inline assignments, `env`, `export`/`declare`, fish `set`, or `launchctl setenv` |
| `safe-clean-agent-apply` | Agent-invoked `safe-clean run --apply`, `safe-clean expire-refs --apply`, `safe-clean init-policy`, or `safe-scratch gc --apply` (`--dry-run` stays allowed) |
| `safe-clean-state-tamper` | Any `Write`, `Edit`, `NotebookEdit`, `Bash`, or `Monitor` mutation (`>`, `>>`, `tee`, `rm`, `mv`, `cp`, `ln`, `chmod`, `install`, `dd`, `truncate`, `sqlite3`, etc., with `os.path.realpath` symlink resolution) targeting `~/.config/safe-clean/**` or `~/.local/share/safe-clean/**` |
| `destructive-command-unparseable` / `destructive-guard-error` | Unparseable quoting on a command mentioning a guarded CLI, or any unexpected guard exception (fail-closed) |

**Bounded `ask` rules (trustable via `/dev-guard:trust`):**
- `tmutil-thin-snapshots` — `tmutil thinlocalsnapshots / <bytes> [<urgency>]` within bounds (`0 < bytes <= 50 GB`, urgency `1` or `2`). Resource-management threads can trust it with `/dev-guard:trust add tmutil-thin-snapshots --scope session`.
- `safe-clean-on-settle` — `safe-clean on-settle --apply ...` for orchestrator threads performing proof-verified settle-time cleanup (`/dev-guard:trust add safe-clean-on-settle --scope session`).

**Same-UID residual risk:** Because agents run under the same macOS UID as the user, an arbitrary interpreter invocation (for example `uv run python3 -c "..."`) outside guarded tools cannot be 100% prevented by command-line matching alone. `destructive_guard.py` closes accidental and tool-level bulk wipes and direct state tampering; `safe-clean`'s file-permission checks and fail-closed proofs bound blast radius.

**Note on `CC_SAFETY_NET_WORKTREE=1` and `git-branchless`:** `cc-safety-net` v2.12.7 (`dist/bin/core.js:2208-2210`) treats any `[include] path = ...` entry in `.git/config` — including the include added by `git-branchless` — as `recursiveSubmodules: true`, which disables worktree relaxation repo-wide. `dev-guard` does not work around or weaken `cc-safety-net`; raw `rm -rf` outside CWD stays fail-closed.

## Session Scratch Guard

PreToolUse & SessionEnd ownership guard (`hooks/scratch_guard.py`, wired into `tool-selection-guard.py` before RTK rewrite) for the `safe-scratch` CLI (`safe-clean` plugin):

- **Strict single-command parsing:** rejects shell metacharacters (`&`, `&&`, `||`, `;`, `|`, `$(`, `` ` ``, `\n`, `\r`, trailing `\`, `#`, `<(`, `>(`, `>`, `<`, `--`), inline `CLAUDE_CODE_SESSION_ID=`/`T3CODE_THREAD_ID=` overrides, wrappers, and caller-supplied `--cap-token`/`--session-id`/`--thread-id`/`--human`. Reconstructs canonically with `shlex.join(...)` and preserves all unchanged `tool_input` fields (`description`, `timeout`, `run_in_background`).
- **Two-step agent workflow:** agents run standalone `safe-scratch create <label>` in one Bash call, read the printed `id` and `path`, and use the literal path in subsequent calls (never `DIR=$(safe-scratch create ...)`).
- **Single-use capability tokens:** on `safe-scratch remove <id>` and `safe-scratch clean`, verifies ownership against `~/.local/share/safe-clean/scratch.db` (`PRAGMA user_version = 1`, `0700`/`0600`), upserts `sessions(ended_at=NULL)` (so `--resume` reactivates ownership), and mints a 30-second single-use 32-byte hex token in `capability_tokens`. `--cap-token` values are redacted before `dev-guard` audit logging.
- **SessionEnd lifecycle:** `tool-selection-guard.py --session-end` marks `active` entries for the ending session as `session_ended` and stamps `sessions.ended_at` (best-effort; files are not deleted during SessionEnd, and resumed sessions keeping `session_id` retain `remove`/`clean` ownership).

## Docker Session Attribution

Label-based PreToolUse guard (`hooks/docker_attribution.py`, wired into `tool-selection-guard.py` after `scratch_guard` and before `destructive_guard` and RTK rewrite):

- **Creation-time label splicing:** on direct single-command `docker run`, `docker create`, `docker build`, `docker buildx build`, `docker volume create`, `docker container run|create`, and `docker image build`, splices `--label dev-guard.session=<session_id>` immediately after the subcommand token (preserving original quoting and `$VAR` expansions like `-v "$PWD:/work"` and all unchanged `tool_input` fields) and upserts `sessions(ended_at=NULL)` in `scratch.db`. Child subagents share the parent `session_id`. Compound/piped creates without spoofing (e.g., `docker build . | tail -n 20`) pass through without label injection.
- **Anti-spoofing & daemon safety:** hard-blocks caller-supplied `dev-guard.session` labels (`--label`/`-l`), `--label-file`, inline `DOCKER_HOST=`/`DOCKER_CONTEXT=`/`DOCKER_CONFIG=`, and `-H`/`--host`/`-c`/`--context`/`--config` on attributed Docker create and delete commands.
- **Deletion-time verification:** sole allowlist gate for single-command literal `docker rm [-v]`, `docker container rm|remove`, `docker rmi`, `docker image rm|remove`, and `docker volume rm|remove` (compounds, wrappers, and `GUARD_BYPASS=1` stay hard-blocked by `destructive_guard.py`). Fails closed if `~/.config/safe-clean/policy.json` (`schema_version: 1`, `0700`/`0600`, non-empty `protected_docker_prefixes`) is missing/malformed, if any target matches protected prefixes/labels, if `docker inspect` (5s per-call / 10s total budget) fails or lacks an exact `dev-guard.session=<session_id>` match, if an image or volume is referenced by any running or stopped container (`docker ps -a`), or if `rm -v`/`-fv`/`--volumes=true` has an attached volume in `Mounts` that is unlabeled, protected, other-session, or referenced by another container. For container deletes, rewrites literal names/short IDs to verified immutable full `Id`s in `updatedInput` to prevent container-name swap TOCTOU (image tags are preserved so multi-tag untagging still works).
- **Indirect-creator limits:** containers, images, and volumes created indirectly by (1) `make`/`pytest` scripts, (2) `kind` clusters, or (3) `docker compose` do not receive `dev-guard.session` labels from PreToolUse; throwaway cluster workflows (including through `heavy.py`) continue to work via their own CLIs (`kind delete cluster`, `docker compose down` without `-v`), and leftover cruft is cleaned via `safe-clean run --kind docker --dry-run`.
- **Auto Mode `updatedInput` note:** creation-time label splicing returns `updatedInput` without `permissionDecision: "allow"` so `docker run`/`build` commands still pass through Claude Code's permission / Auto Mode classifier. Verify Auto Mode behavior manually after plugin reload.

## Trustable Rule Names

Users can trust these built-in ask-type rules with `/dev-guard:trust add <rule-name>`:

**Git safety rules (ask actions):**
- `stash-drop` — Destructive stash operations
- `config-global-write` — Global git config modifications
- `filter-repo` — History-rewriting git filter-repo
- `reflog-delete-expire` — Reflog delete/expire operations
- `remote-remove` — Removing a git remote
- `branch-from-local-main` — Branching from local main (may be stale)
- `branch-from-non-upstream` — Branching from non-upstream refs (stacking risk)
- `branch-needs-fetch` — Requires fetch before rebase (dynamic, matches current branch)
- `skip-env-bypass` — SKIP=/PREK_SKIP= selectively bypassing pre-commit/prek hooks

**oc/kubectl introspection rules (ask actions):**
- `oc-critical` — Critical resource modifications
- `oc-high` — High-risk resource modifications
- `oc-medium` — Medium-risk resource modifications

**Kill command guard rules (ask actions):**
- `kill-non-claude-process` — Killing processes that aren't known to be this Claude session's

**MCP guard rules (ask actions):**
- `fetchaller-fetch-mutating-call` — Mutating (`POST`) or custom-header/body calls to `fetchaller-mcp`'s `fetch` tool

**Destructive command guard rules (ask actions):**
- `tmutil-thin-snapshots` — Bounded APFS local snapshot thinning (`tmutil thinlocalsnapshots / <bytes> [<urgency>]`, `<= 50 GB`, urgency `1` or `2`)
- `safe-clean-on-settle` — Proof-verified settle-time cleanup (`safe-clean on-settle --apply`)

### Bypass Mechanisms

| Prefix | Scope | Use case |
|--------|-------|----------|
| `GUARD_BYPASS=1` | All Bash rules except `GIT_DENY_RULES`, `PMG_DENY_RULES`, and destructive/protected-state blocks | Override tool selection and ask rules; `GIT_DENY_RULES`, `PMG_DENY_RULES`, destructive bulk-wipe blocks, and `safe-clean-state-tamper` are always enforced — ask rules (e.g. `stash-drop`, `tmutil-thin-snapshots`) are bypassed |
| `ALLOW_FETCH=1` | URL rules (curl/wget only) | Fetch an authenticated URL after confirming alternatives |

## OMP Compatibility

Also ships an `omp-extension.ts` bridge (`package.json` declares it via `omp.extensions`) so
this plugin's hooks work under [OMP](https://omp.sh) too, by shelling out to the same
Python/shell scripts documented above, unchanged — no guard logic is reimplemented in
TypeScript. See [`OMP-COMPAT.md`](OMP-COMPAT.md) for the full tool-name/field-name mapping
table, MCP re-encoding details, and event mapping.

**Known limitation**: `SubagentStop` has no confirmed OMP event of its own — it's dispatched as
a best-effort approximation on every `agent_end` firing (the same event used for `Stop`), since
no OMP event distinguishes a subagent's completion from the main session's. This is a
quality/completeness control, not a security gate, so the approximation degrades usefulness in
the worst case, not safety.

## Author

wgordon17 - January 2026
