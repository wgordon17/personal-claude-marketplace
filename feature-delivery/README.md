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
