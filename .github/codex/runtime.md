# How these skills run in Codex

The skills were written for another agent and converted. This guide wins wherever a skill assumes something else. The user's and the project's own instructions win over both.

## Reading

- Tool output is cut off when it is long. Check the size first (`wc -c`) and read files above 8,000 bytes in slices (`sed -n '1,150p'`), up to the last line.
- Paths in a skill are relative to the file that names them. Give helpers absolute paths.
- `$name` means the skill `name`: open its `SKILL.md` and follow it. If it isn't in your list of skills, it isn't installed: skip that step and say so.
- `Read`, `Write`, `Edit`, `Glob`, `Grep` and `Bash` mean your own way to do the same.
- A tool, MCP server or program that you don't have (LSP, Serena, claude-mem, Jira, `ripwire`, `review-rules`) is optional: use the fallback the skill names, else skip the step and say so.

## Sandbox

- Commands have no network and can write only to the workspace and the temporary folders. If a command needs more, request to run it outside the sandbox. A refusal by the sandbox is no reason to change the method.
- `uv` needs its cache and often the network, so request to run `uv` and `uvx` outside the sandbox. Don't fall back to plain `python` or `pip` because the first try failed.
- `.git` is read-only, except for plain `git add`, `commit`, `fetch`, `merge`, `push` and `switch`. Other commands that write to it (`worktree`, `stash`, `rebase`, `checkout`, `branch`, `branchless`) need approval. Prefer a way without them: a normal commit instead of a stash, for example.
- Never rewrite commits that are already pushed, and never force a push.
- There may be no GitHub login. If `gh` can't be used, work on local branches and commits. Instead of a pull request or an issue, push the branch and give the user the compare link, or the text to post.

## Questions to the user

`request_user_input_async` returns at once; the answer arrives later.

- Before a step that depends on the answer, stop and wait for it. Never choose for the user and never go on as if they had agreed.
- Ask up to three short questions per call, each with two or three options, recommended first. Spread longer lists over several calls. If several answers may be picked, say so in the question.
- Only the lead asks. A helper puts its question in its final answer.

## Helpers

- Start helpers with `spawn_agent(task_name, message, model, fork_turns)`. There are no agent types. Task names use only lowercase letters, digits and underscores: a helper that a text calls `test-writer` is `test_writer`.
- `role:NAME` means the file `references/roles/NAME.md` of the same plugin. Tell the helper in the message to read that file completely first, with its absolute path.
- A helper knows only its message (`fork_turns="none"`): give it every fact, path and rule it needs, this guide's path included.
- Astra, Sol and Luna are models for hard, normal and simple work. Look up their exact ids with `list_agent_models` before the first start. If one isn't offered, leave `model` out and say so.
- All helpers run at the same time as you. Start independent ones one right after the other, up to your limit, then the next when one ends. Collect results with `wait_agent`.
- A helper's final answer goes to the lead by itself. Where a text has a helper message `team-lead`, that is its final answer. To give a helper more work, or the second pass of a review, use `followup_task`. A shutdown request isn't needed.
- Helpers have no permission mode and no worktree of their own: all share your files and your sandbox. Let only one at a time write to the same files. For competing versions, let each work in its own copy inside the workspace, or one after the other.
- If you can't start helpers, do their work yourself, one role at a time, and say so.

## Words that are not tools

- `checklist.add`, `.update`, `.list` and `.get`: keep the list in your plan, or in a file of the run's folder when a skill must be able to resume.
- A watchdog: there are no scheduled jobs. Call `wait_agent` with a time limit instead, and check on a helper that stays silent.
- No hook reads `▸dp:` or `▸fk:` marks or saves decisions: leave the marks out and write decisions down where the skill says.

## Project memory

`{memory_dir}` is the folder with the project's notes (`hack/`, `.local/`, `scratch/` or `.dev/`), usually in the main checkout and not in Git.

- **Read** it there, also from another worktree.
- **Write** there if that works. If the sandbox refuses, don't ask for approval: write to `hack/` in your own workspace, look there first when you read, and tell the user the paths, because these files are gone when the worktree is deleted.
- Never commit this folder. If Git doesn't ignore it, say so.
- Where a skill falls back to a folder in the home directory, use the workspace's `hack/` instead.
