"""Tests for review_rules.record (record, outcome, reconcile, merge-check, finalize, stats)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from review_rules import db
from review_rules.cli import main
from review_rules.paths import StoreInsecure, ensure_store_dir, get_scratch_root
from review_rules.record import (
    MAX_GH_FETCH_BYTES,
    MAX_PAYLOAD_BYTES,
    RecordInputError,
    _select_pr_from_list,
    _upsert_merge_check,
    anchor_in_file,
    compute_finding_key,
    fetch_file_at_ref,
    finalize_run,
    get_stats,
    merge_check,
    reconcile_run,
    record_findings,
    record_outcomes,
    run_safe_git,
)
from tests.conftest import RulesRepo


def _set_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    rules_repo_path: Path | None = None,
) -> Path:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))
    monkeypatch.setenv("REVIEW_RULES_CONFIG", str(store_dir / "config.toml"))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(store_dir / "spool.jsonl"))
    monkeypatch.setenv(
        "REVIEW_RULES_REPO",
        str(rules_repo_path if rules_repo_path is not None else tmp_path / "missing-rules"),
    )
    monkeypatch.setenv("REVIEW_RULES_NO_FETCH", "1")
    return store_dir


def _init_git_repo(path: Path, *, files: dict[str, str] | None = None) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "dev@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Dev User"],
        check=True,
        capture_output=True,
    )
    if files:
        for rel, content in files.items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "commit", "-m", "initial"],
            check=True,
            capture_output=True,
        )
    else:
        (path / ".gitkeep").write_text("", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(path), "commit", "-m", "empty"],
            check=True,
            capture_output=True,
        )
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit_files(path: Path, files: dict[str, str | None], message: str = "update") -> str:
    for rel, content in files.items():
        target = path / rel
        if content is None:
            if target.exists() or target.is_symlink():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", message],
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _insert_run(
    *,
    run_id: str,
    skill: str = "pr-review",
    repo: str | None = "owner/repo",
    repo_path: Path | None = None,
    pr: int | None = 42,
    branch: str | None = "feat/x",
    head_sha: str | None = None,
    scratch_dir: Path | None = None,
    worktree_anchors: bool = False,
    started_at: str = "2026-12-10T10:00:00Z",
    status: str = "open",
    loaded: list[tuple[str, str]] | None = None,
) -> None:
    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, skill, repo, repo_path, pr, branch, base_sha, head_sha,
                    rules_sha, scratch_dir, worktree_anchors, started_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 'abc1234', ?, ?, ?, ?)
                """,
                (
                    run_id,
                    skill,
                    repo,
                    str(repo_path) if repo_path is not None else None,
                    pr,
                    branch,
                    head_sha,
                    str(scratch_dir) if scratch_dir is not None else None,
                    1 if worktree_anchors else 0,
                    started_at,
                    status,
                ),
            )
            if loaded:
                conn.executemany(
                    "INSERT INTO loaded (run_id, rule_id, reviewer) VALUES (?, ?, ?)",
                    [(run_id, rid, rev) for rid, rev in loaded],
                )
    finally:
        conn.close()


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _rule_yaml(rule_id: str, *, review_by: str = "2027-03-01", status: str = "active") -> str:
    approved_block = 'approved:\n  by: owner\n  at: "2026-12-01"\n' if status == "active" else ""
    return (
        f"id: {rule_id}\n"
        f"status: {status}\n"
        "trial: false\n"
        "category: correctness\n"
        'statement: "Check return values carefully"\n'
        'rationale: "Avoid silent bugs."\n'
        "do_not_apply_when: []\n"
        "scope:\n"
        '  repos: ["*"]\n'
        '  globs: ["**/*.py"]\n'
        "  languages: [python]\n"
        "  reviewers: [correctness]\n"
        '  skills: ["*"]\n'
        "evidence:\n"
        "  - event_id: ev-0123456789abcdef\n"
        "    kind: user-correction\n"
        "    strength: strong\n"
        "    author_class: owner\n"
        "provenance:\n"
        "  created_by: human\n"
        '  created_at: "2026-12-01"\n'
        f"{approved_block}"
        f'review_by: "{review_by}"\n'
    )


# ── Step 1: finding_key ───────────────────────────────────────────────────────


def test_finding_key_line_drift_and_indent_invariant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha1 = _init_git_repo(repo_dir, files={"src/a.py": "def f():\n    return None\n"})
    _insert_run(run_id="r1", repo="Owner/Repo", repo_path=repo_dir, head_sha=sha1)
    f1 = _write_json(
        tmp_path / "f1.json",
        [
            {
                "reviewer": "Correctness",
                "category": "correctness",
                "rule": "none",
                "path": "./src\\a.py",
                "line": 2,
                "anchor": None,
                "description": "Missing check",
                "verdict": "verified",
                "classification": "needs-fix",
            }
        ],
    )
    res1 = record_findings(run_id="r1", findings_file=f1)

    sha2 = _commit_files(
        repo_dir,
        {"src/a.py": "# header\n# comment\ndef f():\n        return   None\n"},
    )
    _insert_run(run_id="r2", repo="owner/repo", repo_path=repo_dir, head_sha=sha2)
    f2 = _write_json(
        tmp_path / "f2.json",
        [
            {
                "reviewer": "Correctness",
                "category": "correctness",
                "rule": "none",
                "path": "src/a.py",
                "line": 4,
                "anchor": None,
                "description": "Different description",
                "verdict": "verified",
                "classification": "needs-fix",
            }
        ],
    )
    res2 = record_findings(run_id="r2", findings_file=f2)
    assert res1["findings"][0]["finding_key"] == res2["findings"][0]["finding_key"]


def test_finding_key_distinguishes_duplicate_lines_descriptions_paths_and_classes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(
        repo_dir,
        files={
            "src/a.py": "def f(x):\n    if x:\n        return None\n    return None\n",
            "src/b.py": "def g():\n    return None\n",
        },
    )
    _insert_run(
        run_id="r1",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-check-none", "correctness")],
    )
    payload = [
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "src/a.py",
            "line": 3,
            "anchor": None,
            "description": "First return None",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "src/a.py",
            "line": 4,
            "anchor": None,
            "description": "Second return None",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "src/b.py",
            "line": 2,
            "anchor": None,
            "description": "Other path",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "r-check-none",
            "path": "src/a.py",
            "line": 3,
            "anchor": None,
            "description": "Same line different class",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "src/a.py",
            "line": None,
            "anchor": None,
            "description": "Anchorless finding one",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "src/a.py",
            "line": None,
            "anchor": None,
            "description": "Anchorless finding two",
            "verdict": "verified",
            "classification": "needs-fix",
        },
    ]
    res = record_findings(run_id="r1", findings_file=_write_json(tmp_path / "f.json", payload))
    keys = [item["finding_key"] for item in res["findings"]]
    assert len(set(keys)) == len(payload)


def test_finding_key_direct_helper() -> None:
    k1 = compute_finding_key(
        repo="Owner/Repo", path="a/b.py", cls="r-1", anchor_part="x = 1", occurrence=0
    )
    k2 = compute_finding_key(
        repo="owner/repo", path="a/b.py", cls="r-1", anchor_part="x = 1", occurrence=0
    )
    k3 = compute_finding_key(
        repo="owner/repo", path="a/b.py", cls="r-1", anchor_part="x = 1", occurrence=1
    )
    assert k1 == k2
    assert k1 != k3
    assert len(k1) == 32


# ── Step 2: record ────────────────────────────────────────────────────────────


