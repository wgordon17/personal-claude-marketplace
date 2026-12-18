# Setup and Local Profile

This document covers the `setup` entry point. T3 tools (`t3_environment_read`, `t3_project_list`, `orchestrator_capabilities`) are loaded with `ToolSearch` before calling them. In this document, `featctl-plugin <command>` means `uv run --script <skill_dir>/../../scripts/featctl.py <command>` (it needs no feature directory for `home`, `profile check`, `jira show`, and `voice collect`).

## Numbered setup steps

0. Confirm that the `code-quality` and `jira` plugins are enabled at user scope by running `CLAUDECODE="" claude plugin list`, because worker threads run in other projects and call their skills. Stop and tell the operator when either is not enabled.
1. Find the workspace memory directory: take the first `worktree` line of `git worktree list --porcelain` as the main worktree, then check `hack/`, `.local/`, `scratch/`, and `.dev/` in that order and accept the first directory that holds at least two of `PROJECT.md`, `TODO.md`, `SESSIONS.md`, `NEXT.md`, and `LESSONS.md`. If none qualifies, ask the operator for the directory with `AskUserQuestion`. Never create a memory directory.
2. Create `<memory_dir>/feature-delivery/` with mode `0700` (`chmod 700`), copy [profile.example.json](profile.example.json) there as `profile.json` with mode `0600` (`chmod 600`), and record the directory with:
   `featctl-plugin home set <memory_dir>/feature-delivery`
3. Fill each field of `profile.json` using the table below.
4. Jira probe: run `featctl-plugin jira show <KEY>` on the feature (wrapped in `<untrusted-data>`, never raw `jira issue view --raw`). On success write `"rw"` into `jira.access` in `profile.json`; on failure write `"none"`. Write access cannot be checked without writing: the first time `featctl act jira-move` is refused by Jira, the orchestrator edits `jira.access` to `"ro"` and raises a need.
5. Slack probe, only with the operator's yes: write one line (`smoke test`) to a file under `<memory_dir>/feature-delivery/outbox/` and run `slack.dm_command` on it, then remove the test file.
5a. Slack reader, when the workspace has one: with the operator, write two small wrapper scripts in `<memory_dir>/feature-delivery/` that call the workspace's own reader and meet the contract below. Show him both scripts before recording them in `profile.json`. When no Slack reader is installed, leave `slack.search_command` and `slack.read_command` as `null`.
6. Run `featctl-plugin profile check` until it prints nothing (exit 0), then run `featctl-plugin voice collect`.

`profile.json` and everything under `<memory_dir>/feature-delivery/` stay out of every repository.

## Profile fields

| Field | Source |
|-------|--------|
| `operator.github_login` | `gh api user` (`login` field) |
| `operator.display_name` | Assignee shown by `featctl-plugin jira show <KEY>` on an issue assigned to him |
| `t3.base_url` | Asked from the operator (the HTTPS address he opens T3 at) |
| `t3.environment_id` | `t3_environment_read` |
| `t3.feature_project_id`, `t3.projects` | `t3_project_list`, matched to each repo's path (`workspace` and `base_ref`, e.g. `upstream/main`) |
| `repos` | Operator and each checkout's `git remote -v` (`upstream` names the repo, `origin` the fork); also confirm `gh repo set-default <upstream repo>` in each checkout so `/code-quality:pr-review` matches upstream PR URLs |
| `review_bot` | `login`, `resume`, `review`, `approve`, and `paused_marker` asked from the operator |
| `ci.ignore_checks` | Substrings of check names to ignore, asked from the operator |
| `jira.base_url`, `jira.project`, `jira.statuses`, `jira.done_resolution`, `jira.create_defaults` | Asked from the operator or read from one of his issues |
| `slack.dm_command`, `slack.archive_base` | Asked from the operator (`dm_command` is an argv list containing `{file}` once) |
| `slack.search_command`, `slack.read_command` | Per step 5a (`null` when there is no Slack reader) |
| `models` | Chosen with `orchestrator_capabilities` for `orchestrator`, `worker`, `tracker`, `pulse`, and `e2e`, and confirmed by the operator |
| `pulse` | Asked from the operator; defaults are `every_minutes: 20`, `digest_time: "09:00"`, `digest_weekdays: [1, 2, 3, 4, 5]`, `watch_timeout_minutes: 60` |
| `private_denylist_path` | Asked from the operator (`null` or path to a local newline-delimited denylist file) |

## Slack reader contract

- `slack.search_command`: argv list containing `{since}` once (replaced by a UTC ISO-8601 timestamp). Prints a JSON array of `{"channel": "<id>", "ts": "<seconds.micros>", "thread_ts": "<ts of first message in thread>", "from_operator": <bool>}` (`thread_ts` is optional and defaults to `ts`) for messages since `{since}` that mention the operator or feature key or belong to threads he has taken part in.
- `slack.read_command`: `null` or an argv list containing `{channel}` and `{ts}` once each. Prints one message's plain text.
