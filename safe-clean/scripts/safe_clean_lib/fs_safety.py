"""Symlink-safe, dir_fd-pinned scratch directory creation and deletion."""

from __future__ import annotations

import errno
import os
import re
import secrets
import stat
import subprocess
from collections.abc import Callable, Sequence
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
STAGED_NAME_RE = re.compile(r"^sc-[0-9a-f]{12}-[0-9a-f]{16}$")
_MAX_OPEN_DEPTH_FDS = 32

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
    for line in proc.stdout.split("\n"):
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


def filter_open_paths_under(root_canonical: Path, open_paths: set[str]) -> set[str]:
    """Filter a full-system open-path set down to paths under `root_canonical`."""
    root_str = str(root_canonical).rstrip(os.sep)
    prefix = root_str + os.sep
    return {p for p in open_paths if p == root_str or p.startswith(prefix)}


def has_open_fds_under(target_canonical: Path, open_paths: set[str]) -> list[str]:
    """Return any open paths equal to or strictly beneath `target_canonical`."""
    return sorted(filter_open_paths_under(target_canonical, open_paths))


def open_dir_nofollow(
    name: str | Path,
    *,
    dir_fd: int | None = None,
    error_cls: type[Exception] = SafetyError,
) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if dir_fd is None:
            return os.open(os.fspath(name), flags)
        return os.open(os.fspath(name), flags, dir_fd=dir_fd)
    except OSError as exc:
        raise error_cls(
            f"Refusing to open directory {name!r} without following symlinks: {exc}"
        ) from exc


