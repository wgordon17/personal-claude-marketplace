### Issue Sanitization

**Strip (never include in issue title or body):**
- Plan file paths (e.g., `hack/plans/...`, `~/.t3/hack/plans/...`, `~/.claude/plans/...`)
- Agent/subagent references (see the terms below)
- Internal skill names (called with `/` or `$`)
- Hook names, guard names, plugin infrastructure
- Model names or AI tooling references
- PII (names, emails, internal URLs)
- Cynefin domain classification (internal methodology)
- Iteration counters, review cycles
- Conventional commit prefixes in the title
- Implementation step counts, file counts, line counts
- Version bump details

**Post-generation forbidden-term check:** After generating the draft issue title and body,
scan for every term listed under "Public text" in `codex-runtime.md`, which you read at the start.
Also check (case-insensitive) whether the title starts with a conventional commit prefix: any of
`feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `perf`, `style`, `build`, `ci`
at the start of the title, followed by `:` or `(`. Do not flag these words when they
appear mid-title (e.g., "File upload crashes when..." is fine).
If any match is found, flag the specific terms in the AskUserQuestion approval text so the
user can see what leaked before approving. This is a two-pass process: generate → check →
present with flags.

**Shell safety for `gh` commands:** The `--title` and `--body` values are LLM-generated
and may contain shell metacharacters (quotes, backticks, `$`, newlines). Do NOT interpolate
them directly into command strings. Assign them to shell variables first and pass with proper
quoting. Do NOT use `--body-file` (prohibited by project policy).
Example: `TITLE="..."; BODY="..."; gh issue create --title "$TITLE" --body "$BODY"`.

---
