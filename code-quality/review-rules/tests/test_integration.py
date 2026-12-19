"""End-to-end CLI subprocess integration smoke tests for review-rules."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.conftest import RulesRepo


def _make_rule_yaml(rule_id: str = "r-demo-check") -> str:
    payload: dict[str, Any] = {
        "id": rule_id,
        "status": "active",
        "trial": False,
        "category": "correctness",
        "statement": "Check subprocess return codes before ignoring output",
        "rationale": "Silent failures hide broken commands.",
        "do_not_apply_when": [],
        "scope": {
            "repos": ["osac-project/demo"],
            "globs": ["**/*.py"],
            "languages": [],
            "reviewers": ["correctness"],
            "skills": ["pr-review"],
        },
        "evidence": [
            {
                "event_id": "ev-0123456789abcdef",
                "kind": "user-correction",
                "strength": "strong",
                "author_class": "owner",
            }
        ],
        "provenance": {"created_by": "human", "created_at": "2026-12-01"},
        "review_by": "2027-03-01",
        "approved": {"by": "owner", "at": "2026-12-01"},
    }
    return yaml.safe_dump(payload, sort_keys=False)


def _run_cli(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "review_rules.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _setup_target_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create a temp git repo with origin + upstream remotes and a linked worktree."""
    main_wt = tmp_path / "demo-main"
    main_wt.mkdir()
    _git(main_wt, "init", "-b", "main")
    _git(main_wt, "config", "user.email", "dev@example.com")
    _git(main_wt, "config", "user.name", "Dev User")
    _git(main_wt, "remote", "add", "origin", "git@github.com:wgordon17/demo.git")
    _git(main_wt, "remote", "add", "upstream", "https://github.com/osac-project/demo.git")

    app_py = main_wt / "src" / "app.py"
    app_py.parent.mkdir(parents=True)
    app_py.write_text("def run():\n    return 1\n", encoding="utf-8")
    _git(main_wt, "add", "src/app.py")
    _git(main_wt, "commit", "-m", "base commit")
    base_sha = _git(main_wt, "rev-parse", "HEAD")

    linked_wt = tmp_path / "demo-pr-wt"
    _git(main_wt, "worktree", "add", "-b", "feat/demo", str(linked_wt), "main")
    (linked_wt / "src" / "app.py").write_text(
        "def run():\n    res = do_work()\n    return res\n",
        encoding="utf-8",
    )
    _git(linked_wt, "add", "src/app.py")
    _git(linked_wt, "commit", "-m", "pr commit")
    head_sha = _git(linked_wt, "rev-parse", "HEAD")
    return main_wt, linked_wt, base_sha, head_sha


