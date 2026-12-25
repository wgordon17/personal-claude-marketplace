#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.13"
# dependencies = ["pyyaml==6.0.5"]
# ///
"""Generate ATLAS.md: plugin inventory, cross-references and structural health report.

Usage:
    uv run .claude/commands/generate-atlas.py           # write ATLAS.md
    uv run .claude/commands/generate-atlas.py --check   # exit 1 if ATLAS.md is out of date

Only tracked files are read, so `git add` new files first. Version numbers alone never make
--check fail: Renovate bumps them without being able to run this script.
"""

from __future__ import annotations

import argparse
import difflib
import posixpath
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _atlas_lib import (  # noqa: E402
    AtlasError,
    Hook,
    Plugin,
    Skill,
    Source,
    find_repo_root,
    load_plugins,
)

ATLAS = "ATLAS.md"
WORKFLOW = "docs/WORKFLOW.md"
REGENERATE = "uv run .claude/commands/generate-atlas.py"
MAX_DIFF_LINES = 40
TOOLS_PER_LINE = 3
DESCRIPTION_LIMIT = 160

# Tool names that cannot be mistaken for ordinary words such as "Read" or "Write".
DISTINCTIVE_TOOLS = (
    "AskUserQuestion",
    "CronCreate",
    "CronDelete",
    "NotebookEdit",
    "SendMessage",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskUpdate",
    "ToolSearch",
    "WebFetch",
    "WebSearch",
)

_VERSION_RES = (
    re.compile(r"^(### [\w-]+ \(v)[^)\s]+(\))$", re.MULTILINE),
    re.compile(r"^(\| [\w-]+ \| )\d+\.\d+\.\d+( \|)", re.MULTILINE),
)
_SUBAGENT_RE = re.compile(r"""subagent_type["']?\s*[=:]\s*["']([\w-]+:[\w-]+)["']""")
_ANY_SUBAGENT_RE = re.compile(r"""\bsubagent_type\s*=\s*["']([^"']+)["']""")
_AGENT_CALL_RE = re.compile(r"\bAgent\(")
_RELATIVE_LINK_RE = re.compile(r"\]\((?!https?://|mailto:|#)([^)]+)\)")


@dataclass
class Finding:
    severity: str
    category: str
    message: str
    path: str


@dataclass
class Spawner:
    """A skill or command, with every text file that belongs to it."""

    name: str
    path: str
    text: str


# --- Cross-references -------------------------------------------------------------------


def collect_spawners(source: Source, plugins: list[Plugin]) -> list[Spawner]:
    spawners: list[Spawner] = []
    for plugin in plugins:
        for skill in plugin.skills:
            texts = [skill.body]
            texts += [
                source.read(ref)
                for ref in plugin.references
                if ref.startswith(f"{skill.directory}/") and ref.endswith(".md")
            ]
            spawners.append(Spawner(skill.name, skill.path, "\n".join(texts)))
        for command in plugin.commands:
            spawners.append(Spawner(f"/{command.name}", command.path, command.body))
    return spawners