def test_record_citations_internal_anchor_redaction_and_duplicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    synthetic_ghp = "gh" + "p_" + ("A" * 36)
    high_entropy = "aB3dE6fG9hJ2kL5mN8pQ1rS4tU7vW0xY3zZ"
    sha = _init_git_repo(
        repo_dir,
        files={
            "src/app.py": (
                "import os\n"
                f'TOKEN = "{synthetic_ghp}"\n'
                f'OPAQUE = "{high_entropy}"\n'
                "def run(): pass\n"
            )
        },
    )
    _insert_run(
        run_id="run-1",
        skill="pr-review",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-valid", "code-quality")],
    )
    payload = [
        # 0: Valid citation via native name "Code Quality" -> "code-quality"
        {
            "reviewer": "Code Quality",
            "category": "style",
            "rule": "r-valid",
            "path": "src/app.py",
            "line": 4,
            "anchor": None,
            "description": "Use explicit return",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        # 1: Hallucinated citation -> rule_id NULL, cited_rule preserved, invalid_citations += 1
        {
            "reviewer": "Code Quality",
            "category": "style",
            "rule": "r-not-loaded",
            "path": "src/app.py",
            "line": 4,
            "anchor": None,
            "description": "Hallucinated rule",
            "verdict": "needs_context",
            "classification": "needs-input",
        },
        # 2: Committed line with synthetic ghp token -> anchor_verified=1, stored redacted
        {
            "reviewer": "Security",
            "category": "security",
            "rule": "none",
            "path": "src/app.py",
            "line": 2,
            "anchor": None,
            "description": "Hardcoded token",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        # 3: Entropy-dropped anchor -> anchor=NULL, anchor_verified=0
        {
            "reviewer": "Security",
            "category": "security",
            "rule": "none",
            "path": "src/app.py",
            "line": 3,
            "anchor": None,
            "description": "High entropy string",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        # 4: Duplicate of 0 with lower-precedence false_positive -> duplicate=True, verified kept
        {
            "reviewer": "Code Quality",
            "category": "style",
            "rule": "r-valid",
            "path": "src/app.py",
            "line": 4,
            "anchor": None,
            "description": "Use explicit return",
            "verdict": "false_positive",
            "classification": "needs-fix",
        },
    ]
    res = record_findings(run_id="run-1", findings_file=_write_json(tmp_path / "f.json", payload))
    assert res["invalid_citations"] == 1
    assert [f["duplicate"] for f in res["findings"]] == [False, False, False, False, True]
    assert res["findings"][0]["finding_key"] == res["findings"][4]["finding_key"]

    conn = db.connect()
    try:
        rows = {
            r["finding_key"]: dict(r)
            for r in conn.execute("SELECT * FROM findings WHERE run_id = 'run-1'")
        }
    finally:
        conn.close()

    r0 = rows[res["findings"][0]["finding_key"]]
    assert r0["rule_id"] == "r-valid"
    assert r0["cited_rule"] == "r-valid"
    assert r0["verdict"] == "verified"
    assert r0["anchor"] == "def run(): pass"
    assert r0["anchor_verified"] == 1

    r1 = rows[res["findings"][1]["finding_key"]]
    assert r1["rule_id"] is None
    assert r1["cited_rule"] == "r-not-loaded"

    r2 = rows[res["findings"][2]["finding_key"]]
    assert r2["anchor_verified"] == 1
    assert synthetic_ghp not in r2["anchor"]
    assert "[REDACTED:github]" in r2["anchor"]

    r3 = rows[res["findings"][3]["finding_key"]]
    assert r3["anchor"] is None
    assert r3["anchor_verified"] == 0

    # Idempotent re-record
    res_again = record_findings(
        run_id="run-1", findings_file=_write_json(tmp_path / "f2.json", payload)
    )
    assert res_again["findings"] == res["findings"]


def test_record_duplicate_preserves_verified_even_when_false_positive_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    _insert_run(run_id="run-dup", repo_path=repo_dir, head_sha=sha)
    payload = [
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "a.py",
            "line": 1,
            "anchor": None,
            "description": "first fp",
            "verdict": "false_positive",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Correctness",
            "category": "correctness",
            "rule": "none",
            "path": "a.py",
            "line": 1,
            "anchor": None,
            "description": "then verified",
            "verdict": "verified",
            "classification": "needs-fix",
        },
    ]
    res = record_findings(run_id="run-dup", findings_file=_write_json(tmp_path / "d.json", payload))
    assert res["findings"][1]["duplicate"] is True
    conn = db.connect()
    try:
        row = conn.execute("SELECT verdict FROM findings WHERE run_id = 'run-dup'").fetchone()
        assert row is not None and row["verdict"] == "verified"
    finally:
        conn.close()


def test_record_fix_star_loaded_and_empty_array(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    _insert_run(
        run_id="fix-1",
        skill="fix",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-fix-rule", "*")],
    )
    res_empty = record_findings(
        run_id="fix-1", findings_file=_write_json(tmp_path / "empty.json", [])
    )
    assert res_empty == {"findings": [], "invalid_citations": 0}

    res_fix = record_findings(
        run_id="fix-1",
        findings_file=_write_json(
            tmp_path / "fix.json",
            [
                {
                    "reviewer": "investigator",
                    "category": "correctness",
                    "rule": "r-fix-rule",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "checked rule",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    assert res_fix["invalid_citations"] == 0


def test_record_unmapped_reviewer_with_star_or_verifier_citation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    _insert_run(
        run_id="run-unmapped",
        skill="pr-review",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[
            ("r-star", "*"),
            ("r-verifier", "verifier"),
            ("r-scoped", "correctness"),
        ],
    )
    res = record_findings(
        run_id="run-unmapped",
        findings_file=_write_json(
            tmp_path / "unmapped.json",
            [
                {
                    "reviewer": "Custom Unmapped Reviewer",
                    "category": "correctness",
                    "rule": "r-star",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "star rule cited by unmapped reviewer",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Custom Unmapped Reviewer",
                    "category": "correctness",
                    "rule": "r-verifier",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "verifier rule cited by unmapped reviewer",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Custom Unmapped Reviewer",
                    "category": "correctness",
                    "rule": "r-scoped",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "scoped rule invalid for unmapped reviewer",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
            ],
        ),
    )
    assert res["invalid_citations"] == 1
    conn = db.connect()
    try:
        rows = {
            r["finding_key"]: r["rule_id"]
            for r in conn.execute(
                "SELECT finding_key, rule_id FROM findings WHERE run_id = 'run-unmapped'"
            )
        }
    finally:
        conn.close()
    assert rows[res["findings"][0]["finding_key"]] == "r-star"
    assert rows[res["findings"][1]["finding_key"]] == "r-verifier"
    assert rows[res["findings"][2]["finding_key"]] is None


def test_record_convention_adherence_and_code_quality_distinct_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"src/app.py": "def run(): return 1\n"})
    _insert_run(
        run_id="run-ca-1",
        skill="pr-review",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[],
    )
    payload = [
        {
            "reviewer": "Code Quality",
            "category": "Style & Conventions",
            "rule": "none",
            "path": "src/app.py",
            "line": 1,
            "anchor": None,
            "description": "Use explicit helper naming",
            "verdict": "verified",
            "classification": "needs-fix",
        },
        {
            "reviewer": "Convention Adherence",
            "category": "Style & Conventions",
            "rule": "none",
            "path": "src/app.py",
            "line": 1,
            "anchor": None,
            "description": "Use explicit helper naming",
            "verdict": "needs_context",
            "classification": "needs-input",
        },
    ]
    findings_file = _write_json(tmp_path / "ca.json", payload)
    res1 = record_findings(run_id="run-ca-1", findings_file=findings_file)
    cq_key = res1["findings"][0]["finding_key"]
    ca_key = res1["findings"][1]["finding_key"]
    assert cq_key != ca_key
    assert [f["duplicate"] for f in res1["findings"]] == [False, False]
    assert cq_key == compute_finding_key(
        repo="owner/repo",
        path="src/app.py",
        cls="code-quality:Style & Conventions",
        anchor_part="def run(): return 1",
        occurrence=0,
    )
    assert ca_key == compute_finding_key(
        repo="owner/repo",
        path="src/app.py",
        cls="convention-adherence:Style & Conventions",
        anchor_part="def run(): return 1",
        occurrence=0,
    )

    conn = db.connect()
    try:
        rows = {
            r["finding_key"]: dict(r)
            for r in conn.execute("SELECT * FROM findings WHERE run_id = 'run-ca-1'")
        }
        assert set(rows) == {cq_key, ca_key}
        assert rows[cq_key]["reviewer"] == "Code Quality"
        assert rows[cq_key]["verdict"] == "verified"
        assert rows[ca_key]["reviewer"] == "Convention Adherence"
        assert rows[ca_key]["verdict"] == "needs_context"

        # Suppress only the Code Quality finding; Convention Adherence must remain unsuppressed.
        now = datetime.now(UTC)
        conn.execute(
            "INSERT INTO suppressions (finding_key, reason, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (
                cq_key,
                "dismissed (user-answer: ref-cq)",
                now.isoformat(),
                (now + timedelta(days=30)).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    _insert_run(
        run_id="run-ca-2",
        skill="pr-review",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[],
    )
    res2 = record_findings(run_id="run-ca-2", findings_file=findings_file)
    assert res2["findings"][0]["finding_key"] == cq_key
    assert res2["findings"][1]["finding_key"] == ca_key
    assert res2["findings"][0]["suppressed"] is True
    assert res2["findings"][1]["suppressed"] is False

    # Convention Adherence and Code Quality citing the same loaded code-quality rule at the
    # same anchor both validate with invalid_citations == 0 and deduplicate to one finding_key.
    _insert_run(
        run_id="run-ca-cite",
        skill="pr-review",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-cq-shared", "code-quality")],
    )
    cited_file = _write_json(
        tmp_path / "ca-cite.json",
        [
            {
                "reviewer": "Code Quality",
                "category": "Style & Conventions",
                "rule": "r-cq-shared",
                "path": "src/app.py",
                "line": 1,
                "anchor": None,
                "description": "Code Quality matches shared rule",
                "verdict": "verified",
                "classification": "needs-fix",
            },
            {
                "reviewer": "Convention Adherence",
                "category": "Style & Conventions",
                "rule": "r-cq-shared",
                "path": "src/app.py",
                "line": 1,
                "anchor": None,
                "description": "Convention Adherence matches shared rule",
                "verdict": "verified",
                "classification": "needs-fix",
            },
        ],
    )
    res_cite = record_findings(run_id="run-ca-cite", findings_file=cited_file)
    assert res_cite["invalid_citations"] == 0
    assert len(res_cite["findings"]) == 2
    assert res_cite["findings"][0]["finding_key"] == res_cite["findings"][1]["finding_key"]
    assert [entry["duplicate"] for entry in res_cite["findings"]] == [False, True]
    conn = db.connect()
    try:
        cited_rows = conn.execute(
            "SELECT rule_id, cited_rule FROM findings WHERE run_id = 'run-ca-cite'"
        ).fetchall()
        assert len(cited_rows) == 1
        assert cited_rows[0]["rule_id"] == "r-cq-shared"
        assert cited_rows[0]["cited_rule"] == "r-cq-shared"
    finally:
        conn.close()


def test_record_rejects_bad_paths_symlinks_oversize_and_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"ok.py": "line1\nline2\n"})

    # Add a git symlink (mode 120000) and a >2MB blob to git history
    secret_outside = tmp_path / "outside.txt"
    secret_outside.write_text("TOP SECRET\nLINE 2\n", encoding="utf-8")
    (repo_dir / "sym.py").symlink_to(secret_outside)
    (repo_dir / "big.py").write_text("a\n" * 1_100_000, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "symlink and big"],
        check=True,
        capture_output=True,
    )
    sha_sym = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    _insert_run(run_id="run-sec", repo_path=repo_dir, head_sha=sha_sym)
    _insert_run(run_id="run-wt", repo_path=repo_dir, head_sha=sha, worktree_anchors=True)
    _insert_run(run_id="run-fin", repo_path=repo_dir, head_sha=sha, status="finalized")

    # Git symlink (120000) and >2 MB blob never yield anchors
    res_sec = record_findings(
        run_id="run-sec",
        findings_file=_write_json(
            tmp_path / "sec.json",
            [
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "sym.py",
                    "line": 1,
                    "anchor": None,
                    "description": "symlink test",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "big.py",
                    "line": 1,
                    "anchor": None,
                    "description": "big blob test",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
            ],
        ),
    )
    assert len(res_sec["findings"]) == 2
    conn = db.connect()
    try:
        for r in conn.execute(
            "SELECT anchor, anchor_verified FROM findings WHERE run_id='run-sec'"
        ):
            assert r["anchor"] is None
            assert r["anchor_verified"] == 0
    finally:
        conn.close()

    # Worktree symlink read is also safely blocked while regular worktree file succeeds
    (repo_dir / "wt_sym.py").symlink_to(secret_outside)
    res_wt = record_findings(
        run_id="run-wt",
        findings_file=_write_json(
            tmp_path / "wt.json",
            [
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "wt_sym.py",
                    "line": 1,
                    "anchor": None,
                    "description": "wt symlink",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "ok.py",
                    "line": 2,
                    "anchor": None,
                    "description": "wt regular",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
            ],
        ),
    )
    conn = db.connect()
    try:
        r_sym = conn.execute(
            "SELECT anchor, anchor_verified FROM findings WHERE finding_key = ?",
            (res_wt["findings"][0]["finding_key"],),
        ).fetchone()
        r_ok = conn.execute(
            "SELECT anchor, anchor_verified FROM findings WHERE finding_key = ?",
            (res_wt["findings"][1]["finding_key"],),
        ).fetchone()
        assert r_sym is not None and r_sym["anchor"] is None and r_sym["anchor_verified"] == 0
        assert r_ok is not None and r_ok["anchor"] == "line2" and r_ok["anchor_verified"] == 1
    finally:
        conn.close()

    # Rejects ../, leading -, .git, and control-character paths with exit 2
    for bad_path in (
        "../escape.py",
        "-rf",
        ".git/config",
        "a.py\r",
        "a.py\n",
        "\na.py",
        "a\r\nb.py",
        "\ta.py",
        "a\x7f.py",
    ):
        bad_file = _write_json(
            tmp_path / "bad_path.json",
            [
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": bad_path,
                    "line": 1,
                    "anchor": None,
                    "description": "bad",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        )
        assert main(["record", "--run-id", "run-sec", "--findings-file", str(bad_file)]) == 2

    # Malformed JSON, unknown run, finalized run -> exit 2
    malformed = tmp_path / "bad.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    assert main(["record", "--run-id", "run-sec", "--findings-file", str(malformed)]) == 2

    valid_empty = _write_json(tmp_path / "ok_empty.json", [])
    assert main(["record", "--run-id", "no-such-run", "--findings-file", str(valid_empty)]) == 2
    assert main(["record", "--run-id", "run-fin", "--findings-file", str(valid_empty)]) == 2

    # Stdin '-' works
    res_stdin = record_findings(
        run_id="run-wt",
        findings_file="-",
        stdin_stream=io.BytesIO(b"[]"),
    )
    assert res_stdin == {"findings": [], "invalid_citations": 0}


def test_record_findings_rejects_over_max_payload_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    _insert_run(run_id="run-cap", repo_path=repo_dir, head_sha=sha)

    oversized = b"[" + (b" " * MAX_PAYLOAD_BYTES) + b"]"
    assert len(oversized) > MAX_PAYLOAD_BYTES

    with pytest.raises(RecordInputError, match="max size"):
        record_findings(
            run_id="run-cap",
            findings_file="-",
            stdin_stream=io.BytesIO(oversized),
        )

    oversized_file = tmp_path / "oversized.json"
    oversized_file.write_bytes(oversized)
    assert main(["record", "--run-id", "run-cap", "--findings-file", str(oversized_file)]) == 2


def test_record_run_safe_git_strips_env_and_passes_hardening_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    monkeypatch.setenv("GIT_DIR", "/nonexistent/evil.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/nonexistent")
    proc = run_safe_git(repo_dir, ["rev-parse", "--is-inside-work-tree"])
    assert proc.returncode == 0
    assert proc.stdout.strip() == "true"
    assert "core.fsmonitor=false" in proc.args
    assert "diff.external=" in proc.args
    assert "protocol.ext.allow=never" in proc.args
    assert "core.pager=cat" in proc.args


# ── Step 3: outcome & suppressions ────────────────────────────────────────────


def test_outcome_batch_cli_suppression_expiry_and_counters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_dir = _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\ny = 2\n"})
    _insert_run(
        run_id="r-1",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-style", "code-quality")],
    )
    finding_payload = [
        {
            "reviewer": "Code Quality",
            "category": "style",
            "rule": "r-style",
            "path": "a.py",
            "line": 1,
            "anchor": None,
            "description": "style item",
            "verdict": "verified",
            "classification": "needs-input",
        }
    ]
    rec = record_findings(
        run_id="r-1", findings_file=_write_json(tmp_path / "f.json", finding_payload)
    )
    fk = rec["findings"][0]["finding_key"]

    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    # Carried-over strong dismissal is stored weak and does NOT suppress
    res_co = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer-co",
                "run_id": "r-1",
                "carried_over": True,
            }
        ],
        now_fn=lambda: t0,
    )
    assert res_co["outcomes"][0]["strength"] == "weak"
    rec_after_weak = record_findings(
        run_id="r-1",
        findings_file=_write_json(tmp_path / "f2.json", finding_payload),
        now_fn=lambda: t0,
    )
    assert rec_after_weak["findings"][0]["suppressed"] is False

    # db.counters ignores weak outcomes
    conn = db.connect()
    try:
        assert db.counters(conn, "r-style")["dismissed"] == 0
    finally:
        conn.close()

    # Strong dismissal via CLI flags creates suppression
    assert (
        main(
            [
                "outcome",
                "--finding-key",
                fk,
                "--kind",
                "dismissed",
                "--strength",
                "strong",
                "--source",
                "user-answer",
                "--ref",
                "Defer",
                "--run-id",
                "r-1",
            ]
        )
        == 0
    )
    # Verify suppression exists and is active right now
    rec_sup = record_findings(
        run_id="r-1",
        findings_file=_write_json(tmp_path / "f3.json", finding_payload),
    )
    assert rec_sup["findings"][0]["suppressed"] is True

    # Identical repeat call inserts 0 new rows (idempotent)
    res_dup = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer",
                "run_id": "r-1",
            }
        ]
    )
    assert res_dup["recorded"] == 0

    # Expired suppression (clock advanced 91 days) no longer suppresses
    future = datetime.now(UTC) + timedelta(days=91)
    rec_expired = record_findings(
        run_id="r-1",
        findings_file=_write_json(tmp_path / "f4.json", finding_payload),
        now_fn=lambda: future,
    )
    assert rec_expired["findings"][0]["suppressed"] is False

    # Strong acceptance via --outcomes-file clears suppression and updates db.counters
    t_accept = datetime.now(UTC) + timedelta(seconds=5)
    out_file = _write_json(
        tmp_path / "outcomes.json",
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Fix now",
                "run_id": "r-1",
            }
        ],
    )
    assert main(["outcome", "--outcomes-file", str(out_file)]) == 0
    rec_cleared = record_findings(
        run_id="r-1",
        findings_file=_write_json(tmp_path / "f5.json", finding_payload),
        now_fn=lambda: t_accept,
    )
    assert rec_cleared["findings"][0]["suppressed"] is False

    conn = db.connect()
    try:
        c = db.counters(conn, "r-style")
        assert c["accepted"] == 1
        assert c["dismissed"] == 0
    finally:
        conn.close()
    assert store_dir.is_dir()


