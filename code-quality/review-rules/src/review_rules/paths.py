"""Path resolution, config loading, and 0700/0600 store security checks."""

from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import json
import os
import re
import stat
import time
import tomllib
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_SCRATCH_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

CONFIG_DEFAULTS: dict[str, Any] = {
    "auto_activate": False,
    "max_rules_per_reviewer": 15,
    "suppression_days": 90,
    "github_orgs": ["osac-project"],
    "archive_roots": [],
    "max_candidates_per_run": 50,
    "price_in_per_mtok": None,
    "price_out_per_mtok": None,
    "max_cost_usd": None,
}


class StoreInsecure(Exception):
    """Raised when store directory or file ownership/permissions/symlink checks fail."""


def get_db_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_DB")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return Path.home() / ".local" / "share" / "review-rules" / "review.db"


def get_store_dir() -> Path:
    return get_db_path().parent


def get_scratch_root() -> Path:
    return get_store_dir() / "scratch"


def get_spool_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_SPOOL")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return get_store_dir() / "spool.jsonl"


def get_repo_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_REPO")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return Path.home() / "SynologyDrive" / "ActiveProjects" / "personal" / "review-rules"


def get_venv_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_VENV")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return Path.home() / ".cache" / "review-rules" / "venv"


def get_config_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_CONFIG")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return get_store_dir() / "config.toml"


def get_anthropic_key_path() -> Path:
    raw = os.environ.get("REVIEW_RULES_ANTHROPIC_KEY_FILE")
    if raw:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    return get_store_dir() / "anthropic.key"


def _check_stat_private(st: os.stat_result, path: Path, *, is_dir: bool) -> None:
    """Verify uid matches current user and mode has no group/other bits."""
    uid = os.getuid()
    if st.st_uid != uid:
        raise StoreInsecure(f"Untrusted owner uid {st.st_uid} on {path} (expected {uid})")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        expected = "0700" if is_dir else "0600"
        raise StoreInsecure(
            f"Insecure permissions {oct(mode)} on {path}; expected {expected} (no group/other bits)"
        )


