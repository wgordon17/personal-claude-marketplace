---
name: feature-delivery
description: Run a Jira Feature from plan to merged PRs across T3 Code threads. Use for "deliver feature PROJ-123", "orchestrate this feature", "feature status", or "resume feature".
allowed-tools: Read Write Edit Bash Agent Skill AskUserQuestion ToolSearch
---

# Feature Delivery

Orchestrate one Jira Feature from end-to-end planning through single-cycle worker threads, a pinned tracker thread, and a combined end-to-end test thread until all PRs are merged, backed by the deterministic `featctl` state and gate CLI. Requires T3 Code, `gh`, the `jira` CLI, and the `code-quality` and `jira` plugins.

In this skill, `featctl <command>` means `uv run --script <feature_dir>/bin/featctl.py <command>`, and `featctl-plugin <command>` means `uv run --script <skill_dir>/../../scripts/featctl.py --key <KEY> <command>`. T3 tools (`t3_thread_launch`, `t3_thread_update`, `t3_thread_list`, `t3_thread_organize`, `t3_thread_send`, `schedule_task`, `list_scheduled_tasks`, `delete_scheduled_task`) are loaded with `ToolSearch` before calling them.

## Ground rules

1. Authority is the table in [authority.md](references/authority.md); never cross it.
2. Shared state changes only through `featctl` ([state-and-cli.md](references/state-and-cli.md)).
3. Threads exchange ids (`E-<n>`, `N-<n>`, `D-<n>`, `M-<n>`), never raw quoted outside text.
4. One cycle per worker thread; never continue a worker into a second cycle.
5. Every message sent to another thread uses queue mode.

## Activation

Before anything else, load `t3_thread_launch` with `ToolSearch`. If it is not available, tell the operator that this skill requires a T3 Code thread and stop. When activated for a feature, announce:

`Using feature-delivery to run <KEY>.`

## Entry points

| Entry point | Purpose |
|-------------|---------|
| `setup` | Resolve the workspace memory directory once, record the home pointer file, and create or verify the local profile. |
| `start <KEY>` | Initialize the feature directory, draft `feature-plan.md`, `acceptance-map.md`, and `decisions.md`, and record existing epics, stories, and watched work. |
| `breakdown` | Propose epics and stories from the approved feature plan, create approved Jira issues, and record the dependency graph in `state.json`. |
| `launch` | Launch the tracker and e2e threads, create the pulse and digest schedules, and enter the orchestrator event loop (dispatching ready single-cycle worker threads within configured caps). |
| `resume <KEY>` | Replace a lost or compacted orchestrator thread from `state.json`, `events.jsonl`, and the feature's Markdown records. |
| `status` | Print the current feature state, open needs, and pending decisions without launching new work. |
| `close` | Confirm all stories are done, prompt for final epic or feature closure, disable schedules, and archive feature threads. |

### `setup`

Follow [setup-and-profile.md](references/setup-and-profile.md).

### `start <KEY>`

