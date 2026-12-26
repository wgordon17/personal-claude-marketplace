"""CLI entry point for skill evaluation.

Entry point: python -m skill_eval.cli

Run on demand (e.g. before opening/merging a PR) — not wired to a git hook.
Evals call a paid Claude endpoint chosen by SKILL_EVAL_* variables (see
skill_eval/settings.py), so they don't run in CI; --coverage-check is the
CI-side counterpart and needs no AI credentials.

Modes:
  (default)              Detect changed SKILL.md/reference files against
                         origin/main and eval only affected skills.
  --all                  Eval all skills that have test cases.
  --update-baselines     Run --all and write results to baselines.json.
  --coverage-check       Non-blocking: flag changed skills whose test_cases
                         file wasn't also updated. No AI credentials needed —
                         safe for CI.
  --composition PATH     Run skill chains from a config and compare their scores.
                         --composition-name picks one; --trials N averages N runs;
                         --resume DIR finishes a run that stopped early.
  --locked               Verify no uncommitted changes in skill-eval/ before running.
  --max-cost USD         Spend limit for the whole run, in every mode that calls a model.
                         Without it, the CLI asks first and refuses to run unattended.

DeepEval and the skill_eval modules that use it are imported only after git-diff
detection, to keep the fast-path (no changed skills) at stdlib speed.
skill_eval.settings and skill_eval.limits are stdlib-only and imported eagerly.

Security constraints:
  - DEEPEVAL_DISABLE_TIMEOUTS set in os.environ BEFORE any deepeval import.
  - DEEPEVAL_TELEMETRY_OPT_OUT set to disable telemetry/tracking.
  - All subprocess.run calls use list-form args (never shell=True).
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from skill_eval.limits import DEFAULT_MAX_COST_USD, SpendLimitError, SpendTracker, max_call_usd
from skill_eval.settings import EvalSettings, SettingsError, StopRunError, load_settings, work_dir

_BASELINES_PATH = Path(__file__).parent.parent / "baselines.json"
# The model behind baseline entries that name none.
_UNLABELLED_BASELINE_MODEL = "claude-sonnet-4-6"
# The config that `make eval-composition` runs.
_DEFAULT_COMPOSITIONS_PATH = Path(__file__).parent.parent / "test_cases" / "composition.json"
# Identifies a composition run inside its results folder.
_RUN_FILE = "run.json"

# ---------------------------------------------------------------------------
# Git helpers (stdlib-only, safe for fast-path)
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(result.stdout.strip()).resolve()


def _merge_base(ref: str = "origin/main") -> str:
    result = subprocess.run(
        ["git", "merge-base", "HEAD", ref],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _changed_files(since_ref: str) -> list[str]:
    """Return list of changed files between since_ref and HEAD."""
    result = subprocess.run(
        ["git", "diff", "--name-only", f"{since_ref}..HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [f for f in result.stdout.splitlines() if f]


def _find_all_skill_dirs(repo_root: Path) -> list[Path]:
    """Return all skill dirs that have a SKILL.md file."""
    return sorted(p.parent for p in repo_root.glob("*/skills/*/SKILL.md"))


def _skill_dirs_with_test_cases(repo_root: Path) -> list[Path]:
    """Return skill dirs whose skill name matches a test_cases/*.json stem."""
    test_cases_dir = Path(__file__).parent.parent / "test_cases"
    if not test_cases_dir.exists():
        return []
    stems = {p.stem for p in test_cases_dir.glob("*.json")}
    return [d for d in _find_all_skill_dirs(repo_root) if d.name in stems]


# ---------------------------------------------------------------------------
# Eval integrity guard
# ---------------------------------------------------------------------------


def _verify_eval_integrity(repo_root: Path) -> tuple[bool, list[str]]:
    """Verify eval infrastructure has no uncommitted changes.

    Checks staged, unstaged and untracked changes to skill-eval/ files
    (test cases, rubrics, eval code, baselines). Used by --locked mode
    to prevent an LLM self-improvement agent from gaming the evaluator.

    Returns:
        (clean: bool, modified_files: list[str]).
    """
    eval_dir = Path(__file__).parent.parent
    try:
        rel_eval = eval_dir.resolve().relative_to(repo_root)
    except ValueError:
        return False, ["skill-eval dir is outside repo root — cannot verify integrity"]

    # Covers staged, unstaged and untracked files. The path is relative to repo_root.
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", str(rel_eval)],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False, [f"git status failed: {result.stderr.strip()}"]
    modified = sorted(line[3:] for line in result.stdout.splitlines())
    return len(modified) == 0, modified


# ---------------------------------------------------------------------------
# Deferred-import eval logic
# ---------------------------------------------------------------------------


def _configure_deepeval_env() -> None:
    """Set DEEPEVAL environment variables required before importing eval modules."""
    os.environ["DEEPEVAL_DISABLE_TIMEOUTS"] = "true"
    os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "YES"


def _deferred_imports() -> tuple:
    """Import eval modules after setting DEEPEVAL env vars."""
    _configure_deepeval_env()
    from skill_eval.judge import ClaudeJudge
    from skill_eval.runner import (
        compare_baselines,
        load_baselines,
        load_context_layers,
        load_eval_config,
        reset_progress_log,
        resolve_skill_bundle,
        run_eval,
    )

    return (
        ClaudeJudge,
        resolve_skill_bundle,
        load_eval_config,
        load_baselines,
        run_eval,
        compare_baselines,
        load_context_layers,
        reset_progress_log,
    )


def _deferred_composition_imports() -> tuple:
    """Import composition eval modules after setting DEEPEVAL env vars."""
    _configure_deepeval_env()
    from skill_eval.judge import ClaudeJudge
    from skill_eval.runner import (
        compare_composition_results,
        composition_fingerprint,
        load_composition_config,
        remaining_work,
        run_composition_eval,
        write_json,
    )

    return (
        ClaudeJudge,
        load_composition_config,
        run_composition_eval,
        compare_composition_results,
        composition_fingerprint,
        remaining_work,
        write_json,
    )


def _confirm_spend(worst_usd: float, max_cost: float | None) -> SpendTracker | None:
    """Show the most this run can cost and get consent. Returns None if it must not start.

    Passing --max-cost is consent. Otherwise someone has to answer the prompt.
    """
    limit = DEFAULT_MAX_COST_USD if max_cost is None else max_cost
    print(
        f"[skill-eval] Maximum cost: about ${min(worst_usd, limit):,.2f}. The calls could reach"
        f" ${worst_usd:,.2f} at their own caps, and the run stops at its ${limit:g} limit"
    )
    if max_cost is not None:
        return SpendTracker(limit)
    if not sys.stdin.isatty():
        print(
            "[skill-eval] Not started: there is no terminal to confirm the cost on. Set a limit"
            " in USD with --max-cost, or MAX_COST=<usd> with make.",
            file=sys.stderr,
        )
        return None
    try:
        answer = input("Start the run? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("[skill-eval] Not started. Nothing was spent.", file=sys.stderr)
        return None
    return SpendTracker(limit)


def _worst_judge_usd(model: str, n_calls: int, prompt_chars: int, extra_tokens: int = 0) -> float:
    """The most n_calls scoring calls can cost, for prompts of up to prompt_chars."""
    from skill_eval.judge import MAX_TOKENS_SCORE

    return n_calls * max_call_usd(model, prompt_chars, MAX_TOKENS_SCORE, extra_tokens)


def _worst_skill_usd(model: str, skill_dirs: list[Path], repo_root: Path) -> float:
    """The most that evaluating these skills can cost. Leaves out skills that cannot run."""
    from skill_eval.judge import DEFAULT_K_SAMPLES, MAX_TOKENS_EXECUTE
    from skill_eval.runner import build_fixture_prompt, load_eval_config, resolve_skill_bundle

    total = 0.0
    for skill_dir in skill_dirs:
        try:
            config = load_eval_config(skill_dir.name)
            bundle = resolve_skill_bundle(skill_dir, repo_root=repo_root) or ""
        except Exception:
            continue  # reported when the skill's turn comes
        for case in config.get("test_cases", []):
            prompt = build_fixture_prompt(skill_dir.name, case.get("prompt", ""))[0]
            n_scores = len(case.get("rubrics") or config.get("rubrics", []))
            total += max_call_usd(model, len(bundle) + len(prompt), MAX_TOKENS_EXECUTE)
            # Each score reads the prompt and the whole answer.
            total += _worst_judge_usd(
                model, n_scores * DEFAULT_K_SAMPLES, len(prompt), MAX_TOKENS_EXECUTE
            )
    return total


def _preflight(judge) -> str | None:
    """Check that the judge answers. Returns the reason if the run cannot start."""
    try:
        judge.preflight()
    except StopRunError as exc:
        return str(exc)
    except RuntimeError as exc:
        return f"The judge is not usable: {exc}"
    return None


_INCOMPLETE = "INCOMPLETE, not a regression"


def _report_stop(
    reason: object, route: str, finished: str, resume: str, last_line: bool = True
) -> None:
    """Say why a run ended early, what it leaves behind and how to go on."""
    print(
        f"\n[skill-eval] STOPPED: {str(reason) or 'interrupted'}\n"
        f"  Route:    {route}\n"
        f"  Finished: {finished}\n"
        f"  Resume:   {resume}",
        file=sys.stderr,
    )
    if last_line:
        print(f"{_INCOMPLETE}: the rest did not run", file=sys.stderr)


def _eval_skills(
    skill_dirs: list[Path],
    repo_root: Path,
    git_ref: str | None = None,
    update_baselines: bool = False,
    max_cost: float | None = None,
) -> bool:
    """Run evals for the given skill dirs. Returns True if all passed."""
    settings = load_settings()
    print(f"[skill-eval] Using {settings.describe()}")
    if not update_baselines:
        _warn_on_baseline_model(settings.base_model, [d.name for d in skill_dirs])
    (
        ClaudeJudge,
        resolve_skill_bundle,
        load_eval_config,
        load_baselines,
        run_eval,
        compare_baselines,
        _load_context_layers,
        reset_progress_log,
    ) = _deferred_imports()

    spend = _confirm_spend(_worst_skill_usd(settings.base_model, skill_dirs, repo_root), max_cost)
    if spend is None:
        return False
    reset_progress_log()
    judge = ClaudeJudge(settings, spend=spend)
    no_resume = "not possible for per-skill runs. Fix the cause and start again"
    if reason := _preflight(judge):
        _report_stop(reason, settings.describe(), "none", no_resume)
        return False
    baselines = load_baselines()
    all_results: list[dict] = []
    regressions: list[str] = []
    errored: list[str] = []
    stopped: BaseException | None = None

    for skill_dir in skill_dirs:
        skill_name = skill_dir.name
        try:
            config = load_eval_config(skill_name)
            test_cases = config.get("test_cases", [])
            rubric_names = config.get("rubrics", [])

            if not test_cases:
                print(f"  [skip] {skill_name}: no test cases", file=sys.stderr)
                continue

            # Resolve bundle (new version from disk or git for compare mode).
            bundle = resolve_skill_bundle(skill_dir, repo_root=repo_root)
            if bundle is None:
                print(
                    f"  [warn] {skill_name}: could not resolve bundle — skipping", file=sys.stderr
                )  # noqa: E501
                errored.append(skill_name)
                continue

            print(f"  [eval] {skill_name} ({len(test_cases)} test cases)...")
            results = run_eval(skill_name, bundle, test_cases, rubric_names, judge)
            all_results.append(results)

            if git_ref is not None:
                # Compare mode: also get old bundle and eval it.
                old_bundle = resolve_skill_bundle(skill_dir, git_ref=git_ref, repo_root=repo_root)
                if old_bundle is None:
                    msg = f"  [warn] {skill_name}: could not resolve old bundle at {git_ref}"
                    print(msg, file=sys.stderr)
                else:
                    old_results = run_eval(skill_name, old_bundle, test_cases, rubric_names, judge)
                    _print_compare_table(skill_name, old_results, results, git_ref)
            else:
                passed, report = compare_baselines(results, baselines)
                _print_result_table(results, passed)
                n_failed = results.get("infra_failures", 0)
                if n_failed:
                    # The average covers only the cases that worked, so neither a pass nor a
                    # drop says anything about the skill.
                    errored.append(f"{skill_name} ({n_failed}/{len(test_cases)} cases failed)")
                elif not passed:
                    regressions.append(report)
        except (StopRunError, KeyboardInterrupt) as exc:
            stopped = exc
            errored += [d.name for d in skill_dirs[skill_dirs.index(skill_dir) :]]
            break
        except Exception as exc:
            print(f"  [error] {skill_name}: unexpected error — {exc}", file=sys.stderr)
            errored.append(skill_name)
            continue

    print(f"\n[skill-eval] Spent about ${spend.spent_usd:.2f}")
    if stopped:
        finished = ", ".join(r["skill"] for r in all_results) or "none"
        # The summary below names the skills that did not finish.
        _report_stop(
            stopped,
            settings.describe(),
            f"{finished} (results above)",
            no_resume,
            last_line=False,
        )

    # Gate bypass protection: if we had skills to eval but got zero results, the run
    # must fail rather than silently pass.
    expected_evals = sum(
        1
        for d in skill_dirs
        if (Path(__file__).parent.parent / "test_cases" / f"{d.name}.json").exists()
    )
    if expected_evals > 0 and not all_results and not stopped:
        print("\nAll evaluations failed with errors", file=sys.stderr)
        errored = errored or [d.name for d in skill_dirs]

    if update_baselines:
        # Any failed case would skew the stored averages.
        valid_results = [
            r for r in all_results if not r.get("infra_error") and not r.get("infra_failures")
        ]
        if len(valid_results) < len(all_results):
            skipped = len(all_results) - len(valid_results)
            print(
                f"\n  [warn] {skipped} skill(s) had infra errors — excluded from baselines",
                file=sys.stderr,
            )
        if valid_results:
            _write_baselines(valid_results, settings.base_model)
            print("\nBaselines updated: skill-eval/baselines.json")
        else:
            print("\nNo valid results to write — baselines unchanged", file=sys.stderr)
        if errored:
            print(
                f"\n{_INCOMPLETE}. No new baseline for: {', '.join(errored)}",
                file=sys.stderr,
            )
        return not errored

    if regressions:
        print("\nREGRESSIONS DETECTED:", file=sys.stderr)
        for r in regressions:
            print(r, file=sys.stderr)
    if errored:
        print(
            f"\n{_INCOMPLETE}. NOT FULLY EVALUATED: {', '.join(errored)}",
            file=sys.stderr,
        )
    if regressions or errored:
        return False

    if all_results:
        print("\nAll evals passed. Run `make eval-update-baselines` to record new baselines.")
    return True


def _print_result_table(results: dict, passed: bool) -> None:
    skill = results.get("skill", "?")
    scores = results.get("scores", {})
    status = "PASS" if passed else "FAIL"
    if results.get("infra_failures"):
        status = "INCOMPLETE"
    print(f"\n{'Skill':<20} {'Metric':<30} {'Score':>6}  {'Status'}")
    print("-" * 65)
    for metric, score in scores.items():
        print(f"  {skill:<18} {metric:<30} {score:>6.3f}  {status}")
    pass_rate = results.get("pass_rate", 0.0)
    print(f"  {'':18} {'pass_rate':<30} {pass_rate:>6.3f}  {status}")


def _print_compare_table(
    skill_name: str,
    old_results: dict,
    new_results: dict,
    ref: str,
) -> None:
    old_scores = old_results.get("scores", {})
    new_scores = new_results.get("scores", {})
    all_metrics = sorted(set(old_scores) | set(new_scores))
    print(f"\n{'Skill':<20} {'Metric':<30} {'Old':>6} {'New':>6} {'Delta':>7}")
    print("-" * 72)
    for metric in all_metrics:
        old = old_scores.get(metric, 0.0)
        new = new_scores.get(metric, 0.0)
        delta = new - old
        flag = " !" if delta < -0.05 else ""
        print(f"  {skill_name:<18} {metric:<30} {old:>6.3f} {new:>6.3f} {delta:>+7.3f}{flag}")


def _warn_on_baseline_model(model: str, skills: list[str]) -> None:
    """Warn when stored baselines are not comparable with new scores.

    Entries without a "model" key were scored by claude-sonnet-4-6 at fixed temperatures,
    which the API no longer accepts.
    """
    if not _BASELINES_PATH.exists():
        return
    data = json.loads(_BASELINES_PATH.read_text(encoding="utf-8"))
    entries = data.get("baselines", data)
    other = {
        entries[s].get("model", _UNLABELLED_BASELINE_MODEL)
        for s in skills
        if s in entries and entries[s].get("model", _UNLABELLED_BASELINE_MODEL) != model
    }
    if any(s in entries and "model" not in entries[s] for s in skills):
        print(
            "  [warn] some baselines were scored at fixed temperatures the API no longer"
            " accepts — noise alone can look like a regression until they are updated",
            file=sys.stderr,
        )
    if other:
        print(
            f"  [warn] baselines were scored by {', '.join(sorted(other))}, not {model}"
            " — score changes may come from the model",
            file=sys.stderr,
        )


def _write_baselines(all_results: list[dict], model: str) -> None:
    existing: dict = {}
    if _BASELINES_PATH.exists():
        existing = json.loads(_BASELINES_PATH.read_text(encoding="utf-8"))
        if "baselines" in existing:
            existing = existing["baselines"]
    for results in all_results:
        skill = results.get("skill")
        if skill:
            existing[skill] = {
                "model": model,
                "scores": results.get("scores", {}),
                "per_case_scores": results.get("per_case_scores", {}),
            }
    _BASELINES_PATH.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Mode dispatch
# ---------------------------------------------------------------------------


def _load_run(results_dir: Path) -> dict:
    """Read the file that identifies a saved composition run.

    Raises:
        ValueError: If the folder does not hold one.
    """
    path = results_dir / _RUN_FILE
    if not path.is_file():
        raise ValueError(f"No composition run to resume in {results_dir} ({_RUN_FILE} is missing)")
    return json.loads(path.read_text(encoding="utf-8"))


def _confirm_composition_spend(
    settings: EvalSettings, n_steps: int, n_scores: int, chain_usd: float, max_cost: float | None
) -> SpendTracker | None:
    """Show what the remaining steps and scores can cost, and get consent.

    Args:
        chain_usd: The most the longest chain can cost.
    """
    from skill_eval.judge import DEFAULT_K_SAMPLES
    from skill_eval.runner import MAX_REPO_CHARS

    steps_usd = n_steps * settings.step_budget_usd
    print(
        f"[skill-eval] Using {settings.describe()}: {n_steps} claude session(s), capped at"
        f" ${settings.step_budget_usd:g} each (${steps_usd:g} in total)"
    )
    n_calls = n_scores * DEFAULT_K_SAMPLES
    judge_usd = _worst_judge_usd(settings.base_model, n_calls, MAX_REPO_CHARS)
    print(
        f"[skill-eval] Plus about {n_calls} judge calls, each with up to {MAX_REPO_CHARS:,}"
        f" characters of code (about ${judge_usd:,.2f} at most)"
    )
    if n_steps and chain_usd >= (max_cost or DEFAULT_MAX_COST_USD):
        print(
            f"[skill-eval] The longest chain can cost ${chain_usd:g}, which the limit does not"
            " cover. A chain that the limit cuts off starts over when resumed"
        )
    return _confirm_spend(steps_usd + judge_usd, max_cost)


def _resume_command(config_path: Path, results_dir: Path) -> str:
    folder = shlex.quote(str(results_dir))
    if config_path.resolve() == _DEFAULT_COMPOSITIONS_PATH.resolve():
        return f"make eval-composition RESUME={folder}"
    config = shlex.quote(str(config_path.resolve()))
    return (
        f"cd skill-eval && uv run python -m skill_eval.cli --composition {config} --resume {folder}"
    )


def _report_composition(
    composition: dict, results: dict, n_trials: int, compare
) -> tuple[bool, list[str]]:
    """Print the scores of one composition and compare its configs.

    Returns:
        (passed, incomplete): False if a finished config failed an assertion or got worse,
        and a label for each config that lacks trials or scores.
    """
    name = composition.get("name", "?")
    configs = composition.get("configs", [])
    all_passed = True
    incomplete: list[str] = []
    complete: dict = {}
    n_metrics = len(composition.get("rubrics", [])) + bool(composition.get("assertions"))
    for config_name, result in results.items():
        # A trial with a missing score still counts towards the other averages.
        n_complete = sum(len(scores) == n_metrics for scores in result.trial_scores or [])
        if n_complete == n_trials and not result.infra_error:
            complete[config_name] = result
        else:
            incomplete.append(f"{name}/{config_name} ({n_complete}/{n_trials} trials)")
        if result.infra_error:
            print(
                f"  [error] {name}/{config_name}: infra error during chain execution or scoring",
                file=sys.stderr,
            )
            continue

        print(f"\n  [{name}/{config_name}] {n_complete}/{n_trials} trials scored")
        if n_complete < n_trials:
            print(
                f"  [warn] {name}/{config_name}: failed trials are left out of the average,"
                " which favors chains that fail more often",
                file=sys.stderr,
            )
        print(f"  {'Metric':<30} {'Score':>8}")
        print("  " + "-" * 40)
        for metric, score in result.final_scores.items():
            print(f"    {metric:<28} {score:>8.3f}")
            # Checked on its own: the comparison misses a pattern every config shares.
            if metric == "Contains Assertion Metric" and score < 1.0:
                print(f"  [fail] {name}/{config_name}: an assertion failed", file=sys.stderr)
                all_passed = False

        if not result.final_scores:
            print("    no rubrics configured — chain executed successfully")

    # Compare all non-baseline configs against the first config as baseline. An average
    # over some of the trials would make a failed call look like a degradation.
    if len(results) > 1 and configs:
        baseline_config = configs[0]["name"]
        if len(complete) < len(results):
            print(f"\n  [{name}] incomplete configs are not compared")
        if baseline_config in complete and len(complete) > 1:
            comparison = compare(complete, baseline_config)
            if comparison["degradation_detected"]:
                all_passed = False
            for report in comparison["reports"].values():
                print(report)
    return all_passed, incomplete


def _mode_composition(
    config_path: Path,
    repo_root: Path,
    composition_name: str | None = None,
    n_trials: int = 1,
    max_cost: float | None = None,
    resume: Path | None = None,
) -> bool:
    """--composition mode: run composition eval from a JSON config file.

    With `resume`, the composition name and trial count come from the saved run.
    """
    settings = load_settings()
    (
        ClaudeJudge,
        load_composition_config,
        run_composition_eval,
        compare_composition_results,
        composition_fingerprint,
        remaining_work,
        write_json,
    ) = _deferred_composition_imports()

    try:
        saved_run = _load_run(resume) if resume else {}
        config = load_composition_config(config_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[skill-eval] {exc}", file=sys.stderr)
        return False
    if resume:
        composition_name, n_trials = saved_run["composition_name"], saved_run["trials"]

    compositions = config.get("compositions", [])
    if composition_name:
        compositions = [c for c in compositions if c.get("name") == composition_name]
        if not compositions:
            print(
                f"[skill-eval] No composition named {composition_name!r} in config",
                file=sys.stderr,
            )
            return False
    if not compositions:
        print("[skill-eval] No compositions found in config", file=sys.stderr)
        return True

    try:
        fingerprint = composition_fingerprint(compositions, repo_root, settings.base_model)
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        print(f"[skill-eval] Not started: {exc}", file=sys.stderr)
        return False
    if resume:
        old = saved_run["fingerprint"]
        changed = sorted(k for k in old | fingerprint if old.get(k) != fingerprint.get(k))
        if changed:
            print(
                f"[skill-eval] Cannot resume: {', '.join(changed)} changed since this run started,"
                " so old and new trials would not be comparable. Start a new run instead",
                file=sys.stderr,
            )
            return False

    n_steps, n_scores, n_done, longest = remaining_work(compositions, n_trials, resume)
    n_total = n_trials * sum(len(c["configs"]) for c in compositions)
    if resume:
        print(f"[skill-eval] Resuming: {n_done} of {n_total} trials are complete")
    if n_trials == 1:
        print("[skill-eval] One trial per config: treat differences as directional only")
    # A run whose trials are all complete only needs its report.
    needs_calls = bool(n_steps or n_scores)
    chain_usd = longest * settings.step_budget_usd
    spend = (
        _confirm_composition_spend(settings, n_steps, n_scores, chain_usd, max_cost)
        if needs_calls
        else SpendTracker()
    )
    if spend is None:
        return False
    judge = ClaudeJudge(settings, spend=spend)
    if needs_calls and (reason := _preflight(judge)):
        _report_stop(
            reason,
            settings.describe(),
            f"{n_done} of {n_total} trials",
            _resume_command(config_path, resume)
            if resume
            else "nothing to resume. Fix the cause and start again",
        )
        return False

    if resume:
        results_dir = resume
    else:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        parent = work_dir() / "results"
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Unique, so that runs started together cannot mix their trials.
        results_dir = Path(tempfile.mkdtemp(prefix=f"{stamp}-", dir=parent))
        run = {"composition_name": composition_name, "trials": n_trials, "fingerprint": fingerprint}
        write_json(results_dir / _RUN_FILE, run)
    resume_command = _resume_command(config_path, results_dir)
    print(f"[skill-eval] Saving results to {results_dir}")
    print(f"[skill-eval] If the run ends early, finish it with: {resume_command}")

    all_passed = True
    incomplete: list[str] = []

    for composition in compositions:
        name = composition.get("name", "?")
        configs = composition.get("configs", [])
        print(f"  [composition] {name} ({len(configs)} config(s))...")

        try:
            results = run_composition_eval(
                composition,
                repo_root,
                judge,
                n_trials=n_trials,
                results_dir=results_dir,
                spend=spend,
            )
        except (StopRunError, KeyboardInterrupt) as exc:
            _, _, n_done, longest = remaining_work(compositions, n_trials, results_dir)
            advice = ""
            if longest and isinstance(exc, SpendLimitError):
                advice = (
                    "\n            A chain that was cut off starts over, so allow more than"
                    f" ${longest * settings.step_budget_usd:g}, the most one chain can cost"
                    " (MAX_COST=<usd>)"
                )
            _report_stop(
                exc,
                settings.describe(),
                f"{n_done} of {n_total} trials. This invocation spent about"
                f" ${spend.spent_usd:.2f}\n  Results:  {results_dir}",
                resume_command + advice,
            )
            return False
        except Exception as exc:
            print(f"  [error] {name}: {exc}", file=sys.stderr)
            incomplete.append(name)
            continue

        passed, unfinished = _report_composition(
            composition, results, n_trials, compare_composition_results
        )
        all_passed = all_passed and passed
        incomplete += unfinished

    print(f"\n[skill-eval] Spent about ${spend.spent_usd:.2f}")
    if incomplete:
        print(
            f"\n{_INCOMPLETE}: {', '.join(incomplete)}\n  Finish the run with: {resume_command}",
            file=sys.stderr,
        )
    return all_passed and not incomplete


def _detect_changed_skills(
    repo_root: Path,
    changed: list[str],
    candidate_skill_dirs: list[Path],
) -> set[Path]:
    """Return skill dirs affected by a set of changed files.

    candidate_skill_dirs bounds which skills are checked for plugin-level
    reference-file bundling — pass all skill dirs, or just those with test
    cases, depending on the caller's scope. Only imports resolve_skill_bundle
    (a deferred, DeepEval-adjacent import) when a plugin-level reference
    file actually changed, keeping the no-op fast path at stdlib speed.
    """
    changed_skill_dirs: set[Path] = set()
    changed_ref_files: list[str] = []

    for f in changed:
        p = Path(f)
        parts = p.parts
        # Pattern: */skills/<skill-name>/SKILL.md
        if len(parts) >= 3 and parts[-1] == "SKILL.md" and parts[-3] == "skills":
            changed_skill_dirs.add(repo_root / p.parent)
        # Pattern: */skills/<skill-name>/references/* (per-skill reference)
        elif len(parts) >= 4 and parts[-2] == "references" and parts[-4] == "skills":
            changed_skill_dirs.add(repo_root / Path(*parts[:-2]))
        # Pattern: */references/*.md (plugin-level reference — need to resolve)
        elif len(parts) >= 2 and parts[-2] == "references" and p.suffix == ".md":
            changed_ref_files.append(f)

    # For plugin-level reference changes, find which skills bundle that file.
    if changed_ref_files:
        resolve_skill_bundle = _deferred_imports()[1]

        for skill_dir in candidate_skill_dirs:
            if skill_dir in changed_skill_dirs:
                continue
            bundle = resolve_skill_bundle(skill_dir, repo_root=repo_root)
            if bundle is None:
                continue
            for ref_file in changed_ref_files:
                ref_name = Path(ref_file).name
                if ref_name in bundle:
                    changed_skill_dirs.add(skill_dir)
                    break

    return changed_skill_dirs


