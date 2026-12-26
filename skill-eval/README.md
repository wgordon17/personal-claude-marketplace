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
| `make eval-composition NAME=<composition> TRIALS=<n>` | One skill-chain comparison, averaged over the trials that succeed. Omit `NAME` for all of them; `TRIALS` defaults to 1 |
| `make eval-composition RESUME=<absolute path of the results folder>` | What is left of a composition run that stopped early |
| `make eval-coverage-check` | Lists changed skills without updated test cases (no model calls) |
| `make test-skill-eval` | The unit tests (no model calls) |

## Spend limit

Every command that calls a model first shows the most it can cost and asks you to confirm, with a
limit of $25 for everything that command does. `MAX_COST=<usd>` (`--max-cost`) sets another limit and
skips the question. Without a terminal the variable is required, and a run without it is refused.
Resuming a run is a new command, so it asks again and starts from zero.

A call starts only if the most it can cost still fits under the limit, so a run can stop with money
left, and a limit below the cap of one chain step stops a composition before its first step. What counts towards the limit:

| Call | How its cost is found |
|------|-----------------------|
| Judge call, or running a skill in the per-skill commands | Token usage the API reports, at the list prices in `limits.py`. A model without a price there counts at the highest one |
| Chain step | The cost `claude` reports, which is its own estimate. A step can pass its cap by one request, and the run can pass its limit by the same amount |
| Timed-out call (HTTP 408 and 504 included), dropped connection, or a judge answer that does not fit its schema | Not reported, so it counts as the maximum and is not resent |

The maximum shown before a run estimates each prompt's tokens from its length, at two characters per
token. For compositions it counts only the repository's files, and it always leaves out the rubric
text and retries. The limit itself holds either way. Neither figure is your bill: discounts, credits and regional Vertex prices are left out.

## When a run stops early

A run stops at the first failure that every later call would share, at its spend limit, and on
Ctrl-C, once the judge calls already under way have returned:

| Stops the run | Costs one trial or test case |
|---------------|------------------------------|
| HTTP 401, 402 or 403; missing Google credentials | Rate limits (429) and overloads (529), after retries |
| A spending cap or exhausted credit, which the API reports as 400 or 429 | A step that hits its own cap or times out |

Caps are recognised by the API's error code. A limit you set yourself and exhausted credit have no
code, and the local gateway removes every code, so those are recognised by the API's message. If that
wording changes, the run treats them as ordinary failures and carries on.

A run that did not finish everything exits non-zero and says `INCOMPLETE, not a regression`.

A composition run prints its results folder and the command to resume it. Resuming skips finished
trials, retries failed ones, and scores a finished chain without running it again. A rubric whose
samples were cut off is scored again from the start. It is refused if
the composition, a skill, a fixture, the rubrics or the model has changed. The route may change, so a
run can continue on another account. A chain that stopped partway starts over, because its next step
would need the trial repository exactly as the last one left it. The limit therefore has to cover the
longest chain, or resuming repeats that chain without ever finishing it. Per-skill runs cannot be resumed.

## Choosing an endpoint

There is no default, so nothing is billed until you pick one.

| Variable | Meaning |
|----------|---------|
| `SKILL_EVAL_BACKEND` | `gateway`, `anthropic`, or `vertex` |
| `SKILL_EVAL_MODEL` | Model for the judge and every chain step. Default `claude-sonnet-5-6`; required for `gateway` |
| `SKILL_EVAL_BASE_URL` | `gateway` only; loopback addresses only. Default `http://127.0.0.1:8080/anthropic` |
| `SKILL_EVAL_STEP_BUDGET_USD` | Spend cap for one chain step, checked after each request, so the last one can overshoot. A capped step fails its trial. Default `5` |
| `SKILL_EVAL_WORK_DIR` | Folder for trial repositories and saved results. Default `~/.cache/skill-eval` |

`anthropic` also needs `ANTHROPIC_API_KEY`, and `vertex` needs `ANTHROPIC_VERTEX_PROJECT_ID`.

The stored baselines and the 0.15 regression threshold date from when `claude-sonnet-4-6` ran at
fixed temperatures, which the API no longer accepts. Until `make eval-update-baselines` has recorded
new ones, noise alone can look like a regression. Another model also prints a warning, because a
score change may then come from the model and not from the skill.

An `ANTHROPIC_API_KEY` or Vertex project in the `env` block of your Claude `settings.json` overrides
the one in your shell for chain steps, so with the `anthropic` and `vertex` backends the steps could
bill a different account than the judge. The gateway backend is not affected.

### Local gateway

```bash
SKILL_EVAL_BACKEND=gateway SKILL_EVAL_MODEL=direct-200-claude-sonnet-5-6 make eval-changed
```

Only pinned routes are accepted: `direct-200-claude-*`, `direct-40-claude-*`, and their
`anthropic-200/` and `anthropic-40/` forms. The gateway serves bare `claude-*` names from Gemini,
and `direct-claude-*` moves on to other accounts when a spending cap is reached. A pinned route
stops with an error instead. The judge also rejects an answer that names a different model.

## Composition evals

`test_cases/composition.json` runs one fixture through several skill chains and compares the final
results, to show whether chaining skills makes them worse. The rubrics score the last step's message
together with the files left in the trial repository. The `contains:` and `not-contains:` assertions
check only the files, and a failed assertion fails the run even when every chain shares it.

**The chains are only partly calibrated.** With `claude-sonnet-5-6` as judge, both rubrics separated two
hand-written answers to the over-specified auth plan: a literal copy scored 0.20 and 0.02, and one that
used judgment scored 0.90 and 1.00. `plan-review` also ran its reviewer agents under `claude --print`.
No chain ending in `swarm` has finished yet, and the variation between runs has not been measured.
Treat a reported degradation as a lead, above all with a single trial.

Each step is a real `claude` session that can take up to an hour. The command first prints the number
of sessions, their total cap and the number of judge calls. It saves each trial and each config's
result under `results/` in the work folder as it finishes.

Steps run with permission checks bypassed, under your user account and with your Claude settings,
hooks and plugins, but without your MCP servers. Each trial gets its own repository in the
work folder, with no remote. That is not a sandbox: a step can still read and change anything you
can, including secrets in your Claude settings.

Your hooks apply inside the trials. If dev-guard's `git_trusted_dirs` is set, point
`SKILL_EVAL_WORK_DIR` at a trusted folder, or its hook blocks git in every step. The folder must not
have a `CLAUDE.md` in it or above it, because `claude` would load that into every trial.
