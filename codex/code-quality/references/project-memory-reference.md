# Project Memory Reference

> **Cross-reference note:** This file is referenced by multiple skills and commands. When editing, check all consumers.
> Consumers — Skills: swarm (+ references), speculative, unfuck, map-reduce, incremental-planning, deep-research, index-repo,
> roadmap, pr-review, plan-review, quality-gate, bug-investigation, file-audit, fix, summarize, test-plan. Commands: session-start, session-end, review-project. Cross-plugin: dev-guard/hooks/decision-persistence.py, dev-guard/hooks/stop-hook.py.

Canonical definitions for project memory conventions. All memory-aware skills and commands in this plugin reference
this file. Do not maintain ad-hoc memory conventions elsewhere — point here.

---

## Directory Detection

1. **Find the main checkout:** the first path that `git worktree list --porcelain` prints is `{main_worktree_path}`. Outside a Git repository, use the current folder.
2. **Find the memory folder:** take the first of `hack/`, `.local/`, `scratch/` and `.dev/` in `{main_worktree_path}`, else in the workspace, that holds at least 2 of `PROJECT.md`, `TODO.md`, `SESSIONS.md`, `NEXT.md` and `LESSONS.md`. Many projects use `hack/` for scripts, so the folder's name alone is not enough. This is `{memory_dir}`.
3. **Read** the folders in both places if both exist, `{main_worktree_path}` first. It holds the project's history; the workspace's folder only adds newer notes of this branch and never replaces it.
4. **Write** to the main checkout's folder if `test -w` says that you can. If not, or if the write is refused, don't ask for approval: write to `hack/` in the workspace, even if that folder is new, and tell the user the paths, because they are gone when the worktree is deleted. Put only your additions there, and no empty or placeholder notes.

If there is no memory folder at all, skip memory steps. Only `$session-start` and `$session-end` may create one for a project.

---

## Content Placement Rules

Where content belongs within a memory directory. All skills must respect these placement rules.

| Content Type | Correct File | NOT in |
|--------------|--------------|--------|
| Decisions and rationale | `PROJECT.md` | `SESSIONS.md`, `NEXT.md` |
| Architecture details | `PROJECT.md` | `SESSIONS.md` |
| Gotchas and discoveries | `PROJECT.md` | `TODO.md` |
| Future tasks | `TODO.md` | `SESSIONS.md`, `NEXT.md` |
| Session summary | `SESSIONS.md` (3–5 bullets) | — |
| Next focus | `NEXT.md` (pointer only) | — |
| Principle-level lessons | `LESSONS.md` | `PROJECT.md`, `SESSIONS.md` |

**Anti-patterns:**

- **SESSIONS.md is a log, not documentation.** If you are writing paragraphs, it belongs in `PROJECT.md`.
- **NEXT.md is a pointer, not a plan.** Reference TODO items; do not write implementation details.

---

## Run-ID Naming Convention

Run IDs uniquely identify skill invocations for audit trails, report filenames, and branch names.
They encode the current branch and a unix timestamp to be sortable, unique, and traceable.

### Format

```
<branch-slug>-<unix-timestamp>
```

Example: `feat-auth-1711388400`

### Generation (EXACT — all skills MUST use this)

```bash
BRANCH_SLUG=$(git branch --show-current | tr '[:upper:]/' '[:lower:]-' | sed 's/[^a-z0-9-]//g' | sed 's/-\{2,\}/-/g' | cut -c1-40 | sed 's/^-//;s/-$//')
BRANCH_SLUG=${BRANCH_SLUG:-detached}
TIMESTAMP=$(date +%s)
RUN_ID="${BRANCH_SLUG}-${TIMESTAMP}"
```

### Branch Slug Sanitization Rules

| Rule | Detail |
|------|--------|
| Source | `git branch --show-current` |
| Slashes | Convert to hyphens |
| Uppercase | Convert to lowercase |
| Non-alphanumeric | Strip (except hyphens) |
| Length | Truncate to 40 chars after sanitization |
| Detached HEAD / empty | Use `detached` as slug |
| Consecutive hyphens | Collapse to single hyphen |
| Leading/trailing hyphens | Strip |

### Usage Patterns

| Use case | Pattern | Example |
|----------|---------|---------|
| Audit trail directories | `{memory_dir}/{skill}/{run-id}/` | `hack/swarm/feat-auth-1711388400/` |
| Report/plan filenames | `{memory_dir}/{type}/{run-id}-<topic>.md` | `hack/plans/feat-auth-1711388400-scope.md` |
| Git branch names | `{skill}/{run-id}-<task-slug>` or `{skill}/{run-id}` | `swarm/feat-auth-1711388400-api` |
| Test plan documents | `{memory_dir}/test-plans/{run-id}.md` | `hack/test-plans/feat-auth-1711388400.md` |
| Staged feature files | `{memory_dir}/test-plans/{run-id}-features/` | `hack/test-plans/feat-auth-1711388400-features/` |