def test_outcome_dp_carry_over_detection_and_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"src/a.py": "x = 1\n"})
    hack_dir = repo_dir / "hack"
    hack_dir.mkdir()
    (hack_dir / "PROJECT.md").write_text("# Proj\n", encoding="utf-8")
    (hack_dir / "TODO.md").write_text("- [ ] item\n", encoding="utf-8")

    # Compute exact decision-persistence fingerprint for src/a.py,1,Security,pr-review
    fp = hashlib.sha256(b"src/a.py|Security|1|pr-review").hexdigest()[:32]
    dec_path = hack_dir / "review-decisions.json"
    dec_path.write_text(
        json.dumps(
            {
                "version": 1,
                "decisions": [
                    {
                        "fingerprint": fp,
                        "decision": "Defer",
                        "decided_at": "2026-12-09T18:00:00-05:00",  # 23:00 UTC < 2026-12-10T10:00Z
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    _insert_run(
        run_id="r-dp",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        started_at="2026-12-10T10:00:00Z",
    )
    rec = record_findings(
        run_id="r-dp",
        findings_file=_write_json(
            tmp_path / "f.json",
            [
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "src/a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "item",
                    "verdict": "verified",
                    "classification": "needs-input",
                }
            ],
        ),
    )
    fk = rec["findings"][0]["finding_key"]

    res = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer",
                "run_id": "r-dp",
                "dp": "src/a.py,1,Security,pr-review",
            }
        ]
    )
    assert res["outcomes"][0]["strength"] == "weak"
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 0
    finally:
        conn.close()

    # Same dp carry-over check when run_id is omitted (resolves started_at via latest_started_cache)
    monkeypatch.chdir(repo_dir)
    res_no_run = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer-no-run-id",
                "dp": "src/a.py,1,Security,pr-review",
            }
        ]
    )
    assert res_no_run["outcomes"][0]["strength"] == "weak"
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 0
    finally:
        conn.close()

    # Non-carried-over dp decision (decided_at >= started_at) stays strong and creates suppression
    dec_path.write_text(
        json.dumps(
            {
                "version": 1,
                "decisions": [
                    {
                        "fingerprint": fp,
                        "decision": "Defer",
                        "decided_at": "2026-12-10T10:05:00Z",  # >= 2026-12-10T10:00Z
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res_same_run = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer-same-run",
                "run_id": "r-dp",
                "dp": "src/a.py,1,Security,pr-review",
            }
        ]
    )
    assert res_same_run["outcomes"][0]["strength"] == "strong"
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0] == 1
    finally:
        conn.close()

    # Invalid source / unknown finding_key -> exit 2
    assert (
        main(
            [
                "outcome",
                "--finding-key",
                "deadbeef",
                "--kind",
                "dismissed",
                "--strength",
                "strong",
                "--source",
                "user-answer",
                "--ref",
                "Defer",
            ]
        )
        == 2
    )
    bad_src = _write_json(
        tmp_path / "bad_src.json",
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "strong",
                "source": "bogus",
                "ref": "x",
            }
        ],
    )
    assert main(["outcome", "--outcomes-file", str(bad_src)]) == 2


