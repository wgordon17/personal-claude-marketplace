# How these skills run in Codex

The skills were written for another agent and converted. This guide wins wherever a skill assumes something else. The user's and the project's own instructions win over both.

## Reading

- Tool output is cut off when it is long. Check the size first (`wc -c`) and read files above 8,000 bytes in slices (`sed -n '1,150p'`), up to the last line.
- Paths in a skill are relative to the file that names them. Give helpers absolute paths.
- `$name` means the skill `name`: open its `SKILL.md` and follow it. If it isn't in your list of skills, it isn't installed: skip that step and say so.
- `Read`, `Write`, `Edit`, `Glob`, `Grep`, `Bash`, `WebSearch` and `WebFetch` mean your own way to do the same.
- A tool, MCP server or program that you don't have (LSP, Serena, claude-mem, Jira, `ripwire`, `review-rules`) is optional: use the fallback the skill names, else skip the step and say so.

## Sandbox

- Commands have no network and can write only to the workspace and the temporary folders. If a command needs more, request to run it outside the sandbox. A refusal by the sandbox is no reason to change the method.
- `uv` needs its cache and often the network, so request to run `uv` and `uvx` outside the sandbox. Don't fall back to plain `python` or `pip` because the first try failed.
- `.git` is read-only, except for plain `git add`, `commit`, `fetch`, `merge`, `push` and `switch`. Other commands that write to it (`worktree`, `stash`, `rebase`, `checkout`, `branch`, `branchless`) need approval. Prefer a way without them: a normal commit instead of a stash, for example.
- Never rewrite commits that are already pushed, and never force a push.
- There may be no GitHub login. If `gh` can't be used, work on local branches and commits. Instead of a pull request or an issue, push the branch and give the user the compare link, or the text to post.

## Questions to the user

Ask with `request_user_input_async(questions=[{"title": "...", "options": ["...", "..."]}])`. It returns at once; the answer arrives later.

- **A question that a skill asks for is a required answer, not an optional clarification.** A clear task, light planning or a sensible default is no reason to skip it, to answer it yourself or to write an assumption down instead.
- After asking, end your turn and leave the question pending. Don't wait with `sleep`, don't go on after some seconds without an answer, and never act as if the user had agreed.
- Nothing that depends on the answer may exist before it: no plan file in any folder, the temporary one included, before the planning questions are answered, for example.
- All of this also holds when another agent sent the prompt and not the user.
- An option is one plain string. Where a skill has `question`, `label` and `description`, the question becomes `title` and each option "label: description". Leave out `header` and `multiSelect`; if several answers may be picked, say so in the title.
- The first option is preselected, so put the recommended one first. Use a skill's fixed options as they are, all of them, but if the first one would publish something (an issue, a comment), put the option that does nothing first. When you write your own, give two or three. The user can always type another answer.
- Ask up to three short questions per call. Spread longer lists over several calls.
- Only the lead asks. A helper puts its question in its final answer.

## Helpers

- Start helpers with `spawn_agent(task_name, message, model, fork_turns)`. Give one you already have more work with `followup_task(target, message)`, and tell it something without starting a turn with `send_message(target, message)`. There are no agent types. Task names use only lowercase letters, digits and underscores: a helper that a text calls `test-writer` is `test_writer`.
- `role:NAME` means the file `references/roles/NAME.md` of the same plugin. Tell the helper in the message to read that file completely first, with its absolute path. The file's first line names the model for the role.
- A helper knows only its message (`fork_turns="none"`): give it every fact, path and rule it needs, this guide's path included.
- **Always pass the model that a skill or a role names.** That is the skill's explicit request, so no other permission is needed. Astra, Sol and Luna are model families for hard, normal and simple work. Call `list_agent_models` before the first start and take the newest id of the family. If the family isn't offered, or the skill names no model, leave `model` out. Say so in the first case.
- Always pass `fork_turns="none"`: without it a helper gets your whole conversation, and `model` may be refused.
- All helpers run at the same time as you. At most four agents run at once and you are one of them, so start up to three, then the next when one ends. Where a skill starts more at once, work in groups of three. Collect results with `wait_agent(timeout_ms)`, and call it again while helpers are still working.
- A helper's final answer goes to the lead by itself. Where a text has a helper message `team-lead`, that is its final answer. To give a helper more work, or the second pass of a review, use `followup_task`. A shutdown request isn't needed.
- Helpers have no permission mode and no worktree of their own: all share your files and your sandbox. Let only one at a time write to the same files. For competing versions, let each work in its own copy inside the workspace, or one after the other.
- If you can't start helpers, do their work yourself, one role at a time, and say so.

## Words that are not tools

- `checklist.add`, `.update`, `.list` and `.get`: keep the list in your plan, or in a file of the run's folder when a skill must be able to resume.
- A watchdog: there are no scheduled jobs. Call `wait_agent` with a time limit instead, and check on a helper that stays silent.
- No hook reads `▸dp:` or `▸fk:` marks or saves decisions: leave the marks out and write decisions down where the skill says.

## Public text

Before you show or post the text of an issue, a comment or a pull request, search title and body for these terms, ignoring case. Name every match to the user before they approve.

- As whole words: `Opus`, `Sonnet`, `Haiku`, `Astra`, `Sol`, `Luna`.
- Anywhere: `swarm`, `subagent`, `Claude`, `Codex`, `Cynefin`, `review-cycle`, `fix-cycle`, `hack/`, `SKILL.md`, and skill names called with `/` or `$`, such as `/fix`, `$fix`, `/swarm`, `$swarm`, `/quality-gate`, `/plan-review` and `/incremental-planning`.

## Project memory

`{memory_dir}` is the folder with the project's notes (`hack/`, `.local/`, `scratch/` or `.dev/`), usually in the main checkout and not in Git.

- **Read** both folders if both exist: the main checkout's first (the first path that `git worktree list` prints), then the one in your own workspace. The second only adds newer notes of this branch. Finding it is never a reason to skip the first.
- **Write** to the main checkout's folder if `test -w` says that you can. If not, or if the write is refused, don't ask for approval: write to `hack/` in your own workspace, and tell the user the paths, because these files are gone when the worktree is deleted.
- Put only your additions into a notes file in the workspace. Don't create empty or placeholder notes there just because a file is missing.
- Never commit this folder. If Git doesn't ignore it, say so.
- Where a skill falls back to a folder in the home directory, use the workspace's `hack/` instead.
