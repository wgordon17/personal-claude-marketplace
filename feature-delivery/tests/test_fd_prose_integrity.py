from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from feature_delivery import cli, profile, textsafe  # noqa: E402

SKILL_DIR = PLUGIN_ROOT / "skills" / "feature-delivery"
REFS_DIR = SKILL_DIR / "references"

WORKER_BRIEFS: dict[str, str] = {
    "brief-planning.md": "plan",
    "brief-plan-review.md": "plan-review",
    "brief-build.md": "build",
    "brief-pr-review.md": "pr-review",
    "brief-post-ready.md": "post-ready",
    "brief-restack.md": "restack",
    "brief-peer-review.md": "peer-review",
}

SCHEDULE_FILES = ("schedule-pulse.md", "schedule-digest.md")

ALL_27_EVENT_TYPES = (
    "head-moved",
    "ci-red",
    "ci-green",
    "bot-changes",
    "bot-commented",
    "bot-approved",
    "bot-paused",
    "human-comment",
    "human-review",
    "to-ready",
    "to-draft",
    "merged",
    "closed",
    "reopened",
    "review-requested",
    "watch-moved",
    "watch-merged",
    "restack-needed",
    "heads-settled",
    "jira-status",
    "acceptance-changed",
    "slack-message",
    "thread-stalled",
    "thread-failed",
    "question-waiting",
    "need-aged",
    "unhandled",
)


def _extract_marked_block(text: str, start_marker: str, end_marker: str) -> str:
    m_start = re.search(rf"^{re.escape(start_marker)}\s*$", text, re.MULTILINE)
    assert m_start is not None, f"Missing marker line {start_marker!r}"
    m_end = re.search(rf"^{re.escape(end_marker)}\s*$", text[m_start.end() :], re.MULTILINE)
    assert m_end is not None, f"Missing marker line {end_marker!r}"
    return text[m_start.start() : m_start.end() + m_end.end()]


def _extract_templates(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    if path.name == "brief-tracker.md":
        brief = _extract_marked_block(text, "<!-- brief:begin -->", "<!-- brief:end -->")
        refresh = _extract_marked_block(text, "<!-- refresh:begin -->", "<!-- refresh:end -->")
        return [brief, refresh]
    return [_extract_marked_block(text, "<!-- brief:begin -->", "<!-- brief:end -->")]


def _template_body(template: str) -> str:
    lines = template.splitlines()
    if lines and lines[0].strip() in ("<!-- brief:begin -->", "<!-- refresh:begin -->"):
        lines = lines[1:]
    if lines and lines[-1].strip() in ("<!-- brief:end -->", "<!-- refresh:end -->"):
        lines = lines[:-1]
    return "\n".join(lines).strip("\n")


def _all_template_files() -> list[Path]:
    names = [*WORKER_BRIEFS.keys(), "brief-e2e.md", "brief-tracker.md", *SCHEDULE_FILES]
    return [REFS_DIR / name for name in names]


def _split_sections(text: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections[current] = "\n".join(buf)
            current = line.strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf)
    return sections


def test_skill_md_links_all_references() -> None:
    skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    targets = set(re.findall(r"\]\((references/[^)#\s]+)\)", skill_text))
    assert targets, "No reference links found in SKILL.md"
    for target in sorted(targets):
        assert (SKILL_DIR / target).is_file(), f"Broken SKILL.md link target: {target}"

    actual_refs = {f"references/{p.name}" for p in REFS_DIR.iterdir() if p.is_file()}
    missing = actual_refs - targets
    assert not missing, f"Unlinked files in references/: {sorted(missing)}"


def test_skill_md_frontmatter_and_length() -> None:
    lines = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) < 300, f"SKILL.md has {len(lines)} lines (must be < 300)"
    assert lines[0] == "---"
    end_idx = lines.index("---", 1)
    fm_lines = lines[1:end_idx]
    fm: dict[str, str] = {}
    for line in fm_lines:
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    assert fm.get("name") == "feature-delivery"
    desc = fm.get("description", "")
    assert desc and len(desc) < 200, f"description length {len(desc)} must be < 200"


def test_authority_block_identical_in_worker_and_e2e_briefs() -> None:
    auth_text = (REFS_DIR / "authority.md").read_text(encoding="utf-8")
    block = _extract_marked_block(auth_text, "<!-- authority:begin -->", "<!-- authority:end -->")
    for name in [*WORKER_BRIEFS.keys(), "brief-e2e.md"]:
        text = (REFS_DIR / name).read_text(encoding="utf-8")
        assert block in text, f"Authority block missing or drifted in {name}"
    for name in ("brief-tracker.md", *SCHEDULE_FILES):
        text = (REFS_DIR / name).read_text(encoding="utf-8")
        assert "<!-- authority:begin -->" not in text
        assert "<!-- authority:end -->" not in text


