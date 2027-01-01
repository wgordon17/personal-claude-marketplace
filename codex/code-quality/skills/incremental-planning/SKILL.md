---
name: incremental-planning
description: "Plans work step by step: explores the code, asks clarifying questions first, then writes the plan to a file one section at a time. Use when asked to \"plan\", \"design an approach\", \"how should we implement\", or before any multi-file implementation task. Gives context and summaries in chat, never the full plan."
---

**First read [codex-runtime.md](../../references/codex-runtime.md) completely.** It says how Codex differs from what this skill may assume. Where the two differ, the guide wins.

**Every question that this skill asks for is required, not optional clarification.** When a step asks the user something, call `request_user_input_async`, end your turn and leave the question pending until the user answers. A clear task, a small task or a sensible default is no reason to skip a question or to answer it yourself. This also holds when another agent sent the prompt.

**Project notes:** they are in the main checkout, the first path that `git worktree list` prints. Before you plan or change anything, read `hack/PROJECT.md` and `hack/LESSONS.md` there first, then the ones in your own worktree. Skip files that don't exist.

This file is only the start. The instructions are in 4 parts next to it. **Before you act, read every part completely and in this order**, one file per command. Don't search in them or skip one: later parts hold rules for earlier steps. If an output was cut off, read the rest.

1. [part-1.md](part-1.md): Incremental Planning; Activation; Core Rules; Phase 0: Assess; Phase 1: Explore; Phase 2: Clarify
2. [part-2.md](part-2.md): Phase 3: Consult (Conditional); Phase 4: Write Incrementally
3. [part-3.md](part-3.md): Phase 5: Validate; Phase 6: Complete
4. [part-4.md](part-4.md): Issue Creation; Phase 6 Chat Output
