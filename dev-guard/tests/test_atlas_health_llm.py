"""Tests for .claude/commands/atlas-health-llm.py. No network: the client is a fake."""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS = REPO_ROOT / ".claude" / "commands"
sys.path.insert(0, str(COMMANDS))

import _atlas_lib as lib  # noqa: E402

pytestmark = pytest.mark.usefixtures("clean_git_env")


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
    # FakeClient hands out replies in call order, so calls must not race.
    monkeypatch.setattr(health, "PARALLEL_CALLS", 1)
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


def keep(text: str) -> Any:
    return health.Redaction(text, shortened=False)


def run_all(
    repo: Path, client: FakeClient, redact: Any = keep, budget: float | None = None
) -> tuple[list[Any], list[str], int]:
    source = lib.Source(repo, "HEAD")
    jobs = health.plan_jobs(source, None)
    return health.run_jobs(source, jobs, redact, client, "model", budget)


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

    def test_fallbacks_are_announced(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        base = git(repo, "rev-parse", "HEAD")
        head = commit(repo, {"alpha/references/a.md": "new"})
        assert health.changed_paths(repo, head, "gone") == {"alpha/references/a.md"}
        assert "PRE_COMMIT_FROM_REF is not a commit" in capsys.readouterr().out
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        assert health.changed_paths(repo, head, base) == {"alpha/references/a.md"}
        assert "No merge base" in capsys.readouterr().out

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
        assert [(j.component, j.path, j.neighbours) for j in jobs] == [
            (
                None,
                "alpha/references/b.md",
                ("alpha/references/a.md", "alpha/references/c.md"),
            )
        ]

    def test_all_covers_each_pair_once(self, repo: Path) -> None:
        jobs = health.plan_jobs(lib.Source(repo), None)
        pairs = [(j.path[-4], n[-4]) for j in jobs for n in j.neighbours]
        assert pairs == [("a", "b"), ("a", "c"), ("b", "c")]
        assert [j.path for j in jobs if j.component] == ["alpha/skills/run/SKILL.md"]


class TestRunJobs:
    def test_quoted_critical_finding_is_kept(self, repo: Path) -> None:
        found, notes, answered = run_all(repo, FakeClient([CRITICAL], [], []))
        assert [(f.severity, f.message) for f in found] == [("CRITICAL", "Counts differ")]
        assert notes == [] and answered == 3

    @pytest.mark.parametrize("quote", ["spawns forty agents", "", "no", None])
    def test_critical_without_a_real_quote_drops_to_info(self, repo: Path, quote: object) -> None:
        found, _, _ = run_all(repo, FakeClient([CRITICAL | {"quote_b": quote}], [], []))
        assert [f.severity for f in found] == ["INFO"]

    def test_near_miss_formats_are_still_read(self, repo: Path) -> None:
        item = CRITICAL | {"severity": "critical", "neighbour": "1"}
        found, notes, _ = run_all(repo, FakeClient([item], [], []))
        assert [f.severity for f in found] == ["CRITICAL"] and notes == []

    @pytest.mark.parametrize(
        ("size", "severity"), [(health.NEIGHBOUR_EXCERPT_CHARS + 1, "INFO"), (100, "CRITICAL")]
    )
    def test_duplicate_blocks_only_when_seen_in_full(
        self, repo: Path, size: int, severity: str
    ) -> None:
        text = "Rules for naming branches. ".ljust(size, "x")
        commit(repo, {"alpha/references/b.md": text})
        item = CRITICAL | {"quote_a": "Rules for naming", "quote_b": "Rules for naming"}
        found, _, _ = run_all(repo, FakeClient([], [item], []))
        assert [f.severity for f in found] == [severity]

    @pytest.mark.parametrize("cut", ["no agents", "Rules for naming branches.", "again"])
    def test_shortened_text_never_blocks(self, repo: Path, cut: str) -> None:
        """The skill body, the main document and the neighbour are each shortened in turn."""

        def redact(text: str) -> Any:
            return health.Redaction(text, shortened=cut in text)

        duplicate = CRITICAL | {"quote_a": "Rules for naming", "quote_b": "Rules for naming"}
        drift, _, _ = run_all(repo, FakeClient([CRITICAL], [], []), redact=redact)
        pair, _, _ = run_all(repo, FakeClient([], [duplicate], []), redact=redact)
        assert drift[0].severity == ("INFO" if cut == "no agents" else "CRITICAL")
        assert pair[0].severity == ("CRITICAL" if cut == "no agents" else "INFO")

    def test_later_failure_keeps_earlier_critical(self, repo: Path) -> None:
        found, notes, answered = run_all(
            repo, FakeClient([CRITICAL], RuntimeError("boom"), "not json")
        )
        assert [f.severity for f in found] == ["CRITICAL"]
        assert len(notes) == 2 and answered == 1
        assert "boom" in " ".join(notes) and "not JSON" in " ".join(notes)
        assert health.report(found, notes, answered, 3) == health.EXIT_BLOCKED

    def test_truncated_reply_is_not_a_pass(self, repo: Path) -> None:
        found, notes, answered = run_all(repo, FakeClient([], [], [], stop_reason="max_tokens"))
        assert found == [] and len(notes) == 3 and answered == 0

    def test_spent_budget_makes_no_calls_and_names_what_is_left(self, repo: Path) -> None:
        client = FakeClient()
        _, notes, answered = run_all(repo, client, budget=0)
        assert client.calls == [] and answered == 0
        assert len(notes) == 3 and all("out of time" in note for note in notes)

    def test_withheld_text_is_never_sent(self, repo: Path) -> None:
        client = FakeClient()
        _, notes, answered = run_all(repo, client, redact=lambda text: None)
        assert client.calls == [] and answered == 0 and len(notes) == 3

    def test_only_the_withheld_neighbour_is_left_out(self, repo: Path) -> None:
        client = FakeClient([], [], [])
        _, notes, answered = run_all(
            repo, client, redact=lambda text: None if "again" in text else keep(text)
        )
        assert answered == 2 and len(client.calls) == 2
        assert any("a.md against alpha/references/b.md" in note for note in notes)
        assert not any("again" in str(call) for call in client.calls)

    def test_shortened_text_is_reported_as_partly_checked(self, repo: Path) -> None:
        shorten = lambda text: health.Redaction(text, shortened=True)  # noqa: E731
        _, notes, answered = run_all(repo, FakeClient([], [], []), redact=shorten)
        assert answered == 3
        assert {note.split(":")[0] for note in notes} == {
            "part of alpha/skills/run/SKILL.md",
            "part of alpha/references/a.md",
            "part of alpha/references/b.md",
            "part of alpha/references/c.md",
        }
        assert all("long blocks were cut" in note for note in notes)

    def test_request_settings(self, repo: Path) -> None:
        client = FakeClient([], [], [])
        run_all(repo, client)
        for call in client.calls:
            assert call["max_tokens"] == 8192
            assert call["output_config"] == {"effort": "low"}
            assert call["timeout"] == 45.0

    def test_calls_never_outlast_the_push_budget(self, repo: Path) -> None:
        client = FakeClient([], [], [])
        run_all(repo, client, budget=30)
        assert all(0 < call["timeout"] <= 30 for call in client.calls)

    def test_control_characters_and_bad_items_are_dropped(self, repo: Path) -> None:
        items = [
            "text",
            {"severity": "BLOCKER", "message": "x"},
            CRITICAL | {"neighbour": 9},
            CRITICAL | {"message": "red \x1b[31malert\x07‮"},
        ]
        found, notes, _ = run_all(repo, FakeClient(items, [], []))
        assert [f.message for f in found] == ["red [31malert"]
        assert len(notes) == 1 and "3 finding(s) in the reply were unusable" in notes[0]


class TestPrompt:
    def test_every_text_is_redacted_and_fenced(self, repo: Path) -> None:
        client = FakeClient([], [], [])
        run_all(repo, client, redact=lambda text: keep(text.replace("naming", "[GONE]")))
        prompts = [call["messages"][0]["content"] for call in client.calls]
        assert len(prompts) == 3
        assert not any("naming" in prompt for prompt in prompts)
        assert all("<data-" in prompt for prompt in prompts)
        assert health.fence("t", "x") != health.fence("t", "x")

    def test_redactor_hides_known_token_shapes(self) -> None:
        token = "ghp_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5"
        redacted = health.load_redactor(REPO_ROOT)(f"Use {token} here")
        assert redacted is None or token not in redacted.text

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
        monkeypatch.setattr(health, "load_redactor", lambda root: keep)
        monkeypatch.setattr(health, "make_client", lambda project, region: client)
        assert health.main([]) == health.EXIT_BLOCKED
        assert "Push blocked" in capsys.readouterr().out

    def test_bad_target_ref_falls_back_to_head(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit(repo, {"alpha/references/a.md": "new"})
        monkeypatch.setenv("PRE_COMMIT_TO_REF", "gone")
        assert health.main(["--dry-run"]) == 0
        output = capsys.readouterr().out
        assert "checking HEAD instead" in output and "alpha/references/a.md" in output

    def test_own_failure_never_blocks(
        self, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_: object) -> None:
            raise ImportError("no anthropic")

        commit(repo, {"alpha/references/a.md": "new"})
        monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "project")
        monkeypatch.setattr(health, "load_redactor", lambda root: keep)
        monkeypatch.setattr(health, "make_client", fail)
        assert health.main([]) == 0
        assert "skipped: ImportError" in capsys.readouterr().out

    def test_client_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub = SimpleNamespace(AnthropicVertex=lambda **kwargs: kwargs)
        monkeypatch.setitem(sys.modules, "anthropic", stub)
        assert health.make_client("project", "global") == {
            "project_id": "project",
            "region": "global",
            "max_retries": 0,
        }


class TestHookWiring:
    CONFIG = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    HOOKS = {hook["id"]: hook for repo in CONFIG["repos"] for hook in repo["hooks"]}

    def test_only_the_health_check_runs_at_push_time(self) -> None:
        assert self.CONFIG["default_stages"] == ["pre-commit"]
        staged = {name: hook["stages"] for name, hook in self.HOOKS.items() if "stages" in hook}
        assert staged == {"atlas-health": ["pre-push"]}
        for name in ("atlas", "atlas-health"):
            assert self.HOOKS[name]["always_run"] is True
            assert self.HOOKS[name]["pass_filenames"] is False

    @pytest.mark.parametrize(("script_exit", "blocks"), [(0, 0), (1, 0), (2, 0), (127, 0), (3, 1)])
    def test_only_a_critical_finding_blocks(self, script_exit: int, blocks: int) -> None:
        command = "uv run .claude/commands/atlas-health-llm.py"
        program, flag, script = shlex.split(self.HOOKS["atlas-health"]["entry"])
        assert command in script
        wrapped = script.replace(command, f"(exit {script_exit})")
        assert subprocess.run([program, flag, wrapped], check=False).returncode == blocks
