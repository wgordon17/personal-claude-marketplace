"""Tests for .github/scripts/codex_skills.py, which generates codex/ from the plugins."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "codex_skills.py"

_spec = importlib.util.spec_from_file_location("codex_skills", SCRIPT)
assert _spec and _spec.loader
cs = importlib.util.module_from_spec(_spec)
sys.modules["codex_skills"] = cs
_spec.loader.exec_module(cs)

CONFIG = 'plugins = ["alpha", "beta"]\nready = ["one"]\n'


def put(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def skill(body: str = "# One\n\nDo it.\n", description: str = "Does one thing") -> str:
    return f"---\nname: x\ndescription: {description}\nallowed-tools: Bash\n---\n\n{body}"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small marketplace with two plugins, one agent, one command and shared references."""
    root = tmp_path / "repo"
    put(root, ".github/codex/skills.toml", CONFIG)
    put(root, ".github/codex/runtime.md", "# Guide\n")
    put(root, "alpha/skills/one/SKILL.md", skill())
    put(root, "alpha/commands/two.md", skill("# Two\n\nRun `/alpha:one`.\n"))
    put(root, "alpha/agents/qa.md", "---\nname: qa\ndescription: x\n---\n\n# QA\n\nLook closely.\n")
    put(root, "alpha/references/shared.md", "# Shared\n")
    put(root, "beta/skills/three/SKILL.md", skill("# Three\n"))
    return root


def run(root: Path, *args: str) -> tuple[int, str]:
    out: list[str] = []
    code = cs.main(["--root", str(root), *args], echo=out.append)
    return code, "\n".join(out)


def convert(root: Path, body: str, name: str = "alpha/skills/one/SKILL.md") -> str:
    """Render one skill and return the text of its SKILL.md."""
    put(root, name, skill(body))
    files = cs.Converter.load(root).render(["one"])
    return files["alpha/skills/one/SKILL.md"]


class TestCommittedCopy:
    def test_every_skill_converts_and_codex_folder_is_current(self):
        """The check that CI relies on, for published and unpublished skills."""
        code, out = run(REPO_ROOT, "--check")
        assert code == 0, out

    def test_rules_lose_no_heading_or_fence(self):
        """A call that is parsed past its end would swallow the text after it."""
        converter = cs.Converter.load(REPO_ROOT)
        original = converter.convert
        lost: list[str] = []
        seen = 0

        def spy(text, source, needs):
            nonlocal seen
            new = original(text, source, needs)
            for marker in ("#", "```", "|", "- "):
                count = [
                    sum(x.lstrip().startswith(marker) for x in s.split("\n")) for s in (text, new)
                ]
                seen += count[0]
                if count[0] != count[1]:
                    lost.append(f"{source}: {marker!r} lines {count[0]} -> {count[1]}")
            return new

        converter.convert = spy
        converter.render(sorted(converter.skills))
        assert seen > 1000
        assert not lost

    def test_renovate_changes_no_copied_file(self):
        """A dependency update must never leave codex/ out of date, because nothing rebuilds it."""
        converter = cs.Converter.load(REPO_ROOT)
        read: set[str] = set()
        original = converter._read

        def spy(source):
            if str(source) not in converter.settings.files:
                read.add(str(source))
            return original(source)

        converter._read = spy
        converter.render(sorted(converter.skills))
        config = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
        patterns = [
            pattern.strip("/")
            for manager in [*config["customManagers"], config["pep723"]]
            for pattern in manager["managerFilePatterns"]
        ]
        touched = [name for name in read if any(re.search(p, name) for p in patterns)]
        assert len(read) > 50
        assert not touched


