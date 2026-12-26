"""Black-box subprocess tests for .github/scripts/patch-*.sh — the shared
patch logic invoked by sync-token-efficiency.yml's and sync-drawio-skill.yml's
diff-check and write steps.

Mirrors the subprocess-testing pattern used for inject-reference.sh in
test_stop_hook.py's TestInjectReferenceHook: each script takes a file path
argument, mutates it in place, and exits 0/1.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.parent
PATCH_TOKEN_EFFICIENCY_SCRIPT = REPO_ROOT / ".github" / "scripts" / "patch-token-efficiency.sh"
PATCH_DRAWIO_XML_REFERENCE_SCRIPT = (
    REPO_ROOT / ".github" / "scripts" / "patch-drawio-xml-reference.sh"
)
PATCH_DRAWIO_FIND_SHAPES_SCRIPT = REPO_ROOT / ".github" / "scripts" / "patch-drawio-find-shapes.sh"
CHECK_DRAWIO_SYNC_SCRIPT = REPO_ROOT / ".github" / "scripts" / "check-drawio-sync.sh"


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

    _MERMAID_BLOCK = (
        "When authoring Mermaid, fetch and follow the shared Mermaid reference:\n\n"
        "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/mermaid-reference.md\n"
    )
    _XML_ESSENTIALS_BLOCK = (
        "Before authoring XML, fetch and follow the condensed XML rules:\n"
        "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-essentials.md\n"
    )
    _XML_REF_BLOCK = (
        "When needed, also fetch the full XML reference:\n"
        "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n"
    )
    _SCRIPT_LINE = "Run `node <skill-folder>/scripts/find-shapes.js` for icons.\n"

    def _fixture_content(self, body: str | None = None) -> str:
        if body is None:
            body = (
                f"{self._SCRIPT_LINE}\n"
                f"{self._MERMAID_BLOCK}\n"
                f"{self._XML_ESSENTIALS_BLOCK}\n"
                f"{self._XML_REF_BLOCK}"
            )
        return (
            "---\n"
            "name: drawio\n"
            'description: "Always use when user asks to create a diagram."\n'
            "---\n"
            "\n"
            "# Draw.io Diagram Skill\n"
            "\n"
            f"{body}"
        )

    def test_rewrites_upstream_urls_and_skill_folder(self, tmp_path):
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._fixture_content())
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert "raw.githubusercontent.com" not in patched
        assert "<skill-folder>" not in patched
        assert "node {skill_dir}/scripts/find-shapes.js" in patched
        for ref in ("mermaid-reference.md", "xml-essentials.md", "xml-reference.md"):
            assert f"Vendored sibling file: `[{{skill_dir}}/{ref}](./{ref})`" in patched
        assert "read and follow the shared Mermaid reference:" in patched
        assert "read and follow the condensed XML rules:" in patched
        assert "also read the full XML reference:" in patched
        assert "compatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI" in patched
        assert "allowed-tools: Read Write Bash" in patched
        assert '> **Note:** `{skill_dir}` refers to the absolute "Skill directory" path' in patched

    def test_replaces_all_occurrences_including_duplicates(self, tmp_path):
        """perl's s/// with /g must replace repeated occurrences of both URL
        blocks and <skill-folder> placeholders across the document."""
        body = (
            f"{self._SCRIPT_LINE}"
            "And again: `node <skill-folder>/scripts/mermaid-to-drawio.js`\n\n"
            f"{self._MERMAID_BLOCK}\n"
            f"{self._XML_ESSENTIALS_BLOCK}\n"
            f"{self._XML_REF_BLOCK}\n"
            f"{self._XML_REF_BLOCK}"
        )
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._fixture_content(body))
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert "raw.githubusercontent.com" not in patched
        assert "<skill-folder>" not in patched
        assert patched.count("{skill_dir}/scripts/") == 2
        assert (
            patched.count(
                "Vendored sibling file: `[{skill_dir}/xml-reference.md](./xml-reference.md)`"
            )
            == 2
        )

    def test_idempotent_when_run_twice(self, tmp_path):
        """Running the patch script a second time on an already-patched file
        must not duplicate frontmatter keys or the {skill_dir} note."""
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._fixture_content())
        first = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert first.returncode == 0, first.stderr
        after_first = fixture.read_text()

        second = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert second.returncode == 0, second.stderr
        after_second = fixture.read_text()
        assert after_second == after_first
        assert after_second.count("allowed-tools:") == 1
        assert after_second.count("compatibility:") == 1
        assert after_second.count("> **Note:** `{skill_dir}`") == 1

    def test_round_trip_reproduces_vendored_drawio_skill_byte_for_byte(self, tmp_path):
        """Reverting our local patches on drawio/skills/drawio/SKILL.md to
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
            .replace("node {skill_dir}/scripts/", "node <skill-folder>/scripts/")
            .replace(
                "When authoring Mermaid, read and follow",
                "When authoring Mermaid, fetch and follow",
                1,
            )
            .replace(
                "Before authoring XML, read and follow",
                "Before authoring XML, fetch and follow",
                1,
            )
            .replace("also read the full XML reference", "also fetch the full XML reference", 1)
            .replace(
                "Vendored sibling file: "
                "`[{skill_dir}/mermaid-reference.md](./mermaid-reference.md)`",
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/"
                "mermaid-reference.md",
                1,
            )
            .replace(
                "Vendored sibling file: `[{skill_dir}/xml-essentials.md](./xml-essentials.md)`",
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-essentials.md",
                1,
            )
            .replace(
                "Vendored sibling file: `[{skill_dir}/xml-reference.md](./xml-reference.md)`",
                "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md",
                1,
            )
        )
        assert upstream_simulated != vendored_text
        assert upstream_simulated.count("node <skill-folder>/scripts/") >= 1

        fixture = tmp_path / "SKILL.md"
        fixture.write_text(upstream_simulated)
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        assert fixture.read_text() == vendored_text

    def test_partial_frontmatter_injects_only_missing_key(self, tmp_path):
        """If compatibility: is already present without allowed-tools: (or vice
        versa), only the missing key is injected without duplicating the existing one."""
        with_compat_only = self._fixture_content().replace(
            "\n---\n",
            "\ncompatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI\n---\n",
            1,
        )
        fixture_a = tmp_path / "compat-only.md"
        fixture_a.write_text(with_compat_only)
        res_a = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture_a))
        assert res_a.returncode == 0, res_a.stderr
        patched_a = fixture_a.read_text()
        assert patched_a.count("compatibility:") == 1
        assert patched_a.count("allowed-tools:") == 1

        with_tools_only = self._fixture_content().replace(
            "\n---\n",
            "\nallowed-tools: Read Write Bash\n---\n",
            1,
        )
        fixture_b = tmp_path / "tools-only.md"
        fixture_b.write_text(with_tools_only)
        res_b = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture_b))
        assert res_b.returncode == 0, res_b.stderr
        patched_b = fixture_b.read_text()
        assert patched_b.count("compatibility:") == 1
        assert patched_b.count("allowed-tools:") == 1

    def test_fetch_word_boundary_and_multiple_fetch_tokens(self, tmp_path):
        """Only the last whole-word 'fetch' before the colon is rewritten;
        'prefetch' and earlier 'fetch' occurrences on the same line stay intact."""
        body = (
            f"{self._SCRIPT_LINE}\n"
            f"{self._MERMAID_BLOCK}\n"
            f"{self._XML_ESSENTIALS_BLOCK}\n"
            "Do not prefetch; either fetch locally or fetch the full XML reference:\n"
            "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n"
        )
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._fixture_content(body))
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert (
            "Do not prefetch; either fetch locally or read the full XML reference:\n"
            "Vendored sibling file: `[{skill_dir}/xml-reference.md](./xml-reference.md)`"
        ) in patched

    def test_missing_argument_exits_1(self):
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT)
        assert result.returncode == 1
        assert "Usage: patch-drawio-xml-reference.sh" in result.stderr

    def test_nonexistent_file_exits_1(self, tmp_path):
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(tmp_path / "missing.md"))
        assert result.returncode == 1
        assert "requires a path to an existing file" in result.stderr

    @pytest.mark.parametrize(
        "extra_url",
        [
            "no matching text here, so the URL below survives untouched:\n"
            "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n",
            "Also fetch the style reference:\n"
            "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/style-reference.md\n",
            "Trailing space after colon fails closed — fetch reference: \n"
            "https://raw.githubusercontent.com/jgraph/drawio-mcp/main/shared/xml-reference.md\n",
        ],
    )
    def test_safety_assertion_rejects_surviving_url(self, tmp_path, extra_url):
        """Any surviving raw.githubusercontent.com URL (from reworded surrounding
        text, trailing space after colon, or a newly added upstream reference)
        must trip Post-condition 1."""
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(self._fixture_content() + "\n" + extra_url)
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert (
            "still contains upstream raw.githubusercontent.com URL after patching" in result.stderr
        )

    @pytest.mark.parametrize(
        ("mutate", "expected_error"),
        [
            (
                lambda text: text.split("\n# Draw.io Diagram Skill", 1)[1].lstrip("\n"),
                "missing expected 'allowed-tools: Read Write Bash' frontmatter after patching",
            ),
            (
                lambda text: text.replace(
                    "\n---\n",
                    "\ncompatibility: Something unexpected\n---\n",
                    1,
                ),
                "missing expected 'compatibility:' frontmatter after patching",
            ),
            (
                lambda text: text.replace("# Draw.io Diagram Skill", "# Renamed Heading", 1),
                "missing expected '{skill_dir}' note after patching",
            ),
            (
                lambda text: text.replace(TestPatchDrawioXmlReferenceScript._MERMAID_BLOCK, "", 1),
                "missing expected vendored sibling link for mermaid-reference.md after patching",
            ),
            (
                lambda text: text.replace(
                    TestPatchDrawioXmlReferenceScript._XML_ESSENTIALS_BLOCK, "", 1
                ),
                "missing expected vendored sibling link for xml-essentials.md after patching",
            ),
            (
                lambda text: text.replace(TestPatchDrawioXmlReferenceScript._XML_REF_BLOCK, "", 1),
                "missing expected vendored sibling link for xml-reference.md after patching",
            ),
        ],
    )
    def test_post_conditions_reject_missing_injected_sections(
        self, tmp_path, mutate, expected_error
    ):
        fixture = tmp_path / "SKILL.md"
        fixture.write_text(mutate(self._fixture_content()))
        result = _run_script(PATCH_DRAWIO_XML_REFERENCE_SCRIPT, str(fixture))
        assert result.returncode == 1
        assert expected_error in result.stderr