def _mode_prepush(repo_root: Path, max_cost: float | None = None) -> bool:
    """Default mode: detect changed skills (vs. origin/main) and eval them."""
    try:
        merge_base = _merge_base()
    except subprocess.CalledProcessError:
        print("[skill-eval] Could not determine merge base — skipping evals", file=sys.stderr)
        return True

    changed = _changed_files(merge_base)
    changed_skill_dirs = _detect_changed_skills(
        repo_root, changed, _skill_dirs_with_test_cases(repo_root)
    )

    # Filter to only skills that have test cases.
    skills_to_eval = [
        d
        for d in sorted(changed_skill_dirs)
        if (Path(__file__).parent.parent / "test_cases" / f"{d.name}.json").exists()
    ]

    if not skills_to_eval:
        if changed_skill_dirs:
            print(
                "[skill-eval] Changed skills have no test cases — skipping evals",
                file=sys.stderr,
            )
        else:
            print("[skill-eval] No changed skills detected — skipping evals", file=sys.stderr)
        return True

    print(f"[skill-eval] Evaluating {len(skills_to_eval)} changed skill(s)...")
    return _eval_skills(skills_to_eval, repo_root, max_cost=max_cost)


def _mode_all(repo_root: Path, max_cost: float | None = None) -> bool:
    """--all mode: eval every skill with test cases."""
    skill_dirs = _skill_dirs_with_test_cases(repo_root)
    if not skill_dirs:
        print("[skill-eval] No skills with test cases found", file=sys.stderr)
        return True
    print(f"[skill-eval] Evaluating all {len(skill_dirs)} skill(s) with test cases...")
    return _eval_skills(skill_dirs, repo_root, max_cost=max_cost)


