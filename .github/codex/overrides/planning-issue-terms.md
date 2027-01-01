#### Issue Sanitization

- **Strip internal details:** Never include plan file paths, agent/model/skill/hook names, PII, Cynefin domain, or iteration counters in issue titles or bodies.
- **Post-generation forbidden-term check:** Scan the draft title and body for every term listed under "Public text" in `codex-runtime.md`, which you read at the start, or conventional commit prefixes (`feat:`, `fix(`, etc.) at the start of the title, and flag any match in `AskUserQuestion` approval text.
- **Shell safety:** Assign LLM-generated `--title` and `--body` to shell variables (`TITLE="..."; BODY="..."`) before calling `gh issue create`.
