"""Version-resilient ~/.local/bin launcher installer for safe-scratch and safe-clean."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from pathlib import Path

PLUGIN_KEY = "safe-clean@personal-claude-marketplace"
LAUNCHERS: tuple[tuple[str, str], ...] = (
    ("safe-scratch", "safe_scratch.py"),
    ("safe-clean", "safe_clean.py"),
)


class LauncherError(RuntimeError):
    """Raised when launcher installation or plugin root resolution fails."""


def default_bin_dir() -> Path:
    return Path.home() / ".local" / "bin"


def default_installed_plugins_path() -> Path:
    return Path.home() / ".claude" / "plugins" / "installed_plugins.json"


def resolve_plugin_root(
    script_name: str,
    *,
    installed_plugins_path: Path | None = None,
) -> Path | None:
    """Resolve the current `installPath` for safe-clean from installed_plugins.json."""
    plugins_file = (
        default_installed_plugins_path()
        if installed_plugins_path is None
        else Path(installed_plugins_path)
    )
    try:
        data = json.loads(plugins_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return None
    entries = plugins.get(PLUGIN_KEY)
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        return None
    install_path = entries[0].get("installPath")
    if not isinstance(install_path, str) or not install_path.strip():
        return None
    candidate = Path(os.path.abspath(install_path.strip()))
    if (candidate / "scripts" / script_name).is_file():
        return candidate
    return None


def _render_launcher(script_name: str, installed_plugins_path: Path | None = None) -> str:
    if installed_plugins_path is None:
        plugins_expr = (
            'os.path.join(os.path.expanduser("~"), ".claude", "plugins", "installed_plugins.json")'
        )
    else:
        plugins_expr = repr(os.path.abspath(os.fspath(installed_plugins_path)))

    return f"""#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///

from __future__ import annotations

import json
import os
import runpy
import sys

PLUGIN_KEY = {PLUGIN_KEY!r}
SCRIPT_NAME = {script_name!r}
INSTALL_HINT = (
    "safe-clean plugin is not installed; "
    "run: claude plugin install safe-clean@personal-claude-marketplace"
)


def _resolve_plugin_root() -> str | None:
    installed_path = {plugins_expr}
    try:
        with open(installed_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            return None
        entries = plugins.get(PLUGIN_KEY, [])
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            install_path = entries[0].get("installPath")
            if isinstance(install_path, str) and install_path.strip():
                candidate = os.path.abspath(install_path.strip())
                if os.path.isfile(os.path.join(candidate, "scripts", SCRIPT_NAME)):
                    return candidate
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
        pass
    return None


def main() -> int:
    root = _resolve_plugin_root()
    if root is None:
        print(INSTALL_HINT, file=sys.stderr)
        return 1

    scripts_dir = os.path.join(root, "scripts")
    entrypoint = os.path.join(scripts_dir, SCRIPT_NAME)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    sys.argv = [entrypoint, *sys.argv[1:]]
    runpy.run_path(entrypoint, run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _atomic_write_executable(bin_fd: int, name: str, payload: bytes) -> None:
    tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(
        tmp_name,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
        0o700,
        dir_fd=bin_fd,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fchmod(fh.fileno(), 0o700)
            os.fsync(fh.fileno())
        os.rename(tmp_name, name, src_dir_fd=bin_fd, dst_dir_fd=bin_fd)
    except Exception:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=bin_fd)
        raise


def install_launchers(
    *,
    bin_dir: Path | None = None,
    installed_plugins_path: Path | None = None,
) -> list[Path]:
    """Write executable dynamic launchers for `safe-scratch` and `safe-clean`."""
    target_bin = default_bin_dir() if bin_dir is None else Path(os.path.abspath(os.fspath(bin_dir)))
    if target_bin.is_symlink():
        raise LauncherError(f"Refusing to install launchers into symlink directory: {target_bin}")
    if not target_bin.exists():
        target_bin.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(os.fspath(target_bin), 0o755)

    try:
        bin_fd = os.open(os.fspath(target_bin), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise LauncherError(
            f"Target bin path is not a safe directory: {target_bin}: {exc}"
        ) from exc

    installed: list[Path] = []
    try:
        for launcher_name, script_name in LAUNCHERS:
            launcher_path = target_bin / launcher_name
            try:
                existing_st = os.lstat(launcher_name, dir_fd=bin_fd)
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None and stat.S_ISLNK(existing_st.st_mode):
                raise LauncherError(f"Refusing to overwrite symlink launcher: {launcher_path}")
            content = _render_launcher(
                script_name, installed_plugins_path=installed_plugins_path
            ).encode("utf-8")
            _atomic_write_executable(bin_fd, launcher_name, content)
            installed.append(launcher_path)
    finally:
        os.close(bin_fd)
    return installed
