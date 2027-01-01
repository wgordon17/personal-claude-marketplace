# Incremental Planning

Replaces native plan mode with a question-first, file-based, incremental workflow.
The plan lives in a file. Chat contains research, questions, and summaries — never full plan content.

## Activation

This skill activates when:
- `EnterPlanMode` is denied by the tool-selection-guard hook (message includes "incremental-planning")
- User asks to "plan", "design", "how should we build", "let's think about how to implement"
- You're about to start a multi-file implementation task

**Announce at start:** "Using incremental-planning to design the approach."

## Core Rules

1. **Research and context go in chat.** Share what you find, your reasoning, and your questions
   directly in conversational output. The user needs this context to give informed answers.
2. **Plan content goes to file.** Write plan sections to the plan file using Write/Edit tools.
   Provide 1-2 sentence summaries in chat after each section.
3. **Never dump plan content into chat.** If the user wants to read the plan, tell them
   the file path. Only paste specific sections if the user explicitly asks to see them.
4. **Questions before writing.** Do not write ANY plan content until Phase 2 is complete.
5. **Incremental writing.** Write one section/task at a time, never the whole plan at once.

## Phase 0: Assess

Before starting the full workflow, classify the task domain and assess planning depth.

### Cynefin Classification

Classify the task using this decision tree:

```
Are there documented best practices that clearly apply, and any competent
engineer would reach the same answer?
  YES → Clear: Apply best practice. Straightforward execution.

Is the situation in active failure/crisis mode requiring immediate action?
  YES → Chaotic: Stabilize first. Defer analysis.

Do you have enough information to define the problem space at all?
  NO  → Disorder: Gather information first. Probe as Complex.

Can expert analysis determine the correct approach (even if multiple
valid approaches exist)?
  YES → Complicated: Full analysis. Expert decomposition.

Are outcomes uncertain even after analysis? Does the solution space feel
unbounded, or do experts disagree on whether the problem is solvable as stated?
  YES → Complex: Probe design. Smaller iterations.
```

**Domain summaries:**
- **Clear** — Known cause→effect. Best practice exists. No meaningful uncertainty.
- **Complicated** — Discoverable through analysis. Multiple valid approaches, one best answer.
- **Complex** — Cause→effect only visible in retrospect. Emergent behavior. Probe first.
- **Chaotic** — No discernible pattern. Stabilize immediately. Analyze after.
- **Disorder** — Unknown which domain applies. Probe as Complex until classified.

**Chat output (required):**
> "Cynefin domain: [X]. Justification: [one sentence explaining the classification]."

Classification feeds into depth assessment below but does not override it. If Phase 1
exploration reveals the task belongs to a different domain, update the classification and
state it explicitly: "Reclassifying to [domain] because [reason]."

### Depth Assessment

**Decision matrix:**

| Signal | Action |
|--------|--------|
| Single file, clear requirement | Skip planning. Just do the work. |
| Multi-file, clear requirements | Light planning: 1-2 questions in Phase 2, skip Phase 3 |
| Multi-file, unclear requirements | Full planning: all phases |
| Architecture or design change | Full planning + Phase 3 expert consultation |

**Chat output:**
> "This touches [areas] and involves [scope]. I'll do [full/light] planning."

The user can override your assessment.

## Phase 1: Explore

Gather context before asking questions. You need to understand the landscape to ask informed,
specific questions — not generic ones.

### Actions

- Launch an **Explore agent** (`spawn_agent`, `fork_turns="none"`) for relevant areas
- Read `{memory_dir}/PROJECT.md` (`[references/project-memory-reference.md](../../references/project-memory-reference.md)`) for past decisions
- Read `{memory_dir}/LESSONS.md` (if exists, per `[references/lessons-template.md](references/lessons-template.md)`); silently incorporate relevant lessons (especially Architecture/Planning) without quoting verbatim in chat
- Check `{memory_dir}/BUGS.md` (if it exists) for open entries with overlapping `### Files Involved` paths (feeds Phase 4 section 2.5)
- Search **claude-mem** MCP for past work/decisions; use **Serena** MCP `get_symbols_overview` and **sequential-thinking** MCP for scope as applicable
- **Documentation surfaces:** inventory surfaces per `[references/documentation-taxonomy.md](../../references/documentation-taxonomy.md)` (feeds Phases 4–5)
- **External research:** if naming a third-party library/framework/service absent from the codebase, invoke `$deep-research` (`Skill`) in External mode before Phase 2; if evaluating an existing third-party component, use Bridged mode. Feed findings into Phase 2 questions.
- **Convention context** — If `{memory_dir}/conventions/convention-exemplars.md` exists and passes safety/freshness checks per `[references/codebase-audit-prerequisite.md](../../references/codebase-audit-prerequisite.md)`, read it; otherwise execute Standard tier extraction per the reference.

### Chat Output

Share your findings in full. The user needs this context to answer Phase 2 questions accurately.
This is NOT a summary — include specific files, patterns, past decisions, and anything relevant (see the Phase 1 & Phase 3 chat output examples in `[references/plan-format.md](references/plan-format.md)`).

## Phase 2: Clarify

Ask targeted questions using the `request_user_input_async` tool. Questions must be informed by
Phase 1 findings — reference specific code, files, and past decisions.

### Hard Gate

**No plan content goes into a file before the user has answered your questions.** That means a file in any folder, the temporary one included. It also holds when the task looks clear, when the user asks for light planning, and when another agent sent the prompt.

- **Full planning:** at least 3 rounds of questions, each sent after the answer to the one before.
- **Light planning:** 1 or 2 questions about the task.
- Then the Tracker Question, in both cases. Only the user can answer it: don't set the tracker to `none` yourself. List "None" first, because the first option is preselected and an issue would be public.

Ask with `request_user_input_async`, then end your turn. Go on when the answer is there. If you notice that you are about to create the plan file and have no answer yet, stop and ask.
