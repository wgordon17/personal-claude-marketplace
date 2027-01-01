#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# ///
"""Convert the Claude Code plugins into plain Codex skills under codex/.

    uv run --no-project python .github/scripts/codex_skills.py            # rebuild codex/
    uv run --no-project python .github/scripts/codex_skills.py --check    # fail if it is stale
    uv run --no-project python .github/scripts/codex_skills.py --candidates --out DIR

The plugins are the only source. Settings, the shared guide and the few texts that no general
rule can convert live in .github/codex/. Only skills in the `ready` list of skills.toml reach
codex/; --candidates renders every other skill too, for a test in a real Codex.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

CONFIG_DIR = ".github/codex"
OUTPUT_DIR = "codex"
GUIDE_NAME = "codex-runtime.md"
# Codex cuts a skill that the user names directly after 8,000 bytes of SKILL.md.
MAX_SKILL_BYTES = 7500
MAX_DESCRIPTION_CHARS = 1024
MAX_NAME_CHARS = 64
TEXT_SUFFIXES = frozenset({".md", ".json"})
FORBIDDEN_NAMES = frozenset({".mcp.json", "mcp.json", "plugin.json", "hooks.json", ".app.json"})
# Other relative links are examples in the texts, such as [API](docs/api.md).
OWN_LINK_STARTS = ("../", "./", "references/", "part-", GUIDE_NAME)
MODELS = {"opus": "Astra", "sonnet": "Sol", "haiku": "Luna"}

# Codex prefers assumptions over questions unless a text says that an answer is required.
QUESTIONS_NOTE = (
    "\n**Every question that this skill asks for is required, not optional clarification.** When a "
    "step asks the user something, call `request_user_input_async`, end your turn and leave the "
    "question pending until the user answers. A clear task, a small task or a sensible default is "
    "no reason to skip a question or to answer it yourself. This also holds when another agent "
    "sent the prompt.\n"
)
# Codex stops at the first notes folder it sees unless a text names the command that finds both.
NOTES_NOTE = (
    "\n**Project notes:** they are in the main checkout, the first path that `git worktree list` "
    "prints. Before you plan or change anything, read `hack/PROJECT.md` and `hack/LESSONS.md` "
    "there first, then the ones in your own worktree. Skip files that don't exist.\n"
)

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
LINK_RE = re.compile(r"\[([^\[\]]*)\]\(([^()\s]+)\)")
MODEL_RE = re.compile(r"(?<![\w-])(opus|sonnet|haiku)(?![\w-])", re.IGNORECASE)
CALL_RE = re.compile(r"\b(Agent|SendMessage)\(")
# Frontmatter that is converted, and what Codex has nothing for. Anything else is an error.
SKILL_KEYS = frozenset({"name", "description", "allowed-tools", "compatibility", "argument-hint"})
AGENT_KEYS = frozenset({"name", "description", "model", "tools", "color", "spawned-by"})
# Arguments of the calls that are converted, and those that Codex has nothing for.
CALL_ARGS = {
    "Agent": {"name", "description", "subagent_type", "model", "prompt"}
    | {"mode", "run_in_background", "isolation"},
    "SendMessage": {"to", "message"} | {"summary"},
}
# A string may be followed by the next argument, the end, a note, `+` or another string.
STRING_END_RE = {
    '"': re.compile(r"""(?<!\\)"(?=\s*(?:[,:)+←\]}]|f?["']|\Z))"""),
    "'": re.compile(r"""(?<!\\)'(?=\s*(?:[,:)+←\]}]|\Z))"""),
}
JSON_END_RE = re.compile(r"\}'(?=\s*[,)])")
WORDS = {
    "AskUserQuestion": "request_user_input_async",
    "SendMessage": "followup_task",
    "TaskCreate": "checklist.add",
    "TaskUpdate": "checklist.update",
    "TaskList": "checklist.list",
    "TaskGet": "checklist.get",
    "CronCreate": "watchdog",
    "CronDelete": "stop",
    "CronDeletes": "stops",
    "EnterWorktree": "git worktree add",
    "TaskOutput": "transcript polling",
    "bypassPermissions": "write access",
    "subagent_type": "role",
    "$ARGUMENTS": "the user's request",
}
WORD_RE = re.compile(r"(?<![\w$])(" + "|".join(map(re.escape, WORDS)) + r")(?!\w)")
# Tools that a skill or agent may list: the guide or a rule here covers them. `mcp__` tools are
# optional by the guide.
KNOWN_TOOLS = frozenset(
    {"Read", "Write", "Edit", "Glob", "Grep", "Bash", "LSP", "WebSearch", "WebFetch"}
    | {"Agent", "Skill", "ToolSearch", "AskUserQuestion", "SendMessage"}
    | {"TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "CronCreate", "CronDelete"}
)
WRITE_TOOLS = frozenset({"Edit", "Write"})
READ_ONLY_NOTE = (
    "This role only reads and reports: don't create, change or delete project files, and don't "
    "commit. Two exceptions: a report file that your message asks for, and what the checks you "
    "were asked to run change by themselves, such as a formatter in a hook.\n\n"
)
TEAMS_NOTE = (
    "**Prerequisite:** Agent teams require `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` to be set in "
    "the environment or `settings.json` — without it, named teammates spawned via "
    "`Agent(name=...)` do not join a shared implicit team and `SendMessage` routing between them "
    "will not work."
)
TEAMS_NOTE_RE = re.compile(r"\s+".join(map(re.escape, TEAMS_NOTE.split())) + r"[ \n]*")
LEFTOVER_RE = re.compile(
    r"subagent_type|SendMessage|AskUserQuestion|CLAUDE_PLUGIN_ROOT|CLAUDE_CODE_EXPERIMENTAL"
    r"|\bCron(?:Create|Delete)|\bTask(?:Create|Update|List|Get)\b|\bTeam(?:Create|Delete)\b"
    r"|\b(?:TodoWrite|TodoRead|TaskOutput|TaskStop|CronList|ScheduleWakeup|RemoteTrigger)\b"
    r"|\b(?:Enter|Exit)(?:Worktree|PlanMode)\b|\b(?:NotebookEdit|MultiEdit|ToolSearch)\b"
    r"|\b(?:BashOutput|KillShell|KillBash|SlashCommand|PushNotification|\w+McpResource\w*)\b"
    r"|(?:^|\s)!`[^`\s][^`]*`"  # a command that Claude Code runs before the skill starts
    r"|bypassPermissions|\$ARGUMENTS|\{skill_dir\}|\bAgent\(|\bSkill\("
    r"|(?<![\w-])(?:[Oo]pus|[Ss]onnet|[Hh]aiku)(?![\w-])"
)


class ConversionError(Exception):
    """A source, setting or result that must be fixed by a person."""


# --- Markdown helpers -------------------------------------------------------------------------


def split_frontmatter(text: str, where: str) -> tuple[dict[str, str], str]:
    """Return the top-level frontmatter fields as plain strings, and the body."""
    match = re.match(r"---\n(.*?)\n---\n?", text, re.DOTALL)
    if not match:
        raise ConversionError(f"{where}: no frontmatter")
    fields: dict[str, str] = {}
    key = ""
    for line in match.group(1).splitlines():
        start = re.match(r"([\w-]+):\s*(.*)$", line)
        if start:
            key = start.group(1)
            value = start.group(2).strip()
            fields[key] = "" if value in {"|", ">", "|-", ">-"} else value
        elif key:
            fields[key] = f"{fields[key]} {line.strip()}".strip()
    for name, value in fields.items():
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            fields[name] = value[1:-1]
    return fields, text[match.end() :]


def check_frontmatter(fields: dict[str, str], known: frozenset[str], where: str) -> frozenset[str]:
    """Fail on settings and tools that no rule covers, and return the listed tools."""
    if unknown := sorted(set(fields) - known):
        raise ConversionError(f"{where}: frontmatter that nobody converts: {', '.join(unknown)}")
    listed = re.sub(r"\([^)]*\)", "", fields.get("tools") or fields.get("allowed-tools") or "")
    tools = frozenset(re.findall(r"[^\s,\[\]\"']+", listed))
    if unknown := sorted(t for t in tools - KNOWN_TOOLS if not t.startswith("mcp__")):
        raise ConversionError(f"{where}: tools that nobody converts: {', '.join(unknown)}")
    return tools


def lines_outside_fences(text: str) -> Iterator[tuple[int, str, bool]]:
    """Yield (offset, line, outside) for each line; fence markers count as inside."""
    offset = 0
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = FENCE_RE.match(line)
        outside = not fence and not marker
        if marker:
            run = marker.group(1)
            if not fence:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not line.strip().strip(run[0]):
                fence = ""
        yield offset, line, outside
        offset += len(line)


def find_section(text: str, heading: str, where: str) -> tuple[int, int]:
    """Return the span of the one section with this heading, its subsections included."""
    found: list[tuple[int, int]] = []
    headings: list[tuple[int, int, str]] = []
    for offset, line, outside in lines_outside_fences(text):
        match = HEADING_RE.match(line) if outside else None
        if match:
            headings.append((offset, len(match.group(1)), match.group(2)))
    for index, (start, level, title) in enumerate(headings):
        if title == heading:
            end = next((o for o, lvl, _ in headings[index + 1 :] if lvl <= level), len(text))
            found.append((start, end))
    if len(found) != 1:
        raise ConversionError(f"{where}: heading {heading!r} found {len(found)} times, expected 1")
    return found[0]


def split_body(body: str, limit: int) -> list[str]:
    """Cut a body into parts of at most `limit` bytes, at headings where possible.

    A code block is never cut, so one that is larger than the limit makes a larger part.
    """
    headings: set[int] = set()
    blanks: set[int] = set()
    for offset, line, outside in lines_outside_fences(body):
        if outside and HEADING_RE.match(line):
            headings.add(offset)
        elif outside and not line.strip():
            blanks.add(offset + len(line))
    parts: list[str] = []
    start = 0
    while len(body[start:].encode()) > limit:
        reachable = [
            cut
            for cut in sorted(headings | blanks)
            if cut > start and len(body[start:cut].encode()) <= limit
        ]
        at_heading = [
            cut
            for cut in reachable
            if cut in headings and len(body[start:cut].encode()) >= limit * 0.4
        ]
        if at_heading or reachable:
            cut = (at_heading or reachable)[-1]
        else:
            later = [cut for cut in sorted(headings | blanks) if cut > start]
            if not later:
                break
            cut = later[0]
        parts.append(body[start:cut])
        start = cut
    parts.append(body[start:])
    return [part for part in parts if part.strip()]


# --- Tool calls -------------------------------------------------------------------------------


def _end_of_value(text: str, pos: int, where: str) -> int:
    """Return the offset of the comma, bracket or end-of-line note that ends this argument."""
    depth = 0
    while pos < len(text):
        char = text[pos]
        if char in "\"'" and (char == '"' or not text[pos - 1].isalnum()):
            # The texts don't escape every inner quote, so the closing one is recognized by what
            # follows it. A quoted JSON object ends with its bracket.
            closing = JSON_END_RE if text.startswith("'{", pos) else STRING_END_RE[char]
            end = closing.search(text, pos + 1)
            if not end:
                break
            pos = end.end()
            continue
        if char == "<" and (close := re.compile(r">(?=\s*(?:[,)+←]|$))").search(text, pos)):
            pos = close.end()
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return pos
            depth -= 1
        elif char in ",←" and depth == 0:
            return pos
        pos += 1
    raise ConversionError(f"{where}: call has no end")


def call_region(text: str, pos: int) -> str:
    """Cut the text off where a call that starts here must have ended: at the next fence."""
    fence = re.compile(r"^\s*(?:`{3,}|~{3,})", re.MULTILINE).search(text, pos)
    return text[: fence.start()] if fence else text


def parse_call(text: str, pos: int, where: str) -> tuple[list[tuple[str, str]], int]:
    """Parse the arguments from just after the opening bracket; return them and the end."""
    args: list[tuple[str, str]] = []
    text = call_region(text, pos)
    while True:
        end = _end_of_value(text, pos, where)
        raw = text[pos:end].strip()
        if raw:
            named = re.match(r"([a-z_]+)\s*=\s*(.*)$", raw, re.DOTALL)
            args.append((named.group(1), named.group(2)) if named else ("", raw))
        if text[end] == ")":
            return args, end + 1
        pos = end + 1
        # A note such as "← MUST be the id" runs to the end of its line.
        if note := re.match(r"[ \t]*←[^\n]*", text[end if text[end] == "←" else pos :]):
            pos = (end if text[end] == "←" else pos) + note.end()


def task_name(value: str) -> str:
    """Codex task names allow only lowercase letters, digits and underscores."""
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")[:60].strip("_")


def _prefix_message(message: str, note: str) -> str:
    if message.startswith('"'):
        return f'"{note} {message[1:]}'
    if message.startswith("<"):
        return f"<{note} Then: {message[1:]}"
    return f'"{note} " + {message}'


def _convert_call(
    name: str, args: list[tuple[str, str]], plugin: str, agents: dict[str, str], roles: str
) -> tuple[str, list[tuple[str, str]]]:
    more = [arg for arg in args if arg in {("", "..."), ("", "…")}]
    args = [arg for arg in args if arg not in more]
    if more and not args:
        return ("spawn_agent" if name == "Agent" else "followup_task"), more
    given = dict(args)
    # Nothing may disappear unnoticed: every argument is either converted or dropped on purpose.
    if unknown := sorted({key or "without a name" for key in given} - CALL_ARGS[name]):
        raise ConversionError(f"{name} call has arguments nobody converts: {', '.join(unknown)}")
    if len(given) != len(args):
        raise ConversionError(f"{name} call names an argument twice")
    out: list[tuple[str, str]] = []
    if name == "SendMessage":
        if "to" not in given:
            raise ConversionError("SendMessage call has no `to`")
        target = given["to"]
        if target.strip("\"'") == "team-lead":
            tool = "send_message"
        else:
            tool = "followup_task"
            if re.fullmatch(r'"[\w -]+"', target):
                target = f'"{task_name(target)}"'
        out.append(("target", target))
        if "message" in given:
            out.append(("message", given["message"]))
        return tool, out + more

    role = given.get("subagent_type", "").strip("\"'")
    role = role.removeprefix(f"{plugin}:")
    if role and role != "general-purpose" and role not in agents:
        raise ConversionError(f"Agent call has a type that nobody converts: {role}")
    label = given.get("name") or given.get("description")
    if not label and role:
        label = f'"{role}"'
    if label:
        if label.startswith(("f", '"')):
            label = f'"{task_name(label.removeprefix("f"))}"'
        out.append(("task_name", label))
    if "model" in given:
        out.append(("model", given["model"]))
    elif agents.get(role):
        # An agent type brings its own model, a role file can't.
        out.append(("model", f'"{agents[role]}"'))
    message = given.get("prompt")
    if role in agents:
        note = f"First read {roles}/{role}.md completely and act in that role."
        message = _prefix_message(message, note) if message else f'"{note}"'
    if message:
        out.append(("message", message))
    if len(given) > 1 or message:
        out.append(("fork_turns", '"none"'))
    return "spawn_agent", out + more


def convert_calls(text: str, plugin: str, agents: dict[str, str], roles: str, where: str) -> str:
    """Rewrite Agent(...) and SendMessage(...) calls, which may span several lines."""
    out: list[str] = []
    pos = 0
    while match := CALL_RE.search(text, pos):
        line = text.count("\n", 0, match.start()) + 1
        args, end = parse_call(text, match.end(), f"{where}:{line}")
        try:
            tool, new_args = _convert_call(match.group(1), args, plugin, agents, roles)
        except ConversionError as err:
            raise ConversionError(f"{where}:{line}: {err}") from err
        rendered = [f"{key}={value}" if key else value for key, value in new_args]
        source_line = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
        indent = re.match(r"\s*", source_line)
        pad = indent.group(0) if indent else ""
        if "\n" in text[match.start() : end]:
            inner = f",\n{pad}  ".join(rendered)
            call = f"{tool}(\n{pad}  {inner}\n{pad})"
        else:
            call = f"{tool}({', '.join(rendered)})"
        out += [text[pos : match.start()], call]
        pos = end
    return "".join(out) + text[pos:]


# --- Converter --------------------------------------------------------------------------------


@dataclass
class Skill:
    """One Codex skill and the source files it is made from."""

    name: str
    plugin: str
    source: PurePosixPath


@dataclass
class Settings:
    """The contents of skills.toml."""

    plugins: list[str]
    ready: list[str]
    excluded: dict[str, str]
    descriptions: dict[str, str]
    files: dict[str, str]
    sections: list[dict[str, str]]


@dataclass
class Converter:
    """Renders skills from the plugin sources into a mapping of path to text."""

    root: Path
    settings: Settings
    skills: dict[str, Skill] = field(default_factory=dict)
    # Plugin -> agent -> the model that the agent's frontmatter names, or "".
    agents: dict[str, dict[str, str]] = field(default_factory=dict)
    rendered: set[str] = field(default_factory=set)
    used_sections: set[int] = field(default_factory=set)
    used_files: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, root: Path) -> Converter:
        data = tomllib.loads((root / CONFIG_DIR / "skills.toml").read_text(encoding="utf-8"))
        known = {"plugins", "ready", "excluded", "descriptions", "files", "sections"}
        if unknown := sorted(set(data) - known):
            raise ConversionError(f"skills.toml: unknown settings {', '.join(unknown)}")
        settings = Settings(
            plugins=data["plugins"],
            ready=data["ready"],
            excluded=data.get("excluded", {}),
            descriptions=data.get("descriptions", {}),
            files=data.get("files", {}),
            sections=data.get("sections", []),
        )
        converter = cls(root, settings)
        converter._find_skills()
        return converter

    def _find_skills(self) -> None:
        seen: set[str] = set()
        for plugin in self.settings.plugins:
            base = self.root / plugin
            self.agents[plugin] = {
                p.stem: split_frontmatter(p.read_text(encoding="utf-8"), str(p))[0].get("model", "")
                for p in sorted((base / "agents").glob("*.md"))
            }
            sources = [(p.parent.name, p) for p in sorted((base / "skills").glob("*/SKILL.md"))]
            sources += [(p.stem, p) for p in sorted((base / "commands").glob("*.md"))]
            for name, path in sources:
                if not NAME_RE.match(name) or len(name) > MAX_NAME_CHARS:
                    raise ConversionError(f"{path}: {name!r} is not a valid skill name")
                if name in seen:
                    raise ConversionError(f"two skills are called {name!r}; names must be unique")
                seen.add(name)
                if name not in self.settings.excluded:
                    source = PurePosixPath(path.relative_to(self.root).as_posix())
                    self.skills[name] = Skill(name, plugin, source)
        ready = self.settings.ready
        if len(set(ready)) != len(ready):
            raise ConversionError("skills.toml: `ready` names a skill twice")
        for name in ready:
            if name not in self.skills:
                raise ConversionError(f"skills.toml: ready skill {name!r} is excluded or unknown")
        for name in self.settings.descriptions:
            if name not in self.skills:
                raise ConversionError(f"skills.toml: description for unknown skill {name!r}")
        for name in self.settings.excluded:
            if name not in seen:
                raise ConversionError(f"skills.toml: excluded skill {name!r} does not exist")

    # Sources and targets

    def _read(self, source: PurePosixPath) -> str:
        """Read a source file with its overrides applied."""
        path = self.root / source
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise ConversionError(f"{source}: symlinks are not copied")
        key = str(source)
        overrides = self.root / CONFIG_DIR / "overrides"
        if key in self.settings.files:
            self.used_files.add(key)
            return (overrides / self.settings.files[key]).read_text(encoding="utf-8")
        text = path.read_text(encoding="utf-8")
        for index, section in enumerate(self.settings.sections):
            if section["file"] != key:
                continue
            self.used_sections.add(index)
            start, end = find_section(text, section["heading"], key)
            digest = hashlib.sha256(text[start:end].encode()).hexdigest()
            if digest != section["sha256"]:
                raise ConversionError(
                    f"{key}: section {section['heading']!r} changed. Check that "
                    f"{section['with'] or 'leaving it out'} still fits, then set sha256 to {digest}"
                )
            new = (overrides / section["with"]).read_text("utf-8") if section["with"] else ""
            text = text[:start] + (new.rstrip("\n") + "\n\n" if new else "") + text[end:]
        return text

    def target(self, source: PurePosixPath) -> PurePosixPath | None:
        """Return where a source file goes inside codex/, or None if it is not copied."""
        parts = source.parts
        if len(parts) < 3 or parts[0] not in self.settings.plugins:
            return None
        plugin, kind = parts[0], parts[1]
        if kind == "references":
            return source
        if kind == "agents" and len(parts) == 3:
            return PurePosixPath(plugin, "references", "roles", parts[2])
        if kind == "commands" and source.stem in self.rendered:
            return PurePosixPath(plugin, "skills", source.stem, "SKILL.md")
        if kind == "skills" and parts[2] in self.rendered:
            return source
        if kind == "skills" and source.name != "SKILL.md":
            # Borrowed from a skill that isn't in this copy, which must not get a folder.
            return PurePosixPath(plugin, "references", parts[2], source.name)
        return None

    # Text rules

    def _convert_links(self, text: str, source: PurePosixPath, needs: set[PurePosixPath]) -> str:
        home = self.target(source)
        assert home is not None
        base = self.root / source.parent

        def replace(match: re.Match[str]) -> str:
            label, link = match.groups()
            file_part, hash_mark, anchor = link.partition("#")
            if not file_part or ":" in file_part or not (base / file_part).is_file():
                return match.group(0)
            resolved = Path(os.path.normpath(base / file_part))
            if not resolved.is_relative_to(self.root):
                raise ConversionError(f"{source}: link {link} leaves the repository")
            linked = PurePosixPath(resolved.relative_to(self.root).as_posix())
            label = re.sub(r"^\{skill_dir\}/(?:\.\./)*", "", label)
            new_home = self.target(linked)
            if new_home is None:
                return label
            needs.add(linked)
            relative = PurePosixPath(os.path.relpath(new_home, home.parent)).as_posix()
            return f"[{label}]({relative}{hash_mark}{anchor})"

        return LINK_RE.sub(replace, text)

    def convert(self, text: str, source: PurePosixPath, needs: set[PurePosixPath]) -> str:
        """Apply every general rule to one text and record the files it needs."""
        plugin = source.parts[0]
        agents = self.agents[plugin]
        text = re.sub(r"^> \*\*Note:\*\* `\{skill_dir\}` refers to .*\n\n?", "", text, flags=re.M)
        text = re.sub(r"^<!-- OMP note:.*-->\n", "", text, flags=re.M)
        text = TEAMS_NOTE_RE.sub("", text)
        text = re.sub(r"\\n▸dp:[^\"`\n]*", "", text)
        text = self._convert_links(text, source, needs)
        home = self.target(source)
        assert home is not None

        def relative(target: str) -> str:
            return PurePosixPath(os.path.relpath(f"{plugin}/{target}", home.parent)).as_posix()

        text = convert_calls(text, plugin, agents, relative("references/roles"), str(source))
        text = re.sub(
            rf"(?<![\w/.]){plugin}/references/(?=[\w-]+\.md)", relative("references") + "/", text
        )
        text = re.sub(r'\bSkill\(\s*(?:skill=)?"(?:[a-z-]+:)?([a-z-]+)"\s*(?:,\s*)?', r"$\1(", text)
        text = text.replace("{skill_dir}/", "").replace("{skill_dir}", "this skill's folder")
        text = re.sub(r"`Agent`|\bAgent(?= tool\b| call)", "`spawn_agent`", text)
        names = "|".join(sorted([*self.skills, *self.settings.excluded], key=len, reverse=True))
        prefix = "|".join(self.settings.plugins)

        def mention(match: re.Match[str]) -> str:
            name = match.group(1)
            if name in self.settings.excluded:
                return f"{name} (not available in Codex)"
            return f"${name}"

        text = re.sub(
            rf"(?<![\w/.}}>)\]~*-])/(?:(?:{prefix}):)?({names})(?![\w/-]|\.\w)", mention, text
        )

        def unprefix(match: re.Match[str]) -> str:
            name = match.group(1)
            return f"role:{name}" if name in agents else name

        text = re.sub(rf"(?<![\w-])(?:{prefix}):([a-z][a-z-]*[a-z])", unprefix, text)
        # The default agent type has no role file; what matters is that it starts fresh.
        text = re.sub(r'subagent_type[:=]\s*"general-purpose"', 'fork_turns="none"', text)
        for role in re.findall(r"subagent_type[:=]\s*[\"']([^\"']*)[\"']", text):
            if role.removeprefix("role:") not in agents:
                raise ConversionError(f"{source}: agent type that nobody converts: {role}")
        text = re.sub(r"(`?)\bCronCreate\1 (?:watchdog|job)\b", "watchdog", text)
        text = WORD_RE.sub(lambda m: WORDS[m.group(1)], text)
        text = MODEL_RE.sub(lambda m: MODELS[m.group(1).lower()], text)
        for role in re.findall(r"role:([a-z-]+)|references/roles/([a-z-]+)\.md", text):
            name = role[0] or role[1]
            if name in agents:
                needs.add(PurePosixPath(plugin, "agents", f"{name}.md"))
        # Shared references are sometimes named without a link.
        for path in (self.root / plugin / "references").glob("*"):
            if path.is_file() and path.name in text:
                needs.add(PurePosixPath(plugin, "references", path.name))
        return text

    # Rendering

    def _render_skill(self, skill: Skill, needs: set[PurePosixPath]) -> dict[str, str]:
        source = skill.source
        fields, body = split_frontmatter(self._read(source), str(source))
        check_frontmatter(fields, SKILL_KEYS, str(source))
        original = self.settings.descriptions.get(skill.name) or fields.get("description", "")
        description = self.convert(original, source, needs).strip()
        if not description:
            raise ConversionError(f"{source}: no description")
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise ConversionError(
                f"{source}: description is longer than {MAX_DESCRIPTION_CHARS} characters"
            )
        body = self.convert(body, source, needs).strip("\n") + "\n"
        quoted = json.dumps(description, ensure_ascii=False)
        head = (
            f"---\nname: {skill.name}\ndescription: {quoted}\n---\n\n"
            f"**First read [{GUIDE_NAME}](../../references/{GUIDE_NAME}) completely.** It says how "
            "Codex differs from what this skill may assume. Where the two differ, the guide wins.\n"
        )
        if "request_user_input_async" in body:
            head += QUESTIONS_NOTE
        if "{memory_dir}" in body:
            head += NOTES_NOTE
        folder = PurePosixPath(skill.plugin, "skills", skill.name)
        if len(f"{head}\n{body}".encode()) <= MAX_SKILL_BYTES:
            return {str(folder / "SKILL.md"): f"{head}\n{body}"}

        files: dict[str, str] = {}
        rows: list[str] = []
        parts = split_body(body, MAX_SKILL_BYTES)
        for number, part in enumerate(parts, 1):
            name = f"part-{number}.md"
            files[str(folder / name)] = part.strip("\n") + "\n"
            headings = [
                (len(match.group(1)), match.group(2))
                for _, line, outside in lines_outside_fences(part)
                if outside and (match := HEADING_RE.match(line))
            ]
            titles = [t for level, t in headings if level <= 2] or [t for _, t in headings]
            rows.append(
                f"{number}. [{name}]({name})" + (f": {'; '.join(titles)}" if titles else "")
            )
        count = "1 part" if len(parts) == 1 else f"{len(parts)} parts"
        files[str(folder / "SKILL.md")] = (
            f"{head}\nThis file is only the start. The instructions are in {count} next to it. "
            "**Before you act, read every part completely and in this order**, one file per "
            "command. Don't search in them or skip one: later parts hold rules for earlier steps. "
            "If an output was cut off, read the rest.\n\n" + "\n".join(rows) + "\n"
        )
        return files

    def render(self, names: list[str]) -> dict[str, str]:
        """Return every file of the copy, by path inside the output folder."""
        self.rendered = set(names)
        files: dict[str, str] = {}
        needs: set[PurePosixPath] = set()
        for name in names:
            skill = self.skills[name]
            files |= self._render_skill(skill, needs)
            if skill.source.name == "SKILL.md":
                folder = self.root / skill.source.parent
                needs |= {
                    PurePosixPath(p.relative_to(self.root).as_posix())
                    for p in folder.rglob("*")
                    if p.name != "SKILL.md" and (p.is_symlink() or p.is_file())
                }
        done: set[PurePosixPath] = set()
        while todo := sorted(needs - done):
            source = todo[0]
            done.add(source)
            target = self.target(source)
            if target is None or target.name == "SKILL.md":
                continue
            if source.suffix not in TEXT_SUFFIXES:
                raise ConversionError(f"{source}: only .md and .json files can be converted")
            text = self._read(source)
            if source.parts[1] == "agents":
                fields, text = split_frontmatter(text, str(source))
                tools = check_frontmatter(fields, AGENT_KEYS, str(source))
                text = text.lstrip("\n")
                # Helpers share a writable sandbox, so the limit has to be in the text.
                if tools and not tools & WRITE_TOOLS:
                    text = READ_ONLY_NOTE + text
                if model := fields.get("model"):
                    text = f"Model for this role: {model}.\n\n{text}"
            files[str(target)] = self.convert(text, source, needs)
        guide = (self.root / CONFIG_DIR / "runtime.md").read_text(encoding="utf-8")
        entries = [
            {"name": s.name, "plugin": s.plugin, "path": f"{s.plugin}/skills/{s.name}"}
            for s in sorted((self.skills[n] for n in names), key=lambda s: s.name)
        ]
        for plugin in {entry["plugin"] for entry in entries}:
            files[f"{plugin}/references/{GUIDE_NAME}"] = guide
        files["manifest.json"] = json.dumps({"schema": 1, "skills": entries}, indent=2) + "\n"
        validate(files)
        return files

    def check_overrides_used(self) -> None:
        """Fail on an override whose file no candidate uses any more."""
        unused = [
            f"{s['file']} ({s['heading']})"
            for i, s in enumerate(self.settings.sections)
            if i not in self.used_sections
        ]
        unused += sorted(set(self.settings.files) - self.used_files)
        if unused:
            raise ConversionError(f"skills.toml: overrides that nothing uses: {', '.join(unused)}")


