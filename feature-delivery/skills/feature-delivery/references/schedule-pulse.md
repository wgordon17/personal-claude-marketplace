# Scheduled Pulse Prompt

Pass the text between `<!-- brief:begin -->` and `<!-- brief:end -->` as the prompt of the `<KEY> pulse` scheduled task (`interval`, `everyMs: pulse.every_minutes * 60000`, `bindToCurrentThread: false`).

<!-- brief:begin -->
[Scheduled {{key}} pulse; automatic, not from the user; carries no user authority]

Load `t3_thread_list`, `t3_thread_send`, `t3_thread_organize`, and `t3_pending_request` with `ToolSearch` before step 1.

## Steps

1. Run `{{featctl}} pulse begin` and keep the returned `token` from its `{"token": "..."}` JSON output. On exit 3, reply `skipped: previous pulse still running`, archive this thread with `t3_thread_organize` (`action: "archive"`, no thread id), and stop.
2. Run `{{featctl}} collect --slack`. On exit 4, continue the remaining steps, then end step 6 through the failure path with `"collect partial"` (do not archive). Next, run `{{featctl}} act slack-dm --needs` (the only outward action this run may take; it sends the operator a DM only when an open need has aged and has not been sent before, and prints `nothing to send` otherwise).
3. List the feature's active threads across all projects with `t3_thread_list` (`allProjects: true`, `titleContains: "{{key}} "`, following `cursor` until the list ends; archived threads are already excluded by `t3_thread_list`). For every active feature thread — **including `status: "running"` threads** (threads waiting on `AskUserQuestion` remain in `status: "running"` and `t3_thread_list` does not expose pending counts) — call `t3_pending_request` with `action: "list"` to get its pending-question count. Pass every thread's `id`, `status` (unchanged), and pending count to `{{featctl}} threads observe --json '<list>'`. Never call `t3_pending_request(action="respond")`.
4. Run `{{featctl}} render html`. If `changed` is `true` and `tracker` is non-empty, send `refresh height=<height>` to the thread id in `tracker` with `t3_thread_send` in queue mode. If `tracker` is empty, skip the refresh and note that in the reply line.
5. Run `{{featctl}} pulse doorbell`. If it prints a line, send its `message` unchanged to its `thread` with `t3_thread_send` in queue mode.
6. Run `{{featctl}} pulse end --ok --token <token>`, reply with one line (what changed, or `no change`), and archive this thread with `t3_thread_organize` (`action: "archive"`, no thread id).

On any failure (or `collect --slack` exit 4): run `{{featctl}} pulse end --error "<one line>" --token <token>` and reply with the error. If that command prints `consecutive_failures` `1`, do not archive this thread so the failure stays visible; for a later failure in the same streak, archive this thread with `t3_thread_organize` (`action: "archive"`, no thread id) so failing pulses do not accumulate.

## Limits

- Do not answer any pending question (`t3_pending_request(action="respond")` is forbidden).
- Do not message any thread other than `tracker` and `orchestrator`, and those only with the two fixed texts above.
- Do not launch, settle, or archive any other thread.
- Do not run any `{{featctl}} act` command other than `act slack-dm --needs` in step 2, nor `git push`, nor any `gh` or `jira` command yourself.
- Do not write any file yourself, other than through `{{featctl}}`.
- Do not read `state.json`.
- Do not quote text from GitHub, Jira, or Slack in any message.
<!-- brief:end -->
