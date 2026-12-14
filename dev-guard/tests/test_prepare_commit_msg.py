"""Tests that merge-conflict markers are caught by the hook and across the repository.

The hook (git-tools/git-hooks/prepare-commit-msg.sh) only protects machines that install it.
The repository scan runs in CI, so it also covers commits made without the hook.
"""

import hashlib
import os
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]
HOOK = REPO_ROOT / "git-tools" / "git-hooks" / "prepare-commit-msg.sh"
CONFLICT = "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> other\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A feature-branch repo with one commit and an isolated HOME and git config."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("GIT_REFLOG_ACTION", raising=False)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    git(repo_dir, "init", "-q", "-b", "feat/work")
    git(repo_dir, "config", "user.email", "dev@example.com")
    git(repo_dir, "config", "user.name", "Dev Example")
    (repo_dir / "kept.txt").write_text("clean\n")
    (repo_dir / "removed.txt").write_text("clean\n")
    git(repo_dir, "add", "kept.txt", "removed.txt")
    git(repo_dir, "commit", "-q", "-m", "feat: adds files")
    return repo_dir


def git(repo_dir: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def find_conflict_markers(repo_dir: Path) -> list[str]:
    """Return `file:line:text` for every conflict marker in the repo's tracked files."""
    res = subprocess.run(
        ["git", "grep", "-nIE", r"^(<<<<<<<|>>>>>>>|\|\|\|\|\|\|\|) "],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    # git grep exits 0 on a match and 1 on no match; anything else means the scan did not run.
    assert res.returncode in (0, 1), f"git grep failed: {res.stderr}"
    return res.stdout.splitlines()


def run_hook(repo_dir: Path) -> subprocess.CompletedProcess[str]:
    """Run the hook as if pre-commit had just passed (a fresh marker exists)."""
    root = git(repo_dir, "rev-parse", "--show-toplevel")
    marker_name = hashlib.sha256(f"{root}\n".encode()).hexdigest()[:16]
    marker = Path(os.environ["HOME"]) / ".cache" / "hook-checks" / f"{marker_name}.mark"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{int(time.time())}|unknown\n")
    message = repo_dir / ".git" / "COMMIT_EDITMSG"
    message.write_text("feat: adds thing\n")
    return subprocess.run(
        [str(HOOK), str(message)], cwd=repo_dir, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("delete_file", [False, True])
def test_conflict_markers_block_commit(repo: Path, delete_file: bool) -> None:
    """Markers are caught, including when the same commit deletes another file."""
    (repo / "kept.txt").write_text(CONFLICT)
    git(repo, "add", "kept.txt")
    if delete_file:
        git(repo, "rm", "-q", "removed.txt")
    res = run_hook(repo)
    assert res.returncode == 1
    assert "Unresolved merge conflicts detected" in res.stderr
    assert "  - kept.txt" in res.stderr


def test_scan_finds_committed_markers(repo: Path) -> None:
    """The repository scan sees markers that reached a commit without the hook."""
    assert find_conflict_markers(repo) == []
    (repo / "kept.txt").write_text(CONFLICT)
    git(repo, "rm", "-q", "removed.txt")
    git(repo, "commit", "-q", "-am", "feat: adds conflict")
    assert find_conflict_markers(repo) == ["kept.txt:1:<<<<<<< HEAD", "kept.txt:5:>>>>>>> other"]


def test_repository_has_no_conflict_markers() -> None:
    markers = find_conflict_markers(REPO_ROOT)
    assert not markers, "Unresolved merge conflict markers:\n" + "\n".join(markers)


@pytest.mark.parametrize("delete_file", [False, True])
def test_clean_changes_pass(repo: Path, delete_file: bool) -> None:
    (repo / "kept.txt").write_text("still clean\n")
    git(repo, "add", "kept.txt")
    if delete_file:
        git(repo, "rm", "-q", "removed.txt")
    res = run_hook(repo)
    assert res.returncode == 0, res.stderr
