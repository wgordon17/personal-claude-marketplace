### Tracker Question

After the Hard Gate minimum of 3 clarification rounds is satisfied — as the final
question before the Exit Condition check — ask the user about issue tracking via
`request_user_input_async`. This question does NOT count toward the 3-round minimum.
For light planning (1-2 questions), ask the Tracker Question after the clarification
questions are complete, regardless of round count.

Present these 5 options:

1. **Create GitHub issue** — "Create a new GH issue in the detected repo with an issue summary"
2. **Link existing GitHub issue** — "Link to an existing GH issue by number (e.g., #42)"
3. **Create Jira card** — "Create a new Jira card via the jira-agent with an issue summary"
4. **Link existing Jira card** — "Link to an existing Jira card by key (e.g., PROJ-123)"
5. **None** — "No external issue tracking for this plan"

If the user selects "Link existing" for either GH or Jira, follow up with an
`request_user_input_async` asking for the issue number/key.

### Workflow Question

After the Tracker Question, detect the project's workflow mode. This is detection, not a
question — do NOT use `request_user_input_async` for it, and it does NOT count toward the 3-round minimum.

1. Check WORK_ETHIC.md for `**Workflow:**` field
2. Check project CLAUDE.md for `## Workflow` section
3. If found and set to `incremental`, inform the user: "Detected incremental workflow mode.
   I'll add PR boundary markers to the plan."
4. If not found or set to `fast`, inform the user: "Using fast workflow (no PR boundaries).
   You can override this by setting `**Workflow:** incremental` in your WORK_ETHIC.md,
   or adding a `## Workflow` section with `mode: incremental` to your project CLAUDE.md."
5. Use the detected mode. If the user replies asking for the other mode for this specific plan,
   switch to it.

### Exit Condition

You can proceed to Phase 3 (or Phase 4 directly for light planning) when you can articulate ALL of:
1. **Scope** — what the user wants built
2. **Behavior** — how it should work
3. **Constraints** — technical, security, compatibility requirements
4. **Non-scope** — what's explicitly out of scope

If you can't articulate all four, ask another question.

### Non-Scope Validation

Before finalizing the Non-scope section, verify each item is genuinely unrelated to
the user's stated goals. Items that address the user's goals but are labeled as
"future version," "v2," or "next iteration" are scope reduction, not scope management —
move them into the task list or present them to the user as an explicit scope question
via `request_user_input_async`.

The model does not decide what is in scope. If prioritization is needed, present
options: "This plan could include [X] (adds ~N tasks) or defer it. Which do you prefer?"
Do not silently exclude work by relabeling it as out of scope.

### Question Design

- Use `request_user_input_async` with structured options when possible (easier to answer)
- Include research context WITH each question — don't make the user remember Phase 1 findings
- One primary question per `request_user_input_async` call
- Question categories: **Scope** (multi-select), **Approach** (single-select),
  **Constraints** (open-ended ok), **Priority** (single-select)

### Anti-Pattern: Proposing Approaches Too Early

Do NOT propose "2-3 approaches" during clarification. That's the brainstorming skill's pattern.
Here, the approach **emerges from answers**. Ask about requirements, not solutions.

Bad: "I see two approaches: A or B. Which do you prefer?"
Good: "Should sessions replace JWT for web clients, or coexist alongside JWT?"

The difference: the first imposes Claude's framing. The second discovers the user's intent.

## Phase 3: Consult (Conditional)

**Only for complex tasks** (architecture changes, security-sensitive work, major features).
Skip this phase for light planning.

Launch specialized agents in parallel using the `spawn_agent` tool:

- **`role:architect`** — "Given [Phase 1 context] and [Phase 2 requirements],
  what are the key architectural considerations?"
- **`role:security`** — "Review these requirements for security implications"
  (only if auth, data, or API work)
- **`role:qa`** — "What testing approach covers these requirements?"
  (only if test strategy is non-obvious)
- **`$deep-research`** (via `Skill` tool, not `spawn_agent`) — "Research [specific technology/pattern
  question] to inform the plan" (invoke when Phase 1 identified a named third-party technology
  and Phase 2 answers did not resolve the technology choice)

Present findings and decision points directly in chat. Use `request_user_input_async` for
decisions that came out of expert review (see `[references/plan-format.md](references/plan-format.md)`).

## Phase 4: Write Incrementally

Now write the plan. One section at a time.

### Determine Plan File Location

Before creating the plan file, check where it belongs:

1. Detect the project memory directory using the convention in
   `[references/project-memory-reference.md](../../references/project-memory-reference.md)` (Directory Detection and Worktree Resolution sections).
2. **If found:** Generate a run ID per the Run-ID Naming Convention in that reference, then
   create the plan at `{memory_dir}/plans/{run-id}-<feature>.md`
   (create the `plans/` subdirectory if it doesn't exist)
3. **If none found:** Fall back to `~/.t3/hack/plans/{run-id}-<feature>.md`
   (create `~/.t3/hack/plans/` if it doesn't exist)

**Do NOT create a `hack/` directory if one doesn't exist.** That's a project-level decision.

Announce the location: "Plan file: `hack/plans/feat-auth-1711388400-session-auth.md`"

### Writing Sequence

Follow `[references/plan-format.md](references/plan-format.md)` for the full header field specifications, `## File Structure` table layout, `2.5. BUGS.md Cross-Reference` procedure, and `## Task N` template.

#### 1. Write the Header

Write the plan header with `**Field:**` bold fields (`**Goal:**`, `**Cynefin Domain:**`, `**Domain Justification:**`, `**Architecture Summary:**`, `**Tech Stack:**`, `**Key Decisions:**`, `**Branch:**`, `**Tracker:**` per `[references/tracker-field-spec.md](../../references/tracker-field-spec.md)`, plus full-planning sections for `**Documentation Impact**` per `[references/documentation-taxonomy.md](../../references/documentation-taxonomy.md)`, `**Options Considered**`, `**Trade-offs Accepted**`, `**Security Flags**`, and `**Open Questions**` — see `[references/plan-format.md](references/plan-format.md)`):

- **Iterations:** — Initialize all 5 lifecycle counters at 0 when the plan is created (both light and full planning):
  ```
  **Iterations:**
  - review-cycle: 0
  - fix-cycle: 0
  - pr-review-cycle: 0
  - pr-fix-cycle: 0
  - quality-gate: 0
  ```
- **Workflow:** — `fast` (default) or `incremental` (precedence: Phase 2 override → `WORK_ETHIC.md` → `CLAUDE.md` → `fast`).
- **PR Boundaries:** — (only when `**Workflow:** incremental`) Task-to-PR mapping (`PR 1: Tasks 1-3, PR 2: Tasks 4-6`), finalized in Phase 5. Internal labels (`PR 1`, `PR 2`) are plan-file plumbing only — they must NOT appear in PR titles, PR bodies, or user-facing messages.
- **PRs:** — (only when `**Workflow:** incremental`) Tracks created PR numbers (`PR 1: pending, PR 2: pending`).

**Chat output:** "Wrote plan header. Goal: [1 sentence]. Architecture: [1 sentence]."
