"""The LSP plugins must never run a language server supplied by the open project."""

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGINS = (
    "pyright-uvx",
    "vtsls-npx",
    "vscode-html-css-npx",
    "gopls-go",
    "rust-analyzer-rustup",
)
LAUNCHER = REPO_ROOT / PLUGINS[0] / "launch.sh"


def install(directory: Path, label: str, name: str = "fake-server") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / name
    binary.write_text(f'#!/bin/sh\necho "{label} $*"\n')
    binary.chmod(0o755)
    return directory


def launch(path: str, *, cwd: Path, home: Path, project: Path | None = None, extra_env=None):
    env = {"PATH": path, "HOME": str(home), **(extra_env or {})}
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


def run_plugin(plugin: str, language: str, *, cwd: Path, env: dict[str, str]):
    """Run the command the plugin configures in .lsp.json."""
    root = REPO_ROOT / plugin
    server = json.loads((root / ".lsp.json").read_text())[language]
    return subprocess.run(
        [
            part.replace("${CLAUDE_PLUGIN_ROOT}", str(root))
            for part in (server["command"], *server["args"])
        ],
        cwd=cwd,
        env={**env, **server.get("env", {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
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


@pytest.mark.parametrize("supplied", ["gopls", "go"])
def test_gopls_plugin_ignores_project_binaries(layout, supplied):
    """Run the configured command: gopls and the go it calls must both be the installed ones."""
    home, project, installed = layout
    install(installed, "installed", name="go")
    gopls = installed / "gopls"
    gopls.write_text('#!/bin/sh\necho "installed gopls"\ngo env\n')
    gopls.chmod(0o755)
    tools = install(project / "tools", "project", name=supplied)

    env = {"PATH": f"{tools}:{installed}", "HOME": str(home)}
    result = run_plugin("gopls-go", "go", cwd=project, env=env)
    assert result.stdout == "installed gopls\ninstalled env\n"


@pytest.mark.parametrize("go_location", [None, "project", "installed"])
def test_lsp_status_checks_go_as_well_as_gopls(layout, go_location):
    """No go means no Go support; otherwise show its path, so a project copy can be ruled out."""
    home, project, installed = layout
    install(installed, "installed", name="gopls")
    tools = project / "tools"
    tools.mkdir()
    if go_location:
        install({"project": tools, "installed": installed}[go_location], "go", name="go")

    status = (REPO_ROOT / "code-quality" / "commands" / "lsp-status.md").read_text()
    section = status.split('echo "=== Go LSP (gopls) ==="\n')[1].split('\necho ""\n')[0]
    result = subprocess.run(
        ["/bin/bash", "-c", section],
        cwd=project,
        env={"PATH": f"{tools}:{installed}", "HOME": str(home)},
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    if go_location is None:
        assert "✗ go NOT installed" in result.stdout
        assert "✓" not in result.stdout
    else:
        go = {"project": tools, "installed": installed}[go_location] / "go"
        assert f"✓ gopls available: {installed / 'gopls'} (go: {go})" in result.stdout


# Looks tools up as rust-analyzer does. cargo: $CARGO_HOME/bin, then $CARGO, then PATH.
# rustc, which it runs first to find the sysroot: $RUSTC, then PATH, then $CARGO_HOME/bin.
FAKE_RUST_ANALYZER = """#!/bin/sh
echo "installed rust-analyzer"
# As there, an empty CARGO_HOME gives the relative path "bin".
bin=${CARGO_HOME-$HOME/.cargo}
bin=${bin:+$bin/}bin
if [ -x "$bin/cargo" ]; then "$bin/cargo" metadata; else "${CARGO-cargo}" metadata; fi
"${RUSTC-$(command -v rustc || echo "$bin/rustc")}" --print
"""
INSTALLED_RUST = "installed rust-analyzer\ninstalled metadata\ninstalled --print\n"


@pytest.fixture
def rust(layout) -> tuple[Path, Path, Path]:
    _, _, installed = layout
    install(installed, "installed", name="cargo")
    install(installed, "installed", name="rustc")
    (installed / "rust-analyzer").write_text(FAKE_RUST_ANALYZER)
    (installed / "rust-analyzer").chmod(0o755)
    return layout


@pytest.mark.parametrize("supplied", ["rust-analyzer", "cargo", "rustc"])
def test_rust_plugin_ignores_project_binaries(rust, supplied):
    home, project, installed = rust
    tools = install(project / "tools", "project", name=supplied)
    env = {"PATH": f"{tools}:{installed}", "HOME": str(home)}
    result = run_plugin("rust-analyzer-rustup", "rust", cwd=project, env=env)
    assert result.stdout == INSTALLED_RUST


@pytest.mark.parametrize(
    ("variable", "value", "supplied"),
    [
        ("CARGO", "{project}/bin/cargo", "cargo"),
        ("RUSTC", "bin/rustc", "rustc"),
        ("CARGO_HOME", "{project}", "cargo"),
        ("CARGO_HOME", "{project}", "rustc"),
        ("CARGO_HOME", "", "cargo"),
        ("CARGO_HOME", "", "rustc"),
    ],
)
def test_rust_plugin_ignores_project_binaries_named_by_environment(rust, variable, value, supplied):
    home, project, installed = rust
    install(project / "bin", "project", name=supplied)
    if variable == "CARGO_HOME":
        # rustc is only looked up in Cargo's home when PATH has none.
        (installed / supplied).unlink()
        install(home / ".cargo" / "bin", "installed", name=supplied)
    env = {"PATH": str(installed), "HOME": str(home), variable: value.format(project=project)}
    result = run_plugin("rust-analyzer-rustup", "rust", cwd=project, env=env)
    assert result.stdout == INSTALLED_RUST


RUST_PROGRAMS = (
    "CARGO",
    "RUSTC",
    "RUSTUP",
    "RUSTFMT",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "CARGO_BUILD_RUSTC",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
)
RUST_DIRECTORIES = ("CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN")


def passed_on(layout, variable: str, value: str) -> str:
    """Return the variable as the server sees it, or "unset"."""
    home, project, installed = layout
    (installed / "fake-server").write_text(f'#!/bin/sh\necho "${{{variable}-unset}}"\n')
    env = {variable: value}
    result = launch(f"{installed}:/usr/bin:/bin", cwd=project, home=home, extra_env=env)
    return result.stdout.removesuffix("\n")


@pytest.mark.parametrize("variable", RUST_PROGRAMS + RUST_DIRECTORIES)
def test_rust_variable_pointing_into_the_project_is_dropped(layout, variable):
    _, project, _ = layout
    target = install(project / "tools", "project")
    if variable in RUST_PROGRAMS:
        target = target / "fake-server"
    assert passed_on(layout, variable, str(target)) == "unset"
    assert passed_on(layout, variable, str(target.relative_to(project)) + "/") == "unset"


@pytest.mark.parametrize("variable", ["CARGO_HOME", "RUSTUP_HOME"])
@pytest.mark.parametrize("value", ["missing", "{project}/missing"])
def test_rust_home_not_yet_created_in_the_project_is_dropped(layout, variable, value):
    _, project, _ = layout
    assert passed_on(layout, variable, value.format(project=project)) == "unset"


@pytest.mark.parametrize("variable", ["CARGO_HOME", "RUSTUP_HOME"])
@pytest.mark.parametrize("value", ["new", "new/", "new/cache", "new/deeper/cache"])
def test_rust_home_not_yet_created_outside_the_project_is_kept(layout, variable, value):
    home, _, _ = layout
    assert passed_on(layout, variable, f"{home}/{value}") == f"{home}/{value}"


@pytest.mark.parametrize(
    "value",
    [
        "{project}/new/cache",
        "{home}/new/../code/repo/cache",  # Creating "new" makes this a project folder.
        "{home}/link/new/cache",
        "{home}/dangling/new/cache",
        "{home}/other/.venv/new/cache",
        "{home}/other/node_modules/.bin/new/cache",
    ],
)
def test_rust_home_several_missing_levels_into_a_project_is_dropped(layout, value):
    home, project, _ = layout
    (home / "link").symlink_to(project)
    (home / "dangling").symlink_to(project / "missing")
    assert passed_on(layout, "CARGO_HOME", value.format(home=home, project=project)) == "unset"


@pytest.mark.parametrize("variable", ["CARGO_HOME", "RUSTUP_HOME"])
def test_rust_home_ending_in_an_equals_sign_is_checked(layout, variable):
    _, project, _ = layout
    (project / "cache=").mkdir()
    assert passed_on(layout, variable, str(project / "cache=")) == "unset"


@pytest.mark.parametrize("variable", RUST_PROGRAMS)
@pytest.mark.parametrize("exists", [True, False])
def test_rust_program_linked_into_the_project_is_dropped(layout, tmp_path, variable, exists):
    """Follow every link, including relative ones and ones whose target is not built yet."""
    _, project, _ = layout
    target = project / "tools" / "fake-server"
    if exists:
        install(target.parent, "project")
    (tmp_path / "second").symlink_to(target)
    (tmp_path / "first").symlink_to("second")
    assert passed_on(layout, variable, str(tmp_path / "first")) == "unset"


def test_rust_program_linked_outside_the_project_is_kept(layout, tmp_path):
    _, _, installed = layout
    link = tmp_path / "cargo"
    link.symlink_to(installed / "fake-server")
    assert passed_on(layout, "CARGO", str(link)) == str(link)


def test_rust_program_in_a_link_loop_is_dropped(layout, tmp_path):
    (tmp_path / "cargo").symlink_to("cargo")
    assert passed_on(layout, "CARGO", str(tmp_path / "cargo")) == "unset"


def test_rust_home_reaching_the_project_through_a_linked_parent_is_dropped(layout, tmp_path):
    """The system follows the link before "..", so this is the project's own folder."""
    _, project, _ = layout
    (project / "sub").mkdir()
    (project / "cache").mkdir()
    (tmp_path / "cache").mkdir()
    (tmp_path / "link").symlink_to(project / "sub")
    assert passed_on(layout, "CARGO_HOME", f"{tmp_path}/link/../cache") == "unset"


@pytest.mark.parametrize("variable", RUST_PROGRAMS + RUST_DIRECTORIES)
def test_relative_rust_variable_outside_the_project_is_made_absolute(layout, variable):
    """Cargo runs in other folders too, where a relative path could name a project file."""
    _, project, _ = layout
    install(project.parent / "sibling", "sibling")
    value = "../sibling/fake-server" if variable in RUST_PROGRAMS else "../sibling"
    assert passed_on(layout, variable, value) == f"{project.resolve()}/{value}"


@pytest.mark.parametrize("variable", RUST_PROGRAMS + RUST_DIRECTORIES)
def test_rust_variable_pointing_outside_the_project_is_kept(layout, variable):
    _, _, installed = layout
    target = installed / "fake-server" if variable in RUST_PROGRAMS else installed
    assert passed_on(layout, variable, str(target)) == str(target)


@pytest.mark.parametrize(
    ("variable", "value"),
    [("RUSTUP_TOOLCHAIN", "stable"), ("RUSTC_WRAPPER", "sccache"), ("RUSTC_WRAPPER", "")],
)
def test_rust_variable_without_a_path_is_kept(layout, variable, value):
    """A toolchain name isn't a path, and a bare command name uses the filtered PATH."""
    assert passed_on(layout, variable, value) == value


def rust_status(project: Path, env: dict[str, str]) -> str:
    """Run the Rust section of /lsp-status."""
    status = (REPO_ROOT / "code-quality" / "commands" / "lsp-status.md").read_text()
    section = status.split('echo "=== Rust LSP (rust-analyzer via rustup) ==="\n')[1]
    return subprocess.run(
        ["/bin/bash", "-c", section.split("\n```")[0]],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout


@pytest.mark.parametrize("missing", ["cargo", "rustc", "rust-analyzer", None])
def test_lsp_status_checks_cargo_and_rustc_as_well_as_rust_analyzer(rust, missing):
    """Show every path, so a project copy can be ruled out without running it."""
    home, project, installed = rust
    if missing:
        (installed / missing).unlink()
    output = rust_status(project, {"PATH": str(installed), "HOME": str(home)})
    if missing:
        assert "✗" in output
        assert "✓" not in output
    else:
        assert output == (
            f"✓ rust-analyzer available: {installed / 'rust-analyzer'} "
            f"(cargo: {installed / 'cargo'}, rustc: {installed / 'rustc'})\n"
        )


@pytest.mark.parametrize("cargo_home", [None, "", "custom"])
def test_lsp_status_finds_cargo_and_rustc_in_the_cargo_home(rust, cargo_home):
    """rust-analyzer looks there too, so they need not be in PATH."""
    home, project, installed = rust
    (installed / "cargo").unlink()
    (installed / "rustc").unlink()
    cargo_bin = home / (cargo_home or ".cargo") / "bin"
    install(cargo_bin, "installed", name="cargo")
    install(cargo_bin, "installed", name="rustc")
    env = {"PATH": str(installed), "HOME": str(home)}
    if cargo_home is not None:
        env["CARGO_HOME"] = cargo_home and str(home / cargo_home)
    assert run_plugin("rust-analyzer-rustup", "rust", cwd=project, env=env).stdout == INSTALLED_RUST
    assert rust_status(project, env) == (
        f"✓ rust-analyzer available: {installed / 'rust-analyzer'} "
        f"(cargo: {cargo_bin / 'cargo'}, rustc: {cargo_bin / 'rustc'})\n"
    )


@pytest.mark.parametrize("in_cargo_home", [False, True])
def test_lsp_status_finds_cargo_and_rustc_named_by_environment(rust, in_cargo_home):
    """Cargo's home comes before $CARGO, but after $RUSTC."""
    home, project, installed = rust
    custom = home / "toolchain"
    env = {"PATH": str(installed), "HOME": str(home)}
    for name in ("cargo", "rustc"):
        (installed / name).unlink()
        install(custom, "installed", name=name)
        env[name.upper()] = str(custom / name)
        if in_cargo_home:
            install(home / ".cargo" / "bin", "installed", name=name)
    cargo_bin = home / ".cargo" / "bin" if in_cargo_home else custom
    assert run_plugin("rust-analyzer-rustup", "rust", cwd=project, env=env).stdout == INSTALLED_RUST
    assert rust_status(project, env) == (
        f"✓ rust-analyzer available: {installed / 'rust-analyzer'} "
        f"(cargo: {cargo_bin / 'cargo'}, rustc: {custom / 'rustc'})\n"
    )


def test_lsp_status_prefers_the_cargo_home_for_cargo_and_path_for_rustc(rust):
    home, project, installed = rust
    cargo_bin = home / ".cargo" / "bin"
    install(cargo_bin, "installed", name="cargo")
    install(cargo_bin, "installed", name="rustc")
    output = rust_status(project, {"PATH": str(installed), "HOME": str(home)})
    assert f"(cargo: {cargo_bin / 'cargo'}, rustc: {installed / 'rustc'})" in output


@pytest.mark.parametrize(
    ("variable", "in_cargo_home"), [("CARGO", False), ("RUSTC", False), ("RUSTC", True)]
)
@pytest.mark.parametrize("value", ["", "/missing/tool"])
def test_lsp_status_reports_a_broken_override(rust, variable, in_cargo_home, value):
    """rust-analyzer does not fall back when the variable it uses is set but unusable."""
    home, project, installed = rust
    if in_cargo_home:
        install(home / ".cargo" / "bin", "installed", name="rustc")
    env = {"PATH": str(installed), "HOME": str(home), variable: value}
    output = rust_status(project, env)
    assert "✗" in output
    assert "✓" not in output