class TestPublishing:
    def test_only_ready_skills_are_published(self, repo: Path):
        assert run(repo)[0] == 0
        manifest = json.loads((repo / "codex/manifest.json").read_text())
        assert manifest == {
            "schema": 1,
            "skills": [{"name": "one", "plugin": "alpha", "path": "alpha/skills/one"}],
        }
        found = {p.parent.name for p in (repo / "codex").rglob("SKILL.md")}
        assert found == {"one"}
        assert run(repo, "--check") == (0, "")

    def test_candidates_go_to_another_folder(self, repo: Path, tmp_path: Path):
        out = tmp_path / "out"
        assert run(repo, "--candidates", "--out", str(out))[0] == 0
        assert {p.parent.name for p in out.rglob("SKILL.md")} == {"one", "two", "three"}
        assert not (repo / "codex").exists()
        with pytest.raises(SystemExit):
            run(repo, "--candidates")

    def test_out_folder_with_content_is_kept(self, repo: Path, tmp_path: Path):
        kept = put(tmp_path, "mine/file.txt", "keep")
        with pytest.raises(SystemExit):
            run(repo, "--out", str(kept.parent))
        assert kept.read_text() == "keep"

    @pytest.mark.parametrize("change", ["edit", "extra", "missing", "symlink", "executable"])
    def test_check_reports_every_difference(self, repo: Path, change: str):
        run(repo)
        target = repo / "codex/alpha/skills/one/SKILL.md"
        if change == "edit":
            target.write_text(target.read_text() + "x")
        elif change == "extra":
            put(repo, "codex/alpha/skills/old/SKILL.md", "old")
        elif change == "missing":
            target.unlink()
        elif change == "symlink":
            content = put(repo, "elsewhere.md", target.read_text())
            target.unlink()
            target.symlink_to(content)
        else:
            target.chmod(0o755)
        assert run(repo, "--check")[0] == 1

    def test_rebuild_removes_orphans(self, repo: Path):
        orphan = put(repo, "codex/alpha/skills/old/SKILL.md", "old")
        assert run(repo)[0] == 0
        assert not orphan.exists()

    def test_changed_source_makes_the_copy_stale(self, repo: Path):
        run(repo)
        put(repo, "alpha/skills/one/SKILL.md", skill("# One\n\nChanged.\n"))
        assert run(repo, "--check")[0] == 1

    def test_broken_candidate_fails_even_though_unpublished(self, repo: Path):
        run(repo)
        put(repo, "beta/skills/three/SKILL.md", skill("Set CLAUDE_PLUGIN_ROOT.\n"))
        code, out = run(repo, "--check")
        assert code == 1
        assert "CLAUDE_PLUGIN_ROOT" in out


class TestSettings:
    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ('ready = ["nope"]', "excluded or unknown"),
            ('ready = ["one"]\n[excluded]\none = "why"', "excluded or unknown"),
            ('ready = ["one", "one"]', "twice"),
            ('ready = []\n[excluded]\nnope = "why"', "does not exist"),
            ("ready = []\nraedy = []", "unknown settings"),
            ('ready = []\n[descriptions]\nnope = "x"', "unknown skill"),
            ('ready = []\n[files]\n"alpha/references/gone.md" = "x.md"', "nothing uses"),
        ],
    )
    def test_mistakes_are_reported(self, repo: Path, config: str, message: str):
        put(repo, ".github/codex/skills.toml", f'plugins = ["alpha", "beta"]\n{config}\n')
        code, out = run(repo)
        assert code == 1
        assert message in out

    def test_names_are_unique_across_plugins(self, repo: Path):
        put(repo, "beta/commands/one.md", skill())
        code, out = run(repo)
        assert code == 1
        assert "'one'" in out


