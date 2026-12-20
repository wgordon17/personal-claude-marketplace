# State Layout and `featctl` CLI Reference

`featctl <command>` means `uv run --script <feature_dir>/bin/featctl.py <command>`. Before a feature has a launcher, run `uv run --script <skill_dir>/../../scripts/featctl.py <command>` (written as `featctl-plugin <command>`): omit `--key <KEY>` during `setup` (`home`, `profile check`, `jira show`, `voice collect`) and pass `--key <KEY>` during `start` up to `init`.

`state.json` is never edited by hand and never read whole by the tracker or the pulse. Every mutation runs through `featctl` under an exclusive file lock (`state.json.lock`) with atomic replacement.

## Directory layout

```text
<memory_dir>/feature-delivery/
├── profile.json                  local profile
├── voice-samples.md              operator's recent public PR comments, for tone
└── <KEY>/                        feature directory (absolute path)
    ├── state.json                machine state (schema_version 1)
    ├── events.jsonl              append-only event log
    ├── feature-plan.md           end-to-end plan, dependency and merge order
    ├── decisions.md              standing rulings above append-only log
    ├── acceptance-map.md         criterion -> e2e step -> PRs -> last result
    ├── tracker.html              last rendered tracker table
    ├── outbox/                   Slack DM text files and human-facing drafts
    ├── runs/<story>/             story plan.md and /swarm output
    ├── e2e/                      e2e runbook, manifests, and evidence
    └── bin/featctl.py            per-feature launcher
```

The absolute path of `<memory_dir>/feature-delivery` is stored in `~/.config/feature-delivery/home` (overridable via `FEATCTL_HOME_POINTER`). Global `--feature-dir <PATH>` or `--key <KEY>` (matching `^[A-Z][A-Z0-9]+-[0-9]+$`) selects the feature directory.

## Exit codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | Invalid input or invalid state file |
| `2` | A gate or safety check refused |
| `3` | Lock busy |
| `4` | An external tool failed (partial results kept) |

## Commands

| Command | Effect |
|---------|--------|
| `featctl home set <path>` / `featctl home show` | Write or print the home pointer file (`home set` requires an existing absolute directory) |
| `featctl init --title <T> [--kind feature\|epic]` | Create feature directory skeleton, `state.json`, empty `events.jsonl`, and `bin/featctl.py` |
| `featctl profile check` | Validate `profile.json` and print any missing or malformed fields |
| `featctl show [--story <K>] [--json]` | Print text summary (stories, PRs, open needs) or full state JSON |
| `featctl epic add <K> --title <T>` | Add an epic |
| `featctl story add <K> --epic <E> --title <T> --repo <R> [--dep <K>] [--base main\|story:<K>@<SHA>]` | Add a story (`--dep` may repeat) |
| `featctl story cycle <K> --kind plan\|plan-review\|build --status queued\|running\|done\|blocked [--thread <ID>] [--no-pr]` | Set story cycle (`--no-pr` only with `--kind build --status done`) |
| `featctl story plan <K> --file <PATH>` | Record the story's `plan_file` |
| `featctl story note <K> [--source status\|gate\|e2e\|nudge\|post] --text <T> [--link <LINK>]` | Set or clear (empty `--text`) a story note (`--link` may repeat) |
| `featctl story base <K> --base main\|story:<K>@<SHA>` | Update story base |
| `featctl story deps <K> [--dep <K2>]` | Replace story dependencies (`--dep` may repeat) |
| `featctl story drop <K>` | Remove a split or abandoned story (refused if PR, dependents, or open need exist) |
| `featctl story worktree <K> <PATH>` | Record `build_worktree` (absolute path) |
| `featctl pr add <K> --number <N> --branch <B> [--worktree <PATH>]` | Track a PR on a story |
| `featctl pr worktree <K> <N> <PATH>` | Set `worktree` on a tracked PR |
| `featctl pr cycle <K> <N> --kind pr-review\|post-ready\|restack --status queued\|running\|done\|blocked [--thread <ID>]` | Set PR cycle (`pr-review` running stamps `fix_head`) |
| `featctl pr handler <K> <N> watch\|orchestrator` | Set PR event handler |
| `featctl need add --ask <T> [--story <K>] [--until manual\|thread-question\|reply\|jira-status\|slack-reply] --link <LINK>` | Add an operator need (prints `N-<n>`) |
| `featctl need resolve <N-id>` | Mark a need resolved |
| `featctl watch add --repo <R> --number <N> [--overlaps <K>...]` | Add another person's PR to watch |
| `featctl watch remove --repo <R> --number <N>` | Remove a watched PR |
| `featctl watch note --repo <R> --number <N> --text <T>` | Set or clear watch note (<= 200 chars) |
| `featctl watch thread --repo <R> --number <N> --thread <ID>` | Set or clear `peer-review` thread id on a watch row |
| `featctl thread set orchestrator\|tracker\|e2e <ID>` | Record role thread id (`e2e` appends) |
| `featctl thread remove e2e <ID>` | Remove an `e2e` thread id |
| `featctl settings set <PATH> <VALUE>` | Update a setting under `settings` (JSON-parsed or string) |
| `featctl collect [--jira] [--slack] [--pr <REPO#N>] [--dry-run]` | Read external state, update `observed`, append events, print new events |
| `featctl threads observe --json '<list>'` | Record `{id, status, pending}` observations and emit thread events |
| `featctl events list [--unacked] [--handler watch\|orchestrator]` | List events |
| `featctl events show <E-id>` | Fetch live details for an event and print wrapped in `<untrusted-data>` |
| `featctl events ack <E-id>` | Acknowledge an event |
| `featctl jira show <K>` | Read one Jira issue and print wrapped in `<untrusted-data>` |
| `featctl next` | Print dispatchable cycles as JSON |
| `featctl gate ready <K> <N>` | Check if a draft PR is ready (exit 0 or 2) |
| `featctl gate merge-recommend <K> <N>` | Check if a ready PR is merge-ready (exit 0 or 2) |
| `featctl e2e record --heads <REPO#N=SHA>... --result pass\|fail --passed <A> --total <B>` | Record an e2e manifest (prints `M-<n>`) |
| `featctl pulse begin` | Acquire pulse lock (stale after 30 minutes) and print `{"token": "..."}` |
| `featctl pulse end --ok\|--error <T> [--token <TOK>]` | Release pulse lock (when token matches) and record outcome |
| `featctl pulse doorbell` | Evaluate and print doorbell JSON if triggered |
| `featctl render html [--min-interval-minutes <M>]` | Write `tracker.html` and print metadata JSON |
| `featctl render slack --kind needs\|digest` | Write Slack text to `outbox/` and print path/lines JSON |
| `featctl act pr-comment --repo <R> --number <N> --kind test\|bot-resume\|bot-review\|bot-approve\|bot-reply [--suite <S>] [--reply-kind review-comment\|issue-comment] [--in-reply-to <ID>] [--body-file <F>] [--dry-run]` | Post a checked PR comment or bot reply |
| `featctl act pr-ready --story <K> --number <N> [--dry-run]` | Mark a draft PR ready after live `gate ready` |
| `featctl act jira-move <K> --to in_progress\|done [--dry-run]` | Transition an operator-assigned Jira issue (`--to done` story-only) |
| `featctl act slack-dm (--file <F> \| --needs) [--dry-run]` | Send a Slack DM to the operator |
| `featctl check-outbound --file <F>` | Check an `outbox/` file for private data (exit 0 or 2) |
| `featctl decide add --class <CLASS> --question <Q> --answer <A> [--story <K>]` | Append an `impl` decision to `decisions.md` (prints `D-<n>`) |
| `featctl decide list [--pending]` | List decisions |
| `featctl decide ack <D-id>...` | Acknowledge decisions |
| `featctl voice collect [--limit <N>]` | Collect operator's recent public PR comments into `voice-samples.md` |