def _open_verified_entry(root: Path, session_id: str, entry_id: str) -> tuple[int, int, int, int]:
    """Open root -> session_id -> entry_id step-by-step with O_NOFOLLOW and st_dev checks.

    Caller owns and must close `(root_fd, session_fd, entry_fd)`.
    """
    validate_session_id(session_id)
    validate_entry_id(entry_id)
    root_fd = -1
    session_fd = -1
    entry_fd = -1
    try:
        root_fd = open_dir_nofollow(root)
        root_dev = os.fstat(root_fd).st_dev
        session_fd = open_dir_nofollow(session_id, dir_fd=root_fd)
        if os.fstat(session_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Session directory {session_id!r} is on a different filesystem")
        entry_fd = open_dir_nofollow(entry_id, dir_fd=session_fd)
        if os.fstat(entry_fd).st_dev != root_dev:
            raise CrossDeviceError(f"Scratch entry {entry_id!r} is on a different filesystem")
        return root_fd, session_fd, entry_fd, root_dev
    except Exception:
        for fd in (entry_fd, session_fd, root_fd):
            if fd >= 0:
                os.close(fd)
        raise


def inspect_entry_lease(root: Path, session_id: str, entry_id: str) -> tuple[bool, Path]:
    """Open `<root>/<session_id>/<entry_id>` step-by-step with O_NOFOLLOW and check its flock.

    Read-only: never creates `.lease.lock`.
    Returns `(lease_is_free, resolved_target_path)`.
    """
    root_fd, session_fd, entry_fd, _ = _open_verified_entry(root, session_id, entry_id)
    try:
        lease_free = check_lease_free(entry_fd, create=False)
        resolved = (root.resolve(strict=True) / session_id / entry_id).resolve(strict=True)
        return lease_free, resolved
    finally:
        for fd in (entry_fd, session_fd, root_fd):
            os.close(fd)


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

    fd = open_dir_nofollow(name, dir_fd=dir_fd)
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


def open_rel_dir_nofollow(
    base_fd: int,
    rel_parts: Sequence[str],
    *,
    expected_dev: int,
    error_cls: type[Exception] = SafetyError,
    cross_device_cls: type[Exception] = CrossDeviceError,
) -> int:
    """Re-open a subdirectory path relative to `base_fd` using O_NOFOLLOW and st_dev checks."""
    current_fd = base_fd
    owns_current = False
    try:
        for part in rel_parts:
            next_fd = open_dir_nofollow(part, dir_fd=current_fd, error_cls=error_cls)
            if os.fstat(next_fd).st_dev != expected_dev:
                os.close(next_fd)
                raise cross_device_cls(
                    f"Refusing to traverse subdirectory {part!r} on another filesystem"
                )
            if owns_current:
                os.close(current_fd)
            current_fd = next_fd
            owns_current = True
        return current_fd
    except Exception:
        if owns_current:
            os.close(current_fd)
        raise


def _unlink_tree_at_fd(
    dir_fd: int,
    *,
    expected_dev: int,
    defer_top_name: str | None = None,
) -> int:
    """Iteratively remove all entries inside an already-open `dir_fd`.

    Never follows symlinks, never crosses filesystem devices, never invokes `shutil.rmtree`,
    bounds both Python stack depth (iterative) and open FDs (`_MAX_OPEN_DEPTH_FDS`), and
    unlinks `defer_top_name` (e.g. `.lease.lock`) strictly last at the top level.
    """
    total_bytes = 0
    top_names = os.listdir(dir_fd)
    deferred_seen = bool(defer_top_name and defer_top_name in top_names)
    initial_names = [name for name in top_names if not (defer_top_name and name == defer_top_name)]

    # Each stack frame: [rel_parts, open_fd_or_none, remaining_names]
    stack: list[list[object]] = [[[], dir_fd, initial_names]]
    try:
        while stack:
            frame = stack[-1]
            rel_parts: list[str] = frame[0]  # type: ignore[assignment]
            cur_fd: int | None = frame[1]  # type: ignore[assignment]
            remaining: list[str] = frame[2]  # type: ignore[assignment]

            if cur_fd is None:
                cur_fd = open_rel_dir_nofollow(dir_fd, rel_parts, expected_dev=expected_dev)
                frame[1] = cur_fd

            if not remaining:
                stack.pop()
                if cur_fd != dir_fd:
                    os.close(cur_fd)
                if stack:
                    parent = stack[-1]
                    parent_parts: list[str] = parent[0]  # type: ignore[assignment]
                    parent_fd: int | None = parent[1]  # type: ignore[assignment]
                    if parent_fd is None:
                        parent_fd = open_rel_dir_nofollow(
                            dir_fd, parent_parts, expected_dev=expected_dev
                        )
                        parent[1] = parent_fd
                    os.rmdir(rel_parts[-1], dir_fd=parent_fd)
                continue

            name = remaining.pop()
            st = os.lstat(name, dir_fd=cur_fd)
            if stat.S_ISDIR(st.st_mode):
                child_fd = open_dir_nofollow(name, dir_fd=cur_fd)
                try:
                    if os.fstat(child_fd).st_dev != expected_dev:
                        raise CrossDeviceError(
                            f"Refusing to traverse subdirectory {name!r} on another filesystem"
                        )
                    child_names = os.listdir(child_fd)
                except Exception:
                    os.close(child_fd)
                    raise

                # Cap simultaneously open directory FDs to prevent EMFILE on deep trees:
                # evict the shallowest open non-root frame so deep/wide parents stay warm.
                open_frames = [f for f in stack[1:] if isinstance(f[1], int)]
                if len(open_frames) >= _MAX_OPEN_DEPTH_FDS - 1:
                    evict = open_frames[0]
                    evict_fd = evict[1]
                    if isinstance(evict_fd, int):
                        os.close(evict_fd)
                    evict[1] = None

                stack.append([[*rel_parts, name], child_fd, child_names])
            else:
                if stat.S_ISREG(st.st_mode):
                    total_bytes += st.st_size
                os.unlink(name, dir_fd=cur_fd)
    finally:
        for frame in stack:
            fd = frame[1]
            if isinstance(fd, int) and fd >= 0 and fd != dir_fd:
                os.close(fd)

    if deferred_seen and defer_top_name is not None:
        st = os.lstat(defer_top_name, dir_fd=dir_fd)
        if stat.S_ISREG(st.st_mode):
            total_bytes += st.st_size
        os.unlink(defer_top_name, dir_fd=dir_fd)

    return total_bytes


def _try_safe_rollback_rename(
    staged_name: str,
    entry_id: str,
    *,
    deleting_fd: int,
    session_fd: int,
) -> None:
    """Restore staged_name -> entry_id only if entry_id was not recreated during the window."""
    try:
        os.lstat(entry_id, dir_fd=session_fd)
    except FileNotFoundError:
        pass
    else:
        raise SafetyError(
            f"Refusing rollback rename for {entry_id!r}: a new entry already exists at destination "
            f"(staged directory left in {DELETING_DIR_NAME}/{staged_name})"
        )

    try:
        os.rename(staged_name, entry_id, src_dir_fd=deleting_fd, dst_dir_fd=session_fd)
    except OSError as rb_exc:
        raise SafetyError(
            f"Post-rename check failed AND rollback rename failed: {rb_exc}"
        ) from rb_exc


def staged_entry_ids_in_deleting(scratch_root: Path) -> set[str] | None:
    """Return entry IDs currently staged in `.deleting/`, or None on error (fail closed)."""
    deleting_dir = scratch_root / DELETING_DIR_NAME
    if deleting_dir.is_symlink():
        return None
    if not deleting_dir.exists():
        return set()
    if not deleting_dir.is_dir():
        return None
    try:
        return {p.name.rsplit("-", 1)[0] for p in deleting_dir.iterdir() if "-" in p.name}
    except OSError:
        return None


def _max_mtime_at_fd(dir_fd: int, *, expected_dev: int) -> float:
    """Compute recursive max mtime under an already-pinned dir_fd with bounded open FDs."""
    max_mtime = os.fstat(dir_fd).st_mtime
    # Each stack frame is (rel_parts, open_fd_or_None, remaining_names).
    stack: list[list[object]] = [[[], dir_fd, os.listdir(dir_fd)]]
    try:
        while stack:
            frame = stack[-1]
            rel_parts: list[str] = frame[0]  # type: ignore[assignment]
            cur_fd: int | None = frame[1]  # type: ignore[assignment]
            remaining: list[str] = frame[2]  # type: ignore[assignment]

            if cur_fd is None:
                cur_fd = open_rel_dir_nofollow(dir_fd, rel_parts, expected_dev=expected_dev)
                frame[1] = cur_fd

            if not remaining:
                stack.pop()
                if cur_fd != dir_fd:
                    os.close(cur_fd)
                continue

            name = remaining.pop()
            if not rel_parts and name == LEASE_FILENAME:
                continue
            try:
                st = os.lstat(name, dir_fd=cur_fd)
            except FileNotFoundError:
                continue
            if st.st_mtime > max_mtime:
                max_mtime = st.st_mtime
            if stat.S_ISDIR(st.st_mode):
                child_fd = open_dir_nofollow(name, dir_fd=cur_fd)
                try:
                    if os.fstat(child_fd).st_dev != expected_dev:
                        raise CrossDeviceError(f"Subdirectory {name!r} crosses filesystem boundary")
                    child_names = os.listdir(child_fd)
                except Exception:
                    os.close(child_fd)
                    raise
                open_frames = [f for f in stack[1:] if isinstance(f[1], int)]
                if len(open_frames) >= _MAX_OPEN_DEPTH_FDS - 1:
                    evict = open_frames[0]
                    evict_fd = evict[1]
                    if isinstance(evict_fd, int):
                        os.close(evict_fd)
                    evict[1] = None
                stack.append([[*rel_parts, name], child_fd, child_names])
    finally:
        for frame in stack:
            fd = frame[1]
            if isinstance(fd, int) and fd >= 0 and fd != dir_fd:
                os.close(fd)
    return max_mtime


def safe_remove_scratch_dir(
    root: Path,
    session_id: str,
    entry_id: str,
    *,
    open_paths_fn: OpenPathsFn | None = None,
    pre_open_paths: set[str] | None = None,
    before_unlink: Callable[[], None] | None = None,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
    max_allowed_mtime: float | None = None,
) -> int:
    """Safely remove `<root>/<session_id>/<entry_id>` using dir_fd pinning, flock, and lsof.

    `before_unlink` runs after the last open-file check; if it raises, staging is rolled back.
    When `expected_dev`/`expected_ino` are supplied, refuses to stage if the pinned directory's
    identity differs from the dry-run proof.
    Returns total regular-file bytes removed. Fails closed on symlinks, folder swaps,
    cross-device moves (EXDEV), held leases, or open file descriptors.
    """
    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    root_fd, session_fd, entry_fd, root_dev = _open_verified_entry(root, session_id, entry_id)
    deleting_fd = -1
    lease_fd = -1

    try:
        entry_st = os.fstat(entry_fd)
        if (expected_dev is not None and entry_st.st_dev != expected_dev) or (
            expected_ino is not None and entry_st.st_ino != expected_ino
        ):
            raise SafetyError(
                f"Scratch directory identity (dev/ino) changed since dry-run for {entry_id!r}"
            )
        deleting_fd = _ensure_dir_nofollow(DELETING_DIR_NAME, dir_fd=root_fd, mode=0o700)
        if os.fstat(deleting_fd).st_dev != root_dev:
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

        try:
            os.lstat(LEASE_FILENAME, dir_fd=entry_fd)
            lease_existed = True
        except FileNotFoundError:
            lease_existed = False

        lease_fd = acquire_lease(entry_fd, create=True)
        if not lease_existed:
            # Creating `.lease.lock` bumps entry_fd's own mtime; restore it so
            # post-stage `max_allowed_mtime` checks are not self-poisoned.
            os.utime(entry_fd, ns=(entry_st.st_atime_ns, entry_st.st_mtime_ns))

        # Pre-rename lsof check so live processes are not disrupted if an FD is open.
        open_before = (
            filter_open_paths_under(root_resolved, get_open_paths())
            if pre_open_paths is None
            else pre_open_paths
        )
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

        # Immediately verify the staged directory is the exact pinned inode (closes rename TOCTOU).
        try:
            staged_st = os.lstat(staged_name, dir_fd=deleting_fd)
        except OSError as exc:
            raise SafetyError(
                f"Staged directory {staged_name!r} vanished after rename: {exc}"
            ) from exc
        if (
            not stat.S_ISDIR(staged_st.st_mode)
            or staged_st.st_ino != entry_st.st_ino
            or staged_st.st_dev != entry_st.st_dev
        ):
            raise SafetyError(
                f"Directory swap detected during staging rename for {entry_id!r}: "
                f"staged inode differs from pinned directory; leaving {staged_name!r} untouched"
            )

        # Post-rename lsof re-check; roll back rename on any open FD or lsof failure.
        staged_resolved = root_resolved / DELETING_DIR_NAME / staged_name
        try:
            open_after = filter_open_paths_under(root_resolved, get_open_paths())
            busy_after = has_open_fds_under(staged_resolved, open_after) or has_open_fds_under(
                target_resolved, open_after
            )
            if busy_after:
                raise OpenFdError(
                    f"Open file descriptor appeared during staging ({busy_after[0]}); rolled back"
                )
            if max_allowed_mtime is not None:
                cur_max_mtime = _max_mtime_at_fd(entry_fd, expected_dev=root_dev)
                if cur_max_mtime > max_allowed_mtime:
                    raise SafetyError(
                        f"Scratch directory {entry_id} modified after session ended; rolled back"
                    )
            if before_unlink is not None:
                before_unlink()
        except BaseException:
            _try_safe_rollback_rename(
                staged_name, entry_id, deleting_fd=deleting_fd, session_fd=session_fd
            )
            raise

        # Unlink recursively via the already-open pinned entry_fd (never re-open by path),
        # deferring `.lease.lock` until last while `lease_fd` stays held past `os.rmdir`.
        bytes_freed = _unlink_tree_at_fd(
            entry_fd, expected_dev=root_dev, defer_top_name=LEASE_FILENAME
        )
        os.rmdir(staged_name, dir_fd=deleting_fd)
        return bytes_freed
    finally:
        for fd in (lease_fd, entry_fd, deleting_fd, session_fd, root_fd):
            if fd >= 0:
                os.close(fd)


def _orphan_result(
    name: str,
    status: str,
    *,
    reason: str | None = None,
    bytes_freed: int = 0,
) -> dict[str, object]:
    return {
        "name": name,
        "status": status,
        "reason": reason,
        "bytes_freed": bytes_freed,
    }


def _sweep_single_orphan(
    name: str,
    *,
    deleting_fd: int,
    root_dev: int,
    root_resolved: Path,
    dry_run: bool,
    initial_open_paths: set[str],
    get_open_paths: OpenPathsFn,
    is_entry_active: Callable[[str], bool] | None = None,
    claim_orphan: Callable[[str], bool] | None = None,
    max_allowed_mtime_fn: Callable[[str], float | None] | None = None,
) -> dict[str, object]:
    if not STAGED_NAME_RE.fullmatch(name):
        return _orphan_result(name, "skipped", reason="unrecognized staged directory name")

    try:
        st = os.lstat(name, dir_fd=deleting_fd)
    except FileNotFoundError:
        return _orphan_result(name, "skipped", reason="orphan vanished concurrently")

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return _orphan_result(
            name, "skipped", reason="not a real directory (refusing symlink/non-dir)"
        )

    try:
        orphan_fd = open_dir_nofollow(name, dir_fd=deleting_fd)
    except SafetyError as exc:
        return _orphan_result(name, "skipped", reason=f"orphan vanished or changed: {exc}")
    lease_fd = -1
    try:
        orphan_st = os.fstat(orphan_fd)
        if orphan_st.st_dev != root_dev:
            return _orphan_result(name, "skipped", reason="different filesystem device")

        orphan_resolved = root_resolved / DELETING_DIR_NAME / name
        if dry_run:
            try:
                lease_free = check_lease_free(orphan_fd, create=False)
            except RegistryError as exc:
                return _orphan_result(name, "skipped", reason=str(exc))
            if not lease_free:
                return _orphan_result(name, "skipped", reason="lease held by another process")
            busy = has_open_fds_under(orphan_resolved, initial_open_paths)
            if busy:
                return _orphan_result(
                    name, "skipped", reason=f"open file descriptors detected ({busy[0]})"
                )
            return _orphan_result(name, "would_remove")

        try:
            lease_fd = acquire_lease(orphan_fd, create=False)
        except FileNotFoundError:
            # `.lease.lock` is unlinked strictly last; only an empty leftover may lack it.
            if os.listdir(orphan_fd):
                return _orphan_result(
                    name, "skipped", reason="missing .lease.lock in non-empty orphan directory"
                )
        except (LeaseHeldError, RegistryError) as exc:
            return _orphan_result(name, "skipped", reason=str(exc))

        # Re-snapshot open FDs after acquiring the lease so no race opens files in between.
        fresh_open_paths = filter_open_paths_under(root_resolved, get_open_paths())
        busy = has_open_fds_under(orphan_resolved, fresh_open_paths)
        if busy:
            return _orphan_result(
                name, "skipped", reason=f"open file descriptors detected ({busy[0]})"
            )

        try:
            current_st = os.lstat(name, dir_fd=deleting_fd)
        except FileNotFoundError:
            return _orphan_result(name, "skipped", reason="orphan vanished concurrently")
        if current_st.st_ino != orphan_st.st_ino or current_st.st_dev != orphan_st.st_dev:
            return _orphan_result(name, "skipped", reason="orphan directory swapped concurrently")

        if is_entry_active is not None:
            entry_id = name.rsplit("-", 1)[0]
            try:
                if is_entry_active(entry_id):
                    return _orphan_result(
                        name, "skipped", reason="entry is still active in scratch.db"
                    )
            except Exception as exc:
                return _orphan_result(
                    name, "skipped", reason=f"cannot verify scratch.db state: {exc}"
                )

        if max_allowed_mtime_fn is not None:
            entry_id = name.rsplit("-", 1)[0]
            try:
                max_allowed = max_allowed_mtime_fn(entry_id)
                if (
                    max_allowed is not None
                    and _max_mtime_at_fd(orphan_fd, expected_dev=root_dev) > max_allowed
                ):
                    return _orphan_result(
                        name, "skipped", reason="orphan modified after session ended"
                    )
            except Exception as exc:
                return _orphan_result(name, "skipped", reason=f"cannot verify orphan mtime: {exc}")

        if claim_orphan is not None:
            entry_id = name.rsplit("-", 1)[0]
            try:
                if not claim_orphan(entry_id):
                    return _orphan_result(
                        name, "skipped", reason="entry is still active in scratch.db"
                    )
            except Exception as exc:
                return _orphan_result(
                    name, "skipped", reason=f"cannot verify scratch.db state: {exc}"
                )

        bytes_freed = _unlink_tree_at_fd(
            orphan_fd, expected_dev=root_dev, defer_top_name=LEASE_FILENAME
        )
        try:
            os.rmdir(name, dir_fd=deleting_fd)
        except FileNotFoundError:
            return _orphan_result(name, "skipped", reason="orphan removed concurrently")
        return _orphan_result(name, "removed", bytes_freed=bytes_freed)
    finally:
        if lease_fd >= 0:
            os.close(lease_fd)
        os.close(orphan_fd)


def sweep_orphaned_deleting(
    root: Path,
    *,
    dry_run: bool = False,
    open_paths_fn: OpenPathsFn | None = None,
    target_names: set[str] | None = None,
    skip_entry_ids: set[str] | None = None,
    is_entry_active: Callable[[str], bool] | None = None,
    claim_orphan: Callable[[str], bool] | None = None,
    max_allowed_mtime_fn: Callable[[str], float | None] | None = None,
) -> list[dict[str, object]]:
    """Recover `.deleting/<staged>` directories left behind by interrupted runs."""
    if not root.exists() and not root.is_symlink():
        return []

    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    root_fd = open_dir_nofollow(root)
    deleting_fd = -1
    results: list[dict[str, object]] = []
    try:
        root_dev = os.fstat(root_fd).st_dev
        try:
            deleting_fd = open_dir_nofollow(DELETING_DIR_NAME, dir_fd=root_fd)
        except SafetyError:
            try:
                os.lstat(DELETING_DIR_NAME, dir_fd=root_fd)
            except FileNotFoundError:
                return []
            raise

        if os.fstat(deleting_fd).st_dev != root_dev:
            raise CrossDeviceError(f"{DELETING_DIR_NAME} is on a different filesystem")

        names = sorted(os.listdir(deleting_fd))
        if target_names is not None:
            names = [n for n in names if n in target_names]
        if not names:
            return []

        root_resolved = root.resolve(strict=True)
        initial_open_paths = (
            filter_open_paths_under(root_resolved, get_open_paths()) if dry_run else set()
        )

        for name in names:
            if (
                skip_entry_ids
                and STAGED_NAME_RE.fullmatch(name)
                and name.rsplit("-", 1)[0] in skip_entry_ids
            ):
                results.append(
                    _orphan_result(name, "skipped", reason="entry is still active in scratch.db")
                )
                continue
            results.append(
                _sweep_single_orphan(
                    name,
                    deleting_fd=deleting_fd,
                    root_dev=root_dev,
                    root_resolved=root_resolved,
                    dry_run=dry_run,
                    initial_open_paths=initial_open_paths,
                    get_open_paths=get_open_paths,
                    is_entry_active=is_entry_active,
                    claim_orphan=claim_orphan,
                    max_allowed_mtime_fn=max_allowed_mtime_fn,
                )
            )
    finally:
        if deleting_fd >= 0:
            os.close(deleting_fd)
        os.close(root_fd)

    return results


def safe_remove_tree_nofollow(
    parent_dir: Path,
    entry_name: str,
    *,
    open_paths_fn: OpenPathsFn | None = None,
    pre_open_paths: set[str] | None = None,
) -> int:
    """Safely remove `<parent_dir>/<entry_name>` using O_NOFOLLOW, atomic staging, and lsof.

    Refuses symlinks, path separators, `..`, cross-device mounts, directory swaps, or open
    file descriptors (pre- and post-rename with rollback). Never invokes `shutil.rmtree`.
    Returns total regular-file bytes removed.
    """
    if (
        not entry_name
        or entry_name in (".", "..")
        or "/" in entry_name
        or "\\" in entry_name
        or "\x00" in entry_name
    ):
        raise SafetyError(f"Invalid directory entry name: {entry_name!r}")

    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn
    parent_fd = open_dir_nofollow(parent_dir)
    target_fd = -1
    try:
        parent_dev = os.fstat(parent_fd).st_dev
        target_fd = open_dir_nofollow(entry_name, dir_fd=parent_fd)
        target_st = os.fstat(target_fd)
        if target_st.st_dev != parent_dev:
            raise CrossDeviceError(f"Directory {entry_name!r} is on a different filesystem")

        try:
            parent_resolved = parent_dir.resolve(strict=True)
            target_resolved = (parent_resolved / entry_name).resolve(strict=True)
            target_lstat = os.lstat(target_resolved)
        except OSError as exc:
            raise SafetyError(f"Target {entry_name!r} changed or vanished: {exc}") from exc

        if not target_resolved.is_relative_to(parent_resolved):
            raise SafetyError(f"Target {target_resolved} escaped parent {parent_resolved}")
        if target_lstat.st_ino != target_st.st_ino or target_lstat.st_dev != target_st.st_dev:
            raise SafetyError(f"Directory swap detected for {entry_name!r}")

        open_before = (
            filter_open_paths_under(parent_resolved, get_open_paths())
            if pre_open_paths is None
            else filter_open_paths_under(parent_resolved, pre_open_paths)
        )
        busy_before = has_open_fds_under(target_resolved, open_before)
        if busy_before:
            raise OpenFdError(
                f"Refusing to remove {entry_name!r}: "
                f"open file descriptors detected ({busy_before[0]})"
            )

        staged_name = f".safe-clean-deleting-{secrets.token_hex(8)}"
        try:
            os.rename(entry_name, staged_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise CrossDeviceError(
                    f"Cross-device rename refused for {entry_name!r}: {exc}"
                ) from exc
            raise SafetyError(f"Failed to stage {entry_name!r} for deletion: {exc}") from exc

        try:
            staged_st = os.lstat(staged_name, dir_fd=parent_fd)
        except OSError as exc:
            raise SafetyError(f"Failed to stat staged directory {staged_name!r}: {exc}") from exc
        if staged_st.st_ino != target_st.st_ino or staged_st.st_dev != target_st.st_dev:
            _try_safe_rollback_rename(
                staged_name, entry_name, deleting_fd=parent_fd, session_fd=parent_fd
            )
            raise SafetyError(
                f"Directory swap detected during staging for {entry_name!r}: "
                "staged inode differs from pinned directory"
            )

        staged_resolved = parent_resolved / staged_name
        try:
            open_after = filter_open_paths_under(parent_resolved, get_open_paths())
            busy_after = has_open_fds_under(staged_resolved, open_after) or has_open_fds_under(
                target_resolved, open_after
            )
        except SafetyError:
            _try_safe_rollback_rename(
                staged_name, entry_name, deleting_fd=parent_fd, session_fd=parent_fd
            )
            raise
        if busy_after:
            _try_safe_rollback_rename(
                staged_name, entry_name, deleting_fd=parent_fd, session_fd=parent_fd
            )
            raise OpenFdError(
                f"Refusing to remove {entry_name!r}: open file descriptors appeared "
                f"during staging ({busy_after[0]})"
            )

        bytes_freed = _unlink_tree_at_fd(target_fd, expected_dev=parent_dev)
        os.rmdir(staged_name, dir_fd=parent_fd)
        return bytes_freed
    finally:
        if target_fd >= 0:
            os.close(target_fd)
        os.close(parent_fd)