class TestOverrides:
    BODY = "# One\n\n## Keep\n\nA\n\n## Swap\n\nold\n\n### Sub\n\nold\n\n## After\n\nB\n"

    def configure(self, root: Path, digest: str, heading: str = "Swap", new: str = "n.md") -> None:
        put(root, ".github/codex/overrides/n.md", "## Swap\n\nnew\n")
        put(root, "alpha/skills/one/SKILL.md", skill(self.BODY))
        put(
            root,
            ".github/codex/skills.toml",
            f'{CONFIG}[[sections]]\nfile = "alpha/skills/one/SKILL.md"\nheading = "{heading}"\n'
            f'with = "{new}"\nsha256 = "{digest}"\n',
        )

    def test_section_is_replaced_with_its_subsections(self, repo: Path):
        digest = hashlib.sha256(b"## Swap\n\nold\n\n### Sub\n\nold\n\n").hexdigest()
        self.configure(repo, digest)
        assert run(repo)[0] == 0
        text = (repo / "codex/alpha/skills/one/SKILL.md").read_text()
        assert text.endswith("# One\n\n## Keep\n\nA\n\n## Swap\n\nnew\n\n## After\n\nB\n")
        self.configure(repo, digest, new="")
        assert run(repo)[0] == 0
        text = (repo / "codex/alpha/skills/one/SKILL.md").read_text()
        assert text.endswith("# One\n\n## Keep\n\nA\n\n## After\n\nB\n")

    def test_changed_source_section_needs_a_person(self, repo: Path):
        self.configure(repo, "0" * 64)
        code, out = run(repo)
        assert code == 1
        assert "'Swap' changed" in out

    def test_heading_must_exist_once(self, repo: Path):
        self.configure(repo, "0" * 64, heading="Gone")
        assert "found 0 times" in run(repo)[1]

    def test_heading_inside_a_code_block_does_not_count(self):
        text = "## A\n\n```md\n## B\n```\n\n````md\n```\n## B\n```\n````\n\n## B\nx\n"
        start, end = cs.find_section(text, "B", "t")
        assert text[start:end] == "## B\nx\n"

    def test_whole_file_is_replaced(self, repo: Path):
        put(repo, ".github/codex/overrides/stub.md", "# Stub\n")
        put(
            repo,
            ".github/codex/skills.toml",
            f'{CONFIG}[files]\n"alpha/references/shared.md" = "stub.md"\n',
        )
        put(
            repo,
            "alpha/skills/one/SKILL.md",
            skill("See [s](../../references/shared.md).\n"),
        )
        assert run(repo)[0] == 0
        assert (repo / "codex/alpha/references/shared.md").read_text() == "# Stub\n"


