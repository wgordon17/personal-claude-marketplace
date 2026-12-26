"""Tests for early stops, the spend limit, and resuming a composition run.

The error shapes come from Anthropic's API docs, from Claude Code 2.1.348 run against a
local fake server, and from the Bifrost gateway forwarding that server's errors.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from skill_eval import cli, runner
from skill_eval.limits import (
    AccountError,
    SpendLimitError,
    SpendTracker,
    is_account_failure,
    max_call_usd,
    token_cost_usd,
)
from skill_eval.runner import ChainStepResult, execute_chain, run_composition_eval
from skill_eval.settings import StopRunError

STEP = {"skill": "quality-gate", "prompt_template": "{fixture}", "timeout_seconds": 30}
OWN_LIMIT = "You have reached your specified API usage limits. You will regain access on X."
WORKSPACE_LIMIT = "You have reached your specified workspace API usage limits. X"
TIER_CAP = "You have reached your API usage limits: your organization has crossed X"
CREDIT = "Your credit balance is too low to access the Anthropic API."


class TestIsAccountFailure:
    @pytest.mark.parametrize(
        ("status", "message", "code"),
        [
            (401, "invalid x-api-key", None),
            (402, "billing issue", None),
            (403, "This API method requires billing to be enabled.", None),
            (400, OWN_LIMIT, None),
            (400, WORKSPACE_LIMIT, None),
            (400, CREDIT, None),
            (429, "reworded", "enforced_spend_limit_reached"),
            (429, "reworded", "contract_spend_limit_reached"),
            (429, TIER_CAP, None),  # the gateway drops the code
        ],
    )
    def test_account_failures(self, status, message, code):
        assert is_account_failure(status, message, code)

    @pytest.mark.parametrize(
        ("status", "message", "code"),
        [
            (429, "This request would exceed your rate limit", None),
            (429, "slow down", "ramp_limit_exceeded"),
            (529, "Overloaded", None),
            (500, CREDIT, None),
            (400, "tools.11.model: bad", None),
            (None, "connection refused", None),
        ],
    )
    def test_temporary_and_request_errors(self, status, message, code):
        assert not is_account_failure(status, message, code)

    @pytest.mark.parametrize(
        ("category", "expected"),
        [
            ("account_on_hold", True),
            ("authentication_failed", True),
            ("billing_error", True),
            ("cloud_credential_error", True),
            ("oauth_org_not_allowed", True),
            ("rate_limit", False),
        ],
    )
    def test_cli_categories(self, category, expected):
        assert is_account_failure(None, cli_error=category) is expected


class TestPrices:
    def test_dated_model_uses_its_list_price(self):
        assert token_cost_usd("claude-sonnet-4-6-20260217", 1_000_000, 1_000_000) == 18

    def test_unknown_model_uses_the_highest_price(self):
        assert token_cost_usd("claude-future-9", 1_000_000, 1_000_000) == 90

    def test_maximum_covers_prompt_answer_and_extra_input(self):
        assert max_call_usd("claude-sonnet-5-6", 2_000_000, 100_000, 500_000) == 4


class TestSpendTracker:
    def test_unreported_cost_counts_in_full(self):
        spend = SpendTracker(10)
        with pytest.raises(TimeoutError), spend.reserve(4):
            raise TimeoutError
        assert spend.spent_usd == 4

    def test_refuses_a_call_that_might_not_fit(self):
        spend = SpendTracker(10)
        with spend.reserve(6) as charge:
            charge.usd = 5
        refusal = pytest.raises(SpendLimitError, match=r"\$10 spend limit: about \$5\.00 is spent")
        with refusal, spend.reserve(5.01):
            pass
        with spend.reserve(5):
            pass

    def test_waits_for_running_calls_instead_of_failing(self):
        """Reservations are far above real costs, so a full one is no reason to stop."""
        spend = SpendTracker(10)
        started = threading.Event()

        def slow_call():
            with spend.reserve(9) as charge:
                started.set()
                time.sleep(0.05)
                charge.usd = 1

        thread = threading.Thread(target=slow_call)
        thread.start()
        started.wait()
        with spend.reserve(9) as charge:
            assert spend.spent_usd == 1
            charge.usd = 1
        thread.join()
        assert spend.spent_usd == 2


# ── Chain steps ──────────────────────────────────────────────────────────────


def _stream(*messages: dict, returncode: int = 0) -> MagicMock:
    stdout = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages)
    return MagicMock(returncode=returncode, stdout=stdout, stderr="")


def _done(text: str = "x" * 60, cost: float = 0.5) -> dict:
    return {"type": "result", "is_error": False, "result": text, "total_cost_usd": cost}


def _api_failure(status: int | None, text: str, category: str, **extra) -> MagicMock:
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": status,
        "result": text,
        "total_cost_usd": 0.25,
        "terminal_reason": "api_error",
    }
    return _stream({"type": "assistant", "error": category, **extra}, result, returncode=1)


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    skill = root / "code-quality" / "skills" / "quality-gate"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# quality-gate\n")
    fixture = root / "skill-eval" / "fixtures" / "composition" / "plan.md"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("# Plan\n")
    return root


class TestChainStepFailures:
    def _run(self, repo, proc, spend=None, steps=1):
        with patch("skill_eval.runner.subprocess.run", side_effect=proc) as run:
            try:
                return execute_chain([STEP] * steps, repo, {"fixture": "f"}, spend=spend), run
            except Exception as exc:
                return exc, run

    @pytest.mark.parametrize(
        "proc",
        [
            _api_failure(400, f"API Error: 400 {OWN_LIMIT}", "unknown"),
            _api_failure(400, "Credit balance is too low", "billing_error"),
            _api_failure(401, "Invalid API key · Fix external API key", "authentication_failed"),
            _api_failure(402, "API Error: 402 billing issue", "unknown"),
            _api_failure(
                429,
                "API Error: Request rejected (429)",
                "rate_limit",
                api_error_code="enforced_spend_limit_reached",
            ),
            _api_failure(None, "Could not load Google Cloud credentials", "cloud_credential_error"),
        ],
    )
    def test_account_failure_stops_the_run(self, repo, proc):
        spend = SpendTracker()
        error, run = self._run(repo, [proc], spend, steps=3)
        assert isinstance(error, AccountError)
        assert "quality-gate" in str(error)
        assert run.call_count == 1
        assert spend.spent_usd == 0.25

    @pytest.mark.parametrize(
        "proc",
        [
            _api_failure(429, "API Error: Request rejected (429) · slow down", "rate_limit"),
            _api_failure(529, "API Error: 529 Overloaded", "server_error"),
            _stream(
                # An error the session recovered from, before it hit its own cap.
                {"type": "assistant", "error": "authentication_failed"},
                {
                    "type": "result",
                    "subtype": "error_max_budget_usd",
                    "is_error": True,
                    "errors": ["Reached maximum budget ($5)"],
                    "total_cost_usd": 5.1,
                    "terminal_reason": "budget_exhausted",
                },
                returncode=1,
            ),
        ],
    )
    def test_other_failures_cost_one_trial(self, repo, proc):
        error, _ = self._run(repo, [proc])
        assert isinstance(error, RuntimeError)
        assert not isinstance(error, StopRunError)

    def test_model_text_cannot_fake_an_account_failure(self, repo):
        results, _ = self._run(repo, [_stream(_done(f"{CREDIT} {'x' * 60}"))])
        assert results[0].skill_output.startswith(CREDIT)

    def test_every_turn_is_kept(self, repo):
        """Background agents start new turns; the last one alone may be a short follow-up."""
        first = "first " + "a" * 60
        results, _ = self._run(repo, [_stream(_done(first), _done("second"))])
        assert results[0].skill_output == f"{first}\nsecond"

    def test_output_without_a_result_is_a_failure(self, repo):
        error, _ = self._run(repo, [_stream({"type": "system"})])
        assert isinstance(error, RuntimeError)

    def test_error_result_with_exit_code_0_is_a_failure(self, repo):
        failed = _api_failure(500, "API Error: 500", "server_error")
        failed.returncode = 0
        error, _ = self._run(repo, [failed])
        assert isinstance(error, RuntimeError)

    def test_subagent_error_does_not_stop_the_run(self, repo):
        proc = _api_failure(None, "x", "billing_error", parent_tool_use_id="toolu_1")
        error, _ = self._run(repo, [proc])
        assert not isinstance(error, StopRunError)

    def test_step_asks_for_structured_output(self, repo):
        _, run = self._run(repo, [_stream(_done())])
        cmd = run.call_args.args[0]
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"
        assert "--verbose" in cmd  # the CLI requires it with stream-json

    def test_error_text_is_redacted(self, repo):
        key = "-".join(["sk", "ant", "api03", "x" * 20])
        error, _ = self._run(repo, [_api_failure(401, f"bad {key}", "authentication_failed")])
        assert key not in str(error)

    def test_spend_limit_stops_before_the_next_step(self, repo):
        spend = SpendTracker(8)
        error, run = self._run(repo, [_stream(_done(cost=3.5))] * 3, spend, steps=3)
        assert isinstance(error, SpendLimitError)
        assert run.call_count == 1

    def test_timed_out_step_counts_as_its_full_cap(self, repo):
        spend = SpendTracker()
        self._run(repo, subprocess.TimeoutExpired(["claude"], 30), spend)
        assert spend.spent_usd == 5

    def test_unusable_cost_counts_as_the_full_cap(self, repo):
        spend = SpendTracker()
        results, _ = self._run(repo, [_stream(_done() | {"total_cost_usd": None})], spend)
        assert results[0].skill_name == "quality-gate"
        assert spend.spent_usd == 5

    def test_step_that_never_started_is_free(self, repo):
        spend = SpendTracker()
        self._run(repo, FileNotFoundError("claude"), spend)
        assert spend.spent_usd == 0


# ── Composition runs ─────────────────────────────────────────────────────────


def _composition(rubrics=("r1", "r2"), configs=("base", "longer")) -> dict:
    return {
        "name": "comp",
        "fixture": "composition/plan",
        "rubrics": list(rubrics),
        "configs": [{"name": name, "steps": [STEP, STEP]} for name in configs],
    }


@pytest.fixture
def world(repo, tmp_path, monkeypatch):
    """The real CLI mode and engine, with claude and the rubrics faked."""

    class World:
        config = tmp_path / "composition.json"
        chains = 0
        scored: list[str] = []
        fail_chain: dict = {}
        fail_metric: dict = {}
        judge = MagicMock()

        def run(self, *args):
            argv = ["cli", "--composition", str(self.config), "--max-cost", "1000", *args]
            with (
                patch.object(sys, "argv", argv),
                patch("skill_eval.cli._repo_root", return_value=repo),
                patch("skill_eval.judge.ClaudeJudge") as self.judge,
                patch("skill_eval.runner.execute_chain", side_effect=self._chain),
                patch("skill_eval.runner.build_metrics", side_effect=self._metrics),
                pytest.raises(SystemExit) as exc,
            ):
                cli.main()
            return exc.value.code

        def _chain(self, steps, trial_root, **kwargs):
            self.chains += 1
            if self.chains in self.fail_chain:
                raise self.fail_chain[self.chains]
            return [ChainStepResult("quality-gate", f"chain {self.chains}", None)]

        def _metrics(self, names, judge):
            return [self._metric(name) for name in names]

        def _metric(self, name):
            def measure(tc):
                self.scored.append(name)
                if name in self.fail_metric:
                    raise self.fail_metric[name]

            metric = MagicMock(score=0.8)
            metric.name = name
            metric.measure.side_effect = measure
            return metric

        @property
        def folder(self):
            (path,) = (tmp_path / "cache" / "skill-eval" / "results").iterdir()
            return path

    w = World()
    w.scored, w.fail_chain, w.fail_metric = [], {}, {}
    w.config.write_text(json.dumps({"compositions": [_composition()]}))
    return w


class TestCompositionStopAndResume:
    def test_account_failure_stops_everything_and_says_how_to_resume(self, world, capsys):
        world.fail_chain = {2: AccountError("The claude step 'x' was refused: no credit")}
        assert world.run("--trials", "3") == 1
        assert world.chains == 2
        err = capsys.readouterr().err
        assert "STOPPED: The claude step 'x' was refused: no credit" in err
        assert "direct-200-claude-sonnet-4-6 via http://127.0.0.1:1" in err
        assert "1 of 6 trials" in err
        assert f"Results:  {world.folder}" in err
        assert f"--composition {world.config} --resume {world.folder}" in err
        assert "INCOMPLETE, not a regression" in err

    def test_default_config_is_resumed_with_make(self, world, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_DEFAULT_COMPOSITIONS_PATH", world.config)
        world.run()
        assert f"make eval-composition RESUME={world.folder}\n" in capsys.readouterr().out

    def test_interrupted_run_says_how_to_resume(self, world, capsys):
        world.fail_chain = {2: KeyboardInterrupt()}
        assert world.run() == 1
        err = capsys.readouterr().err
        assert "STOPPED: interrupted" in err
        assert "1 of 2 trials" in err
        assert "INCOMPLETE, not a regression" in err

    def test_spend_limit_warns_that_a_cut_off_chain_starts_over(self, world, capsys):
        """Otherwise the same resume command could spend its limit again and again."""
        world.fail_chain = {1: SpendLimitError("limit")}
        world.run("--max-cost", "9")
        captured = capsys.readouterr()
        assert "longest chain can cost $10, which the limit does not cover" in captured.out
        assert "allow more than $10" in captured.err

    def test_chain_warning_counts_only_what_is_left(self, world, capsys):
        composition = _composition()
        composition["configs"][1]["steps"] = [STEP]
        world.config.write_text(json.dumps({"compositions": [composition]}))
        world.fail_chain = {2: SpendLimitError("limit")}
        world.run("--max-cost", "9")
        assert "allow more than $5," in capsys.readouterr().err
        world.fail_chain = {}
        world.run("--resume", str(world.folder), "--max-cost", "5")
        assert "longest chain can cost $5," in capsys.readouterr().out

    def test_interrupt_while_scoring_keeps_finished_scores(self, world, capsys):
        """Those calls were paid for, so a resume must not buy them again."""
        real_wait = runner.wait

        def interrupted_wait(futures):
            real_wait(futures)
            raise KeyboardInterrupt

        with patch("skill_eval.runner.wait", side_effect=interrupted_wait):
            assert world.run() == 1
        world.judge.return_value.stop.assert_called_once_with("interrupted")
        assert "STOPPED: interrupted" in capsys.readouterr().err
        saved = json.loads((world.folder / "comp.base.trial-1.json").read_text())
        assert saved["scores"] == {"r1": 0.8, "r2": 0.8}

    def test_second_interrupt_keeps_finished_scores(self, world):
        """It escapes the wait for the slower calls, but what is known is still saved."""
        real_score = runner._score_trial

        def interrupted_twice(*args):
            real_score(*args)
            raise KeyboardInterrupt

        with patch("skill_eval.runner._score_trial", side_effect=interrupted_twice):
            assert world.run() == 1
        saved = json.loads((world.folder / "comp.base.trial-1.json").read_text())
        assert saved["scores"] == {"r1": 0.8, "r2": 0.8}

    def test_refused_preflight_keeps_the_resume_command(self, world, capsys):
        world.fail_chain = {2: AccountError("no credit")}
        world.run()
        capsys.readouterr()
        with patch("skill_eval.cli._preflight", return_value="no credit"):
            assert world.run("--resume", str(world.folder)) == 1
        err = capsys.readouterr().err
        assert "STOPPED: no credit" in err
        assert "1 of 2 trials" in err
        assert f"--resume {world.folder}" in err

    def test_runs_started_together_get_their_own_folders(self, world, tmp_path):
        with patch("skill_eval.cli.datetime") as clock:
            clock.datetime.now.return_value.strftime.return_value = "20261225-120000"
            world.run()
            world.run()
        assert len(list((tmp_path / "cache" / "skill-eval" / "results").iterdir())) == 2

    def test_resume_runs_only_what_is_left(self, world, capsys):
        world.fail_chain = {3: AccountError("no credit")}
        world.run("--trials", "2")
        world.chains, world.fail_chain, world.scored = 0, {}, []
        capsys.readouterr()

        assert world.run("--resume", str(world.folder)) == 0
        assert world.chains == 2
        assert world.scored.count("r1") == 2
        out = capsys.readouterr().out
        assert "Resuming: 2 of 4 trials are complete" in out
        assert "4 claude session(s)" in out
        assert "[comp/base] 2/2 trials scored" in out

    def test_finished_chain_survives_a_judge_failure(self, world, capsys):
        """The chain is the expensive part, so a resume only scores it."""
        world.fail_metric = {"r2": AccountError("no credit")}
        assert world.run() == 1
        world.chains, world.fail_metric, world.scored = 0, {}, []
        capsys.readouterr()

        assert world.run("--resume", str(world.folder)) == 0
        assert "Resuming: 0 of 2 trials are complete" in capsys.readouterr().out
        assert world.chains == 1  # the second config alone
        assert sorted(world.scored) == ["r1", "r2", "r2"]

    def test_failed_trial_is_incomplete_and_can_be_finished(self, world, capsys):
        world.fail_chain = {2: RuntimeError("API Error: 529 Overloaded")}
        assert world.run("--trials", "2") == 1
        captured = capsys.readouterr()
        assert "INCOMPLETE, not a regression: comp/base (1/2 trials)" in captured.err
        assert "incomplete configs are not compared" in captured.out
        world.fail_chain = {}
        assert world.run("--resume", str(world.folder)) == 0
        assert world.chains == 5

    def test_trial_with_a_missing_score_is_incomplete(self, world, capsys):
        world.fail_metric = {"r2": RuntimeError("timeout")}
        assert world.run() == 1
        assert "comp/base (0/1 trials)" in capsys.readouterr().err

    def test_finished_run_reports_again_without_any_call(self, world):
        world.run()
        world.chains = 0
        with patch("skill_eval.cli._preflight") as preflight:
            assert world.run("--resume", str(world.folder)) == 0
        preflight.assert_not_called()
        assert world.chains == 0

    @pytest.mark.parametrize("change", ["config", "skill", "fixture", "model", "rubrics"])
    def test_resume_is_refused_after_a_change(self, world, repo, change, monkeypatch, capsys):
        world.run()
        world.chains = 0
        if change == "config":
            changed = _composition() | {"expected_behaviors": ["new"]}
            world.config.write_text(json.dumps({"compositions": [changed]}))
        elif change == "skill":
            (repo / "code-quality" / "skills" / "quality-gate" / "SKILL.md").write_text("# new\n")
        elif change == "fixture":
            path = repo / "skill-eval" / "fixtures" / "composition" / "plan.md"
            path.write_text("# New plan\n")
        elif change == "rubrics":
            path = world.folder / "run.json"
            saved = json.loads(path.read_text())
            assert len(saved["fingerprint"].pop("rubrics")) == 64
            path.write_text(json.dumps(saved))
        else:
            monkeypatch.setenv("SKILL_EVAL_MODEL", "direct-200-claude-opus-5-6")

        assert world.run("--resume", str(world.folder)) == 1
        assert world.chains == 0
        err = capsys.readouterr().err
        assert "Cannot resume" in err
        assert change in err

    def test_resume_can_use_another_account(self, world, monkeypatch):
        """After a billing failure, the same model on another route is the way out."""
        world.fail_chain = {1: AccountError("no credit")}
        world.run()
        world.fail_chain = {}
        monkeypatch.setenv("SKILL_EVAL_MODEL", "direct-40-claude-sonnet-4-6")
        assert world.run("--resume", str(world.folder)) == 0

    def test_resume_needs_a_run_folder(self, world, tmp_path, capsys):
        assert world.run("--resume", str(tmp_path)) == 1
        assert "No composition run to resume" in capsys.readouterr().err

    def test_missing_fixture_is_found_before_spending(self, world, repo, capsys):
        (repo / "skill-eval" / "fixtures" / "composition" / "plan.md").unlink()
        assert world.run() == 1
        assert world.chains == 0
        assert "Not started" in capsys.readouterr().err

    def test_saved_run_is_private(self, world):
        world.run()
        assert world.folder.stat().st_mode & 0o077 == 0


class TestRealJudgeStopsComposition:
    def test_refused_judge_call_ends_the_run(self, repo, monkeypatch):
        """Through the real rubric code, which must not swallow the error."""
        import anthropic
        import httpx2
        from skill_eval.judge import ClaudeJudge

        judge = ClaudeJudge(k_samples=2)
        response = httpx2.Response(402, request=httpx2.Request("POST", "http://127.0.0.1:1"))
        body = {"error": {"type": "billing_error", "message": "billing issue"}}
        error = anthropic.PaymentRequiredError("402", response=response, body=body)
        monkeypatch.setattr(judge.client.messages, "parse", MagicMock(side_effect=error))
        composition = _composition(rubrics=["goal_attainment"]) | {"expected_behaviors": ["x"]}

        with (
            patch(
                "skill_eval.runner.execute_chain",
                return_value=[ChainStepResult("quality-gate", "output", None)],
            ) as chain,
            pytest.raises(AccountError),
        ):
            run_composition_eval(composition, repo, judge, n_trials=3)
        assert chain.call_count == 1


# ── Per-skill runs ───────────────────────────────────────────────────────────


class TestRunEvalStops:
    def _run(self, judge_calls):
        judge = MagicMock()
        judge.generate.side_effect = judge_calls
        cases = [{"id": i, "prompt": "p", "rubrics": []} for i in range(20)]
        with patch("skill_eval.runner.build_metrics", return_value=[]):
            return runner.run_eval("s", "# bundle", cases, ["r"], judge)

    def test_execution_failure_ends_the_run(self):
        with pytest.raises(AccountError):
            self._run(AccountError("no credit"))

    def test_interrupt_starts_no_more_test_cases(self):
        judge = MagicMock()
        judge.generate.side_effect = KeyboardInterrupt
        cases = [{"id": i, "prompt": "p"} for i in range(50)]
        with (
            patch("skill_eval.runner.build_metrics", return_value=[]),
            pytest.raises(KeyboardInterrupt),
        ):
            runner.run_eval("s", "# bundle", cases, ["r"], judge)
        judge.stop.assert_called_once()

    def test_broken_skill_does_not_stop_the_judge(self):
        """The skills after it still have to be evaluated."""
        judge = MagicMock()
        with (
            patch("skill_eval.runner.build_metrics", return_value=[]),
            patch("skill_eval.runner.build_assertion_metrics", side_effect=ValueError("broken")),
            pytest.raises(ValueError, match="broken"),
        ):
            runner.run_eval("s", "# b", [{"id": 1, "prompt": "p"}], ["r"], judge)
        judge.stop.assert_not_called()

    def test_unknown_rubric_is_found_before_any_paid_call(self):
        from skill_eval.judge import ClaudeJudge

        judge = ClaudeJudge()
        judge.client = MagicMock()
        cases = [{"id": 1, "prompt": "p"}, {"id": 2, "prompt": "p", "rubrics": ["typo"]}]
        with pytest.raises(ValueError, match="Unknown rubric"):
            runner.run_eval("s", "# b", cases, ["goal_attainment"], judge)
        judge.client.messages.create.assert_not_called()

    def test_stopped_judge_makes_no_more_calls(self):
        from skill_eval.judge import ClaudeJudge

        judge = ClaudeJudge()
        judge.client = MagicMock()
        judge.stop("interrupted")
        with pytest.raises(StopRunError, match="interrupted"):
            judge.generate("prompt")
        judge.client.messages.create.assert_not_called()

    def test_scoring_failure_ends_the_run(self):
        metric = MagicMock()
        metric.measure.side_effect = AccountError("no credit")
        judge = MagicMock()
        judge.generate.return_value = "answer"
        with (
            patch("skill_eval.runner.build_metrics", return_value=[metric]),
            pytest.raises(AccountError),
        ):
            runner.run_eval("s", "# b", [{"id": 1, "prompt": "p"}], ["r"], judge)


class TestSkillModeStops:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        path = tmp_path / "baselines.json"
        path.write_text("{}")
        monkeypatch.setattr(cli, "_BASELINES_PATH", path)

        def _run(outcomes, **kwargs):
            skills = [tmp_path / name for name in ("fix", "swarm", "unfuck")]
            with (
                patch("skill_eval.judge.ClaudeJudge"),
                patch("skill_eval.runner.resolve_skill_bundle", return_value="# bundle"),
                patch("skill_eval.runner.load_baselines", return_value={}),
                patch("skill_eval.runner.reset_progress_log"),
                patch("skill_eval.runner.run_eval", side_effect=outcomes) as evaluate,
            ):
                passed = cli._eval_skills(skills, tmp_path, **{"max_cost": 50} | kwargs)
            return passed, evaluate, json.loads(path.read_text())

        return _run

    FIX = {"skill": "fix", "scores": {"m": 0.8}}

    def test_account_failure_skips_the_remaining_skills(self, run, capsys):
        passed, evaluate, _ = run([self.FIX, AccountError("no credit")])
        assert passed is False
        assert evaluate.call_count == 2
        err = capsys.readouterr().err
        assert "STOPPED: no credit" in err
        assert "direct-200-claude-sonnet-4-6 via" in err
        assert "not possible for per-skill runs" in err
        assert "Finished: fix (" in err
        assert "INCOMPLETE, not a regression. NOT FULLY EVALUATED: swarm, unfuck" in err
        assert "REGRESSIONS" not in err
        assert err.count("INCOMPLETE") == 1

    def test_finished_baselines_are_kept(self, run, capsys):
        passed, _, saved = run([self.FIX, AccountError("no credit")], update_baselines=True)
        assert passed is False
        assert list(saved) == ["fix"]
        assert "No new baseline for: swarm, unfuck" in capsys.readouterr().err

    def test_unattended_run_without_a_limit_is_refused(self, run, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", MagicMock(**{"isatty.return_value": False}))
        passed, evaluate, _ = run([], max_cost=None)
        assert passed is False
        evaluate.assert_not_called()
        assert "--max-cost" in capsys.readouterr().err


# ── Consent ──────────────────────────────────────────────────────────────────


class TestConfirmSpend:
    @pytest.fixture
    def answer(self, monkeypatch):
        def _answer(text, tty=True):
            monkeypatch.setattr(sys, "stdin", MagicMock(**{"isatty.return_value": tty}))
            prompt = MagicMock(side_effect=text if isinstance(text, type) else [text])
            monkeypatch.setattr("builtins.input", prompt)
            return prompt

        return _answer

    @pytest.mark.parametrize("text", ["y", " YES "])
    def test_yes_starts_with_the_default_limit(self, answer, text, capsys):
        answer(text)
        spend = cli._confirm_spend(395, None)
        assert spend is not None
        assert spend.limit_usd == 25
        out = capsys.readouterr().out
        assert "Maximum cost: about $25.00" in out
        assert "$395.00" in out

    @pytest.mark.parametrize("text", ["", "n", EOFError, KeyboardInterrupt])
    def test_anything_else_does_not_start(self, answer, text):
        answer(text)
        assert cli._confirm_spend(395, None) is None

    def test_no_terminal_and_no_flag_is_refused(self, answer, capsys):
        prompt = answer("y", tty=False)
        assert cli._confirm_spend(395, None) is None
        prompt.assert_not_called()
        assert "MAX_COST" in capsys.readouterr().err

    def test_flag_sets_the_limit_without_asking(self, answer, capsys):
        prompt = answer("n", tty=False)
        spend = cli._confirm_spend(15, 40)
        assert spend is not None
        assert spend.limit_usd == 40
        prompt.assert_not_called()
        assert "Maximum cost: about $15.00" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "argv",
        [
            ["--max-cost", "0"],
            ["--max-cost", "nan"],
            ["--max-cost", "inf"],
            ["--max-cost", "ten"],
            ["--resume", "x"],
            ["--composition", "c", "--resume", "x", "--trials", "2"],
            ["--composition", "c", "--resume", "x", "--composition-name", "n"],
        ],
    )
    def test_bad_flags_are_rejected(self, argv, capsys):
        with patch.object(sys, "argv", ["cli", *argv]), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2

    def test_skill_estimate_covers_execution_and_every_score(self, tmp_path):
        config = {"rubrics": ["a", "b"], "test_cases": [{"prompt": "p" * 100}]}
        with (
            patch("skill_eval.runner.load_eval_config", return_value=config),
            patch("skill_eval.runner.resolve_skill_bundle", return_value="b" * 900),
        ):
            usd = cli._worst_skill_usd("claude-sonnet-5-6", [tmp_path / "s"], tmp_path)
        execute = max_call_usd("claude-sonnet-5-6", 1000, 128_000)
        score = max_call_usd("claude-sonnet-5-6", 100, 16_384, 128_000)
        assert usd == pytest.approx(execute + 2 * 5 * score)
