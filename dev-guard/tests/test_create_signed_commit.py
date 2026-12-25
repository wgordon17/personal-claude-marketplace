"""Unit and black-box subprocess tests for .github/scripts/create_signed_commit.py
and workflow contract checks for sync-token-efficiency.yml and sync-drawio-skill.yml.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).parent.parent.parent
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "create_signed_commit.py"
SYNC_WORKFLOWS = [
    REPO_ROOT / ".github" / "workflows" / "sync-token-efficiency.yml",
    REPO_ROOT / ".github" / "workflows" / "sync-drawio-skill.yml",
]

BASE_SHA = "a" * 40
COMMIT_OID = "b" * 40


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("create_signed_commit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MOD = _load_module()

_FAKE_GH = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log_path = Path(os.environ["FAKE_GH_LOG"])
stdin_data = sys.stdin.read()
entry = {"args": sys.argv[1:], "stdin": stdin_data}
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

mode = os.environ.get("FAKE_GH_MODE", "ok")
args = sys.argv[1:]

if args[:3] == ["api", "--method", "POST"]:
    if mode == "fail_ref":
        sys.stderr.write("422 Reference already exists\\n")
        sys.exit(1)
    print(json.dumps({"ref": "refs/heads/chore/test", "object": {"sha": "a" * 40}}))
    sys.exit(0)

if args[:2] == ["api", "graphql"]:
    if mode == "fail_graphql_cli":
        sys.stderr.write("HTTP 500 Internal Server Error\\n")
        sys.exit(1)
    if mode == "fail_graphql_errors":
        print(json.dumps({"errors": [{"message": "Expected head oid mismatch"}]}))
        sys.exit(0)
    if mode == "fail_unsigned":
        print(
            json.dumps(
                {
                    "data": {
                        "createCommitOnBranch": {
                            "commit": {
                                "oid": "b" * 40,
                                "signature": {
                                    "isValid": False,
                                    "state": "UNSIGNED",
                                    "wasSignedByGitHub": False,
                                },
                            }
                        }
                    }
                }
            )
        )
        sys.exit(0)
    if mode == "fail_null_data":
        print(json.dumps({"data": None}))
        sys.exit(0)
    if mode == "fail_no_signature":
        print(
            json.dumps(
                {
                    "data": {
                        "createCommitOnBranch": {
                            "commit": {"oid": "b" * 40, "signature": None}
                        }
                    }
                }
            )
        )
        sys.exit(0)
    print(
        json.dumps(
            {
                "data": {
                    "createCommitOnBranch": {
                        "commit": {
                            "oid": "b" * 40,
                            "signature": {
                                "isValid": True,
                                "state": "VALID",
                                "wasSignedByGitHub": True,
                            },
                        }
                    }
                }
            }
        )
    )
    sys.exit(0)

if args[:3] == ["api", "--method", "DELETE"]:
    if os.environ.get("FAKE_GH_DELETE_FAIL") == "1":
        sys.stderr.write("404 Not Found\\n")
        sys.exit(1)
    sys.exit(0)

if args[:2] == ["pr", "create"]:
    sys.exit(1 if mode == "fail_pr" else 0)

sys.stderr.write(f"Unexpected gh invocation: {args}\\n")
sys.exit(2)
"""


def _fake_gh_env(tmp_path: Path, mode: str) -> tuple[dict[str, str], Path]:
    """Install the fake gh and return an environment using it plus its call log path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(_FAKE_GH, encoding="utf-8")
    fake_gh.chmod(0o755)

    log_file = tmp_path / "gh_calls.jsonl"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_GH_LOG": str(log_file),
        "FAKE_GH_MODE": mode,
    }
    return env, log_file


def _read_calls(log_file: Path) -> list[dict[str, Any]]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


def _run_cli(
    args: list[str],
    tmp_path: Path,
    *,
    mode: str = "ok",
    delete_fail: bool = False,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    env, log_file = _fake_gh_env(tmp_path, mode)
    env["FAKE_GH_DELETE_FAIL"] = "1" if delete_fail else "0"
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    return result, _read_calls(log_file)


def _cli_args(tmp_path: Path, *, add: str = "a.txt") -> list[str]:
    """Create a repo containing only a.txt and return CLI args that add one path."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x", encoding="utf-8")
    return [
        *("--repo", "owner/repo"),
        *("--branch", "chore/test"),
        *("--base-sha", BASE_SHA),
        *("--headline", "chore: test"),
        *("--add", add),
        *("--repo-root", str(repo)),
    ]


