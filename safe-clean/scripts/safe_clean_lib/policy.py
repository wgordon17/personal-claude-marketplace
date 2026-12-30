"""User-local policy loader and initializer (~/.config/safe-clean/policy.json)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from safe_clean_lib import (
    POLICY_SCHEMA_VERSION,
    ensure_private_dir_nofollow,
    make_reject_non_finite_json,
    verify_private_fd,
)

POLICY_FILENAME = "policy.json"

DEFAULT_PROTECTED_DOCKER_LABELS: tuple[str, ...] = ("keep=true",)

DEFAULT_PROTECTED_CACHE_NAMES: tuple[str, ...] = (
    "uv",
    "pycache",
    "go",
    "go-build",
    "prek",
    "pip",
    "huggingface",
    "ms-playwright",
    "node",
    "npm",
    "pnpm",
    "yarn",
    "cargo",
    "gh",
    "ghostty",
    "gogcli",
    "golangci-lint",
    "helm",
    "mise",
    "nix",
    "pytest",
    "ruff",
    "t3code",
    "typescript",
    "zig",
)

DEFAULT_DISPOSABLE_IGNORED_GLOBS: tuple[str, ...] = (
    ".cache/",
    ".pytest_cache/",
    "__pycache__/",
    ".ruff_cache/",
    ".mypy_cache/",
    "node_modules/",
    ".venv/",
    "dist/",
    "build/",
    "target/",
    ".DS_Store",
    ".SynologyWorkingDirectory/",
)

DEFAULT_PROTECTED_BRANCH_PATTERNS: tuple[str, ...] = (
    "main",
    "master",
    "develop",
    "release/*",
)

DEFAULT_SYNOLOGY_SYNC_ROOTS: tuple[str, ...] = ("~/SynologyDrive",)


class PolicyError(RuntimeError):
    """Raised when policy.json is missing, malformed, insecure, or unsupported."""


@dataclass(frozen=True)
class Policy:
    schema_version: int
    protected_docker_prefixes: tuple[str, ...]
    protected_docker_labels: tuple[str, ...]
    protected_cache_names: tuple[str, ...]
    disposable_ignored_globs: tuple[str, ...]
    protected_branch_patterns: tuple[str, ...]
    worktree_idle_hours: int
    branch_idle_hours: int
    cache_idle_hours: int
    docker_until_hours: int
    backup_ref_ttl_days: int
    max_items_per_run: int
    max_gb_per_run: float
    synology_sync_roots: tuple[str, ...]


def default_config_dir() -> Path:
    """Return the fixed user-local config directory (never reads env vars)."""
    return Path.home() / ".config" / "safe-clean"


def default_policy_dict() -> dict[str, Any]:
    return {
        "schema_version": POLICY_SCHEMA_VERSION,
        "protected_docker_prefixes": [],
        "protected_docker_labels": list(DEFAULT_PROTECTED_DOCKER_LABELS),
        "protected_cache_names": list(DEFAULT_PROTECTED_CACHE_NAMES),
        "disposable_ignored_globs": list(DEFAULT_DISPOSABLE_IGNORED_GLOBS),
        "protected_branch_patterns": list(DEFAULT_PROTECTED_BRANCH_PATTERNS),
        "worktree_idle_hours": 48,
        "branch_idle_hours": 48,
        "cache_idle_hours": 48,
        "docker_until_hours": 168,
        "backup_ref_ttl_days": 14,
        "max_items_per_run": 20,
        "max_gb_per_run": 30.0,
        "synology_sync_roots": list(DEFAULT_SYNOLOGY_SYNC_ROOTS),
    }


_reject_non_finite_json = make_reject_non_finite_json(PolicyError, context="policy.json")


def _check_str_list(data: dict[str, Any], key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in data:
        return default
    raw = data[key]
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise PolicyError(f"Policy field {key!r} must be a list of non-empty strings")
    return tuple(raw)


def _check_positive_int(data: dict[str, Any], key: str, default: int) -> int:
    if key not in data:
        return default
    raw = data[key]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise PolicyError(f"Policy field {key!r} must be a positive integer")
    return raw


def _check_positive_float(data: dict[str, Any], key: str, default: float) -> float:
    if key not in data:
        return default
    raw = data[key]
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw <= 0
    ):
        raise PolicyError(f"Policy field {key!r} must be a positive finite number")
    return float(raw)


def _open_verified_config_dir(config_dir: Path) -> int:
    try:
        dir_fd = os.open(os.fspath(config_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        try:
            st = os.lstat(config_dir)
        except OSError:
            if isinstance(exc, FileNotFoundError):
                raise PolicyError(
                    f"Policy directory not initialized: {config_dir} "
                    f"(run `safe-clean init-policy --human` to create it)"
                ) from exc
            raise PolicyError(f"Policy directory not accessible: {config_dir}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise PolicyError(f"Refusing symlink policy directory: {config_dir}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise PolicyError(f"Policy config path is not a directory: {config_dir}") from exc
        raise PolicyError(f"Policy directory not accessible: {config_dir}: {exc}") from exc

    try:
        verify_private_fd(
            dir_fd, config_dir, is_dir=True, label="Policy directory", error_cls=PolicyError
        )
    except Exception:
        os.close(dir_fd)
        raise
    return dir_fd


def load_policy(
    config_dir: Path | None = None,
    *,
    require_docker_prefixes: bool = False,
) -> Policy:
    """Load and validate ~/.config/safe-clean/policy.json (fail-closed, dir_fd-pinned)."""
    resolved_dir = default_config_dir() if config_dir is None else Path(config_dir)
    policy_path = resolved_dir / POLICY_FILENAME

    dir_fd = _open_verified_config_dir(resolved_dir)
    try:
        try:
            file_fd = os.open(POLICY_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            try:
                st = os.lstat(POLICY_FILENAME, dir_fd=dir_fd)
            except OSError:
                if isinstance(exc, FileNotFoundError):
                    raise PolicyError(
                        f"Policy file not initialized: {policy_path} "
                        f"(run `safe-clean init-policy --human` to create it)"
                    ) from exc
                raise PolicyError(
                    f"Policy file missing or inaccessible: {policy_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                raise PolicyError(f"Refusing symlink policy file: {policy_path}") from exc
            raise PolicyError(f"Policy file missing or inaccessible: {policy_path}: {exc}") from exc

        try:
            verify_private_fd(
                file_fd, policy_path, is_dir=False, label="Policy file", error_cls=PolicyError
            )
            with os.fdopen(file_fd, "r", encoding="utf-8") as fh:
                file_fd = -1
                raw_text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise PolicyError(f"Failed to read policy file {policy_path}: {exc}") from exc
        finally:
            if file_fd >= 0:
                os.close(file_fd)
    finally:
        os.close(dir_fd)

    try:
        data = json.loads(raw_text, parse_constant=_reject_non_finite_json)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"Failed to parse policy file {policy_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise PolicyError(f"Policy file {policy_path} must contain a JSON object")

    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != POLICY_SCHEMA_VERSION:
        raise PolicyError(
            f"Unsupported policy schema_version={schema_version!r}; "
            f"expected {POLICY_SCHEMA_VERSION}"
        )

    docker_prefixes = _check_str_list(data, "protected_docker_prefixes", ())
    if require_docker_prefixes and not docker_prefixes:
        raise PolicyError(
            "protected_docker_prefixes must be non-empty in policy.json before Docker deletion"
        )

    return Policy(
        schema_version=POLICY_SCHEMA_VERSION,
        protected_docker_prefixes=docker_prefixes,
        protected_docker_labels=_check_str_list(
            data, "protected_docker_labels", DEFAULT_PROTECTED_DOCKER_LABELS
        ),
        protected_cache_names=_check_str_list(
            data, "protected_cache_names", DEFAULT_PROTECTED_CACHE_NAMES
        ),
        disposable_ignored_globs=_check_str_list(
            data, "disposable_ignored_globs", DEFAULT_DISPOSABLE_IGNORED_GLOBS
        ),
        protected_branch_patterns=_check_str_list(
            data, "protected_branch_patterns", DEFAULT_PROTECTED_BRANCH_PATTERNS
        ),
        worktree_idle_hours=_check_positive_int(data, "worktree_idle_hours", 48),
        branch_idle_hours=_check_positive_int(data, "branch_idle_hours", 48),
        cache_idle_hours=_check_positive_int(data, "cache_idle_hours", 48),
        docker_until_hours=_check_positive_int(data, "docker_until_hours", 168),
        backup_ref_ttl_days=_check_positive_int(data, "backup_ref_ttl_days", 14),
        max_items_per_run=_check_positive_int(data, "max_items_per_run", 20),
        max_gb_per_run=_check_positive_float(data, "max_gb_per_run", 30.0),
        synology_sync_roots=_check_str_list(
            data, "synology_sync_roots", DEFAULT_SYNOLOGY_SYNC_ROOTS
        ),
    )


def init_policy(config_dir: Path | None = None, *, overwrite: bool = False) -> Path:
    """Create a starter policy.json with 0700 directory and 0600 file permissions."""
    resolved_dir = default_config_dir() if config_dir is None else Path(config_dir)
    ensure_private_dir_nofollow(
        resolved_dir, label="Policy directory", error_cls=PolicyError, mode=0o700
    )

    policy_path = resolved_dir / POLICY_FILENAME
    dir_fd = _open_verified_config_dir(resolved_dir)
    try:
        try:
            existing_st = os.lstat(POLICY_FILENAME, dir_fd=dir_fd)
        except FileNotFoundError:
            existing_st = None
        if existing_st is not None:
            if stat.S_ISLNK(existing_st.st_mode):
                raise PolicyError(f"Refusing to write symlink policy path: {policy_path}")
            if not overwrite:
                raise PolicyError(
                    f"Policy file already exists: {policy_path} (pass --overwrite to replace)"
                )

        payload = (json.dumps(default_policy_dict(), indent=2) + "\n").encode("utf-8")
        tmp_name = f".{POLICY_FILENAME}.{secrets.token_hex(8)}.tmp"
        fd = os.open(
            tmp_name,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fchmod(fh.fileno(), 0o600)
                os.fsync(fh.fileno())
            os.rename(tmp_name, POLICY_FILENAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except Exception:
            if fd >= 0:
                os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)
    return policy_path
