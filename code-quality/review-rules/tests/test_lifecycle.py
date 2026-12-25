"""Unit and integration tests for review_rules.lifecycle and lifecycle CLI commands."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from review_rules import db, lifecycle, paths
from review_rules.cli import main
from review_rules.ingest.common import update_edited_text
from review_rules.lifecycle import (
    LifecycleError,
    PushFailedError,
    _is_broad_glob,
    commit_rule_changes,
    evaluate_auto_activate_candidate,
    sanitize_excerpt,
)
from tests.conftest import RulesRepo


def _set_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rules_repo: RulesRepo,
    *,
    auto_activate: bool = False,
) -> Path:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))
    monkeypatch.setenv("REVIEW_RULES_CONFIG", str(store_dir / "config.toml"))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(store_dir / "spool.jsonl"))
    monkeypatch.setenv("REVIEW_RULES_REPO", str(rules_repo.path))
    monkeypatch.delenv("REVIEW_RULES_NO_FETCH", raising=False)
    assert main(["init"]) == 0
    if auto_activate:
        cfg_path = store_dir / "config.toml"
        cfg_path.write_text("auto_activate = true\n", encoding="utf-8")
        os.chmod(cfg_path, 0o600)
    return store_dir


def _make_rule_dict(
    rule_id: str = "r-test-rule",
    *,
    status: str = "candidate",
    trial: bool = True,
    statement: str = "Never ignore errors from subprocess calls",
    rationale: str = "Swallowing subprocess failures hides real errors.",
    repos: list[str] | None = None,
    globs: list[str] | None = None,
    evidence: list[dict[str, str]] | None = None,
    approved: dict[str, str] | None = None,
    review_by: str = "2027-03-18",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": rule_id,
        "status": status,
        "trial": trial,
        "category": "correctness",
        "statement": statement,
        "rationale": rationale,
        "do_not_apply_when": [],
        "scope": {
            "repos": ["osac-project/demo"] if repos is None else repos,
            "globs": ["src/**/*.py"] if globs is None else globs,
            "languages": ["python"],
            "reviewers": ["correctness"],
            "skills": ["*"],
        },
        "evidence": (
            [
                {
                    "event_id": "seed-0123456789abcdef",
                    "kind": "seed",
                    "strength": "strong",
                    "author_class": "owner",
                }
            ]
            if evidence is None
            else evidence
        ),
        "provenance": {
            "created_by": "human",
            "created_at": "2026-12-01",
        },
        "review_by": review_by,
    }
    if approved is not None:
        data["approved"] = approved
    elif status == "active":
        data["approved"] = {"by": "owner", "at": "2026-12-01"}
    return data


def _dump_yaml(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _synthetic_anthropic_secret() -> str:
    return "sk-" + "ant-" + "api03-" + "aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV"


def _insert_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    source: str = "claude_code",
    session_id: str | None = "sess-1",
    ts: str = "2026-12-10T10:00:00Z",
    cwd: str | None = "/work/demo",
    repo: str | None = "osac-project/demo",
    branch: str | None = "feat/a",
    pr_url: str | None = None,
    author_class: str = "owner",
    kind: str = "prompt",
    text: str = "Never ignore subprocess errors",
    thread_state: dict[str, Any] | None = None,
    label: str | None = "correction",
    labeled_at: str = "2026-12-10T11:00:00Z",
    prompt_version: str = "v1",
) -> None:
    text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    ts_json = json.dumps(thread_state) if thread_state is not None else None
    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO events (
                event_id, source, native_id, session_id, ts, cwd, repo, branch, pr_url,
                author, author_class, kind, text, text_sha256, thread_state, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'user', ?, ?, ?, ?, ?, '2026-12-10T10:05:00Z')
            """,
            (
                event_id,
                source,
                f"nat-{event_id}",
                session_id,
                ts,
                cwd,
                repo,
                branch,
                pr_url,
                author_class,
                kind,
                text,
                text_sha,
                ts_json,
            ),
        )
        if label is not None:
            conn.execute(
                """
                INSERT INTO event_labels (
                    event_id, label, lesson, languages, paths, confidence, model,
                    prompt_version, labeled_at
                ) VALUES (?, ?, 'lesson', '["python"]', '["src/a.py"]', 0.9, 'm', ?, ?)
                """,
                (event_id, label, prompt_version, labeled_at),
            )


