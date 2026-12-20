"""Unit and integration tests for review_rules.seed."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from review_rules import lifecycle, rules, seed
from review_rules.cli import main
from review_rules.paths import StoreInsecure
from tests.conftest import RulesRepo


def _set_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo_path: Path) -> Path:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))
    monkeypatch.setenv("REVIEW_RULES_CONFIG", str(store_dir / "config.toml"))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(store_dir / "spool.jsonl"))
    monkeypatch.setenv("REVIEW_RULES_REPO", str(repo_path))
    return store_dir


def _make_seed_rule(
    rule_id: str = "r-seed-test-rule",
    *,
    category: str = "testing",
    statement: str = "Require unit tests for every new boundary validator",
    rationale: str = "Boundary validators without negative tests regress silently.",
    event_id: str = "seed-0123456789abcdef",
    status: str = "candidate",
    trial: bool = True,
    created_by: str = "human",
    evidence_kind: str = "seed",
    globs: list[str] | None = None,
    languages: list[str] | None = None,
) -> dict[str, Any]:
    meta = rules.default_rule_metadata(category, "2026-12-18")
    scope = {
        "repos": ["*"],
        "globs": globs or ["src/**/*.py"],
        "languages": languages if languages is not None else ["python"],
        "reviewers": meta["scope"]["reviewers"],
        "skills": meta["scope"]["skills"],
    }
    return {
        "id": rule_id,
        "status": status,
        "trial": trial,
        "category": category,
        "statement": statement,
        "rationale": rationale,
        "do_not_apply_when": [],
        "scope": scope,
        "evidence": [
            {
                "event_id": event_id,
                "kind": evidence_kind,
                "strength": "strong",
                "author_class": "owner",
            }
        ],
        "provenance": {
            "created_by": created_by,
            "created_at": "2026-12-18",
        },
        "review_by": meta["review_by"],
    }


class TestSeedList:
    def test_parses_grammar_skips_archive_and_symlinks_and_drops(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = tmp_path / "projects"
        proj_a = root / "org" / "repo-a" / "hack"
        proj_a.mkdir(parents=True)

        high_entropy_val = "".join(["Ab3Cd9", "Ef2Gh7", "Jk4Lm8", "Np5Qr6", "St1Uv0", "WxYz98"])
        sup_tag = "SUPER" + "SEDED"
        sup_heading = "## Super" + "seded"
        lessons_a = proj_a / "LESSONS.md"
        lessons_a.write_text(
            "\n".join(
                [
                    "# Lessons",
                    "",
                    "## Active",
                    "- [Testing] Plain lesson -> single arrow -> why it matters (2026-10-01)",
                    "- **[Security] Bold wrapped lesson → Prefer explicit allowlists**",
                    "- **[Architecture]** Bold tag only → Keep modules small → Easier to test",
                    "- [Style] Arrowless rule about naming conventions",
                    "- [Correctness] Multi-line item starts here",
                    "  continues on indented line → Action step",
                    "  → Why step",
                    f"- [Testing] [{sup_tag}] Skip inline tag",
                    f"- [Security — {sup_tag}] Skip tag with keyword",
                    f"- [Security] Leaked token {high_entropy_val} must be dropped",
                    "- Missing category bracket",
                    "- [Testing]   ",
                    "- [Testing] Empty segment →",
                    "",
                    sup_heading,
                    "### Old Notes",
                    "- [Testing] Should be skipped under skip heading",
                    "",
                    "## Archived",
                    "- [Testing] Should be skipped under Archived heading",
                    "",
                    "## Active Again",
                    "- [Docs] Active again after archive heading",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Symlink directory and symlink file should be skipped
        real_outside = tmp_path / "outside"
        real_outside.mkdir()
        (real_outside / "LESSONS.md").write_text(
            "- [Testing] Outside symlink dir should not be scanned\n",
            encoding="utf-8",
        )
        os.symlink(real_outside, root / "symlinked-dir")

        symlink_file_dir = root / "symlink-file-proj"
        symlink_file_dir.mkdir()
        os.symlink(real_outside / "LESSONS.md", symlink_file_dir / "LESSONS.md")

        # .git directory should be pruned
        git_dir = root / "repo-git" / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "LESSONS.md").write_text(
            "- [Testing] Inside .git should not be scanned\n",
            encoding="utf-8",
        )

        # Too deep for max-depth=3 (dir depth 4)
        deep_dir = root / "a" / "b" / "c" / "d"
        deep_dir.mkdir(parents=True)
        (deep_dir / "LESSONS.md").write_text(
            "- [Testing] Too deep for max-depth 3\n",
            encoding="utf-8",
        )

        rc = main(["seed", "list", "--root", str(root), "--max-depth", "3", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)

        assert payload["totals"]["files"] == 1
        assert payload["totals"]["found"] == 10
        assert payload["totals"]["parsed"] == 6
        assert payload["totals"]["malformed"] == 3
        assert payload["totals"]["dropped_by_redaction"] == 1

        entries = payload["entries"]
        assert len(entries) == 6
        expected_rel = "org/repo-a/hack/LESSONS.md"
        assert entries[0]["source"] == expected_rel
        assert entries[0]["line"] == 4
        expected_eid = "seed-" + hashlib.sha256(f"{expected_rel}#L4".encode()).hexdigest()[:16]
        assert entries[0]["event_id"] == expected_eid
        assert entries[4]["text"].startswith("Multi-line item starts here continues")
        assert entries[5]["category"] == "Docs"

        # Human output mode
        rc_human = main(["seed", "list", "--root", str(root), "--max-depth", "3"])
        assert rc_human == 0
        human_out = capsys.readouterr().out
        assert expected_rel in human_out
        assert "TOTAL (1 files): found=10 parsed=6 malformed=3 dropped_by_redaction=1" in human_out

    def test_fenced_code_blocks_ignored_and_inline_backticks_do_not_open_fence(self) -> None:
        text = "\n".join(
            [
                "# Lessons",
                "",
                "```markdown",
                "- [Testing] Bullet inside backtick fence must be ignored",
                "```",
                "",
                "~~~yaml",
                "- [Security] Bullet inside tilde fence must be ignored",
                "~~~",
                "",
                "````text",
                "```",
                "- [Architecture] Bullet inside 4-backtick fence after 3-backtick line ignored",
                "````",
                "",
                "```inline``` example on one line",
                "- [Testing] Real bullet after inline backticks must be parsed",
            ]
        )
        summary, entries = seed.parse_lessons_text(text, "org/repo/LESSONS.md")
        assert summary == {
            "found": 1,
            "parsed": 1,
            "malformed": 0,
            "dropped_by_redaction": 0,
        }
        assert len(entries) == 1
        assert entries[0]["category"] == "Testing"
        assert entries[0]["text"] == "Real bullet after inline backticks must be parsed"


class TestSeedManual:
    def test_manual_with_text_override_absent_file(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = "personal/agent-director/platform/hack/CLAUDE.md"
        rc = main(
            [
                "seed",
                "manual",
                "--source",
                source,
                "--line",
                "9",
                "--category",
                "architecture",
                "--text",
                "Require image.registry, repository, tag, and pullPolicy parameterization",
                "--json",
            ]
        )
        assert rc == 0
        entry = json.loads(capsys.readouterr().out)
        expected_id = "seed-" + hashlib.sha256(f"{source}#L9".encode()).hexdigest()[:16]
        assert entry["event_id"] == expected_id
        assert entry["source"] == source
        assert entry["line"] == 9
        assert entry["category"] == "architecture"

    def test_manual_reads_line_from_disk_with_root(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = tmp_path / "workspace"
        target = root / "org" / "repo" / "CLAUDE.md"
        target.parent.mkdir(parents=True)
        target.write_text("line 1\nline 2\nline 3 rule text\n", encoding="utf-8")

        rc = main(
            [
                "seed",
                "manual",
                "--source",
                str(target),
                "--root",
                str(root),
                "--line",
                "3",
                "--category",
                "security",
                "--json",
            ]
        )
        assert rc == 0
        entry = json.loads(capsys.readouterr().out)
        expected_rel = "org/repo/CLAUDE.md"
        expected_id = "seed-" + hashlib.sha256(f"{expected_rel}#L3".encode()).hexdigest()[:16]
        assert entry["source"] == expected_rel
        assert entry["event_id"] == expected_id
        assert entry["text"] == "line 3 rule text"

    def test_manual_drops_high_entropy_secret(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        high_entropy_val = "".join(["Ab3Cd9", "Ef2Gh7", "Jk4Lm8", "Np5Qr6", "St1Uv0", "WxYz98"])
        rc = main(
            [
                "seed",
                "manual",
                "--source",
                "./org/repo/CLAUDE.md",
                "--line",
                "1",
                "--category",
                "security",
                "--text",
                f"Never commit token {high_entropy_val}",
            ]
        )
        assert rc == 1
        assert "dropped by redaction" in capsys.readouterr().err

    def test_manual_rejects_symlink_dir_escape_inside_root(
        self,
        tmp_path: Path,
    ) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "CLAUDE.md").write_text("line 1\nline 2\n", encoding="utf-8")
        os.symlink(outside, root / "escape-dir")

        with pytest.raises(StoreInsecure, match="symlink"):
            seed.manual_seed(
                source="escape-dir/CLAUDE.md",
                line=1,
                category="security",
                root=root,
            )

        with pytest.raises(StoreInsecure, match="symlink"):
            seed.manual_seed(
                source=str(root / "escape-dir" / "CLAUDE.md"),
                line=1,
                category="security",
                root=root,
            )

    def test_manual_relative_source_with_cwd_equals_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = tmp_path / "workspace"
        target = root / "org" / "repo" / "CLAUDE.md"
        target.parent.mkdir(parents=True)
        target.write_text("line 1\nline 2 rule text\n", encoding="utf-8")

        monkeypatch.chdir(root)
        rc = main(
            [
                "seed",
                "manual",
                "--source",
                "org/repo/CLAUDE.md",
                "--root",
                str(root),
                "--line",
                "2",
                "--category",
                "security",
                "--json",
            ]
        )
        assert rc == 0
        entry = json.loads(capsys.readouterr().out)
        expected_rel = "org/repo/CLAUDE.md"
        expected_id = "seed-" + hashlib.sha256(f"{expected_rel}#L2".encode()).hexdigest()[:16]
        assert entry["source"] == expected_rel
        assert entry["event_id"] == expected_id
        assert entry["text"] == "line 2 rule text"


class TestSeedCommit:
    def test_dry_run_validates_without_writing_and_real_commit_pushes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        seeds_file = tmp_path / "seeds.txt"
        msg_file = tmp_path / "rationale.txt"
        rule = _make_seed_rule()
        seeds_file.write_text(json.dumps([rule]), encoding="utf-8")
        msg_file.write_text(
            "Seeded generic candidate rule from seed-0123456789abcdef.",
            encoding="utf-8",
        )

        head_before = rules_repo.head_sha()
        rc_dry = main(
            [
                "seed",
                "commit",
                "--from-file",
                str(seeds_file),
                "--message-file",
                str(msg_file),
                "--dry-run",
            ]
        )
        assert rc_dry == 0
        out_dry = capsys.readouterr().out
        assert "dry-run: 1 candidate(s) validated" in out_dry
        assert not (rules_repo.path / "rules" / "r-seed-test-rule.yaml").exists()
        assert rules_repo.head_sha() == head_before

        rc_real = main(
            [
                "seed",
                "commit",
                "--from-file",
                str(seeds_file),
                "--message-file",
                str(msg_file),
            ]
        )
        assert rc_real == 0
        out_real = capsys.readouterr().out
        assert "pushed: yes" in out_real
        assert (rules_repo.path / "rules" / "r-seed-test-rule.yaml").is_file()
        assert rules_repo.head_sha() == rules_repo.origin_sha()
        assert rules_repo.head_sha() != head_before

        commit_body = rules_repo.git("log", "-1", "--format=%B").stdout
        assert "rules: seed candidates from LESSONS.md" in commit_body
        assert "Evidence: seed-0123456789abcdef" in commit_body
        assert "Seeded generic candidate rule" in commit_body

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda r: r.update(
                {"status": "active", "approved": {"by": "owner", "at": "2026-12-18"}}
            ),
            lambda r: r.update({"trial": False}),
            lambda r: r.update({"approved": {"by": "owner", "at": "2026-12-18"}}),
            lambda r: r["provenance"].update({"created_by": "classifier"}),
            lambda r: r["evidence"][0].update(
                {"kind": "user-correction", "event_id": "ev-0123456789abcdef"}
            ),
            lambda r: r.update({"statement": "Bad imperative missing verb"}),
            lambda r: r.update({"rationale": "Contact admin@example.com for details"}),
            lambda r: r.update({"rationale": "See /Users/alice/project/file.py for example"}),
            lambda r: r.update({"rationale": "See /home/alice/project/file.py for example"}),
            lambda r: r.update({"rationale": "Check ~/project/file.py for example"}),
            lambda r: r.update({"rationale": "Stored in SynologyDrive folder"}),
            lambda r: r.update({"rationale": "Stored in ActiveProjects directory"}),
        ],
    )
    def test_rejects_invalid_or_unsafe_seed_rules(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
        mutator: Any,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        rule = _make_seed_rule()
        mutator(rule)
        seeds_file = tmp_path / "seeds.txt"
        seeds_file.write_text(json.dumps([rule]), encoding="utf-8")

        rc = main(["seed", "commit", "--from-file", str(seeds_file), "--dry-run"])
        assert rc == 1
        assert capsys.readouterr().err

    def test_rejects_local_path_in_message_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        seeds_file = tmp_path / "seeds.txt"
        seeds_file.write_text(json.dumps([_make_seed_rule()]), encoding="utf-8")
        msg_file = tmp_path / "rationale.txt"
        msg_file.write_text("From /Users/dev/ActiveProjects/repo/LESSONS.md", encoding="utf-8")

        rc = main(
            [
                "seed",
                "commit",
                "--from-file",
                str(seeds_file),
                "--message-file",
                str(msg_file),
                "--dry-run",
            ]
        )
        assert rc == 1
        assert "Local filesystem path pattern disallowed" in capsys.readouterr().err

    def test_rejects_existing_rule_collision_on_dry_run_and_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        rules_repo.commit_file("rules/r-seed-test-rule.yaml", "id: r-seed-test-rule\n")

        seeds_file = tmp_path / "seeds.txt"
        seeds_file.write_text(json.dumps([_make_seed_rule()]), encoding="utf-8")

        assert main(["seed", "commit", "--from-file", str(seeds_file), "--dry-run"]) == 1
        assert "Rule already exists" in capsys.readouterr().err

        assert main(["seed", "commit", "--from-file", str(seeds_file)]) == 1
        err = capsys.readouterr().err
        assert "Rule already exists" in err

    def test_dry_run_exercises_commit_rule_changes_without_locking_or_mutating(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        lock_called = False

        def _fail_if_locked(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal lock_called
            lock_called = True
            raise AssertionError("dry_run must not acquire rules repo lock")

        monkeypatch.setattr(rules, "acquire_rules_repo_lock", _fail_if_locked)

        oversize_rule = _make_seed_rule(
            globs=[f"src/pkg_{i:03d}/" + ("a" * 160) + "/*.py" for i in range(60)]
        )
        seeds_file = tmp_path / "oversize_seeds.json"
        seeds_file.write_text(json.dumps([oversize_rule]), encoding="utf-8")

        head_before = rules_repo.head_sha()
        rc = main(["seed", "commit", "--from-file", str(seeds_file), "--dry-run"])
        assert rc == 1
        assert f"exceeds {rules.MAX_RULE_BYTES} bytes" in capsys.readouterr().err
        assert not lock_called
        assert rules_repo.head_sha() == head_before
        assert not (rules_repo.path / "rules" / "r-seed-test-rule.yaml").exists()

        valid_rule = _make_seed_rule()
        with pytest.raises(lifecycle.LifecycleError, match="commit_message"):
            lifecycle.commit_rule_changes(
                rules_repo.path,
                {"rules/r-seed-test-rule.yaml": valid_rule},
                "rules: seed candidates from LESSONS.md",
                body_extra="Contact admin@example.com for context",
                refuse_existing=True,
                dry_run=True,
            )
        assert not lock_called
        assert rules_repo.head_sha() == head_before
        assert not (rules_repo.path / "rules" / "r-seed-test-rule.yaml").exists()

    def test_whitespace_only_message_file_succeeds_cleanly(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo.path)
        seeds_file = tmp_path / "seeds.json"
        seeds_file.write_text(json.dumps([_make_seed_rule()]), encoding="utf-8")
        msg_file = tmp_path / "blank_msg.txt"
        msg_file.write_text("\n  \n", encoding="utf-8")

        rc = main(
            [
                "seed",
                "commit",
                "--from-file",
                str(seeds_file),
                "--message-file",
                str(msg_file),
            ]
        )
        assert rc == 0
        out = capsys.readouterr().out
        assert "pushed: yes" in out
        assert (rules_repo.path / "rules" / "r-seed-test-rule.yaml").is_file()
        commit_body = rules_repo.git("log", "-1", "--format=%B").stdout.strip()
        assert commit_body == (
            "rules: seed candidates from LESSONS.md\n\nEvidence: seed-0123456789abcdef"
        )


@pytest.mark.skipif(
    bool(os.environ.get("CI")) or not Path("~/SynologyDrive/ActiveProjects").expanduser().is_dir(),
    reason="local ActiveProjects tree only",
)
def test_local_active_projects_lessons_inventory(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(
        [
            "seed",
            "list",
            "--root",
            "~/SynologyDrive/ActiveProjects",
            "--max-depth",
            "6",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    totals = payload["totals"]
    assert totals["files"] >= 18
    assert totals["found"] > 0
    assert (totals["malformed"] / totals["found"]) < 0.05
