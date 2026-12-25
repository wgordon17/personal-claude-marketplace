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
| `make eval-composition NAME=<composition> TRIALS=<n>` | One skill-chain comparison, averaged over `n` runs. Omit `NAME` for all of them; `TRIALS` defaults to 1 |
| `make eval-coverage-check` | Lists changed skills without updated test cases (no model calls) |
| `make test-skill-eval` | The unit tests (no model calls) |

## Choosing an endpoint

There is no default, so nothing is billed until you pick one.

| Variable | Meaning |
|----------|---------|
| `SKILL_EVAL_BACKEND` | `gateway`, `anthropic`, or `vertex` |
| `SKILL_EVAL_MODEL` | Model for the judge and every chain step. Default `claude-sonnet-4-6`; required for `gateway` |
| `SKILL_EVAL_BASE_URL` | `gateway` only; loopback addresses only. Default `http://127.0.0.1:8080` |
| `SKILL_EVAL_STEP_BUDGET_USD` | Spend cap for one chain step, checked after each request, so the last one can overshoot. A capped step fails its trial. Default `5` |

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
results, to show whether chaining skills makes them worse. The rubrics score the last step's message
together with the files left in the trial repository. The `contains:` and `not-contains:` assertions
check only the files.

**The scores are not calibrated yet.** Nobody has confirmed that `implementer_judgment` separates a
terse plan from an over-specified one, or that every skill works fully under `claude --print`. Treat
a reported degradation as a lead, above all with a single trial.

Each step is a real `claude` session that can take up to an hour. The command first prints the number
of sessions, their total cap and the number of judge calls, which have no cap. It saves each config's
result under `~/.cache/skill-eval/results/` as it finishes.

Steps run with permission checks bypassed, under your user account and with your Claude settings,
hooks and plugins, but without your MCP servers. Each trial gets its own repository under
`~/.cache/skill-eval/` with no remote. That is not a sandbox: a step can still read and change
anything you can, including secrets in your Claude settings.
