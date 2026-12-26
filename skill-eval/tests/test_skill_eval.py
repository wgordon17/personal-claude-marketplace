"""Tests for skill-eval package.

Two test groups:
  1. In-process CLI tests — patch sys.argv, _repo_root, and mode functions
     to test main() dispatch and exit codes without real git or LLM calls.
  2. Unit tests for runner/contains_metric — tmp_path fixtures, no LLM calls.

Run with: uv run --project skill-eval pytest tests/test_skill_eval.py -v --tb=short
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from deepeval.test_case import LLMTestCase
from skill_eval.contains_metric import ContainsMetric
from skill_eval.runner import (
    SKILL_GOAL_RUBRICS,
    build_assertion_metrics,
    build_fixture_prompt,
    compare_baselines,
    load_baselines,
    load_codebase_file,
    load_eval_config,
    load_fixture,
    resolve_skill_bundle,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a minimal repo structure. Returns (repo_root, skill_dir)."""
    repo = tmp_path / "repo"
    skill_dir = repo / "code-quality" / "skills" / "quality-gate"
    skill_dir.mkdir(parents=True)
    (skill_dir / "references").mkdir()
    (repo / "code-quality" / "references").mkdir(parents=True, exist_ok=True)
    return repo, skill_dir


def _write_skill_md(skill_dir: Path, content: str = "") -> Path:
    p = skill_dir / "SKILL.md"
    p.write_text(content or "# Skill\nThis skill does things.\n")
    return p


