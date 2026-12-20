# Feature Delivery

Run a Jira Feature from end-to-end plan to merged PRs across T3 Code threads using one orchestrator thread, single-cycle worker threads, a pinned tracker thread, and a combined end-to-end test thread. All shared state, event de-duplication, readiness gates, and tracker rendering are handled deterministically by the `featctl` CLI. Everything workspace-specific comes from a local profile stored outside any repository.

## Requirements

- T3 Code (for multi-thread orchestration, schedules, and inline tracker rendering)
- `uv` (to run the `featctl` CLI script)
- `gh` CLI (authenticated for GitHub PR and check inspection)
- `jira` CLI (for reading and transitioning Jira issues)
- `code-quality` and `jira` plugins from this marketplace

## Install

```bash
claude plugin install feature-delivery@personal-claude-marketplace
```

## Privacy

This plugin ships only generic templates and a placeholder profile example. Your local profile, voice samples, per-feature state, event logs, and decision records live solely in your workspace memory directory outside any git repository.

## Setup

Run `/feature-delivery:feature-delivery setup` once per workspace. It verifies that `code-quality` and `jira` are enabled, locates your workspace memory directory, asks for your GitHub login, T3 base URL and project/model selections, repository paths and forks, review-bot settings, Jira configuration, Slack commands, and pulse cadence, and writes:

- the local profile at `<memory_dir>/feature-delivery/profile.json` (mode `0600`), and
- the home pointer file at `~/.config/feature-delivery/home` (overridable via `FEATCTL_HOME_POINTER`).

## Running a feature

1. `start <KEY>` initializes `<memory_dir>/feature-delivery/<KEY>/`, drafts `feature-plan.md`, `acceptance-map.md`, and `decisions.md` with you, and records existing epics and stories.
2. `breakdown` proposes missing epics and stories, creates approved Jira issues (when Jira write access is enabled), and records the dependency graph.
3. `launch` creates the pinned tracker thread, the e2e thread, and the `pulse` and `digest` schedules, then dispatches ready worker threads. From here the orchestrator runs on its own, waking on doorbells, worker completions, and your replies.
4. `status` prints a short summary and the tracker link without launching new work.
5. `resume <KEY>` replaces a lost or compacted orchestrator thread from `state.json`, `events.jsonl`, and the feature's Markdown files.
6. `close` disables the schedules, settles worker and e2e threads, removes clean feature worktrees, and prompts for final epic/feature closure.

## What runs

| Role | Count | What it does |
|------|-------|--------------|
| Orchestrator | 1 per feature | Runs the wake loop, answers `impl` questions, dispatches workers, and raises operator needs |
| Workers | 1 per active cycle (within `caps.build` and `caps.total`) | Single-cycle threads for `plan`, `plan-review`, `build`, `pr-review`, `post-ready`, `restack`, and `peer-review` |
| Tracker | 1 per feature (pinned) | Displays the rendered static HTML status table |
| E2E | 1 per feature | Maintains the combined end-to-end runbook and runs tests as PR heads settle |
| Pulse & Digest | 2 scheduled tasks per feature | `pulse` polls GitHub, Slack, and threads and rings the orchestrator doorbell; `digest` polls Jira and Slack (`collect --jira --slack`) and sends the daily digest and pulse-health summary |

## The tracker

The tracker renders `tracker.html` as a static table showing epics, stories, tracked PRs, cycle states, CI/review-bot/human feedback status, e2e pills, and open needs. E2E pills show `pass`, `fail`, `stale` (when a PR head moved after the last run), or `—`, and `merge ✓` appears when `featctl gate merge-recommend` passes. All thread links open in a new tab at the profile's configured `t3.base_url`.

## Authority

Actions fall into three groups: automatic actions (pushing to your fork, opening draft PRs, marking your own PR ready when `featctl gate ready` passes, posting `/test` or bot commands via `featctl act pr-comment`, transitioning your own Jira issues via `featctl act jira-move`, and sending you Slack DMs via `featctl act slack-dm`), operator-approved actions (replying to human reviewers or commenting on someone else's PR, which require your explicit `AskUserQuestion` approval of the exact text), and actions that are never performed (pushing to someone else's branch, editing someone else's Jira issue, merging or enqueueing a merge, or posting in any Slack channel). See [authority.md](skills/feature-delivery/references/authority.md) for the full table and rules.

## Limits

- The authority rules are written instructions to agents, not platform-enforced permissions.
- Orchestration requires T3 Code (`t3_thread_launch`, `t3_thread_send`, `schedule_task`, and `html_render`).
- Slack monitoring requires a workspace-side reader wrapper configured in `profile.json`.
- Jira write access cannot be verified during `setup` without mutating an issue; the first `featctl act jira-move` run proves it.
- Thread caps (`caps.build` and `caps.total`) are enforced per feature, not across multiple features on the same machine.
- One PR per story; a story too large for one PR must be split into smaller stories.
- `code-quality` skills run unchanged, so a `plan` thread writes its plan where that skill puts it and copies it into the feature directory, and a `build` thread's `/swarm` updates the memory files of the checkout it runs in.

## Development

Run the plugin test suite with:

```bash
uv run pytest feature-delivery/tests
```

Environment variables recognized by `featctl` and its tests:

- `FEATCTL_NOW`: ISO-8601 UTC timestamp override for deterministic clock testing.
- `FEATCTL_PLUGIN_ROOT`: Override path to the `feature-delivery` plugin root.
- `FEATCTL_HOME_POINTER`: Override path to the home pointer file (default `~/.config/feature-delivery/home`).
- `FEATCTL_LOCK_TIMEOUT`: Seconds to wait for `state.json.lock` before exiting with code `3`.
- `FEATCTL_PRIVATE_DENYLIST`: Path to a local newline-delimited denylist file checked by `test_fd_no_private_literals.py`.