def build_spawn_graph(
    spawners: list[Spawner], plugins: list[Plugin], mentions: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Map each spawned `plugin:agent` name to the skills and commands that spawn it.

    A typed `Agent(...)` call counts by itself. Prose cannot be told from a passing mention,
    so a skill that only names an agent counts when the agent's `spawned-by` confirms it.
    """
    graph: dict[str, set[str]] = {}
    for spawner in spawners:
        for name in _SUBAGENT_RE.findall(spawner.text):
            graph.setdefault(name, set()).add(spawner.name)
    for agent in (agent for plugin in plugins for agent in plugin.agents):
        confirmed = set(agent.spawned_by) & set(mentions[agent.qualified])
        if confirmed:
            graph.setdefault(agent.qualified, set()).update(confirmed)
    return {agent: sorted(names) for agent, names in graph.items()}


def build_mentions(spawners: list[Spawner], plugins: list[Plugin]) -> dict[str, list[str]]:
    """Map each `plugin:agent` name to the skills and commands whose text contains it."""
    mentions: dict[str, list[str]] = {}
    for name in (agent.qualified for plugin in plugins for agent in plugin.agents):
        pattern = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")
        mentions[name] = sorted({s.name for s in spawners if pattern.search(s.text)})
    return mentions


def _consumer_files(source: Source, plugins: list[Plugin]) -> Iterator[tuple[str, str, Plugin]]:
    """Yield (path, label, plugin) for each file that can load a reference at runtime."""
    for plugin in plugins:
        skill_names = {skill.directory: skill.name for skill in plugin.skills}
        for path in source.under(plugin.directory):
            parts: tuple[str, ...] = PurePosixPath(path).relative_to(plugin.directory).parts
            if "tests" in parts or PurePosixPath(path).suffix not in (".md", ".py", ".sh", ".json"):
                continue
            if parts[0] == "skills" and len(parts) > 2:
                label = skill_names.get(f"{plugin.directory}/skills/{parts[1]}", parts[1])
            elif parts[0] == "agents":
                label = f"{PurePosixPath(path).stem} (agent)"
            elif parts[0] == "commands":
                label = f"/{PurePosixPath(path).stem}"
            elif parts[0] in ("hooks", "scripts", "references"):
                label = parts[-1]
            else:
                continue
            yield path, label, plugin


def _resolve_reference(
    prefix: str, name: str, consumer: str, plugin: Plugin, known: set[str]
) -> str | None:
    """Find which reference a mention points at.

    The path as written is tried first, relative to the file, its skill, its plugin and the
    repository. A bare name or `references/name` then falls back to the skill's own copy and
    last to the plugin's, so equal names in different skills stay apart.
    """
    parts: tuple[str, ...] = PurePosixPath(consumer).relative_to(plugin.directory).parts
    skill_dir = f"{plugin.directory}/skills/{parts[1]}" if parts[0] == "skills" else ""
    expanded = prefix.replace("{skill_dir}", skill_dir).replace(
        "${CLAUDE_PLUGIN_ROOT}", plugin.directory
    )
    bases = [posixpath.dirname(consumer), skill_dir, plugin.directory, ""]
    attempts = [posixpath.join(base, expanded, name) for base in bases]
    if expanded in ("", "references/"):
        attempts += [f"{skill_dir}/references/{name}", f"{plugin.directory}/references/{name}"]
    for attempt in attempts:
        candidate = posixpath.normpath(attempt)
        if candidate not in known:
            continue
        # Documents may credit another plugin's reference; only scripts load one across plugins.
        same_plugin = candidate.startswith(f"{plugin.directory}/")
        return candidate if same_plugin or not consumer.endswith(".md") else None
    return None


def build_reference_graph(source: Source, plugins: list[Plugin]) -> dict[str, list[str]]:
    """Map each reference path to the labels of the files that mention it."""
    known = {ref for plugin in plugins for ref in plugin.references}
    names = sorted({PurePosixPath(ref).name for ref in known}, key=len, reverse=True)
    graph: dict[str, set[str]] = {ref: set() for ref in known}
    if not names:
        return {}
    mention = re.compile(
        r"(?<![\w-])((?:[\w.${}-]+/)*)(" + "|".join(map(re.escape, names)) + r")(?![\w-])"
    )
    for path, label, plugin in _consumer_files(source, plugins):
        for prefix, name in mention.findall(source.read(path)):
            target = _resolve_reference(prefix, name, path, plugin, known)
            if target is not None and target != path:
                graph[target].add(label)
    return {ref: sorted(labels) for ref, labels in graph.items()}


def iter_agent_calls(text: str) -> Iterator[str]:
    """Yield the arguments of each `Agent(...)` call, honouring nesting and quotes.

    A single quote opens a string only where a value can start, so apostrophes in prose do not.
    """
    for match in _AGENT_CALL_RE.finditer(text):
        depth, quote, index = 1, "", match.end()
        while index < len(text) and depth:
            char = text[index]
            if quote:
                if char == "\\":
                    index += 1
                elif char == quote:
                    quote = ""
            elif char == '"' or (char == "'" and text[index - 1] in "=(,[{ "):
                quote = char
            elif char in "()":
                depth += 1 if char == "(" else -1
            index += 1
        if depth == 0:
            yield text[match.end() : index - 1]


def _argument(call: str, name: str) -> str:
    match = re.search(rf"""\b{name}\s*=\s*(?:"([^"]*)"|'([^']*)')""", call)
    return (match.group(1) or match.group(2) or "") if match else ""