def _mode_update_baselines(repo_root: Path, max_cost: float | None = None) -> bool:
    """--update-baselines mode: run --all and write baselines.json."""
    skill_dirs = _skill_dirs_with_test_cases(repo_root)
    if not skill_dirs:
        print("[skill-eval] No skills with test cases found", file=sys.stderr)
        return True
    print(f"[skill-eval] Updating baselines for {len(skill_dirs)} skill(s)...")
    return _eval_skills(skill_dirs, repo_root, update_baselines=True, max_cost=max_cost)


def _mode_coverage_check(repo_root: Path) -> bool:
    """--coverage-check mode: flag skill changes without a matching eval-fixture
    update. Always returns True — this is a non-blocking, informational check
    for CI (no AI credentials needed, unlike the other modes).
    """
    try:
        merge_base = _merge_base()
    except subprocess.CalledProcessError:
        print("[eval-coverage] Could not determine merge base — skipping", file=sys.stderr)
        return True

    changed = _changed_files(merge_base)
    changed_skill_dirs = _detect_changed_skills(repo_root, changed, _find_all_skill_dirs(repo_root))

    if not changed_skill_dirs:
        print("[eval-coverage] No skill changes detected.")
        return True

    test_cases_dir = Path(__file__).parent.parent / "test_cases"
    changed_set = set(changed)
    findings: list[str] = []

    for skill_dir in sorted(changed_skill_dirs):
        skill_name = skill_dir.name
        test_case_file = test_cases_dir / f"{skill_name}.json"
        try:
            rel_test_case = test_case_file.relative_to(repo_root).as_posix()
        except ValueError:
            rel_test_case = str(test_case_file)

        if not test_case_file.exists():
            findings.append(
                f"- `{skill_name}` changed but has no eval coverage (no `{rel_test_case}`)."
            )
        elif rel_test_case not in changed_set:
            findings.append(
                f"- `{skill_name}` changed but `{rel_test_case}` was not updated in this PR."
            )

    if not findings:
        print("[eval-coverage] All changed skills have matching eval updates.")
        return True

    summary = "\n".join(
        [
            "## Skill Eval Coverage",
            "",
            "Non-blocking reminder — review whether these need eval-fixture updates:",
            "",
            *findings,
            "",
            "Run `make eval-changed` locally to verify affected skills still pass their evals"
            " (calls a paid Claude endpoint — not available in CI).",
        ]
    )
    print(summary)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as f:
                f.write(summary + "\n")
        except OSError:
            pass

    return True  # non-blocking by design


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _usd(raw: str) -> float:
    """Parse a positive dollar amount for argparse."""
    value = float(raw)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(f"must be a positive number (got {raw!r})")
    return value