class TestPatchDrawioFindShapesScript:
    """Black-box subprocess tests for patch-drawio-find-shapes.sh."""

    _SHA = "43cbb800b53778f4b60de21ae4d9d94e8c57be2c"
    _ALT_SHA = "0123456789abcdef0123456789abcdef01234567"
    _SAMPLE_JS = (
        'var INDEX_URL = "https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@main/'
        'shape-search/search-index.json";\n'
    )

    def test_pins_main_to_sha_including_duplicates(self, tmp_path):
        fixture = tmp_path / "find-shapes.js"
        fixture.write_text(self._SAMPLE_JS + self._SAMPLE_JS.replace("INDEX_URL", "BACKUP_URL"))
        result = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(fixture), self._SHA)
        assert result.returncode == 0, result.stderr
        patched = fixture.read_text()
        assert "@main" not in patched
        assert patched.count(f"jgraph/drawio-mcp@{self._SHA}/shape-search/search-index.json") == 2

    def test_idempotent_and_repinning(self, tmp_path):
        fixture = tmp_path / "find-shapes.js"
        fixture.write_text(self._SAMPLE_JS)
        first = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(fixture), self._SHA)
        assert first.returncode == 0, first.stderr
        after_first = fixture.read_text()

        second = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(fixture), self._SHA)
        assert second.returncode == 0, second.stderr
        assert fixture.read_text() == after_first

        repinned = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(fixture), self._ALT_SHA)
        assert repinned.returncode == 0, repinned.stderr
        assert f"jgraph/drawio-mcp@{self._ALT_SHA}/shape-search/search-index.json" in (
            fixture.read_text()
        )

    def test_round_trip_reproduces_vendored_find_shapes_byte_for_byte(self, tmp_path):
        upstream_md = (REPO_ROOT / "drawio" / "UPSTREAM.md").read_text()
        match = re.search(r"\*\*Vendored SHA\*\* \| `([0-9a-f]{40})`", upstream_md)
        assert match is not None, "Could not parse Vendored SHA from drawio/UPSTREAM.md"
        vendored_sha = match.group(1)

        vendored_path = REPO_ROOT / "drawio" / "skills" / "drawio" / "scripts" / "find-shapes.js"
        vendored_text = vendored_path.read_text()
        upstream_simulated = vendored_text.replace(
            f"jgraph/drawio-mcp@{vendored_sha}/",
            "jgraph/drawio-mcp@main/",
            1,
        )
        assert upstream_simulated != vendored_text

        fixture = tmp_path / "find-shapes.js"
        fixture.write_text(upstream_simulated)
        result = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(fixture), vendored_sha)
        assert result.returncode == 0, result.stderr
        assert fixture.read_text() == vendored_text

    @pytest.mark.parametrize(
        ("args_fn", "expected_error"),
        [
            (lambda _f: (), "Usage: patch-drawio-find-shapes.sh"),
            (lambda f: (str(f),), "Usage: patch-drawio-find-shapes.sh"),
            (lambda f: (str(f), "a" * 40, "extra"), "Usage: patch-drawio-find-shapes.sh"),
            (lambda f: (str(f.parent / "missing.js"), "a" * 40), "requires a path to an existing"),
            (lambda f: (str(f), "not-a-sha"), "40-character lowercase hex commit SHA"),
            (lambda f: (str(f), "a" * 39), "40-character lowercase hex commit SHA"),
            (lambda f: (str(f), "a" * 41), "40-character lowercase hex commit SHA"),
            (lambda f: (str(f), "A" * 40), "40-character lowercase hex commit SHA"),
        ],
    )
    def test_rejects_bad_arguments(self, tmp_path, args_fn, expected_error):
        fixture = tmp_path / "find-shapes.js"
        fixture.write_text(self._SAMPLE_JS)
        res = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, *args_fn(fixture))
        assert res.returncode == 1
        assert expected_error in res.stderr

    def test_rejects_surviving_main_or_missing_index_url(self, tmp_path):
        surviving = tmp_path / "surviving.js"
        surviving.write_text(
            self._SAMPLE_JS
            + 'var OTHER = "https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@main/x";\n'
        )
        res1 = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(surviving), self._SHA)
        assert res1.returncode == 1
        assert "still contains mutable jgraph/drawio-mcp@main URL" in res1.stderr

        missing = tmp_path / "missing-url.js"
        missing.write_text("var INDEX_URL = 'https://example.com/index.json';\n")
        res2 = _run_script(PATCH_DRAWIO_FIND_SHAPES_SCRIPT, str(missing), self._SHA)
        assert res2.returncode == 1
        assert "missing expected SHA-pinned INDEX_URL" in res2.stderr