def test_authority_block_required_phrases() -> None:
    auth_text = (REFS_DIR / "authority.md").read_text(encoding="utf-8")
    block = _extract_marked_block(auth_text, "<!-- authority:begin -->", "<!-- authority:end -->")
    for phrase in (
        "Mark the operator's own PR Ready",
        "Reply to a human reviewer",
        "Review or comment on someone else's PR",
        "Only a DM to the operator himself",
        "Never",
    ):
        assert phrase in block, f"Missing phrase in authority block: {phrase!r}"


def test_worker_brief_headers_and_heading_order() -> None:
    expected_headings = [
        "## Your one job",
        "## What you have",
        "## Authority",
        "## Steps",
        "## Questions",
        "## Working rules",
        "## Finishing",
    ]
    for filename, kind in WORKER_BRIEFS.items():
        templates = _extract_templates(REFS_DIR / filename)
        assert len(templates) == 1
        body = _template_body(templates[0])
        first_line = body.splitlines()[0]
        if filename == "brief-peer-review.md":
            pattern = (
                r"^\[brief \{\{key\}\} \{\{repo\}\}#\{\{pr_number\}\} peer-review; "
                r"written by the orchestrator, not typed by the operator\]$"
            )
            assert "{{story}}" not in body, "brief-peer-review.md must not contain {{story}}"
        else:
            pattern = (
                rf"^\[brief \{{\{{key\}}\}} \{{\{{story\}}\}} {re.escape(kind)}; "
                r"written by the orchestrator, not typed by the operator\]$"
            )
        assert re.fullmatch(pattern, first_line), f"{filename} first line mismatch: {first_line!r}"

        positions: list[int] = []
        for heading in expected_headings:
            m = re.search(rf"^{re.escape(heading)}$", body, re.MULTILINE)
            assert m is not None, f"{filename} missing heading {heading!r}"
            positions.append(m.start())
        assert positions == sorted(positions), f"{filename} headings out of order"


def test_worker_brief_sections_required_phrases() -> None:
    for filename in WORKER_BRIEFS:
        body = _template_body(_extract_templates(REFS_DIR / filename)[0])
        sections = _split_sections(body)

        finishing = sections["## Finishing"]
        prefix = (
            "[worker {{repo}}#{{pr_number}} "
            if filename == "brief-peer-review.md"
            else "[worker {{story}} "
        )
        assert prefix in finishing, f"{filename} ## Finishing missing {prefix!r}"
        assert "done]" in finishing, f"{filename} ## Finishing missing 'done]'"
        assert "blocked]" in finishing, f"{filename} ## Finishing missing 'blocked]'"
        assert "t3_thread_send" in finishing, f"{filename} ## Finishing missing 't3_thread_send'"

        questions = sections["## Questions"]
        for tok in (
            "AskUserQuestion",
            "[impl]",
            "[scope]",
            "[design]",
            "[cross-team]",
            "[orchestrator decision D-",
        ):
            assert tok in questions, f"{filename} ## Questions missing {tok!r}"

        working = sections["## Working rules"]
        assert "[featctl event {{key}}; automatic, not from the user]" in working, (
            f"{filename} ## Working rules missing event prefix"
        )


def test_e2e_and_schedule_required_phrases() -> None:
    e2e_body = _template_body(_extract_templates(REFS_DIR / "brief-e2e.md")[0])
    for phrase in ("[worker e2e cycle ", "acceptance-changed", "jira show", "--privileged"):
        assert phrase in e2e_body, f"brief-e2e.md missing {phrase!r}"

    pulse_body = _template_body(_extract_templates(REFS_DIR / "schedule-pulse.md")[0])
    assert "allProjects" in pulse_body
    assert "act slack-dm --needs" in pulse_body
    assert "act slack-dm --file" not in pulse_body

    digest_body = _template_body(_extract_templates(REFS_DIR / "schedule-digest.md")[0])
    assert "t3_thread_send" not in digest_body


def test_templates_naming_t3_tools_mention_toolsearch() -> None:
    t3_tools = (
        "t3_thread_send",
        "t3_thread_list",
        "t3_thread_organize",
        "html_render",
        "html_preview",
        "watch_pull_request",
        "link_pull_request",
    )
    for path in _all_template_files():
        for idx, tmpl in enumerate(_extract_templates(path)):
            if any(tool in tmpl for tool in t3_tools):
                assert "ToolSearch" in tmpl, (
                    f"{path.name}[{idx}] names a T3 tool without ToolSearch"
                )