def test_outcome_replay_dismissed_does_not_extend_or_recreate_suppression(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    _insert_run(
        run_id="r-replay",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        loaded=[("r-style", "code-quality")],
    )
    finding_payload = [
        {
            "reviewer": "Code Quality",
            "category": "style",
            "rule": "r-style",
            "path": "a.py",
            "line": 1,
            "anchor": None,
            "description": "style item",
            "verdict": "verified",
            "classification": "needs-input",
        }
    ]
    rec = record_findings(
        run_id="r-replay", findings_file=_write_json(tmp_path / "f.json", finding_payload)
    )
    fk = rec["findings"][0]["finding_key"]

    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    dismiss_item = {
        "finding_key": fk,
        "kind": "dismissed",
        "strength": "strong",
        "source": "user-answer",
        "ref": "Defer",
        "run_id": "r-replay",
    }
    res1 = record_outcomes([dismiss_item], now_fn=lambda: t1)
    assert res1["recorded"] == 1

    conn = db.connect()
    try:
        sup_row = conn.execute(
            "SELECT expires_at FROM suppressions WHERE finding_key = ?", (fk,)
        ).fetchone()
        assert sup_row is not None
        orig_expires = sup_row["expires_at"]
    finally:
        conn.close()

    # Replaying the same dismissed outcome while suppression exists does NOT extend expires_at
    t2 = t1 + timedelta(days=10)
    res_replay_active = record_outcomes([dismiss_item], now_fn=lambda: t2)
    assert res_replay_active["recorded"] == 0
    conn = db.connect()
    try:
        sup_row2 = conn.execute(
            "SELECT expires_at FROM suppressions WHERE finding_key = ?", (fk,)
        ).fetchone()
        assert sup_row2 is not None and sup_row2["expires_at"] == orig_expires
    finally:
        conn.close()

    # Subsequent strong accepted deletes the suppression
    t3 = t1 + timedelta(days=11)
    res_accept = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Fix now",
                "run_id": "r-replay",
            }
        ],
        now_fn=lambda: t3,
    )
    assert res_accept["recorded"] == 1

    # Replaying the earlier strong dismissed outcome does NOT recreate suppression
    t4 = t1 + timedelta(days=12)
    res_replay_after = record_outcomes([dismiss_item], now_fn=lambda: t4)
    assert res_replay_after["recorded"] == 0
    assert res_replay_after["outcomes"][0]["inserted"] is False
    conn = db.connect()
    try:
        assert (
            conn.execute("SELECT 1 FROM suppressions WHERE finding_key = ?", (fk,)).fetchone()
            is None
        )
    finally:
        conn.close()
    rec_check = record_findings(
        run_id="r-replay",
        findings_file=_write_json(tmp_path / "f2.json", finding_payload),
        now_fn=lambda: t4,
    )
    assert rec_check["findings"][0]["suppressed"] is False


def test_outcome_cli_rejects_outcomes_file_with_single_item_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_env(monkeypatch, tmp_path)
    out_file = _write_json(tmp_path / "outcomes.json", [])

    for extra_args in (
        ["--carried-over"],
        ["--run-id", "r-1"],
        ["--repo", "owner/repo"],
        ["--branch", "feat/x"],
        ["--dp", "a.py,1,Security,pr-review"],
    ):
        rc = main(["outcome", "--outcomes-file", str(out_file), *extra_args])
        assert rc == 2
        assert "Cannot combine --outcomes-file" in capsys.readouterr().err


# ── Step 4: reconcile ─────────────────────────────────────────────────────────


def test_reconcile_anchor_diff_and_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    synthetic_ghp = "gh" + "p_" + ("B" * 36)
    sha1 = _init_git_repo(
        repo_dir,
        files={
            "keep.py": "keep_line()\n",
            "fix.py": "bad_call()\nok_call()\n",
            "fp.py": "fp_line()\n",
            "dis.py": "dis_line()\n",
            "del.py": "deleted_line()\n",
            "sec.py": f'TOKEN = "{synthetic_ghp}"\n',
        },
    )
    _insert_run(
        run_id="run-1",
        repo="Owner/Repo",
        repo_path=repo_dir,
        pr=10,
        branch="feat/rec",
        head_sha=sha1,
        started_at="2026-12-10T10:00:00Z",
    )
    rec = record_findings(
        run_id="run-1",
        findings_file=_write_json(
            tmp_path / "f1.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "keep.py",
                    "line": 1,
                    "anchor": None,
                    "description": "unchanged",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "fix.py",
                    "line": 1,
                    "anchor": None,
                    "description": "removed anchor",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "fp.py",
                    "line": 1,
                    "anchor": None,
                    "description": "false pos removed",
                    "verdict": "false_positive",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "dis.py",
                    "line": 1,
                    "anchor": None,
                    "description": "dismissed removed",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "del.py",
                    "line": 1,
                    "anchor": None,
                    "description": "deleted file",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "keep.py",
                    "line": None,
                    "anchor": "unverified_custom_line()",
                    "description": "unverified",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Security",
                    "category": "security",
                    "rule": "none",
                    "path": "sec.py",
                    "line": 1,
                    "anchor": None,
                    "description": "redacted line still present",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
            ],
        ),
    )
    fks = [f["finding_key"] for f in rec["findings"]]
    fk_keep, fk_fix, fk_fp, fk_dis, fk_del, fk_unv, fk_sec = fks
    _ = fk_keep, fk_fp, fk_unv, fk_sec

    record_outcomes(
        [
            {
                "finding_key": fk_dis,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer",
                "run_id": "run-1",
            }
        ]
    )

    sha2 = _commit_files(
        repo_dir,
        {
            "fix.py": "ok_call()\n",
            "fp.py": "clean()\n",
            "dis.py": "clean()\n",
            "del.py": None,
        },
        message="fix findings",
    )
    _insert_run(
        run_id="run-2",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=10,
        branch="feat/rec",
        head_sha=sha2,
        started_at="2026-12-10T11:00:00Z",
    )
    res1 = reconcile_run(run_id="run-2")
    assert res1["reconciled"] == 2
    res2 = reconcile_run(run_id="run-2")
    assert res2["reconciled"] == 0

    conn = db.connect()
    try:
        rows = conn.execute(
            """
            SELECT finding_key, kind, strength, source, ref
            FROM outcomes WHERE source = 'anchor-diff'
            """
        ).fetchall()
        got = {r["finding_key"]: dict(r) for r in rows}
        assert set(got.keys()) == {fk_fix, fk_del}
        assert got[fk_fix]["kind"] == "fixed"
        assert got[fk_fix]["strength"] == "weak"
        assert got[fk_fix]["ref"] == sha2
    finally:
        conn.close()

    # NULL head_sha is a no-op
    _insert_run(
        run_id="run-no-sha",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=10,
        head_sha=None,
        started_at="2026-12-10T12:00:00Z",
    )
    assert reconcile_run(run_id="run-no-sha")["reconciled"] == 0
    assert main(["reconcile", "--run-id", "missing-run"]) == 2


def test_reconcile_includes_finding_dismissed_then_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha1 = _init_git_repo(repo_dir, files={"fix.py": "bad_call()\nok_call()\n"})
    _insert_run(
        run_id="run-r1",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=15,
        branch="feat/reaccept",
        head_sha=sha1,
        started_at="2026-12-10T10:00:00Z",
    )
    rec = record_findings(
        run_id="run-r1",
        findings_file=_write_json(
            tmp_path / "f1.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "fix.py",
                    "line": 1,
                    "anchor": None,
                    "description": "bad call",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    fk = rec["findings"][0]["finding_key"]

    t1 = datetime(2026, 12, 10, 10, 5, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 10, 10, 10, 0, tzinfo=UTC)
    record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer",
                "run_id": "run-r1",
            }
        ],
        now_fn=lambda: t1,
    )
    record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Fix now",
                "run_id": "run-r1",
            }
        ],
        now_fn=lambda: t2,
    )

    sha2 = _commit_files(repo_dir, {"fix.py": "ok_call()\n"}, message="fix it")
    _insert_run(
        run_id="run-r2",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=15,
        branch="feat/reaccept",
        head_sha=sha2,
        started_at="2026-12-10T11:00:00Z",
    )
    res = reconcile_run(run_id="run-r2")
    assert res["reconciled"] == 1
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT kind, strength, ref FROM outcomes "
            "WHERE finding_key = ? AND source = 'anchor-diff'",
            (fk,),
        ).fetchone()
        assert row is not None
        assert dict(row) == {"kind": "fixed", "strength": "weak", "ref": sha2}
    finally:
        conn.close()


# ── Step 5: fetch_file_at_ref & merge-check ───────────────────────────────────


def _install_gh_shim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    script_body: str,
) -> Path:
    bin_dir = tmp_path / "shim-bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "gh_calls.log"
    gh_path = bin_dir / "gh"
    gh_path.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log_file}'\n{script_body}\n",
        encoding="utf-8",
    )
    os.chmod(gh_path, 0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    return log_file


def test_fetch_file_at_ref_validation_headers_and_caps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sha = "a" * 40
    # Path/input validation
    with pytest.raises(ValueError):
        fetch_file_at_ref("owner/repo", "../etc/passwd", sha)
    with pytest.raises(ValueError):
        fetch_file_at_ref("owner/repo", "/abs/path", sha)
    with pytest.raises(ValueError):
        fetch_file_at_ref("owner/repo", "-flag", sha)
    with pytest.raises(ValueError):
        fetch_file_at_ref("owner/../bad", "a.py", sha)
    with pytest.raises(ValueError):
        fetch_file_at_ref("owner/repo", "a.py", "ABCDEF" + "0" * 34)

    # ?ref=evil# is percent-encoded cleanly, never overriding ?ref=<sha>
    log_file = _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/1.1 100 Continue\\r\\n\\r\\n"
        "HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nhello world\\n'",
    )
    status, body = fetch_file_at_ref("owner/repo", "dir/a?ref=evil#", sha)
    assert status == "ok"
    assert body == "hello world\n"
    logged = log_file.read_text(encoding="utf-8")
    assert f"repos/owner/repo/contents/dir/a%3Fref%3Devil%23?ref={sha}" in logged

    # 302 redirect + 200 LF-only headers + lowercase content-type application/json -> not_found
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/2.0 302 Found\\nLocation: https://example.com\\n\\n"
        "HTTP/2.0 200 OK\\ncontent-type: application/json; charset=utf-8\\n\\n[]'",
    )
    assert fetch_file_at_ref("owner/repo", "dir", sha) == ("not_found", None)

    # 404 with exit 1 -> not_found
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/2.0 404 Not Found\\r\\n\\r\\n{}'\nexit 1",
    )
    assert fetch_file_at_ref("owner/repo", "gone.py", sha) == ("not_found", None)

    # 200 with exit 1 -> error
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\npartial'\nexit 1",
    )
    assert fetch_file_at_ref("owner/repo", "a.py", sha) == ("error", None)

    # 403 / 500 / missing HTTP header -> error
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/2.0 403 Forbidden\\r\\n\\r\\n{}'\nexit 1",
    )
    assert fetch_file_at_ref("owner/repo", "a.py", sha) == ("error", None)

    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'not an http response\\n'\nexit 1",
    )
    assert fetch_file_at_ref("owner/repo", "a.py", sha) == ("error", None)

    # Over 10 MB cap -> error
    over_blocks = MAX_GH_FETCH_BYTES // 65536 + 2
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\n'\n"
        f"dd if=/dev/zero bs=65536 count={over_blocks} 2>/dev/null | tr '\\0' 'x'",
    )
    assert fetch_file_at_ref("owner/repo", "huge.py", sha) == ("error", None)

    # Timeout terminates subprocess and returns ("error", None)
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        "sleep 5\n",
    )
    assert fetch_file_at_ref("owner/repo", "slow.py", sha, timeout=0.1) == ("error", None)