1. Until `init` writes the launcher, use `featctl-plugin`. If the home pointer is missing, tell the operator to run `setup` first and stop. Run `featctl-plugin profile check`.
2. Read the feature via `featctl-plugin jira show <KEY>` (never raw `jira issue view --raw`). List direct children with `jira issue list -p <jira.project> -q 'parent = <KEY>' --plain --columns key,type,status,assignee --paginate 0:100` (if `<KEY>` is a Feature, also query each Epic's stories, falling back to `"Parent Link"` / `"Epic Link"` on non-Cloud Jira), read each issue's criteria via `featctl-plugin jira show <CHILD>`, and read linked documents. If the feature cannot be read, set `jira.access` to `"none"` in `profile.json`, tell the operator, and stop.
3. Run `featctl-plugin init --title "<feature title>"` (add `--kind epic` when the root issue is an Epic). From here on, `featctl` is `<feature_dir>/bin/featctl.py`. Rename this thread to `<KEY> orchestrator` with `t3_thread_update`, discover its id via `t3_thread_list` (`titleContains`), and run `featctl thread set orchestrator <id>`.
4. Draft `feature-plan.md`, `acceptance-map.md`, and `decisions.md` from [feature-plan-template.md](references/feature-plan-template.md), [acceptance-map-template.md](references/acceptance-map-template.md), and [decisions-template.md](references/decisions-template.md) with the operator using `AskUserQuestion` (copy criteria verbatim into the first three columns of `acceptance-map.md`; ask e2e settings and caps and record them with `featctl settings set` for `caps.build`, `caps.total`, `e2e.settle_hours`, `e2e.rebuild`, and `e2e.auto_include_authors`).
5. Record existing epics and operator-assigned stories with `featctl epic add` and `featctl story add`; record other people's work as `watch` rows or in "Other people's work".

### `breakdown`

Propose missing epics, stories, and tasks (each story small enough for one plan). Before `launch`, ask approval with `AskUserQuestion`; after `launch`, write the proposal to `outbox/breakdown-<n>.md` and raise a `manual` need naming that file per [orchestrator-loop.md](references/orchestrator-loop.md). When `jira.access` is `"rw"`, create approved issues via the workspace's Jira skill or the `jira` plugin (with `create_defaults`), update `feature-plan.md`, and record them with `featctl epic add` and `featctl story add`; otherwise leave the list in `outbox/breakdown-<n>.md` and raise a need asking the operator to create them.

### `launch`

1. Launch `<KEY> tracker` (`models.tracker`, `t3.feature_project_id`, `root` workspace, `clientRequestId: "<KEY>-tracker"`), pin it with `t3_thread_organize`, and run `featctl thread set tracker <id>`.
2. Launch `<KEY> e2e` (`models.e2e`, `t3.feature_project_id`, `root` workspace, `clientRequestId: "<KEY>-e2e"`) and run `featctl thread set e2e <id>`.
3. Launch a helper thread with `models.pulse` in `t3.feature_project_id` to call `schedule_task` for `<KEY> pulse` (`interval`, `everyMs: pulse.every_minutes * 60000`, `clientRequestId: "<KEY>-pulse"`, `bindToCurrentThread: false`) and `<KEY> digest` (`fixed_time` at `pulse.digest_time` on `pulse.digest_weekdays`, `clientRequestId: "<KEY>-digest"`, `bindToCurrentThread: false`), report both ids, and archive itself.
4. Run `featctl collect --jira --slack`, `featctl render html`, and send the tracker its first refresh message.
5. Run the loop in [orchestrator-loop.md](references/orchestrator-loop.md).

### On every later wake

Follow [orchestrator-loop.md](references/orchestrator-loop.md).

### `resume <KEY>`, `status`, and `close`

Start each by resolving `<home>` with `uv run --script <skill_dir>/../../scripts/featctl.py home show`; `<feature_dir>` is `<home>/<KEY>`.

- `resume <KEY>`: run `featctl profile check`; read previous `threads.orchestrator` from `featctl show --json` BEFORE renaming; rename this thread to `<KEY> orchestrator-resume-<short timestamp>`, discover its id via `t3_thread_list`, confirm it differs from the previous orchestrator id, settle/archive the previous orchestrator thread with `t3_thread_organize`, rename this thread to `<KEY> orchestrator`, and run `featctl thread set orchestrator <new_id>`. Read `feature-plan.md`, `Standing rulings` in `decisions.md`, unacknowledged events, and `featctl next`, then summarize in-flight work in two lines.
- `status`: run `featctl collect` and `featctl render html`, then reply with at most ten lines and the tracker thread link.
- `close`: only when all story PRs are merged or the operator says to stop. Find `<KEY> pulse` and `<KEY> digest` via `list_scheduled_tasks` and delete them with `delete_scheduled_task`; settle worker and e2e threads; remove clean feature worktrees (`git -C <repo_path> worktree remove <path>`) and report dirty ones; leave the tracker thread for the operator; raise needs proposing epic/feature closure; write a final summary; run the workspace's session-end command if available.

## References

| File | When to read |
|------|--------------|
| [authority.md](references/authority.md) | Always: action authority table, approval flow, untrusted data wrapper, forbidden commands |
| [setup-and-profile.md](references/setup-and-profile.md) | During `setup` to initialize `<memory_dir>/feature-delivery/profile.json` |
| [profile.example.json](references/profile.example.json) | Template copied during `setup` |
| [state-and-cli.md](references/state-and-cli.md) | Reference for directory layout, `featctl` commands, exit codes, enumerations, and events |
| [orchestrator-loop.md](references/orchestrator-loop.md) | On every wake after `launch`, worker dispatch, event handling, and need resolution |
| [feature-plan-template.md](references/feature-plan-template.md) | During `start` when drafting `feature-plan.md` |
| [acceptance-map-template.md](references/acceptance-map-template.md) | During `start` when initializing `acceptance-map.md` |
| [decisions-template.md](references/decisions-template.md) | During `start` when initializing `decisions.md` |
| [placeholders.md](references/placeholders.md) | Before filling any brief or schedule template |
| [brief-planning.md](references/brief-planning.md) | When launching a `plan` worker thread |
| [brief-plan-review.md](references/brief-plan-review.md) | When launching a `plan-review` worker thread |
| [brief-build.md](references/brief-build.md) | When launching a `build` worker thread |
| [brief-pr-review.md](references/brief-pr-review.md) | When launching a `pr-review` worker thread |
| [brief-post-ready.md](references/brief-post-ready.md) | When launching a `post-ready` worker thread |
| [brief-restack.md](references/brief-restack.md) | When launching a `restack` worker thread |
| [brief-peer-review.md](references/brief-peer-review.md) | When launching a `peer-review` worker thread |
| [brief-e2e.md](references/brief-e2e.md) | When launching the `<KEY> e2e` thread |
| [brief-tracker.md](references/brief-tracker.md) | When launching `<KEY> tracker` and sending refresh messages |
| [schedule-pulse.md](references/schedule-pulse.md) | When registering the `<KEY> pulse` scheduled task |
| [schedule-digest.md](references/schedule-digest.md) | When registering the `<KEY> digest` scheduled task |
| [slack-format.md](references/slack-format.md) | When writing suggested Slack replies into `outbox/` |
