#### 2. File Structure Mapping & 2.5. BUGS.md Cross-Reference

Write the `## File Structure` section (`### Files to Modify`, `### Files to Create`, `### File Design Notes`) per `[references/plan-format.md](references/plan-format.md)`. Then check `{memory_dir}/BUGS.md` for open entries (`Investigating`, `Root Cause Found`, `Fix Ready`) whose `### Files Involved` paths match the plan's files by exact file match (after stripping `:NN`) or a common directory prefix of at least 3 components. If `**Tracked In:**` is `—` (or missing), update it to `Plan: plans/{plan-filename}.md`.

#### 3. Write Each Task

Append one task at a time (`## Task N: [Short Title]`) with `**Files:**`, `**Depends on:**`, optional `**PR:**`, checkbox steps (`- [ ] **Step 1:** ...` with `Test:` command), `**Documentation updates:**`, and `**Commit:**` per `[references/plan-format.md](references/plan-format.md)`.

**Chat output per task:** "Task N written: [1 sentence description]. N steps."

**After writing each task (full planning only — skip for light plans):**

Dispatch a reviewer subagent. Read the template at
`[references/task-reviewer-prompt.md](references/task-reviewer-prompt.md)`, fill in the placeholders (`{PLAN_FILE_PATH}`,
`{TASK_NUMBER}`, `{PRIOR_TASK_SUMMARIES}`), and pass the result as the prompt:

```
spawn_agent(
  task_name="review_plan_task_n",
  model="Sol",
  message=<template with placeholders filled in>,
  fork_turns="none"
)
```

As you write more tasks, the `{PRIOR_TASK_SUMMARIES}` context grows — keep prior summaries
concise (1-2 sentences each).

**If reviewer returns Approved:** proceed to next task.

**If reviewer returns Issues Found:**
1. Fix the specific issues listed in the task
2. Re-dispatch the reviewer (same task, updated content)
3. Cap at 5 total review dispatches (initial + up to 4 revision cycles)
4. If still not approved after 5 dispatches, escalate via `request_user_input_async` with the
   outstanding issues and ask the user how to resolve them

**If reviewer crashes or returns unparseable output:** retry once. If the second attempt also
fails, mark the task as `[UNREVIEWED]` in the plan file and continue. `[UNREVIEWED]` tasks
are surfaced in the Phase 6 flags report.

**Collect assumptions:** When the reviewer detects `[ASSUMPTION: ...]` items, write them into
the plan file immediately (append to the task body) — do not hold them only in memory.
Assumptions must persist in the file so they survive context recycling.

If a reviewer flags a **scope-level** assumption, treat it as a reactive breakpoint: stop
and use `request_user_input_async` immediately (same as agent-initiated scope ambiguity in step 3.5
below). Do not defer scope assumptions to Phase 6.

#### 3.5 Reactive Breakpoints

While writing a task, if you encounter ambiguity, apply this decision:
- **Scope/Architecture ambiguity** (could change the plan's shape, affect other tasks, or alter the file structure): STOP writing immediately, use `request_user_input_async` with the specific ambiguity and context, and wait for the user's answer.
- **Implementation detail ambiguity** (resolvable during execution, doesn't change plan shape): Flag inline in the task as `[ASSUMPTION: description]`, continue writing, and surface in Phase 6.
- **Classification test:** "If I'm wrong about this, would it change other tasks?" → YES = scope ambiguity (hard gate); NO = detail ambiguity (flag inline).

#### 4. Incorporate Feedback Immediately

When the user gives feedback on a specific task, rewrite ONLY that task; do not regenerate the plan.

## Phase 5: Validate

After all tasks are written:
1. Re-read the complete plan file and use **sequential-thinking** MCP to check for missing error handling, untested paths, and dependency ordering issues against Phase 2 requirements.
2. **File structure reconciliation:** Reconcile `## File Structure` with the files referenced across all tasks (add newly discovered files, remove dropped files).
3. **PR boundary validation (incremental workflow only):** Verify every task has a sequential `**PR:** N` field (starting from 1), populate and verify the `**PR Boundaries:**` header (`PR 1: Tasks 1-3, PR 2: Tasks 4-6`), verify intra-PR dependency closure, and flag any boundary exceeding ~500 estimated lines.
4. **Documentation coverage check:** Verify every task matching triggers in `[references/documentation-taxonomy.md](../../references/documentation-taxonomy.md)` includes corresponding documentation updates across Phase 1 surfaces.
5. **Collect flags for Phase 6:** Gather all `[ASSUMPTION: ...]` flags and `[human]` open questions from the plan file.
6. **Suggest `$test-plan` if applicable:** If the plan involves user-facing behavior changes, note in chat (informational only, no `request_user_input_async`): "Consider running `$test-plan` with this plan file to generate UAT scenarios and acceptance criteria before implementation."

**Chat output:** "Validation complete. N flags collected. Proceeding to completion report."

## Phase 6: Complete

The plan is the deliverable. Present the completion report.

**Chat output (required):**

1. **Summary** — "Plan complete. N tasks, M steps total. Covers: [areas]. Plan file: [path]."
2. **Flags Report** — Surface everything flagged during the entire flow:
   - Assumptions (from Phase 4 breakpoints and reviewer detection), each labeled
     `scope` or `detail`. Advisory recommendations from the reviewer are informational
     only — do not surface them as flags.
   - Open questions from the plan header marked `[human]`
3. **request_user_input_async** — If there are ANY `[human]` open questions or scope-level assumptions
   remaining, present them via `request_user_input_async`. Hard requirement — never bury open questions
   in the plan doc without surfacing them here.

   After receiving answers, update the plan file: resolve open questions in the header and
   apply any scope-level assumption resolutions to affected tasks. Then re-state the summary
   with updated counts.

If no flags remain: "No open flags. Plan is ready for implementation via `$swarm`."

### Issue Format

Follow `[references/issue-tracking.md](references/issue-tracking.md)` for full repo detection (`upstream` then `origin`, validated per `[references/tracker-field-spec.md](../../references/tracker-field-spec.md)`), issue type detection (`fix/` → `bug`, `feat/` → `enhancement`, others per `[references/github-label-definitions.md](../../references/github-label-definitions.md)`), problem-focused title/body rules (under 72 chars, no conventional commit prefixes), and creation/linking procedures (`github:pending`, `github:linked#N`, `jira:pending`, `jira:PROJ-N`).

#### Issue Sanitization

- **Strip internal details:** Never include plan file paths, agent/model/skill/hook names, PII, Cynefin domain, or iteration counters in issue titles or bodies.
- **Post-generation forbidden-term check:** Scan the draft title and body (case-insensitive) for `swarm`, `subagent`, `Claude`, `Astra`, `Sol`, `Luna`, `$fix`, `$swarm`, `$quality-gate`, `$plan-review`, `$incremental-planning`, `hack/`, `SKILL.md`, `Cynefin`, `review-cycle`, `fix-cycle`, or conventional commit prefixes (`feat:`, `fix(`, etc.) at the start of the title, and flag any match in `request_user_input_async` approval text.
- **Shell safety:** Assign LLM-generated `--title` and `--body` to shell variables (`TITLE="..."; BODY="..."`) before calling `gh issue create`.