def is_spawn_call(call: str) -> bool:
    """True for a real call template, false for prose such as `Agent(name=...)`."""
    return bool(re.search(r"\b(?:subagent_type|prompt)\s*=", call))


def generic_roles(text: str) -> dict[str, list[str]]:
    """Map model to the roles of agents spawned without a plugin agent type."""
    roles: dict[str, set[str]] = {}
    for call in filter(is_spawn_call, iter_agent_calls(text)):
        agent_type = _ANY_SUBAGENT_RE.search(call)
        if agent_type and ":" in agent_type.group(1):
            continue
        model = _argument(call, "model") or "default model"
        role = _argument(call, "name") or _argument(call, "description") or "unnamed"
        roles.setdefault(model, set()).add(role)
    return {model: sorted(names) for model, names in sorted(roles.items())}


# --- Health checks ----------------------------------------------------------------------


def _is_used(tool: str, text: str) -> bool:
    """True when some line names the tool without saying not to use it."""
    lines = [line for line in text.splitlines() if re.search(rf"\b{tool}\b", line)]
    return any(not re.search(rf"\b(?:not|never)\b.*\b{tool}\b", line, re.I) for line in lines)


def _tool_findings(skill: Skill, text: str) -> Iterator[Finding]:
    """Compare allowed-tools with a skill's text.

    References often hold prompts for spawned agents, which have their own tools, so only
    SKILL.md itself counts when looking for tools the skill uses without allowing them.
    """
    declared = {tool.split("(", 1)[0] for tool in skill.tools}
    if not declared:
        return
    used = {tool for tool in DISTINCTIVE_TOOLS if re.search(rf"\b{tool}\b", text)}
    calls_agent = any(map(is_spawn_call, iter_agent_calls(text)))
    if calls_agent:
        used.add("Agent")
    undeclared = sorted(
        tool for tool in used - declared if tool == "Agent" or _is_used(tool, skill.body)
    )
    unmentioned = sorted((declared & set(DISTINCTIVE_TOOLS)) - used)
    problems = []
    if undeclared:
        problems.append(f"text names tools it does not allow: {', '.join(undeclared)}")
    if unmentioned:
        problems.append(f"allows tools its text never names: {', '.join(unmentioned)}")
    if problems:
        yield Finding("INFO", "allowed-tools", "; ".join(problems), skill.path)
    if "Agent" in declared and not calls_agent:
        message = "allows Agent but has no Agent(...) call, only prose"
        yield Finding("INFO", "prose-agent", message, skill.path)