def test_fetch_file_at_ref_on_rate_limit_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sha = "b" * 40
    counter = tmp_path / "attempt.txt"

    # 1. HTTP 429 retries once via on_rate_limit and succeeds on attempt 2
    counter.write_text("0", encoding="utf-8")
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""\
n=$(cat '{counter}')
n=$((n + 1))
printf '%s' "$n" > '{counter}'
if [ "$n" -eq 1 ]; then
    printf 'HTTP/1.1 429 Too Many Requests\\r\\nRetry-After: 5\\r\\n\\r\\nrate limited'
else
    printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nok body\\n'
fi""",
    )
    seen_headers: list[dict[str, str]] = []

    def _allow_retry(headers: dict[str, str]) -> bool:
        seen_headers.append(headers)
        return True

    assert fetch_file_at_ref("owner/repo", "rl429.py", sha, on_rate_limit=_allow_retry) == (
        "ok",
        "ok body\n",
    )
    assert len(seen_headers) == 1
    assert seen_headers[0]["retry-after"] == "5"

    # 2. HTTP 403 with x-ratelimit-remaining: 0 and x-ratelimit-reset (no retry-after)
    counter.write_text("0", encoding="utf-8")
    _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""\
n=$(cat '{counter}')
n=$((n + 1))
printf '%s' "$n" > '{counter}'
if [ "$n" -eq 1 ]; then
    printf 'HTTP/1.1 403 Forbidden\\r\\nX-RateLimit-Remaining: 0\\r\\n'
    printf 'X-RateLimit-Reset: 1999999999\\r\\n\\r\\nquota exhausted'
else
    printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nrecovered\\n'
fi""",
    )
    seen_headers.clear()
    assert fetch_file_at_ref("owner/repo", "rl403.py", sha, on_rate_limit=_allow_retry) == (
        "ok",
        "recovered\n",
    )
    assert len(seen_headers) == 1
    assert seen_headers[0]["x-ratelimit-remaining"] == "0"
    assert seen_headers[0]["x-ratelimit-reset"] == "1999999999"

    # 3. on_rate_limit returning False does NOT retry
    log_file = _install_gh_shim(
        monkeypatch,
        tmp_path,
        "printf 'HTTP/1.1 429 Too Many Requests\\r\\nRetry-After: 10\\r\\n\\r\\nlimited'",
    )
    log_file.write_text("", encoding="utf-8")
    deny_calls = 0

    def _deny_retry(_headers: dict[str, str]) -> bool:
        nonlocal deny_calls
        deny_calls += 1
        return False

    assert fetch_file_at_ref("owner/repo", "deny.py", sha, on_rate_limit=_deny_retry) == (
        "error",
        None,
    )
    assert deny_calls == 1
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 1

    # 4. Retry exhaustion (both attempts return 429) -> ('error', None), callback called once
    log_file.write_text("", encoding="utf-8")
    seen_headers.clear()
    assert fetch_file_at_ref("owner/repo", "exhaust.py", sha, on_rate_limit=_allow_retry) == (
        "error",
        None,
    )
    assert len(seen_headers) == 1
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 2


def test_anchor_in_file_whitespace_normalization() -> None:
    content = "def run():\n    value\t  =   compute(  a,  b )\n    return value\n"
    assert anchor_in_file("  value = compute( a, b )  ", content) is True
    assert anchor_in_file("value = compute( a, b )", content) is True
    assert anchor_in_file("value = compute(a, b)", content) is False
    assert anchor_in_file("   \t  ", content) is False
    assert anchor_in_file("", content) is False


def test_merge_check_upgrades_errors_branches_pr_matching_and_pagination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    synthetic_ghp = "gh" + "p_" + ("C" * 36)
    sha = _init_git_repo(
        repo_dir,
        files={
            "fixed.py": "old_bug()\n",
            "fixed2.py": "old_bug_two()\n",
            "deleted.py": "gone_bug()\n",
            "dir_replaced.py": "dir_bug()\n",
            "still_present.py": f'TOKEN = "{synthetic_ghp}"\n',
            "err_file.py": "err_bug()\n",
            "anchor_diff_only.py": "diff_bug()\n",
            "open.py": "open_bug()\n",
            "no_pr.py": "no_pr_bug()\n",
            "default_br.py": "default_br_bug()\n",
        },
    )
    mc1 = "1" * 40
    mc2 = "2" * 40

    # Run 1 (PR 101): 4 findings (fixed, deleted, dir_replaced, still_present)
    _insert_run(
        run_id="run-merged",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=101,
        branch="feat/merged",
        head_sha=sha,
        started_at="2026-12-01T10:00:00Z",
    )
    rec1 = record_findings(
        run_id="run-merged",
        findings_file=_write_json(
            tmp_path / "f1.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": p,
                    "line": 1,
                    "anchor": None,
                    "description": f"bug in {p}",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
                for p in ("fixed.py", "deleted.py", "dir_replaced.py", "still_present.py")
            ],
        ),
    )
    fks1 = [f["finding_key"] for f in rec1["findings"]]
    # Pre-dismiss fixed.py so we verify merge upgrade clears suppression
    record_outcomes(
        [
            {
                "finding_key": fks1[0],
                "kind": "dismissed",
                "strength": "strong",
                "source": "user-answer",
                "ref": "Defer",
                "run_id": "run-merged",
            }
        ]
    )
    # Record strong-requested fix outcomes -> forced weak!
    res_fix = record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "strong",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-merged",
            }
            for fk in fks1
        ]
    )
    assert all(item["strength"] == "weak" for item in res_fix["outcomes"])

    # Run 2 (same PR 101 -> should share 1 gh pr view) with anchor-diff outcome (never upgraded)
    _insert_run(
        run_id="run-same-pr",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=101,
        branch="feat/merged",
        head_sha=sha,
        started_at="2026-12-01T10:05:00Z",
    )
    rec2 = record_findings(
        run_id="run-same-pr",
        findings_file=_write_json(
            tmp_path / "f2.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "fixed2.py",
                    "line": 1,
                    "anchor": None,
                    "description": "same pr second run",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "anchor_diff_only.py",
                    "line": 1,
                    "anchor": None,
                    "description": "anchor diff",
                    "verdict": "verified",
                    "classification": "needs-fix",
                },
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec2["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-same-pr",
            },
            {
                "finding_key": rec2["findings"][1]["finding_key"],
                "kind": "fixed",
                "strength": "weak",
                "source": "anchor-diff",
                "ref": sha,
                "run_id": "run-same-pr",
            },
        ]
    )

    # Run 3 (PR 102): encounters HTTP 403 on err_file.py -> increments attempts, unresolvable at 3rd
    _insert_run(
        run_id="run-err",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=102,
        branch="feat/err",
        head_sha=sha,
        started_at="2026-12-01T10:10:00Z",
    )
    rec3 = record_findings(
        run_id="run-err",
        findings_file=_write_json(
            tmp_path / "f3.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "err_file.py",
                    "line": 1,
                    "anchor": None,
                    "description": "err",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec3["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-err",
            }
        ]
    )

    # Run 4 (no pr, branch feat/open): OPEN PR created BEFORE started_at matches and stays open
    _insert_run(
        run_id="run-open",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=None,
        branch="feat/open",
        head_sha=sha,
        started_at="2026-12-05T10:00:00Z",
    )
    rec4 = record_findings(
        run_id="run-open",
        findings_file=_write_json(
            tmp_path / "f4.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "open.py",
                    "line": 1,
                    "anchor": None,
                    "description": "open pr",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec4["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-open",
            }
        ]
    )

    # Run 5 (no pr, branch feat/no-pr-yet): old merged PR -> open <=30d, unresolvable >30d
    _insert_run(
        run_id="run-no-pr",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=None,
        branch="feat/no-pr-yet",
        head_sha=sha,
        started_at="2026-12-05T10:00:00Z",
    )
    rec5 = record_findings(
        run_id="run-no-pr",
        findings_file=_write_json(
            tmp_path / "f5.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "no_pr.py",
                    "line": 1,
                    "anchor": None,
                    "description": "no pr yet",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec5["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-no-pr",
            }
        ]
    )

    # Run 6 (no pr, default branch main) -> unresolvable
    _insert_run(
        run_id="run-default-br",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=None,
        branch="main",
        head_sha=sha,
        started_at="2026-12-05T10:00:00Z",
    )
    rec6 = record_findings(
        run_id="run-default-br",
        findings_file=_write_json(
            tmp_path / "f6.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "default_br.py",
                    "line": 1,
                    "anchor": None,
                    "description": "main branch",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec6["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-default-br",
            }
        ]
    )

    gh_script = f"""
cmd="$1"
case "$cmd" in
  repo)
    printf 'main\\n'
    ;;
  pr)
    sub="$2"
    if [ "$sub" = "list" ]; then
      case "$*" in
        *"--head=feat/open"*)
          printf '[{{"number":103,"state":"OPEN","createdAt":"2026-12-01T00:00:00Z"}}]\\n'
          ;;
        *"--head=feat/no-pr-yet"*)
          printf '[{{"number":99,"state":"MERGED",'
          printf '"mergedAt":"2026-11-01T00:00:00Z","createdAt":"2026-10-30T00:00:00Z"}}]\\n'
          ;;
        *)
          printf '[]\\n'
          ;;
      esac
    elif [ "$sub" = "view" ]; then
      prnum="$3"
      case "$prnum" in
        101)
          printf '{{"state":"MERGED","mergedAt":"2026-12-02T00:00:00Z",'
          printf '"mergeCommit":{{"oid":"{mc1}"}}}}\\n'
          ;;
        102)
          printf '{{"state":"MERGED","mergedAt":"2026-12-02T00:00:00Z",'
          printf '"mergeCommit":{{"oid":"{mc2}"}}}}\\n'
          ;;
        103)
          printf '{{"state":"OPEN","mergedAt":null,"mergeCommit":null}}\\n'
          ;;
      esac
    fi
    ;;
  api)
    case "$*" in
      *"/contents/fixed.py"*|*"/contents/fixed2.py"*)
        printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nnew_clean_code()\\n'
        ;;
      *"/contents/deleted.py"*)
        printf 'HTTP/2.0 404 Not Found\\r\\n\\r\\n{{}}'
        exit 1
        ;;
      *"/contents/dir_replaced.py"*)
        printf 'HTTP/2.0 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n[]'
        ;;
      *"/contents/still_present.py"*)
        printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\n'
        printf 'TOKEN = "{synthetic_ghp}"\\n'
        ;;
      *"/contents/err_file.py"*)
        printf 'HTTP/2.0 403 Forbidden\\r\\n\\r\\n{{}}'
        exit 1
        ;;
    esac
    ;;
esac
"""
    log_file = _install_gh_shim(monkeypatch, tmp_path, gh_script)

    now_within = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
    res_mc = merge_check(now_fn=lambda: now_within)
    assert res_mc["merged"] == 2  # run-merged and run-same-pr
    # fixed.py, deleted.py, dir_replaced.py on run-merged + fixed2.py on run-same-pr
    assert res_mc["upgraded"] == 4
    assert res_mc["errors"] == 1  # run-err attempt 1

    calls = log_file.read_text(encoding="utf-8").splitlines()
    pr_101_views = [c for c in calls if c.startswith("pr view 101 ")]
    assert len(pr_101_views) == 1
    pr_list_calls = [c for c in calls if c.startswith("pr list ")]
    assert all("--author=@me" in c and "--head=" in c for c in pr_list_calls)
    repo_view_calls = [c for c in calls if c.startswith("repo view ")]
    assert repo_view_calls
    assert all(c.endswith(" -- owner/repo") for c in repo_view_calls)

    conn = db.connect()
    try:
        # Suppression cleared for fixed.py
        assert (
            conn.execute("SELECT 1 FROM suppressions WHERE finding_key = ?", (fks1[0],)).fetchone()
            is None
        )
        # still_present.py and anchor_diff_only.py NOT upgraded
        assert (
            conn.execute(
                "SELECT 1 FROM outcomes WHERE finding_key = ? AND source = 'merge'",
                (fks1[3],),
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM outcomes WHERE finding_key = ? AND source = 'merge'",
                (rec2["findings"][1]["finding_key"],),
            ).fetchone()
            is None
        )
        mc_rows = {
            r["run_id"]: dict(r)
            for r in conn.execute("SELECT run_id, state, attempts FROM merge_checks")
        }
        assert mc_rows["run-merged"]["state"] == "merged"
        assert mc_rows["run-err"] == {"run_id": "run-err", "state": "open", "attempts": 1}
        assert mc_rows["run-open"] == {"run_id": "run-open", "state": "open", "attempts": 0}
        assert mc_rows["run-no-pr"]["state"] == "open"
        assert mc_rows["run-default-br"]["state"] == "unresolvable"
    finally:
        conn.close()

    # 2nd and 3rd failures on run-err -> reaches unresolvable on 3rd
    merge_check(now_fn=lambda: now_within)
    merge_check(now_fn=lambda: now_within)
    conn = db.connect()
    try:
        row_err = conn.execute(
            "SELECT state, attempts FROM merge_checks WHERE run_id = 'run-err'"
        ).fetchone()
        assert row_err is not None
        assert row_err["state"] == "unresolvable"
        assert row_err["attempts"] == 3
    finally:
        conn.close()

    # After >30 days, run-no-pr transitions to unresolvable
    after_31d = datetime(2027, 1, 6, 10, 0, 0, tzinfo=UTC)
    merge_check(now_fn=lambda: after_31d)
    conn = db.connect()
    try:
        row_np = conn.execute(
            "SELECT state FROM merge_checks WHERE run_id = 'run-no-pr'"
        ).fetchone()
        assert row_np is not None and row_np["state"] == "unresolvable"
    finally:
        conn.close()


