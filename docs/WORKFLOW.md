# Recommended Skill Workflow

The usual order for a feature, from research to a reviewed PR. Every skill also works on its own.

```
deep-research ──► incremental-planning ──► test-plan ──► plan-review ──► fix
                                                                          │
        ┌─────────────────────────────────────────────────────────────────┘
        ▼
roadmap (several plans) ──► swarm ──► pr-review ──► fix ──► quality-gate
```

| Step | What it does |
|------|--------------|
| `deep-research` | Researches a topic in depth, on the web or starting from this project |
| `incremental-planning` | Asks questions, then writes a plan file in the project memory directory |
| `test-plan` | Turns a plan into acceptance criteria and test scenarios |
| `plan-review` | Six reviewers check the plan in parallel |
| `fix` | Works through the findings of `plan-review`, `pr-review` or `bug-investigation` |
| `roadmap` | Puts several plans in order |
| `swarm` | Implements a plan with a full agent team and runs `quality-gate` at the end |
| `pr-review` | Seven reviewers check a PR in parallel |
| `quality-gate` | Final check before calling any work done |

## Side Workflows

- `bug-investigation` ──► `fix`: report bugs one at a time while agents investigate, then fix them
- `unfuck`: clean up a whole repository in one run
- `speculative`: build competing versions in separate worktrees and pick the best
- `file-audit`: audit code quality across a codebase
- `map-reduce`: split a job over 20 or more files between agents
- `feature-delivery`: take a Jira feature from plan to merged PRs across several T3 Code threads
