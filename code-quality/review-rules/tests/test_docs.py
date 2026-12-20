"""Pure-Python documentation coverage checks for code-quality/README.md."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from review_rules import cli, paths

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = PROJECT_ROOT.parent
README_PATH = PLUGIN_ROOT / "README.md"
HOOK_PATH = PLUGIN_ROOT / "hooks" / "capture-prompt.py"
COMMANDS_DIR = PLUGIN_ROOT / "commands"
AGENTS_DIR = PLUGIN_ROOT / "agents"
SKILLS_DIR = PLUGIN_ROOT / "skills"

_ENV_VAR_RE = re.compile(r"REVIEW_RULES_[A-Z_]+")


def _readme_text() -> str:
    return README_PATH.read_text(encoding="utf-8")


def _collect_subcommands(parser: argparse.ArgumentParser, prefix: str = "") -> list[str]:
    found: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            help_text = parser.format_help()
            for name, subparser in action.choices.items():
                assert name in help_text, f"Subcommand {name!r} missing from help for {prefix!r}"
                full = f"{prefix} {name}".strip()
                found.append(full)
                found.extend(_collect_subcommands(subparser, full))
    return found


def _collect_ingest_choices(parser: argparse.ArgumentParser) -> list[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            ingest_parser = action.choices.get("ingest")
            if ingest_parser is None:
                continue
            for sub_action in ingest_parser._actions:
                if sub_action.dest == "target" and sub_action.choices is not None:
                    return [str(choice) for choice in sub_action.choices]
    raise AssertionError("Could not find ingest target choices on CLI parser")


def test_readme_covers_all_cli_subcommands() -> None:
    readme = _readme_text()
    parser = cli.build_parser()
    subcommands = _collect_subcommands(parser)
    assert subcommands, "Expected CLI subcommands from build_parser()"

    missing = [cmd for cmd in subcommands if f"`{cmd}`" not in readme and f"`{cmd} " not in readme]
    assert not missing, f"Subcommands missing from {README_PATH}: {missing}"


def test_readme_covers_all_ingest_sources() -> None:
    readme = _readme_text()
    parser = cli.build_parser()
    sources = _collect_ingest_choices(parser)
    assert "github" in sources
    assert "all" in sources

    missing = [src for src in sources if f"`{src}`" not in readme]
    assert not missing, f"Ingest sources missing from {README_PATH}: {missing}"


def test_readme_covers_all_env_vars() -> None:
    readme = _readme_text()
    env_vars: set[str] = set()

    for py_file in (PROJECT_ROOT / "src").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        env_vars.update(_ENV_VAR_RE.findall(text))

    assert HOOK_PATH.is_file(), f"Missing hook file: {HOOK_PATH}"
    env_vars.update(_ENV_VAR_RE.findall(HOOK_PATH.read_text(encoding="utf-8")))
    assert env_vars, "Expected REVIEW_RULES_* env vars in src/ and capture-prompt.py"

    missing = sorted(var for var in env_vars if f"`{var}`" not in readme)
    assert not missing, f"Env vars missing from {README_PATH}: {missing}"


def test_readme_covers_all_rules_slash_commands() -> None:
    readme = _readme_text()
    command_files = sorted(COMMANDS_DIR.glob("rules-*.md"))
    assert command_files, f"Expected rules-*.md commands in {COMMANDS_DIR}"

    missing: list[str] = []
    for path in command_files:
        cmd_name = path.stem
        if f"/code-quality:{cmd_name}" not in readme and f"/{cmd_name}" not in readme:
            missing.append(cmd_name)
    assert not missing, f"Slash commands missing from {README_PATH}: {missing}"


def test_readme_covers_all_config_defaults() -> None:
    readme = _readme_text()
    keys = list(paths.CONFIG_DEFAULTS.keys())
    assert keys, "Expected keys in paths.CONFIG_DEFAULTS"

    missing = [key for key in keys if f"`{key}`" not in readme]
    assert not missing, f"Config keys missing from {README_PATH}: {missing}"


def test_readme_counts_match_disk_and_no_personal_backup_paths() -> None:
    readme = _readme_text()
    agent_count = sum(1 for p in AGENTS_DIR.iterdir() if p.is_file())
    skill_count = sum(1 for p in SKILLS_DIR.iterdir() if p.is_dir())
    command_count = sum(1 for p in COMMANDS_DIR.iterdir() if p.is_file())

    assert f"## Agents ({agent_count})" in readme
    assert f"## Skills ({skill_count})" in readme
    assert f"## Commands ({command_count})" in readme
    assert "/Volumes/" not in readme
    assert "SynologyDrive" not in readme