class TestCheckDrawioSyncScript:
    """Black-box subprocess tests for check-drawio-sync.sh."""

    _SHA_A = "43cbb800b53778f4b60de21ae4d9d94e8c57be2c"
    _SHA_B = "0123456789abcdef0123456789abcdef01234567"

    def test_check_unicode_accepts_clean_utf8(self, tmp_path):
        clean = tmp_path / "clean.md"
        clean.write_text("Draw.io diagrams — arrows → boxes (20×40).\n", encoding="utf-8")
        res = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-unicode", str(clean))
        assert res.returncode == 0, res.stderr

    @pytest.mark.parametrize(
        "codepoint",
        [0x061C, 0x200B, 0x200E, 0x200F, 0x202E, 0x2060, 0x2066, 0xFE0F, 0xFEFF, 0xE0001, 0xE0100],
    )
    def test_check_unicode_rejects_invisible_and_bidi_chars(self, tmp_path, codepoint):
        tainted = tmp_path / "tainted.md"
        tainted.write_text(f"safe text{chr(codepoint)}more text\n", encoding="utf-8")
        res = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-unicode", str(tainted))
        assert res.returncode == 1
        assert "Unicode bidi-control, zero-width, variation-selector, or tag characters" in (
            res.stderr
        )

    def test_check_unicode_accepts_empty_file(self, tmp_path):
        empty = tmp_path / "empty.md"
        empty.touch()
        res = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-unicode", str(empty))
        assert res.returncode == 0, res.stderr

    def test_check_unicode_checks_every_line(self, tmp_path):
        tainted = tmp_path / "tainted.md"
        tainted.write_text("line one\nline two\nline\u200b three\n", encoding="utf-8")
        res = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-unicode", str(tainted))
        assert res.returncode == 1

    @pytest.mark.parametrize(
        "raw_bytes",
        [
            pytest.param(b"hello \xff world\n", id="invalid-byte"),
            pytest.param(b"truncated \xe2\x80", id="truncated-multibyte"),
            pytest.param(b"overlong \xc0\xaf\n", id="overlong-utf8"),
            pytest.param(b"surrogate \xed\xa0\x80\n", id="utf8-surrogate"),
            pytest.param("safe text\u200bmore text\n".encode("utf-16"), id="utf16-with-zwsp"),
            pytest.param(
                b"\xfe\xff" + "safe text\u202emore text\n".encode("utf-16-be"),
                id="utf16be-with-bidi",
            ),
            pytest.param(
                "safe text\u200bmore text\n".encode("utf-16-le"), id="utf16le-zwsp-without-bom"
            ),
        ],
    )
    def test_check_unicode_fails_closed_on_non_utf8_text(self, tmp_path, raw_bytes):
        malformed = tmp_path / "malformed.md"
        malformed.write_bytes(raw_bytes)
        res = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-unicode", str(malformed))
        assert res.returncode == 2
        assert "::error::" in res.stderr
        assert "Unicode safety check failed" in res.stderr

    def test_check_size_boundaries(self, tmp_path):
        local = tmp_path / "local.md"
        new = tmp_path / "new.md"
        new.write_bytes(b"x" * 200)

        # Missing local file (initial vendor) passes
        res_missing = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-size", str(local), str(new))
        assert res_missing.returncode == 0, res_missing.stderr

        # Exact 2x limit passes
        local.write_bytes(b"x" * 100)
        res_exact = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-size", str(local), str(new))
        assert res_exact.returncode == 0, res_exact.stderr

        # 2x + 1 fails
        new.write_bytes(b"x" * 201)
        res_over = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "check-size", str(local), str(new))
        assert res_over.returncode == 1
        assert "exceeds 2x current vendored size" in res_over.stderr

    def test_diff_find_shapes_ignores_sha_only_change_and_detects_code_change(self, tmp_path):
        tpl = (
            'var INDEX_URL = "https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@{sha}/'
            'shape-search/search-index.json";\n'
        )
        up = tmp_path / "upstream.js"
        loc = tmp_path / "local.js"
        up.write_text(tpl.format(sha=self._SHA_A))

        # Missing local file -> changed (exit 1)
        assert (
            _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "diff-find-shapes", str(up), str(loc)).returncode
            == 1
        )

        # SHA-only difference -> unchanged (exit 0)
        loc.write_text(tpl.format(sha=self._SHA_B))
        res_sha_only = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "diff-find-shapes", str(up), str(loc))
        assert res_sha_only.returncode == 0, res_sha_only.stderr

        # Real code difference -> changed (exit 1)
        up.write_text(tpl.format(sha=self._SHA_A) + "var LIMIT = 10;\n")
        res_code_diff = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "diff-find-shapes", str(up), str(loc))
        assert res_code_diff.returncode == 1

        # SHA change on a different asset path must NOT be normalized away -> changed (exit 1)
        other_tpl = (
            'var OTHER_URL = "https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@{sha}/'
            'other/asset.json";\n'
        )
        up.write_text(tpl.format(sha=self._SHA_A) + other_tpl.format(sha=self._SHA_A))
        loc.write_text(tpl.format(sha=self._SHA_B) + other_tpl.format(sha=self._SHA_B))
        res_other = _run_script(CHECK_DRAWIO_SYNC_SCRIPT, "diff-find-shapes", str(up), str(loc))
        assert res_other.returncode == 1

        # Missing upstream file -> usage error (exit 2)
        res_err = _run_script(
            CHECK_DRAWIO_SYNC_SCRIPT, "diff-find-shapes", str(tmp_path / "nope.js"), str(loc)
        )
        assert res_err.returncode == 2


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
