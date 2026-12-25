# OSAC Jira Conventions

Point-in-time snapshot of OSAC project conventions (verified 2026-07-27). These are
observed patterns from live cards, not enforced schema — Jira does not prevent deviation.

## Issue Type Hierarchy

OSAC uses a multi-level hierarchy:

```
Outcome (level 3)
└── Feature (level 2)
    └── Epic (level 1)
        └── Story / Task / Bug / Weakness / Vulnerability (level 0)
            └── Sub-task (level -1, rarely used)
```

In practice, most OSAC work uses the Epic → Story/Task/Bug levels.

**Issue types in OSAC:**
- **Epic** — Feature-level work items with structured description template, tracked across sprints
- **Feature** — Capability or well-defined set of functionality spanning multiple teams/releases (hierarchy level 2, above Epic)
- **Outcome** — Organizational objective focused on a measurable outcome (hierarchy level 3, above Feature)
- **Story** — Scoped implementation work under an Epic — terse prose description
- **Task** — Engineering/operational work without a user story framing
- **Bug** — Defects
- **Sub-task** — Rarely used; child of Story/Task
- **Weakness** — Product Security: known security weaknesses for remediation tracking
- **Vulnerability** — Product Security: CVE-based vulnerabilities from manifest data

**Epic Link:** Stories, Tasks, and Bugs are linked to their parent Epic by passing the epic key as `parent` to `createJiraIssue`.

## Status Workflows

All issue types in OSAC share a single simplified workflow (verified 2026-05-05 via
transition lookups on OSAC-354, OSAC-2, OSAC-75):

```
New → Refinement → In Progress → Closed
```

| Status | statusCategory | Transition ID |
|--------|----------------|---------------|
| New | To Do | 51 |
| Refinement | To Do | 61 |
| In Progress | In Progress | 31 |
| Closed | Done | 41 |

All transitions are global — any status can transition to any other status. This is a
significant simplification from the old MGMT project which had separate workflows for
Epics (7 states), Tasks/Stories (5 states), and Bugs (Bugzilla-legacy, 8 states).

**Cross-project tip:** Use `statusCategory` in JQL for cross-project queries to avoid workflow-specific status names:
```jql
statusCategory = "To Do"
statusCategory = "In Progress"
statusCategory = Done
```

Use `listJiraIssueTransitions` to discover valid transitions before calling `transitionJiraIssue`.

## Description Templates

### Epic Template

Structured multi-section format. Sections in order:

| Section | Required? | Description |
|---------|-----------|-------------|
| Summary | Yes | 1-3 sentences: what it does, for whom, why. State scope boundary |
| Use Cases | Yes | Persona-prefixed bullets: "As a [Role], I want [action] so that [benefit]" |
| Capabilities | Yes | Bold sub-headers with colons grouping related bullet lists |
| Implementation Notes | Recommended | Technical design: architecture, constraints, integration points |
| Scope | Optional | In Scope / Out of Scope lists (prevents scope creep) |
| Deliverables | Optional | Concrete outputs (scripts, docs, configs) |

**Acceptable section variants observed in practice:** "Motivation" as alternative to expanded
Summary, "User Stories" as variant of "Use Cases", "Goals/Non-Goals" as variant of
"Scope/Out of Scope", "Current Pain Points" for problem statements.

```markdown
## Summary

[1-3 sentences: what the feature does, for whom, and why. Reference industry
analogues if applicable (AWS, Azure, GCP patterns). State scope boundary.]

## Use Cases

- As a [Role], I want [action] so that [benefit]
- As a [Role], I want [action]
[4-8 bullets, most common use cases first, admin/edge cases last]

## Capabilities

**[Sub-Feature A]:**

- Capability 1
- Capability 2
- Capability 3

**[Sub-Feature B]:**

- Capability 4
- Capability 5
[2-5 groups of 3-8 capabilities each]

## Implementation Notes

**[Aspect A]:**

- Technical detail 1
- Technical detail 2

**[Aspect B]:**

- Technical detail 3
[Architecture, technology choices, data model, integration points]

## Scope
*(optional — include when scope boundaries need to be explicit)*

**In Scope:**

- Item 1
- Item 2

**Out of Scope:**

- Item 1 (brief reason)
- Item 2 (brief reason)

## Deliverables
*(optional — include when concrete outputs are expected)*

- Deliverable 1
- Deliverable 2
```

