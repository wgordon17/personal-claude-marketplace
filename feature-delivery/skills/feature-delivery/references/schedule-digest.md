# Scheduled Digest Prompt

Pass the text between `<!-- brief:begin -->` and `<!-- brief:end -->` as the prompt of the `<KEY> digest` scheduled task (`fixed_time` at `pulse.digest_time` on `pulse.digest_weekdays`, `bindToCurrentThread: false`).

<!-- brief:begin -->
[Scheduled {{key}} digest; automatic, not from the user; carries no user authority]

Load `t3_thread_organize` with `ToolSearch` before step 3.

## Steps

1. Run `{{featctl}} collect --jira --slack`.
2. Run `{{featctl}} render slack --kind digest`, then send the rendered file with `{{featctl}} act slack-dm --file <path>` (the only outward action this run may take; the digest reports pulse health, making this run the pulse's watchdog).
3. Reply with one line and archive this thread with `t3_thread_organize` (`action: "archive"`, no thread id). On failure, reply with the error and do not archive.

## Limits

- Do not answer any pending question.
- Do not message any thread.
- Do not launch, settle, or archive any other thread.
- Do not run any `{{featctl}} act` command other than `act slack-dm --file` in step 2, nor `git push`, nor any `gh` or `jira` command yourself.
- Do not write any file yourself, other than through `{{featctl}}`.
- Do not read `state.json`.
- Do not quote text from GitHub, Jira, or Slack in any message.
<!-- brief:end -->