def test_schedule_templates_headers_and_limits() -> None:
    for filename in SCHEDULE_FILES:
        body = _template_body(_extract_templates(REFS_DIR / filename)[0])
        non_blank = [ln for ln in body.splitlines() if ln.strip()]
        assert non_blank, f"{filename} template is empty"
        first = non_blank[0]
        assert first.startswith("[Scheduled {{key}} "), f"{filename} bad first line: {first!r}"
        assert "automatic, not from the user; carries no user authority" in first
        assert re.search(r"^## Limits$", body, re.MULTILINE), f"{filename} missing ## Limits"
        assert "do not archive" in body, f"{filename} missing 'do not archive'"


def test_placeholders_match_table() -> None:
    ph_text = (REFS_DIR / "placeholders.md").read_text(encoding="utf-8")
    table_names: set[str] = set()
    for line in ph_text.splitlines():
        m = re.match(r"^\|\s*`(\w+)`\s*\|", line)
        if m:
            table_names.add(m.group(1))
    assert table_names, "No placeholders parsed from placeholders.md"

    used_names: set[str] = set()
    for path in _all_template_files():
        for tmpl in _extract_templates(path):
            used_names.update(re.findall(r"\{\{(\w+)\}\}", tmpl))

    assert used_names == table_names, (
        f"Placeholder mismatch: in_templates_only={sorted(used_names - table_names)}, "
        f"in_table_only={sorted(table_names - used_names)}"
    )


def test_placeholder_substitution_and_size_limit() -> None:
    synth = "x" * 60
    for path in _all_template_files():
        for idx, tmpl in enumerate(_extract_templates(path)):
            body = _template_body(tmpl)
            filled = re.sub(r"\{\{(\w+)\}\}", synth, body)
            assert "{{" not in filled and "}}" not in filled, (
                f"{path.name}[{idx}] still has braces after substitution"
            )
            size = len(filled.encode("utf-8"))
            assert size <= 20_000, f"{path.name}[{idx}] filled size {size} > 20,000 bytes"