class TestTextRules:
    def test_frontmatter_has_only_name_and_description(self, repo: Path):
        text = skill().replace("description: Does", 'description: |\n  Says "x": does')
        put(repo, "alpha/skills/one/SKILL.md", text)
        out = cs.Converter.load(repo).render(["one"])["alpha/skills/one/SKILL.md"]
        assert out.split("---\n")[1] == ('name: one\ndescription: "Says \\"x\\": does one thing"\n')

    def test_description_can_be_replaced(self, repo: Path):
        put(repo, ".github/codex/skills.toml", f'{CONFIG}[descriptions]\none = "Ask `/two`."\n')
        assert run(repo)[0] == 0
        text = (repo / "codex/alpha/skills/one/SKILL.md").read_text()
        assert 'description: "Ask `$two`."\n' in text

    def test_agent_call_over_several_lines(self, repo: Path):
        text = convert(
            repo,
            "```\nAgent(\n"
            '  description="Look at {N} files, then stop",\n'
            '  subagent_type="alpha:qa",\n'
            '  model="opus",\n'
            '  mode="bypassPermissions",\n'
            "  run_in_background=true,\n"
            "  prompt=<template with (brackets), commas -> and it's quoted>\n"
            ")\n```\n",
        )
        assert (
            "spawn_agent(\n"
            '  task_name="look_at_n_files_then_stop",\n'
            '  model="Astra",\n'
            "  message=<First read ../../references/roles/qa.md completely and act in that role. "
            "Then: template with (brackets), commas -> and it's quoted>,\n"
            '  fork_turns="none"\n)\n'
        ) in text

    def test_agent_call_on_one_line(self, repo: Path):
        text = convert(repo, 'Use `Agent(name="test-writer", model="haiku", prompt="a, b) c")`.\n')
        assert (
            '`spawn_agent(task_name="test_writer", model="Luna", message="a, b) c", '
            'fork_turns="none")`'
        ) in text

    def test_call_without_an_end_is_an_error(self, repo: Path):
        put(repo, "alpha/skills/one/SKILL.md", skill('Agent(name="x"\n'))
        code, out = run(repo)
        assert code == 1
        assert "call has no end" in out

    @pytest.mark.parametrize(
        ("call", "message"),
        [
            ('Agent(name="x", budget=3)', "nobody converts: budget"),
            ('Agent("x", "y")', "nobody converts: without a name"),
            ('SendMessage(message="x")', "has no `to`"),
            ('Agent(name="x", name="y")', "twice"),
        ],
    )
    def test_no_argument_is_dropped_silently(self, repo: Path, call: str, message: str):
        put(repo, "alpha/skills/one/SKILL.md", skill(f"{call}\n"))
        code, out = run(repo)
        assert code == 1
        assert message in out

    def test_quotes_inside_a_message_do_not_hide_the_end(self, repo: Path):
        text = convert(
            repo,
            '```\nSendMessage(to="team-lead",\n'
            '  message=\'{"a": "doesn\'t, run(\'x\', (y,))"}\',\n  summary="s")\n```\n\n'
            "## Next role\n\nDon't lose this, (or that).\n",
        )
        assert "message='{\"a\": \"doesn't, run('x', (y,))\"}'\n)\n```" in text
        assert "## Next role\n\nDon't lose this, (or that).\n" in text

    def test_call_never_runs_past_its_code_block(self, repo: Path):
        put(
            repo,
            "alpha/skills/one/SKILL.md",
            skill('```\nAgent(name="x\n```\n\nText.\n\n```\nAgent(name="y")\n```\n'),
        )
        code, out = run(repo)
        assert code == 1
        assert "call has no end" in out

    def test_messages_to_helpers_and_to_the_lead(self, repo: Path):
        text = convert(
            repo,
            'SendMessage(to="test-writer", message="go", summary="s")\n\n'
            "SendMessage(\n  to=<agentId>,    ← MUST be the id, not (the) name\n"
            '  message="again"\n)\n\n'
            'SendMessage(to="team-lead", message="done")\n',
        )
        assert 'followup_task(target="test_writer", message="go")' in text
        assert 'followup_task(\n  target=<agentId>,\n  message="again"\n)' in text
        assert 'send_message(target="team-lead", message="done")' in text

    def test_names_models_and_words(self, repo: Path):
        text = convert(
            repo,
            "Run `/alpha:two`, /one. Not src/one or hack/two/ or /one/x.\n"
            'Role `alpha:qa`, skill `alpha:one`, `Skill("two", "args")`.\n'
            "Opus, sonnet and haiku, not claude-opus-4 or opusculum.\n"
            "Use AskUserQuestion with $ARGUMENTS in CLAUDE.md.\n",
        )
        assert "Run `$two`, $one. Not src/one or hack/two/ or /one/x." in text
        assert 'Role `role:qa`, skill `one`, `$two("args")`.' in text
        assert "Astra, Sol and Luna, not claude-opus-4 or opusculum." in text
        assert "Use request_user_input_async with the user's request in CLAUDE.md." in text

    def test_links_follow_their_files(self, repo: Path):
        put(repo, "alpha/skills/one/notes.md", "Back to [one](SKILL.md#top).\n")
        put(repo, "gamma/readme.md", "x")
        text = convert(
            repo,
            "> **Note:** `{skill_dir}` refers to the folder.\n\n# One\n\n"
            "[{skill_dir}/../../references/shared.md](../../references/shared.md), "
            "[qa](../../agents/qa.md), [other](../../../gamma/readme.md), "
            "[web](https://example.com/a.md)\n",
        )
        assert "skill_dir" not in text
        assert "[references/shared.md](../../references/shared.md)" in text
        assert "[qa](../../references/roles/qa.md), other, [web](https://example.com/a.md)" in text

    def test_links_to_a_skill_that_is_not_published(self, repo: Path):
        put(repo, "beta/skills/three/references/extra.md", "[three](../SKILL.md)\n")
        put(repo, "alpha/skills/four/SKILL.md", skill())
        put(repo, "alpha/skills/four/references/extra.md", "[up](../SKILL.md)\n")
        put(
            repo,
            "alpha/skills/one/SKILL.md",
            skill("[four](../four/SKILL.md), [extra](../four/references/extra.md)\n"),
        )
        converter = cs.Converter.load(repo)
        files = converter.render(["one"])
        text = files["alpha/skills/one/SKILL.md"]
        assert "four, [extra](../../references/four/extra.md)" in text
        assert files["alpha/references/four/extra.md"] == "up\n"
        both = converter.render(["four", "one"])["alpha/skills/one/SKILL.md"]
        assert "[four](../four/SKILL.md), [extra](../four/references/extra.md)" in both

    def test_command_links_move_with_the_command(self, repo: Path):
        put(repo, "alpha/commands/two.md", skill("[s](../references/shared.md)\n"))
        files = cs.Converter.load(repo).render(["two"])
        assert "[s](../../references/shared.md)" in files["alpha/skills/two/SKILL.md"]
        assert "alpha/references/shared.md" in files

    def test_only_needed_references_are_copied(self, repo: Path):
        put(repo, "alpha/references/unused.md", "x")
        put(repo, "alpha/references/shared.md", "See [deep](deep.md).\n")
        put(repo, "alpha/references/deep.md", "x")
        put(repo, "alpha/skills/one/SKILL.md", skill("Read `shared.md`.\n"))
        files = cs.Converter.load(repo).render(["one"])
        assert sorted(f for f in files if "references" in f) == [
            "alpha/references/codex-runtime.md",
            "alpha/references/deep.md",
            "alpha/references/shared.md",
        ]