@pytest.mark.parametrize("use_linked_worktree", [False, True])
def test_pr_review_cli_smoke_workflow(
    tmp_path: Path,
    rules_repo: RulesRepo,
    use_linked_worktree: bool,
) -> None:
    """Exercise scratch -> select -> record -> outcome -> finalize -> re-select suppression."""
    rules_repo.commit_file("rules/r-demo-check.yaml", _make_rule_yaml("r-demo-check"))
    main_wt, linked_wt, base_sha, head_sha = _setup_target_repo(tmp_path)

    reviewed_wt = linked_wt if use_linked_worktree else main_wt
    cwd = main_wt if use_linked_worktree else linked_wt
    if not use_linked_worktree:
        # Run directly from the linked worktree with --repo-path omitted.
        reviewed_wt = linked_wt

    store_dir = tmp_path / "store"
    db_path = store_dir / "review.db"
    env = os.environ.copy()
    env["REVIEW_RULES_DB"] = str(db_path)
    env["REVIEW_RULES_CONFIG"] = str(store_dir / "config.toml")
    env["REVIEW_RULES_SPOOL"] = str(store_dir / "spool.jsonl")
    env["REVIEW_RULES_REPO"] = str(rules_repo.path)
    env["REVIEW_RULES_NO_FETCH"] = "1"

    # 1. scratch
    scratch_proc = _run_cli(["scratch"], cwd=cwd, env=env)
    assert scratch_proc.returncode == 0, scratch_proc.stderr
    scratch_dir = Path(scratch_proc.stdout.strip())
    assert scratch_dir.is_dir()

    changed_file = scratch_dir / "changed-files.txt"
    changed_file.write_text("src/app.py\n", encoding="utf-8")

    # 2. select (--repo omitted; resolved from upstream remote)
    select_args = [
        "select",
        "--skill",
        "pr-review",
        "--pr",
        "42",
        "--base-sha",
        base_sha,
        "--head-sha",
        head_sha,
        "--scratch",
        str(scratch_dir),
        "--files-from",
        str(changed_file),
        "--reviewer",
        "Correctness",
        "--no-fetch",
    ]
    if use_linked_worktree:
        select_args.extend(["--repo-path", str(reviewed_wt)])

    select_proc = _run_cli(select_args, cwd=cwd, env=env)
    assert select_proc.returncode == 0, select_proc.stderr
    selected = json.loads(select_proc.stdout)
    assert selected["status"] == "ok"
    run_id = selected["run_id"]
    assert selected["per_reviewer"]["Correctness"]["rule_ids"] == ["r-demo-check"]
    assert "r-demo-check" in selected["per_reviewer"]["Correctness"]["block"]

    # 3. record with anchor: null
    findings_file = scratch_dir / "findings.txt"
    findings_file.write_text(
        json.dumps(
            [
                {
                    "reviewer": "Correctness",
                    "category": "Correctness",
                    "rule": "r-demo-check",
                    "path": "src/app.py",
                    "line": 2,
                    "anchor": None,
                    "description": "Unchecked call return value",
                    "verdict": "verified",
                    "classification": "needs-input",
                }
            ]
        ),
        encoding="utf-8",
    )
    record_proc = _run_cli(
        ["record", "--run-id", run_id, "--findings-file", str(findings_file)],
        cwd=cwd,
        env=env,
    )
    assert record_proc.returncode == 0, record_proc.stderr
    rec_out = json.loads(record_proc.stdout)
    assert rec_out["invalid_citations"] == 0
    assert len(rec_out["findings"]) == 1
    assert rec_out["findings"][0]["suppressed"] is False
    finding_key = rec_out["findings"][0]["finding_key"]

    # 4. outcome (dismissed via outcomes.txt)
    outcomes_file = scratch_dir / "outcomes.txt"
    outcomes_file.write_text(
        json.dumps(
            [
                {
                    "finding_key": finding_key,
                    "kind": "dismissed",
                    "strength": "strong",
                    "source": "user-answer",
                    "ref": "Defer",
                    "run_id": run_id,
                    "carried_over": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    outcome_proc = _run_cli(
        ["outcome", "--outcomes-file", str(outcomes_file)],
        cwd=cwd,
        env=env,
    )
    assert outcome_proc.returncode == 0, outcome_proc.stderr
    out_data = json.loads(outcome_proc.stdout)
    assert out_data["recorded"] == 1

    # 5. finalize
    fin_proc = _run_cli(["finalize", "--run-id", run_id], cwd=cwd, env=env)
    assert fin_proc.returncode == 0, fin_proc.stderr
    assert not scratch_dir.exists()

    # Verify DB state for run 1
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        run_row = conn.execute(
            "SELECT repo, repo_path, status FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert run_row is not None
        assert run_row["repo"] == "osac-project/demo"
        assert Path(run_row["repo_path"]).resolve() == reviewed_wt.resolve()
        assert run_row["status"] == "finalized"

        finding_row = conn.execute(
            "SELECT anchor, anchor_verified, rule_id FROM findings WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert finding_row is not None
        assert finding_row["anchor"] == "res = do_work()"
        assert finding_row["anchor_verified"] == 1
        assert finding_row["rule_id"] == "r-demo-check"
    finally:
        conn.close()

    # 6. Second select + record must report suppressed: true
    scratch2_proc = _run_cli(["scratch"], cwd=cwd, env=env)
    assert scratch2_proc.returncode == 0, scratch2_proc.stderr
    scratch2_dir = Path(scratch2_proc.stdout.strip())
    changed2 = scratch2_dir / "changed-files.txt"
    changed2.write_text("src/app.py\n", encoding="utf-8")

    select2_args = [
        "select",
        "--skill",
        "pr-review",
        "--pr",
        "42",
        "--base-sha",
        base_sha,
        "--head-sha",
        head_sha,
        "--scratch",
        str(scratch2_dir),
        "--files-from",
        str(changed2),
        "--reviewer",
        "Correctness",
        "--no-fetch",
    ]
    if use_linked_worktree:
        select2_args.extend(["--repo-path", str(reviewed_wt)])

    select2_proc = _run_cli(select2_args, cwd=cwd, env=env)
    assert select2_proc.returncode == 0, select2_proc.stderr
    run2_id = json.loads(select2_proc.stdout)["run_id"]

    findings2_file = scratch2_dir / "findings.txt"
    findings2_file.write_text(
        json.dumps(
            [
                {
                    "reviewer": "Correctness",
                    "category": "Correctness",
                    "rule": "r-demo-check",
                    "path": "src/app.py",
                    "line": 2,
                    "anchor": None,
                    "description": "Unchecked call return value",
                    "verdict": "verified",
                    "classification": "needs-input",
                }
            ]
        ),
        encoding="utf-8",
    )
    record2_proc = _run_cli(
        ["record", "--run-id", run2_id, "--findings-file", str(findings2_file)],
        cwd=cwd,
        env=env,
    )
    assert record2_proc.returncode == 0, record2_proc.stderr
    rec2_out = json.loads(record2_proc.stdout)
    assert rec2_out["findings"][0]["finding_key"] == finding_key
    assert rec2_out["findings"][0]["suppressed"] is True
