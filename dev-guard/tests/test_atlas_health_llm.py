"""Tests for .claude/commands/atlas-health-llm.py. No network: the client is a fake."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS = REPO_ROOT / ".claude" / "commands"
sys.path.insert(0, str(COMMANDS))

import _atlas_lib as lib  # noqa: E402


def _load() -> ModuleType:
    path = COMMANDS / "atlas-health-llm.py"
    spec = importlib.util.spec_from_file_location("atlas_health_llm", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


health = _load()

SKILL = "---\nname: run\ndescription: Spawns twelve reviewers\n---\nThis skill spawns {n} agents.\n"
FILES = {
    lib.MARKETPLACE: json.dumps(
        {"plugins": [{"name": "alpha", "source": "./alpha", "version": "1.0.0"}]}
    ),
    "alpha/skills/run/SKILL.md": SKILL.format(n="no"),
    "alpha/references/a.md": "Rules for naming branches.",
    "alpha/references/b.md": "Rules for naming branches, again.",
    "alpha/references/c.md": "Something else entirely.",
}
CRITICAL = {
    "severity": "CRITICAL",
    "message": "Counts differ",
    "quote_a": "Spawns twelve reviewers",
    "quote_b": "spawns no agents",
}


def git(root: Path, *args: str) -> str:
    return lib.run_git(root, *args).strip()


def commit_index(root: Path, *parents: str) -> str:
    """Commit the index to the current branch with plumbing, which runs no hooks or signing."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    options = [option for parent in parents for option in ("-p", parent)]
    tree = git(root, "write-tree")
    sha = git(root, *identity, "commit-tree", tree, *options, "-m", "change")
    git(root, "update-ref", "HEAD", sha)
    return sha


def commit(root: Path, files: dict[str, str]) -> str:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(root, "add", "-A")
    head = git(root, "for-each-ref", "--format=%(objectname)", git(root, "symbolic-ref", "HEAD"))
    return commit_index(root, *head.split())


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    base = commit(tmp_path, FILES)
    git(tmp_path, "update-ref", "refs/remotes/origin/main", base)
    git(tmp_path, "switch", "-q", "-c", "topic")
    monkeypatch.chdir(tmp_path)
    for name in (
        "PRE_COMMIT_FROM_REF",
        "PRE_COMMIT_TO_REF",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "CLOUD_ML_REGION",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


class FakeClient:
    """Answers each call with the next reply; an exception instance is raised instead."""

    def __init__(self, *replies: Any, stop_reason: str = "end_turn") -> None:
        self.replies = list(replies)
        self.stop_reason = stop_reason
        self.calls: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps({"findings": reply})
        blocks = [SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)]
        return SimpleNamespace(stop_reason=self.stop_reason, content=blocks)


def run_all(
    repo: Path, client: FakeClient, redact: Callable[[str], str | None] = str, **kwargs: Any
) -> tuple[list[Any], list[str]]:
    source = lib.Source(repo, "HEAD")
    jobs = health.plan_jobs(source, None)
    return health.run_jobs(source, jobs, redact, client, "model", **kwargs)


class TestChangedPaths:
    def test_only_the_branch_changes_count(self, repo: Path) -> None:
        first = commit(repo, {"alpha/references/a.md": "one"})
        head = commit(repo, {"alpha/references/b.md": "two"})
        assert health.changed_paths(repo, head, "") == {
            "alpha/references/a.md",
            "alpha/references/b.md",
        }
        assert health.changed_paths(repo, head, first) == {"alpha/references/b.md"}

    def test_changes_merged_from_main_are_left_out(self, repo: Path) -> None:
        pushed = commit(repo, {"alpha/references/a.md": "mine"})
        git(repo, "switch", "-q", "main")
        main = commit(repo, {"alpha/references/c.md": "theirs"})
        git(repo, "update-ref", "refs/remotes/origin/main", main)
        git(repo, "switch", "-q", "topic")
        git(repo, "read-tree", "-m", "-u", git(repo, "merge-base", pushed, main), pushed, main)
        merged = commit_index(repo, pushed, main)
        assert "alpha/references/c.md" in health._diff(repo, pushed, merged)
        assert health.changed_paths(repo, merged, pushed) == set()

    def test_unknown_when_nothing_to_compare_with(self, repo: Path) -> None:
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        assert health.changed_paths(repo, git(repo, "rev-parse", "HEAD"), "") is None

    @pytest.mark.parametrize("ref", ["", "0" * 40, "--output=pwned", "no-such-ref"])
    def test_bad_refs_resolve_to_nothing(self, repo: Path, ref: str) -> None:
        assert health.resolve_commit(repo, ref) is None
        assert not (repo / "pwned").exists()


class TestPlanJobs:
    def test_changed_reference_is_compared_with_its_neighbours(self, repo: Path) -> None:
        jobs = health.plan_jobs(lib.Source(repo), {"alpha/references/b.md", "README.md"})
        assert [(j.kind, j.path, j.neighbours) for j in jobs] == [
            (
                "reference",
                "alpha/references/b.md",
                ("alpha/references/a.md", "alpha/references/c.md"),
            )
        ]

    def test_all_covers_each_pair_once(self, repo: Path) -> None:
        jobs = health.plan_jobs(lib.Source(repo), None)
        pairs = [(j.path[-4], n[-4]) for j in jobs for n in j.neighbours]
        assert pairs == [("a", "b"), ("a", "c"), ("b", "c")]
        assert [j.path for j in jobs if j.kind == "skill"] == ["alpha/skills/run/SKILL.md"]


