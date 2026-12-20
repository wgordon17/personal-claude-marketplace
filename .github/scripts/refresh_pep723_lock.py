#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# ///
"""Refresh a PEP 723 script's uv exclude-newer timestamp and regenerate its .lock file."""

from __future__ import annotations

import argparse
import datetime
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

SUPPLY_CHAIN_MARKER = ".khepri-supply-chain-blocked"

_PEP723_BLOCK_RE = re.compile(
    r"(?m)^# /// script\r?\n(.*?)(?=^# ///(?:\r?\n|\Z))",
    re.DOTALL,
)
_EXCLUDE_NEWER_RE = re.compile(r'(?m)^(#\s*exclude-newer\s*=\s*")([^"]+)(")')


def validate_script_path(repo_root: Path, raw_script_path: str) -> Path:
    """Validate that raw_script_path is a safe, non-symlinked file path inside repo_root."""
    if not raw_script_path or "\x00" in raw_script_path:
        raise ValueError(f"Invalid script path: {raw_script_path!r}")

    rel_path = Path(raw_script_path)
    if rel_path.is_absolute() or rel_path.drive or rel_path.root:
        raise ValueError(f"Refusing absolute script path: {raw_script_path!r}")

    if ".." in rel_path.parts:
        raise ValueError(f"Refusing path traversal in script path: {raw_script_path!r}")

    if not rel_path.parts:
        raise ValueError(f"Invalid script path: {raw_script_path!r}")

    resolved_root = repo_root.resolve()
    current = resolved_root
    for part in rel_path.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing symlink component in script path: {current}")

    try:
        resolved_target = current.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Script path does not exist: {raw_script_path!r}") from exc

    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(
            f"Script path escapes repo_root ({resolved_root}): "
            f"{raw_script_path!r} -> {resolved_target}"
        )

    if not resolved_target.is_file():
        raise ValueError(f"Script path is not a regular file: {raw_script_path!r}")

    return resolved_target


def update_exclude_newer(content: str, timestamp: str) -> str:
    """Replace the first exclude-newer value inside the PEP 723 script block.

    Fails closed with ValueError if the PEP 723 block or exclude-newer marker is missing.
    """
    block_match = _PEP723_BLOCK_RE.search(content)
    if block_match is None:
        raise ValueError("Missing PEP 723 '# /// script' metadata block")

    block_body = block_match.group(1)
    updated_body, count = _EXCLUDE_NEWER_RE.subn(
        lambda m: f"{m.group(1)}{timestamp}{m.group(3)}",
        block_body,
        count=1,
    )
    if count != 1:
        raise ValueError("Missing 'exclude-newer' marker in PEP 723 metadata block")

    start, end = block_match.span(1)
    return content[:start] + updated_body + content[end:]


def _atomic_write_text(target_path: Path, content: str, *, mode: int) -> None:
    """Atomically write UTF-8 text to target_path preserving file mode."""
    fd, tmp_name = tempfile.mkstemp(
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.chmod(tmp_path, stat.S_IMODE(mode))
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def refresh_pep723_lock(
    raw_script_path: str,
    *,
    repo_root: Path | None = None,
    now: datetime.datetime | None = None,
) -> bool:
    """Update exclude-newer and run `uv lock --script` on raw_script_path.

    Returns True if refreshed, or False if skipped due to `.khepri-supply-chain-blocked`.
    """
    resolved_root = (repo_root if repo_root is not None else Path.cwd()).resolve()
    target_path = validate_script_path(resolved_root, raw_script_path)

    marker_path = resolved_root / SUPPLY_CHAIN_MARKER
    if marker_path.exists() or marker_path.is_symlink():
        print(
            f"[SUPPLY_CHAIN_BLOCK] Skipping PEP 723 lock refresh: {SUPPLY_CHAIN_MARKER} present",
            file=sys.stderr,
        )
        return False

    utc_now = (
        now.astimezone(datetime.UTC) if now is not None else datetime.datetime.now(datetime.UTC)
    )
    timestamp = utc_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    original_mode = target_path.stat().st_mode
    with target_path.open("r", encoding="utf-8", newline="") as handle:
        original_content = handle.read()

    updated_content = update_exclude_newer(original_content, timestamp)
    _atomic_write_text(target_path, updated_content, mode=original_mode)

    try:
        subprocess.run(
            ["uv", "lock", "--script", str(target_path)],
            cwd=resolved_root,
            shell=False,
            check=True,
        )
    except Exception:
        try:
            _atomic_write_text(target_path, original_content, mode=original_mode)
        except OSError as rollback_exc:
            print(
                f"Warning: failed to restore {target_path} after lock error: {rollback_exc}",
                file=sys.stderr,
            )
        raise

    return True


def main(argv: list[str] | None = None, *, repo_root: Path | None = None) -> int:
    """CLI entry point accepting a single relative PEP 723 script path."""
    parser = argparse.ArgumentParser(
        description="Update exclude-newer in a PEP 723 script and refresh its uv lockfile."
    )
    parser.add_argument(
        "script_path",
        help="Repository-relative path to the PEP 723 Python script.",
    )
    args = parser.parse_args(argv)

    try:
        refresh_pep723_lock(args.script_path, repo_root=repo_root)
    except subprocess.CalledProcessError as exc:
        print(
            f"Error: uv lock --script failed with exit code {exc.returncode}",
            file=sys.stderr,
        )
        return exc.returncode or 1
    except (ValueError, FileNotFoundError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