def main() -> None:
    # Force line-buffered stdout/stderr so progress output is visible when piped.
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

    parser = argparse.ArgumentParser(description="Skill evaluation CLI (DeepEval-based)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--all",
        action="store_true",
        help="Eval all skills with test cases",
    )
    group.add_argument(
        "--update-baselines",
        action="store_true",
        help="Run --all and write results to baselines.json",
    )
    group.add_argument(
        "--coverage-check",
        action="store_true",
        help=(
            "Non-blocking: flag changed skills whose test_cases file wasn't"
            " also updated. No AI credentials needed — safe for CI."
        ),
    )
    group.add_argument(
        "--composition",
        metavar="PATH",
        help="Run composition eval from a JSON config file",
    )
    parser.add_argument(
        "--composition-name",
        metavar="NAME",
        help="Run only the named composition (used with --composition for selective runs)",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=1,
        metavar="N",
        help="Runs per composition config, averaged (default 1; cost scales with N)",
    )
    parser.add_argument(
        "--resume",
        type=Path,
        metavar="DIR",
        help=(
            "Finish a composition run from its results folder (used with --composition)."
            " Refused if the config, a skill, a fixture, the rubrics or the model changed."
        ),
    )
    parser.add_argument(
        "--max-cost",
        type=_usd,
        metavar="USD",
        help=(
            "Stop before the run spends more than this, and start without asking."
            f" Default: ask, with a limit of {DEFAULT_MAX_COST_USD:g}."
        ),
    )
    parser.add_argument(
        "--locked",
        action="store_true",
        help=(
            "Verify eval infrastructure has no uncommitted changes before running."
            " Required for LLM self-improvement loops to prevent test tampering."
        ),
    )
    args = parser.parse_args()
    if args.composition_name and not args.composition:
        parser.error("--composition-name requires --composition")
    if args.trials < 1:
        parser.error("--trials must be at least 1")
    if args.trials > 1 and not args.composition:
        parser.error("--trials requires --composition")
    if args.resume and not args.composition:
        parser.error("--resume requires --composition")
    if args.resume and (args.composition_name or args.trials > 1):
        parser.error("--resume takes the composition and trial count from the saved run")

    try:
        repo_root = _repo_root()
    except subprocess.CalledProcessError:
        print("[skill-eval] Not in a git repository — skipping evals", file=sys.stderr)
        sys.exit(0)

    # --locked: verify eval infrastructure integrity before running.
    # Prevents LLM self-improvement agents from tampering with tests.
    if args.locked:
        if args.update_baselines:
            print(
                "[skill-eval] --locked blocks --update-baselines"
                " (baseline writes are eval infrastructure changes)",
                file=sys.stderr,
            )
            sys.exit(1)

        clean, modified = _verify_eval_integrity(repo_root)
        if not clean:
            print(
                "[skill-eval] INTEGRITY CHECK FAILED — eval infrastructure modified:",
                file=sys.stderr,
            )
            for f in modified:
                print(f"  {f}", file=sys.stderr)
            print(
                "\nEval infrastructure must be clean when using --locked."
                " Commit or revert changes to skill-eval/ before running.",
                file=sys.stderr,
            )
            sys.exit(1)

    try:
        if args.all:
            passed = _mode_all(repo_root, args.max_cost)
        elif args.update_baselines:
            passed = _mode_update_baselines(repo_root, args.max_cost)
        elif args.coverage_check:
            passed = _mode_coverage_check(repo_root)
        elif args.composition:
            passed = _mode_composition(
                Path(args.composition),
                repo_root,
                args.composition_name,
                args.trials,
                args.max_cost,
                args.resume and args.resume.expanduser().resolve(),
            )
        else:
            passed = _mode_prepush(repo_root, args.max_cost)
    except SettingsError as exc:
        print(f"[skill-eval] {exc}", file=sys.stderr)
        sys.exit(2)

    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
