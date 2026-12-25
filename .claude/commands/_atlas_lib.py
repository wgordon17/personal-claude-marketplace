"""Shared parsing for generate-atlas.py and atlas-health-llm.py.

Not runnable on its own: callers declare PyYAML in their PEP 723 block.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

MARKETPLACE = ".claude-plugin/marketplace.json"
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_PLUGIN_SOURCE_RE = re.compile(r"^(?:\./)?([A-Za-z0-9][A-Za-z0-9._-]*)/?$")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
_SCRIPT_RE = re.compile(r"[\w./-]+\.(?:py|sh|js|ts)\b")


class AtlasError(Exception):
    """A problem in the repository that stops the page from being built."""


def run_git(root: Path, *args: str) -> str:
    """Run git in root and return stdout, raising AtlasError on failure."""
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise AtlasError(f"git {args[0]} failed: {detail}")
    return proc.stdout.decode("utf-8", "replace")


def find_repo_root(cwd: Path) -> Path:
    return Path(run_git(cwd, "rev-parse", "--show-toplevel").strip())


class Source:
    """Tracked regular files, read from the working tree or from a commit.

    Untracked files and symlinks are never listed, so neither a local draft nor a link
    to a file outside the repository can reach the generated page or a model prompt.
    """

    def __init__(self, root: Path, commit: str | None = None) -> None:
        self.root = root.resolve()
        self.commit = commit
        self._cache: dict[str, str] = {}

    @cached_property
    def files(self) -> frozenset[str]:
        if self.commit is None:
            listing = run_git(self.root, "ls-files", "-s", "-z")
        else:
            listing = run_git(self.root, "ls-tree", "-r", "-z", self.commit)
        paths: set[str] = set()
        for entry in listing.split("\0"):
            meta, tab, path = entry.partition("\t")
            if not tab or meta.split(" ", 1)[0] not in _REGULAR_FILE_MODES:
                continue
            if self.commit is None and not self._is_safe_worktree_file(path):
                continue
            paths.add(path)
        return frozenset(paths)

    def _is_safe_worktree_file(self, path: str) -> bool:
        """True when path exists and no component of it is a symlink."""
        target = self.root / path
        return target.is_file() and target.resolve() == target

    def read(self, path: str) -> str:
        if path not in self.files:
            raise AtlasError(f"{path} is not a tracked regular file")
        if path not in self._cache:
            if self.commit is None:
                text = (self.root / path).read_bytes().decode("utf-8", "replace")
            else:
                text = run_git(self.root, "show", f"{self.commit}:{path}")
            self._cache[path] = text
        return self._cache[path]

    def read_json(self, path: str) -> dict[str, Any]:
        try:
            data = json.loads(self.read(path))
        except json.JSONDecodeError as exc:
            raise AtlasError(f"{path}: invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise AtlasError(f"{path}: expected a JSON object")
        return data

    def under(self, directory: str) -> list[str]:
        prefix = f"{directory}/"
        return sorted(p for p in self.files if p.startswith(prefix))


@dataclass
class Skill:
    name: str
    path: str
    description: str
    tools: list[str]
    body: str

    @property
    def directory(self) -> str:
        return str(PurePosixPath(self.path).parent)


@dataclass
class Agent:
    name: str
    plugin: str
    path: str
    description: str
    tools: list[str]
    model: str
    spawned_by: list[str]
    body: str

    @property
    def qualified(self) -> str:
        return f"{self.plugin}:{self.name}"


@dataclass
class Command:
    name: str
    path: str
    description: str
    body: str


@dataclass
class Hook:
    event: str
    matcher: str
    script: str


@dataclass
class McpServer:
    name: str
    transport: str
    endpoint: str


@dataclass
class Plugin:
    name: str
    version: str
    description: str
    directory: str
    tags: list[str]
    manifest_versions: dict[str, str] = field(default_factory=dict)
    skills: list[Skill] = field(default_factory=list)
    agents: list[Agent] = field(default_factory=list)
    commands: list[Command] = field(default_factory=list)
    hooks: list[Hook] = field(default_factory=list)
    mcp_servers: list[McpServer] = field(default_factory=list)
    references: list[str] = field(default_factory=list)

    @property
    def has_components(self) -> bool:
        return any((self.skills, self.agents, self.commands, self.hooks, self.mcp_servers))

    @property
    def is_lsp(self) -> bool:
        return "lsp" in self.tags and not self.has_components


def split_frontmatter(text: str, path: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter, body). A file without frontmatter yields an empty mapping."""
    text = text.removeprefix("\ufeff")
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        if text.startswith(("---\n", "---\r\n")):
            raise AtlasError(f"{path}: frontmatter is not closed")
        return {}, text
    try:
        data = yaml.safe_load(match.group(1))
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: an impossible date
        raise AtlasError(f"{path}: invalid frontmatter: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise AtlasError(f"{path}: frontmatter is not a mapping")
    return data, text[match.end() :]


def split_list(raw: Any) -> list[str]:
    """Split a YAML list, comma list or space list, keeping `Bash(git add:*)` whole."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    items: list[str] = []
    current = ""
    depth = 0
    for char in str(raw):
        if depth == 0 and (char == "," or char.isspace()):
            if current:
                items.append(current)
            current = ""
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        depth = max(depth, 0)
        current += char
    if current:
        items.append(current)
    return items


def safe_endpoint(config: dict[str, Any]) -> tuple[str, str]:
    """Return (transport, endpoint) without userinfo, query, arguments, headers or env."""
    url = config.get("url")
    if url:
        endpoint = re.sub(r"(?<=//)[^/@]*@", "", re.split(r"[?#]", str(url), maxsplit=1)[0])
        return str(config.get("type", "http")), endpoint
    command = str(config.get("command", "")).split()
    return str(config.get("type", "stdio")), PurePosixPath(command[0]).name if command else ""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _parse_hooks(source: Source, directory: str) -> list[Hook]:
    path = f"{directory}/hooks/hooks.json"
    if path not in source.files:
        return []
    hooks: list[Hook] = []
    events = source.read_json(path).get("hooks", {})
    try:
        for event, groups in events.items():
            for group in groups:
                for entry in group["hooks"]:
                    command = _text(entry.get("command")).replace("${CLAUDE_PLUGIN_ROOT}/", "")
                    script = _SCRIPT_RE.search(command)
                    label = script.group(0) if script else "inline command"
                    hooks.append(Hook(event, _text(group.get("matcher")), label))
    except (AttributeError, KeyError, TypeError) as exc:
        raise AtlasError(f"{path}: unexpected hook structure: {exc!r}") from exc
    return hooks


def _parse_mcp(source: Source, directory: str) -> list[McpServer]:
    path = f"{directory}/.mcp.json"
    if path not in source.files:
        return []
    servers = source.read_json(path).get("mcpServers", {})
    if not isinstance(servers, dict) or not all(isinstance(c, dict) for c in servers.values()):
        raise AtlasError(f"{path}: mcpServers must map names to objects")
    return [McpServer(name, *safe_endpoint(config)) for name, config in sorted(servers.items())]


def _parse_components(source: Source, plugin: Plugin) -> None:
    for path in source.under(plugin.directory):
        parts: tuple[str, ...] = PurePosixPath(path).relative_to(plugin.directory).parts
        in_references = parts[0] == "references" and len(parts) > 1
        in_skill_references = len(parts) > 3 and parts[0] == "skills" and parts[2] == "references"
        if in_references or in_skill_references:
            plugin.references.append(path)
            continue
        is_skill = len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md"
        is_flat = len(parts) == 2 and path.endswith(".md")
        if not is_skill and not (is_flat and parts[0] in ("agents", "commands")):
            continue
        meta, body = split_frontmatter(source.read(path), path)
        stem = PurePosixPath(path).stem
        description = _text(meta.get("description"))
        if is_skill:
            tools = split_list(meta.get("allowed-tools"))
            name = _text(meta.get("name")) or parts[1]
            plugin.skills.append(Skill(name, path, description, tools, body))
        elif parts[0] == "agents":
            plugin.agents.append(
                Agent(
                    name=_text(meta.get("name")) or stem,
                    plugin=plugin.name,
                    path=path,
                    description=description,
                    tools=split_list(meta.get("tools")),
                    model=_text(meta.get("model")),
                    spawned_by=split_list(meta.get("spawned-by")),
                    body=body,
                )
            )
        else:
            plugin.commands.append(Command(stem, path, description, body))


def load_plugins(source: Source) -> list[Plugin]:
    """Parse every registered plugin, in marketplace order."""
    plugins: list[Plugin] = []
    for entry in source.read_json(MARKETPLACE).get("plugins", []):
        if not isinstance(entry, dict) or not entry.get("name"):
            raise AtlasError(f"{MARKETPLACE}: plugin entry without a name: {entry!r}")
        match = _PLUGIN_SOURCE_RE.match(str(entry.get("source", "")))
        if match is None:
            raise AtlasError(f"{MARKETPLACE}: unsupported plugin source {entry.get('source')!r}")
        directory = match.group(1)
        if not source.under(directory):
            raise AtlasError(f"{MARKETPLACE}: no tracked files in plugin source {directory!r}")
        plugin = Plugin(
            name=str(entry["name"]),
            version=str(entry.get("version", "")),
            description=_text(entry.get("description")),
            directory=directory,
            tags=[str(tag) for tag in entry.get("tags") or []],
        )
        for manifest in (f"{directory}/.claude-plugin/plugin.json", f"{directory}/plugin.json"):
            if manifest in source.files:
                plugin.manifest_versions[manifest] = str(
                    source.read_json(manifest).get("version", "")
                )
        _parse_components(source, plugin)
        plugin.hooks = _parse_hooks(source, directory)
        plugin.mcp_servers = _parse_mcp(source, directory)
        plugins.append(plugin)
    return plugins