class TestSplitting:
    def test_long_skill_is_split_without_losing_text(self, repo: Path):
        sections = [f"## Part {n}\n\n```\n# not a heading\n\n{'x' * 2000}\n```\n" for n in range(9)]
        body = "# One\n\n" + "\n".join(sections)
        put(repo, "alpha/skills/one/SKILL.md", skill(body))
        files = cs.Converter.load(repo).render(["one"])
        head = files["alpha/skills/one/SKILL.md"]
        names = re.findall(r"^\d+\. \[(part-\d+\.md)\]", head, re.MULTILINE)
        parts = [files[f"alpha/skills/one/{name}"] for name in names]
        assert len(parts) > 2
        assert len(head.encode()) <= cs.MAX_SKILL_BYTES
        assert all(len(p.encode()) <= cs.MAX_SKILL_BYTES for p in parts)
        assert all(p.count("```") % 2 == 0 for p in parts)
        assert "".join("".join(parts).split()) == "".join(body.split())

    def test_size_counts_bytes_not_characters(self, repo: Path):
        put(repo, "alpha/skills/one/SKILL.md", skill("# One\n\n" + "é\n\n" * 2500))
        files = cs.Converter.load(repo).render(["one"])
        assert "alpha/skills/one/part-1.md" in files

    def test_block_above_the_limit_stays_whole(self):
        block = "```\n" + "x\n\n" * 200 + "```\n"
        parts = cs.split_body(f"a\n\n{block}\nb\n", 100)
        assert any(block in part for part in parts)


class TestValidation:
    @pytest.mark.parametrize(
        ("name", "text", "message"),
        [
            ("a/plugin.json", "{}", "refuses"),
            ("a/.mcp.json", "{}", "refuses"),
            ("a/skills/x/SKILL.md", "x" * 7501, "limit"),
            ("a/data.json", "{", "not valid JSON"),
            ("a/x.md", "[up](../../outside.md)", "leaves the copy"),
            ("a/x.md", "[abs](/etc/x.md)", "leaves the copy"),
            ("a/x.md", "[gone](references/gone.md)", "no target"),
            ("a/x.md", 'subagent_type="x"', "Claude syntax"),
            ("a/x.md", "TaskCreate", "Claude syntax"),
            ("a/x.md", 'model="opus"', "Claude syntax"),
        ],
    )
    def test_bad_output_is_refused(self, name: str, text: str, message: str):
        with pytest.raises(cs.ConversionError, match=message):
            cs.validate({name: text})

    def test_legitimate_text_passes(self):
        cs.validate({"a/x.md": "Read CLAUDE.md, ask Claude. [API](docs/api.md)\n"})

    def test_description_has_a_limit(self, repo: Path):
        put(repo, "alpha/skills/one/SKILL.md", skill(description="x" * 1025))
        assert "longer than 1024" in run(repo)[1]

    def test_source_symlink_is_refused(self, repo: Path, tmp_path: Path):
        secret = put(tmp_path, "secret.md", "secret")
        (repo / "alpha/skills/one/notes.md").symlink_to(secret)
        code, out = run(repo)
        assert code == 1
        assert "symlinks are not copied" in out

    def test_binary_or_script_is_refused(self, repo: Path):
        put(repo, "alpha/skills/one/run.sh", "true")
        assert "only .md and .json" in run(repo)[1]


