#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Policy initializer and launcher installer CLI (`safe-clean`)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from safe_clean_lib.launcher import LauncherError, install_launchers  # noqa: E402
from safe_clean_lib.policy import PolicyError, init_policy  # noqa: E402

IsattyFn = Callable[[], bool]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="safe-clean",
        description="Safe policy and launcher management CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser(
        "init-policy",
        help="Create starter ~/.config/safe-clean/policy.json (mode 0600, requires --human + TTY)",
    )
    p_init.add_argument("--human", action="store_true", default=False)
    p_init.add_argument("--overwrite", action="store_true", default=False)

    sub.add_parser(
        "install-launchers",
        help="Install dynamic ~/.local/bin/safe-scratch and ~/.local/bin/safe-clean launchers",
    )

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    config_dir: Path | None = None,
    bin_dir: Path | None = None,
    installed_plugins_path: Path | None = None,
    stdin_isatty: IsattyFn | None = None,
) -> int:
    """Entrypoint for safe-clean. Never honors SAFE_CLEAN_CONFIG_DIR env vars."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    isatty_check = sys.stdin.isatty if stdin_isatty is None else stdin_isatty

    try:
        if args.command == "init-policy":
            if not args.human:
                raise PolicyError("safe-clean init-policy requires --human in an interactive TTY")
            if not isatty_check():
                raise PolicyError("safe-clean init-policy requires an interactive TTY")
            policy_path = init_policy(config_dir=config_dir, overwrite=args.overwrite)
            print(f"initialized policy: {policy_path}")
            return 0

        if args.command == "install-launchers":
            paths = install_launchers(
                bin_dir=bin_dir,
                installed_plugins_path=installed_plugins_path,
            )
            for path in paths:
                print(f"installed launcher: {path}")
            return 0
    except (PolicyError, LauncherError, OSError) as exc:
        print(f"safe-clean error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
