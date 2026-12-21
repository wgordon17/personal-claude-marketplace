#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# ///
"""Create a GitHub-signed commit on a new branch via GraphQL createCommitOnBranch.

Used by automated sync workflows (sync-token-efficiency.yml, sync-drawio-skill.yml)
so bot-authored commits receive a verified GitHub ``web-flow`` signature without
storing a private GPG/SSH signing key in repository secrets.

Flow:
1. Validate inputs and read/base64-encode all ``--add`` files locally.
2. Create the remote branch ref at ``--base-sha`` via REST
   ``POST /repos/{owner}/{repo}/git/refs``.
3. Commit additions/deletions via GraphQL ``createCommitOnBranch`` (which signs
   the commit server-side with GitHub's key) and verify the returned signature.
4. If step 3 fails, delete the newly created remote branch ref on a best-effort
   basis so failed runs do not leave orphaned branches behind.

Note on GitHub Actions CI triggers: ``pull_request`` workflow runs on PRs opened
with the default ``GITHUB_TOKEN`` are created in an approval-required state. A
user with write access starts them via "Approve workflows to run" on the PR;
running CI without approval requires a GitHub App token or PAT.
See https://docs.github.com/en/actions/concepts/security/github_token
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
INVALID_BRANCH_CHARS_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")

CREATE_COMMIT_MUTATION = """
mutation CreateSignedCommit($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit {
      oid
      signature {
        isValid
        state
        wasSignedByGitHub
      }
    }
  }
}
""".strip()


class SignedCommitError(RuntimeError):
    """Raised when input validation or a GitHub API call fails."""


def validate_repo(repo: str) -> str:
    if not REPO_RE.fullmatch(repo):
        raise SignedCommitError(f"Invalid --repo {repo!r}: expected 'owner/name'")
    _, name = repo.split("/", 1)
    if name in (".", ".."):
        raise SignedCommitError(f"Invalid --repo {repo!r}: expected 'owner/name'")
    return repo


def validate_branch(branch: str) -> str:
    if not branch:
        raise SignedCommitError("Invalid --branch: must not be empty")
    if branch.startswith("refs/"):
        raise SignedCommitError(
            f"Invalid --branch {branch!r}: pass the short branch name without 'refs/heads/'"
        )
    if (
        branch.startswith(("/", "-", "."))
        or branch.endswith(("/", ".", ".lock"))
        or "//" in branch
        or ".." in branch
        or "@{" in branch
        or INVALID_BRANCH_CHARS_RE.search(branch)
    ):
        raise SignedCommitError(f"Invalid --branch {branch!r}: not a valid git branch name")
    return branch


def validate_sha(sha: str) -> str:
    if not SHA_RE.fullmatch(sha):
        raise SignedCommitError(f"Invalid --base-sha {sha!r}: expected 40 lowercase hex characters")
    return sha


def validate_headline(headline: str) -> str:
    if not headline.strip():
        raise SignedCommitError("Invalid --headline: must not be empty")
    if "\n" in headline or "\r" in headline:
        raise SignedCommitError("Invalid --headline: must be a single line")
    return headline


def normalize_repo_path(raw_path: str) -> str:
    if not raw_path or raw_path.startswith("/") or "\\" in raw_path:
        raise SignedCommitError(f"Invalid repo-relative path: {raw_path!r}")
    parts = raw_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SignedCommitError(f"Invalid repo-relative path: {raw_path!r}")
    return "/".join(parts)


def build_file_changes(
    repo_root: Path,
    add_paths: list[str],
    delete_paths: list[str],
) -> dict[str, list[dict[str, str]]]:
    if not add_paths and not delete_paths:
        raise SignedCommitError("At least one --add or --delete path is required")

    resolved_root = repo_root.resolve()
    seen: set[str] = set()
    additions: list[dict[str, str]] = []
    deletions: list[dict[str, str]] = []

    for raw_path in add_paths:
        rel_path = normalize_repo_path(raw_path)
        if rel_path in seen:
            raise SignedCommitError(f"Duplicate path in file changes: {rel_path!r}")
        seen.add(rel_path)

        candidate = resolved_root / rel_path
        resolved_candidate = candidate.resolve()
        try:
            resolved_candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise SignedCommitError(f"Path escapes repository root: {rel_path!r}") from exc
        if not resolved_candidate.is_file():
            raise SignedCommitError(
                f"File to add does not exist or is not a regular file: {rel_path!r}"
            )

        encoded = base64.b64encode(resolved_candidate.read_bytes()).decode("ascii")
        additions.append({"path": rel_path, "contents": encoded})

    for raw_path in delete_paths:
        rel_path = normalize_repo_path(raw_path)
        if rel_path in seen:
            raise SignedCommitError(f"Duplicate path in file changes: {rel_path!r}")
        seen.add(rel_path)
        deletions.append({"path": rel_path})

    file_changes: dict[str, list[dict[str, str]]] = {}
    if additions:
        file_changes["additions"] = additions
    if deletions:
        file_changes["deletions"] = deletions
    return file_changes


def build_graphql_payload(
    *,
    repo: str,
    branch: str,
    base_sha: str,
    headline: str,
    body: str | None,
    file_changes: dict[str, list[dict[str, str]]],
) -> dict[str, Any]:
    message: dict[str, str] = {"headline": headline}
    if body:
        message["body"] = body

    return {
        "query": CREATE_COMMIT_MUTATION,
        "variables": {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": repo,
                    "branchName": branch,
                },
                "expectedHeadOid": base_sha,
                "message": message,
                "fileChanges": file_changes,
            }
        },
    }


def _run_gh_json(args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    input_text = json.dumps(payload) if payload is not None else None
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (
            result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
        )
        raise SignedCommitError(f"gh {' '.join(args[:4])} failed: {detail}")

    stdout = result.stdout.strip()
    if not stdout:
        return {}
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise SignedCommitError(f"Invalid JSON from gh: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SignedCommitError(f"Unexpected JSON response type from gh: {type(parsed).__name__}")
    return parsed


def _delete_branch_ref_best_effort(repo: str, branch: str) -> None:
    encoded_branch = quote(branch, safe="/")
    result = subprocess.run(
        ["gh", "api", "--method", "DELETE", f"repos/{repo}/git/refs/heads/{encoded_branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        print(
            f"::warning::Failed to clean up branch {branch!r} after commit error: {detail}",
            file=sys.stderr,
        )


def parse_commit_response(response: dict[str, Any]) -> str:
    errors = response.get("errors")
    if errors:
        messages = [
            err.get("message", str(err)) if isinstance(err, dict) else str(err) for err in errors
        ]
        raise SignedCommitError(
            f"GraphQL createCommitOnBranch returned errors: {'; '.join(messages)}"
        )

    data = response.get("data")
    mutation_payload = data.get("createCommitOnBranch") if isinstance(data, dict) else None
    commit = mutation_payload.get("commit") if isinstance(mutation_payload, dict) else None
    if not isinstance(commit, dict):
        raise SignedCommitError("GraphQL createCommitOnBranch response missing commit object")

    oid = commit.get("oid")
    if not isinstance(oid, str) or not SHA_RE.fullmatch(oid):
        raise SignedCommitError(
            f"GraphQL createCommitOnBranch returned invalid commit oid: {oid!r}"
        )

    signature = commit.get("signature")
    if not isinstance(signature, dict):
        raise SignedCommitError(
            f"Commit {oid} was created without a signature object; refusing to treat as signed"
        )
    if signature.get("isValid") is not True or signature.get("wasSignedByGitHub") is not True:
        raise SignedCommitError(
            f"Commit {oid} signature is not a valid GitHub signature: {signature!r}"
        )

    return oid


def create_signed_commit(
    *,
    repo: str,
    branch: str,
    base_sha: str,
    headline: str,
    body: str | None = None,
    add_paths: list[str] | None = None,
    delete_paths: list[str] | None = None,
    repo_root: Path | None = None,
) -> str:
    repo = validate_repo(repo)
    branch = validate_branch(branch)
    base_sha = validate_sha(base_sha)
    headline = validate_headline(headline)

    root = repo_root if repo_root is not None else Path.cwd()
    file_changes = build_file_changes(root, add_paths or [], delete_paths or [])
    graphql_payload = build_graphql_payload(
        repo=repo,
        branch=branch,
        base_sha=base_sha,
        headline=headline,
        body=body,
        file_changes=file_changes,
    )

    _run_gh_json(
        ["api", "--method", "POST", f"repos/{repo}/git/refs", "--input", "-"],
        {"ref": f"refs/heads/{branch}", "sha": base_sha},
    )

    try:
        response = _run_gh_json(["api", "graphql", "--input", "-"], graphql_payload)
        return parse_commit_response(response)
    except Exception:
        _delete_branch_ref_best_effort(repo, branch)
        raise


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create a branch and GitHub-signed commit via GraphQL createCommitOnBranch."
    )
    parser.add_argument("--repo", required=True, help="Repository in owner/name format")
    parser.add_argument("--branch", required=True, help="New branch name (without refs/heads/)")
    parser.add_argument("--base-sha", required=True, help="40-character base commit SHA")
    parser.add_argument("--headline", required=True, help="Single-line commit message subject")
    parser.add_argument("--body", default=None, help="Optional commit message body")
    parser.add_argument(
        "--add",
        action="append",
        default=[],
        metavar="PATH",
        help="Repo-relative file path to add or update (repeatable)",
    )
    parser.add_argument(
        "--delete",
        action="append",
        default=[],
        metavar="PATH",
        help="Repo-relative file path to delete (repeatable)",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to current working directory)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        oid = create_signed_commit(
            repo=args.repo,
            branch=args.branch,
            base_sha=args.base_sha,
            headline=args.headline,
            body=args.body,
            add_paths=args.add,
            delete_paths=args.delete,
            repo_root=args.repo_root,
        )
    except SignedCommitError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(oid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