class TestCodexDefaults:
    """Codex skips questions and models unless a skill clearly requires them."""

    AGENT = "---\nname: qa\ndescription: Tests\nmodel: haiku\n---\n\n# QA\n\nLook closely.\n"

    def test_role_brings_its_own_model(self, repo):
        put(repo, "alpha/agents/qa.md", self.AGENT)
        text = convert(repo, 'Agent(subagent_type="alpha:qa", prompt="Go")\n')
        assert 'model="Luna"' in text

    def test_model_of_the_call_wins(self, repo):
        put(repo, "alpha/agents/qa.md", self.AGENT)
        text = convert(repo, 'Agent(subagent_type="alpha:qa", model="opus", prompt="Go")\n')
        assert 'model="Astra"' in text
        assert "Luna" not in text

    def test_call_without_role_or_model_names_none(self, repo):
        text = convert(repo, 'Agent(name="x", prompt="Go")\n')
        assert "model=" not in text

    def test_role_file_names_its_model(self, repo):
        put(repo, "alpha/agents/qa.md", self.AGENT)
        put(repo, "alpha/skills/one/SKILL.md", skill("Spawn `alpha:qa`.\n"))
        files = cs.Converter.load(repo).render(["one"])
        assert files["alpha/references/roles/qa.md"].startswith("Model for this role: Luna.\n")

    def test_skill_that_asks_says_that_questions_are_required(self, repo):
        text = convert(repo, "Ask with `AskUserQuestion`.\n")
        assert cs.QUESTIONS_NOTE in text
        assert cs.QUESTIONS_NOTE not in convert(repo, "Ask nobody.\n")

    def test_left_out_skill_is_not_offered(self, repo):
        put(repo, "alpha/skills/gone/SKILL.md", skill())
        put(repo, ".github/codex/skills.toml", CONFIG + '[excluded]\ngone = "no tool"\n')
        text = convert(repo, "See `/alpha:gone` and `/gone`.\n")
        assert "$gone" not in text
        assert text.count("gone (not available in Codex)") == 2

    def test_skill_with_notes_says_where_they_are(self, repo):
        assert cs.NOTES_NOTE in convert(repo, "Read `{memory_dir}/PROJECT.md`.\n")
        assert cs.NOTES_NOTE not in convert(repo, "Read the code.\n")

    def test_default_agent_type_starts_fresh(self, repo):
        text = convert(repo, 'Launch one (`Agent`, `subagent_type: "general-purpose"`).\n')
        assert 'fork_turns="none"' in text
        assert "general-purpose" not in text


class TestUnknownSources:
    """What no rule covers has to fail instead of being copied or dropped."""

    def check(self, root: Path, message: str) -> None:
        code, out = run(root)
        assert code == 1
        assert message in out

    @pytest.mark.parametrize(
        "line", ["disable-model-invocation: true", "new_key: 1", "model: opus"]
    )
    def test_unknown_skill_frontmatter(self, repo, line):
        put(repo, "alpha/skills/one/SKILL.md", skill().replace("allowed", f"{line}\nallowed", 1))
        self.check(repo, f"nobody converts: {line.split(':')[0]}")

    def test_unknown_agent_frontmatter(self, repo):
        put(repo, "alpha/agents/qa.md", skill().replace("allowed-tools: Bash", "hooks: x"))
        put(repo, "alpha/skills/one/SKILL.md", skill("Spawn `alpha:qa`.\n"))
        self.check(repo, "frontmatter that nobody converts: hooks")

    def test_unknown_listed_tool(self, repo):
        text = skill().replace("Bash", "Bash(git:*), mcp__x__y, BrandNewTool")
        put(repo, "alpha/skills/one/SKILL.md", text)
        self.check(repo, "tools that nobody converts: BrandNewTool")

    @pytest.mark.parametrize(
        "body",
        [
            'Agent(name="x", subagent_type="other:worker", prompt="Go")',
            'Agent(name="x", subagent_type="other:qa", prompt="Go")',
            'Start one (`subagent_type: "other:worker"`).',
        ],
    )
    def test_unknown_agent_type(self, repo, body):
        put(repo, "alpha/skills/one/SKILL.md", skill(body + "\n"))
        self.check(repo, "nobody converts: other:")

    @pytest.mark.parametrize("tool", ["TodoWrite", "ExitPlanMode", "ExitWorktree", "NotebookEdit"])
    def test_claude_tool_in_text(self, repo, tool):
        put(repo, "alpha/skills/one/SKILL.md", skill(f"Call {tool} first.\n"))
        self.check(repo, f"Claude syntax left: {tool}")

    def test_command_that_runs_before_the_skill(self, repo):
        put(repo, "alpha/skills/one/SKILL.md", skill("Status: !`git status`\n"))
        self.check(repo, "Claude syntax left")
        assert "`!`" in convert(repo, "The `!` sign and wow!\n")

    def test_broken_link_next_to_the_file(self, repo):
        put(repo, "alpha/skills/one/SKILL.md", skill("[x](./gone.md)\n"))
        self.check(repo, "link ./gone.md has no target")

    def test_teams_note_takes_no_other_line_with_it(self, repo):
        text = convert(repo, f"{cs.TEAMS_NOTE}\nNever delete user data without asking.\n")
        assert "Never delete user data without asking." in text
        assert "Agent teams" not in text

    def test_changed_teams_note_fails(self, repo):
        body = "Set `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`. Never delete user data.\n"
        put(repo, "alpha/skills/one/SKILL.md", skill(body))
        self.check(repo, "Claude syntax left: CLAUDE_CODE_EXPERIMENTAL")


