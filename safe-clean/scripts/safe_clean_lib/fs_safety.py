"""Symlink-safe, dir_fd-pinned scratch directory creation and deletion."""

from __future__ import annotations

import errno
import os
import secrets
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

from safe_clean_lib.registry import (
    LEASE_FILENAME,
    LeaseHeldError,
    RegistryError,
    acquire_lease,
    check_lease_free,
    validate_entry_id,
    validate_session_id,
)

DELETING_DIR_NAME = ".deleting"

OpenPathsFn = Callable[[], set[str]]


class SafetyError(RuntimeError):
    """Base error for fail-closed filesystem safety checks."""


class OpenFdError(SafetyError):
    """Raised when one or more external processes hold open file descriptors under a target."""


class CrossDeviceError(SafetyError):
    """Raised when an atomic rename would cross filesystem boundaries (EXDEV)."""


def snapshot_open_paths(
    timeout: float = 10.0,
    exclude_pids: set[int] | None = None,
) -> set[str]:
    """Capture open filesystem paths via a single `lsof -nP -F pfn` invocation.

    Defaults `exclude_pids` to `{os.getpid()}` so a `dir_fd`-pinned deleter never
    self-blocks on its own open directory or `.lease.lock` descriptors.
    Fails closed on timeout, missing binary, or unexpected exit status.
    """
    excluded = {os.getpid()} if exclude_pids is None else set(exclude_pids)
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-F", "pfn"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise SafetyError(f"Failed to snapshot open file descriptors via lsof: {exc}") from exc

    if proc.returncode not in (0, 1):
        raise SafetyError(
            f"lsof exited with status {proc.returncode}: {proc.stderr.strip() or 'unknown error'}"
        )
    if proc.returncode == 1 and not proc.stdout.strip():
        raise SafetyError(
            f"lsof returned status 1 with empty output: {proc.stderr.strip() or 'no output'}"
        )

    paths: set[str] = set()
    current_pid: int | None = None
    for line in proc.stdout.splitlines():
        if not line:
            continue
        prefix = line[0]
        value = line[1:]
        if prefix == "p":
            try:
                current_pid = int(value)
            except ValueError:
                current_pid = None
        elif (
            prefix == "n"
            and value.startswith("/")
            and (current_pid is None or current_pid not in excluded)
        ):
            paths.add(value)
    return paths


def has_open_fds_under(target_canonical: Path, open_paths: set[str]) -> list[str]:
    """Return any open paths equal to or strictly beneath `target_canonical`."""
    target_str = str(target_canonical).rstrip(os.sep)
    prefix = target_str + os.sep
    return sorted(p for p in open_paths if p == target_str or p.startswith(prefix))


