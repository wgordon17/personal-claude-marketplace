# Feature Plan: <KEY> — <Title>

## Outcome

What a user can do when the feature is done (from the Jira feature).

## End-to-end flow

1. Step 1 — delivered by `<STORY-1>`
2. Step 2 — delivered by `<STORY-2>`

## Epics and stories

| Key | Title | Repo | Depends on | Base | Merge order |
|-----|-------|------|------------|------|-------------|
| DEMO-11 | Example story | example-org/example-repo | — | main | 1 |

## Other people's work

PRs and tickets this feature depends on or collides with (these become `watch` rows).

## End-to-end test

One-paragraph description of the test environment.

- `e2e.settle_hours`: `2`
- `e2e.rebuild`: `warm`
- `e2e.auto_include_authors`: `[]`
- Operator-only stop points in the e2e runbook: list any step that only the operator may answer.

## Settings

- `caps.build`: `2`
- `caps.total`: `4`

Note: caps count this feature's threads only. When a second feature runs on the same machine, set each feature's caps so their sum fits the machine.

## Risks and open questions

- List initial risks and open questions here.
