"""Unit and black-box subprocess tests for .github/scripts/create_signed_commit.py
and workflow contract checks for sync-token-efficiency.yml and sync-drawio-skill.yml.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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
    if mode == "fail_delete_ignored":
        sys.stderr.write("404 Not Found\\n")
        sys.exit(1)
    sys.exit(0)

sys.stderr.write(f"Unexpected gh invocation: {args}\\n")
sys.exit(2)
"""


def _run_cli(
    args: list[str],
    tmp_path: Path,
    *,
    mode: str = "ok",
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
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
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    calls = (
        [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]
        if log_file.exists()
        else []
    )
    return result, calls


class TestValidation:
    @pytest.mark.parametrize(
        "bad_repo",
        ["", "noslash", "a/b/c", "../evil", "owner/repo with space", "owner/repo?x=1"],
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
        repo = tmp_path / "repo"
        repo.mkdir()

        result, calls = _run_cli(
            [
                "--repo",
                "owner/repo",
                "--branch",
                "chore/test",
                "--base-sha",
                BASE_SHA,
                "--headline",
                "chore: test",
                "--add",
                "does-not-exist.md",
                "--repo-root",
                str(repo),
            ],
            tmp_path,
        )

        assert result.returncode == 1
        assert "does not exist" in result.stderr
        assert calls == []

    def test_ref_creation_failure_does_not_call_graphql_or_delete(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "a.txt").write_text("x", encoding="utf-8")

        result, calls = _run_cli(
            [
                "--repo",
                "owner/repo",
                "--branch",
                "chore/test",
                "--base-sha",
                BASE_SHA,
                "--headline",
                "chore: test",
                "--add",
                "a.txt",
                "--repo-root",
                str(repo),
            ],
            tmp_path,
            mode="fail_ref",
        )

        assert result.returncode == 1
        assert len(calls) == 1
        assert calls[0]["args"][:3] == ["api", "--method", "POST"]

    @pytest.mark.parametrize(
        "failure_mode",
        ["fail_graphql_cli", "fail_graphql_errors", "fail_unsigned", "fail_no_signature"],
    )
    def test_graphql_or_signature_failure_cleans_up_branch(
        self, tmp_path: Path, failure_mode: str
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "a.txt").write_text("x", encoding="utf-8")

        result, calls = _run_cli(
            [
                "--repo",
                "owner/repo",
                "--branch",
                "chore/test-branch",
                "--base-sha",
                BASE_SHA,
                "--headline",
                "chore: test",
                "--add",
                "a.txt",
                "--repo-root",
                str(repo),
            ],
            tmp_path,
            mode=failure_mode,
        )

        assert result.returncode == 1
        assert len(calls) == 3
        assert calls[0]["args"][:3] == ["api", "--method", "POST"]
        assert calls[1]["args"][:2] == ["api", "graphql"]
        assert calls[2]["args"] == [
            "api",
            "--method",
            "DELETE",
            "repos/owner/repo/git/refs/heads/chore/test-branch",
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
