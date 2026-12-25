"""Tests for .claude/commands/_atlas_lib.py."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / ".claude" / "commands"))

import _atlas_lib as lib  # noqa: E402

pytestmark = pytest.mark.usefixtures("clean_git_env")


def make_repo(root: Path, files: dict[str, str]) -> lib.Source:
    """Write files into a new git repository and stage them."""
    lib.run_git(root, "init", "-q")
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    lib.run_git(root, "add", "-A")
    return lib.Source(root)


def marketplace(*names: str, **extra: object) -> str:
    entries = [
        {
            "name": name,
            "source": f"./{name}",
            "version": "1.0.0",
            "description": f"The {name} plugin",
            **extra,
        }
        for name in names
    ]
    return json.dumps({"plugins": entries})


class TestSplitList:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, []),
            ("", []),
            ("Read Write Bash", ["Read", "Write", "Bash"]),
            ("Read, Grep, Write", ["Read", "Grep", "Write"]),
            (["Read", " Bash "], ["Read", "Bash"]),
            ("Read Bash(git add:*, git rm:*) LSP", ["Read", "Bash(git add:*, git rm:*)", "LSP"]),
        ],
    )
    def test_formats(self, raw: object, expected: list[str]) -> None:
        assert lib.split_list(raw) == expected


class TestSplitFrontmatter:
    def test_splits(self) -> None:
        meta, body = lib.split_frontmatter("---\nname: x\n---\n# Title\n---\n", "f.md")
        assert meta == {"name": "x"}
        assert body == "# Title\n---\n"

    def test_byte_order_mark_is_ignored(self) -> None:
        assert lib.split_frontmatter("\ufeff---\na: 1\n---\nB", "f.md") == ({"a": 1}, "B")

    def test_missing_is_empty(self) -> None:
        assert lib.split_frontmatter("# Title\n", "f.md") == ({}, "# Title\n")

    @pytest.mark.parametrize(
        "text",
        [
            "---\nname: x\n",
            "---\r\nname: x\r\n",
            "---\na: [\n---\n",
            "---\n- a\n---\n",
            "---\nupdated: 2026-02-30\n---\n",
        ],
    )
    def test_broken_names_the_file(self, text: str) -> None:
        with pytest.raises(lib.AtlasError, match=r"^f\.md: "):
            lib.split_frontmatter(text, "f.md")


class TestSafeEndpoint:
    def test_url_drops_credentials_and_query(self) -> None:
        config = {"type": "http", "url": "https://user:hunter2@example.com/mcp?token=abc#frag"}
        assert lib.safe_endpoint(config) == ("http", "https://example.com/mcp")

    def test_command_drops_path_arguments_and_env(self) -> None:
        config = {"command": "/opt/bin/uvx", "args": ["--key", "abc"], "env": {"T": "abc"}}
        assert lib.safe_endpoint(config) == ("stdio", "uvx")


class TestSource:
    def test_ignores_untracked_deleted_and_symlinked_files(self, tmp_path: Path) -> None:
        outside = tmp_path / "secret.md"
        outside.write_text("secret", encoding="utf-8")
        root = tmp_path / "repo"
        root.mkdir()
        (root / "link.md").symlink_to(outside)
        make_repo(root, {"kept.md": "kept", "gone.md": "gone"})
        (root / "gone.md").unlink()
        (root / "draft.md").write_text("draft", encoding="utf-8")
        source = lib.Source(root)
        assert source.files == {"kept.md"}
        for path in ("link.md", "gone.md", "draft.md", "../secret.md"):
            with pytest.raises(lib.AtlasError, match="not a tracked regular file"):
                source.read(path)

    def test_ignores_symlinks_in_a_commit(self, tmp_path: Path) -> None:
        make_repo(tmp_path, {"kept.md": "kept"})
        (tmp_path / "link.md").symlink_to("kept.md")
        lib.run_git(tmp_path, "add", "-A")
        tree = lib.run_git(tmp_path, "write-tree").strip()
        assert lib.Source(tmp_path, tree).files == {"kept.md"}
        with pytest.raises(lib.AtlasError, match="not a tracked regular file"):
            lib.Source(tmp_path, tree).read("link.md")

    def test_ignores_files_below_a_symlinked_directory(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        make_repo(root, {"dir/a.md": "inside"})
        (root / "dir").rename(tmp_path / "moved")
        (root / "dir").symlink_to(tmp_path / "moved")
        assert lib.Source(root).files == frozenset()


class TestLoadPlugins:
    def test_parses_every_component(self, tmp_path: Path) -> None:
        hooks = {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {"command": "uv run ${CLAUDE_PLUGIN_ROOT}/hooks/stop.py --x secret"}
                        ]
                    }
                ],
                "SessionStart": [{"matcher": "", "hooks": [{"command": "echo 'hello'"}]}],
            }
        }
        source = make_repo(
            tmp_path,
            {
                lib.MARKETPLACE: marketplace("alpha"),
                "alpha/.claude-plugin/plugin.json": '{"version": "1.0.1"}',
                "alpha/skills/one/SKILL.md": "---\nname: one\ndescription: D\n"
                "allowed-tools: Read Bash\n---\nBody\n",
                "alpha/skills/one/references/deep/a.md": "A",
                "alpha/references/b.md": "B",
                "alpha/agents/ag.md": "---\nname: ag\ndescription: D\ntools: Read, Grep\n"
                "model: opus\nspawned-by: [one]\n---\nBody\n",
                "alpha/commands/go.md": "---\ndescription: Goes\n---\nBody\n",
                "alpha/hooks/hooks.json": json.dumps(hooks),
                "alpha/.mcp.json": '{"mcpServers": {"s": {"url": "https://e.com/mcp"}}}',
            },
        )
        (plugin,) = lib.load_plugins(source)
        assert plugin.manifest_versions == {"alpha/.claude-plugin/plugin.json": "1.0.1"}
        assert [(s.name, s.tools) for s in plugin.skills] == [("one", ["Read", "Bash"])]
        assert [(a.qualified, a.tools, a.model, a.spawned_by) for a in plugin.agents] == [
            ("alpha:ag", ["Read", "Grep"], "opus", ["one"])
        ]
        assert [(c.name, c.description) for c in plugin.commands] == [("go", "Goes")]
        assert [(h.event, h.script) for h in plugin.hooks] == [
            ("Stop", "hooks/stop.py"),
            ("SessionStart", "inline command"),
        ]
        assert plugin.mcp_servers == [lib.McpServer("s", "http", "https://e.com/mcp")]
        assert plugin.references == [
            "alpha/references/b.md",
            "alpha/skills/one/references/deep/a.md",
        ]

    def test_lsp_needs_the_tag_and_no_components(self, tmp_path: Path) -> None:
        source = make_repo(
            tmp_path,
            {
                lib.MARKETPLACE: marketplace("alpha", "beta", tags=["lsp"]),
                "alpha/README.md": "x",
                "beta/commands/go.md": "x",
            },
        )
        assert [plugin.is_lsp for plugin in lib.load_plugins(source)] == [True, False]

    @pytest.mark.parametrize("bad", ["../outside", "/etc", "./a/../../b", "", "https://x.test"])
    def test_rejects_sources_outside_the_repo(self, tmp_path: Path, bad: str) -> None:
        source = make_repo(tmp_path, {lib.MARKETPLACE: marketplace("alpha", source=bad)})
        with pytest.raises(lib.AtlasError, match="unsupported plugin source"):
            lib.load_plugins(source)

    @pytest.mark.parametrize("entry", ["alpha", {"source": "./alpha"}])
    def test_nameless_entry_is_an_error(self, tmp_path: Path, entry: object) -> None:
        source = make_repo(tmp_path, {lib.MARKETPLACE: json.dumps({"plugins": [entry]})})
        with pytest.raises(lib.AtlasError, match="without a name"):
            lib.load_plugins(source)

    def test_null_tags_are_fine(self, tmp_path: Path) -> None:
        files = {lib.MARKETPLACE: marketplace("alpha", tags=None), "alpha/README.md": "x"}
        assert lib.load_plugins(make_repo(tmp_path, files))[0].tags == []

    def test_bad_hook_file_is_an_error(self, tmp_path: Path) -> None:
        files = {lib.MARKETPLACE: marketplace("alpha"), "alpha/hooks/hooks.json": '{"hooks": []}'}
        with pytest.raises(lib.AtlasError, match=r"alpha/hooks/hooks\.json"):
            lib.load_plugins(make_repo(tmp_path, files))


def test_live_repo_matches_the_tracked_files() -> None:
    plugins = {plugin.name: plugin for plugin in lib.load_plugins(lib.Source(REPO_ROOT))}
    registered = json.loads((REPO_ROOT / lib.MARKETPLACE).read_text(encoding="utf-8"))["plugins"]
    assert list(plugins) == [entry["name"] for entry in registered]
    tracked = lib.run_git(REPO_ROOT, "ls-files").splitlines()
    for name, plugin in plugins.items():
        for kind, components in (("agents", plugin.agents), ("commands", plugin.commands)):
            pattern = re.compile(rf"{re.escape(name)}/{kind}/[^/]+\.md")
            assert len(components) == sum(bool(pattern.fullmatch(path)) for path in tracked)
        skill = re.compile(rf"{re.escape(name)}/skills/[^/]+/SKILL\.md")
        assert len(plugin.skills) == sum(bool(skill.fullmatch(path)) for path in tracked)
    assert sum(plugin.is_lsp for plugin in plugins.values()) == 5
