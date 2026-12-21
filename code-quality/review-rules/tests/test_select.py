"""Unit, integration, security, and CLI tests for review_rules.select, reviewers, and helpers."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from review_rules import db
from review_rules.cli import main
from review_rules.paths import (
    StoreInsecure,
    ensure_store_dir,
    read_json_nofollow,
    validate_repo,
    validate_repo_relpath,
    validate_sha,
    verify_scratch_dir,
    write_atomic_nofollow,
)
from review_rules.reviewers import (
    FINDING_REVIEWER_OVERRIDES,
    REVIEWER_ALIASES,
    resolve_finding_reviewer,
    resolve_reviewer,
)
from review_rules.rules import (
    LoadResult,
    Rule,
    RuleApproved,
    RuleEvidence,
    RuleProvenance,
    RuleScope,
    acquire_rules_repo_lock,
    read_rule_yaml,
    run_git,
)
from review_rules.select import (
    LANGUAGE_EXTENSIONS,
    MAX_FILES_BYTES,
    file_language,
    normalize_changed_files,
    parse_remote_url,
    render_block,
    resolve_repo,
    select_rules,
)
from tests.conftest import GitRepoFactory, RulesRepo

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "review_rules" / "schema" / "rule.schema.json"
)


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
    return store_dir


def _make_rule(
    rule_id: str = "r-test-rule",
    *,
    status: str = "active",
    trial: bool = False,
    category: str = "correctness",
    statement: str = "Flag ignored subprocess errors",
    rationale: str = "Private rationale never rendered.",
    do_not_apply_when: tuple[str, ...] = (),
    repos: tuple[str, ...] = ("*",),
    globs: tuple[str, ...] = ("**/*.py",),
    languages: tuple[str, ...] = (),
    reviewers: tuple[str, ...] = ("correctness",),
    skills: tuple[str, ...] = ("*",),
) -> Rule:
    return Rule(
        id=rule_id,
        status=status,
        trial=trial,
        category=category,
        statement=statement,
        rationale=rationale,
        do_not_apply_when=do_not_apply_when,
        scope=RuleScope(
            repos=repos,
            globs=globs,
            languages=languages,
            reviewers=reviewers,
            skills=skills,
        ),
        evidence=(
            RuleEvidence(
                event_id="ev-0123456789abcdef",
                kind="user-correction",
                strength="strong",
                author_class="owner",
            ),
        ),
        provenance=RuleProvenance(created_by="human", created_at="2026-12-01"),
        review_by="2027-03-01",
        approved=RuleApproved(by="owner", at="2026-12-01") if status == "active" else None,
    )


def _rule_yaml(
    rule_id: str,
    *,
    status: str = "active",
    trial: bool = False,
    category: str = "correctness",
    statement: str = "Flag ignored subprocess errors",
    rationale: str = "Private rationale never rendered.",
    do_not_apply_when: list[str] | None = None,
    repos: list[str] | None = None,
    globs: list[str] | None = None,
    languages: list[str] | None = None,
    reviewers: list[str] | None = None,
    skills: list[str] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "id": rule_id,
        "status": status,
        "trial": trial,
        "category": category,
        "statement": statement,
        "rationale": rationale,
        "do_not_apply_when": [] if do_not_apply_when is None else do_not_apply_when,
        "scope": {
            "repos": ["*"] if repos is None else repos,
            "globs": ["**/*.py"] if globs is None else globs,
            "languages": [] if languages is None else languages,
            "reviewers": ["correctness"] if reviewers is None else reviewers,
            "skills": ["*"] if skills is None else skills,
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
    }
    if status == "active":
        payload["approved"] = {"by": "owner", "at": "2026-12-01"}
    return yaml.safe_dump(payload, sort_keys=False)


class TestReviewerAliasesAndSkillContracts:
    def test_reviewer_aliases_match_skill_docs_and_schema(self) -> None:
        schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        valid_reviewers = set(
            schema["properties"]["scope"]["properties"]["reviewers"]["items"]["enum"]
        )

        skill_texts = {
            skill: (_REPO_ROOT / "code-quality" / "skills" / skill / "SKILL.md").read_text(
                encoding="utf-8"
            )
            for skill in ("pr-review", "plan-review", "quality-gate", "fix")
        }
        plan_output_md = (
            _REPO_ROOT
            / "code-quality"
            / "skills"
            / "plan-review"
            / "references"
            / "output-and-edge-cases.md"
        ).read_text(encoding="utf-8")

        short_aliases = {"Scope", "Dependencies"}
        for skill, mapping in REVIEWER_ALIASES.items():
            assert mapping, f"{skill} must have reviewer mappings"
            for native_name, schema_tuple in mapping.items():
                assert len(schema_tuple) >= 1
                assert set(schema_tuple) <= valid_reviewers
                assert resolve_reviewer(skill, native_name) == schema_tuple
                if skill == "plan-review" and native_name in short_aliases:
                    assert native_name in plan_output_md
                elif skill == "quality-gate":
                    assert f"code-quality:{native_name}" in skill_texts[skill]
                else:
                    assert native_name in skill_texts[skill]

        for (skill, native_name), prefix in FINDING_REVIEWER_OVERRIDES.items():
            assert skill in REVIEWER_ALIASES, (
                f"Unknown skill in FINDING_REVIEWER_OVERRIDES: {skill}"
            )
            assert native_name in REVIEWER_ALIASES[skill], (
                f"Override ({skill!r}, {native_name!r}) missing from REVIEWER_ALIASES"
            )
            assert prefix and prefix == prefix.lower() and not any(ch.isspace() for ch in prefix), (
                f"Invalid override prefix {prefix!r}"
            )
            assert resolve_finding_reviewer(skill, native_name) == prefix

        pr_finding_prefixes = [
            resolve_finding_reviewer("pr-review", native_name)
            for native_name in REVIEWER_ALIASES["pr-review"]
        ]
        assert len(pr_finding_prefixes) == len(set(pr_finding_prefixes)), (
            f"Duplicate pr-review finding-key prefixes: {pr_finding_prefixes}"
        )

        assert resolve_reviewer("pr-review", "Convention Adherence") == ("code-quality",)
        assert (
            resolve_finding_reviewer("pr-review", "Convention Adherence") == "convention-adherence"
        )
        assert resolve_finding_reviewer("pr-review", "Code Quality") == "code-quality"
        assert resolve_finding_reviewer("pr-review", "UnknownReviewer") == "unknownreviewer"
        assert resolve_finding_reviewer("pr-review", "") == "unknown"
        assert resolve_reviewer("pr-review", "UnknownReviewer") == ()
        assert resolve_reviewer("unknown-skill", "Security") == ()


class TestSharedHelpers:
    def test_validators_and_file_helpers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert validate_repo("wgordon17/review-rules") == "wgordon17/review-rules"
        for bad_repo in ("", "only-owner", "../repo", "owner/..", "./repo", "a/b/c", "a/b c"):
            with pytest.raises(ValueError):
                validate_repo(bad_repo)

        assert validate_sha("a1b2c3d") == "a1b2c3d"
        assert validate_sha("A" * 40, exact_len=40) == "A" * 40
        for bad_sha in ("123456", "g" * 7, "a" * 65, ""):
            with pytest.raises(ValueError):
                validate_sha(bad_sha)
        with pytest.raises(ValueError):
            validate_sha("a" * 39, exact_len=40)

        assert validate_repo_relpath("src/app.py") == "src/app.py"
        for bad_path in (
            "",
            "-rf",
            "/etc/passwd",
            "a\x00b",
            "a\nb",
            "a//b",
            "a/../b",
            "./a",
            ".git/config",
            "sub/.GIT/hooks",
        ):
            with pytest.raises(ValueError):
                validate_repo_relpath(bad_path)
        assert validate_repo_relpath("sub/.git/info", reject_dot_git=False) == "sub/.git/info"

        dest = tmp_path / "atomic.json"
        write_atomic_nofollow(dest, '{"ok": true}', mode=0o600, fsync=True)
        assert read_json_nofollow(dest, max_bytes=1024, require_private=True) == {"ok": True}

        # Scratch verification
        _set_env(monkeypatch, tmp_path)
        store_dir = ensure_store_dir()
        valid_scratch = store_dir / "scratch" / "run123"
        valid_scratch.mkdir(mode=0o700)
        os.chmod(valid_scratch, 0o700)
        assert verify_scratch_dir(valid_scratch) == valid_scratch.resolve()

        # Reject outside scratch_root, nested, root itself, wide mode, symlink w/ trailing '/'
        outside = tmp_path / "outside"
        outside.mkdir(mode=0o700)
        with pytest.raises(ValueError):
            verify_scratch_dir(outside)
        nested = valid_scratch / "nested"
        nested.mkdir(mode=0o700)
        with pytest.raises(ValueError):
            verify_scratch_dir(nested)
        with pytest.raises(ValueError):
            verify_scratch_dir(store_dir / "scratch")

        wide_scratch = store_dir / "scratch" / "wide"
        wide_scratch.mkdir(mode=0o755)
        os.chmod(wide_scratch, 0o755)
        with pytest.raises(StoreInsecure):
            verify_scratch_dir(wide_scratch)

        link_scratch = store_dir / "scratch" / "link"
        os.symlink(outside, link_scratch)
        with pytest.raises(StoreInsecure):
            verify_scratch_dir(str(link_scratch) + "/")

    def test_db_transaction_and_rules_lock_and_read_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path)
        conn = db.connect()
        try:
            with db.transaction(conn):
                conn.execute("INSERT INTO meta (key, value) VALUES ('k1', 'v1')")
            assert conn.execute("SELECT value FROM meta WHERE key='k1'").fetchone()[0] == "v1"

            with pytest.raises(RuntimeError), db.transaction(conn):
                conn.execute("INSERT INTO meta (key, value) VALUES ('k2', 'v2')")
                raise RuntimeError("boom")
            assert conn.execute("SELECT value FROM meta WHERE key='k2'").fetchone() is None
        finally:
            conn.close()

        with acquire_rules_repo_lock(store_dir, timeout=1.0):
            assert (store_dir / "rules-repo.lock").exists()

        rule_file = tmp_path / "r-sample.yaml"
        rule_file.write_text(_rule_yaml("r-sample"), encoding="utf-8")
        parsed = read_rule_yaml(rule_file)
        assert parsed["id"] == "r-sample"

    def test_run_git_ceiling_false_discovers_parent_repo(
        self, tmp_path: Path, init_git_repo: GitRepoFactory
    ) -> None:
        repo = tmp_path / "repo"
        init_git_repo(repo, remote_origin="git@github.com:org/demo.git")
        subdir = repo / "a" / "b"
        subdir.mkdir(parents=True)
        assert run_git(subdir, ["rev-parse", "--show-toplevel"], ceiling=True).returncode != 0
        proc = run_git(subdir, ["rev-parse", "--show-toplevel"], ceiling=False)
        assert proc.returncode == 0
        assert Path(proc.stdout.strip()).resolve() == repo.resolve()


class TestMatch:
    def test_language_map_matches_schema_enum(self) -> None:
        schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        schema_langs = set(
            schema["properties"]["scope"]["properties"]["languages"]["items"]["enum"]
        )
        mapped_langs = set(LANGUAGE_EXTENSIONS.values()) | {"docker", "make"}
        assert mapped_langs == schema_langs
        assert file_language("Dockerfile") == "docker"
        assert file_language("deploy/Dockerfile.prod") == "docker"
        assert file_language("Makefile") == "make"
        assert file_language("src/main.py") == "python"
        assert file_language("unknown.xyz") is None

    def test_normalize_changed_files(self) -> None:
        raw = [
            "",
            "  \r",
            "./src/a.py\r",
            "src\\b.ts",
            "././src/a.py",
            "  charts/app/values.yaml  ",
        ]
        assert normalize_changed_files(raw) == [
            "src/a.py",
            "src/b.ts",
            "charts/app/values.yaml",
        ]

    @pytest.mark.parametrize(
        ("skill", "native_name", "repo", "files", "rule_kwargs", "expected_match"),
        [
            (
                "pr-review",
                "Code Quality",
                "org/app",
                ["charts/platform/templates/deploy.yaml"],
                {"globs": ("charts/**/templates/**",), "reviewers": ("code-quality",)},
                True,
            ),
            (
                "pr-review",
                "Code Quality",
                "org/app",
                ["charts/platform/values.yaml"],
                {"globs": ("charts/**/templates/**",), "reviewers": ("code-quality",)},
                False,
            ),
            (
                "pr-review",
                "Code Quality",
                "org/app",
                ["charts/platform/values.yaml"],
                {"globs": ("charts/**",), "reviewers": ("code-quality",)},
                True,
            ),
            (
                "pr-review",
                "Correctness",
                "org/app",
                ["src/a.py"],
                {"globs": ("*.py",), "reviewers": ("correctness",)},
                False,
            ),
            (
                "pr-review",
                "Correctness",
                "org/app",
                ["./src/a.py"],
                {"globs": ("src/*.py",), "reviewers": ("correctness",)},
                True,
            ),
            (
                "pr-review",
                "Correctness",
                "ORG/APP",
                ["src/a.py"],
                {"repos": ("org/app",), "globs": ("**/*.py",), "reviewers": ("correctness",)},
                True,
            ),
            (
                "pr-review",
                "Correctness",
                "other/repo",
                ["src/a.py"],
                {"repos": ("org/app",), "globs": ("**/*.py",), "reviewers": ("correctness",)},
                False,
            ),
            (
                "plan-review",
                "Architect",
                "org/app",
                ["src/a.py"],
                {"skills": ("plan-review",), "reviewers": ("performance",)},
                True,
            ),
            (
                "plan-review",
                "Scope & Completeness",
                "org/app",
                ["src/a.py"],
                {"skills": ("plan-review",), "reviewers": ("qa",)},
                True,
            ),
            (
                "pr-review",
                "UnmappedReviewer",
                "org/app",
                ["src/a.py"],
                {"reviewers": ("correctness",)},
                False,
            ),
            (
                "pr-review",
                "UnmappedReviewer",
                "org/app",
                ["src/a.py"],
                {"reviewers": ("*",)},
                True,
            ),
            (
                "fix",
                "investigator",
                "org/app",
                ["src/a.py"],
                {"reviewers": ("security",)},
                True,
            ),
            (
                "pr-review",
                "Correctness",
                "org/app",
                ["README.unknown"],
                {"languages": ("python",), "globs": ("*",), "reviewers": ("correctness",)},
                False,
            ),
            (
                "pr-review",
                "Correctness",
                "org/app",
                ["src/a.py"],
                {"skills": ("plan-review",), "reviewers": ("correctness",)},
                False,
            ),
        ],
    )
    def test_table_driven_matching(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        skill: str,
        native_name: str,
        repo: str,
        files: list[str],
        rule_kwargs: dict[str, Any],
        expected_match: bool,
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "files.txt"
        files_list.write_text("\n".join(files) + "\n", encoding="utf-8")

        active_rule = _make_rule("r-active-match", **rule_kwargs)
        candidate_rule = _make_rule("r-candidate-skip", status="candidate", **rule_kwargs)
        retired_rule = _make_rule("r-retired-skip", status="retired", **rule_kwargs)

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="a" * 40,
                fetched=False,
                fetch_error=None,
                active=(active_rule,),
                candidates=(candidate_rule,),
                retired=(retired_rule,),
                rejected=(),
            )

        res = select_rules(
            skill=skill,
            files_from=files_list,
            reviewers=[native_name],
            repo=repo,
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res["status"] == "ok"
        got_ids = res["per_reviewer"][native_name]["rule_ids"]
        assert got_ids == (["r-active-match"] if expected_match else [])

    def test_empty_file_list_valid_with_zero_rules(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "empty.txt"
        files_list.write_text("\n  \n", encoding="utf-8")

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="b" * 40,
                fetched=False,
                fetch_error=None,
                active=(_make_rule("r-never"),),
                candidates=(),
                retired=(),
                rejected=(),
            )

        res = select_rules(
            skill="pr-review",
            files_from=files_list,
            reviewers=["Correctness"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res["status"] == "ok"
        assert res["per_reviewer"]["Correctness"] == {"rule_ids": [], "block": ""}
        assert res["verifier"] == {"rule_ids": [], "block": ""}
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT status, rules_sha FROM runs WHERE run_id = ?", (res["run_id"],)
            ).fetchone()
            assert dict(row) == {"status": "open", "rules_sha": "b" * 40}
        finally:
            conn.close()


class TestCapAndRank:
    def test_cap_15_truncates_5_and_verifier_deduplicates_2n(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "files.txt"
        files_list.write_text("src/a.py\nsrc/b.py\n", encoding="utf-8")

        # 20 rules: verify 15 kept, 5 truncated, and verifier deduplication.
        rules = tuple(
            _make_rule(
                f"r-rule-{i:02d}",
                trial=(i >= 18),
                globs=("src/a.py",) if i < 5 else ("src/*.py",),
                reviewers=("*",),
            )
            for i in range(20)
        )

        # Seed counters to verify rate ordering on rule 10 (high acceptance) vs rule 05 (low)
        conn = db.connect()
        try:
            with db.transaction(conn):
                conn.execute(
                    "INSERT INTO runs (run_id, skill, repo, started_at, status) "
                    "VALUES ('prior', 'pr-review', 'org/app', '2026-12-01T00:00:00Z', 'finalized')"
                )
                for idx in range(3):
                    fk_hi = f"fk-hi-{idx}"
                    conn.execute(
                        "INSERT INTO findings (run_id, finding_key, reviewer, category, rule_id) "
                        "VALUES ('prior', ?, 'security', 'security', 'r-rule-10')",
                        (fk_hi,),
                    )
                    conn.execute(
                        "INSERT INTO outcomes "
                        "(finding_key, kind, strength, source, ref, run_id, ts) "
                        "VALUES (?, 'accepted', 'strong', 'user-answer', ?, 'prior', "
                        "'2026-12-01T01:00:00Z')",
                        (fk_hi, f"ref-{idx}"),
                    )
                    fk_lo = f"fk-lo-{idx}"
                    conn.execute(
                        "INSERT INTO findings (run_id, finding_key, reviewer, category, rule_id) "
                        "VALUES ('prior', ?, 'security', 'security', 'r-rule-05')",
                        (fk_lo,),
                    )
                    conn.execute(
                        "INSERT INTO outcomes "
                        "(finding_key, kind, strength, source, ref, run_id, ts) "
                        "VALUES (?, 'dismissed', 'strong', 'user-answer', ?, 'prior', "
                        "'2026-12-01T01:00:00Z')",
                        (fk_lo, f"ref-lo-{idx}"),
                    )
        finally:
            conn.close()

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="c" * 40,
                fetched=False,
                fetch_error=None,
                active=rules,
                candidates=(),
                retired=(),
                rejected=(),
            )

        res = select_rules(
            skill="pr-review",
            files_from=files_list,
            reviewers=["Security", "QA"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res["status"] == "ok"
        sec_ids = res["per_reviewer"]["Security"]["rule_ids"]
        assert len(sec_ids) == 15
        assert len(res["truncated"]["Security"]) == 5
        # r-rule-10 (rate 1.0) first, then r-rule-00..04 (matched_files=1, rate 0.5),
        # r-rule-05 (rate 0.0) and trial rules (18, 19) pushed to truncated!
        assert sec_ids[0] == "r-rule-10"
        assert sec_ids[1:6] == ["r-rule-00", "r-rule-01", "r-rule-02", "r-rule-03", "r-rule-04"]
        assert "r-rule-05" in res["truncated"]["Security"]
        assert "r-rule-18" in res["truncated"]["Security"]
        assert "r-rule-19" in res["truncated"]["Security"]
        assert res["per_reviewer"]["QA"]["rule_ids"] == sec_ids
        # Verifier deduplicates union (still 15 unique, <= 30)
        assert res["verifier"]["rule_ids"] == sec_ids

        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT truncated FROM runs WHERE run_id = ?", (res["run_id"],)
            ).fetchone()
            assert json.loads(row["truncated"]) == res["truncated"]
        finally:
            conn.close()

    def test_verifier_capped_at_2n_across_three_reviewers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "files.txt"
        files_list.write_text("src/a.py\n", encoding="utf-8")

        # 12 unique rules per reviewer across 3 reviewers = 36 unique rules > 30 (2 * cap).
        rules_list: list[Rule] = []
        for prefix, schema_rev in (
            ("sec", "security"),
            ("cor", "correctness"),
            ("prf", "performance"),
        ):
            for i in range(12):
                rules_list.append(
                    _make_rule(
                        f"r-{prefix}-{i:02d}",
                        category=schema_rev,
                        reviewers=(schema_rev,),
                    )
                )

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="d" * 40,
                fetched=False,
                fetch_error=None,
                active=tuple(rules_list),
                candidates=(),
                retired=(),
                rejected=(),
            )

        res = select_rules(
            skill="pr-review",
            files_from=files_list,
            reviewers=["Security", "Correctness", "Performance"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res["status"] == "ok"
        for name in ("Security", "Correctness", "Performance"):
            assert len(res["per_reviewer"][name]["rule_ids"]) == 12
        assert len(res["verifier"]["rule_ids"]) == 30

        conn = db.connect()
        try:
            ver_count = conn.execute(
                "SELECT COUNT(*) FROM loaded WHERE run_id = ? AND reviewer = 'verifier'",
                (res["run_id"],),
            ).fetchone()[0]
            assert ver_count == 30
        finally:
            conn.close()

    def test_convention_adherence_shares_code_quality_rule_and_dedupes_loaded(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "files.txt"
        files_list.write_text("src/a.py\n", encoding="utf-8")

        cq_rule = _make_rule(
            "r-cq-shared",
            category="style",
            reviewers=("code-quality",),
            skills=("pr-review",),
        )

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="e" * 40,
                fetched=False,
                fetch_error=None,
                active=(cq_rule,),
                candidates=(),
                retired=(),
                rejected=(),
            )

        res = select_rules(
            skill="pr-review",
            files_from=files_list,
            reviewers=["Code Quality", "Convention Adherence"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res["status"] == "ok"
        assert res["per_reviewer"]["Code Quality"]["rule_ids"] == ["r-cq-shared"]
        assert res["per_reviewer"]["Convention Adherence"]["rule_ids"] == ["r-cq-shared"]
        assert res["verifier"]["rule_ids"] == ["r-cq-shared"]

        conn = db.connect()
        try:
            loaded_rows = conn.execute(
                "SELECT rule_id, reviewer FROM loaded WHERE run_id = ? ORDER BY rule_id, reviewer",
                (res["run_id"],),
            ).fetchall()
            assert [(r["rule_id"], r["reviewer"]) for r in loaded_rows] == [
                ("r-cq-shared", "code-quality"),
                ("r-cq-shared", "verifier"),
            ]
        finally:
            conn.close()


class TestRender:
    def test_render_distinct_closings_and_tilde_and_control_stripping(self) -> None:
        r1 = _make_rule(
            "r-helm-image-param",
            category="architecture",
            statement="~~~~Flag Helm templates ~ that hard-code\nimage tags~~~~",
            rationale="SECRET RATIONALE SHOULD NEVER APPEAR",
            do_not_apply_when=(f"chart is a~~~test{chr(0x200B)} fixture", "dev overlay"),
        )
        r2 = _make_rule(
            "r-second-rule",
            category="security",
            statement="Never skip TLS\r\nverification",
            do_not_apply_when=(),
        )

        rev_block = render_block([r1, r2], skill="pr-review", native_name="Security")
        ver_block = render_block(
            [r1, r2], skill="pr-review", native_name="verifier", is_verifier=True
        )
        fix_block = render_block([r1, r2], skill="fix", native_name="investigator")

        assert "SECRET RATIONALE" not in rev_block
        assert chr(0x200B) not in rev_block
        # Exactly one opening and one closing ~~~ fence line
        fence_lines = [line for line in rev_block.splitlines() if line.startswith("~~~")]
        assert fence_lines == ["~~~learned-rules", "~~~"]
        assert rev_block.count("r-helm-image-param") == 1
        assert (
            "- [r-helm-image-param] (architecture) Flag Helm templates that hard-code image tags. "
            "Not when: chart is atest fixture; dev overlay."
        ) in rev_block
        assert "- [r-second-rule] (security) Never skip TLS verification" in rev_block

        assert (
            "When a finding is caused by an item above, set `rule: <id>` in that finding; "
            "otherwise `rule: none`." in rev_block
        )
        assert (
            "Use these items to judge whether a finding's rule: citation is correct." in ver_block
        )
        assert "Ensure your proposed resolution satisfies any applicable item above." in fix_block


class TestDegradeAndPersistence:
    def test_resolve_repo_prefers_upstream_across_ssh_and_https(
        self, tmp_path: Path, init_git_repo: GitRepoFactory
    ) -> None:
        r_fork = tmp_path / "fork"
        init_git_repo(
            r_fork,
            remote_origin="git@github.com:forkuser/my-repo.git",
            remote_upstream="https://user:secret-tok@github.com/osac-project/my-repo.git",
        )
        assert resolve_repo(r_fork) == "osac-project/my-repo"

        r_ssh_scheme = tmp_path / "ssh_scheme"
        init_git_repo(r_ssh_scheme, remote_origin="ssh://git@github.com/org/proj.git")
        assert resolve_repo(r_ssh_scheme) == "org/proj"

        r_local = tmp_path / "local"
        init_git_repo(r_local, remote_origin=str(tmp_path / "bare.git"))
        assert resolve_repo(r_local) is None

        assert parse_remote_url("git@github.com:owner/repo.git") == "owner/repo"
        assert parse_remote_url("https://token@github.com/owner/repo") == "owner/repo"
        assert parse_remote_url("/local/path") is None
        assert parse_remote_url("https://[broken/owner/repo") is None

    def test_resolve_repo_local_upstream_falls_back_to_origin(
        self, tmp_path: Path, init_git_repo: GitRepoFactory
    ) -> None:
        r_fallback = tmp_path / "local-upstream-fallback"
        init_git_repo(
            r_fallback,
            remote_origin="git@github.com:org/real-repo.git",
            remote_upstream=str(tmp_path / "local-upstream.git"),
        )
        assert resolve_repo(r_fallback) == "org/real-repo"

    def test_missing_repo_degrades_exit_0_with_run_row(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        non_git = tmp_path / "not-a-git-repo"
        non_git.mkdir()
        files_list = tmp_path / "files.txt"
        files_list.write_text("a.py\n", encoding="utf-8")

        rc = main(
            [
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(files_list),
                "--reviewer",
                "Security",
                "--repo-path",
                str(non_git),
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "unavailable"
        assert out["banner"] == "rules: unavailable (no repo)"
        assert out["run_id"] is not None

        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT repo, repo_path, rules_sha, status FROM runs WHERE run_id = ?",
                (out["run_id"],),
            ).fetchone()
            assert dict(row) == {
                "repo": None,
                "repo_path": None,
                "rules_sha": None,
                "status": "open",
            }
        finally:
            conn.close()

    def test_unreadable_files_from_and_missing_rules_repo_degrade_exit_0(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        init_git_repo: GitRepoFactory,
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        checkout = tmp_path / "checkout"
        init_git_repo(checkout, remote_origin="git@github.com:org/app.git")

        # Missing --files-from
        rc = main(
            [
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(tmp_path / "missing.txt"),
                "--reviewer",
                "Security",
                "--repo-path",
                str(checkout),
            ]
        )
        assert rc == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["status"] == "unavailable"
        assert out1["run_id"] is not None

        # Valid files-from, missing rules repo
        files_list = tmp_path / "files.txt"
        files_list.write_text("a.py\n", encoding="utf-8")
        rc2 = main(
            [
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(files_list),
                "--reviewer",
                "Security",
                "--repo-path",
                str(checkout),
            ]
        )
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["status"] == "unavailable"
        assert out2["run_id"] is not None
        assert "rules: unavailable (" in out2["banner"]

    def test_insecure_store_returns_run_id_null_exit_0(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path)
        store_dir.mkdir(mode=0o755)
        os.chmod(store_dir, 0o755)
        files_list = tmp_path / "files.txt"
        files_list.write_text("a.py\n", encoding="utf-8")

        rc = main(
            [
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(files_list),
                "--reviewer",
                "Security",
                "--repo",
                "org/app",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "unavailable"
        assert out["run_id"] is None
        assert out["banner"].startswith("rules: unavailable (store:")

        # Insecure store with --scratch also degrades cleanly to exit 0 with run_id None
        rc_scratch = main(
            [
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(files_list),
                "--reviewer",
                "Security",
                "--repo",
                "org/app",
                "--scratch",
                str(store_dir / "scratch" / "run1"),
            ]
        )
        assert rc_scratch == 0
        out_scratch = json.loads(capsys.readouterr().out)
        assert out_scratch["status"] == "unavailable"
        assert out_scratch["run_id"] is None
        assert out_scratch["banner"].startswith("rules: unavailable (store:")

    def test_scratch_missing_store_exits_2(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path)
        files_list = tmp_path / "files.txt"
        files_list.write_text("a.py\n", encoding="utf-8")

        assert (
            main(
                [
                    "select",
                    "--skill",
                    "pr-review",
                    "--files-from",
                    str(files_list),
                    "--reviewer",
                    "Security",
                    "--repo",
                    "org/app",
                    "--scratch",
                    str(store_dir / "scratch" / "run1"),
                ]
            )
            == 2
        )

    def test_invalid_cli_arguments_exit_2(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path)
        ensure_store_dir(store_dir)
        files_list = tmp_path / "files.txt"
        files_list.write_text("a.py\n", encoding="utf-8")

        assert (
            main(
                [
                    "select",
                    "--skill",
                    "pr-review",
                    "--files-from",
                    str(files_list),
                    "--repo",
                    "../evil",
                ]
            )
            == 2
        )
        assert (
            main(
                [
                    "select",
                    "--skill",
                    "pr-review",
                    "--files-from",
                    str(files_list),
                    "--base-sha",
                    "not-a-sha",
                ]
            )
            == 2
        )
        assert (
            main(
                [
                    "select",
                    "--skill",
                    "pr-review",
                    "--files-from",
                    str(files_list),
                    "--scratch",
                    str(tmp_path),
                ]
            )
            == 2
        )
        assert (
            main(
                [
                    "select",
                    "--skill",
                    "pr-review",
                    "--files-from",
                    str(files_list),
                    "--pr",
                    "0",
                ]
            )
            == 2
        )

    def test_happy_path_writes_loaded_and_verifier_and_sanitizes_fetch_err(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        init_git_repo: GitRepoFactory,
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo_path=rules_repo.path)
        ensure_store_dir(store_dir)
        scratch_dir = store_dir / "scratch" / "run1"
        scratch_dir.mkdir(mode=0o700)
        os.chmod(scratch_dir, 0o700)

        checkout = tmp_path / "checkout"
        init_git_repo(checkout, remote_origin="git@github.com:org/app.git")
        files_list = tmp_path / "files.txt"
        files_list.write_text("src/main.py\n", encoding="utf-8")

        r1 = _make_rule(
            "r-perf", category="performance", reviewers=("performance",), skills=("plan-review",)
        )
        r2 = _make_rule("r-star", category="correctness", reviewers=("*",), skills=("*",))

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="deadbeef" * 5,
                fetched=False,
                fetch_error="\x1b[31mnetwork\nerror\x1b[0m",
                active=(r1, r2),
                candidates=(),
                retired=(),
                rejected=(),
            )

        fixed_now = datetime(2026, 12, 18, 12, 34, 56, tzinfo=UTC)
        res = select_rules(
            skill="plan-review",
            files_from=files_list,
            reviewers=["Architect", "Architect", "Security"],
            repo_path=checkout,
            scratch=scratch_dir,
            worktree_anchors=True,
            now_fn=lambda: fixed_now,
            rand_hex_fn=lambda: "abcdef",
            rules_loader=_loader,
        )
        assert res["run_id"] == "plan-review-20261218T123456-abcdef"
        assert res["status"] == "ok"
        assert res["banner"] == (
            "rules: deadbeef, 2 loaded, run plan-review-20261218T123456-abcdef "
            "(fetch failed: network error)"
        )
        assert "\x1b" not in res["banner"]

        conn = db.connect()
        try:
            loaded = {
                (row["rule_id"], row["reviewer"])
                for row in conn.execute(
                    "SELECT rule_id, reviewer FROM loaded WHERE run_id = ?",
                    (res["run_id"],),
                ).fetchall()
            }
            # Architect maps to ("code-quality", "performance"):
            # r-perf matched only performance; r-star (*) matched all 3 + verifier.
            assert loaded == {
                ("r-perf", "performance"),
                ("r-perf", "verifier"),
                ("r-star", "code-quality"),
                ("r-star", "performance"),
                ("r-star", "security"),
                ("r-star", "verifier"),
            }
            run_row = conn.execute(
                "SELECT branch, worktree_anchors, scratch_dir FROM runs WHERE run_id = ?",
                (res["run_id"],),
            ).fetchone()
            assert dict(run_row) == {
                "branch": "feat/demo",
                "worktree_anchors": 1,
                "scratch_dir": str(scratch_dir),
            }
        finally:
            conn.close()

    def test_stdin_files_from_and_size_cap(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)
        res = select_rules(
            skill="fix",
            files_from="-",
            reviewers=["investigator"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=lambda fetch=True: LoadResult(
                sha="1" * 40,
                fetched=False,
                fetch_error=None,
                active=(_make_rule("r-sec", reviewers=("security",)),),
                candidates=(),
                retired=(),
                rejected=(),
            ),
            stdin_stream=io.BytesIO(b"./src/app.py\n"),
        )
        assert res["status"] == "ok"
        assert res["per_reviewer"]["investigator"]["rule_ids"] == ["r-sec"]
        assert (
            "Ensure your proposed resolution satisfies any applicable item above."
            in res["per_reviewer"]["investigator"]["block"]
        )

        conn = db.connect()
        try:
            loaded = conn.execute(
                "SELECT reviewer FROM loaded WHERE run_id = ? AND rule_id = 'r-sec'",
                (res["run_id"],),
            ).fetchall()
            assert {r["reviewer"] for r in loaded} == {"*", "verifier"}
        finally:
            conn.close()

    def test_files_from_exceeding_max_files_bytes_degrades_unavailable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _set_env(monkeypatch, tmp_path)

        def _loader(*, fetch: bool = True) -> LoadResult:
            _ = fetch
            return LoadResult(
                sha="1" * 40,
                fetched=False,
                fetch_error=None,
                active=(_make_rule("r-sec", reviewers=("security",)),),
                candidates=(),
                retired=(),
                rejected=(),
            )

        oversized_bytes = b"a" * (MAX_FILES_BYTES + 1)
        res_stdin = select_rules(
            skill="pr-review",
            files_from="-",
            reviewers=["Security"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
            stdin_stream=io.BytesIO(oversized_bytes),
        )
        assert res_stdin["status"] == "unavailable"
        assert res_stdin["run_id"] is not None
        assert res_stdin["banner"].startswith("rules: unavailable (")

        oversized_file = tmp_path / "oversized_files.txt"
        oversized_file.write_bytes(oversized_bytes)
        res_file = select_rules(
            skill="pr-review",
            files_from=oversized_file,
            reviewers=["Security"],
            repo="org/app",
            repo_path=tmp_path,
            rules_loader=_loader,
        )
        assert res_file["status"] == "unavailable"
        assert res_file["run_id"] is not None
        assert res_file["banner"].startswith("rules: unavailable (")

    def test_cli_subprocess_select_no_fetch_json(
        self, tmp_path: Path, rules_repo: RulesRepo, init_git_repo: GitRepoFactory
    ) -> None:
        rules_repo.commit_file(
            "rules/r-helm-image-param.yaml",
            _rule_yaml(
                "r-helm-image-param",
                category="architecture",
                statement="Flag Helm templates that hard-code image tags",
                globs=["charts/**/templates/**"],
                reviewers=["code-quality"],
            ),
        )
        checkout = tmp_path / "app-checkout"
        init_git_repo(checkout, remote_origin="git@github.com:org/app.git")
        files_list = tmp_path / "changed.txt"
        files_list.write_text("charts/demo/templates/deploy.yaml\n", encoding="utf-8")

        store_dir = tmp_path / "subproc-store"
        env = os.environ.copy()
        env.update(
            {
                "REVIEW_RULES_DB": str(store_dir / "review.db"),
                "REVIEW_RULES_CONFIG": str(store_dir / "config.toml"),
                "REVIEW_RULES_SPOOL": str(store_dir / "spool.jsonl"),
                "REVIEW_RULES_REPO": str(rules_repo.path),
            }
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "review_rules.cli",
                "select",
                "--skill",
                "pr-review",
                "--files-from",
                str(files_list),
                "--reviewer",
                "Code Quality",
                "--repo-path",
                str(checkout),
                "--no-fetch",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["status"] == "ok"
        assert payload["fetched"] is False
        assert "(fetch failed:" not in payload["banner"]
        assert payload["per_reviewer"]["Code Quality"]["rule_ids"] == ["r-helm-image-param"]
        assert payload["verifier"]["rule_ids"] == ["r-helm-image-param"]

        # Verify DB persisted cleanly
        conn = sqlite3.connect(store_dir / "review.db")
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM loaded WHERE run_id = ?", (payload["run_id"],)
            ).fetchone()[0]
            assert count == 2
        finally:
            conn.close()
