from __future__ import annotations

import os
from pathlib import Path

_LAUNCHER_TEMPLATE = """# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///

from __future__ import annotations

import json
import os
import runpy
import sys

PLUGIN_KEY = "feature-delivery@personal-claude-marketplace"
INSTALL_HINT = (
    "feature-delivery plugin is not installed; "
    "run: claude plugin install feature-delivery@personal-claude-marketplace"
)


def _resolve_plugin_root() -> str | None:
    env_root = os.environ.get("FEATCTL_PLUGIN_ROOT", "").strip()
    if env_root:
        candidate = os.path.abspath(env_root)
        if os.path.isfile(os.path.join(candidate, "scripts", "featctl.py")):
            return candidate
        return None

    installed_path = os.path.join(
        os.path.expanduser("~"), ".claude", "plugins", "installed_plugins.json"
    )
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
                if os.path.isfile(os.path.join(candidate, "scripts", "featctl.py")):
                    return candidate
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return None


def main() -> int:
    root = _resolve_plugin_root()
    if root is None:
        print(INSTALL_HINT, file=sys.stderr)
        return 1

    scripts_dir = os.path.join(root, "scripts")
    entrypoint = os.path.join(scripts_dir, "featctl.py")
    feature_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    sys.argv = [entrypoint, "--feature-dir", feature_dir, *sys.argv[1:]]
    runpy.run_path(entrypoint, run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def write(feature_dir: str | Path) -> Path:
    bin_dir = Path(os.path.abspath(os.fspath(feature_dir))) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bin_dir, 0o700)
    launcher_path = bin_dir / "featctl.py"
    launcher_path.write_text(_LAUNCHER_TEMPLATE, encoding="utf-8")
    os.chmod(launcher_path, 0o700)
    return launcher_path