def check_health(
    plugins: list[Plugin],
    spawners: list[Spawner],
    texts: dict[str, str],
    spawn_graph: dict[str, list[str]],
    mentions: dict[str, list[str]],
    reference_graph: dict[str, list[str]],
) -> list[Finding]:
    findings: list[Finding] = []
    agents = {agent.qualified: agent for plugin in plugins for agent in plugin.agents}

    for plugin in plugins:
        for manifest, version in plugin.manifest_versions.items():
            if version != plugin.version:
                message = f"manifest has {version}, marketplace.json has {plugin.version}"
                findings.append(Finding("WARN", "version-mismatch", message, manifest))
        if not plugin.has_components and not plugin.is_lsp:
            message = "plugin has no skills, agents, commands, hooks or MCP servers"
            findings.append(Finding("WARN", "empty-plugin", message, plugin.directory))
        for component in (*plugin.skills, *plugin.agents, *plugin.commands):
            if not component.description:
                message = "has no description"
                findings.append(Finding("WARN", "missing-description", message, component.path))
        for skill in plugin.skills:
            findings.extend(_tool_findings(skill, texts[skill.path]))

    for ref, consumers in reference_graph.items():
        if not consumers and "LICENSE" not in PurePosixPath(ref).name:
            message = "no skill, agent, command or hook mentions this reference"
            findings.append(Finding("WARN", "orphan-reference", message, ref))

    for spawner in spawners:
        unknown = set(_SUBAGENT_RE.findall(spawner.text)) - set(agents)
        if unknown:
            message = f"spawns agents that do not exist: {', '.join(sorted(unknown))}"
            findings.append(Finding("WARN", "unknown-agent", message, spawner.path))
        calls = [call for call in iter_agent_calls(spawner.text) if is_spawn_call(call)]
        unnamed = [c for c in calls if not re.search(r"\b(?:name|description)\s*=", c)]
        if unnamed:
            message = f"{len(unnamed)} Agent(...) call(s) have neither name nor description"
            findings.append(Finding("INFO", "unnamed-agent", message, spawner.path))

    for qualified, agent in agents.items():
        spawned_by = set(spawn_graph.get(qualified, []))
        declared = set(agent.spawned_by)
        if not mentions[qualified]:
            message = "no skill or command spawns or names this agent"
            findings.append(Finding("INFO", "orphan-agent", message, agent.path))
        if spawned_by and not declared:
            message = f"has no spawned-by; found {', '.join(sorted(spawned_by))}"
            findings.append(Finding("INFO", "spawned-by-missing", message, agent.path))
        elif mentions[qualified] and not declared:
            message = f"add spawned-by if these spawn it: {', '.join(mentions[qualified])}"
            findings.append(Finding("INFO", "spawned-by-missing", message, agent.path))
        elif declared != spawned_by:
            message = (
                f"spawned-by lists {', '.join(sorted(declared))}; "
                f"found {', '.join(sorted(spawned_by)) or 'none'}"
            )
            findings.append(Finding("WARN", "spawned-by-mismatch", message, agent.path))

    severity_order = {"WARN": 0, "INFO": 1}
    return sorted(
        findings, key=lambda f: (severity_order[f.severity], f.category, f.path, f.message)
    )


# --- Rendering --------------------------------------------------------------------------


def cell(text: str) -> str:
    """Escape text for a Markdown table cell."""
    collapsed = " ".join(text.split())
    escaped = collapsed.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return escaped.replace("|", "\\|") or "—"


def code(text: str) -> str:
    """Render text as inline code inside a table cell."""
    cleaned = " ".join(text.split()).replace("`", "'").replace("|", "\\|")
    return f"`{cleaned}`" if cleaned else "—"


