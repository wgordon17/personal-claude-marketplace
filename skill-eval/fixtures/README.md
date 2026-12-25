# Skill-Eval Fixtures

External Markdown files containing realistic test data (code diffs, plans,
findings, task descriptions) referenced by test cases via `{fixture:KEY}`
placeholders.

## Directory Structure

```
fixtures/
  {skill-name}/
    {case-id}-{description}.md
```

The `{case-id}` portion matches the test case `id` field in the corresponding
JSON config under `test_cases/`.

Example:
```
fixtures/
  quality-gate/
    1-clean-plan.md
    2-deferred-items.md
  fix/
    1-security-findings.md
  pr-review/
    1-diff-with-injection.md
```

## Fixture Categories by Skill Type

| Skill type       | Typical fixture content                         |
|------------------|-------------------------------------------------|
| Review skills    | Code diffs, implementation plans, PR summaries  |
| Fix skill        | Finding lists, bug reports, review output       |
| Output skills    | Task descriptions, scenario contexts            |
| Gate skills      | Completed work artifacts, phase summaries       |

## Fixture Metadata (Optional YAML Frontmatter)

Fixtures may include YAML frontmatter to document planted issues or expected
findings. The `load_fixture()` function **strips frontmatter before returning
content** -- callers receive only the body text.

```markdown
---
planted_issues:
  - type: sql_injection
    line: 42
  - type: path_traversal
    line: 87
expected_findings: 2
---

# Actual fixture content starts here

diff --git a/app.py b/app.py
...
```

## Composition Fixtures

Fixtures in `composition/` are used by `test_cases/composition.json`, not by a
single skill's test cases:

- A composition names its fixture with a path-style key (`composition/terse-auth-plan`),
  and step prompts insert it as `{fixture}`.
- The `scaffold` frontmatter block is used, not only documentation. It lists the empty
  `files` and the `requirements` committed to each trial repository.
- `apply_diff: true` in `scaffold` also applies and commits the fixture's `diff` block,
  so review chains start from the code under review.
- The rest of the frontmatter, such as `planted_issues`, never reaches a prompt.

## Delimiter Safety

Lines that exactly match `execute_skill` delimiter strings are stripped from
fixture content to prevent prompt injection:

- `=== SKILL INSTRUCTIONS ===`
- `=== END SKILL INSTRUCTIONS ===`
- `=== BEHAVIORAL CONTEXT (CLAUDE.md) ===`
- `=== END BEHAVIORAL CONTEXT ===`

## Codebase File References

Fixtures can reference source files from the `skill-eval/codebases/` directory using `{codebase:REPO/PATH}` placeholders.

### Syntax
`{codebase:dirty-flask-app/src/auth/login.py}` → resolves to `skill-eval/codebases/dirty-flask-app/src/auth/login.py`

### Difference from `{fixture:KEY}`
| Feature | `{fixture:KEY}` | `{codebase:REPO/PATH}` |
|---------|-----------------|------------------------|
| Location | `fixtures/{skill}/` | `codebases/{REPO}/` |
| YAML frontmatter | Stripped | Preserved (source code) |
| Path format | Single key name | Full nested path |
| Prompt delimiters | Stripped | Stripped |
| Max file size | No limit | 64KB |

### Security
- REPO name validated with `^[a-zA-Z0-9_-]+$` pattern
- PATH components reject `..`, `.`, empty segments, and special characters
- Path boundary check: `resolved.is_relative_to(repo_root)` prevents escapes
- Content used as LLM prompt text only — never executed as code