def test_merge_check_60_runs_batch_limit_and_null_run_attribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={f"a_{i}.py": f"old_{i}()\n" for i in range(60)})
    mc = "3" * 40

    # Create 60 runs with weak fix outcomes
    for i in range(60):
        rid = f"run-{i:02d}"
        _insert_run(
            run_id=rid,
            repo="owner/repo",
            repo_path=repo_dir,
            pr=200,
            branch="feat/batch",
            head_sha=sha,
            started_at=f"2026-12-01T00:{i:02d}:00Z",
        )
        rec = record_findings(
            run_id=rid,
            findings_file=_write_json(
                tmp_path / f"f_{i}.json",
                [
                    {
                        "reviewer": "Correctness",
                        "category": "correctness",
                        "rule": "none",
                        "path": f"a_{i}.py",
                        "line": 1,
                        "anchor": None,
                        "description": f"bug {i}",
                        "verdict": "verified",
                        "classification": "needs-fix",
                    }
                ],
            ),
        )
        # On i == 0, test outcomes.run_id=NULL fallback to (repo, branch)
        record_outcomes(
            [
                {
                    "finding_key": rec["findings"][0]["finding_key"],
                    "kind": "accepted",
                    "strength": "weak",
                    "source": "fix",
                    "ref": f"working-tree@{sha}",
                    "run_id": None if i == 0 else rid,
                    "repo": "owner/repo",
                    "branch": "feat/batch",
                }
            ]
        )

    _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""
case "$1" in
  pr)
    printf '{{"state":"MERGED","mergedAt":"2026-12-02T00:00:00Z",'
    printf '"mergeCommit":{{"oid":"{mc}"}}}}\\n'
    ;;
  api)
    printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nnew()\\n'
    ;;
esac
""",
    )
    res1 = merge_check()
    res2 = merge_check()
    assert res1["runs_checked"] == 50
    assert res2["runs_checked"] == 10
    assert res2["merged"] == 10


def test_merge_check_50_open_runs_do_not_starve_newer_merged_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(
        repo_dir,
        files={
            **{f"open_{i:02d}.py": f"open_{i}()\n" for i in range(50)},
            "newer.py": "old_bug()\n",
        },
    )
    mc = "4" * 40

    # 50 older open runs (pr=500) + 1 newer merged run (pr=501)
    for i in range(50):
        rid = f"run-open-{i:02d}"
        _insert_run(
            run_id=rid,
            repo="owner/repo",
            repo_path=repo_dir,
            pr=500,
            branch="feat/open",
            head_sha=sha,
            started_at=f"2026-12-01T00:{i:02d}:00Z",
        )
        rec = record_findings(
            run_id=rid,
            findings_file=_write_json(
                tmp_path / f"fo_{i}.json",
                [
                    {
                        "reviewer": "Correctness",
                        "category": "correctness",
                        "rule": "none",
                        "path": f"open_{i:02d}.py",
                        "line": 1,
                        "anchor": None,
                        "description": f"open {i}",
                        "verdict": "verified",
                        "classification": "needs-fix",
                    }
                ],
            ),
        )
        record_outcomes(
            [
                {
                    "finding_key": rec["findings"][0]["finding_key"],
                    "kind": "accepted",
                    "strength": "weak",
                    "source": "fix",
                    "ref": f"working-tree@{sha}",
                    "run_id": rid,
                }
            ]
        )

    _insert_run(
        run_id="run-newer-merged",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=501,
        branch="feat/merged",
        head_sha=sha,
        started_at="2026-12-02T00:00:00Z",
    )
    rec_new = record_findings(
        run_id="run-newer-merged",
        findings_file=_write_json(
            tmp_path / "f_new.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "newer.py",
                    "line": 1,
                    "anchor": None,
                    "description": "newer bug",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    record_outcomes(
        [
            {
                "finding_key": rec_new["findings"][0]["finding_key"],
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "run-newer-merged",
            }
        ]
    )

    _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""
case "$1" in
  pr)
    if [ "$2" = "view" ]; then
      if [ "$3" = "500" ]; then
        printf '{{"state":"OPEN","mergedAt":null,"mergeCommit":null}}\\n'
      elif [ "$3" = "501" ]; then
        printf '{{"state":"MERGED","mergedAt":"2026-12-03T00:00:00Z",'
        printf '"mergeCommit":{{"oid":"{mc}"}}}}\\n'
      fi
    fi
    ;;
  api)
    printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nclean()\\n'
    ;;
esac
""",
    )

    t1 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    res1 = merge_check(now_fn=lambda: t1)
    assert res1["runs_checked"] == 50
    assert res1["open"] == 50
    assert res1["merged"] == 0

    t2 = datetime(2026, 12, 4, 10, 5, 0, tzinfo=UTC)
    res2 = merge_check(now_fn=lambda: t2)
    assert res2["runs_checked"] == 50
    assert res2["merged"] == 1
    assert res2["upgraded"] == 1

    conn = db.connect()
    try:
        mc_row = conn.execute(
            "SELECT state FROM merge_checks WHERE run_id = 'run-newer-merged'"
        ).fetchone()
        assert mc_row is not None and mc_row["state"] == "merged"
    finally:
        conn.close()


def test_merge_check_reuses_persisted_pr_and_handles_edge_states(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(
        repo_dir,
        files={
            "null_pr.py": "null_bug()\n",
            "closed_pr.py": "closed_bug()\n",
            "old_merge.py": "old_merge_bug()\n",
            "bad_pr.py": "bad_pr_bug()\n",
            "repo_a.py": "a_bug()\n",
            "repo_b.py": "b_bug()\n",
        },
    )
    mc = "5" * 40

    def _add_run_with_fix(
        rid: str,
        *,
        repo: str = "owner/repo",
        pr: int | None,
        branch: str | None,
        rel_path: str,
        started_at: str = "2026-12-10T10:00:00Z",
    ) -> str:
        _insert_run(
            run_id=rid,
            repo=repo,
            repo_path=repo_dir,
            pr=pr,
            branch=branch,
            head_sha=sha,
            started_at=started_at,
        )
        rec = record_findings(
            run_id=rid,
            findings_file=_write_json(
                tmp_path / f"{rid}.json",
                [
                    {
                        "reviewer": "Correctness",
                        "category": "correctness",
                        "rule": "none",
                        "path": rel_path,
                        "line": 1,
                        "anchor": None,
                        "description": f"bug in {rel_path}",
                        "verdict": "verified",
                        "classification": "needs-fix",
                    }
                ],
            ),
        )
        fk = rec["findings"][0]["finding_key"]
        record_outcomes(
            [
                {
                    "finding_key": fk,
                    "kind": "accepted",
                    "strength": "weak",
                    "source": "fix",
                    "ref": f"working-tree@{sha}",
                    "run_id": rid,
                }
            ]
        )
        return fk

    # 1. runs.pr IS NULL -> resolves PR 777 on poll 1, reuses merge_checks.pr on poll 2
    _add_run_with_fix("run-null-pr", pr=None, branch="feat/reuse", rel_path="null_pr.py")
    # 2. CLOSED PR -> terminal closed
    _add_run_with_fix("run-closed", pr=778, branch="feat/closed", rel_path="closed_pr.py")
    # 3. mergedAt <= started_at -> terminal unresolvable
    _add_run_with_fix(
        "run-old-merge",
        pr=779,
        branch="feat/old-merge",
        rel_path="old_merge.py",
        started_at="2026-12-10T10:00:00Z",
    )
    # 4. runs.pr <= 0 -> marks unresolvable instead of AssertionError
    _add_run_with_fix("run-pr-zero", pr=0, branch="feat/pr-zero", rel_path="bad_pr.py")
    # 5. Another repo for repo= filtering
    _add_run_with_fix(
        "run-other-repo",
        repo="owner/other",
        pr=880,
        branch="feat/other",
        rel_path="repo_b.py",
    )

    state_flag = tmp_path / "pr777_merged"
    log_file = _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""
case "$1" in
  repo)
    printf 'main\\n'
    ;;
  pr)
    if [ "$2" = "list" ]; then
      printf '[{{"number":777,"state":"OPEN","createdAt":"2026-12-09T00:00:00Z"}}]\\n'
    elif [ "$2" = "view" ]; then
      case "$3" in
        777)
          if [ -f "{state_flag}" ]; then
            printf '{{"state":"MERGED","mergedAt":"2026-12-11T00:00:00Z",'
            printf '"mergeCommit":{{"oid":"{mc}"}}}}\\n'
          else
            printf '{{"state":"OPEN","mergedAt":null,"mergeCommit":null}}\\n'
          fi
          ;;
        778)
          printf '{{"state":"CLOSED","mergedAt":null,"mergeCommit":null}}\\n'
          ;;
        779)
          printf '{{"state":"MERGED","mergedAt":"2026-12-10T10:00:00Z",'
          printf '"mergeCommit":{{"oid":"{mc}"}}}}\\n'
          ;;
        880)
          printf '{{"state":"OPEN","mergedAt":null,"mergeCommit":null}}\\n'
          ;;
      esac
    fi
    ;;
  api)
    printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nclean()\\n'
    ;;