**Formatting rules:**
- Bold sub-headers with colons for Capabilities and Implementation Notes groupings
- Persona-prefixed bullets for Use Cases ("As a [Role], I want...")
- 4-8 use cases per Epic, most common first
- 2-5 capability sub-feature groups, 3-8 bullets each

### Task Template

Plain prose with contextual background. Keep it concise:

```markdown
Brief description of what needs to be done and why.

Background context (1-2 sentences if needed).

Any relevant links or references.
```

### Story Template

Stories under OSAC Epics are scoped implementation units described in prose —
functionally identical to the Task template:

```markdown
[What this story covers in the context of its parent Epic].
[Scope: which repo, which components, which files].
```

### Bug Template

```markdown
## How to reproduce

1. Step 1
2. Step 2
3. Observe the issue

## Expectations

What should happen instead.

## Root cause
*(optional but encouraged)*

[Technical analysis of why the bug occurs. Name specific functions, patterns.]

## Fix
*(optional but encouraged)*

[Proposed solution approach. Reference existing patterns or PRs.]

## Component versions

- Component A: version
- Component B: version
```

Always pass `contentFormat: "markdown"` for description fields in MCP write operations.
See `jira/references/jira-formatting.md` for markdown guidance.

## Title Conventions

| Type | Pattern | Example |
|------|---------|---------|
| Epic | Noun phrase (feature area) | "VM Instance Types" |
| Task | Action + subject | "Fix unsafe CEL interpolation in describe command" |
| Story | Action + scope | "Rename fulfillment-cli to osac in fulfillment-service repo" |
| Bug | Problem statement | "Public API Update without FieldMask silently clears optional fields" |

## Sprint, Labels, and Defaults

### Sprint

- **Naming pattern:** each team has its own board and sprint names, e.g. `Storage-2612` on
  board 15735 or `VMaaS Sprint 6` on board 15652. Read the active sprint from one of the
  team's issues.
- **Custom field:** `customfield_10020` (use the custom field ID or `sprint in openSprints()` in JQL)
- **Assignment:** find the board's active sprint with `listJiraBoardSprints` (`boardId`,
  `state: "active"`). Pass its numeric ID as `assignToSprint` on `createJiraIssue`, or call
  `transitionJiraIssue` with `sprintId: "<sprint-id>"` for an existing issue. Omit for
  backlog items.

### Labels

| Label | Usage |
|-------|-------|
| `gori-ga` | GORI GA feature track |
| `vmaas` | VmaaS feature track |
| `vmaas-gori` | Combined VmaaS+GORI feature track |
| `mvp` | MVP milestone tracking |
| `backlog` | Backlog items (lower-priority) |
| `demo-summit` | Summit demo milestone |

Label usage is inconsistent in practice — most OSAC issues carry no label at all. A
spot-check of the 15 most recently created issues (verified 2026-07-27) found only 2 with
the `OSAC` label; the rest were unlabeled or used unrelated labels (`jira-autofix`,
`e2e-demo`, `bootstrap`, `jira-triage-not-fixable`). The `OSAC` label is not a required
convention for issue creation.

### Required Fields

Jira's create screen does not enforce these, but the team does (verified 2026-12-14).
Set them through the `fields` list on `createJiraIssue` or `editJiraIssue`; the server
resolves names, and a wrong value is rejected with the valid choices.

**Every issue:**

| Field | How to set it |
|-------|---------------|
| Team | `{"name": "Team", "value": {"name": "OSAC-Storage"}}`, using a team name from the table below |
| Component | `{"name": "Components", "value": [{"name": "Storage"}]}`, the same as the parent Feature's. `listJiraProjectComponents` lists them. |
| Parent | The Epic the work belongs to, if it is still open, as the `parent` input |

**Bugs also need:**