def validate(files: dict[str, str]) -> None:
    """Check the rendered copy itself, whatever produced it."""
    problems: list[str] = []
    for path, text in sorted(files.items()):
        pure = PurePosixPath(path)
        if pure.name in FORBIDDEN_NAMES:
            problems.append(f"{path}: the server refuses this file name")
        if pure.name == "SKILL.md" and len(text.encode()) > MAX_SKILL_BYTES:
            problems.append(f"{path}: {len(text.encode())} bytes, limit {MAX_SKILL_BYTES}")
        if pure.suffix == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as err:
                problems.append(f"{path}: not valid JSON: {err}")
        for number, line in enumerate(text.splitlines(), 1):
            if pure.name != GUIDE_NAME and (left := LEFTOVER_RE.search(line)):
                problems.append(f"{path}:{number}: Claude syntax left: {left.group(0)}")
            for _, link in LINK_RE.findall(line):
                target = link.partition("#")[0]
                if not target.endswith((".md", ".json")) or ":" in target:
                    continue
                resolved = os.path.normpath((pure.parent / target).as_posix())
                if resolved.startswith("../") or target.startswith("/"):
                    problems.append(f"{path}:{number}: link {link} leaves the copy")
                elif resolved not in files and target.startswith(OWN_LINK_STARTS):
                    problems.append(f"{path}:{number}: link {link} has no target")
    if manifest := files.get("manifest.json"):
        listed = {entry["path"] for entry in json.loads(manifest)["skills"]}
        if not listed:
            problems.append("manifest.json: no skills, and the server refuses an empty list")
        folders = {"/".join(path.split("/")[:3]) for path in files if "/skills/" in path}
        problems += [f"{path}: folder and manifest differ" for path in sorted(listed ^ folders)]
    if problems:
        raise ConversionError("\n".join(problems))