esac
""",
    )

    res1 = merge_check(repo="owner/repo")
    assert res1["runs_checked"] == 4
    assert res1["open"] == 1
    assert res1["closed"] == 1
    assert res1["unresolvable"] == 2  # run-old-merge + run-pr-zero

    calls_after_1 = log_file.read_text(encoding="utf-8").splitlines()
    assert any(c.startswith("repo view ") for c in calls_after_1)
    assert any(c.startswith("pr list ") for c in calls_after_1)

    # Mark PR 777 merged and run 2nd merge_check; must NOT re-call repo view or pr list
    state_flag.write_text("1", encoding="utf-8")
    res2 = merge_check(repo="owner/repo")
    assert res2["runs_checked"] == 1  # only run-null-pr (closed & unresolvable are terminal)
    assert res2["merged"] == 1
    assert res2["upgraded"] == 1

    all_calls = log_file.read_text(encoding="utf-8").splitlines()
    calls_poll_2 = all_calls[len(calls_after_1) :]
    assert not any(c.startswith("repo view ") for c in calls_poll_2)
    assert not any(c.startswith("pr list ") for c in calls_poll_2)
    assert [c for c in calls_poll_2 if c.startswith("pr view 777 ")]

    conn = db.connect()
    try:
        mc_rows = {
            r["run_id"]: dict(r) for r in conn.execute("SELECT run_id, pr, state FROM merge_checks")
        }
        assert mc_rows["run-null-pr"] == {"run_id": "run-null-pr", "pr": 777, "state": "merged"}
        assert mc_rows["run-closed"]["state"] == "closed"
        assert mc_rows["run-old-merge"]["state"] == "unresolvable"
        assert mc_rows["run-pr-zero"]["state"] == "unresolvable"
        assert "run-other-repo" not in mc_rows

        # STRUCT-001: _upsert_merge_check never overwrites terminal state back to 'open'
        for rid, term_state in (
            ("run-null-pr", "merged"),
            ("run-closed", "closed"),
            ("run-pr-zero", "unresolvable"),
        ):
            with db.transaction(conn):
                changed = _upsert_merge_check(
                    conn,
                    run_id=rid,
                    pr=999,
                    state="open",
                    attempts=0,
                    checked_at="2026-12-18T12:00:00Z",
                )
            assert changed is False
            row = conn.execute("SELECT state FROM merge_checks WHERE run_id = ?", (rid,)).fetchone()
            assert row is not None and row["state"] == term_state
    finally:
        conn.close()

    # Invalid --repo CLI argument -> exit 2
    assert main(["merge-check", "--repo", "../invalid"]) == 2


def test_select_pr_from_list_earliest_merged_and_closed_fallback() -> None:
    started = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)
    prs_merged = [
        {"number": 10, "state": "MERGED", "mergedAt": "2026-12-09T00:00:00Z"},
        {"number": 12, "state": "MERGED", "mergedAt": "2026-12-12T00:00:00Z"},
        {"number": 11, "state": "MERGED", "mergedAt": "2026-12-11T00:00:00Z"},
        {"number": 13, "state": "CLOSED", "closedAt": "2026-12-11T00:00:00Z"},
    ]
    assert _select_pr_from_list(prs_merged, started) == (11, "MERGED")

    prs_closed_only = [
        {"number": 20, "state": "CLOSED", "closedAt": "2026-12-10T10:00:00Z"},
        {"number": 21, "state": "CLOSED", "closedAt": "2026-12-10T11:00:00Z"},
    ]
    assert _select_pr_from_list(prs_closed_only, started) == (21, "CLOSED")


def test_merge_check_fix_run_id_resolves_originating_review_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"buggy.py": "unsafe_call()\n"})
    mc = "6" * 40

    # Originating review run has the finding row
    _insert_run(
        run_id="pr-review-1",
        skill="pr-review",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=300,
        branch="feat/fix-link",
        head_sha=sha,
        started_at="2026-12-10T10:00:00Z",
    )
    rec = record_findings(
        run_id="pr-review-1",
        findings_file=_write_json(
            tmp_path / "rev.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": "buggy.py",
                    "line": 1,
                    "anchor": None,
                    "description": "unsafe call",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    fk = rec["findings"][0]["finding_key"]

    # Subsequent fix run has NO findings rows of its own
    _insert_run(
        run_id="fix-1",
        skill="fix",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=None,
        branch="feat/fix-link",
        head_sha=sha,
        started_at="2026-12-10T10:30:00Z",
    )
    record_outcomes(
        [
            {
                "finding_key": fk,
                "kind": "accepted",
                "strength": "weak",
                "source": "fix",
                "ref": f"working-tree@{sha}",
                "run_id": "fix-1",
            }
        ]
    )

    _install_gh_shim(
        monkeypatch,
        tmp_path,
        f"""
case "$1" in
  pr)
    printf '{{"state":"MERGED","mergedAt":"2026-12-11T00:00:00Z",'
    printf '"mergeCommit":{{"oid":"{mc}"}}}}\\n'
    ;;
  api)
    printf 'HTTP/2.0 200 OK\\r\\nContent-Type: text/plain\\r\\n\\r\\nsafe_call()\\n'
    ;;