class TestRunJobs:
    def test_quoted_critical_finding_is_kept(self, repo: Path) -> None:
        found, notes = run_all(repo, FakeClient([CRITICAL], [], []))
        assert [(f.severity, f.message) for f in found] == [("CRITICAL", "Counts differ")]
        assert notes == []

    @pytest.mark.parametrize("quote", ["spawns forty agents", "", "no", None])
    def test_critical_without_a_real_quote_drops_to_info(self, repo: Path, quote: object) -> None:
        found, _ = run_all(repo, FakeClient([CRITICAL | {"quote_b": quote}], [], []))
        assert [f.severity for f in found] == ["INFO"]

    def test_later_failure_keeps_earlier_critical(self, repo: Path) -> None:
        found, notes = run_all(repo, FakeClient([CRITICAL], RuntimeError("boom"), "not json"))
        assert [f.severity for f in found] == ["CRITICAL"]
        assert len(notes) == 2 and "boom" in notes[0] and "not JSON" in notes[1]
        assert health.report(found, notes, 1) == health.EXIT_BLOCKED

    def test_truncated_reply_is_not_a_pass(self, repo: Path) -> None:
        found, notes = run_all(repo, FakeClient([], [], [], stop_reason="max_tokens"))
        assert found == [] and len(notes) == 3

    def test_budget_stops_the_run_and_names_what_is_left(self, repo: Path) -> None:
        ticks = iter([0.0, 0.0, health.TOTAL_BUDGET_SECONDS])
        client = FakeClient([])
        _, notes = run_all(repo, client, clock=lambda: next(ticks))
        assert len(client.calls) == 1
        assert len(notes) == 2 and all("out of time" in note for note in notes)

    def test_withheld_text_is_never_sent(self, repo: Path) -> None:
        client = FakeClient()
        found, notes = run_all(repo, client, redact=lambda text: None)
        assert client.calls == [] and found == [] and len(notes) == 3

    def test_control_characters_and_bad_items_are_dropped(self, repo: Path) -> None:
        items = [
            "text",
            {"severity": "BLOCKER", "message": "x"},
            CRITICAL | {"neighbour": 9},
            CRITICAL | {"message": "red \x1b[31malert\x07‮"},
        ]
        found, _ = run_all(repo, FakeClient(items, [], []))
        assert [f.message for f in found] == ["red [31malert"]


class TestPrompt:
    def test_every_text_is_redacted_and_fenced(self, repo: Path) -> None:
        client = FakeClient([], [], [])
        run_all(repo, client, redact=lambda text: text.replace("naming", "[GONE]"))
        prompts = [call["messages"][0]["content"] for call in client.calls]
        assert len(prompts) == 3
        assert not any("naming" in prompt for prompt in prompts)
        assert all("<data-" in prompt for prompt in prompts)
        assert health.fence("t", "x") != health.fence("t", "x")

    def test_redactor_hides_known_token_shapes(self) -> None:
        token = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5"
        redacted = health.load_redactor(REPO_ROOT)(f"Use {token} here")
        assert redacted is None or token not in redacted

    def test_missing_redactor_is_an_error(self, repo: Path) -> None:
        with pytest.raises(lib.AtlasError, match="redactor"):
            health.load_redactor(repo)


class TestMain:
    def test_nothing_relevant_changed(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        commit(repo, {"README.md": "x"})
        assert health.main([]) == 0
        assert "no skills, agents or references" in capsys.readouterr().out

    def test_skips_without_a_project(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        commit(repo, {"alpha/references/a.md": "new"})
        assert health.main([]) == 0
        assert "ANTHROPIC_VERTEX_PROJECT_ID is not set" in capsys.readouterr().out

    def test_dry_run_lists_calls_without_file_text(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "claude-sonnet-5-5[1m]")
        assert health.main(["--all", "--dry-run"]) == 0
        output = capsys.readouterr().out
        assert "3 call(s) to claude-sonnet-5-5 in global" in output
        assert "naming branches" not in output

    def test_critical_blocks_and_uses_the_pushed_commit(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pushed = commit(repo, {"alpha/skills/run/SKILL.md": SKILL.format(n="no such")})
        commit(repo, {"alpha/skills/run/SKILL.md": SKILL.format(n="twelve")})
        client = FakeClient([CRITICAL | {"quote_b": "spawns no such agents"}])
        monkeypatch.setenv("PRE_COMMIT_TO_REF", pushed)
        monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "project")
        monkeypatch.setattr(health, "load_redactor", lambda root: str)
        monkeypatch.setattr(health, "make_client", lambda project, region: client)
        assert health.main([]) == health.EXIT_BLOCKED
        assert "Push blocked" in capsys.readouterr().out

    def test_own_failure_never_blocks(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: object) -> None:
            raise ImportError("no anthropic")

        commit(repo, {"alpha/references/a.md": "new"})
        monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "project")
        monkeypatch.setattr(health, "load_redactor", lambda root: str)
        monkeypatch.setattr(health, "make_client", fail)
        assert health.main([]) == 0
        assert "skipped: ImportError" in capsys.readouterr().out