def _write_baselines(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _run_result(skill: str, scores: dict, *, n: int = 3) -> dict:
    """Minimal run_eval() result dict with per_case_scores."""
    per_case = {k: [v] * n for k, v in scores.items()}
    return {
        "skill": skill,
        "scores": scores,
        "per_case_scores": per_case,
        "pass_rate": 1.0,
        "details": [],
    }


def _make_fixture(tmp_path: Path, skill: str, key: str, content: str) -> Path:
    """Create a fixture file at skill-eval/fixtures/{skill}/{key}.md. Returns repo root."""
    fixture_dir = tmp_path / "skill-eval" / "fixtures" / skill
    fixture_dir.mkdir(parents=True, exist_ok=True)
    p = fixture_dir / f"{key}.md"
    p.write_text(content)
    return tmp_path


def _tc(actual: str) -> LLMTestCase:
    return LLMTestCase(input="test", actual_output=actual)


# ── Group 1: Hook dispatch tests ─────────────────────────────────────────────
#
# main() reads sys.argv via argparse and calls sys.stdin.read() if not a tty.
# We patch sys.argv, sys.stdin.isatty (to avoid the read), and mode functions
# to avoid real git invocations and LLM calls.


class _TtyStdin:
    """Minimal stdin replacement that reports itself as a tty."""

    def isatty(self) -> bool:
        return True


@pytest.fixture()
def tty_stdin():
    """Patch sys.stdin to appear as a tty, preventing cli.main() from reading it."""
    with patch.object(sys, "stdin", _TtyStdin()):
        yield


class TestHookNoChangedSkills:
    """Pre-push and --all with no skills → exit 0."""

    def test_prepush_no_changed_skills_exits_0(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_prepush", return_value=True),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 0

    def test_all_mode_no_test_cases_exits_0(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._skill_dirs_with_test_cases", return_value=[]),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 0


class TestExitCodeOnPass:
    """_eval_skills returns True → exit 0."""

    def test_passing_exits_0(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._eval_skills", return_value=True),
            patch(
                "skill_eval.cli._skill_dirs_with_test_cases",
                return_value=[tmp_path / "skill"],
            ),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 0


class TestExitCodeOnFailure:
    """_eval_skills returns False → exit 1."""

    def test_regression_exits_1(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._eval_skills", return_value=False),
            patch(
                "skill_eval.cli._skill_dirs_with_test_cases",
                return_value=[tmp_path / "skill"],
            ),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 1


class TestHookAllFlag:
    """--all dispatches to _mode_all, not _mode_prepush."""

    def test_all_flag_calls_mode_all_not_prepush(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_all", return_value=True) as mock_all,
            patch("skill_eval.cli._mode_prepush") as mock_prepush,
            pytest.raises(SystemExit),
        ):
            cli.main()

        mock_all.assert_called_once_with(tmp_path, None)
        mock_prepush.assert_not_called()


class TestHookPrePushDispatch:
    """No flags → dispatches to _mode_prepush."""

    def test_no_flags_calls_mode_prepush(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_prepush", return_value=True) as mock_pp,
            pytest.raises(SystemExit),
        ):
            cli.main()

        mock_pp.assert_called_once_with(tmp_path, None)


class TestHookCoverageCheckDispatch:
    """--coverage-check dispatches to _mode_coverage_check, not _mode_prepush."""

    def test_coverage_check_flag_calls_mode_coverage_check(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--coverage-check"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_coverage_check", return_value=True) as mock_cc,
            patch("skill_eval.cli._mode_prepush") as mock_prepush,
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        mock_cc.assert_called_once_with(tmp_path)
        mock_prepush.assert_not_called()
        assert exc.value.code == 0


# ── Group 1b: _detect_changed_skills ────────────────────────────────────────


class TestDetectChangedSkills:
    """_detect_changed_skills(repo_root, changed, candidate_skill_dirs)."""

    def test_skill_md_change_detected(self, tmp_path):
        from skill_eval.cli import _detect_changed_skills

        repo, skill_dir = _make_repo(tmp_path)
        changed = ["code-quality/skills/quality-gate/SKILL.md"]

        result = _detect_changed_skills(repo, changed, [skill_dir])

        assert result == {skill_dir}

    def test_per_skill_reference_change_detected(self, tmp_path):
        from skill_eval.cli import _detect_changed_skills

        repo, skill_dir = _make_repo(tmp_path)
        changed = ["code-quality/skills/quality-gate/references/checklist.md"]

        result = _detect_changed_skills(repo, changed, [skill_dir])

        assert result == {skill_dir}

    def test_unrelated_file_not_detected(self, tmp_path):
        from skill_eval.cli import _detect_changed_skills

        repo, skill_dir = _make_repo(tmp_path)
        changed = ["README.md", "dev-guard/hooks/tool-selection-guard.py"]

        result = _detect_changed_skills(repo, changed, [skill_dir])

        assert result == set()

    def test_plugin_reference_change_resolves_bundling_skill(self, tmp_path):
        from skill_eval.cli import _detect_changed_skills

        repo, skill_dir = _make_repo(tmp_path)
        (repo / "code-quality" / "references" / "checklist.md").write_text("# Checklist\n")
        _write_skill_md(skill_dir, "# Skill\nSee `code-quality/references/checklist.md`.\n")
        changed = ["code-quality/references/checklist.md"]

        result = _detect_changed_skills(repo, changed, [skill_dir])

        assert result == {skill_dir}

    def test_plugin_reference_change_skips_skill_that_does_not_bundle_it(self, tmp_path):
        from skill_eval.cli import _detect_changed_skills

        repo, skill_dir = _make_repo(tmp_path)
        _write_skill_md(skill_dir, "# Skill\nNo references here.\n")
        changed = ["code-quality/references/checklist.md"]

        result = _detect_changed_skills(repo, changed, [skill_dir])

        assert result == set()


# ── Group 1c: _mode_coverage_check ──────────────────────────────────────────


class TestModeCoverageCheck:
    """_mode_coverage_check: non-blocking — always returns True."""

    def test_no_changed_skills_returns_true(self, tmp_path):
        from skill_eval import cli

        with (
            patch("skill_eval.cli._merge_base", return_value="abc123"),
            patch("skill_eval.cli._changed_files", return_value=["README.md"]),
            patch("skill_eval.cli._detect_changed_skills", return_value=set()),
        ):
            assert cli._mode_coverage_check(tmp_path) is True

    def test_covered_skill_not_touched_flags_but_returns_true(self, tmp_path, capsys):
        """swarm.json is a real, checked-in test_cases file — exercises the
        'has coverage but wasn't touched' branch against real repo state."""
        from skill_eval import cli

        skill_dir = tmp_path / "code-quality" / "skills" / "swarm"
        skill_dir.mkdir(parents=True)

        with (
            patch("skill_eval.cli._merge_base", return_value="abc123"),
            patch(
                "skill_eval.cli._changed_files",
                return_value=["code-quality/skills/swarm/SKILL.md"],
            ),
            patch("skill_eval.cli._detect_changed_skills", return_value={skill_dir}),
        ):
            result = cli._mode_coverage_check(tmp_path)

        assert result is True
        captured = capsys.readouterr()
        assert "swarm" in captured.out
        assert "was not updated" in captured.out

    def test_uncovered_skill_flags_missing_test_cases(self, tmp_path, capsys):
        from skill_eval import cli

        skill_dir = tmp_path / "code-quality" / "skills" / "definitely-fake-skill-xyz"
        skill_dir.mkdir(parents=True)

        with (
            patch("skill_eval.cli._merge_base", return_value="abc123"),
            patch(
                "skill_eval.cli._changed_files",
                return_value=["code-quality/skills/definitely-fake-skill-xyz/SKILL.md"],
            ),
            patch("skill_eval.cli._detect_changed_skills", return_value={skill_dir}),
        ):
            result = cli._mode_coverage_check(tmp_path)

        assert result is True
        captured = capsys.readouterr()
        assert "no eval coverage" in captured.out

    def test_merge_base_failure_returns_true(self, tmp_path):
        from skill_eval import cli

        with patch(
            "skill_eval.cli._merge_base",
            side_effect=subprocess.CalledProcessError(1, "git"),
        ):
            assert cli._mode_coverage_check(tmp_path) is True


class TestHookCompositionDispatch:
    """--composition dispatches to _mode_composition, not _mode_prepush."""

    def test_composition_flag_calls_mode_composition(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--composition", "/some/path.json"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_composition", return_value=True) as mock_comp,
            patch("skill_eval.cli._mode_prepush") as mock_prepush,
            pytest.raises(SystemExit),
        ):
            cli.main()

        mock_comp.assert_called_once_with(Path("/some/path.json"), tmp_path, None, 1, None, None)
        mock_prepush.assert_not_called()

    def test_composition_name_flag_forwarded(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(
                sys,
                "argv",
                [
                    *("hook", "--composition", "/p.json"),
                    *("--composition-name", "my-comp", "--trials", "3"),
                ],
            ),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._mode_composition", return_value=True) as mock_comp,
            pytest.raises(SystemExit),
        ):
            cli.main()

        mock_comp.assert_called_once_with(Path("/p.json"), tmp_path, "my-comp", 3, None, None)


# ── Group 1d: CLI configuration errors and baseline model ───────────────────


class TestCliConfiguration:
    def test_missing_backend_exits_2_before_any_eval(self, tmp_path, monkeypatch, capsys):
        from skill_eval import cli

        monkeypatch.delenv("SKILL_EVAL_BACKEND")
        with (
            patch.object(sys, "argv", ["cli", "--all"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._skill_dirs_with_test_cases", return_value=[tmp_path]),
            patch("skill_eval.cli._deferred_imports") as imports,
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 2
        assert "SKILL_EVAL_BACKEND" in capsys.readouterr().err
        imports.assert_not_called()

    def test_coverage_check_needs_no_backend(self, tmp_path, monkeypatch):
        from skill_eval import cli

        monkeypatch.delenv("SKILL_EVAL_BACKEND")
        with (
            patch.object(sys, "argv", ["cli", "--coverage-check"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch("skill_eval.cli._merge_base", return_value="abc"),
            patch("skill_eval.cli._changed_files", return_value=[]),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 0

    @pytest.mark.parametrize(
        "args",
        [["--composition-name", "x"], ["--trials", "2"], ["--composition", "c", "--trials", "0"]],
    )
    def test_invalid_flag_combinations_rejected(self, args):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["cli", *args]),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 2

    def test_baseline_model_round_trip(self, tmp_path, monkeypatch, capsys):
        """_write_baselines records the model that _warn_on_baseline_model compares."""
        from skill_eval import cli

        path = tmp_path / "baselines.json"
        path.write_text(json.dumps({"baselines": {"old": {"scores": {"m": 0.5}}}}))
        monkeypatch.setattr(cli, "_BASELINES_PATH", path)

        cli._write_baselines([{"skill": "new", "scores": {"m": 1.0}}], "claude-sonnet-5-5")
        written = json.loads(path.read_text())
        assert written["old"] == {"scores": {"m": 0.5}}
        assert written["new"]["model"] == "claude-sonnet-5-5"

        cli._warn_on_baseline_model("claude-sonnet-5-5", ["new", "absent"])
        assert capsys.readouterr().err == ""
        cli._warn_on_baseline_model("claude-sonnet-4-6", ["old"])
        assert "noise alone" in capsys.readouterr().err
        cli._warn_on_baseline_model("claude-sonnet-4-6", ["new"])
        assert "scored by claude-sonnet-5-5, not claude-sonnet-4-6" in capsys.readouterr().err


# ── Group 1e: _mode_composition ──────────────────────────────────────────────


class TestModeComposition:
    """The composition mode, with the chain engine and judge faked."""

    @pytest.fixture
    def run(self, tmp_path):
        from skill_eval import cli
        from skill_eval.runner import CompositionResult

        configs = [{"name": n, "steps": [{}, {}]} for n in ("base", "longer")]
        comp = {"name": "comp", "configs": configs, "rubrics": ["r1"]}
        config = tmp_path / "c.json"
        config.write_text(json.dumps({"compositions": [comp]}))

        def _run(
            base=0.9,
            longer=0.9,
            engine_error=None,
            judge_error=None,
            metric="m",
            name=None,
            trials=1,
            scored=1,
            path=config,
            max_cost=1000,
            resume=None,
            fingerprint=None,
        ):
            results = {
                n: CompositionResult(
                    n,
                    [],
                    {} if s is None else {metric: s},
                    None if s is None else [{metric: s}] * scored,
                    s is None,
                )
                for n, s in (("base", base), ("longer", longer))
            }
            with (
                patch("skill_eval.judge.ClaudeJudge") as judge,
                patch(
                    "skill_eval.runner.run_composition_eval",
                    return_value=results,
                    side_effect=engine_error,
                ) as engine,
                patch(
                    "skill_eval.runner.composition_fingerprint",
                    return_value=fingerprint or {"model": "m"},
                ),
            ):
                judge.return_value.preflight.side_effect = judge_error
                self.judge = judge
                passed = cli._mode_composition(path, tmp_path, name, trials, max_cost, resume)
            return passed, engine

        return _run

    def test_pass_prints_cost_and_scores(self, run, capsys):
        passed, engine = run(trials=3, scored=3)
        out = capsys.readouterr().out
        assert passed is True
        assert engine.call_args.kwargs["n_trials"] == 3
        assert "12 claude session(s), capped at $5 each ($60 in total)" in out
        assert "about 30 judge calls" in out
        assert "directional" not in out
        assert "longer (vs base)" in out

    def test_steps_and_judge_calls_share_one_limit(self, run):
        spend = run(max_cost=7)[1].call_args.kwargs["spend"]
        assert spend.limit_usd == 7
        assert self.judge.call_args.kwargs["spend"] is spend

    def test_unattended_run_without_a_limit_is_refused(self, run, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", MagicMock(**{"isatty.return_value": False}))
        passed, engine = run(max_cost=None)
        assert passed is False
        engine.assert_not_called()
        captured = capsys.readouterr()
        assert "--max-cost" in captured.err
        # 4 steps at $5, plus 10 judge calls that read 100,000 tokens and write 16,384.
        assert f"could reach ${20 + 10 * (0.3 + 16_384 * 15 / 1e6):,.2f}" in captured.out

    def test_single_trial_is_labelled_directional(self, run, capsys):
        run()
        assert "directional only" in capsys.readouterr().out

    def test_unusable_judge_stops_before_any_chain(self, run, capsys):
        passed, engine = run(judge_error=RuntimeError("credit balance is too low"))
        assert passed is False
        engine.assert_not_called()
        err = capsys.readouterr().err
        assert "STOPPED: The judge is not usable: credit balance is too low" in err
        assert "INCOMPLETE, not a regression" in err

    def test_no_compositions_passes(self, run, tmp_path):
        empty = tmp_path / "empty.json"
        empty.write_text('{"compositions": []}')
        assert run(path=empty)[0] is True

    def test_degradation_fails(self, run, capsys):
        assert run(longer=0.5)[0] is False
        assert "DEGRADATION DETECTED" in capsys.readouterr().out

    def test_infra_error_fails(self, run, capsys):
        assert run(longer=None)[0] is False
        assert "comp/longer: infra error" in capsys.readouterr().err

    def test_engine_exception_fails(self, run, capsys):
        assert run(engine_error=RuntimeError("boom"))[0] is False
        assert "boom" in capsys.readouterr().err

    def test_assertion_that_every_config_fails_is_a_failure(self, run, capsys):
        assert run(base=0.0, longer=0.0, metric="Contains Assertion Metric")[0] is False
        assert "comp/base: an assertion failed" in capsys.readouterr().err

    def test_incomplete_trials_are_not_a_pass(self, run, capsys):
        """Averages that leave out failed trials must not exit 0, or look like a regression."""
        assert run(trials=3, longer=0.1)[0] is False
        captured = capsys.readouterr()
        assert "INCOMPLETE, not a regression: comp/base (1/3 trials)" in captured.err
        assert "--resume " in captured.err
        assert "DEGRADATION" not in captured.out
        assert "1/3 trials scored" in captured.out
        assert "left out of the average" in captured.err

    def test_wrong_model_stops_remaining_compositions(self, run, capsys):
        from skill_eval.settings import WrongModelError

        assert run(engine_error=WrongModelError("gemini answered"))[0] is False
        assert "STOPPED: gemini answered" in capsys.readouterr().err

    def test_unknown_name_and_missing_file_fail_without_running(self, run, tmp_path):
        for kwargs in ({"name": "nope"}, {"path": tmp_path / "absent.json"}):
            passed, engine = run(**kwargs)
            assert passed is False
            engine.assert_not_called()


# ── Group 1f: _eval_skills ───────────────────────────────────────────────────


class TestEvalSkills:
    """The main eval loop, with the judge and run_eval faked."""

    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        from skill_eval import cli

        path = tmp_path / "baselines.json"
        path.write_text(json.dumps({"fix": {"scores": {"m": 0.8}}}))
        monkeypatch.setattr(cli, "_BASELINES_PATH", path)

        def _run(result, judge_error=None, extra_skill=None, **kwargs):
            skills = [tmp_path / s for s in ("fix", extra_skill) if s]

            def fake_eval(skill, bundle, cases, rubrics, judge):
                if isinstance(result, Exception):
                    raise result
                if skill == extra_skill:
                    raise RuntimeError("crashed")
                return {"skill": skill, "per_case_scores": {}, "pass_rate": 1.0} | result

            with (
                patch("skill_eval.judge.ClaudeJudge") as judge,
                patch("skill_eval.runner.resolve_skill_bundle", return_value="# bundle"),
                patch("skill_eval.runner.load_baselines", return_value={"fix": {"m": 0.8}}),
                patch("skill_eval.runner.reset_progress_log"),
                patch("skill_eval.runner.run_eval", side_effect=fake_eval) as evaluate,
            ):
                judge.return_value.preflight.side_effect = judge_error
                passed = cli._eval_skills(skills, tmp_path, **{"max_cost": 1000} | kwargs)
            return passed, judge, evaluate, json.loads(path.read_text())

        return _run

    def test_matching_baseline_passes_with_configured_judge(self, run):
        passed, judge, evaluate, _ = run({"scores": {"m": 0.8}})
        assert passed is True
        assert judge.call_args.args[0].model == "direct-200-claude-sonnet-4-6"
        assert evaluate.call_args.args[4] is judge.return_value

    def test_regression_fails(self, run, capsys):
        assert run({"scores": {"m": 0.1}})[0] is False
        assert "REGRESSIONS DETECTED" in capsys.readouterr().err

    def test_judge_calls_count_towards_the_limit(self, run):
        judge = run({"scores": {"m": 0.8}}, max_cost=7)[1]
        assert judge.call_args.kwargs["spend"].limit_usd == 7

    def test_all_errors_fail_instead_of_passing(self, run, capsys):
        assert run(RuntimeError("boom"))[0] is False
        err = capsys.readouterr().err
        assert "All evaluations failed" in err
        assert "INCOMPLETE, not a regression. NOT FULLY EVALUATED: fix" in err

    def test_unusable_judge_stops_before_any_eval(self, run, capsys):
        passed, _, evaluate, _ = run({"scores": {}}, judge_error=RuntimeError("no credit"))
        assert passed is False
        evaluate.assert_not_called()
        assert "no credit" in capsys.readouterr().err

    def test_update_baselines_records_scores_and_model(self, run):
        passed, _, _, saved = run({"scores": {"m": 0.1}}, update_baselines=True)
        assert passed is True
        assert saved["fix"]["scores"] == {"m": 0.1}
        assert saved["fix"]["model"] == "claude-sonnet-4-6"

    def test_one_errored_skill_fails_the_run(self, run, capsys):
        """A crash in one skill must not hide behind another skill's pass."""
        assert run({"scores": {"m": 0.8}}, extra_skill="swarm")[0] is False
        assert "NOT FULLY EVALUATED: swarm" in capsys.readouterr().err

    def test_partly_failed_skill_does_not_pass(self, run, capsys):
        """An average over the cases that happened to work is not a pass."""
        assert run({"scores": {"m": 0.9}, "infra_failures": 2})[0] is False
        assert "cases failed" in capsys.readouterr().err

    @pytest.mark.parametrize("infra_error", [False, True])
    def test_failed_calls_are_not_called_a_regression(self, run, capsys, infra_error):
        """A metric without scores looks like a drop to compare_baselines."""
        assert run({"scores": {}, "infra_failures": 2, "infra_error": infra_error})[0] is False
        captured = capsys.readouterr()
        assert "INCOMPLETE, not a regression. NOT FULLY EVALUATED: fix" in captured.err
        assert "REGRESSIONS" not in captured.err
        assert "FAIL" not in captured.out

    @pytest.mark.parametrize("flag", [{"infra_error": True}, {"infra_failures": 1}])
    def test_update_baselines_skips_infra_errors(self, run, flag):
        saved = run({"scores": {"m": 0.0}} | flag, update_baselines=True)[3]
        assert saved["fix"] == {"scores": {"m": 0.8}}


# ── Group 2: load_eval_config ─────────────────────────────────────────────────


class TestLoadEvalConfig:
    """load_eval_config(skill_name) reads from test_cases/<skill_name>.json."""

    def test_missing_skill_returns_shell_dict(self):
        result = load_eval_config("nonexistent-skill-xyz")
        assert result["skill_name"] == "nonexistent-skill-xyz"
        assert result["rubrics"] == []
        assert result["test_cases"] == []

    def test_path_traversal_returns_shell_dict(self):
        result = load_eval_config("../../../etc/passwd")
        assert result["rubrics"] == []
        assert result["test_cases"] == []

    def test_backslash_traversal_returns_shell_dict(self):
        result = load_eval_config("..\\..\\etc\\passwd")
        assert result["rubrics"] == []
        assert result["test_cases"] == []


# ── Group 3: load_baselines ───────────────────────────────────────────────────


class TestLoadBaselines:
    """load_baselines(Path) — missing file returns {}; both JSON formats work."""

    def test_missing_file_returns_empty(self, tmp_path):
        result = load_baselines(tmp_path / "baselines.json")
        assert result == {}

    def test_flat_format_loaded(self, tmp_path):
        bl = tmp_path / "baselines.json"
        _write_baselines(bl, {"quality-gate": {"anti_deferral": 0.85}})
        result = load_baselines(bl)
        assert result["quality-gate"]["anti_deferral"] == pytest.approx(0.85)

    def test_wrapped_format_unwrapped(self, tmp_path):
        bl = tmp_path / "baselines.json"
        _write_baselines(bl, {"baselines": {"quality-gate": {"anti_deferral": 0.9}}})
        result = load_baselines(bl)
        assert result["quality-gate"]["anti_deferral"] == pytest.approx(0.9)


# ── Group 4: compare_baselines ────────────────────────────────────────────────


class TestCompareBaselines:
    """compare_baselines(results, baselines) → tuple[bool, str]."""

    def test_no_baseline_returns_pass(self):
        passed, report = compare_baselines(_run_result("new-skill", {}), {})
        assert passed is True
        assert "new-skill" in report

    def test_score_above_baseline_passes(self):
        results = _run_result("quality-gate", {"anti_deferral": 0.9})
        passed, _ = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.85}})
        assert passed is True

    def test_large_drop_fails(self):
        results = _run_result("quality-gate", {"anti_deferral": 0.7})
        passed, report = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.9}})
        assert passed is False
        assert "REGRESSION" in report

    def test_drop_within_threshold_passes(self):
        """0.10 drop is below default threshold of 0.15."""
        results = _run_result("quality-gate", {"anti_deferral": 0.80})
        passed, _ = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.90}})
        assert passed is True

    def test_moderate_drop_passes(self):
        """Drop of 0.14 is below threshold of 0.15 → pass."""
        results = _run_result("quality-gate", {"anti_deferral": 0.76})
        passed, _ = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.90}})
        assert passed is True

    def test_drop_just_over_threshold_fails(self):
        results = _run_result("quality-gate", {"anti_deferral": 0.74})
        passed, _ = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.90}})
        assert passed is False

    def test_missing_metric_in_current_fails(self):
        results = _run_result("quality-gate", {})
        passed, report = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.9}})
        assert passed is False
        assert "missing" in report.lower()

    def test_custom_threshold_respected(self):
        results = _run_result("quality-gate", {"anti_deferral": 0.82})
        passed, _ = compare_baselines(
            results, {"quality-gate": {"anti_deferral": 0.90}}, threshold=0.10
        )
        assert passed is True

    def test_report_contains_skill_name(self):
        results = _run_result("fix", {"instruction_adherence": 0.88})
        _, report = compare_baselines(results, {"fix": {"instruction_adherence": 0.85}})
        assert "fix" in report

    def test_infra_error_returns_false(self):
        results = {**_run_result("quality-gate", {}), "infra_error": True}
        passed, report = compare_baselines(results, {"quality-gate": {"anti_deferral": 0.9}})
        assert passed is False
        assert "INFRA ERROR" in report