| Field | How to set it |
|-------|---------------|
| Severity | `{"name": "Severity", "value": {"name": "Moderate"}}`. Critical: major outage, data loss, or a core service down. Important: key functionality broken. Moderate: core functionality still works. Low: minor or cosmetic. Informational: not really a defect. |
| Affects versions | `{"name": "Affects versions", "value": [{"name": "0.6"}]}`, the release where the bug was seen. `getJiraProjectVersions` lists them. File one bug per affected version. |

If Team, Component, Severity, or Affects versions is unclear, ask for it before creating the issue.
Do not guess, and do not copy the parent's Fix Version into Affects versions.

**In Progress** issues need an assignee. **In Progress** Features and Epics also need a Fix Version.

Team IDs, for JQL (`"Team[Team]" = <id>`) and for matching what `getJiraIssue` returns:

| Team | UUID |
|------|------|
| OSAC-Storage | `79daf97e-198e-43e4-b2a8-00925442bcd2` |
| OSAC-Infrastructure | `683a4065-b74b-4e79-b57e-effdea29b508` |
| OSAC-Core | `ab57b451-a878-4901-aee7-6a0e40e6c594` |
| OSAC-Connectivity & Fabric | `a63c4ba4-a73c-41ea-a397-0a4020253953` |
| OSAC-UI | `b2085ca5-d82c-4751-801f-45c921840840` |
| OSAC-VMaaS | `fb86f568-c9c8-4a18-9b55-7e270ac40278` |
| Osac-Caas | `b29325e5-601a-4d53-b84b-0170920db548` |

### Field Defaults

Fields below are not set unless specifically requested; exceptions noted in the table.

| Field | Status |
|-------|--------|
| Priority | Leave unset on bugs; the Team Lead sets it, along with the target sprint |
| fixVersions | The release the work is planned for, not where a bug was found |
| Story Points | Not used (`customfield_10028` present but empty) |
| Security Level | Not set |
| Due Date | Sometimes set — lightweight, not enforced |

### Closing Bugs

The person who fixes a bug does not close it. Someone else verifies and closes it.

### Self-Assignment Rule

Always assign newly created OSAC issues to the current user via `assignee: {"id": "<account-id>"}`
(account ID captured from `atlassianUserInfo` at session start).

**Exception:** leave a Bug unassigned when the user asks for that or is not the one fixing it.
Team must be set, so its Team Lead can route the bug.

| Scenario | Risk |
|----------|------|
| Unassigned card in backlog | Another developer picks it up, duplicating in-progress work |
| Unassigned card in sprint | Team sees unclaimed work, starts working on it independently |
| Assigned to Project Lead (Jira default) | Wrong owner — lead gets noise, actual worker has no card |

The `assignee` field is the ownership signal in Jira — it tells the team who is actively
responsible for the work. The `reporter` field (set automatically to the API caller) only
indicates who created the card, not who is working on it.

## Custom Field IDs

These IDs are point-in-time snapshots (verified 2026-05-05). Use `getJiraIssueTypeMetaWithFields`
to discover additional custom fields or verify IDs at runtime — Jira admins can remap custom
fields server-side.

| Field | Custom Field ID | Notes |
|-------|-----------------|-------|
| Epic Link | `customfield_10014` | Legacy; set the epic as `parent` instead |
| Epic Name (Epic type only) | `customfield_10011` | Set in the `createJiraIssue` `fields` list |
| Team | `customfield_10001` | Required on every issue; set by team name, returned with its UUID |
| Sprint | `customfield_10020` | Sprint assignment |
| Story Points | `customfield_10028` | Present but unused in OSAC |
| Blocked | `customfield_10517` | Select: True/False (default: False) |
| Blocked Reason | `customfield_10483` | Text field, has default |
| Severity | `customfield_10840` | Select: Critical/Important/Moderate/Low/Informational |
| Release Blocker | `customfield_10847` | Select: Approved/Proposed/Rejected |

## OSAC Project Coordinates

| Coordinate | Value |
|-----------|-------|
| Project key | `OSAC` |
| Project name | Open Sovereign AI Cloud Platform |
| Board ID | One per team; see Sprint above |
| Instance | `redhat.atlassian.net` |
