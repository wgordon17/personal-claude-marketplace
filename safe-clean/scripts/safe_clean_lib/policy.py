"""User-local policy loader and initializer (~/.config/safe-clean/policy.json)."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from safe_clean_lib import POLICY_SCHEMA_VERSION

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
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        raise PolicyError(f"Policy field {key!r} must be a positive number")
    return float(raw)


def _verify_config_dir_permissions(config_dir: Path) -> None:
    try:
        st = os.lstat(config_dir)
    except OSError as exc:
        raise PolicyError(f"Policy directory not accessible: {config_dir}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PolicyError(f"Refusing symlink policy directory: {config_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise PolicyError(f"Policy config path is not a directory: {config_dir}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise PolicyError(f"Policy directory not owned by current user: {config_dir}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise PolicyError(
            f"Policy directory {config_dir} has overly permissive mode "
            f"{oct(stat.S_IMODE(st.st_mode))}; expected 0o700"
        )


def _verify_policy_file_permissions(policy_path: Path) -> None:
    try:
        st = os.lstat(policy_path)
    except OSError as exc:
        raise PolicyError(f"Policy file missing or inaccessible: {policy_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise PolicyError(f"Refusing symlink policy file: {policy_path}")
    if not stat.S_ISREG(st.st_mode):
        raise PolicyError(f"Policy path is not a regular file: {policy_path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise PolicyError(f"Policy file not owned by current user: {policy_path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise PolicyError(
            f"Policy file {policy_path} has overly permissive mode "
            f"{oct(stat.S_IMODE(st.st_mode))}; expected 0o600"
        )


def load_policy(
    config_dir: Path | None = None,
    *,
    require_docker_prefixes: bool = False,
) -> Policy:
    """Load and validate ~/.config/safe-clean/policy.json (fail-closed)."""
    resolved_dir = default_config_dir() if config_dir is None else Path(config_dir)
    policy_path = resolved_dir / POLICY_FILENAME

    _verify_config_dir_permissions(resolved_dir)
    _verify_policy_file_permissions(policy_path)

    try:
        raw_text = policy_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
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
    if resolved_dir.exists() or resolved_dir.is_symlink():
        _verify_config_dir_permissions(resolved_dir)
    else:
        resolved_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(resolved_dir, 0o700)
        _verify_config_dir_permissions(resolved_dir)

    policy_path = resolved_dir / POLICY_FILENAME
    if policy_path.is_symlink():
        raise PolicyError(f"Refusing to write symlink policy path: {policy_path}")
    if policy_path.exists() and not overwrite:
        raise PolicyError(
            f"Policy file already exists: {policy_path} (pass --overwrite to replace)"
        )

    payload = (json.dumps(default_policy_dict(), indent=2) + "\n").encode("utf-8")
    tmp_path = resolved_dir / f".{POLICY_FILENAME}.{secrets.token_hex(8)}.tmp"
    fd = os.open(
        str(tmp_path),
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
        0o600,
    )
    try:
        os.write(fd, payload)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, policy_path)
    os.chmod(policy_path, 0o600)
    return policy_path