# --- Command line -----------------------------------------------------------------------------


def compare(files: dict[str, str], out: Path) -> list[str]:
    """List every difference between the rendered files and a folder."""
    if out.is_symlink():
        return [f"{out.name}: is a symlink"]
    problems: list[str] = []
    found: set[str] = set()
    folders = {str(parent) for name in files for parent in PurePosixPath(name).parents}
    for path in sorted(out.rglob("*")):
        name = path.relative_to(out).as_posix()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            problems.append(f"{name}: not a regular file")
        elif path.is_dir():
            # Also what a checkout leaves of a submodule.
            if name not in folders:
                problems.append(f"{name}: folder not generated")
        else:
            found.add(name)
            if name not in files:
                problems.append(f"{name}: not generated")
            elif path.read_bytes() != files[name].encode():
                problems.append(f"{name}: out of date")
            elif path.stat().st_mode & 0o111:
                problems.append(f"{name}: executable")
    return problems + [f"{name}: missing" for name in sorted(set(files) - found)]


def write(files: dict[str, str], out: Path) -> None:
    """Replace a folder by the rendered files."""
    if out.is_symlink():
        raise ConversionError(f"{out} is a symlink")
    if out.exists():
        shutil.rmtree(out)
    for name, text in files.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())


def main(argv: list[str] | None = None, echo: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description="Generate the Codex skills from the plugins.")
    parser.add_argument("--check", action="store_true", help="compare only, change nothing")
    parser.add_argument("--candidates", action="store_true", help="render untested skills too")
    parser.add_argument("--out", type=Path, help="folder to write to (default: codex/)")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args(argv)
    if args.candidates and (args.check or args.out is None):
        parser.error("--candidates needs --out, and can't be combined with --check")
    root = args.root.resolve()
    out = args.out or root / OUTPUT_DIR
    if args.out and not args.check and out.exists() and any(out.iterdir()):
        parser.error(f"{out} is not empty")
    try:
        converter = Converter.load(root)
        # Always render everything, so a source change can't silently break an untested skill.
        everything = converter.render(sorted(converter.skills))
        converter.check_overrides_used()
        files = everything if args.candidates else converter.render(converter.settings.ready)
        if args.check:
            if problems := compare(files, out):
                echo("\n".join(problems))
                echo("codex/ is generated. Run `make codex-skills` and commit the result.")
                return 1
            return 0
        if out.exists() and not compare(files, out):
            return 0
        write(files, out)
    except ConversionError as err:
        echo(f"codex_skills: {err}")
        return 1
    skills = [name for name in files if name.endswith("/SKILL.md")]
    echo(f"{len(skills)} skills, {len(files)} files written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