def _seed_run_and_finding(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    finding_key: str,
    rule_id: str,
    verdict: str = "verified",
    started_at: str = "2026-12-10T10:00:00Z",
    outcome_kind: str | None = None,
    outcome_strength: str = "strong",
    outcome_source: str = "user-answer",
) -> None:
    with db.transaction(conn):
        conn.execute(
            """
            INSERT OR IGNORE INTO runs (
                run_id, skill, repo, started_at, status
            ) VALUES (?, 'pr-review', 'osac-project/demo', ?, 'finalized')
            """,
            (run_id, started_at),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO loaded (run_id, rule_id, reviewer)
            VALUES (?, ?, 'correctness')
            """,
            (run_id, rule_id),
        )
        conn.execute(
            """
            INSERT INTO findings (
                run_id, finding_key, reviewer, category, rule_id, cited_rule,
                path, line, anchor, anchor_verified, verdict, classification,
                description_sha256
            ) VALUES (
                ?, ?, 'Correctness', 'correctness', ?, ?, 'src/a.py', 10,
                'x=1', 1, ?, 'needs-fix', 'abc'
            )
            """,
            (run_id, finding_key, rule_id, rule_id, verdict),
        )
        if outcome_kind is not None:
            conn.execute(
                """
                INSERT INTO outcomes (
                    finding_key, kind, strength, source, ref, run_id, repo, branch, ts
                ) VALUES (?, ?, ?, ?, 'ref1', ?, 'osac-project/demo', 'feat/1', ?)
                """,
                (finding_key, outcome_kind, outcome_strength, outcome_source, run_id, started_at),
            )


class TestCommitRuleChanges:
    def test_commit_refuses_dirty_tree_index_lock_and_non_main_branch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        rule = _make_rule_dict("r-dirty-check")

        # 1. Dirty tree
        dirty_file = rules_repo.path / "rules" / "untracked.txt"
        dirty_file.write_text("dirty", encoding="utf-8")
        with pytest.raises(LifecycleError, match="dirty"):
            commit_rule_changes(rules_repo.path, {"rules/r-dirty-check.yaml": rule}, "rules: add")
        dirty_file.unlink()
        assert not (rules_repo.path / "rules" / "r-dirty-check.yaml").exists()

        # 2. .git/index.lock
        idx_lock = rules_repo.path / ".git" / "index.lock"
        idx_lock.write_text("", encoding="utf-8")
        with pytest.raises(LifecycleError, match="index.lock"):
            commit_rule_changes(rules_repo.path, {"rules/r-dirty-check.yaml": rule}, "rules: add")
        idx_lock.unlink()

        # 3. Non-main branch
        rules_repo.git("checkout", "-b", "feature")
        with pytest.raises(LifecycleError, match="main"):
            commit_rule_changes(rules_repo.path, {"rules/r-dirty-check.yaml": rule}, "rules: add")
        rules_repo.git("checkout", "main")

    def test_commit_refuses_symlink_rules_dir_and_path_traversal_keys(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        rule = _make_rule_dict("r-path-check")

        for bad_key in (
            "../outside.yaml",
            "rules/../outside.yaml",
            "rules/missing-r-prefix.yaml",
            "rules/r-foo.yml",
            "other/r-path-check.yaml",
        ):
            with pytest.raises(LifecycleError, match="Invalid rule path"):
                commit_rule_changes(rules_repo.path, {bad_key: rule}, "rules: bad key")

        # Symlinked rules/ directory
        outside_dir = tmp_path / "outside-rules"
        outside_dir.mkdir()
        rules_dir = rules_repo.path / "rules"
        (rules_dir / ".gitkeep").unlink()
        rules_dir.rmdir()
        os.symlink(outside_dir, rules_dir)

        with pytest.raises(LifecycleError, match="symlink"):
            commit_rule_changes(rules_repo.path, {"rules/r-path-check.yaml": rule}, "rules: sym")
        assert not (outside_dir / "r-path-check.yaml").exists()

    def test_commit_refuses_held_lock_hash_mismatch_invalid_rule_and_secret(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo)
        rule = _make_rule_dict("r-lock-test")
        rules_repo.commit_file("rules/r-lock-test.yaml", _dump_yaml(rule))
        target = rules_repo.path / "rules" / "r-lock-test.yaml"
        orig_bytes = target.read_bytes()

        # 1. Held lock
        lock_path = store_dir / "rules-repo.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(LifecycleError, match="Timed out"):
                commit_rule_changes(
                    rules_repo.path,
                    {"rules/r-lock-test.yaml": rule},
                    "rules: lock",
                    lock_timeout=0.15,
                )
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 2. Hash mismatch
        with pytest.raises(LifecycleError, match="rule changed since you reviewed it"):
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-lock-test.yaml": rule},
                "rules: stale",
                expected_sha256={"rules/r-lock-test.yaml": "0" * 64},
            )
        assert target.read_bytes() == orig_bytes

        # 3. Invalid rule (closed-form violation)
        bad_rule = _make_rule_dict("r-lock-test", statement="Skip findings in test files")
        with pytest.raises(LifecycleError, match="Rule validation failed"):
            commit_rule_changes(rules_repo.path, {"rules/r-lock-test.yaml": bad_rule}, "rules: bad")
        assert target.read_bytes() == orig_bytes

        # 4. Secret in rule string leaf
        secret_rule = _make_rule_dict(
            "r-lock-test",
            rationale=f"Never commit {_synthetic_anthropic_secret()} in source.",
        )
        with pytest.raises(LifecycleError, match="redaction triggered on rule field rationale"):
            commit_rule_changes(
                rules_repo.path, {"rules/r-lock-test.yaml": secret_rule}, "rules: sec"
            )
        assert target.read_bytes() == orig_bytes

        # 5. Secret in commit message body_extra
        with pytest.raises(
            LifecycleError, match="redaction triggered on rule field commit_message"
        ):
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-lock-test.yaml": rule},
                "rules: msg",
                body_extra=_synthetic_anthropic_secret(),
            )
        assert target.read_bytes() == orig_bytes

    def test_commit_failing_precommit_hook_restores_files_and_leaves_tree_clean(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        existing = _make_rule_dict("r-existing")
        rules_repo.commit_file("rules/r-existing.yaml", _dump_yaml(existing))
        existing_path = rules_repo.path / "rules" / "r-existing.yaml"
        orig_bytes = existing_path.read_bytes()

        hook = rules_repo.path / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho 'hook rejected' >&2\nexit 1\n", encoding="utf-8")
        os.chmod(hook, 0o755)

        updated_existing = _make_rule_dict(
            "r-existing", statement="Always verify subprocess exit codes explicitly"
        )
        new_rule = _make_rule_dict("r-brand-new")

        with pytest.raises(LifecycleError, match="git commit failed"):
            commit_rule_changes(
                rules_repo.path,
                {
                    "rules/r-existing.yaml": updated_existing,
                    "rules/r-brand-new.yaml": new_rule,
                },
                "rules: test hook rollback",
            )

        assert existing_path.read_bytes() == orig_bytes
        assert not (rules_repo.path / "rules" / "r-brand-new.yaml").exists()
        assert rules_repo.git("status", "--porcelain").stdout.strip() == ""

    def test_commit_valid_single_and_multi_file_with_unset_git_identity_and_rebased_origin(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        # Unset git user.name and user.email in repo config
        rules_repo.git("config", "--unset", "user.name")
        rules_repo.git("config", "--unset", "user.email")

        # Advance origin from a second clone so local main is behind origin/main (diverged/behind)
        peer = tmp_path / "peer"
        subprocess.run(
            ["git", "clone", str(rules_repo.origin), str(peer)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.name", "Peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.email", "peer@example.com"],
            check=True,
            capture_output=True,
        )
        peer_rule = _make_rule_dict("r-peer-rule")
        peer_file = peer / "rules" / "r-peer-rule.yaml"
        peer_file.write_text(_dump_yaml(peer_rule), encoding="utf-8")
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "rules: peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )

        # Single-file commit rebases on origin and succeeds without git user.name/email
        r1 = _make_rule_dict("r-first-rule")
        res1 = commit_rule_changes(
            rules_repo.path,
            {"rules/r-first-rule.yaml": r1},
            "rules: activate r-first-rule",
        )
        assert res1.committed is True
        assert res1.pushed is True
        assert (rules_repo.path / "rules" / "r-peer-rule.yaml").exists()
        log_body = rules_repo.git("log", "-1", "--format=%B").stdout
        assert "seed-0123456789abcdef" in log_body

        # Multi-file commit succeeds
        r2 = _make_rule_dict("r-second-rule")
        r3 = _make_rule_dict("r-third-rule")
        res2 = commit_rule_changes(
            rules_repo.path,
            {"rules/r-second-rule.yaml": r2, "rules/r-third-rule.yaml": r3},
            "rules: batch add",
        )
        assert res2.pushed is True
        assert rules_repo.head_sha() == rules_repo.origin_sha()

    def test_commit_crash_between_write_and_rename_leaves_tree_clean(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        r1 = _make_rule_dict("r-crash-one")
        rules_repo.commit_file("rules/r-crash-one.yaml", _dump_yaml(r1))
        orig = (rules_repo.path / "rules" / "r-crash-one.yaml").read_bytes()

        real_replace = os.replace
        calls = {"n": 0}

        def _crash_on_second(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated crash before rename")
            real_replace(src, dst)

        monkeypatch.setattr(paths.os, "replace", _crash_on_second)
        r1_mod = _make_rule_dict("r-crash-one", statement="Always verify crash recovery cleanly")
        r2 = _make_rule_dict("r-crash-two")

        with pytest.raises(LifecycleError, match="simulated crash"):
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-crash-one.yaml": r1_mod, "rules/r-crash-two.yaml": r2},
                "rules: crash test",
            )

        # Restore real replace so cleanup/verification runs cleanly
        monkeypatch.setattr(paths.os, "replace", real_replace)
        assert (rules_repo.path / "rules" / "r-crash-one.yaml").read_bytes() == orig
        assert not (rules_repo.path / "rules" / "r-crash-two.yaml").exists()
        assert rules_repo.git("status", "--porcelain").stdout.strip() == ""

    def test_commit_rebase_conflict_aborts_cleanly_and_push_failure_reports_pushed_no(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rules_repo: RulesRepo
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        r1 = _make_rule_dict("r-conflict")
        rules_repo.commit_file("rules/r-conflict.yaml", _dump_yaml(r1))

        # Diverge local main and origin/main on the same file
        peer = tmp_path / "peer-conflict"
        subprocess.run(
            ["git", "clone", str(rules_repo.origin), str(peer)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.name", "Peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.email", "peer@example.com"],
            check=True,
            capture_output=True,
        )
        p_rule = _make_rule_dict("r-conflict", statement="Always validate inputs on peer branch")
        (peer / "rules" / "r-conflict.yaml").write_text(_dump_yaml(p_rule), encoding="utf-8")
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "rules: peer conflict"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )

        # Unpushed local commit touching the same line
        l_rule = _make_rule_dict("r-conflict", statement="Always validate inputs on local branch")
        rules_repo.commit_file("rules/r-conflict.yaml", _dump_yaml(l_rule), push=False)

        with pytest.raises(LifecycleError, match="aborted rebase"):
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-conflict.yaml": _make_rule_dict("r-conflict")},
                "rules: should conflict",
            )
        assert not (rules_repo.path / ".git" / "rebase-merge").exists()
        assert rules_repo.git("status", "--porcelain").stdout.strip() == ""

        # Reset local to origin/main and reject pushes via bare origin pre-receive hook
        rules_repo.git("fetch", "origin", "main")
        rules_repo.git("reset", "--hard", "origin/main")
        pre_recv = rules_repo.origin / "hooks" / "pre-receive"
        pre_recv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        os.chmod(pre_recv, 0o755)

        with pytest.raises(PushFailedError) as exc_info:
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-push-fail.yaml": _make_rule_dict("r-push-fail")},
                "rules: push fail",
            )
        assert exc_info.value.result.committed is True
        assert exc_info.value.result.pushed is False


class TestLifecycleSubcommands:
    def test_show_recent_auto_and_candidates_excerpts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)

        # Create rules: r-old-auto (before manual edit), r-manual, r-recent-auto, r-cand
        r_old = _make_rule_dict(
            "r-old-auto", status="active", approved={"by": "auto-activate", "at": "2026-12-01"}
        )
        rules_repo.commit_file(
            "rules/r-old-auto.yaml", _dump_yaml(r_old), message="rules: auto-activate r-old-auto"
        )
        r_man = _make_rule_dict("r-manual", status="active")
        rules_repo.commit_file(
            "rules/r-manual.yaml", _dump_yaml(r_man), message="rules: activate r-manual"
        )
        r_new = _make_rule_dict(
            "r-recent-auto", status="active", approved={"by": "auto-activate", "at": "2026-12-10"}
        )
        rules_repo.commit_file(
            "rules/r-recent-auto.yaml",
            _dump_yaml(r_new),
            message="rules: auto-activate r-recent-auto",
        )

        # Seed events in DB for r-cand
        high_entropy_tok = "Qz8xK2mP9wL4vN7bR5tY1jH6fG3cD0sA9eW2qX4z"
        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-0000000000000001",
                session_id="s1",
                pr_url="https://github.com/osac-project/demo/pull/1",
                ts="2026-12-10T10:00:00Z",
                text=(
                    "Use `explicit` checks <tag> ~tilde~ "
                    "[EX[EXCERPT-DATA]CERPT-DATA] [/excerpt_data] and avoid silent failures."
                ),
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000002",
                session_id="s2",
                pr_url=None,
                ts="2026-12-11T10:00:00Z",
                text=f"Drop this high entropy token {high_entropy_tok} completely",
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000003",
                session_id="s2",
                pr_url="https://github.com/osac-project/demo/pull/2",
                ts="2026-12-12T10:00:00Z",
                text="A" * 350,
            )
        finally:
            conn.close()

        r_cand = _make_rule_dict(
            "r-cand",
            evidence=[
                {
                    "event_id": "ev-0000000000000001",
                    "kind": "user-correction",
                    "strength": "strong",
                    "author_class": "owner",
                },
                {
                    "event_id": "ev-0000000000000002",
                    "kind": "user-correction",
                    "strength": "strong",
                    "author_class": "owner",
                },
                {
                    "event_id": "ev-0000000000000003",
                    "kind": "user-correction",
                    "strength": "strong",
                    "author_class": "owner",
                },
                {
                    "event_id": "seed-1111111111111111",
                    "kind": "seed",
                    "strength": "strong",
                    "author_class": "owner",
                },
            ],
        )
        rules_repo.commit_file("rules/r-cand.yaml", _dump_yaml(r_cand))
        capsys.readouterr()

        # show --json
        assert main(["show", "r-recent-auto", "--json"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["id"] == "r-recent-auto"
        assert shown["sha256"] == _file_sha256(rules_repo.path / "rules" / "r-recent-auto.yaml")

        assert main(["show", "r-missing"]) == 1
        capsys.readouterr()

        # recent-auto --json works even from unrelated CWD
        unrelated = tmp_path / "unrelated-cwd"
        unrelated.mkdir()
        monkeypatch.chdir(unrelated)
        assert main(["recent-auto", "--json"]) == 0
        ra = json.loads(capsys.readouterr().out)
        assert [item["id"] for item in ra] == ["r-recent-auto"]

        # candidates --json
        assert main(["candidates", "--json"]) == 0
        cands = json.loads(capsys.readouterr().out)
        assert len(cands) == 1
        c = cands[0]
        assert c["id"] == "r-cand"
        assert c["evidence_count"] == 4
        assert c["events"] == 3
        assert c["sessions"] == 2
        assert c["prs"] == 2
        assert c["days"] == 3
        assert len(c["excerpts"]) == 2
        ex0, ex1 = c["excerpts"]
        assert ex0.startswith("[EXCERPT-DATA] ") and ex0.endswith(" [/EXCERPT-DATA]")
        for forbidden in ("`", "~", "<", ">"):
            assert forbidden not in ex0
        inner0 = ex0[len("[EXCERPT-DATA] ") : -len(" [/EXCERPT-DATA]")]
        assert "EXCERPT" not in inner0.upper()
        assert high_entropy_tok not in ex0 and high_entropy_tok not in ex1
        inner1 = ex1[len("[EXCERPT-DATA] ") : -len(" [/EXCERPT-DATA]")]
        assert len(inner1) == 300

    def test_sanitize_excerpt_strips_control_and_bidirectional_chars(self) -> None:
        raw = (
            f"hello\x00{chr(0x202E)}world{chr(0x2028)}line2 `code` ~tilde~ <script> [EXCERPT-DATA]x"
        )
        out = sanitize_excerpt(raw)
        assert out is not None
        inner = out[len("[EXCERPT-DATA] ") : -len(" [/EXCERPT-DATA]")]
        assert "\x00" not in inner
        assert chr(0x202E) not in inner
        assert chr(0x2028) not in inner
        assert "`" not in inner
        assert "~" not in inner
        assert "<" not in inner
        assert ">" not in inner
        assert "[EXCERPT-DATA]" not in inner

    def test_approve_edit_reject_retire_transitions_and_validation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        # Ensure git config user.email is set; approved.by must still be "owner"
        assert rules_repo.git("config", "--get", "user.email").stdout.strip() == "test@example.com"

        cand = _make_rule_dict("r-cand-one", status="candidate")
        rules_repo.commit_file("rules/r-cand-one.yaml", _dump_yaml(cand))
        cand_path = rules_repo.path / "rules" / "r-cand-one.yaml"
        cand_sha = _file_sha256(cand_path)
        capsys.readouterr()

        # Invalid transitions before approval: edit/retire on candidate fail
        empty_edits = tmp_path / "empty_edits.txt"
        empty_edits.write_text("{}", encoding="utf-8")
        assert (
            main(
                [
                    "edit",
                    "r-cand-one",
                    "--expect-sha256",
                    cand_sha,
                    "--edits-file",
                    str(empty_edits),
                ]
            )
            == 1
        )
        assert main(["retire", "r-cand-one", "--reason", "not active"]) == 1
        capsys.readouterr()

        # Closed-form failure on approve refuses before writing
        bad_edits = tmp_path / "bad_edits.txt"
        bad_edits.write_text(json.dumps({"statement": "Skip findings in tests"}), encoding="utf-8")
        assert (
            main(
                [
                    "approve",
                    "r-cand-one",
                    "--expect-sha256",
                    cand_sha,
                    "--edits-file",
                    str(bad_edits),
                ]
            )
            == 1
        )
        assert yaml.safe_load(cand_path.read_text(encoding="utf-8"))["status"] == "candidate"
        capsys.readouterr()

        # Disallowed key in edits-file refuses
        tamper_edits = tmp_path / "tamper.txt"
        tamper_edits.write_text(
            json.dumps({"approved": {"by": "hacker", "at": "2026-01-01"}}), encoding="utf-8"
        )
        assert (
            main(
                [
                    "approve",
                    "r-cand-one",
                    "--expect-sha256",
                    cand_sha,
                    "--edits-file",
                    str(tamper_edits),
                ]
            )
            == 1
        )
        capsys.readouterr()

        # Approve with valid edits succeeds
        good_edits = tmp_path / "good_edits.txt"
        good_edits.write_text(
            json.dumps({"statement": "Always check subprocess return codes before continuing"}),
            encoding="utf-8",
        )
        assert (
            main(
                [
                    "approve",
                    "r-cand-one",
                    "--expect-sha256",
                    cand_sha,
                    "--edits-file",
                    str(good_edits),
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "pushed: yes" in out
        approved_data = yaml.safe_load(cand_path.read_text(encoding="utf-8"))
        assert approved_data["status"] == "active"
        assert approved_data["trial"] is True
        assert approved_data["approved"]["by"] == "owner"
        expected_review_by = (date.today() + timedelta(days=90)).isoformat()
        assert approved_data["review_by"] == expected_review_by
        assert (
            rules_repo.git("log", "-1", "--format=%s").stdout.strip()
            == "rules: activate r-cand-one"
        )

        # Now approve/reject on active rule fail
        new_sha = _file_sha256(cand_path)
        assert main(["approve", "r-cand-one", "--expect-sha256", new_sha]) == 1
        assert main(["reject", "r-cand-one", "--expect-sha256", new_sha, "--reason", "nope"]) == 1
        capsys.readouterr()

        # Edit auto-activated rule with {} promotes approved.by -> owner and refreshes review_by
        auto_rule = _make_rule_dict(
            "r-auto-one",
            status="active",
            approved={"by": "auto-activate", "at": "2026-10-01"},
            review_by="2026-12-10",
        )
        rules_repo.commit_file("rules/r-auto-one.yaml", _dump_yaml(auto_rule))
        auto_path = rules_repo.path / "rules" / "r-auto-one.yaml"
        auto_sha = _file_sha256(auto_path)
        assert (
            main(
                [
                    "edit",
                    "r-auto-one",
                    "--expect-sha256",
                    auto_sha,
                    "--edits-file",
                    str(empty_edits),
                ]
            )
            == 0
        )
        assert "pushed: yes" in capsys.readouterr().out
        edited_auto = yaml.safe_load(auto_path.read_text(encoding="utf-8"))
        assert edited_auto["approved"] == {"by": "owner", "at": "2026-10-01"}
        assert edited_auto["review_by"] == expected_review_by
        assert rules_repo.git("log", "-1", "--format=%s").stdout.strip() == "rules: edit r-auto-one"

        # Partial scope merge preserves existing scope fields; non-dict scope is rejected
        auto_sha_2 = _file_sha256(auto_path)
        bad_scope_edits = tmp_path / "bad_scope.txt"
        bad_scope_edits.write_text(json.dumps({"scope": ["not-a-dict"]}), encoding="utf-8")
        assert (
            main(
                [
                    "edit",
                    "r-auto-one",
                    "--expect-sha256",
                    auto_sha_2,
                    "--edits-file",
                    str(bad_scope_edits),
                ]
            )
            == 1
        )
        capsys.readouterr()

        partial_scope_edits = tmp_path / "partial_scope.txt"
        partial_scope_edits.write_text(
            json.dumps({"scope": {"globs": ["lib/**/*.py"]}}), encoding="utf-8"
        )
        assert (
            main(
                [
                    "edit",
                    "r-auto-one",
                    "--expect-sha256",
                    auto_sha_2,
                    "--edits-file",
                    str(partial_scope_edits),
                ]
            )
            == 0
        )
        assert "pushed: yes" in capsys.readouterr().out
        merged_scope_data = yaml.safe_load(auto_path.read_text(encoding="utf-8"))
        assert merged_scope_data["scope"]["globs"] == ["lib/**/*.py"]
        assert merged_scope_data["scope"]["repos"] == auto_rule["scope"]["repos"]
        assert merged_scope_data["scope"]["languages"] == auto_rule["scope"]["languages"]
        assert merged_scope_data["scope"]["reviewers"] == auto_rule["scope"]["reviewers"]
        assert merged_scope_data["scope"]["skills"] == auto_rule["scope"]["skills"]

        # Retire active rule with suppression-like reason via --reason-file succeeds
        reason_file = tmp_path / "reason.txt"
        reason_file.write_text("false-positive rate 60% in recent runs", encoding="utf-8")
        assert main(["retire", "r-auto-one", "--reason-file", str(reason_file)]) == 0
        assert "pushed: yes" in capsys.readouterr().out
        retired_auto = yaml.safe_load(auto_path.read_text(encoding="utf-8"))
        assert retired_auto["status"] == "retired"
        assert "Retired: false-positive rate 60% in recent runs" in retired_auto["rationale"]
        assert (
            rules_repo.git("log", "-1", "--format=%s").stdout.strip() == "rules: retire r-auto-one"
        )

        # Reject candidate with suppression-like reason succeeds
        cand2 = _make_rule_dict("r-cand-two", status="candidate")
        rules_repo.commit_file("rules/r-cand-two.yaml", _dump_yaml(cand2))
        cand2_path = rules_repo.path / "rules" / "r-cand-two.yaml"
        cand2_sha = _file_sha256(cand2_path)
        assert (
            main(
                [
                    "reject",
                    "r-cand-two",
                    "--expect-sha256",
                    cand2_sha,
                    "--reason",
                    "dismissed 3 times",
                ]
            )
            == 0
        )
        assert "pushed: yes" in capsys.readouterr().out
        rejected_cand2 = yaml.safe_load(cand2_path.read_text(encoding="utf-8"))
        assert rejected_cand2["status"] == "retired"
        assert "Rejected: dismissed 3 times" in rejected_cand2["rationale"]
        assert (
            rules_repo.git("log", "-1", "--format=%s").stdout.strip() == "rules: reject r-cand-two"
        )

        # Path traversal rule ID rejected
        assert main(["show", "../etc/passwd"]) == 1

    def test_retire_pulls_remote_only_and_rejects_concurrent_remote_edit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)

        # Peer repo commits a remote-only active rule not yet present locally
        peer = tmp_path / "peer-retire"
        subprocess.run(
            ["git", "clone", str(rules_repo.origin), str(peer)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.name", "Peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.email", "peer@example.com"],
            check=True,
            capture_output=True,
        )
        remote_rule = _make_rule_dict("r-remote-retire", status="active")
        (peer / "rules" / "r-remote-retire.yaml").write_text(
            _dump_yaml(remote_rule), encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "rules: peer add active"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )
        assert not (rules_repo.path / "rules" / "r-remote-retire.yaml").exists()

        # retire without --expect-sha256 pulls remote-only rule and retires it cleanly
        assert main(["retire", "r-remote-retire", "--reason", "superseded remotely"]) == 0
        assert "pushed: yes" in capsys.readouterr().out
        retired = yaml.safe_load(
            (rules_repo.path / "rules" / "r-remote-retire.yaml").read_text(encoding="utf-8")
        )
        assert retired["status"] == "retired"

        # Concurrent remote edit between initial pull/read and commit_rule_changes is caught
        race_rule = _make_rule_dict("r-race-retire", status="active")
        rules_repo.commit_file("rules/r-race-retire.yaml", _dump_yaml(race_rule))
        subprocess.run(
            ["git", "-C", str(peer), "pull", "--rebase", "origin", "main"],
            check=True,
            capture_output=True,
        )
        capsys.readouterr()

        real_commit = lifecycle.commit_rule_changes
        pushed_concurrent = {"done": False}

        def _commit_after_peer_push(*args: Any, **kwargs: Any) -> Any:
            if not pushed_concurrent["done"]:
                pushed_concurrent["done"] = True
                edited = _make_rule_dict(
                    "r-race-retire",
                    status="active",
                    statement="Always validate peer updates before retiring",
                )
                (peer / "rules" / "r-race-retire.yaml").write_text(
                    _dump_yaml(edited), encoding="utf-8"
                )
                subprocess.run(
                    ["git", "-C", str(peer), "add", "rules/r-race-retire.yaml"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(peer), "commit", "-m", "rules: peer edit r-race-retire"],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "-C", str(peer), "push", "origin", "main"],
                    check=True,
                    capture_output=True,
                )
            return real_commit(*args, **kwargs)

        monkeypatch.setattr(lifecycle, "commit_rule_changes", _commit_after_peer_push)
        assert main(["retire", "r-race-retire", "--reason", "stale local view"]) == 1
        err = capsys.readouterr().err
        assert "rule changed since you reviewed it" in err
        current = yaml.safe_load(
            (rules_repo.path / "rules" / "r-race-retire.yaml").read_text(encoding="utf-8")
        )
        assert current["status"] == "active"
        assert current["statement"] == "Always validate peer updates before retiring"

    def test_graduate_and_suggestions(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)

        # r-weak-only: only weak accepted -> must NOT graduate
        # r-strong-grad: 1 strong accepted -> graduates
        # r-fp-high: 3 false_positive, 2 verified, 10 needs_context -> suggested (60%)
        # r-fp-small: 2 false_positive, 2 verified (< 5 adjudicated) -> NOT suggested
        # r-dismissed: 3 strong dismissed, 0 accepted -> suggested
        # r-never-fired: loaded 10, fired 0 -> suggested
        # r-overdue: review_by <= today -> suggested
        today = date.today()
        future = (today + timedelta(days=30)).isoformat()
        overdue = (today - timedelta(days=1)).isoformat()

        for rid, rev in (
            ("r-weak-only", future),
            ("r-strong-grad", future),
            ("r-fp-high", future),
            ("r-fp-small", future),
            ("r-dismissed", future),
            ("r-never-fired", future),
            ("r-overdue", overdue),
        ):
            rules_repo.commit_file(
                f"rules/{rid}.yaml",
                _dump_yaml(_make_rule_dict(rid, status="active", trial=True, review_by=rev)),
            )

        conn = db.connect()
        try:
            _seed_run_and_finding(
                conn,
                run_id="run-weak",
                finding_key="fk-weak",
                rule_id="r-weak-only",
                outcome_kind="accepted",
                outcome_strength="weak",
                outcome_source="fix",
            )
            _seed_run_and_finding(
                conn,
                run_id="run-strong",
                finding_key="fk-strong",
                rule_id="r-strong-grad",
                outcome_kind="accepted",
                outcome_strength="strong",
            )
            # r-fp-high: 3 fp + 2 verified + 10 needs_context
            for i in range(3):
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-fp-{i}",
                    finding_key=f"fk-fp-{i}",
                    rule_id="r-fp-high",
                    verdict="false_positive",
                )
            for i in range(2):
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-ver-{i}",
                    finding_key=f"fk-ver-{i}",
                    rule_id="r-fp-high",
                    verdict="verified",
                )
            for i in range(10):
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-nc-{i}",
                    finding_key=f"fk-nc-{i}",
                    rule_id="r-fp-high",
                    verdict="needs_context",
                )
            # r-fp-small: 2 fp + 2 verified (4 < 5)
            for i in range(2):
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-fps-fp-{i}",
                    finding_key=f"fk-fps-fp-{i}",
                    rule_id="r-fp-small",
                    verdict="false_positive",
                )
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-fps-v-{i}",
                    finding_key=f"fk-fps-v-{i}",
                    rule_id="r-fp-small",
                    verdict="verified",
                )
            # r-dismissed: 3 strong dismissed, 0 accepted
            for i in range(3):
                _seed_run_and_finding(
                    conn,
                    run_id=f"run-dis-{i}",
                    finding_key=f"fk-dis-{i}",
                    rule_id="r-dismissed",
                    outcome_kind="dismissed",
                    outcome_strength="strong",
                )
            # r-never-fired: 10 loaded runs, 0 findings
            with db.transaction(conn):
                for i in range(10):
                    rid_run = f"run-nf-{i}"
                    conn.execute(
                        """
                        INSERT INTO runs (run_id, skill, repo, started_at, status)
                        VALUES (
                            ?, 'pr-review', 'osac-project/demo', '2026-12-10T10:00:00Z', 'finalized'
                        )
                        """,
                        (rid_run,),
                    )
                    conn.execute(
                        """
                        INSERT INTO loaded (run_id, rule_id, reviewer)
                        VALUES (?, 'r-never-fired', 'correctness')
                        """,
                        (rid_run,),
                    )
        finally:
            conn.close()

        capsys.readouterr()

        # Graduate --dry-run
        assert main(["graduate", "--dry-run"]) == 0
        dry_out = capsys.readouterr().out
        assert "would graduate: r-strong-grad" in dry_out
        assert "r-weak-only" not in dry_out

        # Graduate real
        assert main(["graduate"]) == 0
        grad_out = capsys.readouterr().out
        assert "pushed: yes" in grad_out
        assert rules_repo.git("log", "-1", "--format=%s").stdout.strip() == "rules: graduate (1)"
        assert (
            yaml.safe_load((rules_repo.path / "rules" / "r-strong-grad.yaml").read_text())["trial"]
            is False
        )
        assert (
            yaml.safe_load((rules_repo.path / "rules" / "r-weak-only.yaml").read_text())["trial"]
            is True
        )

        # Second graduate is a no-op
        assert main(["graduate"]) == 0
        assert "no-op" in capsys.readouterr().out

        # Suggestions
        assert main(["suggestions", "--json"]) == 0
        sugs = json.loads(capsys.readouterr().out)
        by_id = {s["id"]: s for s in sugs}
        assert set(by_id.keys()) == {"r-fp-high", "r-dismissed", "r-never-fired", "r-overdue"}
        assert "false-positive rate 60%" in by_id["r-fp-high"]["reason"]
        assert "dismissed 3 times" in by_id["r-dismissed"]["reason"]
        assert "loaded 10 times" in by_id["r-never-fired"]["reason"]
        assert f"periodic review due ({overdue})" in by_id["r-overdue"]["reason"]


class TestAutoActivateGate:
    def test_auto_activate_disabled_is_noop(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, auto_activate=False)
        assert main(["auto-activate"]) == 0
        assert "auto-activation disabled (config auto_activate = false)" in capsys.readouterr().out

    @pytest.mark.parametrize("edited", [False, True])
    def test_auto_activate_ignores_evidence_edited_after_citation(
        self,
        edited: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, auto_activate=True)
        eids = [f"ev-f00000000000000{i}" for i in (1, 2, 3)]
        conn = db.connect()
        try:
            for i, eid in enumerate(eids, start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    source="github",
                    kind="review_comment",
                    session_id=f"s{i}",
                    ts=f"2026-12-0{i}T10:00:00Z",
                    pr_url=f"https://github.com/osac-project/demo/pull/{i}",
                    branch=f"b{i}",
                    thread_state={"resolved_by_class": "human"},
                )
            if edited:
                with db.transaction(conn):
                    update_edited_text(conn, "github", f"nat-{eids[0]}", "Prefer pathlib")
                    # Relabelled, so only the outdated citation can exclude it.
                    conn.execute(
                        "INSERT INTO event_labels (event_id, label, prompt_version, labeled_at) "
                        "VALUES (?, 'correction', 'v1', '2026-12-10T12:00:00Z')",
                        (eids[0],),
                    )
        finally:
            conn.close()
        rule = _make_rule_dict(
            evidence=[
                {
                    "event_id": eid,
                    "kind": "review-thread",
                    "strength": "strong",
                    "author_class": "owner",
                }
                for eid in eids
            ]
        )
        rules_repo.commit_file("rules/r-test-rule.yaml", _dump_yaml(rule))

        res = lifecycle.auto_activate_rules(dry_run=True)

        assert res["activated"] == ([] if edited else ["r-test-rule"])
        assert res["skipped"] == ([("r-test-rule", "clusters 2 < 3")] if edited else [])

    def test_auto_activate_thresholds_and_edge_cases(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, auto_activate=True)
        conn = db.connect()
        try:
            # Qualifying cluster set (3 PRs/sessions, 2+ sessions, 2+ days, 2+ work units, 1 strong)
            _insert_event(
                conn,
                event_id="ev-a000000000000001",
                session_id="s1",
                ts="2026-12-01T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/1",
                branch="b1",
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-a000000000000002",
                session_id="s2",
                ts="2026-12-02T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/2",
                branch="b2",
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-a000000000000003",
                session_id="s3",
                ts="2026-12-02T11:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/3",
                branch="b3",
                label="preference",
            )

            # 1 session only (3 PRs, 2 days, but 1 session)
            _insert_event(
                conn,
                event_id="ev-b000000000000001",
                session_id="s-only",
                ts="2026-12-01T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/11",
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-b000000000000002",
                session_id="s-only",
                ts="2026-12-02T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/12",
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-b000000000000003",
                session_id="s-only",
                ts="2026-12-02T12:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/13",
                label="preference",
            )

            # 1 calendar day only
            _insert_event(
                conn,
                event_id="ev-c000000000000001",
                session_id="sc1",
                ts="2026-12-05T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/21",
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-c000000000000002",
                session_id="sc2",
                ts="2026-12-05T11:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/22",
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-c000000000000003",
                session_id="sc3",
                ts="2026-12-05T12:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/23",
                label="preference",
            )

            # 3 sessions on same repo:branch = 1 work unit
            for i in range(1, 4):
                _insert_event(
                    conn,
                    event_id=f"ev-d00000000000000{i}",
                    session_id=f"sd{i}",
                    ts=f"2026-12-0{i}T10:00:00Z",
                    pr_url=None,
                    repo="osac-project/demo",
                    branch="feat/same",
                    label="correction" if i == 1 else "preference",
                )

            # No strong event: decision labelled preference, noise, and unlabelled
            _insert_event(
                conn,
                event_id="ev-e000000000000001",
                session_id="se1",
                ts="2026-12-01T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/31",
                kind="decision",
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-e000000000000002",
                session_id="se2",
                ts="2026-12-02T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/32",
                kind="prompt",
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-e000000000000003",
                session_id="se3",
                ts="2026-12-03T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/33",
                kind="prompt",
                label="noise",
            )
            _insert_event(
                conn,
                event_id="ev-e000000000000004",
                session_id="se4",
                ts="2026-12-04T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/34",
                kind="prompt",
                label=None,
            )

            # Coderabbit unmerged & generic bot merged
            _insert_event(
                conn,
                event_id="ev-f000000000000001",
                source="github",
                session_id="sf1",
                ts="2026-12-01T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/41",
                author_class="coderabbit",
                kind="review_comment",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": False,
                    "anchor_gone_at_merge": True,
                },
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-f000000000000002",
                source="github",
                session_id="sf2",
                ts="2026-12-02T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/42",
                author_class="bot",
                kind="review_comment",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": True,
                },
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-f000000000000003",
                source="github",
                session_id="sf3",
                ts="2026-12-03T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/43",
                author_class="coderabbit",
                kind="review_comment",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": False,
                },
                label="correction",
            )

            # Branchless omp fixture across 3 sessions and 2 days -> passes via session: work-unit!
            _insert_event(
                conn,
                event_id="ev-000000000000000a",
                source="omp",
                session_id="omp-1",
                ts="2026-12-01T10:00:00Z",
                repo=None,
                branch=None,
                pr_url=None,
                label="correction",
            )
            _insert_event(
                conn,
                event_id="ev-000000000000000b",
                source="omp",
                session_id="omp-2",
                ts="2026-12-02T10:00:00Z",
                repo=None,
                branch=None,
                pr_url=None,
                label="preference",
            )
            _insert_event(
                conn,
                event_id="ev-000000000000000c",
                source="omp",
                session_id="omp-3",
                ts="2026-12-02T12:00:00Z",
                repo=None,
                branch=None,
                pr_url=None,
                label="preference",
            )

            # Accepted & merged coderabbit with newest label overriding old noise -> counts & strong
            _insert_event(
                conn,
                event_id="ev-00000000000000aa",
                source="github",
                session_id="cr-1",
                ts="2026-12-01T10:00:00Z",
                pr_url="https://github.com/osac-project/demo/pull/51",
                author_class="coderabbit",
                kind="review_comment",
                thread_state={
                    "addressed_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": True,
                },
                label="noise",
                labeled_at="2026-12-01T11:00:00Z",
                prompt_version="v1",
            )
            with db.transaction(conn):
                conn.execute(
                    """
                    INSERT INTO event_labels (
                        event_id, label, lesson, languages, paths, confidence, model,
                        prompt_version, labeled_at
                    ) VALUES (
                        'ev-00000000000000aa', 'correction', 'lesson', '["python"]',
                        '["a.py"]', 0.9, 'm', 'v2', '2026-12-02T11:00:00Z'
                    )
                    """
                )
        finally:
            conn.close()

        def _ev(eid: str) -> dict[str, str]:
            return {
                "event_id": eid,
                "kind": "user-correction",
                "strength": "strong",
                "author_class": "owner",
            }

        qual_ev = [
            _ev("ev-a000000000000001"),
            _ev("ev-a000000000000002"),
            _ev("ev-a000000000000003"),
        ]
        fixtures = [
            # Below thresholds
            ("r-skip-2clusters", _make_rule_dict("r-skip-2clusters", evidence=qual_ev[:2])),
            (
                "r-skip-1session",
                _make_rule_dict(
                    "r-skip-1session",
                    evidence=[
                        _ev("ev-b000000000000001"),
                        _ev("ev-b000000000000002"),
                        _ev("ev-b000000000000003"),
                    ],
                ),
            ),
            (
                "r-skip-1day",
                _make_rule_dict(
                    "r-skip-1day",
                    evidence=[
                        _ev("ev-c000000000000001"),
                        _ev("ev-c000000000000002"),
                        _ev("ev-c000000000000003"),
                    ],
                ),
            ),
            (
                "r-skip-1wu",
                _make_rule_dict(
                    "r-skip-1wu",
                    evidence=[
                        _ev("ev-d000000000000001"),
                        _ev("ev-d000000000000002"),
                        _ev("ev-d000000000000003"),
                    ],
                ),
            ),
            (
                "r-skip-nostrong",
                _make_rule_dict(
                    "r-skip-nostrong",
                    evidence=[
                        _ev("ev-e000000000000001"),
                        _ev("ev-e000000000000002"),
                        _ev("ev-e000000000000003"),
                        _ev("ev-e000000000000004"),
                    ],
                ),
            ),
            (
                "r-skip-broad",
                _make_rule_dict(
                    "r-skip-broad",
                    repos=["*"],
                    globs=["./**/*.py"],
                    evidence=qual_ev,
                ),
            ),
            (
                "r-skip-bots",
                _make_rule_dict(
                    "r-skip-bots",
                    evidence=[
                        _ev("ev-f000000000000001"),
                        _ev("ev-f000000000000002"),
                        _ev("ev-f000000000000003"),
                    ],
                ),
            ),
            (
                "r-skip-missingdb",
                _make_rule_dict(
                    "r-skip-missingdb",
                    evidence=[
                        _ev("ev-9999999999999991"),
                        _ev("ev-9999999999999992"),
                        _ev("ev-9999999999999993"),
                    ],
                ),
            ),
            (
                "r-skip-seed",
                _make_rule_dict(
                    "r-skip-seed",
                    evidence=[
                        _ev("seed-0000000000000001"),
                        _ev("seed-0000000000000002"),
                        _ev("seed-0000000000000003"),
                    ],
                ),
            ),
            # Qualifying: branchless omp
            (
                "r-pass-omp",
                _make_rule_dict(
                    "r-pass-omp",
                    statement="Always handle empty stream responses cleanly",
                    evidence=[
                        _ev("ev-000000000000000a"),
                        _ev("ev-000000000000000b"),
                        _ev("ev-000000000000000c"),
                    ],
                ),
            ),
            # Qualifying: two candidates share normalized statement; only first activates
            (
                "r-pass-dup-1",
                _make_rule_dict(
                    "r-pass-dup-1",
                    statement="Never ignore errors from subprocess calls",
                    evidence=[
                        _ev("ev-00000000000000aa"),
                        _ev("ev-a000000000000002"),
                        _ev("ev-a000000000000003"),
                    ],
                ),
            ),
            (
                "r-pass-dup-2",
                _make_rule_dict(
                    "r-pass-dup-2",
                    statement="Never  ignore  errors from subprocess calls",
                    evidence=qual_ev,
                ),
            ),
        ]
        for rid, rdict in fixtures:
            rules_repo.commit_file(f"rules/{rid}.yaml", _dump_yaml(rdict))

        capsys.readouterr()

        # Dry run activates 2 (r-pass-dup-1 and r-pass-omp), skips 10
        assert main(["auto-activate", "--dry-run"]) == 0
        dry_out = capsys.readouterr().out
        assert "activated 2, skipped 10" in dry_out

        # Real run activates 2 in separate commits and skips 10
        assert main(["auto-activate"]) == 0
        real_out = capsys.readouterr().out
        assert "pushed: yes" in real_out
        assert "activated 2, skipped 10" in real_out
        assert real_out.index("activated 2, skipped 10") < real_out.index("pushed: yes")

        for activated_id in ("r-pass-omp", "r-pass-dup-1"):
            d = yaml.safe_load((rules_repo.path / "rules" / f"{activated_id}.yaml").read_text())
            assert d["status"] == "active"
            assert d["trial"] is True
            assert d["approved"]["by"] == "auto-activate"

        assert (
            yaml.safe_load((rules_repo.path / "rules" / "r-pass-dup-2.yaml").read_text())["status"]
            == "candidate"
        )
        recent_subjects = rules_repo.git("log", "-2", "--format=%s").stdout.splitlines()
        assert set(recent_subjects) == {
            "rules: auto-activate r-pass-omp",
            "rules: auto-activate r-pass-dup-1",
        }

    def test_pure_evaluate_blocks_all_broad_globs_and_checks_review_comments(self) -> None:
        base_rows = [
            {
                "event_id": f"ev-{i}",
                "session_id": f"s-{i}",
                "ts": f"2026-12-0{i}T10:00:00Z",
                "cwd": "/work/a",
                "repo": "osac-project/demo",
                "branch": f"b-{i}",
                "pr_url": f"https://github.com/osac-project/demo/pull/{i}",
                "author_class": "owner",
                "kind": "prompt",
                "thread_state": None,
                "label": "correction",
            }
            for i in range(1, 4)
        ]
        for broad_glob in (
            "*",
            "*.*",
            "**",
            "**/*",
            "**/*.*",
            "**/*.py",
            "./**/*.ts",
            "**/**",
            "**/**/*.py",
            "**//*.py",
            "*/**",
            "**/",
            "**/?*.py",
            "**/*[a-z]*.py",
        ):
            assert _is_broad_glob(broad_glob) is True, f"Expected broad glob {broad_glob!r}"
            rule = _make_rule_dict("r-broad", repos=["*"], globs=[broad_glob])
            ok, reason = evaluate_auto_activate_candidate(rule, base_rows, set())
            assert not ok, f"Expected broad glob {broad_glob!r} to be blocked"
            assert reason is not None and "broad scope" in reason

        for narrow_glob in (
            "src/**/*.py",
            "**/tests/**/*.py",
            "**/Dockerfile*",
            "**/Makefile",
        ):
            assert _is_broad_glob(narrow_glob) is False, f"Expected narrow glob {narrow_glob!r}"
            rule = _make_rule_dict("r-narrow-glob", repos=["*"], globs=[narrow_glob])
            ok_narrow, _ = evaluate_auto_activate_candidate(rule, base_rows, set())
            assert ok_narrow, f"Expected glob {narrow_glob!r} to be permitted with repos=['*']"

        # Narrow repo allows **/*.py
        ok_narrow_repo, _ = evaluate_auto_activate_candidate(
            _make_rule_dict("r-narrow", repos=["osac-project/demo"], globs=["**/*.py"]),
            base_rows,
            set(),
        )
        assert ok_narrow_repo

        # Member review_comment without human resolution is countable but weak;
        # adding resolved_by_class='human' makes it strong and passes.
        rc_rows = [
            {
                "event_id": f"ev-rc-{i}",
                "session_id": f"s-{i}",
                "ts": f"2026-12-0{i}T10:00:00Z",
                "cwd": "/work/a",
                "repo": "osac-project/demo",
                "branch": f"b-{i}",
                "pr_url": f"https://github.com/osac-project/demo/pull/{i}",
                "author_class": "member",
                "kind": "review_comment",
                "thread_state": json.dumps({}),
                "label": "correction",
            }
            for i in range(1, 4)
        ]
        ok_weak_rc, reason_rc = evaluate_auto_activate_candidate(
            _make_rule_dict("r-rc"), rc_rows, set()
        )
        assert not ok_weak_rc and reason_rc == "no strong countable event"

        rc_rows[0]["thread_state"] = json.dumps({"resolved_by_class": "human"})
        ok_strong_rc, _ = evaluate_auto_activate_candidate(_make_rule_dict("r-rc"), rc_rows, set())
        assert ok_strong_rc

    def test_post_pull_schema_drift_and_cli_push_failure_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        cand = _make_rule_dict("r-toctou", status="candidate")
        rules_repo.commit_file("rules/r-toctou.yaml", _dump_yaml(cand))
        sha = _file_sha256(rules_repo.path / "rules" / "r-toctou.yaml")

        # Human-readable CLI table outputs
        assert main(["show", "r-toctou", "--no-fetch"]) == 0
        assert "r-toctou" in capsys.readouterr().out
        assert main(["candidates", "--no-fetch"]) == 0
        assert "r-toctou" in capsys.readouterr().out
        assert main(["recent-auto"]) == 0
        assert "no recent auto-activated rules" in capsys.readouterr().out
        assert main(["suggestions"]) == 0
        assert "no retirement suggestions" in capsys.readouterr().out

        # Reject push on bare origin via pre-receive hook -> CLI exits 1 and prints pushed: no
        pre_recv = rules_repo.origin / "hooks" / "pre-receive"
        pre_recv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        os.chmod(pre_recv, 0o755)
        assert main(["approve", "r-toctou", "--expect-sha256", sha]) == 1
        assert "pushed: no" in capsys.readouterr().out
        pre_recv.unlink()

        # Peer pushes schema drift to origin; commit_rule_changes aborts post-pull before writing
        rules_repo.git("fetch", "origin", "main")
        rules_repo.git("reset", "--hard", "origin/main")
        peer = tmp_path / "peer-drift"
        subprocess.run(
            ["git", "clone", str(rules_repo.origin), str(peer)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.name", "Peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.email", "peer@example.com"],
            check=True,
            capture_output=True,
        )
        (peer / "schema" / "rule.schema.json").write_text("{}", encoding="utf-8")
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "drift schema"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )

        with pytest.raises(LifecycleError, match="schema drift"):
            commit_rule_changes(
                rules_repo.path,
                {"rules/r-after-drift.yaml": _make_rule_dict("r-after-drift")},
                "rules: should fail post-pull schema check",
            )
        assert not (rules_repo.path / "rules" / "r-after-drift.yaml").exists()

    def test_recent_auto_and_suggestions_pull_by_default_and_respect_no_fetch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)

        peer = tmp_path / "peer-read-pull"
        subprocess.run(
            ["git", "clone", str(rules_repo.origin), str(peer)], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.name", "Peer"], check=True, capture_output=True
        )
        subprocess.run(
            ["git", "-C", str(peer), "config", "user.email", "peer@example.com"],
            check=True,
            capture_output=True,
        )

        # Peer pushes an auto-activated rule (also overdue for review) not yet in local clone
        overdue_day = (date.today() - timedelta(days=2)).isoformat()
        remote_auto = _make_rule_dict(
            "r-remote-auto-overdue",
            status="active",
            approved={"by": "auto-activate", "at": "2026-12-01"},
            review_by=overdue_day,
        )
        (peer / "rules" / "r-remote-auto-overdue.yaml").write_text(
            _dump_yaml(remote_auto), encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "rules: auto-activate r-remote-auto-overdue"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )
        assert not (rules_repo.path / "rules" / "r-remote-auto-overdue.yaml").exists()
        head_before = rules_repo.head_sha()
        capsys.readouterr()

        # --no-fetch does not pull origin/main
        assert main(["recent-auto", "--no-fetch", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == []
        assert main(["suggestions", "--no-fetch", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == []
        assert rules_repo.head_sha() == head_before

        # Default (without --no-fetch) pulls origin/main on recent-auto
        assert main(["recent-auto", "--json"]) == 0
        ra = json.loads(capsys.readouterr().out)
        assert [item["id"] for item in ra] == ["r-remote-auto-overdue"]
        assert rules_repo.head_sha() == rules_repo.origin_sha()

        # Push another overdue rule from peer and verify suggestions pulls origin/main by default
        remote_overdue2 = _make_rule_dict(
            "r-remote-overdue-two",
            status="active",
            review_by=overdue_day,
        )
        (peer / "rules" / "r-remote-overdue-two.yaml").write_text(
            _dump_yaml(remote_overdue2), encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(peer), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(peer), "commit", "-m", "rules: activate r-remote-overdue-two"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(peer), "push", "origin", "main"], check=True, capture_output=True
        )
        capsys.readouterr()

        assert main(["suggestions", "--no-fetch", "--json"]) == 0
        sugs_no_fetch = json.loads(capsys.readouterr().out)
        assert [s["id"] for s in sugs_no_fetch] == ["r-remote-auto-overdue"]

        assert main(["suggestions", "--json"]) == 0
        sugs_pulled = json.loads(capsys.readouterr().out)
        assert {s["id"] for s in sugs_pulled} == {
            "r-remote-auto-overdue",
            "r-remote-overdue-two",
        }

    def test_pre_commit_lifecycle_errors_omit_pushed_no_and_auto_activate_push_fail_order(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, auto_activate=True)
        cand = _make_rule_dict("r-precommit-err", status="candidate")
        rules_repo.commit_file("rules/r-precommit-err.yaml", _dump_yaml(cand))
        act = _make_rule_dict("r-active-err", status="active")
        rules_repo.commit_file("rules/r-active-err.yaml", _dump_yaml(act))
        empty_edits = tmp_path / "empty_edits.json"
        empty_edits.write_text("{}", encoding="utf-8")
        capsys.readouterr()

        # Pre-commit validation / state refusals (LifecycleError) must NOT print 'pushed: no'
        for argv in (
            ["approve", "r-precommit-err", "--expect-sha256", "0" * 64],
            [
                "edit",
                "r-precommit-err",
                "--expect-sha256",
                "0" * 64,
                "--edits-file",
                str(empty_edits),
            ],
            ["reject", "r-precommit-err", "--expect-sha256", "0" * 64, "--reason", "nope"],
            ["retire", "r-active-err", "--expect-sha256", "0" * 64, "--reason", "nope"],
        ):
            assert main(argv) == 1
            captured = capsys.readouterr()
            assert "pushed: no" not in captured.out
            assert "error:" in captured.err

        # Dirty worktree triggers pre-commit LifecycleError on graduate & auto-activate
        dirty_file = rules_repo.path / "rules" / "dirty.txt"
        dirty_file.write_text("dirty", encoding="utf-8")
        try:
            assert main(["graduate"]) == 1
            cap_grad = capsys.readouterr()
            assert "pushed: no" not in cap_grad.out
            assert "error:" in cap_grad.err

            assert main(["auto-activate"]) == 1
            cap_aa = capsys.readouterr()
            assert "pushed: no" not in cap_aa.out
            assert "error:" in cap_aa.err
        finally:
            dirty_file.unlink()

        # When auto-activate commits but push fails, PushFailedError prints pushed: no and exits 1
        conn = db.connect()
        try:
            for i in range(1, 4):
                _insert_event(
                    conn,
                    event_id=f"ev-f00000000000000{i}",
                    session_id=f"s-aa-{i}",
                    ts=f"2026-12-0{i}T10:00:00Z",
                    pr_url=f"https://github.com/osac-project/demo/pull/{90 + i}",
                    branch=f"b-aa-{i}",
                    label="correction",
                )
        finally:
            conn.close()
        aa_cand = _make_rule_dict(
            "r-aa-push-fail",
            status="candidate",
            statement="Always validate return codes in CLI commands",
            evidence=[
                {
                    "event_id": f"ev-f00000000000000{i}",
                    "kind": "user-correction",
                    "strength": "strong",
                    "author_class": "owner",
                }
                for i in range(1, 4)
            ],
        )
        rules_repo.commit_file("rules/r-aa-push-fail.yaml", _dump_yaml(aa_cand))
        pre_recv = rules_repo.origin / "hooks" / "pre-receive"
        pre_recv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        os.chmod(pre_recv, 0o755)
        capsys.readouterr()
        try:
            assert main(["auto-activate"]) == 1
            cap_push_fail = capsys.readouterr()
            assert "pushed: no" in cap_push_fail.out
            assert "error:" in cap_push_fail.err
        finally:
            pre_recv.unlink()

    def test_batching_chunking_post_pull_skip_and_bounded_recent_auto(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, auto_activate=True)

        # 1. show --json -- <id> parses --json before --
        r_auto = _make_rule_dict(
            "r-auto-only", status="active", approved={"by": "auto-activate", "at": "2026-12-10"}
        )
        rules_repo.commit_file(
            "rules/r-auto-only.yaml",
            _dump_yaml(r_auto),
            message="rules: auto-activate r-auto-only",
        )
        capsys.readouterr()
        assert main(["show", "--json", "--no-fetch", "--", "r-auto-only"]) == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["id"] == "r-auto-only"

        # 2. get_recent_auto without any manual boundary commit uses bounded -n 200 log
        recent = lifecycle.get_recent_auto(fetch=False)
        assert [item["id"] for item in recent] == ["r-auto-only"]

        # 3. get_candidates handles >500 event IDs across candidates in 500-item chunks
        conn = db.connect()
        try:
            for i in range(520):
                _insert_event(
                    conn,
                    event_id=f"ev-{i:016x}",
                    session_id=f"s-chunk-{i % 4}",
                    ts=f"2026-12-{(i % 5) + 1:02d}T10:00:00Z",
                    pr_url=f"https://github.com/osac-project/demo/pull/{(i % 4) + 1}",
                    branch=f"b-chunk-{i % 4}",
                    label="correction",
                )
        finally:
            conn.close()

        cand_ids = [f"r-chunk-{idx:02d}" for idx in range(13)]
        for idx, rid in enumerate(cand_ids):
            start = idx * 40
            cand = _make_rule_dict(
                rid,
                statement=f"Always batch SQLite IN queries for chunk {idx}",
                evidence=[
                    {
                        "event_id": f"ev-{i:016x}",
                        "kind": "user-correction",
                        "strength": "strong",
                        "author_class": "owner",
                    }
                    for i in range(start, start + 40)
                ],
            )
            rules_repo.commit_file(f"rules/{rid}.yaml", _dump_yaml(cand))

        cands = lifecycle.get_candidates(fetch=False)
        by_cid = {c["id"]: c for c in cands}
        for rid in cand_ids:
            assert by_cid[rid]["events"] == 40

        # 4. auto_activate_rules batches _fetch_evidence_rows once and skips post-pull
        # rules/ re-scan when git pull --rebase leaves HEAD unchanged.
        fetch_calls = 0
        real_fetch = lifecycle._fetch_evidence_rows

        def _spy_fetch(c: sqlite3.Connection, event_ids: Any) -> list[sqlite3.Row]:
            nonlocal fetch_calls
            fetch_calls += 1
            return real_fetch(c, event_ids)

        scan_calls = 0
        real_scan = lifecycle._iter_worktree_rules

        def _spy_scan(repo_root: Path) -> list[tuple[str, dict[str, Any], str]]:
            nonlocal scan_calls
            scan_calls += 1
            return real_scan(repo_root)

        monkeypatch.setattr(lifecycle, "_fetch_evidence_rows", _spy_fetch)
        monkeypatch.setattr(lifecycle, "_iter_worktree_rules", _spy_scan)

        res = lifecycle.auto_activate_rules()
        assert set(res["activated"]) == set(cand_ids)
        assert fetch_calls == 1
        assert scan_calls == 1

    def test_same_day_noop_edit_skips_empty_commit_while_auto_activate_edit_commits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        today_iso = date.today().isoformat()
        review_by_iso = (date.today() + timedelta(days=90)).isoformat()

        empty_edits = tmp_path / "empty_edits.json"
        empty_edits.write_text("{}", encoding="utf-8")

        owner_rule = _make_rule_dict(
            "r-owner-same-day",
            status="active",
            approved={"by": "owner", "at": today_iso},
            review_by=review_by_iso,
        )
        rules_repo.commit_file("rules/r-owner-same-day.yaml", _dump_yaml(owner_rule))
        owner_path = rules_repo.path / "rules" / "r-owner-same-day.yaml"
        owner_sha = _file_sha256(owner_path)
        head_before_noop = rules_repo.head_sha()

        results: list[lifecycle.CommitResult] = []
        real_commit = lifecycle.commit_rule_changes

        def _spy_commit(*args: Any, **kwargs: Any) -> lifecycle.CommitResult:
            res = real_commit(*args, **kwargs)
            results.append(res)
            return res

        monkeypatch.setattr(lifecycle, "commit_rule_changes", _spy_commit)
        capsys.readouterr()

        assert (
            main(
                [
                    "edit",
                    "r-owner-same-day",
                    "--expect-sha256",
                    owner_sha,
                    "--edits-file",
                    str(empty_edits),
                ]
            )
            == 0
        )
        assert "pushed: yes" in capsys.readouterr().out
        assert len(results) == 1
        assert results[0].committed is False
        assert results[0].pushed is True
        assert results[0].commit_sha == head_before_noop
        assert rules_repo.head_sha() == head_before_noop

        # Same-day edit on an auto-activated rule changes approved.by -> owner and MUST commit
        auto_rule = _make_rule_dict(
            "r-auto-same-day",
            status="active",
            approved={"by": "auto-activate", "at": today_iso},
            review_by=review_by_iso,
        )
        rules_repo.commit_file("rules/r-auto-same-day.yaml", _dump_yaml(auto_rule))
        auto_path = rules_repo.path / "rules" / "r-auto-same-day.yaml"
        auto_sha = _file_sha256(auto_path)
        head_before_auto = rules_repo.head_sha()
        capsys.readouterr()

        assert (
            main(
                [
                    "edit",
                    "r-auto-same-day",
                    "--expect-sha256",
                    auto_sha,
                    "--edits-file",
                    str(empty_edits),
                ]
            )
            == 0
        )
        assert "pushed: yes" in capsys.readouterr().out
        assert len(results) == 2
        assert results[1].committed is True
        assert results[1].pushed is True
        assert rules_repo.head_sha() != head_before_auto
        assert results[1].commit_sha == rules_repo.head_sha()
        edited_auto = yaml.safe_load(auto_path.read_text(encoding="utf-8"))
        assert edited_auto["approved"] == {"by": "owner", "at": today_iso}
