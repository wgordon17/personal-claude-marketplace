## Agent Orchestration Pattern Selection

- **Independent helpers that only report:** start them one right after the other with `spawn_agent`, then collect the results with `wait_agent`.
- **More work for a helper that knows the context** (second review pass, fix loop): `followup_task`.
- **Helpers that would edit the same files:** one after the other, or each in its own copy inside the workspace.
- **Small tasks:** do them yourself.

Helpers report to the lead, and the lead passes on what another helper needs. Task names are plain role names with underscores, such as `test_writer`.

---