def verify_private_path(path: Path, *, is_dir: bool = False) -> os.stat_result:
    """Verify path via os.lstat: expected type, non-symlink, owner uid, and 0700/0600 mode."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise StoreInsecure(f"Refusing symlink path: {path}")
    if is_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise StoreInsecure(f"Expected directory, got non-directory: {path}")
    elif not stat.S_ISREG(st.st_mode):
        raise StoreInsecure(f"Expected regular file, got non-regular file: {path}")
    _check_stat_private(st, path, is_dir=is_dir)
    return st


def open_private_lock(lock_path: Path) -> int:
    """Open or create a 0600 regular lockfile without following symlinks and verify ownership."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            raise StoreInsecure(f"Refusing symlink or non-file lock path: {lock_path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreInsecure(f"Expected regular lock file, got non-regular: {lock_path}")
        _check_stat_private(st, lock_path, is_dir=False)
    except Exception:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def acquire_private_lock(
    lock_path: Path,
    *,
    label: str,
    timeout: float = 30.0,
    timeout_exc_cls: type[Exception] = TimeoutError,
) -> Generator[None]:
    """Acquire an exclusive flock on a private 0600 lockfile with bounded timeout."""
    lock_fd = open_private_lock(lock_path)
    locked = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise timeout_exc_cls(
                        f"Timed out waiting for {label} {lock_path} after {timeout}s"
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def read_regular_nofollow(
    path: Path, *, max_bytes: int | None = None, require_private: bool = False
) -> bytes:
    """Read a regular file without following symlinks, enforcing size and optional privacy."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            raise StoreInsecure(f"Refusing symlink or non-file path: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StoreInsecure(f"Expected regular file, got non-regular file: {path}")
        if require_private:
            _check_stat_private(st, path, is_dir=False)
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"{path} exceeds max size {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError(f"{path} exceeds max size {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_json_nofollow(path: Path, *, max_bytes: int, require_private: bool = False) -> Any:
    """Read and decode a bounded JSON file without following symlinks."""
    raw = read_regular_nofollow(path, max_bytes=max_bytes, require_private=require_private)
    return json.loads(raw.decode("utf-8", errors="strict"))


def write_atomic_nofollow(
    dest: Path,
    data: bytes | str,
    *,
    tmp_dir: Path | None = None,
    mode: int = 0o600,
    fsync: bool = False,
) -> None:
    """Atomically write data to dest via O_CREAT|O_EXCL|O_NOFOLLOW temp file and os.replace."""
    payload = data.encode("utf-8") if isinstance(data, str) else data
    parent = tmp_dir if tmp_dir is not None else dest.parent
    tmp_path = parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, mode)
    closed = False
    try:
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            written += os.write(fd, view[written:])
        if fsync:
            os.fsync(fd)
        os.close(fd)
        closed = True
        os.replace(tmp_path, dest)
    except BaseException:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def verify_scratch_dir(scratch_dir: str | Path) -> Path:
    """Verify scratch_dir is a private non-symlink direct child of scratch_root."""
    store_dir = get_store_dir()
    scratch_root = get_scratch_root()
    verify_private_path(store_dir, is_dir=True)
    verify_private_path(scratch_root, is_dir=True)

    raw_str = os.path.expanduser(str(scratch_dir))
    if not raw_str or "\x00" in raw_str:
        raise ValueError(f"Invalid scratch directory path: {scratch_dir!r}")
    raw_trimmed = raw_str.rstrip("/")
    if not raw_trimmed:
        raise ValueError(f"Invalid scratch directory path: {scratch_dir!r}")

    abs_path = Path(os.path.abspath(raw_trimmed))
    try:
        st = os.lstat(abs_path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"Cannot inspect scratch directory {scratch_dir}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise StoreInsecure(f"Refusing symlink scratch directory: {scratch_dir}")
    if not stat.S_ISDIR(st.st_mode):
        raise StoreInsecure(f"Expected scratch directory, got non-directory: {scratch_dir}")
    _check_stat_private(st, abs_path, is_dir=True)

    name = abs_path.name
    if name in {"", ".", ".."} or not _SCRATCH_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid scratch directory basename: {name!r}")

    resolved_root = scratch_root.resolve()
    resolved_dir = abs_path.resolve()
    if (
        resolved_dir == resolved_root
        or resolved_dir.parent != resolved_root
        or abs_path.parent.resolve() != resolved_root
        or resolved_dir != (resolved_root / name)
    ):
        raise ValueError(
            f"Scratch directory must be a direct child of {resolved_root}: {scratch_dir}"
        )
    return resolved_dir


def validate_repo(repo: str) -> str:
    """Validate an owner/repo slug, rejecting traversal segments and unsafe characters."""
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid repo slug: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"Invalid repo slug: {repo!r}")
    return repo


def validate_sha(sha: str, *, exact_len: int | None = None) -> str:
    """Validate a hex git SHA (7-64 chars, or exact_len when specified)."""
    if not isinstance(sha, str):
        raise ValueError(f"Invalid git SHA: {sha!r}")
    if exact_len is not None:
        if len(sha) != exact_len or not _HEX_RE.fullmatch(sha):
            raise ValueError(f"Invalid git SHA (expected {exact_len} hex chars): {sha!r}")
        return sha
    if not _SHA_RE.fullmatch(sha):
        raise ValueError(f"Invalid git SHA: {sha!r}")
    return sha


def validate_repo_relpath(path: str, *, reject_dot_git: bool = True) -> str:
    """Validate a safe repo-relative POSIX path."""
    if not isinstance(path, str) or not path:
        raise ValueError("Repo-relative path must be a non-empty string")
    if path.startswith(("-", "/")):
        raise ValueError(f"Invalid repo-relative path {path!r}: cannot start with '-' or '/'")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise ValueError(f"Invalid repo-relative path {path!r}: control character disallowed")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Invalid repo-relative path {path!r}: unsafe path segment")
    if reject_dot_git and any(part.lower() == ".git" for part in parts):
        raise ValueError(f"Invalid repo-relative path {path!r}: '.git' segment disallowed")
    return path


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load TOML config with defaults fallback on missing/malformed; reject insecure files."""
    cfg = copy.deepcopy(CONFIG_DEFAULTS)
    target = config_path if config_path is not None else get_config_path()
    try:
        raw = read_regular_nofollow(target, max_bytes=1_048_576, require_private=True)
    except (OSError, ValueError):
        return cfg
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return cfg
    if not isinstance(parsed, dict):
        return cfg
    for key, default_val in CONFIG_DEFAULTS.items():
        if key not in parsed:
            continue
        val = parsed[key]
        if isinstance(default_val, bool):
            if isinstance(val, bool):
                cfg[key] = val
        elif isinstance(default_val, int):
            if isinstance(val, int) and not isinstance(val, bool):
                cfg[key] = val
        elif isinstance(default_val, list):
            if isinstance(val, list) and all(isinstance(x, str) for x in val):
                cfg[key] = list(val)
        elif default_val is None and isinstance(val, int | float) and not isinstance(val, bool):
            cfg[key] = float(val)
    return cfg


def ensure_store_dir(store_dir: Path | None = None) -> Path:
    """Create and verify 0700 store_dir and scratch/ using os.lstat."""
    old_umask = os.umask(0o077)
    try:
        target = (
            Path(os.path.abspath(os.path.expanduser(str(store_dir))))
            if store_dir is not None
            else get_store_dir()
        )
        _ensure_private_dir(target)
        _ensure_private_dir(target / "scratch")
        return target
    finally:
        os.umask(old_umask)


def _ensure_private_dir(directory: Path) -> None:
    try:
        os.lstat(directory)
    except FileNotFoundError:
        directory.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(directory, 0o700)
    verify_private_path(directory, is_dir=True)
