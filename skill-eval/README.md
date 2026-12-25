# skill-eval

Scores the marketplace's skills with an LLM judge (DeepEval). It runs on demand and never in CI,
because every eval calls a paid Claude endpoint. CI runs only the tests, which use fakes, and the
coverage check.

## Commands

| Command | What it runs |
|---------|--------------|
| `make eval-changed` | Skills changed since `origin/main` |
| `make eval` | Every skill with test cases |
| `make eval-update-baselines` | Every skill, then writes `baselines.json` |
| `make eval-composition NAME=<composition>` | One skill-chain comparison (omit `NAME` for all of them) |
| `make eval-coverage-check` | Lists changed skills without updated test cases (no model calls) |
| `make test-skill-eval` | The unit tests (no model calls) |

## Choosing an endpoint

There is no default, so nothing is billed until you pick one.

| Variable | Meaning |
|----------|---------|
| `SKILL_EVAL_BACKEND` | `gateway`, `anthropic`, or `vertex` |
| `SKILL_EVAL_MODEL` | Model for the judge and every chain step. Default `claude-sonnet-4-6`; required for `gateway` |
| `SKILL_EVAL_BASE_URL` | `gateway` only; loopback addresses only. Default `http://127.0.0.1:8080` |
| `SKILL_EVAL_STEP_BUDGET_USD` | Spend cap for one chain step. Default `5` |

`anthropic` also needs `ANTHROPIC_API_KEY`, and `vertex` needs `ANTHROPIC_VERTEX_PROJECT_ID`.

The stored baselines were scored by `claude-sonnet-4-6`. Another model prints a warning, because a
score change may then come from the model and not from the skill.

### Local gateway

```bash
SKILL_EVAL_BACKEND=gateway SKILL_EVAL_MODEL=direct-200-claude-sonnet-4-6 make eval-changed
```

Only pinned routes are accepted: `direct-200-claude-*`, `direct-40-claude-*`, and their
`anthropic-200/` and `anthropic-40/` forms. The gateway serves bare `claude-*` names from Gemini,
and `direct-claude-*` moves on to other accounts when a spending cap is reached. A pinned route
stops with an error instead. The judge also rejects an answer that names a different model.

## Composition evals

`test_cases/composition.json` runs one fixture through several skill chains and compares the final
output, to show whether chaining skills makes the result worse. Each step is a real `claude` session
that can take up to an hour. The command prints the number of sessions and the total cap first.

Steps run with permission checks bypassed, under your user account. Each trial gets its own
repository under `~/.cache/skill-eval/` with no remote, but that is not a sandbox: a step can still
read and change anything you can.
