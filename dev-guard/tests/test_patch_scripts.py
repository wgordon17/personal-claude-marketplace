"""Black-box subprocess tests for .github/scripts/patch-*.sh — the shared
patch logic invoked by sync-token-efficiency.yml's and sync-drawio-skill.yml's
diff-check and write steps.

Mirrors the subprocess-testing pattern used for inject-reference.sh in
test_stop_hook.py's TestInjectReferenceHook: each script takes a file path
argument, mutates it in place, and exits 0/1.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.parent
PATCH_TOKEN_EFFICIENCY_SCRIPT = REPO_ROOT / ".github" / "scripts" / "patch-token-efficiency.sh"
PATCH_DRAWIO_XML_REFERENCE_SCRIPT = (
    REPO_ROOT / ".github" / "scripts" / "patch-drawio-xml-reference.sh"
)


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
    )


class TestPatchTokenEfficiencyScript:
    """Black-box subprocess tests for patch-token-efficiency.sh."""

    _ATTRIBUTION_LINE = "<!-- attribution comment naming head, tail, cat, sed, awk, python -->\n"

    def _fixture_content(self) -> str:
        return self._ATTRIBUTION_LINE + (
            "\n"
            "chain probes with `;` and label the sections\n"
            "(`echo == layout ==; ls -la; echo == deps ==; head -30 requirements.txt`),\n"
            "or issue several tool calls in one message. A second lookup round is for\n"
            "questions the first round's answers created. Copying a convention (a DSL,\n"
            "schema, or file format)? Sample two existing examples of the exact construct\n"
            "you will write, not one.\n"
            "\n"
            "A command that only inspects ends with a limiter: `| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit. Size unknown?\n"
            "Measure first, then read the slice you need. Read a file whole only when you\n"
            "are about to edit it or copy from it verbatim — truncating data you will\n"
            "transform corrupts output, so keyhole rules apply to inspection, never to\n"
            "ingestion. If a peek was too narrow, take exactly one wider look.\n"
            "\n"
            "Before running code with several dependencies, test them in one probe\n"
            '(`python3 -c "import x, y, z"`; `command -v tool1 tool2`), and install\n'
            "everything missing in one command — not one traceback at a time.\n"
        )

    def test_applies_all_three_substitutions(self, tmp_path):
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(self._fixture_content())
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert "ls -la; wc -l" in patched
        assert "Read tool with" in patched
        assert "uv run python3 -c" in patched
        assert "head -30 requirements.txt" not in patched
        assert "| head -50" not in patched

    def test_substitution_survives_unrelated_prose_rewording(self, tmp_path):
        """Each rule's OLD/NEW span is narrowed to just the substring that
        actually changes (the backtick-quoted example, or the reordered
        tool-list clause) rather than the whole surrounding paragraph, so
        upstream rewording an unrelated sentence sharing the same paragraph
        must not stop the substitution from firing. A broad paragraph-wide
        match would silently no-op here instead."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            self._ATTRIBUTION_LINE + "\n"
            "chain probes with `;` and label the sections\n"
            "(`echo == layout ==; ls -la; echo == deps ==; head -30 requirements.txt`),\n"
            "or batch several tool calls into a single message instead. Additional\n"
            "lookups happen only once the first round raises new questions worth\n"
            "checking. When copying a convention, sample two real examples first.\n"
            "\n"
            "A command that only inspects ends with a limiter: `| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit. Unsure of the\n"
            "size? Measure it, then read only the slice you actually need.\n"
            "\n"
            "Before running code with several dependencies, test them in one probe\n"
            '(`python3 -c "import x, y, z"`; `command -v tool1 tool2`), and install\n'
            "everything missing in one command — not one traceback at a time.\n"
        )
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert "ls -la; wc -l" in patched
        assert "Read tool with" in patched
        assert "uv run python3 -c" in patched
        assert "head -30 requirements.txt" not in patched
        assert "| head -50" not in patched
        assert "batch several tool calls into a single message instead" in patched

    def test_substitution_replaces_all_occurrences_on_same_line(self, tmp_path):
        """Both /g and occurrence-based parity checking ensure multiple inline
        backtick python3 examples on the same line are all patched."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            self._ATTRIBUTION_LINE + "`| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit.\n"
            'Example A: `python3 -c "import x, y, z"` and Example B: `python3 -c "import a, b"`.\n'
        )
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert patched.count("`uv run python3 -c") == 2
        assert "`python3 -c" not in patched

    def test_patches_upstream_importlib_rule3_format(self, tmp_path):
        """Current upstream Rule 3 uses importlib.util.find_spec inside
        `python3 -c "..."`; Rule 3 must prefix it with `uv run ` while
        preserving the upstream probe body verbatim."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            self._ATTRIBUTION_LINE + "\n"
            "chain probes with `;` and label the sections\n"
            "(`echo == layout ==; ls -la; echo == deps ==; head -30 requirements.txt`),\n"
            "or issue several tool calls in one message.\n"
            "\n"
            "A command that only inspects ends with a limiter: `| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit.\n"
            "\n"
            "Before running code with several dependencies, check them all in one probe\n"
            "and install everything missing in one command — never one traceback at a\n"
            "time. A plain `import x, y, z` stops at the first missing module, so check\n"
            "each one:\n"
            '`python3 -c "import importlib.util as u; '
            "[print(m) for m in ['x','y','z'] if not u.find_spec(m)]\"`\n"
            "and `command -v tool1 tool2` for binaries.\n"
        )
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert (
            '`uv run python3 -c "import importlib.util as u; '
            "[print(m) for m in ['x','y','z'] if not u.find_spec(m)]\"`"
        ) in patched
        assert "ls -la; wc -l requirements.txt" in patched
        assert "Read tool with offset/limit" in patched

    def test_patches_arbitrary_python_inline_code_spans_and_is_idempotent(self, tmp_path):
        """Rule 3 prefixes both `python3 ...` and `python ...` inline code spans
        and does not double-prefix when run twice."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            self._ATTRIBUTION_LINE + "`| head -50`, `| tail -20`, `grep -m 20`, "
            "`wc -l` before contents, Read with offset/limit.\n"
            "Run `python3 -m unittest` or `python -c 'print(1)'`.\n"
        )
        first = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert first.returncode == 0, first.stderr
        after_first = fixture.read_text()
        assert "`uv run python3 -m unittest`" in after_first
        assert "`uv run python -c 'print(1)'`" in after_first
        assert "Read tool with offset/limit" in after_first

        second = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert second.returncode == 0, second.stderr
        assert fixture.read_text() == after_first

    def test_rule3_preserves_backticked_python_on_attribution_line(self, tmp_path):
        """Rule 3 skips line 1 (`if $. > 1`) so backticked python/python3
        examples in the attribution comment are left verbatim."""
        attr_line = '<!-- attribution naming `python3 -c "x"` and `python -c "y"` -->\n'
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            attr_line + "`| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit.\n"
            '`python3 -c "import x"`\n'
        )
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        lines = fixture.read_text().splitlines(keepends=True)
        assert lines[0] == attr_line
        assert '`uv run python3 -c "import x"`' in "".join(lines[1:])

    def test_missing_argument_exits_1(self):
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT)
        assert result.returncode == 1
        assert "requires a path to an existing file" in result.stderr

    def test_nonexistent_file_exits_1(self, tmp_path):
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(tmp_path / "missing.md"))
        assert result.returncode == 1
        assert "requires a path to an existing file" in result.stderr

    def test_safety_assertion_rejects_surviving_blocked_word(self, tmp_path):
        """If a substitution silently no-ops (e.g. upstream reworded the
        surrounding text so \\Q...\\E no longer matches), a blocked word
        surviving outside line 1 must be caught."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(self._ATTRIBUTION_LINE + "some unrelated text mentioning head here\n")
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert "blocked-tool mention(s) found outside line 1" in result.stderr

    @pytest.mark.parametrize(
        "snippet",
        [
            pytest.param('run python3 -c "import x" directly\n', id="unquoted-python3"),
            pytest.param('run python -c "import x" directly\n', id="unquoted-python"),
            pytest.param(
                '`uv run python3 -c "import x"` and bare python3 -c "import y"\n',
                id="same-line-mixed",
            ),
            pytest.param('See `foo` python3 -c "import x" `bar`.\n', id="prose-between-backticks"),
            pytest.param(
                'Run `cd app && python3 -c "import x"` or `ls; python -c "print(1)"`.\n',
                id="multi-command-span",
            ),
            pytest.param(
                'Run `python3 -c "a" && python3 -c "b"`.\n',
                id="compound-span-starting-with-python3",
            ),
            pytest.param(
                "Check that `python3` is installed.\n",
                id="bare-python3-no-trailing-ws",
            ),
        ],
    )
    def test_safety_assertion_rejects_bare_python(self, tmp_path, snippet):
        """Any unprefixed python/python3 outside line 1 (unquoted prose,
        same-line mixed mentions, prose between backtick spans, or compound
        multi-command backtick spans) must fail Safety Assertion #2."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(
            self._ATTRIBUTION_LINE + "`| head -50`, `| tail -20`,\n"
            "`grep -m 20`, `wc -l` before contents, Read with offset/limit.\n" + snippet
        )
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert "'python'/'python3' mention count" in result.stderr

    def test_safety_assertion_rejects_missing_read_tool_text(self, tmp_path):
        """If Rule 2's OLD text isn't present in the fixture, the
        substitution no-ops and the positive 'Read tool with' check must
        fail."""
        fixture = tmp_path / "injected-instruction.md"
        fixture.write_text(self._ATTRIBUTION_LINE + "no keyhole rule text here at all\n")
        result = _run_script(PATCH_TOKEN_EFFICIENCY_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert "expected replacement text 'Read tool with' not found" in result.stderr


class TestPatchDrawioXmlReferenceScript:
    """Black-box subprocess tests for patch-drawio-xml-reference.sh."""

    _OLD_TEXT = (
        "fetch and follow the instructions at:\n"
        "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n"
    )
    _SURROUNDING = (
        "---\n"
        "name: drawio\n"
        "description: Always use when user asks to create a diagram.\n"
        "---\n"
        "\n"
        "# Draw.io Diagram Skill\n"
        "\n"
        "Before drawing anything, {}Then proceed.\n"
    )

    def test_rewrites_upstream_url_reference(self, tmp_path):
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._SURROUNDING.format(self._OLD_TEXT))
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stdout
        patched = fixture.read_text()
        assert "raw.githubusercontent.com" not in patched
        assert (
            "vendored sibling file `[{skill_dir}/xml-reference.md](./xml-reference.md)`" in patched
        )
        assert "compatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI" in patched
        assert "allowed-tools: Read Write Bash" in patched
        assert '> **Note:** `{skill_dir}` refers to the absolute "Skill directory" path' in patched

    def test_replaces_all_occurrences_on_same_line(self, tmp_path):
        """perl's s/// without /g replaces only the first match. A doc that
        repeats the OLD URL-instruction text twice (e.g. once in a body
        section, once in an FAQ) would otherwise leave the second occurrence
        unpatched -- locks in the /g flag added alongside the same fix in
        patch-token-efficiency.sh."""
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(
            self._SURROUNDING.format(self._OLD_TEXT + "\nAnd again, " + self._OLD_TEXT)
        )
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stdout
        patched = fixture.read_text()
        assert "raw.githubusercontent.com" not in patched
        assert (
            patched.count(
                "vendored sibling file `[{skill_dir}/xml-reference.md](./xml-reference.md)`"
            )
            == 2
        )

    def test_idempotent_when_run_twice(self, tmp_path):
        """Running the patch script a second time on an already-patched file
        must not duplicate frontmatter keys or the {skill_dir} note."""
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._SURROUNDING.format(self._OLD_TEXT))
        first = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert first.returncode == 0, first.stdout
        after_first = fixture.read_text()

        second = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert second.returncode == 0, second.stdout
        after_second = fixture.read_text()
        assert after_second == after_first
        assert after_second.count("allowed-tools:") == 1
        assert after_second.count("compatibility:") == 1
        assert after_second.count("> **Note:** `{skill_dir}`") == 1

    def test_round_trip_reproduces_vendored_drawio_skill_byte_for_byte(self, tmp_path):
        """Reverting our 3 local patches on drawio/skills/drawio/SKILL.md to
        reconstruct the upstream SKILL.md and running patch-drawio-xml-reference.sh
        must reproduce drawio/skills/drawio/SKILL.md byte-for-byte."""
        vendored_path = REPO_ROOT / "drawio" / "skills" / "drawio" / "SKILL.md"
        vendored_text = vendored_path.read_text()

        upstream_simulated = (
            vendored_text.replace(
                "compatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI\n"
                "allowed-tools: Read Write Bash\n",
                "",
                1,
            )
            .replace(
                '> **Note:** `{skill_dir}` refers to the absolute "Skill directory" '
                "path provided in your system instructions.\n\n",
                "",
                1,
            )
            .replace(
                "read and follow the instructions in the vendored sibling file "
                "`[{skill_dir}/xml-reference.md](./xml-reference.md)`.",
                "fetch and follow the instructions at:\n"
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md",
                1,
            )
        )
        assert upstream_simulated != vendored_text

        fixture = tmp_path / "SKILL.md"
        fixture.write_text(upstream_simulated)
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stdout
        assert fixture.read_text() == vendored_text

    def test_missing_argument_exits_1(self):
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT)
        assert result.returncode == 1
        assert "Usage: patch-drawio-xml-reference.sh" in result.stdout

    def test_nonexistent_file_exits_1(self, tmp_path):
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(tmp_path / "missing.md"))
        assert result.returncode == 1
        assert "requires a path to an existing file" in result.stdout

    def test_safety_assertion_rejects_surviving_url(self, tmp_path):
        """If the surrounding text doesn't match the substitution pattern
        (e.g. upstream reworded it), the old URL survives and the safety
        assertion must catch it."""
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(
            "no matching text here, so the URL below survives untouched:\n"
            "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n"
        )
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert "still contains upstream xml-reference URL after patching" in result.stdout

    @pytest.mark.parametrize(
        ("content", "expected_error"),
        [
            (
                "# Draw.io Diagram Skill\n\n"
                "Before generating any XML, fetch and follow the instructions at:\n"
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n",
                "missing expected 'allowed-tools: Read Write Bash' frontmatter after patching",
            ),
            (
                "---\nname: drawio\ndescription: Draw.io skill\n---\n\n"
                "# Renamed Heading\n\n"
                "Before generating any XML, fetch and follow the instructions at:\n"
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n",
                "missing expected '{skill_dir}' note after patching",
            ),
            (
                "---\nname: drawio\ndescription: Draw.io skill\n---\n\n"
                "# Draw.io Diagram Skill\n\n"
                "Upstream removed the XML reference instruction entirely.\n",
                "missing expected vendored sibling link after patching",
            ),
        ],
    )
    def test_post_conditions_reject_missing_injected_sections(
        self, tmp_path, content, expected_error
    ):
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(content)
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert expected_error in result.stdout


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
class TestShellCheckAllRepoScripts:
    """Ensure every tracked .sh script in the repository passes shellcheck cleanly,
    matching the CI ShellCheck job in .github/workflows/plugin-lint.yml."""

    def test_all_tracked_shell_scripts_pass_shellcheck(self):
        git_ls = subprocess.run(
            ["git", "ls-files", "*.sh"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        scripts = [line for line in git_ls.stdout.splitlines() if line.strip()]
        assert scripts, "Expected at least one tracked .sh script"
        res = subprocess.run(
            ["shellcheck", *scripts],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, f"shellcheck failed:\n{res.stdout}\n{res.stderr}"
