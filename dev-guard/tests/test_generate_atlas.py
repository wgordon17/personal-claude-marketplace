"""Tests for .claude/commands/generate-atlas.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS = REPO_ROOT / ".claude" / "commands"
sys.path.insert(0, str(COMMANDS))

import _atlas_lib as lib  # noqa: E402

pytestmark = pytest.mark.usefixtures("clean_git_env")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_atlas", COMMANDS / "generate-atlas.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


atlas = _load()

SKILL = "---\nname: {name}\ndescription: Does {name}\nallowed-tools: {tools}\n---\n{body}\n"
AGENT = "---\nname: {name}\ndescription: Is {name}\nspawned-by: [{by}]\n---\nBody\n"


def base_files() -> dict[str, str]:
    plugins = [
        {
            "name": name,
            "source": f"./{name}",
            "version": "1.2.3",
            "description": f"The {name} plugin",
            "tags": tags,
        }
        for name, tags in (("alpha", ["lsp"]), ("beta", []), ("gamma-lsp", ["lsp"]))
    ]
    return {
        lib.MARKETPLACE: json.dumps({"plugins": plugins}),
        "docs/WORKFLOW.md": "# Flow\n\n```\n# not a heading\n```\n\n## Side\n",
        "alpha/skills/run/SKILL.md": SKILL.format(
            name="run",
            tools="Read Agent",
            body='Agent(\n  name="helper", model="opus", subagent_type="general-purpose",\n'
            '  prompt="say (hi")\nAgent(name="w", subagent_type="alpha:worker", prompt="x")\n'
            "See `references/guide.md`.",
        ),
        "alpha/skills/run/references/guide.md": "Guide",
        "alpha/agents/worker.md": AGENT.format(name="worker", by="run"),
        "beta/commands/go.md": "---\ndescription: Goes | fast <b>\n---\nBody\n",
        "gamma-lsp/README.md": "x",
    }


def make_repo(root: Path, files: dict[str, str]) -> None:
    lib.run_git(root, "init", "-q")
    write(root, files)


def write(root: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    lib.run_git(root, "add", "-A")


def findings(root: Path) -> set[tuple[str, str]]:
    source = lib.Source(root)
    plugins = lib.load_plugins(source)
    spawners = atlas.collect_spawners(source, plugins)
    mentions = atlas.build_mentions(spawners, plugins)
    found = atlas.check_health(
        plugins,
        spawners,
        {spawner.path: spawner.text for spawner in spawners},
        atlas.build_spawn_graph(spawners, plugins, mentions),
        mentions,
        atlas.build_reference_graph(source, plugins),
    )
    return {(finding.category, finding.path) for finding in found}


class TestRender:
    def test_page_content(self, tmp_path: Path) -> None:
        make_repo(tmp_path, base_files())
        page = atlas.render(lib.Source(tmp_path))
        assert "\n## Flow\n" in page and "\n### Side\n" in page
        assert "\n# not a heading\n" in page
        assert "| gamma-lsp | 1.2.3 | The gamma-lsp plugin |" in page
        assert "### alpha (v1.2.3)" in page
        assert "| run | <small>Read, Agent</small> | alpha:worker<br>opus: helper |" in page
        assert "| `skills/run/references/guide.md` | run |" in page
        assert "| /go | Goes \\| fast &lt;b&gt; |" in page
        assert "| alpha:worker | run | run |" in page
        assert "No warnings." in page and "<details>" not in page

    def test_is_deterministic(self, tmp_path: Path) -> None:
        make_repo(tmp_path, base_files())
        assert atlas.render(lib.Source(tmp_path)) == atlas.render(lib.Source(tmp_path))

    def test_workflow_must_be_tracked_and_have_no_relative_links(self, tmp_path: Path) -> None:
        files = base_files()
        del files["docs/WORKFLOW.md"]
        make_repo(tmp_path, files)
        with pytest.raises(lib.AtlasError, match="missing or not tracked"):
            atlas.render(lib.Source(tmp_path))
        write(tmp_path, {"docs/WORKFLOW.md": "[ok](https://e.com) [bad](../README.md)"})
        with pytest.raises(lib.AtlasError, match="relative link"):
            atlas.render(lib.Source(tmp_path))

    def test_mcp_tool_names_are_shortened(self) -> None:
        assert atlas.display_tool("mcp__context7__query-docs") == "context7:query-docs"
        name = "mcp__plugin_jira_mcp-atlassian-prod__getJiraIssue"
        assert atlas.display_tool(name) == "mcp-atlassian-prod:getJiraIssue"


class TestReferences:
    def test_same_file_name_in_two_skills_stays_separate(self, tmp_path: Path) -> None:
        files = base_files()
        files["alpha/skills/two/SKILL.md"] = SKILL.format(
            name="two", tools="Read", body="[x]({skill_dir}/../run/references/guide.md)"
        )
        files["alpha/skills/two/references/guide.md"] = "Other"
        make_repo(tmp_path, files)
        source = lib.Source(tmp_path)
        graph = atlas.build_reference_graph(source, lib.load_plugins(source))
        assert graph == {
            "alpha/skills/run/references/guide.md": ["run", "two"],
            "alpha/skills/two/references/guide.md": [],
        }

    def test_hooks_commands_and_other_plugins_count_as_users(self, tmp_path: Path) -> None:
        files = base_files() | {
            "beta/references/rules.md": "Rules",
            "beta/hooks/load.sh": 'cat "${CLAUDE_PLUGIN_ROOT}/references/rules.md"',
            "beta/commands/go.md": "---\ndescription: d\n---\nUse `references/rules.md`",
            "beta/README.md": "references/rules.md",
            "alpha/agents/worker.md": AGENT.format(name="worker", by="run")
            + "Adapted from beta/references/rules.md",
            "alpha/hooks/borrow.sh": "cat beta/references/rules.md",
        }
        make_repo(tmp_path, files)
        source = lib.Source(tmp_path)
        graph = atlas.build_reference_graph(source, lib.load_plugins(source))
        assert graph["beta/references/rules.md"] == ["/go", "borrow.sh", "load.sh"]


class TestAgentCalls:
    def test_nesting_quotes_and_prose(self) -> None:
        text = """Agent(name="a", prompt="x ) y", opts=f(1)) then Agent(name=...) and Agent("""
        calls = list(atlas.iter_agent_calls(text))
        assert calls == ['name="a", prompt="x ) y", opts=f(1)', "name=..."]
        assert [atlas.is_spawn_call(call) for call in calls] == [True, False]

    def test_single_quotes_hide_parentheses(self) -> None:
        text = "Agent(prompt='sad :)', subagent_type='a:b') x"
        assert list(atlas.iter_agent_calls(text)) == ["prompt='sad :)', subagent_type='a:b'"]

    def test_apostrophe_does_not_open_a_string(self) -> None:
        assert list(atlas.iter_agent_calls("Agent(prompt=<the skill's text>) x")) == [
            "prompt=<the skill's text>"
        ]


class TestHealth:
    def test_clean_repo_has_no_findings(self, tmp_path: Path) -> None:
        make_repo(tmp_path, base_files())
        assert findings(tmp_path) == set()

    @pytest.mark.parametrize(
        ("path", "text", "category", "reported"),
        [
            ("beta/plugin.json", '{"version": "9.9.9"}', "version-mismatch", "beta/plugin.json"),
            ("beta/commands/go.md", "Body", "missing-description", "beta/commands/go.md"),
            ("beta/references/x.md", "X", "orphan-reference", "beta/references/x.md"),
            (
                "beta/agents/idle.md",
                "---\nname: idle\ndescription: d\n---\n",
                "orphan-agent",
                "beta/agents/idle.md",
            ),
            (
                "alpha/agents/worker.md",
                AGENT.format(name="worker", by="other"),
                "spawned-by-mismatch",
                "alpha/agents/worker.md",
            ),
            (
                "beta/commands/go.md",
                '---\ndescription: d\n---\nAgent(name="n", subagent_type="beta:nobody")',
                "unknown-agent",
                "beta/commands/go.md",
            ),
            (
                "beta/commands/go.md",
                '---\ndescription: d\n---\nAgent(prompt="x")',
                "unnamed-agent",
                "beta/commands/go.md",
            ),
            (
                "beta/skills/s/SKILL.md",
                SKILL.format(name="s", tools="Read", body="Call WebSearch"),
                "allowed-tools",
                "beta/skills/s/SKILL.md",
            ),
            (
                "beta/skills/s/SKILL.md",
                SKILL.format(name="s", tools="Read WebSearch", body="Nothing"),
                "allowed-tools",
                "beta/skills/s/SKILL.md",
            ),
            (
                "beta/skills/s/SKILL.md",
                SKILL.format(name="s", tools="Agent", body="Start an agent"),
                "prose-agent",
                "beta/skills/s/SKILL.md",
            ),
        ],
    )
    def test_each_check(
        self, tmp_path: Path, path: str, text: str, category: str, reported: str
    ) -> None:
        make_repo(tmp_path, base_files() | {path: text})
        assert findings(tmp_path) == {(category, reported)}

    def test_tool_a_skill_says_not_to_use_is_fine(self, tmp_path: Path) -> None:
        skill = SKILL.format(name="s", tools="Read", body="Do not call `WebSearch` here")
        make_repo(tmp_path, base_files() | {"beta/skills/s/SKILL.md": skill})
        assert findings(tmp_path) == set()

    def test_tools_named_only_in_a_reference_belong_to_the_spawned_agent(
        self, tmp_path: Path
    ) -> None:
        files = base_files() | {"alpha/skills/run/references/guide.md": "You have WebSearch"}
        make_repo(tmp_path, files)
        assert findings(tmp_path) == set()

    def test_hints_are_folded_and_warnings_are_not(self, tmp_path: Path) -> None:
        skill = SKILL.format(name="s", tools="Agent", body="Start an agent")
        make_repo(
            tmp_path,
            base_files() | {"beta/skills/s/SKILL.md": skill, "beta/references/x.md": "X"},
        )
        shown, folded = atlas.render(lib.Source(tmp_path)).split("<details>")
        assert "orphan-reference" in shown and "prose-agent" not in shown
        assert "1 hints" in folded and "prose-agent" in folded

    def test_empty_plugin(self, tmp_path: Path) -> None:
        files = base_files()
        del files["beta/commands/go.md"]
        make_repo(tmp_path, files | {"beta/README.md": "x"})
        assert findings(tmp_path) == {("empty-plugin", "beta")}

    def test_agent_named_only_in_prose_is_a_hint_not_an_orphan(self, tmp_path: Path) -> None:
        make_repo(
            tmp_path,
            base_files()
            | {
                "beta/agents/idle.md": "---\nname: idle\ndescription: d\n---\n",
                "beta/commands/go.md": "---\ndescription: d\n---\nStart **beta:idle** now",
            },
        )
        assert findings(tmp_path) == {("spawned-by-missing", "beta/agents/idle.md")}

    def test_prose_spawn_counts_when_the_agent_confirms_it(self, tmp_path: Path) -> None:
        make_repo(
            tmp_path,
            base_files()
            | {
                "beta/agents/idle.md": AGENT.format(name="idle", by="/go"),
                "beta/commands/go.md": "---\ndescription: d\n---\nStart **beta:idle** now",
            },
        )
        assert findings(tmp_path) == set()
        assert "| beta:idle | /go | /go |" in atlas.render(lib.Source(tmp_path))

    def test_undeclared_spawner_is_a_hint(self, tmp_path: Path) -> None:
        agent = "---\nname: worker\ndescription: d\n---\n"
        make_repo(tmp_path, base_files() | {"alpha/agents/worker.md": agent})
        assert findings(tmp_path) == {("spawned-by-missing", "alpha/agents/worker.md")}


class TestCommandLine:
    def run(self, root: Path, *args: str) -> int:
        return atlas.main(["--repo-root", str(root), *args])

    def test_write_then_check(self, tmp_path: Path) -> None:
        make_repo(tmp_path, base_files())
        assert self.run(tmp_path, "--check") == 1
        assert self.run(tmp_path) == 0
        assert self.run(tmp_path, "--check") == 0

    def test_version_lag_passes_with_a_notice(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        make_repo(tmp_path, base_files())
        self.run(tmp_path)
        bumped = base_files()[lib.MARKETPLACE].replace("1.2.3", "1.2.4")
        write(tmp_path, {lib.MARKETPLACE: bumped})
        assert self.run(tmp_path, "--check") == 0
        assert "older plugin versions" in capsys.readouterr().out
        page = (tmp_path / "ATLAS.md").read_text(encoding="utf-8")
        assert self.run(tmp_path, "--keep-version-lag") == 0
        assert (tmp_path / "ATLAS.md").read_text(encoding="utf-8") == page
        assert self.run(tmp_path) == 0
        assert "(v1.2.4)" in (tmp_path / "ATLAS.md").read_text(encoding="utf-8")

    def test_hook_mode_still_writes_real_changes(self, tmp_path: Path) -> None:
        make_repo(tmp_path, base_files())
        assert self.run(tmp_path, "--keep-version-lag") == 0
        write(tmp_path, {"beta/commands/go.md": "---\ndescription: Stops\n---\nBody\n"})
        assert self.run(tmp_path, "--keep-version-lag") == 0
        assert "| /go | Stops |" in (tmp_path / "ATLAS.md").read_text(encoding="utf-8")

    def test_any_other_change_fails_with_a_diff(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        make_repo(tmp_path, base_files())
        self.run(tmp_path)
        write(tmp_path, {"beta/commands/go.md": "---\ndescription: Stops\n---\nBody\n"})
        assert self.run(tmp_path, "--check") == 1
        error = capsys.readouterr().err
        assert "+| /go | Stops |" in error and atlas.REGENERATE in error

    def test_refuses_to_write_through_a_symlink(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        make_repo(root, base_files())
        outside = tmp_path / "outside.md"
        outside.write_text("untouched", encoding="utf-8")
        (root / "ATLAS.md").symlink_to(outside)
        assert self.run(root) == 1
        assert outside.read_text(encoding="utf-8") == "untouched"


def test_committed_page_is_current() -> None:
    assert atlas.main(["--repo-root", str(REPO_ROOT), "--check"]) == 0


def test_live_repo_renders_without_warnings_about_agents() -> None:
    page = atlas.render(lib.Source(REPO_ROOT))
    for category in ("unknown-agent", "spawned-by-mismatch", "version-mismatch", "empty-plugin"):
        assert f"| {category} |" not in page