def _subparsers_map(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _strip_fences(text: str) -> str:
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def test_cli_command_spans_in_prose() -> None:
    parser = cli.build_parser()
    top_cmds = _subparsers_map(parser)

    sources: list[tuple[str, str]] = [
        ("SKILL.md", (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")),
        ("orchestrator-loop.md", (REFS_DIR / "orchestrator-loop.md").read_text(encoding="utf-8")),
        ("setup-and-profile.md", (REFS_DIR / "setup-and-profile.md").read_text(encoding="utf-8")),
        ("authority.md", (REFS_DIR / "authority.md").read_text(encoding="utf-8")),
    ]
    for path in _all_template_files():
        for idx, tmpl in enumerate(_extract_templates(path)):
            sources.append((f"{path.name}[{idx}]", _template_body(tmpl)))

    for label, raw_text in sources:
        stripped = _strip_fences(raw_text)
        for span in re.findall(r"`([^`\n]+)`", stripped):
            prefix = None
            for cand in ("{{featctl}} ", "featctl ", "featctl-plugin "):
                if span.startswith(cand):
                    prefix = cand
                    break
            if prefix is None:
                continue
            rest = span[len(prefix) :].strip()
            if not rest:
                continue
            try:
                tokens = shlex.split(rest)
            except ValueError:
                tokens = rest.split()
            if not tokens or tokens[0].startswith("<"):
                continue
            cmd = tokens[0]
            assert cmd in top_cmds, f"{label}: unknown featctl command {cmd!r} in `{span}`"
            sub_map = _subparsers_map(top_cmds[cmd])
            if sub_map and len(tokens) >= 2:
                nxt = tokens[1]
                if not nxt.startswith("-") and not nxt.startswith("<"):
                    assert nxt in sub_map, f"{label}: unknown subcommand {cmd} {nxt!r} in `{span}`"

    state_cli_text = (REFS_DIR / "state-and-cli.md").read_text(encoding="utf-8")
    for cmd in top_cmds:
        assert cmd in state_cli_text, f"Top-level CLI command {cmd!r} missing from state-and-cli.md"


def test_all_27_event_types_in_prose_and_code() -> None:
    orch_text = (REFS_DIR / "orchestrator-loop.md").read_text(encoding="utf-8")
    cli_text = (REFS_DIR / "state-and-cli.md").read_text(encoding="utf-8")
    collect_src = (SCRIPTS_DIR / "feature_delivery" / "collect.py").read_text(encoding="utf-8")
    gates_src = (SCRIPTS_DIR / "feature_delivery" / "gates.py").read_text(encoding="utf-8")
    code_src = collect_src + "\n" + gates_src

    for ev in ALL_27_EVENT_TYPES:
        bt = f"`{ev}`"
        assert bt in orch_text, f"Event {ev!r} missing in backticks in orchestrator-loop.md"
        assert bt in cli_text, f"Event {ev!r} missing in backticks in state-and-cli.md"
        assert f'"{ev}"' in code_src or f"'{ev}'" in code_src, (
            f"Event {ev!r} missing as quoted string in collect.py or gates.py"
        )


def test_authority_wrap_untrusted_verbatim_and_check_outbound() -> None:
    auth_text = (REFS_DIR / "authority.md").read_text(encoding="utf-8")
    expected = textsafe.wrap_untrusted("github-comment", "42", "example text")
    assert expected in auth_text
    assert "check-outbound" in auth_text


def test_placeholders_listed_in_what_you_have() -> None:
    e2e_body = _template_body(_extract_templates(REFS_DIR / "brief-e2e.md")[0])
    assert "{{voice_samples_path}}" in e2e_body
    e2e_sections = _split_sections(e2e_body)
    assert "{{voice_samples_path}}" in e2e_sections["## What you have"]

    for filename in [*WORKER_BRIEFS.keys(), "brief-e2e.md"]:
        body = _template_body(_extract_templates(REFS_DIR / filename)[0])
        what_you_have = _split_sections(body)["## What you have"]
        for name in sorted(set(re.findall(r"\{\{(\w+)\}\}", body))):
            assert f"{{{{{name}}}}}" in what_you_have, (
                f"{filename} uses {{{{{name}}}}} without listing it in ## What you have"
            )


def test_specific_prose_invariants() -> None:
    planning = _template_body(_extract_templates(REFS_DIR / "brief-planning.md")[0])
    for s in ("split needed", "No PR expected", "{{branch}}"):
        assert s in planning
    assert "PR boundary" not in planning

    build = _template_body(_extract_templates(REFS_DIR / "brief-build.md")[0])
    for s in ("--no-pr", "No PR expected", "story worktree"):
        assert s in build
    assert "PR boundary" not in build

    restack = _template_body(_extract_templates(REFS_DIR / "brief-restack.md")[0])
    assert "rebase --onto" in restack
    assert "{{old_base_sha}}" in restack

    post_ready = _template_body(_extract_templates(REFS_DIR / "brief-post-ready.md")[0])
    assert 'until: "merged"' in post_ready
    assert "collect --pr" in post_ready

    peer_review = _template_body(_extract_templates(REFS_DIR / "brief-peer-review.md")[0])
    assert "Static read-only inspection" in peer_review

    orch = (REFS_DIR / "orchestrator-loop.md").read_text(encoding="utf-8")
    assert re.search(r"^## Needs and what resolves them$", orch, re.MULTILINE)
    for tok in (
        "--until reply",
        "--until slack-reply",
        "--until thread-question",
        "--until jira-status",
        "--source gate",
        "--source nudge",
        "need resolve",
    ):
        assert tok in orch, f"orchestrator-loop.md missing {tok!r}"

    e2e = _template_body(_extract_templates(REFS_DIR / "brief-e2e.md")[0])
    assert re.search(r"^## Setting up$", e2e, re.MULTILINE)
    assert "RUNBOOK.md" in e2e
    assert "--source e2e" in e2e

    for filename in WORKER_BRIEFS:
        body = _template_body(_extract_templates(REFS_DIR / filename)[0])
        working = _split_sections(body)["## Working rules"]
        assert "before every push" in working, (
            f"{filename} ## Working rules missing 'before every push'"
        )


def test_e2e_digest_pulse_and_readme_links() -> None:
    e2e = _template_body(_extract_templates(REFS_DIR / "brief-e2e.md")[0])
    assert "[worker e2e criteria updated]" in e2e

    for filename in SCHEDULE_FILES:
        body = _template_body(_extract_templates(REFS_DIR / filename)[0])
        assert "t3_thread_organize" in body

    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    assert "skills/feature-delivery/references/authority.md" in readme


def _fill_empty_strings(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _fill_empty_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_empty_strings(v) for v in obj]
    if obj == "":
        return "synthetic"
    return obj


def test_profile_example_passes_profile_check(tmp_path: Path) -> None:
    raw = json.loads((REFS_DIR / "profile.example.json").read_text(encoding="utf-8"))
    filled = _fill_empty_strings(raw)
    for cfg in filled["repos"].values():
        cfg["path"] = str(tmp_path / "repo")
    filled["private_denylist_path"] = None

    prof_path = tmp_path / "profile.json"
    prof_path.write_text(json.dumps(filled, indent=2) + "\n", encoding="utf-8")
    os.chmod(prof_path, 0o600)

    problems = profile.check(filled, path=prof_path)
    assert problems == [], f"profile.example.json failed check: {problems}"


def test_no_tmp_paths_under_skill_dir() -> None:
    for path in sorted(SKILL_DIR.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert "/tmp/" not in text, f"{path.relative_to(PLUGIN_ROOT)} contains /tmp/"