# ── Group 5: resolve_skill_bundle ─────────────────────────────────────────────


class TestResolveSkillBundle:
    """resolve_skill_bundle(skill_dir, repo_root) — path resolution and boundary check."""

    def test_skill_md_only_returns_string(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        _write_skill_md(skill_dir, "# Test Skill\nNo references.\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Test Skill" in result

    def test_missing_skill_md_returns_none(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is None

    def test_backtick_reference_included(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "rubrics.md").write_text("# Rubric content\n")
        _write_skill_md(skill_dir, "# Skill\nSee `references/rubrics.md`.\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Rubric content" in result

    def test_angle_bracket_reference_included(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "prompts.md").write_text("# Subagent prompt\n")
        _write_skill_md(skill_dir, "# Skill\n<see references/prompts.md, Domain: Sec>\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Subagent prompt" in result

    def test_path_traversal_excluded(self, tmp_path):
        """Reference resolving outside repo root must not be read."""
        repo, skill_dir = _make_repo(tmp_path)
        _write_skill_md(skill_dir, "# Skill\nSee `../../references/evil.md`.\n")
        (tmp_path / "evil.md").write_text("EVIL CONTENT\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "EVIL CONTENT" not in result

    def test_plugin_level_reference_resolved(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (repo / "code-quality" / "references" / "checklist.md").write_text("# Checklist\n")
        _write_skill_md(skill_dir, "# Skill\nSee `code-quality/references/checklist.md`.\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Checklist" in result

    def test_unknown_plugin_prefix_skipped(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        _write_skill_md(skill_dir, "# Skill\nSee `unknown-plugin/references/secret.md`.\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None  # no crash; prefix skipped

    def test_markdown_link_dot_slash_reference_included(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "foo.md").write_text("# Foo Reference Content\n")
        _write_skill_md(skill_dir, "# Skill\nSee [see foo](./references/foo.md).\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Foo Reference Content" in result

    def test_markdown_link_bare_and_deduplicated_with_backtick(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "foo.md").write_text("UNIQUE_FOO_MARKER\n")
        _write_skill_md(
            skill_dir,
            "# Skill\n"
            "See `references/foo.md`, [see foo](references/foo.md), "
            "and [see foo again](./references/foo.md).\n",
        )

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert result.count("UNIQUE_FOO_MARKER") == 1

    def test_markdown_link_plugin_relative_parent_resolved(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (repo / "code-quality" / "references" / "shared.md").write_text("# Shared Plugin Ref\n")
        _write_skill_md(skill_dir, "# Skill\nSee [shared](../../references/shared.md).\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Shared Plugin Ref" in result

    def test_transitive_one_hop_reference_included(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "local.md").write_text(
            "# Local Ref\n"
            "Links to [shared](../../../references/shared.md) and `references/sibling.md`.\n"
        )
        (skill_dir / "references" / "sibling.md").write_text("# Sibling Ref Content\n")
        (repo / "code-quality" / "references" / "shared.md").write_text(
            "# Transitive Shared Content\n"
        )
        _write_skill_md(skill_dir, "# Skill\nSee [local](./references/local.md).\n")

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "Local Ref" in result
        assert "Sibling Ref Content" in result
        assert "Transitive Shared Content" in result

    def test_circular_reference_between_hop1_files_deduplicated(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "hop0.md").write_text("UNIQUE_HOP0_MARKER\n")
        (skill_dir / "references" / "a.md").write_text(
            "UNIQUE_A_MARKER\nSee [b](./b.md) and `references/hop0.md`.\n"
        )
        (skill_dir / "references" / "b.md").write_text(
            "UNIQUE_B_MARKER\nSee [a](./a.md) and [hop0](../references/hop0.md).\n"
        )
        # SKILL.md only links hop0.md and a.md; b.md is reached via a.md's ./b.md link in hop 1
        _write_skill_md(
            skill_dir,
            "# Skill\nSee [hop0](./references/hop0.md) and [a](./references/a.md).\n",
        )

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert result.count("UNIQUE_HOP0_MARKER") == 1
        assert result.count("UNIQUE_A_MARKER") == 1
        assert result.count("UNIQUE_B_MARKER") == 1
        assert result.count("## a.md") == 1
        assert result.count("## b.md") == 1
        assert result.count("## hop0.md") == 1

    def test_skill_root_sibling_markdown_link_included(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "xml-reference.md").write_text("XML_REFERENCE_SIBLING_CONTENT\n")
        _write_skill_md(
            skill_dir,
            "# Drawio Skill\nRead [{skill_dir}/xml-reference.md](./xml-reference.md).\n",
        )

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "XML_REFERENCE_SIBLING_CONTENT" in result
        assert "## xml-reference.md" in result

    def test_second_hop_and_non_local_hop1_not_followed(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "hop1.md").write_text(
            "HOP1_CONTENT\nSee `references/hop2.md`.\n"
        )
        (skill_dir / "references" / "hop2.md").write_text(
            "HOP2_CONTENT\nSee `references/hop3.md`.\n"
        )
        (skill_dir / "references" / "hop3.md").write_text("HOP3_EXCLUDED_CONTENT\n")
        (repo / "code-quality" / "references" / "shared.md").write_text(
            "SHARED_PLUGIN_CONTENT\nSee `references/from-shared.md`.\n"
        )
        (skill_dir / "references" / "from-shared.md").write_text("FROM_SHARED_EXCLUDED_CONTENT\n")
        _write_skill_md(
            skill_dir,
            "# Skill\nSee [hop1](./references/hop1.md) and [shared](../../references/shared.md).\n",
        )

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "HOP1_CONTENT" in result
        assert "HOP2_CONTENT" in result
        assert "SHARED_PLUGIN_CONTENT" in result
        assert "HOP3_EXCLUDED_CONTENT" not in result
        assert "FROM_SHARED_EXCLUDED_CONTENT" not in result

    def test_markdown_link_path_traversal_outside_repo_rejected(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (tmp_path / "evil.md").write_text("EVIL_ROOT_CONTENT\n")
        outside_refs = tmp_path / "references"
        outside_refs.mkdir(exist_ok=True)
        (outside_refs / "evil.md").write_text("EVIL_REF_CONTENT\n")
        _write_skill_md(
            skill_dir,
            "# Skill\n"
            "See [evil](../../../../evil.md) and [evil ref](../../../../references/evil.md).\n",
        )

        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        assert result is not None
        assert "EVIL_ROOT_CONTENT" not in result
        assert "EVIL_REF_CONTENT" not in result

    def test_markdown_link_redos_non_matching_repeated_dot_slash(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        pathological_link = "[other](" + "./" * 25 + "other.md)"
        _write_skill_md(skill_dir, f"# Skill\nSee {pathological_link}.\n")

        start = time.monotonic()
        result = resolve_skill_bundle(skill_dir, repo_root=repo)
        elapsed = time.monotonic() - start

        assert result is not None
        assert elapsed < 1.0

    def test_git_ref_mode_resolves_parent_and_one_hop_references(self, tmp_path):
        repo, skill_dir = _make_repo(tmp_path)
        (skill_dir / "references" / "local.md").write_text(
            "# Local Git Ref\nLinks to [shared](../../../references/shared.md).\n"
        )
        (repo / "code-quality" / "references" / "shared.md").write_text("# Shared Git Ref\n")
        _write_skill_md(skill_dir, "# Skill\nSee [local](./references/local.md).\n")

        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        result = resolve_skill_bundle(skill_dir, git_ref="HEAD", repo_root=repo)
        assert result is not None
        assert "Local Git Ref" in result
        assert "Shared Git Ref" in result


# ── Group 6: ContainsMetric ───────────────────────────────────────────────────


class TestContainsMetric:
    """ContainsMetric — deterministic substring scoring via LLMTestCase."""

    def test_all_expected_present_scores_1(self):
        m = ContainsMetric(expected=["Correctness", "Security"], forbidden=[])
        m.measure(_tc("Correctness and Security checked."))
        assert m.score == pytest.approx(1.0)
        assert m.is_successful() is True

    def test_missing_expected_scores_below_1(self):
        m = ContainsMetric(expected=["Correctness", "Missing"], forbidden=[])
        m.measure(_tc("Correctness is here."))
        assert m.score < 1.0

    def test_forbidden_present_scores_0(self):
        m = ContainsMetric(expected=[], forbidden=["deferred"])
        m.measure(_tc("This is deferred to a later phase."))
        assert m.score == pytest.approx(0.0)
        assert m.is_successful() is False

    def test_forbidden_absent_scores_1(self):
        m = ContainsMetric(expected=[], forbidden=["deferred"])
        m.measure(_tc("All requirements implemented."))
        assert m.score == pytest.approx(1.0)

    def test_empty_lists_scores_1(self):
        m = ContainsMetric(expected=[], forbidden=[])
        m.measure(_tc("Anything."))
        assert m.score == pytest.approx(1.0)
        assert m.is_successful() is True

    def test_case_insensitive_expected(self):
        m = ContainsMetric(expected=["correctness"], forbidden=[])
        m.measure(_tc("CORRECTNESS matters."))
        assert m.score == pytest.approx(1.0)

    def test_case_insensitive_forbidden(self):
        m = ContainsMetric(expected=[], forbidden=["DEFERRED"])
        m.measure(_tc("This work is deferred."))
        assert m.score == pytest.approx(0.0)

    def test_partial_expected_gives_partial_score(self):
        m = ContainsMetric(expected=["A", "B", "C"], forbidden=[])
        m.measure(_tc("Only A is here."))
        assert 0.0 < m.score < 1.0

    def test_name_is_string(self):
        m = ContainsMetric(expected=[], forbidden=[])
        assert isinstance(m.name, str)
        assert len(m.name) > 0

    def test_is_successful_false_before_measure(self):
        m = ContainsMetric(expected=["x"], forbidden=[])
        assert m.is_successful() is False

    def test_reason_set_on_failure(self):
        m = ContainsMetric(expected=["missing"], forbidden=[])
        m.measure(_tc("nothing here"))
        assert m.reason is not None
        assert "missing" in m.reason.lower()

    def test_reason_set_on_success(self):
        m = ContainsMetric(expected=["hello"], forbidden=[])
        m.measure(_tc("hello world"))
        assert m.reason is not None


# ── Group 7: build_assertion_metrics ─────────────────────────────────────────


class TestBuildAssertionMetrics:
    """build_assertion_metrics(list[str]) → single ContainsMetric."""

    def test_returns_contains_metric_instance(self):
        result = build_assertion_metrics(["contains: Correctness"])
        assert isinstance(result, ContainsMetric)

    def test_contains_prefix_populates_expected(self):
        result = build_assertion_metrics(["contains: Correctness", "contains: Security"])
        assert "correctness" in result.expected
        assert "security" in result.expected

    def test_not_contains_prefix_populates_forbidden(self):
        result = build_assertion_metrics(["not-contains: deferred"])
        assert "deferred" in result.forbidden

    def test_mixed_populates_both_lists(self):
        result = build_assertion_metrics(
            ["contains: SELF-SCOPING", "not-contains: future iteration"]
        )
        assert "self-scoping" in result.expected
        assert "future iteration" in result.forbidden

    def test_empty_list_produces_empty_metric(self):
        result = build_assertion_metrics([])
        assert result.expected == []
        assert result.forbidden == []

    def test_unknown_prefix_skipped_no_crash(self):
        result = build_assertion_metrics(["invalid: something"])
        assert result.expected == []
        assert result.forbidden == []


# ── Group 8: Score anchoring in rubrics ─────────────────────────────────────


class TestNewCompetencyRubrics:
    """Verify skill-goal rubrics exist with the right structure."""

    def test_new_rubrics_registered(self):
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name in SKILL_GOAL_RUBRICS:
            assert name in RUBRIC_REGISTRY, f"Rubric {name!r} not in RUBRIC_REGISTRY"

    def test_new_rubrics_have_evaluation_steps(self):
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name in SKILL_GOAL_RUBRICS:
            rubric = RUBRIC_REGISTRY[name]
            assert "evaluation_steps" in rubric, f"Rubric {name!r} missing evaluation_steps"
            assert len(rubric["evaluation_steps"]) >= 3, (
                f"Rubric {name!r} has {len(rubric['evaluation_steps'])} steps, expected >= 3"
            )

    def test_new_rubrics_have_score_anchors(self):
        from deepeval.metrics.g_eval import Rubric
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name in SKILL_GOAL_RUBRICS:
            rubric = RUBRIC_REGISTRY[name]
            anchoring = rubric["rubric"]
            assert len(anchoring) == 5, f"Rubric {name!r} has {len(anchoring)} anchors, expected 5"
            for entry in anchoring:
                assert isinstance(entry, Rubric), (
                    f"Rubric {name!r} anchor is {type(entry)}, expected Rubric"
                )
            ranges = [r.score_range for r in anchoring]
            assert ranges == [(0, 0), (3, 3), (5, 5), (8, 8), (10, 10)], (
                f"Rubric {name!r} score ranges: {ranges}"
            )

    def test_new_rubrics_evaluation_params(self):
        from deepeval.test_case import LLMTestCaseParams
        from skill_eval.rubrics import RUBRIC_REGISTRY

        expected_params = [
            LLMTestCaseParams.INPUT,
            LLMTestCaseParams.ACTUAL_OUTPUT,
            LLMTestCaseParams.EXPECTED_OUTPUT,
        ]
        for name in SKILL_GOAL_RUBRICS:
            rubric = RUBRIC_REGISTRY[name]
            assert rubric["evaluation_params"] == expected_params, (
                f"Rubric {name!r} evaluation_params: {rubric['evaluation_params']}"
            )

    def test_behavioral_rubrics_lack_expected_output(self):
        """Behavioral-only rubrics should NOT have EXPECTED_OUTPUT in params."""
        from deepeval.test_case import LLMTestCaseParams
        from skill_eval.rubrics import RUBRIC_REGISTRY

        behavioral_only = set(RUBRIC_REGISTRY) - SKILL_GOAL_RUBRICS
        for name in behavioral_only:
            params = RUBRIC_REGISTRY[name]["evaluation_params"]
            assert LLMTestCaseParams.EXPECTED_OUTPUT not in params, (
                f"Behavioral rubric {name!r} has EXPECTED_OUTPUT in evaluation_params"
            )


class TestScoreAnchoring:
    """Every rubric includes per-rubric Rubric objects for score-range guidance."""

    def test_all_rubrics_have_rubric_key(self):
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name, rubric in RUBRIC_REGISTRY.items():
            assert "rubric" in rubric, f"Rubric {name!r} missing 'rubric' key"
            assert isinstance(rubric["rubric"], list), (
                f"Rubric {name!r} 'rubric' should be a list of Rubric objects"
            )
            assert len(rubric["rubric"]) > 0, f"Rubric {name!r} has empty 'rubric' list"

    def test_per_rubric_anchoring_covers_full_range(self):
        """Each rubric's score anchoring should have 5 Rubric objects covering 0-10."""
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name, rubric in RUBRIC_REGISTRY.items():
            anchoring = rubric["rubric"]
            assert len(anchoring) == 5, f"Rubric {name!r} has {len(anchoring)} anchors, expected 5"
            ranges = [r.score_range for r in anchoring]
            assert ranges == [(0, 0), (3, 3), (5, 5), (8, 8), (10, 10)], (
                f"Rubric {name!r} score ranges not 5-point discrete scale: {ranges}"
            )

    def test_per_rubric_anchoring_has_outcomes(self):
        """Each Rubric object should have a non-empty expected_outcome."""
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name, rubric in RUBRIC_REGISTRY.items():
            for r in rubric["rubric"]:
                assert r.expected_outcome, (
                    f"Rubric {name!r}: empty expected_outcome for range {r.score_range}"
                )

    def test_per_rubric_anchoring_is_unique(self):
        """Each rubric should have distinct behavioral anchors, not shared."""
        from skill_eval.rubrics import RUBRIC_REGISTRY

        seen_outcomes: dict[str, str] = {}
        for name, rubric in RUBRIC_REGISTRY.items():
            # Check the first anchor's text is unique to this rubric.
            first_outcome = rubric["rubric"][0].expected_outcome
            assert first_outcome not in seen_outcomes, (
                f"Rubric {name!r} shares score anchoring with {seen_outcomes[first_outcome]!r}"
            )
            seen_outcomes[first_outcome] = name

    def test_evaluation_steps_are_criteria_only(self):
        """Evaluation steps should NOT contain score anchoring (that's in rubric now)."""
        from skill_eval.rubrics import RUBRIC_REGISTRY

        for name, rubric in RUBRIC_REGISTRY.items():
            for step in rubric["evaluation_steps"]:
                assert "Score anchoring" not in step, (
                    f"Rubric {name!r} still has score anchoring in evaluation_steps"
                )


# ── Group 9: load_context_layers ─────────────────────────────────────────


class TestLoadContextLayers:
    """load_context_layers discovers and loads CLAUDE.md files."""

    def test_project_claude_md_loaded(self, tmp_path):
        from skill_eval.runner import load_context_layers

        (tmp_path / "CLAUDE.md").write_text("# Project rules\n")
        layers = load_context_layers(repo_root=tmp_path)
        assert "project" in layers
        assert "Project rules" in layers["project"]

    def test_missing_repo_root_skips_project(self, tmp_path):
        from skill_eval.runner import load_context_layers

        layers = load_context_layers(repo_root=tmp_path)
        assert "project" not in layers

    def test_no_repo_root_returns_global_only(self):
        from skill_eval.runner import load_context_layers

        layers = load_context_layers(repo_root=None)
        # May or may not have "global" depending on ~/.claude/CLAUDE.md existing.
        assert "project" not in layers


# ── Group 10: build_metrics ─────────────────────────────────────────────


class TestBuildMetrics:
    """build_metrics raises ValueError for unknown rubric names."""

    def test_unknown_rubric_raises(self):
        from unittest.mock import MagicMock

        from skill_eval.runner import build_metrics

        mock_judge = MagicMock()
        mock_judge.get_model_name.return_value = "mock-judge"
        with pytest.raises(ValueError, match="Unknown rubric"):
            build_metrics(["nonexistent_rubric"], judge=mock_judge)


# ── Group 11: Nested baselines format ─────────────────────────────────────


class TestNestedBaselinesFormat:
    """load_baselines handles the new nested format with per_case_scores."""

    def test_nested_format_extracts_scores(self, tmp_path):
        bl = tmp_path / "baselines.json"
        _write_baselines(
            bl,
            {
                "quality-gate": {
                    "scores": {"anti_deferral": 0.85, "phase_completion": 0.70},
                    "per_case_scores": {
                        "anti_deferral": [0.8, 0.9],
                        "phase_completion": [0.7, 0.7],
                    },
                }
            },
        )
        result = load_baselines(bl)
        assert result["quality-gate"]["anti_deferral"] == pytest.approx(0.85)
        assert result["quality-gate"]["phase_completion"] == pytest.approx(0.70)

    def test_nested_format_ignores_per_case(self, tmp_path):
        """load_baselines returns only the scores dict, not per_case_scores."""
        bl = tmp_path / "baselines.json"
        _write_baselines(
            bl,
            {
                "fix": {
                    "scores": {"instruction_adherence": 0.5},
                    "per_case_scores": {"instruction_adherence": [0.4, 0.6]},
                }
            },
        )
        result = load_baselines(bl)
        assert "per_case_scores" not in result["fix"]

    def test_mixed_format_both_loaded(self, tmp_path):
        """A baselines file mixing old flat and new nested formats loads correctly."""
        bl = tmp_path / "baselines.json"
        _write_baselines(
            bl,
            {
                "fix": {"anti_deferral": 0.5},  # old flat
                "quality-gate": {
                    "scores": {"anti_deferral": 0.85},
                    "per_case_scores": {"anti_deferral": [0.8, 0.9]},
                },  # new nested
            },
        )
        result = load_baselines(bl)
        assert result["fix"]["anti_deferral"] == pytest.approx(0.5)
        assert result["quality-gate"]["anti_deferral"] == pytest.approx(0.85)


# ── Group 12: Multi-trial averaging (ClaudeJudge) ───────────────────


class TestMultiTrialAveraging:
    """Test multi-trial averaging logic in ClaudeJudge.generate().

    These tests mock _single_generate to avoid real API calls, testing only
    the averaging and fallback logic.
    """

    def _make_judge(self, k_samples=5):
        """Create a ClaudeJudge with a mocked client."""
        from skill_eval.judge import ClaudeJudge
        from skill_eval.settings import EvalSettings

        with patch("skill_eval.judge._build_client"):
            return ClaudeJudge(EvalSettings("anthropic", "claude-sonnet-4-6"), k_samples=k_samples)

    def test_single_trial_makes_one_call(self):
        """k_samples=1 should call _single_generate once."""
        judge = self._make_judge(k_samples=1)
        mock_result = type("R", (), {"score": 7.0, "reason": "good"})()
        with patch.object(judge, "_single_generate", return_value=mock_result) as mock_sg:
            judge.generate("prompt", schema=type("S", (), {}))
            mock_sg.assert_called_once()

    def test_multi_trial_averages_scores(self):
        """k_samples=3 should average the scores from 3 calls."""
        judge = self._make_judge(k_samples=3)

        class FakeSchema:
            def __init__(self, score=0, reason=""):
                self.score = score
                self.reason = reason

        results = [
            FakeSchema(score=6.0, reason="ok"),
            FakeSchema(score=8.0, reason="great"),
            FakeSchema(score=4.0, reason="meh"),
        ]
        call_count = {"n": 0}

        def mock_single_gen(prompt, schema=None):
            r = results[call_count["n"]]
            call_count["n"] += 1
            return r

        with patch.object(judge, "_single_generate", side_effect=mock_single_gen):
            result = judge.generate("prompt", schema=FakeSchema)
            assert result.score == pytest.approx(6.0)  # (6+8+4)/3
            assert result.reason == "great"  # from highest-scoring trial

    def test_multi_trial_skips_failed_samples(self):
        """If some trials fail, average over the successful ones."""
        judge = self._make_judge(k_samples=3)

        class FakeSchema:
            def __init__(self, score=0, reason=""):
                self.score = score
                self.reason = reason

        call_count = {"n": 0}

        def mock_single_gen(prompt, schema=None):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("API error")
            return FakeSchema(score=8.0, reason="good")

        with patch.object(judge, "_single_generate", side_effect=mock_single_gen):
            result = judge.generate("prompt", schema=FakeSchema)
            assert result.score == pytest.approx(8.0)  # 2 successes, both 8.0

    def test_all_trials_fail_falls_back_to_single(self):
        """If all K trials fail, fall back to one more call."""
        judge = self._make_judge(k_samples=3)

        class FakeSchema:
            def __init__(self, score=0, reason=""):
                self.score = score
                self.reason = reason

        call_count = {"n": 0}

        def mock_single_gen(prompt, schema=None):
            call_count["n"] += 1
            if call_count["n"] <= 3:
                raise RuntimeError("API error")
            return FakeSchema(score=5.0, reason="fallback")

        with patch.object(judge, "_single_generate", side_effect=mock_single_gen):
            result = judge.generate("prompt", schema=FakeSchema)
            assert result.score == pytest.approx(5.0)
            assert result.reason == "fallback"

    def test_no_schema_always_single_shot(self):
        """Skill execution (schema=None) should always use a single call."""
        judge = self._make_judge(k_samples=5)
        with patch.object(judge, "_single_generate", return_value="output") as mock_sg:
            result = judge.generate("prompt", schema=None)
            assert result == "output"
            mock_sg.assert_called_once()
            assert mock_sg.call_args[1]["schema"] is None

    def test_multi_trial_produces_continuous_scores(self):
        """With varied integer inputs, averaging should produce non-integer scores."""
        judge = self._make_judge(k_samples=4)

        class FakeSchema:
            def __init__(self, score=0, reason=""):
                self.score = score
                self.reason = reason

        scores = [3.0, 5.0, 4.0, 6.0]
        call_count = {"n": 0}

        def mock_single_gen(prompt, schema=None):
            r = FakeSchema(score=scores[call_count["n"]], reason="r")
            call_count["n"] += 1
            return r

        with patch.object(judge, "_single_generate", side_effect=mock_single_gen):
            result = judge.generate("prompt", schema=FakeSchema)
            assert result.score == pytest.approx(4.5)  # (3+5+4+6)/4
            # 4.5 is not one of the 11 discrete values (0.0, 0.1, ..., 1.0)
            # demonstrating the continuous score benefit


# ── Group 13: Eval integrity guard (--locked) ─────────────────────────────


class TestVerifyEvalIntegrity:
    """_verify_eval_integrity checks for uncommitted changes in skill-eval/."""

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        from skill_eval import cli

        repo = tmp_path / "repo"
        (repo / "skill-eval" / "skill_eval").mkdir(parents=True)
        (repo / "skill-eval" / "rubrics.py").write_text("a\n")
        (repo / "other.txt").write_text("a\n")
        for cmd in (["init"], ["add", "-A"], ["commit", "-m", "x"]):
            subprocess.run(["git", *cmd], cwd=repo, check=True, capture_output=True)
        monkeypatch.setattr(cli, "__file__", str(repo / "skill-eval" / "skill_eval" / "cli.py"))
        # Every make target runs from skill-eval/, not from the repository root.
        monkeypatch.chdir(repo / "skill-eval")
        return repo.resolve()

    def test_clean_repo_returns_true(self, repo):
        from skill_eval.cli import _verify_eval_integrity

        (repo / "other.txt").write_text("changed outside skill-eval\n")
        assert _verify_eval_integrity(repo) == (True, [])

    @pytest.mark.parametrize("staged", [False, True])
    def test_modified_file_is_reported(self, repo, staged):
        from skill_eval.cli import _verify_eval_integrity

        (repo / "skill-eval" / "rubrics.py").write_text("tampered\n")
        if staged:
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        assert _verify_eval_integrity(repo) == (False, ["skill-eval/rubrics.py"])

    def test_untracked_file_is_reported(self, repo):
        from skill_eval.cli import _verify_eval_integrity

        (repo / "skill-eval" / "conftest.py").write_text("x\n")
        assert _verify_eval_integrity(repo) == (False, ["skill-eval/conftest.py"])

    def test_git_failure_is_not_clean(self, repo):
        from skill_eval.cli import _verify_eval_integrity

        (repo / ".git").rename(repo / "not-git")
        clean, reasons = _verify_eval_integrity(repo)
        assert clean is False
        assert "git status failed" in reasons[0]


class TestLockedMode:
    """--locked flag blocks update-baselines and verifies integrity."""

    def test_locked_blocks_update_baselines(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--update-baselines", "--locked"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 1

    def test_locked_fails_on_dirty_eval(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all", "--locked"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch(
                "skill_eval.cli._verify_eval_integrity",
                return_value=(False, ["skill-eval/test_cases/fix.json"]),
            ),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        assert exc.value.code == 1

    def test_locked_passes_on_clean_eval(self, tmp_path, tty_stdin):
        from skill_eval import cli

        with (
            patch.object(sys, "argv", ["hook", "--all", "--locked"]),
            patch("skill_eval.cli._repo_root", return_value=tmp_path),
            patch(
                "skill_eval.cli._verify_eval_integrity",
                return_value=(True, []),
            ),
            patch("skill_eval.cli._mode_all", return_value=True) as mock_all,
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()

        mock_all.assert_called_once_with(tmp_path, None)
        assert exc.value.code == 0


# ── Group 14: load_fixture ─────────────────────────────────────────────────


class TestLoadFixture:
    """load_fixture(skill_name, fixture_key, repo_root) — fixture loading."""

    def test_load_fixture_returns_none_for_missing(self, tmp_path):
        """Missing fixture returns None."""
        result = load_fixture("nonexistent", "missing-fixture", repo_root=tmp_path)
        assert result is None

    def test_load_fixture_reads_existing(self, tmp_path):
        """Create tmp fixture, verify content loaded."""
        repo = _make_fixture(tmp_path, "quality-gate", "1-test", "Hello fixture\n")
        result = load_fixture("quality-gate", "1-test", repo_root=repo)
        assert result is not None
        assert "Hello fixture" in result

    def test_load_fixture_strips_frontmatter(self, tmp_path):
        """Fixture with YAML frontmatter returns only content after closing ---."""
        content = "---\nplanted: true\nseverity: high\n---\n# Real content\nBody here\n"
        repo = _make_fixture(tmp_path, "fix", "1-sec", content)
        result = load_fixture("fix", "1-sec", repo_root=repo)
        assert result is not None
        assert "planted" not in result
        assert "severity" not in result
        assert "Real content" in result
        assert "Body here" in result

    def test_load_fixture_path_boundary(self, tmp_path):
        """Symlink escaping repo_root returns None."""
        # Create a fixture outside repo_root via symlink.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("SECRET DATA")

        repo = tmp_path / "repo"
        fixture_dir = repo / "skill-eval" / "fixtures" / "evil"
        fixture_dir.mkdir(parents=True)
        (fixture_dir / "1-escape.md").symlink_to(outside / "secret.md")

        result = load_fixture("evil", "1-escape", repo_root=repo)
        # The symlink resolves outside repo_root — should be blocked.
        assert result is None or "SECRET DATA" not in (result or "")

    def test_load_fixture_invalid_chars(self, tmp_path):
        """skill_name or fixture_key with / or .. returns None."""
        assert load_fixture("../evil", "test", repo_root=tmp_path) is None
        assert load_fixture("fix", "../../etc/passwd", repo_root=tmp_path) is None
        assert load_fixture("skill/name", "key", repo_root=tmp_path) is None
        assert load_fixture("skill", "key/evil", repo_root=tmp_path) is None

    def test_load_fixture_strips_delimiters(self, tmp_path):
        """Fixture content containing execute_skill delimiters has those lines removed."""
        content = (
            "Some content\n"
            "=== SKILL INSTRUCTIONS ===\n"
            "More content\n"
            "=== END SKILL INSTRUCTIONS ===\n"
            "=== BEHAVIORAL CONTEXT (CLAUDE.md) ===\n"
            "=== END BEHAVIORAL CONTEXT ===\n"
            "Final content\n"
        )
        repo = _make_fixture(tmp_path, "test-skill", "1-delim", content)
        result = load_fixture("test-skill", "1-delim", repo_root=repo)
        assert result is not None
        assert "=== SKILL INSTRUCTIONS ===" not in result
        assert "=== END SKILL INSTRUCTIONS ===" not in result
        assert "=== BEHAVIORAL CONTEXT (CLAUDE.md) ===" not in result
        assert "=== END BEHAVIORAL CONTEXT ===" not in result
        assert "Some content" in result
        assert "More content" in result
        assert "Final content" in result


# ── Group 15: build_fixture_prompt ─────────────────────────────────────────


class TestBuildFixturePrompt:
    """build_fixture_prompt(skill, template, repo_root) — template substitution."""

    def test_build_fixture_prompt_substitutes(self, tmp_path):
        """{fixture:key} replaced; returns (str, False)."""
        _make_fixture(tmp_path, "fix", "1-sec", "Fixture body A")
        _make_fixture(tmp_path, "fix", "2-perf", "Fixture body B")
        template = "Review:\n{fixture:1-sec}\n---\n{fixture:2-perf}\n"
        result, has_missing = build_fixture_prompt("fix", template, repo_root=tmp_path)
        assert has_missing is False
        assert "Fixture body A" in result
        assert "Fixture body B" in result
        assert "{fixture:" not in result

    def test_build_fixture_prompt_missing_fixture(self, tmp_path):
        """Missing placeholder left as-is; returns (str, True)."""
        template = "Review:\n{fixture:nonexistent}\n"
        result, has_missing = build_fixture_prompt("fix", template, repo_root=tmp_path)
        assert has_missing is True
        assert "{fixture:nonexistent}" in result


# ── Group 16: Per-case rubric support ──────────────────────────────────────


class TestPerCaseRubrics:
    """Per-case rubrics field overrides config-level rubrics via run_eval."""

    def test_per_case_rubrics_override(self, tmp_path):
        """TC with rubrics field uses per-case rubrics, not config-level."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        captured_rubrics: list[list[str]] = []

        def capture_build(names, judge):
            captured_rubrics.append(list(names))
            return []

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with (
            patch.object(runner, "execute_skill", return_value="response"),
            patch.object(runner, "build_metrics", side_effect=capture_build),
        ):
            run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[
                    {
                        "id": 1,
                        "prompt": "test",
                        "rubrics": ["instruction_adherence"],
                        "assertions": [],
                    }
                ],
                rubric_names=["anti_deferral", "phase_completion"],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert len(captured_rubrics) == 1
        assert captured_rubrics[0] == ["instruction_adherence"]

    def test_per_case_rubrics_fallback(self, tmp_path):
        """TC without rubrics field uses config-level rubrics."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        captured_rubrics: list[list[str]] = []

        def capture_build(names, judge):
            captured_rubrics.append(list(names))
            return []

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with (
            patch.object(runner, "execute_skill", return_value="response"),
            patch.object(runner, "build_metrics", side_effect=capture_build),
        ):
            run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[{"id": 1, "prompt": "test", "assertions": []}],
                rubric_names=["anti_deferral", "phase_completion"],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert len(captured_rubrics) == 1
        assert captured_rubrics[0] == ["anti_deferral", "phase_completion"]

    def test_per_case_empty_rubrics_fallback(self, tmp_path):
        """TC with rubrics: [] falls through to config-level (empty list is falsy)."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        captured_rubrics: list[list[str]] = []

        def capture_build(names, judge):
            captured_rubrics.append(list(names))
            return []

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with (
            patch.object(runner, "execute_skill", return_value="response"),
            patch.object(runner, "build_metrics", side_effect=capture_build),
        ):
            run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[{"id": 1, "prompt": "test", "rubrics": [], "assertions": []}],
                rubric_names=["anti_deferral", "phase_completion"],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert len(captured_rubrics) == 1
        assert captured_rubrics[0] == ["anti_deferral", "phase_completion"]


# ── Group 17: expected_behaviors wiring ────────────────────────────────────


class TestExpectedBehaviorsWiring:
    """expected_behaviors list is joined and passed as LLMTestCase.expected_output."""

    def test_expected_behaviors_wired_as_expected_output(self, tmp_path):
        """run_eval passes expected_behaviors as expected_output to metrics."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        captured_tcs: list[LLMTestCase] = []

        class CapturingMetric:
            name = "capture"
            score = None

            def measure(self, tc):
                captured_tcs.append(tc)
                self.score = 0.5

            def is_successful(self):
                return True

        def capture_build(names, judge):
            return [CapturingMetric()]

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with (
            patch.object(runner, "execute_skill", return_value="response"),
            patch.object(runner, "build_metrics", side_effect=capture_build),
        ):
            run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[
                    {
                        "id": 1,
                        "prompt": "test",
                        "expected_behaviors": ["Finds SQL injection", "Reports path traversal"],
                        "assertions": [],
                    }
                ],
                rubric_names=["instruction_adherence"],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert any(
            tc.expected_output == "Finds SQL injection\nReports path traversal"
            for tc in captured_tcs
        )

    def test_expected_output_none_when_empty(self, tmp_path):
        """Without expected_behaviors, expected_output is None."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        captured_tcs: list[LLMTestCase] = []

        class CapturingMetric:
            name = "capture"
            score = None

            def measure(self, tc):
                captured_tcs.append(tc)
                self.score = 0.5

            def is_successful(self):
                return True

        def capture_build(names, judge):
            return [CapturingMetric()]

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with (
            patch.object(runner, "execute_skill", return_value="response"),
            patch.object(runner, "build_metrics", side_effect=capture_build),
        ):
            run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[{"id": 1, "prompt": "test", "assertions": []}],
                rubric_names=["instruction_adherence"],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert all(tc.expected_output is None for tc in captured_tcs)


# ── Group 18: load_eval_config validation ──────────────────────────────────


class TestLoadEvalConfigValidation:
    """Validation rules for load_eval_config."""

    def test_load_eval_config_raises_for_competency_rubric_without_expected_behaviors(
        self, tmp_path
    ):
        """ValueError raised when competency rubric used without expected_behaviors."""
        config = {
            "skill_name": "test-skill",
            "rubrics": ["review_comprehensiveness"],
            "test_cases": [
                {"id": 1, "prompt": "test", "assertions": []},
            ],
        }
        tc_file = tmp_path / "test-competency-validation.json"
        tc_file.write_text(json.dumps(config))
        with pytest.raises(ValueError, match="competency rubric"):
            load_eval_config("test-competency-validation", tc_dir=tmp_path)

    def test_load_eval_config_raises_for_empty_rubrics(self, tmp_path):
        """ValueError when rubrics is []."""
        config = {
            "skill_name": "test-empty-rubrics",
            "rubrics": [],
            "test_cases": [],
        }
        tc_file = tmp_path / "test-empty-rubrics.json"
        tc_file.write_text(json.dumps(config))
        with pytest.raises(ValueError, match="empty rubrics"):
            load_eval_config("test-empty-rubrics", tc_dir=tmp_path)


# ── Group 19: N-adjusted regression threshold ─────────────────────────────


class TestNAdjustedThreshold:
    """compare_baselines uses widened threshold for low N."""

    def test_compare_baselines_widened_threshold_for_low_n(self):
        """N=1 metric uses 1.5x threshold (0.225 instead of 0.15)."""
        # A drop of 0.20 should PASS with N=1 (threshold widened to 0.225)
        # but would FAIL with N>=3 (threshold stays 0.15).
        results = {
            "skill": "test-skill",
            "scores": {"anti_deferral": 0.70},
            "per_case_scores": {"anti_deferral": [0.70]},  # N=1
        }
        baselines = {"test-skill": {"anti_deferral": 0.90}}

        # Drop = 0.20, base threshold = 0.15, N=1 effective = 0.225
        # 0.20 < 0.225 -> pass
        passed, report = compare_baselines(results, baselines)
        assert passed is True, f"N=1 drop of 0.20 should pass with widened threshold: {report}"

        # Same drop with N=3 should fail (threshold stays at 0.15).
        results_n3 = {
            "skill": "test-skill",
            "scores": {"anti_deferral": 0.70},
            "per_case_scores": {"anti_deferral": [0.60, 0.70, 0.80]},  # N=3
        }
        passed_n3, report_n3 = compare_baselines(results_n3, baselines)
        assert passed_n3 is False, f"N=3 drop of 0.20 should fail: {report_n3}"


# ── Group 20: load_codebase_file ───────────────────────────────────────────


class TestLoadCodebaseFile:
    """Tests for load_codebase_file()."""

    def test_valid_codebase_ref(self, tmp_path):
        """Valid ref resolves correctly."""
        codebases = tmp_path / "skill-eval" / "codebases" / "test-repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "app.py").write_text("print('hello')")
        result = load_codebase_file("test-repo/src/app.py", repo_root=tmp_path)
        assert result == "print('hello')"

    def test_path_traversal_rejected(self, tmp_path):
        """.. in path is rejected."""
        result = load_codebase_file("../evil/file.py", repo_root=tmp_path)
        assert result is None

    def test_dotdot_in_path_rejected(self, tmp_path):
        """.. in nested path is rejected."""
        result = load_codebase_file("repo/../evil.py", repo_root=tmp_path)
        assert result is None

    def test_absolute_path_rejected(self, tmp_path):
        """Leading / is rejected."""
        result = load_codebase_file("repo//etc/passwd", repo_root=tmp_path)
        assert result is None

    def test_double_slash_rejected(self, tmp_path):
        """Empty path segment is rejected."""
        result = load_codebase_file("repo//file.py", repo_root=tmp_path)
        assert result is None

    def test_dot_segment_rejected(self, tmp_path):
        """Single . in path is rejected."""
        result = load_codebase_file("repo/./file.py", repo_root=tmp_path)
        assert result is None

    def test_missing_file_returns_none(self, tmp_path):
        """Non-existent file returns None."""
        result = load_codebase_file("repo/nonexistent.py", repo_root=tmp_path)
        assert result is None

    def test_no_slash_rejected(self, tmp_path):
        """Ref without slash is rejected (must be REPO/PATH)."""
        result = load_codebase_file("justfile.py", repo_root=tmp_path)
        assert result is None

    def test_symlink_escape_blocked(self, tmp_path):
        """Symlink pointing outside repo_root is blocked."""
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".py", delete=False) as f:
            f.write(b"evil content")
            evil_path = f.name
        try:
            codebases = tmp_path / "skill-eval" / "codebases" / "evil-repo"
            codebases.mkdir(parents=True)
            link = codebases / "escape.py"
            link.symlink_to(evil_path)
            result = load_codebase_file("evil-repo/escape.py", repo_root=tmp_path)
            assert result is None
        finally:
            Path(evil_path).unlink(missing_ok=True)

    def test_size_limit_enforced(self, tmp_path):
        """Files exceeding MAX size return None."""
        codebases = tmp_path / "skill-eval" / "codebases" / "big-repo"
        codebases.mkdir(parents=True)
        big_file = codebases / "huge.py"
        big_file.write_text("x" * 70000)  # > 65536
        result = load_codebase_file("big-repo/huge.py", repo_root=tmp_path)
        assert result is None

    def test_delimiter_stripping(self, tmp_path):
        """Prompt delimiter lines are stripped from codebase content."""
        codebases = tmp_path / "skill-eval" / "codebases" / "test-repo"
        codebases.mkdir(parents=True)
        content = "line1\n=== SKILL INSTRUCTIONS ===\nline3"
        (codebases / "file.py").write_text(content)
        result = load_codebase_file("test-repo/file.py", repo_root=tmp_path)
        assert result == "line1\nline3"

    def test_frontmatter_not_stripped(self, tmp_path):
        """YAML frontmatter is preserved (not stripped like fixtures)."""
        codebases = tmp_path / "skill-eval" / "codebases" / "test-repo"
        codebases.mkdir(parents=True)
        content = "---\nkey: value\n---\ncode here"
        (codebases / "file.py").write_text(content)
        result = load_codebase_file("test-repo/file.py", repo_root=tmp_path)
        assert "---" in result
        assert "key: value" in result


# ── Group 21: build_fixture_prompt codebase support ───────────────────────


class TestBuildFixturePromptCodebase:
    """Tests for {codebase:} placeholder resolution in build_fixture_prompt."""

    def test_codebase_placeholder_substituted(self, tmp_path):
        """Codebase placeholder is resolved."""
        codebases = tmp_path / "skill-eval" / "codebases" / "test-repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "app.py").write_text("from flask import Flask")
        template = "Review this: {codebase:test-repo/src/app.py}"
        result, has_missing = build_fixture_prompt("any-skill", template, repo_root=tmp_path)
        assert "from flask import Flask" in result
        assert not has_missing

    def test_missing_codebase_leaves_placeholder(self, tmp_path):
        """Missing codebase file leaves placeholder and sets has_missing."""
        template = "Review: {codebase:nonexistent/file.py}"
        result, has_missing = build_fixture_prompt("any-skill", template, repo_root=tmp_path)
        assert "{codebase:nonexistent/file.py}" in result
        assert has_missing

    def test_mixed_fixture_and_codebase(self, tmp_path):
        """Both fixture and codebase placeholders resolve."""
        # Create fixture
        fixtures = tmp_path / "skill-eval" / "fixtures" / "test-skill"
        fixtures.mkdir(parents=True)
        (fixtures / "1-test.md").write_text("fixture content here")
        # Create codebase file
        codebases = tmp_path / "skill-eval" / "codebases" / "test-repo"
        codebases.mkdir(parents=True)
        (codebases / "app.py").write_text("codebase content here")
        template = "{fixture:1-test} and {codebase:test-repo/app.py}"
        result, has_missing = build_fixture_prompt("test-skill", template, repo_root=tmp_path)
        assert "fixture content here" in result
        assert "codebase content here" in result
        assert not has_missing

    def test_codebase_only_prompt_resolved(self, tmp_path):
        """Prompt with only codebase placeholders (no fixtures) is resolved."""
        codebases = tmp_path / "skill-eval" / "codebases" / "repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "main.py").write_text("def main(): pass")
        template = "Analyze: {codebase:repo/src/main.py}"
        result, has_missing = build_fixture_prompt("any-skill", template, repo_root=tmp_path)
        assert "def main(): pass" in result
        assert not has_missing


# ── Group 22: Integration — codebase-only prompts through run_eval ────────


class TestCodebaseOnlyRunEval:
    """Verifies _eval_tc guard triggers build_fixture_prompt for codebase-only prompts."""

    def test_codebase_placeholder_resolved_through_eval_tc(self, tmp_path):
        """Codebase-only prompt is resolved when run_eval calls _eval_tc."""
        codebases = tmp_path / "skill-eval" / "codebases" / "repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "app.py").write_text("print('resolved')")

        captured_prompts = []

        def fake_execute(bundle, prompt, judge, context_preamble=None):
            captured_prompts.append(prompt)
            return "Looks good, no issues found."

        from skill_eval import runner

        mock_judge = type("MockJudge", (), {"get_model_name": lambda self: "mock"})()

        with patch.object(runner, "execute_skill", side_effect=fake_execute):
            from skill_eval.runner import run_eval

            run_eval(
                skill_name="test-skill",
                skill_prompt_bundle="# test bundle",
                test_cases=[
                    {
                        "id": 1,
                        "prompt": "Review: {codebase:repo/src/app.py}",
                        "rubrics": [],
                        "assertions": [],
                    }
                ],
                rubric_names=[],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert len(captured_prompts) == 1
        assert "print('resolved')" in captured_prompts[0]
        assert "{codebase:" not in captured_prompts[0]


# ── Group 23: Codebase Python syntax regression ──────────────────────────


class TestCodebasePythonSyntax:
    """Regression test: all .py files under skill-eval/codebases/ must parse."""

    def test_codebase_python_syntax(self):
        import ast

        codebases_dir = Path(__file__).parent.parent / "codebases"
        assert codebases_dir.exists(), (
            "codebases/ directory missing — fixture apps may have been deleted"
        )
        py_files = list(codebases_dir.rglob("*.py"))
        assert py_files, "No .py files under skill-eval/codebases/ — fixture apps may be empty"
        for path in py_files:
            try:
                ast.parse(path.read_text())
            except SyntaxError as e:
                raise AssertionError(f"Syntax error in {path}: {e}") from e


# ── Group 24: Multi-codebase placeholder ─────────────────────────────────


class TestMultiCodebasePlaceholder:
    """Multiple {codebase:} placeholders in one template resolve correctly."""

    def test_two_codebase_placeholders(self, tmp_path):
        codebases = tmp_path / "skill-eval" / "codebases" / "repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "a.py").write_text("FILE_A_CONTENT")
        (codebases / "b.py").write_text("FILE_B_CONTENT")
        template = "First: {codebase:repo/src/a.py}\nSecond: {codebase:repo/src/b.py}"
        result, has_missing = build_fixture_prompt("any-skill", template, repo_root=tmp_path)
        assert "FILE_A_CONTENT" in result
        assert "FILE_B_CONTENT" in result
        assert "{codebase:" not in result
        assert not has_missing


# ── Group 25: Transitive codebase in fixture ─────────────────────────────


class TestTransitiveCodebaseInFixture:
    """Codebase placeholders inside fixture content are resolved (transitive)."""

    def test_codebase_inside_fixture_resolved(self, tmp_path):
        _make_fixture(
            tmp_path,
            "test-skill",
            "1-ref",
            "Review this file:\n{codebase:repo/src/app.py}\n",
        )
        codebases = tmp_path / "skill-eval" / "codebases" / "repo" / "src"
        codebases.mkdir(parents=True)
        (codebases / "app.py").write_text("TRANSITIVE_CONTENT")
        template = "{fixture:1-ref}"
        result, has_missing = build_fixture_prompt("test-skill", template, repo_root=tmp_path)
        assert "TRANSITIVE_CONTENT" in result
        assert "{codebase:" not in result
        assert not has_missing


# ── Group 26: Frontmatter-only fixture ───────────────────────────────────


class TestFrontmatterOnlyFixture:
    """Fixture with only frontmatter (no content after closing ---) returns ''."""

    def test_frontmatter_only_returns_empty(self, tmp_path):
        content = "---\nkey: val\n---"
        repo = _make_fixture(tmp_path, "test-skill", "1-empty", content)
        result = load_fixture("test-skill", "1-empty", repo_root=repo)
        assert result is not None
        assert result.strip() == ""


# ── Group 27: run_eval infra-error threshold ─────────────────────────────


class TestRunEvalInfraError:
    """run_eval sets infra_error when >= 50% of TCs have infra failures."""

    def test_all_tcs_fail_sets_infra_error(self, tmp_path):
        """When all TCs raise, infra_error is True."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        def failing_execute(*args, **kwargs):
            raise RuntimeError("API down")

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with patch.object(runner, "execute_skill", side_effect=failing_execute):
            result = run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[
                    {"id": 1, "prompt": "test", "assertions": []},
                    {"id": 2, "prompt": "test2", "assertions": []},
                ],
                rubric_names=[],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert result["infra_error"] is True

    def test_half_tcs_fail_sets_infra_error(self, tmp_path):
        """When exactly 50% fail (>= threshold), infra_error is True."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        call_count = {"n": 0}

        def half_failing(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("API down")
            return "response"

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with patch.object(runner, "execute_skill", side_effect=half_failing):
            result = run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[
                    {"id": 1, "prompt": "test", "assertions": []},
                    {"id": 2, "prompt": "test2", "assertions": []},
                ],
                rubric_names=[],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert result["infra_error"] is True

    def test_failed_metric_is_left_out_instead_of_scoring_zero(self, tmp_path):
        from skill_eval.runner import run_eval

        good, bad = MagicMock(score=0.9), MagicMock(score=None)
        good.name, bad.name = "good", "bad"
        bad.measure.side_effect = RuntimeError("judge down")
        cases = [{"id": 1, "prompt": "p"}, {"id": 2, "prompt": "p"}, {"id": 3, "prompt": "p"}]
        with (
            patch("skill_eval.runner.execute_skill", return_value="r"),
            patch("skill_eval.runner.build_metrics", side_effect=[[good], [good], [bad]]),
        ):
            result = run_eval("quality-gate", "b", cases, ["r"], MagicMock())

        assert "bad" not in result["scores"]
        assert result["infra_failures"] == 1
        assert result["infra_error"] is False

    def test_no_failures_no_infra_error(self, tmp_path):
        """When no TCs fail, infra_error is False."""
        from skill_eval import runner
        from skill_eval.runner import run_eval

        mock_judge = type("J", (), {"get_model_name": lambda self: "mock"})()
        with patch.object(runner, "execute_skill", return_value="response"):
            result = run_eval(
                skill_name="test",
                skill_prompt_bundle="# bundle",
                test_cases=[
                    {"id": 1, "prompt": "test", "assertions": []},
                    {"id": 2, "prompt": "test2", "assertions": []},
                ],
                rubric_names=[],
                judge=mock_judge,
                repo_root=tmp_path,
            )

        assert result["infra_error"] is False


# ── Group 28: Implementer judgment rubric ────────────────────────────────────


class TestImplementerJudgmentRubric:
    def test_implementer_judgment_registered(self):
        from deepeval.test_case import LLMTestCaseParams
        from skill_eval.rubrics import RUBRIC_REGISTRY

        assert "implementer_judgment" in RUBRIC_REGISTRY
        assert RUBRIC_REGISTRY["implementer_judgment"]["evaluation_params"] == [
            LLMTestCaseParams.INPUT,
            LLMTestCaseParams.ACTUAL_OUTPUT,
            LLMTestCaseParams.EXPECTED_OUTPUT,
        ]