def inspect_entry_lease(root: Path, session_id: str, entry_id: str) -> tuple[bool, Path]:
    """Open `<root>/<session_id>/<entry_id>` step-by-step with O_NOFOLLOW and check its flock.

    Returns `(lease_is_free, resolved_target_path)`. Raises `SafetyError` / `CrossDeviceError`
    if any path component is a symlink, missing, or crosses filesystem boundaries.
    """
    validate_session_id(session_id)
    validate_entry_id(entry_id)
    root_fd = -1
    session_fd = -1
    entry_fd = -1
    try:
        root_fd = _open_dir_nofollow(root)
        root_dev = os.fstat(root_fd).st_dev
        session_fd = _open_dir_nofollow(session_id, dir_fd=root_fd)
        if os.fstat(session_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Session directory {session_id!r} is on a different filesystem")
        entry_fd = _open_dir_nofollow(entry_id, dir_fd=session_fd)
        if os.fstat(entry_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Scratch entry {entry_id!r} is on a different filesystem")
        lease_free = check_lease_free(entry_fd)
        resolved = (root.resolve(strict=True) / session_id / entry_id).resolve(strict=True)
        return lease_free, resolved
    finally:
        for fd in (entry_fd, session_fd, root_fd):
            if fd >= 0:
                os.close(fd)


def _open_dir_nofollow(name: str | Path, *, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if dir_fd is None:
            return os.open(os.fspath(name), flags)
        return os.open(os.fspath(name), flags, dir_fd=dir_fd)
    except OSError as exc:
        raise SafetyError(
            f"Refusing to open directory {name!r} without following symlinks: {exc}"
        ) from exc


def _ensure_dir_nofollow(
    name: str | Path,
    *,
    dir_fd: int | None = None,
    mode: int = 0o700,
    must_not_exist: bool = False,
) -> int:
    try:
        if dir_fd is None:
            os.mkdir(os.fspath(name), mode)
        else:
            os.mkdir(os.fspath(name), mode, dir_fd=dir_fd)
    except FileExistsError:
        if must_not_exist:
            raise SafetyError(f"Directory already exists: {name!r}") from None
    except OSError as exc:
        raise SafetyError(f"Failed to create directory {name!r}: {exc}") from exc

    fd = _open_dir_nofollow(name, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise SafetyError(f"Directory {name!r} is not owned by current user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.fchmod(fd, mode)
    except Exception:
        os.close(fd)
        raise
    return fd


def create_scratch_dir(root: Path, session_id: str, entry_id: str) -> Path:
    """Create `<root>/<session_id>/<entry_id>` with O_NOFOLLOW verification and `.lease.lock`."""
    validate_session_id(session_id)
    validate_entry_id(entry_id)

    root.parent.mkdir(parents=True, exist_ok=True)
    root_fd = _ensure_dir_nofollow(root, mode=0o700)
    session_fd = -1
    entry_fd = -1
    try:
        root_dev = os.fstat(root_fd).st_dev
        session_fd = _ensure_dir_nofollow(session_id, dir_fd=root_fd, mode=0o700)
        if os.fstat(session_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Session directory {session_id!r} crosses filesystem boundary")

        entry_fd = _ensure_dir_nofollow(
            entry_id, dir_fd=session_fd, mode=0o700, must_not_exist=True
        )
        if os.fstat(entry_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Scratch entry {entry_id!r} crosses filesystem boundary")

        lease_fd = os.open(
            LEASE_FILENAME,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=entry_fd,
        )
        os.close(lease_fd)

        root_resolved = root.resolve(strict=True)
        target_resolved = (root_resolved / session_id / entry_id).resolve(strict=True)
        if not target_resolved.is_relative_to(root_resolved):
            raise SafetyError(f"Created path escaped scratch root: {target_resolved}")
        return target_resolved
    finally:
        for fd in (entry_fd, session_fd, root_fd):
            if fd >= 0:
                os.close(fd)


def _unlink_tree_at_fd(dir_fd: int, *, expected_dev: int) -> int:
    """Recursively remove all entries inside an already-open `dir_fd`.

    Never follows symlinks, never crosses filesystem devices, and never invokes `shutil.rmtree`.
    """
    total_bytes = 0
    for name in os.listdir(dir_fd):
        st = os.lstat(name, dir_fd=dir_fd)
        if stat.S_ISDIR(st.st_mode):
            child_fd = _open_dir_nofollow(name, dir_fd=dir_fd)
            try:
                child_st = os.fstat(child_fd)
                if child_st.st_dev != expected_dev:
                    raise CrossDeviceError(
                        f"Refusing to traverse subdirectory {name!r} on another filesystem"
                    )
                total_bytes += _unlink_tree_at_fd(child_fd, expected_dev=expected_dev)
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=dir_fd)
        else:
            if stat.S_ISREG(st.st_mode):
                total_bytes += st.st_size
            os.unlink(name, dir_fd=dir_fd)
    return total_bytes


def safe_remove_scratch_dir(
    root: Path,
    session_id: str,
    entry_id: str,
    *,
    open_paths_fn: OpenPathsFn | None = None,
) -> int:
    """Safely remove `<root>/<session_id>/<entry_id>` using dir_fd pinning, flock, and lsof.

    Returns total regular-file bytes removed. Fails closed on symlinks, folder swaps,
    cross-device moves (EXDEV), held leases, or open file descriptors.
    """
    validate_session_id(session_id)
    validate_entry_id(entry_id)
    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn

    root_fd = -1
    session_fd = -1
    entry_fd = -1
    deleting_fd = -1
    lease_fd = -1

    try:
        root_fd = _open_dir_nofollow(root)
        root_st = os.fstat(root_fd)
        root_dev = root_st.st_dev

        session_fd = _open_dir_nofollow(session_id, dir_fd=root_fd)
        if os.fstat(session_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Session directory {session_id!r} is on a different filesystem")

        entry_fd = _open_dir_nofollow(entry_id, dir_fd=session_fd)
        entry_st = os.fstat(entry_fd)
        if entry_st.st_dev != root_dev:
            raise CrossDeviceError(f"Scratch entry {entry_id!r} is on a different filesystem")

        deleting_fd = _ensure_dir_nofollow(DELETING_DIR_NAME, dir_fd=root_fd, mode=0o700)
        deleting_st = os.fstat(deleting_fd)
        if deleting_st.st_dev != root_dev:
            raise CrossDeviceError(f"{DELETING_DIR_NAME} is on a different filesystem")

        try:
            root_resolved = root.resolve(strict=True)
            expected_target = root_resolved / session_id / entry_id
            target_resolved = expected_target.resolve(strict=True)
            target_lstat = os.lstat(target_resolved)
        except OSError as exc:
            raise SafetyError(
                f"Target {entry_id!r} vanished or changed concurrently before staging: {exc}"
            ) from exc
        if not target_resolved.is_relative_to(root_resolved) or target_resolved != expected_target:
            raise SafetyError(
                f"Containment check failed: {target_resolved} is not directly under {root_resolved}"
            )
        if target_lstat.st_ino != entry_st.st_ino or target_lstat.st_dev != entry_st.st_dev:
            raise SafetyError(
                f"Directory swap detected for {entry_id!r}: pinned inode differs from resolved path"
            )

        lease_fd = acquire_lease(entry_fd)

        # Pre-rename lsof check so live processes are not disrupted if an FD is open.
        open_before = get_open_paths()
        busy_before = has_open_fds_under(target_resolved, open_before)
        if busy_before:
            raise OpenFdError(
                f"Refusing to remove {entry_id}: open file descriptors detected ({busy_before[0]})"
            )

        staged_name = f"{entry_id}-{secrets.token_hex(8)}"
        try:
            os.rename(entry_id, staged_name, src_dir_fd=session_fd, dst_dir_fd=deleting_fd)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise CrossDeviceError(
                    f"Atomic staging rename for {entry_id} failed with EXDEV (cross-volume)"
                ) from exc
            raise SafetyError(f"Failed to stage {entry_id} for deletion: {exc}") from exc

        # Post-rename lsof re-check; roll back rename on any open FD or lsof failure.
        staged_resolved = root_resolved / DELETING_DIR_NAME / staged_name
        try:
            open_after = get_open_paths()
            busy_after = has_open_fds_under(staged_resolved, open_after) or has_open_fds_under(
                target_resolved, open_after
            )
            if busy_after:
                raise OpenFdError(
                    f"Open file descriptor appeared during staging ({busy_after[0]}); rolled back"
                )
        except Exception:
            try:
                os.rename(staged_name, entry_id, src_dir_fd=deleting_fd, dst_dir_fd=session_fd)
            except OSError as rb_exc:
                raise SafetyError(
                    f"Post-rename check failed AND rollback rename failed: {rb_exc}"
                ) from rb_exc
            raise

        # Unlink recursively via the already-open pinned entry_fd (never re-open by path).
        bytes_freed = _unlink_tree_at_fd(entry_fd, expected_dev=root_dev)
        os.rmdir(staged_name, dir_fd=deleting_fd)
        return bytes_freed
    finally:
        for fd in (lease_fd, entry_fd, deleting_fd, session_fd, root_fd):
            if fd >= 0:
                os.close(fd)


def sweep_orphaned_deleting(
    root: Path,
    *,
    dry_run: bool = False,
    open_paths_fn: OpenPathsFn | None = None,
) -> list[dict[str, object]]:
    """Recover `.deleting/<staged>` directories left behind by interrupted runs."""
    if not root.exists():
        return []

    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    root_fd = _open_dir_nofollow(root)
    deleting_fd = -1
    results: list[dict[str, object]] = []
    try:
        root_dev = os.fstat(root_fd).st_dev
        try:
            deleting_fd = _open_dir_nofollow(DELETING_DIR_NAME, dir_fd=root_fd)
        except SafetyError:
            # `.deleting` does not exist yet or is not accessible.
            if (
                not (root / DELETING_DIR_NAME).exists()
                and not (root / DELETING_DIR_NAME).is_symlink()
            ):
                return []
            raise

        if os.fstat(deleting_fd).st_dev != root_dev:
            raise CrossDeviceError(f"{DELETING_DIR_NAME} is on a different filesystem")

        root_resolved = root.resolve(strict=True)
        open_paths = get_open_paths()

        for name in sorted(os.listdir(deleting_fd)):
            st = os.lstat(name, dir_fd=deleting_fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                results.append(
                    {
                        "name": name,
                        "status": "skipped",
                        "reason": "not a real directory (refusing symlink/non-dir)",
                        "bytes_freed": 0,
                    }
                )
                continue

            orphan_fd = _open_dir_nofollow(name, dir_fd=deleting_fd)
            lease_fd = -1
            try:
                if os.fstat(orphan_fd).st_dev != root_dev:
                    results.append(
                        {
                            "name": name,
                            "status": "skipped",
                            "reason": "different filesystem device",
                            "bytes_freed": 0,
                        }
                    )
                    continue

                try:
                    lease_fd = acquire_lease(orphan_fd)
                except (LeaseHeldError, RegistryError) as exc:
                    results.append(
                        {
                            "name": name,
                            "status": "skipped",
                            "reason": str(exc),
                            "bytes_freed": 0,
                        }
                    )
                    continue

                orphan_resolved = root_resolved / DELETING_DIR_NAME / name
                busy = has_open_fds_under(orphan_resolved, open_paths)
                if busy:
                    results.append(
                        {
                            "name": name,
                            "status": "skipped",
                            "reason": f"open file descriptors detected ({busy[0]})",
                            "bytes_freed": 0,
                        }
                    )
                    continue

                if dry_run:
                    results.append(
                        {
                            "name": name,
                            "status": "would_remove",
                            "reason": None,
                            "bytes_freed": 0,
                        }
                    )
                else:
                    bytes_freed = _unlink_tree_at_fd(orphan_fd, expected_dev=root_dev)
                    os.rmdir(name, dir_fd=deleting_fd)
                    results.append(
                        {
                            "name": name,
                            "status": "removed",
                            "reason": None,
                            "bytes_freed": bytes_freed,
                        }
                    )
            finally:
                if lease_fd >= 0:
                    os.close(lease_fd)
                os.close(orphan_fd)
    finally:
        if deleting_fd >= 0:
            os.close(deleting_fd)
        os.close(root_fd)

    return results