class TestValidation:
    @pytest.mark.parametrize(
        "bad_repo",
        [
            "",
            "noslash",
            "a/b/c",
            "../evil",
            "owner/.",
            "owner/..",
            "owner/repo with space",
            "owner/repo?x=1",
        ],
    )
    def test_rejects_invalid_repo(self, bad_repo: str) -> None:
        with pytest.raises(MOD.SignedCommitError, match="--repo"):
            MOD.validate_repo(bad_repo)

    @pytest.mark.parametrize(
        "bad_branch",
        [
            "",
            "refs/heads/main",
            "/leading-slash",
            "-leading-dash",
            "trailing-slash/",
            "has..dots",
            "has space",
            "has~tilde",
            "ends.lock",
            "has//double",
            "has@{reflog}",
        ],
    )
    def test_rejects_invalid_branch(self, bad_branch: str) -> None:
        with pytest.raises(MOD.SignedCommitError, match="--branch"):
            MOD.validate_branch(bad_branch)

    @pytest.mark.parametrize("bad_sha", ["", "abc123", "A" * 40, "g" * 40, "a" * 39, "a" * 41])
    def test_rejects_invalid_sha(self, bad_sha: str) -> None:
        with pytest.raises(MOD.SignedCommitError, match="--base-sha"):
            MOD.validate_sha(bad_sha)

    @pytest.mark.parametrize("bad_headline", ["", "   ", "line1\nline2", "line1\rline2"])
    def test_rejects_invalid_headline(self, bad_headline: str) -> None:
        with pytest.raises(MOD.SignedCommitError, match="--headline"):
            MOD.validate_headline(bad_headline)

    def test_rejects_empty_file_changes(self, tmp_path: Path) -> None:
        with pytest.raises(MOD.SignedCommitError, match="At least one"):
            MOD.build_file_changes(tmp_path, [], [])

    def test_rejects_duplicate_paths(self, tmp_path: Path) -> None:
        f = tmp_path / "a.txt"
        f.write_text("hi", encoding="utf-8")
        with pytest.raises(MOD.SignedCommitError, match="Duplicate"):
            MOD.build_file_changes(tmp_path, ["a.txt"], ["a.txt"])

    @pytest.mark.parametrize("bad_path", ["", "/abs/path", "../outside", "a/../b", "a\\b", "./a"])
    def test_rejects_invalid_repo_paths(self, tmp_path: Path, bad_path: str) -> None:
        with pytest.raises(MOD.SignedCommitError, match="Invalid repo-relative path"):
            MOD.build_file_changes(tmp_path, [bad_path], [])

    def test_rejects_symlink_escaping_repo_root(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "secret.txt"
        outside.write_text("secret", encoding="utf-8")
        link = repo / "escape.txt"
        link.symlink_to(outside)

        with pytest.raises(MOD.SignedCommitError, match="escapes repository root"):
            MOD.build_file_changes(repo, ["escape.txt"], [])

    def test_encodes_binary_and_deletions(self, tmp_path: Path) -> None:
        raw_bytes = b"\x00\x01\xffhello"
        (tmp_path / "dir").mkdir()
        (tmp_path / "dir" / "bin.dat").write_bytes(raw_bytes)

        changes = MOD.build_file_changes(tmp_path, ["dir/bin.dat"], ["old/removed.txt"])
        assert changes == {
            "additions": [
                {
                    "path": "dir/bin.dat",
                    "contents": base64.b64encode(raw_bytes).decode("ascii"),
                }
            ],
            "deletions": [{"path": "old/removed.txt"}],
        }

    def test_payload_includes_non_empty_body_and_omits_empty_body(self) -> None:
        with_body = MOD.build_graphql_payload(
            repo="owner/repo",
            branch="chore/test",
            base_sha=BASE_SHA,
            headline="chore: subject",
            body="details here",
            file_changes={"deletions": [{"path": "old.txt"}]},
        )
        assert with_body["variables"]["input"]["message"] == {
            "headline": "chore: subject",
            "body": "details here",
        }

        empty_body = MOD.build_graphql_payload(
            repo="owner/repo",
            branch="chore/test",
            base_sha=BASE_SHA,
            headline="chore: subject",
            body="",
            file_changes={"deletions": [{"path": "old.txt"}]},
        )
        assert empty_body["variables"]["input"]["message"] == {"headline": "chore: subject"}


class TestResponseAndGhParsing:
    @pytest.mark.parametrize(
        "payload",
        [
            {"data": None},
            {"data": {"createCommitOnBranch": None}},
            {"data": {"createCommitOnBranch": {"commit": None}}},
            {"data": {}},
        ],
    )
    def test_parse_commit_response_rejects_null_or_missing_nested_fields(
        self, payload: dict[str, Any]
    ) -> None:
        with pytest.raises(MOD.SignedCommitError, match="missing commit object"):
            MOD.parse_commit_response(payload)

    @pytest.mark.parametrize("bad_oid", [None, 123, "abc123", "B" * 40])
    def test_parse_commit_response_rejects_invalid_oid(self, bad_oid: Any) -> None:
        payload = {
            "data": {
                "createCommitOnBranch": {
                    "commit": {
                        "oid": bad_oid,
                        "signature": {"isValid": True, "wasSignedByGitHub": True},
                    }
                }
            }
        }
        with pytest.raises(MOD.SignedCommitError, match="invalid commit oid"):
            MOD.parse_commit_response(payload)

    @pytest.mark.parametrize(
        "sig",
        [
            {"isValid": True, "wasSignedByGitHub": False},
            {"isValid": False, "wasSignedByGitHub": True},
        ],
    )
    def test_parse_commit_response_rejects_partial_signature_flags(
        self, sig: dict[str, Any]
    ) -> None:
        payload = {
            "data": {"createCommitOnBranch": {"commit": {"oid": COMMIT_OID, "signature": sig}}}
        }
        with pytest.raises(MOD.SignedCommitError, match="not a valid GitHub signature"):
            MOD.parse_commit_response(payload)

    def test_parse_commit_response_handles_non_dict_graphql_errors(self) -> None:
        with pytest.raises(MOD.SignedCommitError, match="plain message"):
            MOD.parse_commit_response({"errors": ["plain message"]})

    def test_run_gh_json_handles_empty_stdout_and_bad_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fake_run(stdout: str):
            return lambda *a, **kw: subprocess.CompletedProcess(
                args=["gh"], returncode=0, stdout=stdout, stderr=""
            )

        monkeypatch.setattr(MOD.subprocess, "run", _fake_run(""))
        assert MOD._run_gh_json(["api", "test"]) == {}

        monkeypatch.setattr(MOD.subprocess, "run", _fake_run("not-json"))
        with pytest.raises(MOD.SignedCommitError, match="Invalid JSON"):
            MOD._run_gh_json(["api", "test"])

        monkeypatch.setattr(MOD.subprocess, "run", _fake_run("[]"))
        with pytest.raises(MOD.SignedCommitError, match="Unexpected JSON response type"):
            MOD._run_gh_json(["api", "test"])


class TestCliEndToEnd:
    def test_creates_branch_and_signed_commit(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "dev-guard").mkdir()
        (repo / "dev-guard" / "UPSTREAM.md").write_text("synced content\n", encoding="utf-8")

        result, calls = _run_cli(
            [
                "--repo",
                "wgordon17/personal-claude-marketplace",
                "--branch",
                "chore/sync-token-efficiency-20261221-12345",
                "--base-sha",
                BASE_SHA,
                "--headline",
                "chore(dev-guard): syncs upstream token-efficiency ruleset to v1.74.3",
                "--add",
                "dev-guard/UPSTREAM.md",
                "--delete",
                "obsolete.md",
                "--repo-root",
                str(repo),
            ],
            tmp_path,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == COMMIT_OID
        assert len(calls) == 2

        ref_call = calls[0]
        assert ref_call["args"] == [
            "api",
            "--method",
            "POST",
            "repos/wgordon17/personal-claude-marketplace/git/refs",
            "--input",
            "-",
        ]
        assert json.loads(str(ref_call["stdin"])) == {
            "ref": "refs/heads/chore/sync-token-efficiency-20261221-12345",
            "sha": BASE_SHA,
        }

        gql_call = calls[1]
        assert gql_call["args"] == ["api", "graphql", "--input", "-"]
        gql_body = json.loads(str(gql_call["stdin"]))
        assert "createCommitOnBranch" in gql_body["query"]
        gql_input = gql_body["variables"]["input"]
        assert gql_input["branch"] == {
            "repositoryNameWithOwner": "wgordon17/personal-claude-marketplace",
            "branchName": "chore/sync-token-efficiency-20261221-12345",
        }
        assert gql_input["expectedHeadOid"] == BASE_SHA
        assert gql_input["message"] == {
            "headline": "chore(dev-guard): syncs upstream token-efficiency ruleset to v1.74.3"
        }
        assert gql_input["fileChanges"] == {
            "additions": [
                {
                    "path": "dev-guard/UPSTREAM.md",
                    "contents": base64.b64encode(b"synced content\n").decode("ascii"),
                }
            ],
            "deletions": [{"path": "obsolete.md"}],
        }

    def test_missing_local_file_aborts_before_calling_gh(self, tmp_path: Path) -> None:
        result, calls = _run_cli(
            _cli_args(tmp_path, add="does-not-exist.md"),
            tmp_path,
        )

        assert result.returncode == 1
        assert "does not exist" in result.stderr
        assert calls == []

    def test_ref_creation_failure_does_not_call_graphql_or_delete(self, tmp_path: Path) -> None:
        result, calls = _run_cli(
            _cli_args(tmp_path),
            tmp_path,
            mode="fail_ref",
        )

        assert result.returncode == 1
        assert "gh api --method POST repos/owner/repo/git/refs failed: 422" in result.stderr
        assert len(calls) == 1
        assert calls[0]["args"][:3] == ["api", "--method", "POST"]

    @pytest.mark.parametrize(
        "failure_mode",
        [
            "fail_graphql_cli",
            "fail_graphql_errors",
            "fail_null_data",
            "fail_unsigned",
            "fail_no_signature",
        ],
    )
    def test_graphql_or_signature_failure_cleans_up_branch(
        self, tmp_path: Path, failure_mode: str
    ) -> None:
        result, calls = _run_cli(
            _cli_args(tmp_path),
            tmp_path,
            mode=failure_mode,
        )

        assert result.returncode == 1
        assert "::error::" in result.stderr
        assert len(calls) == 3
        assert calls[0]["args"][:3] == ["api", "--method", "POST"]
        assert calls[1]["args"][:2] == ["api", "graphql"]
        assert calls[2]["args"] == [
            "api",
            "--method",
            "DELETE",
            "repos/owner/repo/git/refs/heads/chore/test",
        ]

    def test_cleanup_delete_failure_warns_without_masking_original_error(
        self, tmp_path: Path
    ) -> None:
        result, calls = _run_cli(
            _cli_args(tmp_path),
            tmp_path,
            mode="fail_graphql_errors",
            delete_fail=True,
        )

        assert result.returncode == 1
        assert "::warning::Failed to clean up branch" in result.stderr
        assert "::error::GraphQL createCommitOnBranch returned errors" in result.stderr
        assert len(calls) == 3


COMMIT_STEP = "Create branch and signed commit"
PR_STEP = "Create draft PR"


def _load_sync_job(workflow_name: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    path = REPO_ROOT / ".github" / "workflows" / workflow_name
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    job = workflow["jobs"]["sync"]
    return workflow, {s["name"]: s for s in job["steps"] if "name" in s}


def _run_sync_steps(
    workflow_name: str, step_names: list[str], tmp_path: Path, *, mode: str = "ok"
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """Run workflow steps under ``bash -e`` in the real repo with gh and git faked.

    Step env expressions resolve only against outputs that earlier steps wrote,
    so a missing or misnamed output raises KeyError.
    """
    env, log_file = _fake_gh_env(tmp_path, mode)
    fake_git = tmp_path / "bin" / "git"
    fake_git.write_text(f"#!/bin/sh\n[ \"$*\" = 'rev-parse HEAD' ] && echo {BASE_SHA}\n")
    fake_git.chmod(0o755)

    workflow, steps = _load_sync_job(workflow_name)
    env |= workflow.get("env", {})
    env |= {
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_RUN_ID": "12345",
        "RUNNER_TEMP": str(tmp_path),
    }
    outputs = {
        "secrets.GITHUB_TOKEN": "fake-token",
        "steps.diff.outputs.old_sha": "c" * 40,
        "steps.resolve.outputs.sha": "d" * 40,
        "steps.ruledrift.outputs.rule_count_changed": "false",
        "steps.ruledrift.outputs.old_count": "5",
        "steps.ruledrift.outputs.new_count": "5",
    }

    for name in step_names:
        step = steps[name]
        output_file = tmp_path / "github_output"
        output_file.write_text("", encoding="utf-8")
        step_env = {
            key: re.sub(r"\$\{\{ (\S+) \}\}", lambda m: outputs[m[1]], value)
            for key, value in step.get("env", {}).items()
        }
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=REPO_ROOT,
            env={**env, **step_env, "GITHUB_OUTPUT": str(output_file)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            break
        for line in output_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            outputs[f"steps.{step['id']}.outputs.{key}"] = value
    return result, _read_calls(log_file)


SYNC_CASES = [
    pytest.param(
        "sync-token-efficiency.yml",
        ["Construct PR body", COMMIT_STEP, PR_STEP],
        "dev-guard",
        "chore(dev-guard): syncs upstream token-efficiency ruleset to v",
        ["dev-guard/references/token-efficiency.md"],
        id="token-efficiency",
    ),
    pytest.param(
        "sync-drawio-skill.yml",
        [COMMIT_STEP, PR_STEP],
        "drawio",
        "chore(drawio): syncs upstream skill files to v",
        [
            "drawio/skills/drawio/SKILL.md",
            "drawio/skills/drawio/scripts/find-shapes.js",
            "drawio/skills/drawio/scripts/mermaid-to-drawio.js",
            "drawio/skills/drawio/mermaid-reference.md",
            "drawio/skills/drawio/xml-essentials.md",
            "drawio/skills/drawio/xml-reference.md",
        ],
        id="drawio",
    ),
]


class TestSyncWorkflowContracts:
    @pytest.mark.parametrize("workflow_path", SYNC_WORKFLOWS, ids=lambda p: p.name)
    def test_sync_workflow_uses_signed_commit_helper_not_local_git_commit(
        self, workflow_path: Path
    ) -> None:
        content = workflow_path.read_text(encoding="utf-8")
        assert ".github/scripts/create_signed_commit.py" in content
        assert "git commit" not in content
        assert "git push" not in content

        workflow = yaml.safe_load(content)
        steps = workflow["jobs"]["sync"]["steps"]
        commit_step = next(s for s in steps if s.get("name") == "Create branch and signed commit")
        pr_step = next(s for s in steps if s.get("name") == "Create draft PR")

        assert commit_step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
        assert ".github/scripts/create_signed_commit.py" in commit_step["run"]
        assert pr_step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
        assert "gh api --method DELETE" in pr_step["run"]

    @pytest.mark.parametrize("workflow_path", SYNC_WORKFLOWS, ids=lambda p: p.name)
    def test_atlas_is_regenerated_between_version_bump_and_commit(
        self, workflow_path: Path
    ) -> None:
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["sync"]["steps"]
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
        assert checkout["with"]["persist-credentials"] is False
        script = "\n".join(s.get("run", "") for s in steps)
        bump = script.index("skillsaw_custom_rules.py --bump-plugin")
        generate = script.index("uv run .claude/commands/generate-atlas.py")
        assert (
            bump
            < generate
            < script.index("create_signed_commit.py")
            < script.index("--add ATLAS.md")
        )

    @pytest.mark.parametrize("workflow_path", SYNC_WORKFLOWS, ids=lambda p: p.name)
    def test_sync_steps_are_gated_on_changes_and_can_write(self, workflow_path: Path) -> None:
        workflow, steps = _load_sync_job(workflow_path.name)
        for name in (COMMIT_STEP, PR_STEP):
            assert steps[name]["if"] == "steps.diff.outputs.changed == 'true'"
        permissions = workflow["jobs"]["sync"]["permissions"]
        assert permissions["contents"] == "write"
        assert permissions["pull-requests"] == "write"

    @pytest.mark.parametrize(
        ("workflow_name", "step_names", "plugin", "title_prefix", "vendored"), SYNC_CASES
    )
    def test_sync_steps_commit_all_files_and_open_pr_from_new_branch(
        self,
        tmp_path: Path,
        workflow_name: str,
        step_names: list[str],
        plugin: str,
        title_prefix: str,
        vendored: list[str],
    ) -> None:
        result, calls = _run_sync_steps(workflow_name, step_names, tmp_path)
        assert result.returncode == 0, result.stderr

        manifest = json.loads((REPO_ROOT / plugin / "plugin.json").read_text(encoding="utf-8"))
        title = title_prefix + manifest["version"]

        ref_call, commit_call, pr_call = calls
        assert ref_call["args"][3] == "repos/owner/repo/git/refs"
        ref = json.loads(ref_call["stdin"])
        assert ref["sha"] == BASE_SHA
        branch = ref["ref"].removeprefix("refs/heads/")
        assert re.fullmatch(r"chore/sync-[a-z-]+-\d{8}-12345", branch)

        commit = json.loads(commit_call["stdin"])["variables"]["input"]
        assert commit["branch"] == {"repositoryNameWithOwner": "owner/repo", "branchName": branch}
        assert commit["expectedHeadOid"] == BASE_SHA
        assert commit["message"]["headline"] == title
        assert {f["path"] for f in commit["fileChanges"]["additions"]} == {
            f"{plugin}/UPSTREAM.md",
            f"{plugin}/.claude-plugin/plugin.json",
            f"{plugin}/plugin.json",
            ".claude-plugin/marketplace.json",
            "ATLAS.md",
            *vendored,
        }

        pr_args = pr_call["args"]
        assert pr_args[:2] == ["pr", "create"]
        assert "--draft" in pr_args
        assert pr_args[pr_args.index("--head") + 1] == branch
        assert pr_args[pr_args.index("--base") + 1] == "main"
        assert pr_args[pr_args.index("--title") + 1] == title

    @pytest.mark.parametrize(
        ("workflow_name", "step_names"),
        [pytest.param(*case.values[:2], id=case.id) for case in SYNC_CASES],
    )
    def test_pr_creation_failure_deletes_branch_and_fails_step(
        self, tmp_path: Path, workflow_name: str, step_names: list[str]
    ) -> None:
        result, calls = _run_sync_steps(workflow_name, step_names, tmp_path, mode="fail_pr")
        assert result.returncode == 1
        ref = json.loads(calls[0]["stdin"])["ref"]
        assert calls[-1]["args"] == ["api", "--method", "DELETE", f"repos/owner/repo/git/{ref}"]