esac
""",
    )
    res = merge_check()
    assert res["merged"] == 1
    assert res["upgraded"] == 1

    conn = db.connect()
    try:
        out_row = conn.execute(
            "SELECT kind, strength, run_id FROM outcomes "
            "WHERE finding_key = ? AND source = 'merge'",
            (fk,),
        ).fetchone()
        assert out_row is not None
        assert dict(out_row) == {"kind": "accepted", "strength": "strong", "run_id": "pr-review-1"}
    finally:
        conn.close()


# ── Step 6: finalize & stats ──────────────────────────────────────────────────


def test_finalize_scratch_cleanup_idempotency_and_symlink_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    ensure_store_dir()
    scratch_root = get_scratch_root()
    sdir = scratch_root / "run-scratch-1"
    sdir.mkdir(mode=0o700)
    (sdir / "findings.txt").write_text("[]", encoding="utf-8")

    _insert_run(run_id="run-fin-1", scratch_dir=sdir)
    res1 = finalize_run(run_id="run-fin-1")
    assert res1["status"] == "finalized"
    assert not sdir.exists()

    # Idempotent second call
    res2 = finalize_run(run_id="run-fin-1")
    assert res2["status"] == "finalized"

    # Unknown run -> exit 2
    assert main(["finalize", "--run-id", "does-not-exist"]) == 2

    # Symlinked scratch_dir must be refused without deleting target
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "important.txt").write_text("keep", encoding="utf-8")
    sym_scratch = scratch_root / "sym-scratch"
    sym_scratch.symlink_to(victim)
    _insert_run(run_id="run-sym", scratch_dir=sym_scratch)
    with pytest.raises(StoreInsecure):
        finalize_run(run_id="run-sym")
    assert (victim / "important.txt").exists()

    # Concurrently removed scratch_dir succeeds idempotently (does NOT raise StoreInsecure)
    gone_scratch = scratch_root / "gone-scratch"
    gone_scratch.mkdir(mode=0o700)
    _insert_run(run_id="run-gone", scratch_dir=gone_scratch)
    gone_scratch.rmdir()
    res_gone = finalize_run(run_id="run-gone")
    assert res_gone["status"] == "finalized"


def test_stats_warnings_and_graceful_degradation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
) -> None:
    _set_env(monkeypatch, tmp_path, rules_repo_path=rules_repo.path)
    rules_repo.commit_file("rules/r-never-fired.yaml", _rule_yaml("r-never-fired"))
    rules_repo.commit_file("rules/r-overdue.yaml", _rule_yaml("r-overdue", review_by="2026-12-01"))

    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(repo_dir, files={"a.py": "x = 1\n"})
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)

    # 10 runs loading r-never-fired (never firing it); run-0 is >24h open
    for i in range(10):
        started = "2026-12-16T10:00:00Z" if i == 0 else "2026-12-18T11:00:00Z"
        _insert_run(
            run_id=f"r-{i}",
            repo="owner/repo",
            repo_path=repo_dir,
            head_sha=sha,
            started_at=started,
            status="open" if i == 0 else "finalized",
            loaded=[("r-never-fired", "correctness")],
        )

    # Run with an invalid citation within 30d and one >30d
    _insert_run(
        run_id="r-inv-recent",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        started_at="2026-12-15T10:00:00Z",
    )
    record_findings(
        run_id="r-inv-recent",
        findings_file=_write_json(
            tmp_path / "inv_recent.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "r-hallucinated",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "bad cite",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    finalize_run(run_id="r-inv-recent")

    _insert_run(
        run_id="r-inv-old",
        repo="owner/repo",
        repo_path=repo_dir,
        head_sha=sha,
        started_at="2026-10-01T10:00:00Z",
    )
    record_findings(
        run_id="r-inv-old",
        findings_file=_write_json(
            tmp_path / "inv_old.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "r-old-hallucinated",
                    "path": "a.py",
                    "line": 1,
                    "anchor": None,
                    "description": "old bad cite",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
            ],
        ),
    )
    finalize_run(run_id="r-inv-old")

    st = get_stats(now_fn=lambda: now)
    assert [r["run_id"] for r in st["warnings"]["open_runs"]] == ["r-0"]
    assert st["warnings"]["never_fired"] == [{"rule_id": "r-never-fired", "loaded": 10}]
    assert st["warnings"]["overdue_review"] == [{"rule_id": "r-overdue", "review_by": "2026-12-01"}]
    assert st["warnings"]["invalid_citations_30d"] == 1

    # CLI --json and table mode
    assert main(["stats", "--json"]) == 0
    assert main(["stats", "--rule", "r-never-fired"]) == 0

    # Filtered stats --rule batches rule_counters in one query instead of N+1 db.counters() calls
    orig_counters = db.counters
    counter_calls: list[str] = []

    def _counting_counters(conn_arg: sqlite3.Connection, rid: str) -> dict[str, Any]:
        counter_calls.append(rid)
        return orig_counters(conn_arg, rid)

    monkeypatch.setattr(db, "counters", _counting_counters)
    st_filtered = get_stats(rule_id="r-overdue", now_fn=lambda: now)
    assert [r["rule_id"] for r in st_filtered["rules"]] == ["r-overdue"]
    assert st_filtered["warnings"]["never_fired"] == [{"rule_id": "r-never-fired", "loaded": 10}]
    assert counter_calls == ["r-overdue"]
    monkeypatch.setattr(db, "counters", orig_counters)

    # Degrades gracefully when rules repo is missing
    monkeypatch.setenv("REVIEW_RULES_REPO", str(tmp_path / "nonexistent-rules"))
    st_deg = get_stats(now_fn=lambda: now)
    assert st_deg["warnings"]["never_fired"] == []
    assert st_deg["warnings"]["overdue_review"] == []
    assert st_deg["warnings"]["invalid_citations_30d"] == 1


def test_reconcile_batches_committed_file_inspection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    paths_list = ("a.py", "b.py", "c.py", "d.py", "e.py")
    sha1 = _init_git_repo(
        repo_dir,
        files={
            "a.py": "alpha = 1\n",
            "b.py": "beta = 2\n",
            "c.py": "gamma = 3\n",
            "d.py": "delta = 4\n",
            "e.py": "epsilon = 5\n",
        },
    )
    _insert_run(
        run_id="r-batch-1",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=99,
        head_sha=sha1,
        started_at="2026-12-10T10:00:00Z",
    )
    rec1 = record_findings(
        run_id="r-batch-1",
        findings_file=_write_json(
            tmp_path / "batch_f1.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": p,
                    "line": 1,
                    "anchor": None,
                    "description": f"issue in {p}",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
                for p in paths_list
            ],
        ),
    )
    fk_by_path = {p: rec1["findings"][i]["finding_key"] for i, p in enumerate(paths_list)}
    finalize_run(run_id="r-batch-1")

    # Modify a.py, delete b.py, leave c.py unchanged, replace d.py with non-UTF-8 bytes,
    # and modify e.py AFTER d.py to verify --batch stream continuation past UnicodeDecodeError
    (repo_dir / "a.py").write_text("alpha = 999\n", encoding="utf-8")
    (repo_dir / "b.py").unlink()
    (repo_dir / "d.py").write_bytes(b"\xff\xfe\x00invalid-utf8\n")
    (repo_dir / "e.py").write_text("epsilon = 555\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "update five files"],
        check=True,
        capture_output=True,
    )
    sha2 = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    _insert_run(
        run_id="r-batch-2",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=99,
        head_sha=sha2,
        started_at="2026-12-10T11:00:00Z",
    )

    from review_rules import record as record_mod

    ls_calls: list[list[str]] = []
    batch_calls: list[list[str]] = []
    orig_run_safe_git = record_mod.run_safe_git
    orig_run_git_bytes = record_mod.run_git_bytes

    def _spy_safe_git(
        rp: Path | str,
        args: Sequence[str],
        *,
        timeout: float = 10.0,
        env_overrides: Any = None,
    ) -> Any:
        ls_calls.append(list(args))
        return orig_run_safe_git(rp, args, timeout=timeout, env_overrides=env_overrides)

    def _spy_git_bytes(rp: Path | os.PathLike[str], args: Sequence[str], **kwargs: Any) -> Any:
        batch_calls.append(list(args))
        return orig_run_git_bytes(rp, args, **kwargs)

    monkeypatch.setattr(record_mod, "run_safe_git", _spy_safe_git)
    monkeypatch.setattr(record_mod, "run_git_bytes", _spy_git_bytes)

    res = reconcile_run(run_id="r-batch-2")
    assert res == {"reconciled": 3}
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT finding_key FROM outcomes WHERE run_id = 'r-batch-2' AND source = 'anchor-diff'"
        ).fetchall()
        assert {str(r["finding_key"]) for r in rows} == {
            fk_by_path["a.py"],
            fk_by_path["b.py"],
            fk_by_path["e.py"],
        }
    finally:
        conn.close()
    # 5 unique paths inspected in 1 ls-tree + 1 cat-file --batch (not 2*5 = 10 spawns)
    assert [c[0] for c in ls_calls] == ["rev-parse", "ls-tree"]
    assert [c[0] for c in batch_calls] == ["cat-file"]


def test_reconcile_git_failure_and_truncation_never_false_reconcile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha1 = _init_git_repo(repo_dir, files={"a.py": "alpha = 1\n", "b.py": "beta = 2\n"})
    _insert_run(
        run_id="r-err-1",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=101,
        head_sha=sha1,
        started_at="2026-12-10T10:00:00Z",
    )
    record_findings(
        run_id="r-err-1",
        findings_file=_write_json(
            tmp_path / "err_f1.json",
            [
                {
                    "reviewer": "Correctness",
                    "category": "correctness",
                    "rule": "none",
                    "path": p,
                    "line": 1,
                    "anchor": None,
                    "description": f"issue in {p}",
                    "verdict": "verified",
                    "classification": "needs-fix",
                }
                for p in ("a.py", "b.py")
            ],
        ),
    )
    finalize_run(run_id="r-err-1")

    (repo_dir / "a.py").write_text("alpha = 999\n", encoding="utf-8")
    (repo_dir / "b.py").unlink()
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "modify and delete"],
        check=True,
        capture_output=True,
    )
    sha2 = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    _insert_run(
        run_id="r-err-2",
        repo="owner/repo",
        repo_path=repo_dir,
        pr=101,
        head_sha=sha2,
        started_at="2026-12-10T11:00:00Z",
    )

    from review_rules import record as record_mod

    orig_safe_git = record_mod.run_safe_git
    orig_git_bytes = record_mod.run_git_bytes

    def _ls_nonzero(
        rp: Path | str,
        args: Sequence[str],
        *,
        timeout: float = 10.0,
        env_overrides: Any = None,
    ) -> Any:
        if args and args[0] == "ls-tree":
            return subprocess.CompletedProcess(list(args), 128, "", "fatal: boom")
        return orig_safe_git(rp, args, timeout=timeout, env_overrides=env_overrides)

    def _ls_timeout(
        rp: Path | str,
        args: Sequence[str],
        *,
        timeout: float = 10.0,
        env_overrides: Any = None,
    ) -> Any:
        if args and args[0] == "ls-tree":
            raise subprocess.TimeoutExpired(list(args), timeout)
        return orig_safe_git(rp, args, timeout=timeout, env_overrides=env_overrides)

    for fake_ls in (_ls_nonzero, _ls_timeout):
        monkeypatch.setattr(record_mod, "run_safe_git", fake_ls)
        assert reconcile_run(run_id="r-err-2") == {"reconciled": 0}
    monkeypatch.setattr(record_mod, "run_safe_git", orig_safe_git)

    # Now let ls-tree succeed (finds a.py as blob, b.py missing) and fail cat-file --batch;
    # b.py is legitimately missing from ls-tree, while a.py must be 'unavailable' (not reconciled)
    a_oid = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", f"{sha2}:a.py"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    def _batch_nonzero(_rp: Path | os.PathLike[str], args: Sequence[str], **_kwargs: Any) -> Any:
        return subprocess.CompletedProcess(list(args), 1, b"", b"fatal: cat-file error")

    def _batch_timeout(_rp: Path | os.PathLike[str], args: Sequence[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(list(args), 10.0)

    def _batch_truncated(_rp: Path | os.PathLike[str], args: Sequence[str], **_kwargs: Any) -> Any:
        return subprocess.CompletedProcess(list(args), 0, b"deadbeef blob 9999\nshort", b"")

    def _batch_oid_missing(
        _rp: Path | os.PathLike[str], args: Sequence[str], **_kwargs: Any
    ) -> Any:
        return subprocess.CompletedProcess(list(args), 0, f"{a_oid} missing\n".encode("ascii"), b"")

    for fake_batch in (_batch_nonzero, _batch_timeout, _batch_truncated, _batch_oid_missing):
        monkeypatch.setattr(record_mod, "run_git_bytes", fake_batch)
        res = record_mod._inspect_committed_files(repo_dir, sha2, ["a.py", "b.py"])
        assert res["a.py"] == ("unavailable", None)
        assert res["b.py"] == ("missing", None)
    monkeypatch.setattr(record_mod, "run_git_bytes", orig_git_bytes)

    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 0
    finally:
        conn.close()


def test_inspect_committed_files_literal_pathspec_and_directory_with_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_env(monkeypatch, tmp_path)
    repo_dir = tmp_path / "repo"
    sha = _init_git_repo(
        repo_dir,
        files={
            "pkg/mod.py": "x = 1\n",
            "README.md": "# hi\n",
        },
    )
    from review_rules import record as record_mod

    # Pathspec magic ':(glob)*.md' must not poison sibling 'README.md', and
    # directory 'pkg' batched alongside child 'pkg/mod.py' must be 'unavailable', not 'missing'
    res = record_mod._inspect_committed_files(
        repo_dir,
        sha,
        [":(glob)*.md", ":(top)README.md", "README.md", "pkg", "pkg/mod.py"],
    )
    assert res[":(glob)*.md"] == ("missing", None)
    assert res[":(top)README.md"] == ("missing", None)
    assert res["README.md"] == ("ok", "# hi\n")
    assert res["pkg"] == ("unavailable", None)
    assert res["pkg/mod.py"] == ("ok", "x = 1\n")
