"""Shared standard-library internals for the safe-clean plugin."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

DB_USER_VERSION = 1
POLICY_SCHEMA_VERSION = 1


def make_reject_non_finite_json(
    error_cls: type[Exception],
    *,
    context: str = "",
) -> Callable[[str], NoReturn]:
    """Return a `json.loads(..., parse_constant=...)` callback rejecting NaN/Infinity."""
    suffix = f" in {context}" if context else ""

    def _reject(token: str) -> NoReturn:
        raise error_cls(f"Non-finite JSON constant {token!r} is not allowed{suffix}")

    return _reject


def require_human_tty(
    human: bool,
    stdin_isatty: Callable[[], bool],
    action: str,
    *,
    error_cls: type[Exception],
) -> None:
    """Require both `--human` and an interactive TTY before destructive/policy actions."""
    if not human:
        raise error_cls(f"{action} requires --human in an interactive TTY")
    if not stdin_isatty():
        raise error_cls(f"{action} requires an interactive TTY (stdin is not a TTY)")


def verify_private_fd(
    fd: int,
    path: Path,
    *,
    is_dir: bool,
    label: str,
    error_cls: type[Exception],
) -> os.stat_result:
    """Verify an already-open fd is the expected type, owner-owned, and 0700/0600."""
    st = os.fstat(fd)
    expected_mode = "0o700" if is_dir else "0o600"
    if is_dir and not stat.S_ISDIR(st.st_mode):
        raise error_cls(f"{label} is not a directory: {path}")
    if not is_dir and not stat.S_ISREG(st.st_mode):
        raise error_cls(f"{label} is not a regular file: {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise error_cls(f"{label} not owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise error_cls(
            f"{label} {path} has overly permissive mode "
            f"{oct(stat.S_IMODE(st.st_mode))}; expected {expected_mode}"
        )
    return st


def verify_private_path(
    path: Path,
    *,
    is_dir: bool,
    label: str,
    error_cls: type[Exception],
) -> os.stat_result:
    """Verify a path via O_NOFOLLOW open + fstat (no symlink following)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if is_dir else 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        try:
            st = os.lstat(path)
        except OSError:
            raise error_cls(f"{label} missing or inaccessible: {path}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise error_cls(f"Refusing symlink {label.lower()}: {path}") from exc
        if is_dir and not stat.S_ISDIR(st.st_mode):
            raise error_cls(f"{label} is not a directory: {path}") from exc
        if not is_dir and not stat.S_ISREG(st.st_mode):
            raise error_cls(f"{label} is not a regular file: {path}") from exc
        raise error_cls(f"{label} not accessible: {path}: {exc}") from exc

    try:
        return verify_private_fd(fd, path, is_dir=is_dir, label=label, error_cls=error_cls)
    finally:
        os.close(fd)


def ensure_private_dir_nofollow(
    path: Path,
    *,
    label: str,
    error_cls: type[Exception],
    mode: int = 0o700,
) -> None:
    """Create or verify a private directory without following symlinks on the leaf."""
    if path.exists() or path.is_symlink():
        verify_private_path(path, is_dir=True, label=label, error_cls=error_cls)
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        os.mkdir(os.fspath(path), mode)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise error_cls(f"Failed to create {label.lower()} {path}: {exc}") from exc

    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise error_cls(f"Refusing symlink or invalid {label.lower()}: {path}: {exc}") from exc

    try:
        if created:
            st = os.fstat(fd)
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                raise error_cls(f"{label} not owned by current user: {path}")
            if stat.S_IMODE(st.st_mode) & 0o077:
                os.fchmod(fd, mode)
        verify_private_fd(fd, path, is_dir=True, label=label, error_cls=error_cls)
    finally:
        os.close(fd)


__all__ = [
    "DB_USER_VERSION",
    "POLICY_SCHEMA_VERSION",
    "ensure_private_dir_nofollow",
    "make_reject_non_finite_json",
    "require_human_tty",
    "verify_private_fd",
    "verify_private_path",
]
