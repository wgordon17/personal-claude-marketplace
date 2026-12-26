"""The LSP plugins must never run a language server supplied by the open project."""

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ("pyright-uvx", "vtsls-npx", "vscode-html-css-npx")
LAUNCHER = REPO_ROOT / PLUGINS[0] / "launch.sh"


def install(directory: Path, label: str, name: str = "fake-server") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / name
    binary.write_text(f'#!/bin/sh\necho "{label} $*"\n')
    binary.chmod(0o755)
    return directory


def launch(path: str, *, cwd: Path, home: Path, project: Path | None = None):
    env = {"PATH": path, "HOME": str(home)}
    if project is not None:
        env["CLAUDE_PROJECT_DIR"] = str(project)
    return subprocess.run(
        ["/bin/sh", str(LAUNCHER), "fake-server", "--stdio"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    project = home / "code" / "repo"
    project.mkdir(parents=True)
    return home, project, install(home / ".local" / "bin", "installed")


@pytest.mark.parametrize("local", ["node_modules/.bin", ".venv/bin", "tools"])
def test_project_binary_is_skipped(layout, local):
    home, project, installed = layout
    install(project / local, "project")
    result = launch(f"{project / local}:{installed}", cwd=project, home=home)
    assert result.stdout == "installed --stdio\n"


@pytest.mark.parametrize("entry", ["", ".", "tools"])
def test_empty_and_relative_entries_are_skipped(layout, entry):
    home, project, installed = layout
    install(project, "project")
    install(project / "tools", "project")
    result = launch(f"{entry}:{installed}", cwd=project, home=home)
    assert result.stdout == "installed --stdio\n"


def test_parent_node_modules_is_skipped(layout):
    home, project, installed = layout
    package = project / "packages" / "app"
    package.mkdir(parents=True)
    parent = install(project / "node_modules" / ".bin", "project")
    result = launch(f"{parent}:{installed}", cwd=package, home=home)
    assert result.stdout == "installed --stdio\n"


def test_project_dir_applies_when_cwd_is_elsewhere(layout, tmp_path):
    home, project, installed = layout
    tools = install(project / "tools", "project")
    result = launch(f"{tools}:{installed}", cwd=tmp_path, home=home, project=project)
    assert result.stdout == "installed --stdio\n"


def test_symlinked_entry_into_project_is_skipped(layout, tmp_path):
    home, project, installed = layout
    link = tmp_path / "link"
    link.symlink_to(install(project / "tools", "project"))
    result = launch(f"{link}:{installed}", cwd=project, home=home)
    assert result.stdout == "installed --stdio\n"


def test_home_as_project_keeps_user_installs(layout):
    home, _, installed = layout
    result = launch(str(installed), cwd=home, home=home, project=home)
    assert result.stdout == "installed --stdio\n"


def test_server_inherits_the_filtered_path(layout):
    home, project, installed = layout
    local = install(project / "node_modules" / ".bin", "project", name="node")
    (installed / "fake-server").write_text("#!/bin/sh\necho $PATH\n")
    result = launch(f"{local}:{installed}", cwd=project, home=home)
    assert result.stdout == f"{installed}\n"


def test_missing_server_fails_with_a_message(layout):
    home, project, _ = layout
    local = install(project / "node_modules" / ".bin", "project")
    result = launch(f"{local}:/usr/bin:/bin", cwd=project, home=home)
    assert result.returncode == 127
    assert "fake-server is not installed" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("plugin", PLUGINS)
def test_plugin_uses_the_shared_launcher(plugin):
    assert (REPO_ROOT / plugin / "launch.sh").read_bytes() == LAUNCHER.read_bytes()
    for server in json.loads((REPO_ROOT / plugin / ".lsp.json").read_text()).values():
        assert server["command"] == "/bin/sh"
        assert server["args"][0] == "${CLAUDE_PLUGIN_ROOT}/launch.sh"
