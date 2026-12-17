---
name: feature-delivery
description: Run a Jira Feature from plan to merged PRs across T3 Code threads. Use for "deliver feature PROJ-123", "orchestrate this feature", "feature status", or "resume feature".
allowed-tools: Read Write Edit Bash Agent Skill AskUserQuestion ToolSearch
---

# Feature Delivery

Orchestrate one Jira Feature from end-to-end planning through single-cycle worker threads, a pinned tracker thread, and a combined end-to-end test thread until all PRs are merged, backed by the deterministic `featctl` state and gate CLI. Requires T3 Code, `gh`, the `jira` CLI, and the `code-quality` and `jira` plugins.

## Activation

This skill runs only in a T3 Code thread that the operator intends to be the orchestrator for the feature. When activated for a feature, announce:

`Using feature-delivery to run <KEY>.`

## Entry points

| Entry point | Purpose |
|-------------|---------|
| `setup` | Resolve the workspace memory directory once, record the home pointer file, and create or verify the local profile. |
| `start <KEY>` | Initialize the feature directory, launch the tracker and e2e threads, draft the end-to-end feature plan and acceptance map, and start the pulse and digest schedules. |
| `breakdown` | Propose epics and stories from the approved feature plan, create approved Jira issues, and record the dependency graph in `state.json`. |
| `launch` | Dispatch ready single-cycle worker threads within configured caps and begin the orchestrator event loop. |
| `resume <KEY>` | Replace a lost or compacted orchestrator thread from `state.json`, `events.jsonl`, and the feature's Markdown records. |
| `status` | Print the current feature state, open needs, and pending decisions without launching new work. |
| `close` | Confirm all stories are done, prompt for final epic or feature closure, disable schedules, and archive feature threads. |
