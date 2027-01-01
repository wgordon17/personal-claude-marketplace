.PHONY: all lint lint-review-rules lint-standup format format-standup test test-review-rules test-skill-eval test-standup test-llm test-live typecheck typecheck-review-rules typecheck-standup codex-skills check-codex-skills prek prek-install eval eval-changed eval-update-baselines eval-coverage-check eval-composition

all: lint test typecheck  ## Full check suite (lint + test + typecheck)

lint: lint-review-rules lint-standup  ## Ruff lint + format check
	uv run ruff check .
	uv run ruff format --check .

lint-review-rules:  ## Lock check + Ruff lint/format check for code-quality/review-rules
	cd code-quality/review-rules && uv lock --check && uv run --group dev ruff check . && uv run --group dev ruff format --check .

lint-standup:  ## Lock check + Ruff lint/format check for standup plugin
	cd standup && uv lock --check && uv run --group dev ruff check . && uv run --group dev ruff format --check .

format: format-standup  ## Auto-format with ruff
	uv run ruff format .
	uv run ruff check --fix .

format-standup:  ## Auto-format standup plugin with ruff
	cd standup && uv run --group dev ruff format . && uv run --group dev ruff check --fix .

test: test-review-rules test-standup  ## Run pytest (excludes LLM integration and live/network tests)
	uv run pytest -m "not llm and not eval and not slow"

test-review-rules:  ## Run code-quality/review-rules tests
	cd code-quality/review-rules && uv run --group dev pytest

test-standup:  ## Run standup plugin tests
	cd standup && uv run --group dev pytest

test-skill-eval:  ## Lock check + skill-eval tests (fakes only, no model calls)
	cd skill-eval && uv lock --check && uv run --group dev pytest -n4

test-llm:  ## Run LLM integration tests (requires Vertex AI credentials)
	uv run --group dev --group llm pytest -m llm -v

test-live:  ## Run live/network-dependent smoke tests (requires network access)
	RUN_LIVE_TESTS=1 uv run pytest -m slow -v

typecheck: typecheck-review-rules typecheck-standup  ## Pyright type checking
	uv run pyright

typecheck-review-rules:  ## Pyright typecheck for code-quality/review-rules
	cd code-quality/review-rules && uv run --group dev pyright

typecheck-standup:  ## Pyright typecheck for standup plugin
	cd standup && uv run --group dev pyright

codex-skills:  ## Rebuild codex/, the Codex copy of the skills, from the plugins
	uv run --no-project python .github/scripts/codex_skills.py

check-codex-skills:  ## Fail if codex/ is out of date
	uv run --no-project python .github/scripts/codex_skills.py --check

prek:  ## Run pre-commit on all files
	uvx prek run --all-files

prek-install:  ## Install pre-commit and pre-push hooks
	uvx prek install --install-hooks --hook-type pre-commit --hook-type pre-push

# Every eval that calls a model asks for confirmation. MAX_COST=<usd> sets the run's spend limit
# and skips the question, and is required without a terminal.
EVAL_LIMIT = $(if $(MAX_COST),--max-cost "$(MAX_COST)")

eval-changed:  ## On-demand: eval only changed skills (run before opening/merging a PR; MAX_COST=<usd>)
	cd skill-eval && uv run python -m skill_eval.cli $(EVAL_LIMIT)

eval:  ## Run skill evals for all skills with test cases (MAX_COST=<usd>)
	cd skill-eval && uv run python -m skill_eval.cli --all $(EVAL_LIMIT)

eval-update-baselines:  ## Update baselines.json with current scores (MAX_COST=<usd>)
	cd skill-eval && uv run python -m skill_eval.cli --update-baselines $(EVAL_LIMIT)

eval-coverage-check:  ## CI: flag changed skills whose test_cases file wasn't updated (no AI creds needed)
	cd skill-eval && uv run python -m skill_eval.cli --coverage-check

eval-composition:  ## Run skill-chain evals (NAME=<composition>, TRIALS=<n>, MAX_COST=<usd>; RESUME=<absolute results folder> finishes a stopped run)
	cd skill-eval && uv run python -m skill_eval.cli --composition test_cases/composition.json $(if $(NAME),--composition-name "$(NAME)") $(if $(TRIALS),--trials "$(TRIALS)") $(if $(RESUME),--resume "$(RESUME)") $(EVAL_LIMIT)