## Enumerations

- Story `cycle.kind`: `plan`, `plan-review`, `build`
- PR `cycle.kind`: `pr-review`, `post-ready`, `restack`
- `cycle.status`: `queued`, `running`, `done`, `blocked`
- `pr_state`: `none`, `draft`, `ready`, `merged`, `closed`
- `ci`: `none`, `running`, `green`, `red`
- `bot`: `none`, `commented`, `changes`, `approved`, `paused`
- `handler`: `watch`, `orchestrator`
- `base.kind`: `main`, `story` (with `key` and `at`)
- `e2e.rebuild`: `warm`, `cold`
- Manifest `result`: `pass`, `fail`
- Need `until`: `manual`, `thread-question`, `reply`, `jira-status`, `slack-reply`

## Typed `--link` forms

| Form | Example |
|------|---------|
| `jira:<KEY>` | `jira:DEMO-12` |
| `pr:<REPO>#<NUMBER>` | `pr:example-org/example-repo#7` |
| `pr-comment:<REPO>#<NUMBER>:<COMMENT_ID>` | `pr-comment:example-org/example-repo#7:1001` |
| `pr-review-comment:<REPO>#<NUMBER>:<COMMENT_ID>` | `pr-review-comment:example-org/example-repo#7:2002` |
| `thread:<ID>` | `thread:thread-1` |
| `slack:<CHANNEL>:<TS>` | `slack:C0123456:1700000000.000100` |

## Event types

| Type | Emitted when | De-duplication key |
|------|--------------|--------------------|
| `head-moved` | PR head SHA changes (including force-push) | repo, number, new SHA |
| `ci-red`, `ci-green` | Check rollup for current head reaches `red` or `green` | repo, number, SHA, state |
| `bot-changes`, `bot-commented`, `bot-approved`, `bot-paused` | Review-bot state on current head changes | repo, number, SHA, state (+ `bot_open_threads` for `bot-commented`) |
| `human-comment`, `human-review` | Comment or review by non-operator, non-bot human | comment or review id |
| `to-ready`, `to-draft`, `merged`, `closed`, `reopened` | PR state changes | repo, number, state, timestamp/SHA |
| `review-requested` | Operator's review requested on another person's PR | repo, number |
| `watch-moved`, `watch-merged` | Watched PR head or state changes | repo, number, SHA or state |
| `restack-needed` | Story `base.at` differs from parent head or parent PR merged | story, parent SHA |
| `heads-settled` | All tracked open PR heads unchanged for `settle_hours` and differ from newest manifest | sorted head set |
| `jira-status`, `acceptance-changed` | Issue status or feature/epic description hash changes | key, new value |
| `slack-message` | Slack reader returns an unseen message | channel, ts |
| `thread-stalled`, `thread-failed`, `question-waiting` | Active thread idle while running, failed, or pending request > 15m | event type, thread id, since |
| `need-aged` | Open need passes `need_age_dm_minutes` | need id |
| `unhandled` | `watch`-handled event stays unacked for `pulse.watch_timeout_minutes` | original event id |