def shorten(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= DESCRIPTION_LIMIT:
        return collapsed
    return collapsed[:DESCRIPTION_LIMIT].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    lines = [f"| {' | '.join(headers)} |", f"|{'|'.join(['---'] * len(headers))}|"]
    return [*lines, *(f"| {' | '.join(row)} |" for row in rows), ""]


def display_tool(tool: str) -> str:
    """Shorten `mcp__plugin_<plugin>_<server>__<function>` to `server:function`."""
    match = re.match(r"mcp__(?:plugin_[^_]+_)?(.+?)__(.+)$", tool)
    return f"{match.group(1)}:{match.group(2)}" if match else tool


def tools_cell(tools: list[str]) -> str:
    names = [cell(display_tool(tool)) for tool in tools]
    if not names:
        return "—"
    lines = [
        ", ".join(names[start : start + TOOLS_PER_LINE])
        for start in range(0, len(names), TOOLS_PER_LINE)
    ]
    return f"<small>{',<br>'.join(lines)}</small>"


def _spawns_cell(text: str) -> str:
    named = sorted(set(_SUBAGENT_RE.findall(text)))
    parts = [cell(", ".join(named))] if named else []
    parts += [
        f"{cell(model)}: {cell(', '.join(roles))}" for model, roles in generic_roles(text).items()
    ]
    return "<br>".join(parts) or "—"


def _hook_rows(hooks: list[Hook]) -> list[tuple[str, ...]]:
    events: dict[str, dict[str, list[str]]] = {}
    for hook in hooks:
        matchers = events.setdefault(hook.script, {}).setdefault(hook.event, [])
        if hook.matcher and hook.matcher not in matchers:
            matchers.append(hook.matcher)
    return [
        (
            code(script),
            "<br>".join(
                cell(event) + (f" ({', '.join(map(code, sorted(matchers)))})" if matchers else "")
                for event, matchers in sorted(by_event.items())
            ),
        )
        for script, by_event in sorted(events.items())
    ]


def _render_plugin(
    plugin: Plugin,
    texts: dict[str, str],
    spawn_graph: dict[str, list[str]],
    reference_graph: dict[str, list[str]],
) -> list[str]:
    lines = [f"### {plugin.name} (v{plugin.version})", "", cell(shorten(plugin.description)), ""]
    if plugin.skills:
        rows = [
            (cell(s.name), tools_cell(s.tools), _spawns_cell(texts[s.path])) for s in plugin.skills
        ]
        lines += [f"**Skills ({len(rows)})**", "", *table(("Skill", "Tools", "Spawns"), rows)]
    if plugin.agents:
        rows = [
            (
                cell(a.name),
                cell(a.model),
                tools_cell(a.tools),
                cell(", ".join(spawn_graph.get(a.qualified, []))),
            )
            for a in plugin.agents
        ]
        headers = ("Agent", "Model", "Tools", "Spawned by")
        lines += [f"**Agents ({len(rows)})**", "", *table(headers, rows)]
    if plugin.commands:
        rows = [(cell(f"/{c.name}"), cell(shorten(c.description))) for c in plugin.commands]
        lines += [f"**Commands ({len(rows)})**", "", *table(("Command", "Description"), rows)]
    if plugin.hooks:
        rows = _hook_rows(plugin.hooks)
        lines += [f"**Hook scripts ({len(rows)})**", "", *table(("Script", "Events"), rows)]
    if plugin.mcp_servers:
        rows = [(code(m.name), cell(m.transport), code(m.endpoint)) for m in plugin.mcp_servers]
        headers = ("Server", "Transport", "Endpoint")
        lines += [f"**MCP servers ({len(rows)})**", "", *table(headers, rows)]
    if plugin.references:
        rows = [
            (
                code(str(PurePosixPath(ref).relative_to(plugin.directory))),
                cell(", ".join(reference_graph[ref])),
            )
            for ref in plugin.references
        ]
        lines += [f"**References ({len(rows)})**", "", *table(("Reference", "Used by"), rows)]
    return lines


def include_workflow(source: Source) -> list[str]:
    """Return docs/WORKFLOW.md with its headings one level deeper."""
    if WORKFLOW not in source.files:
        raise AtlasError(f"{WORKFLOW} is missing or not tracked by git")
    text = source.read(WORKFLOW).strip()
    link = _RELATIVE_LINK_RE.search(text)
    if link:
        raise AtlasError(f"{WORKFLOW}: relative link {link.group(1)!r} would break in {ATLAS}")
    lines: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        lines.append(f"#{line}" if line.startswith("#") and not fenced else line)
    return [*lines, ""]


def render(source: Source) -> str:
    plugins = load_plugins(source)
    spawners = collect_spawners(source, plugins)
    mentions = build_mentions(spawners, plugins)
    spawn_graph = build_spawn_graph(spawners, plugins, mentions)
    reference_graph = build_reference_graph(source, plugins)
    texts = {spawner.path: spawner.text for spawner in spawners}
    findings = check_health(plugins, spawners, texts, spawn_graph, mentions, reference_graph)

    lines = [
        "# ATLAS: Plugin Inventory and Health Report",
        "",
        f"<!-- Generated by `{REGENERATE}`. Do not edit by hand. -->",
        "",
        "Versions are those at the last regeneration; `.claude-plugin/marketplace.json` is "
        "authoritative. MCP tools are shown as `server:function`. The Spawns columns list literal "
        "`Agent(...)` calls only. Spawned by also counts prose that an agent's `spawned-by` "
        "confirms.",
        "",
        *include_workflow(source),
        "## Plugin Inventory",
        "",
    ]
    lsp_rows = [(p.name, p.version, cell(shorten(p.description))) for p in plugins if p.is_lsp]
    if lsp_rows:
        headers = ("Plugin", "Version", "Description")
        lines += ["### LSP plugins", "", *table(headers, lsp_rows)]
    for plugin in plugins:
        if not plugin.is_lsp:
            lines += _render_plugin(plugin, texts, spawn_graph, reference_graph)

    agents = [agent for plugin in plugins for agent in plugin.agents]
    spawn_rows = [
        (
            cell(agent.qualified),
            cell(", ".join(spawn_graph.get(agent.qualified, []))),
            cell(", ".join(mentions[agent.qualified])),
        )
        for agent in agents
    ]
    lines += ["## Agent Spawn Graph", "", *table(("Agent", "Spawned by", "Named in"), spawn_rows)]

    lines += ["## Health Report", ""]
    headers = ("Severity", "Category", "Finding", "File")
    rows = [(f.severity, f.category, cell(f.message), code(f.path)) for f in findings]
    warnings = [row for row in rows if row[0] == "WARN"]
    hints = [row for row in rows if row[0] != "WARN"]
    lines += table(headers, warnings) if warnings else ["No warnings.", ""]
    if hints:
        summary = f"<summary>{len(hints)} hints that may be fine as they are</summary>"
        lines += ["<details>", summary, "", *table(headers, hints), "</details>", ""]
    return "\n".join(lines)


# --- Command line -----------------------------------------------------------------------


def mask_versions(text: str) -> str:
    for pattern in _VERSION_RES:
        text = pattern.sub(r"\1X\2", text)
    return text


def check(expected: str, atlas_path: Path) -> int:
    if not atlas_path.is_file():
        print(f"{ATLAS} is missing. Run: {REGENERATE}", file=sys.stderr)
        return 1
    actual = atlas_path.read_text(encoding="utf-8")
    if actual == expected:
        return 0
    masked_actual, masked_expected = mask_versions(actual), mask_versions(expected)
    if masked_actual == masked_expected:
        print(f"{ATLAS} shows older plugin versions; the next regeneration updates them.")
        return 0
    diff = list(
        difflib.unified_diff(
            masked_actual.splitlines(), masked_expected.splitlines(), ATLAS, "expected", lineterm=""
        )
    )
    print("\n".join(diff[:MAX_DIFF_LINES]), file=sys.stderr)
    if len(diff) > MAX_DIFF_LINES:
        print(f"... {len(diff) - MAX_DIFF_LINES} more diff lines", file=sys.stderr)
    print(f"{ATLAS} is out of date. Run: {REGENERATE}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Generate or check {ATLAS}.")
    parser.add_argument("--check", action="store_true", help=f"exit 1 if {ATLAS} is out of date")
    parser.add_argument(
        "--keep-version-lag",
        action="store_true",
        help="do not rewrite the page when only version numbers differ (used by the commit hook)",
    )
    parser.add_argument("--repo-root", type=Path, help="repository root (default: from git)")
    args = parser.parse_args(argv)
    try:
        root = find_repo_root(args.repo_root or Path.cwd())
        atlas_path = root / ATLAS
        if atlas_path.is_symlink():
            raise AtlasError(f"{ATLAS} is a symlink")
        content = render(Source(root))
        if args.check:
            return check(content, atlas_path)
        actual = atlas_path.read_text(encoding="utf-8") if atlas_path.is_file() else ""
        only_lags = mask_versions(actual) == mask_versions(content)
        if actual != content and not (only_lags and args.keep_version_lag):
            atlas_path.write_text(content, encoding="utf-8")
            print(f"{ATLAS} updated")
    except AtlasError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
