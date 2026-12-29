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
    """Return `file:line:text` for every conflict marker in the repo's tracked files.

    Markers shorter than 7 are matched only in files whose attributes set that size.
    """
    found = grep_markers(repo_dir, "7,")
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repo_dir, capture_output=True, check=True
    ).stdout
    attrs = subprocess.run(
        ["git", "check-attr", "-z", "--stdin", "conflict-marker-size"],
        cwd=repo_dir,
        input=tracked,
        capture_output=True,
        check=True,
    ).stdout.split(b"\0")
    for path, size in zip(attrs[0::3], attrs[2::3], strict=False):
        if size in (b"1", b"2", b"3", b"4", b"5", b"6"):
            found += grep_markers(repo_dir, f"{size.decode()},6", os.fsdecode(path))
    return found


def grep_markers(repo_dir: Path, length: str, *paths: str) -> list[str]:
    pattern = rf"^(<{{{length}}}|>{{{length}}}|\|{{{length}}}) "
    res = subprocess.run(
        ["git", "--literal-pathspecs", "grep", "-nIE", pattern, "--", *paths],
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


@pytest.mark.parametrize("name", ["with space.txt", "it's.txt", "caf\u00e9.txt", ":(top)x.txt"])
def test_conflict_markers_block_commit_for_unusual_names(repo: Path, name: str) -> None:
    """A staged name that needs quoting must not hide its markers, or another file's."""
    (repo / name).write_text(CONFLICT)
    (repo / "zz.txt").write_text(CONFLICT)
    git(repo, "add", "-A")
    res = run_hook(repo)
    assert res.returncode == 1
    assert "Unresolved merge conflicts detected" in res.stderr
    assert "  - zz.txt" in res.stderr
    assert res.stderr.count("  - ") == 2


@pytest.mark.parametrize(
    ("staged", "unstaged", "code"), [(CONFLICT, "clean\n", 1), ("still clean\n", CONFLICT, 0)]
)
def test_hook_checks_staged_content(repo: Path, staged: str, unstaged: str, code: int) -> None:
    """The hook judges what will be committed, not later edits in the working tree."""
    (repo / "kept.txt").write_text(staged)
    git(repo, "add", "kept.txt")
    (repo / "kept.txt").write_text(unstaged)
    res = run_hook(repo)
    assert res.returncode == code, res.stderr


def set_marker_size(repo_dir: Path, marker_size: int) -> None:
    (repo_dir / ".gitattributes").write_text(f"kept.txt conflict-marker-size={marker_size}\n")
    git(repo_dir, "add", ".gitattributes")
    git(repo_dir, "commit", "-q", "-m", "chore: sets marker size")


def assert_kept_conflict_caught(repo_dir: Path) -> None:
    git(repo_dir, "add", "kept.txt")
    git(repo_dir, "rm", "-q", "removed.txt")
    res = run_hook(repo_dir)
    assert res.returncode == 1
    assert "  - kept.txt" in res.stderr
    assert len(find_conflict_markers(repo_dir)) == 2


@pytest.mark.parametrize("marker_size", [1, 3, 7, 12])
def test_git_generated_markers_are_caught(repo: Path, marker_size: int) -> None:
    """Checkout-rewritten conflict markers of any conflict-marker-size must not hide a conflict."""
    set_marker_size(repo, marker_size)
    git(repo, "switch", "-q", "-c", "feat/other")
    (repo / "kept.txt").write_text("theirs\n")
    git(repo, "commit", "-q", "-am", "feat: changes theirs")
    git(repo, "switch", "-q", "feat/work")
    (repo / "kept.txt").write_text("ours\n")
    git(repo, "commit", "-q", "-am", "feat: changes ours")
    merge = subprocess.run(
        ["git", "merge", "feat/other"], cwd=repo, capture_output=True, text=True, check=False
    )
    assert merge.returncode == 1, merge.stderr
    # Rewrite the markers via checkout --conflict=merge (ours on git <2.98, HEAD on git >=2.98),
    # then drop the merge state the hook skips.
    git(repo, "checkout", "--conflict=merge", "--", "kept.txt")
    conflict = (repo / "kept.txt").read_text()
    assert conflict.startswith(("<" * marker_size + " ours\n", "<" * marker_size + " HEAD\n")), (
        conflict
    )
    git(repo, "merge", "--abort")
    (repo / "kept.txt").write_text(conflict)
    assert_kept_conflict_caught(repo)


@pytest.mark.parametrize("marker_size", [1, 3, 7, 12])
def test_stash_conflict_markers_are_caught(repo: Path, marker_size: int) -> None:
    """Git-generated non-HEAD labels (Updated upstream) and any marker size are caught."""
    set_marker_size(repo, marker_size)
    (repo / "kept.txt").write_text("stashed\n")
    git(repo, "stash", "push", "-q")
    (repo / "kept.txt").write_text("working\n")
    git(repo, "commit", "-q", "-am", "feat: changes working")
    apply = subprocess.run(
        ["git", "-c", "merge.conflictStyle=merge", "stash", "apply"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert apply.returncode == 1, apply.stderr
    conflict = (repo / "kept.txt").read_text()
    assert conflict.startswith("<" * marker_size + " Updated upstream\n"), conflict
    assert_kept_conflict_caught(repo)


def test_short_markers_only_count_where_configured(repo: Path) -> None:
    """Doctest prompts and here-strings are not conflicts in files with the default size."""
    (repo / ".gitattributes").write_text("other.txt conflict-marker-size=3\n")
    (repo / "kept.txt").write_text(">>> call()\n<<< text\n")
    git(repo, "add", "-A")
    res = run_hook(repo)
    assert res.returncode == 0, res.stderr
    assert find_conflict_markers(repo) == []


@pytest.mark.parametrize("name", ["with space.txt", "it's.txt", "caf\u00e9.txt", ":(top)x.txt"])
def test_short_markers_are_caught_for_unusual_names(repo: Path, name: str) -> None:
    (repo / ".gitattributes").write_text("*.txt conflict-marker-size=3\n")
    (repo / name).write_text("<<< ours\na\n===\nb\n>>> theirs\n")
    git(repo, "add", "-A")
    res = run_hook(repo)
    assert res.returncode == 1
    assert "Unresolved merge conflicts detected" in res.stderr
    assert len(find_conflict_markers(repo)) == 2


def test_deletion_only_commit_ignores_unrelated_committed_markers(repo: Path) -> None:
    """With no staged content to check, the hook must not search the whole repository."""
    (repo / "kept.txt").write_text(CONFLICT)
    git(repo, "commit", "-q", "-am", "feat: adds conflict")
    git(repo, "rm", "-q", "removed.txt")
    res = run_hook(repo)
    assert res.returncode == 0, res.stderr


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