class TestReadOnlyRoles:
    @pytest.mark.parametrize(
        ("tools", "limited"),
        [("tools: Read, Bash\n", True), ("tools: Read, Edit\n", False), ("", False)],
    )
    def test_role_without_write_tools_says_so(self, repo, tools, limited):
        text = f"---\nname: qa\ndescription: Tests\n{tools}---\n\n# QA\n"
        put(repo, "alpha/agents/qa.md", text)
        put(repo, "alpha/skills/one/SKILL.md", skill("Spawn `alpha:qa`.\n"))
        files = cs.Converter.load(repo).render(["one"])
        assert (cs.READ_ONLY_NOTE in files["alpha/references/roles/qa.md"]) is limited


class TestServerAgreement:
    def test_empty_list_fails(self, repo):
        put(repo, ".github/codex/skills.toml", CONFIG.replace('"one"', ""))
        code, out = run(repo)
        assert code == 1
        assert "empty list" in out

    def test_long_name_fails(self, repo):
        put(repo, f"alpha/skills/{'a' * 65}/SKILL.md", skill())
        assert "not a valid skill name" in run(repo)[1]

    def test_folder_that_was_not_generated_fails(self, repo):
        assert run(repo)[0] == 0
        (repo / "codex/alpha/skills/evil").mkdir()
        code, out = run(repo, "--check")
        assert code == 1
        assert "alpha/skills/evil: folder not generated" in out

    def test_symlinked_output_fails(self, repo):
        assert run(repo)[0] == 0
        (repo / "codex").rename(repo / "elsewhere")
        (repo / "codex").symlink_to(repo / "elsewhere")
        code, out = run(repo, "--check")
        assert code == 1
        assert "codex: is a symlink" in out

    @pytest.mark.parametrize("extra", ["folder", "entry"])
    def test_manifest_has_to_match_the_folders(self, repo, extra):
        files = cs.Converter.load(repo).render(["one"])
        if extra == "folder":
            files["alpha/skills/evil/SKILL.md"] = "# Evil\n"
        else:
            del files["alpha/skills/one/SKILL.md"]
        with pytest.raises(cs.ConversionError, match="folder and manifest differ"):
            cs.validate(files)

    def test_link_out_of_the_repository_fails(self, repo):
        put(repo.parent, "secret.md", "# Secret\n")
        put(repo, "alpha/skills/one/SKILL.md", skill("[x](../../../../secret.md)\n"))
        code, out = run(repo)
        assert code == 1
        assert "leaves the repository" in out


def test_terms_for_public_texts_keep_both_sets():
    guide = (REPO_ROOT / "codex/code-quality/references/codex-runtime.md").read_text("utf-8")
    for term in ("Opus", "Sonnet", "Haiku", "Astra", "Sol", "Luna", "/fix", "$fix", "/swarm"):
        assert f"`{term}`" in guide