### Non-Scope

Date stamps in content (lesson dates, report headers) remain `YYYY-MM-DD`. Run IDs are for filenames and paths only.

### Backward Compatibility

Existing directories using old naming formats are left as-is. Run IDs apply to new skill invocations only.

---

## Agent Orchestration Pattern Selection

- **Independent helpers that only report:** start them one right after the other with `spawn_agent`, then collect the results with `wait_agent`.
- **More work for a helper that knows the context** (second review pass, fix loop): `followup_task`.
- **Helpers that would edit the same files:** one after the other, or each in its own copy inside the workspace.
- **Small tasks:** do them yourself.

Helpers report to the lead, and the lead passes on what another helper needs. Task names are plain role names with underscores, such as `test_writer`.

---

## Memory Files

Files that may appear in a memory directory. Skills read only what they need; session-start/session-end own the write format.

### Core Files (always present in an initialized memory dir)

| File | Purpose |
|------|---------|
| `PROJECT.md` | Architecture decisions, implementation details, gotchas |
| `TODO.md` | Task list with checkboxes `- [ ] Task` / `- [x] Task (date)` |
| `SESSIONS.md` | Session log (3–5 bullets per session, newest first) |
| `NEXT.md` | Pointer to next task — one line referencing a TODO item |
| `LESSONS.md` | Principle-level lessons: `[Category] Pattern → Action → Why (date)` |

### Optional Files (skill-specific)

| File | Created by | Purpose |
|------|------------|---------|
| `BUGS.md` | bug-investigation | Active and resolved bug tracking |
| `WORK_ETHIC.md` | session-start | Agent behavior rules for this project |

### Checkpoint Files

Created by the swarm skill at each PR boundary during an incremental workflow run.

**Location:** `{memory_dir}/swarm/{run-id}/checkpoint.json`

**Schema:**
```json
{
  "plan_file": "{memory_dir}/plans/plan.md",
  "workflow": "incremental",
  "run_dir": "{memory_dir}/swarm/{run-id}/",
  "completed_prs": [
    {"pr_number": 42, "branch": "feat/plan-slug-pr1", "tasks": [1, 2, 3], "merged": true}
  ],
  "current_pr": 2,
  "tasks_remaining": [4, 5, 6],
  "branch_base": "main",
  "architect_plan": "{run_dir}/architect-plan.json",
  "context_summary": "brief summary of work completed so far"
}
```

**Field notes:**
- `current_pr` represents the next PR boundary to process on resume, not the one currently being worked on.
- The `branch` field in `completed_prs` entries stores the branch name used for that boundary's PR. The `merged` field is updated by the resume flow when verifying PR merge status.

**Lifecycle:** Created by swarm at each PR boundary stop. Read by swarm on resume to restore state. Deleted at final swarm completion (after Phase 7), not at the start of the final boundary's run.

For `run-id` format, see [Run-ID Naming Convention](#run-id-naming-convention).

---

## Archive Convention

Skills that archive completed or superseded artifacts move them to a `done/` subdirectory within the
artifact type's directory. This convention keeps active artifact scans clean while preserving history.

### Pattern

```
{memory_dir}/{artifact-type}/done/{filename-or-dirname}
```

Examples:
- `hack/plans/done/feat-auth-1711388400-scope.md`
- `hack/swarm/done/feat-fix-skill-1775231207/`
- `hack/test-plans/done/feat-auth-1711388400.md`
- `hack/unfuck/done/root-20260218/`

### Current State

- `plans/done/` — currently exists, created by `$roadmap` cleanup mode
- All other `done/` subdirectories — created on demand by `$summarize` when archiving

### Rules for Active-Artifact Scanners

Skills scanning for active artifacts **MUST** exclude `done/` subdirectories to avoid matching
archived content. Specifically:

- `$summarize` Phase 0 Path B: include `done/` artifacts but label them "(archived)" — Phase 3
  is skipped for archived artifacts (summary and audit still run); exclude `test-plans/done/` when
  scanning `{memory_dir}/test-plans/` for active test plan artifacts
- `$swarm` Phase 0: reads test plan documents referenced by plan file annotations in
  `{memory_dir}/test-plans/` (excludes `test-plans/done/`)
- `$swarm` Phase 4 Plan Adherence: when searching `{memory_dir}/plans/` for plan files matching a
  branch header, exclude `plans/done/`
- `$swarm` Phase 5.5 Plan Reconciliation: same exclusion as Plan Adherence
- `$roadmap`: already manages `plans/done/` — no changes needed

### Backup Files

`$roadmap` Update Mode creates `.pre-update` backup files in `plans/done/`
(e.g., `plans/done/feat-summarize-*.pre-update`). These are pre-edit snapshots, not summarizable
artifacts. Detection must exclude `.pre-update` files from artifact scanning.
