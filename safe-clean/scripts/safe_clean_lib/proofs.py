"""Per-kind fail-closed proof verifiers and TOCTOU-safe apply executors for safe-clean."""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from safe_clean_lib.audit import append_audit_record
from safe_clean_lib.fs_safety import (
    DELETING_DIR_NAME,
    STAGED_NAME_RE,
    OpenPathsFn,
    SafetyError,
    filter_open_paths_under,
    has_open_fds_under,
    inspect_entry_lease,
    open_dir_nofollow,
    open_rel_dir_nofollow,
    safe_remove_scratch_dir,
    safe_remove_tree_nofollow,
    snapshot_open_paths,
    sweep_orphaned_deleting,
)
from safe_clean_lib.policy import Policy, PolicyError
from safe_clean_lib.registry import (
    DB_FILENAME,
    NotEligibleError,
    RegistryError,
    claim_gc_entry,
    claim_orphan_entry,
    connect_registry,
    default_scratch_root,
    default_state_dir,
    format_iso,
    get_entry,
    get_session_ended_at,
    list_active_entry_ids,
    list_gc_candidates,
    parse_iso,
    utc_now,
    validate_entry_id,
    validate_session_id,
)

BACKUP_REF_PREFIX = "refs/safe-clean/"
_BACKUP_REF_RE = re.compile(
    r"^refs/safe-clean/(?P<day>\d{4}-\d{2}-\d{2})/"
    r"(?:(?P<kind>branch|stash)/(?P<name>.+)|branch-dup/[0-9a-f]{8}/(?P<dup_name>.+))$"
)
_STASH_REF_RE = re.compile(r"^stash@\{\d+\}$")
_ZERO_OID = "0" * 40
_MAX_WALK_OPEN_FDS = 32
_DOCKER_SESSION_LABEL = "dev-guard.session"
_DOCKER_ANON_VOL_LABEL = "com.docker.volume.anonymous"
_DOCKER_HELPER_LABEL_KEY = "safe-clean.helper"
_DOCKER_HELPER_LABEL_VAL = "volume-empty-check"
_DOCKER_HELPER_IMAGE_REPOS: tuple[str, ...] = ("busybox", "alpine")
_DOCKER_VOLCHECK_BATCH_SIZE = 16
_DOCKER_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_UNSET_HELPER_IMAGE = object()
_DOCKER_NO_SUCH_CONTAINER_RE = re.compile(
    r"^(?:Error(?:\s+response\s+from\s+daemon)?:\s*)?No such (?:container|object):\s*(\S+)\s*$",
    re.IGNORECASE,
)
_INACTIVE_T3_SESSION_STATUSES = frozenset(
    {
        "",
        "idle",
        "stopped",
        "completed",
        "exited",
        "settled",
        "archived",
        "closed",
        "done",
        "error",
        "failed",
        "cancelled",
        "canceled",
    }
)
_STOPPED_DOCKER_STATUSES = frozenset({"exited", "dead", "created"})
# Ignored entries that block worktree removal even inside a disposable directory.
_PROTECTED_IGNORED_GLOBS: tuple[str, ...] = (
    ".git",
    ".git/",
    "hack/",
    ".env*",
    ".env*/",
    "*.key",
    "*.key/",
    "*_Conflict*",
    "*_Conflict*/",
)


def _is_nonempty_str(val: object) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_truthy_marker(val: object) -> bool:
    """Return True for any non-null, non-False, non-empty marker (including numeric epochs)."""
    if val is None or val is False:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    return True


def _container_is_definitely_stopped(raw_state: object) -> tuple[bool, str | None]:
    """Fail-closed container liveness check (rejects malformed State, Restarting, Paused)."""
    if not isinstance(raw_state, dict):
        return False, "container State missing or malformed (fail-closed)"
    if raw_state.get("Running") is not False:
        return False, "container is running or Running state unknown"
    if raw_state.get("Restarting", False):
        return False, "container is restarting"
    if raw_state.get("Paused", False):
        return False, "container is paused"
    status_val = raw_state.get("Status")
    if status_val is not None and str(status_val).lower() not in _STOPPED_DOCKER_STATUSES:
        return False, f"container status is {status_val!r} (not stopped)"
    return True, None


class ProofError(RuntimeError):
    """Base error for fail-closed proof verification and apply operations."""


class ProofWalkError(ProofError):
    """Raised when bounded O_NOFOLLOW directory walking hits a limit, symlink, or device change."""


@dataclass(frozen=True)
class ProofCandidate:
    kind: str
    target: str
    eligible: bool
    proof: str = ""
    skip_reason: str | None = None
    bytes_estimate: int = 0
    precondition: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_plan_item(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "proof": self.proof,
            "bytes_estimate": int(self.bytes_estimate),
            "precondition": dict(self.precondition),
            "warnings": list(self.warnings),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ApplyResult:
    kind: str
    target: str
    status: str  # "removed" | "skipped" | "failed"
    proof: str = ""
    bytes_freed: int = 0
    backup_ref: str | None = None
    skip_reason: str | None = None
    error: str | None = None


def default_t3_db_path() -> Path:
    return Path.home() / ".t3" / "userdata" / "statev2.sqlite"


def default_cache_root() -> Path:
    return Path.home() / ".cache"


def _run_cmd(
    argv: Sequence[str],
    *,
    timeout: float = 15.0,
    preserve_newlines: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        if preserve_newlines:
            raw = subprocess.run(
                list(argv),
                capture_output=True,
                text=False,
                timeout=timeout,
                check=False,
            )
            return subprocess.CompletedProcess(
                args=raw.args,
                returncode=raw.returncode,
                stdout=os.fsdecode(raw.stdout),
                stderr=os.fsdecode(raw.stderr),
            )
        return subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ProofError(f"Command failed ({argv[0]}): {exc}") from exc


def _open_walk_dir_nofollow(name: str | Path, *, dir_fd: int | None = None) -> int:
    return open_dir_nofollow(name, dir_fd=dir_fd, error_cls=ProofWalkError)


def _open_walk_rel_dir_nofollow(
    base_fd: int, rel_parts: Sequence[str], *, expected_dev: int
) -> int:
    return open_rel_dir_nofollow(
        base_fd,
        rel_parts,
        expected_dev=expected_dev,
        error_cls=ProofWalkError,
        cross_device_cls=ProofWalkError,
    )


def walk_size_and_max_mtime(
    root_path: Path,
    *,
    max_entries: int = 100_000,
    timeout_seconds: float = 5.0,
    reject_special: bool = False,
) -> tuple[int, float]:
    """Bounded O_NOFOLLOW walk computing total regular-file bytes and recursive max mtime.

    With `reject_special`, any FIFO, socket or device node raises `ProofWalkError`.
    """
    deadline = time.monotonic() + timeout_seconds
    root_fd = _open_walk_dir_nofollow(root_path)
    try:
        root_st = os.fstat(root_fd)
        expected_dev = root_st.st_dev
        max_mtime = root_st.st_mtime
        total_bytes = 0
        entries_seen = 0

        initial_names = os.listdir(root_fd)
        stack: list[list[object]] = [[[], root_fd, initial_names]]
        try:
            while stack:
                if time.monotonic() > deadline:
                    raise ProofWalkError(
                        f"Directory walk timed out after {timeout_seconds:.1f}s for {root_path}"
                    )
                frame = stack[-1]
                rel_parts: list[str] = frame[0]  # type: ignore[assignment]
                cur_fd: int | None = frame[1]  # type: ignore[assignment]
                remaining: list[str] = frame[2]  # type: ignore[assignment]

                if cur_fd is None:
                    cur_fd = _open_walk_rel_dir_nofollow(
                        root_fd, rel_parts, expected_dev=expected_dev
                    )
                    frame[1] = cur_fd

                if not remaining:
                    stack.pop()
                    if cur_fd != root_fd:
                        os.close(cur_fd)
                    continue

                name = remaining.pop()
                entries_seen += 1
                if entries_seen > max_entries:
                    raise ProofWalkError(
                        f"Directory walk exceeded {max_entries} entries for {root_path}"
                    )

                try:
                    st = os.lstat(name, dir_fd=cur_fd)
                except FileNotFoundError:
                    continue
                if st.st_mtime > max_mtime:
                    max_mtime = st.st_mtime

                if stat.S_ISDIR(st.st_mode):
                    child_fd = _open_walk_dir_nofollow(name, dir_fd=cur_fd)
                    try:
                        if os.fstat(child_fd).st_dev != expected_dev:
                            raise ProofWalkError(
                                f"Subdirectory {name!r} crosses filesystem boundary"
                            )
                        child_names = os.listdir(child_fd)
                    except Exception:
                        os.close(child_fd)
                        raise

                    open_frames = [f for f in stack[1:] if isinstance(f[1], int)]
                    if len(open_frames) >= _MAX_WALK_OPEN_FDS - 1:
                        evict = open_frames[0]
                        os.close(evict[1])  # type: ignore[arg-type]
                        evict[1] = None

                    stack.append([[*rel_parts, name], child_fd, child_names])
                elif stat.S_ISREG(st.st_mode):
                    total_bytes += st.st_size
                elif reject_special and not stat.S_ISLNK(st.st_mode):
                    raise ProofWalkError(f"special file: {'/'.join([*rel_parts, name])}")
        finally:
            for frame in stack:
                fd = frame[1]
                if isinstance(fd, int) and fd >= 0 and fd != root_fd:
                    os.close(fd)

        return total_bytes, max_mtime
    finally:
        os.close(root_fd)


def _match_path_segments(parts: Sequence[str], pat_parts: Sequence[str]) -> bool:
    """Match path segments element-wise so `*` never spans `/` boundaries."""
    return len(parts) == len(pat_parts) and all(
        fnmatch.fnmatchcase(seg, pat_seg) for seg, pat_seg in zip(parts, pat_parts, strict=True)
    )


def _matches_disposable_glob(
    rel_path: str, globs: Sequence[str], *, case_insensitive: bool = False
) -> bool:
    if case_insensitive:
        rel_path = rel_path.casefold()
        globs = [g.casefold() for g in globs]
    is_dir = rel_path.endswith("/")
    rel = rel_path.rstrip("/")
    if not rel:
        return False
    parts = rel.split("/")
    dir_parts = parts if is_dir else parts[:-1]
    leaf = PurePosixPath(rel).name
    for pattern in globs:
        if pattern.endswith("/"):
            dir_pat = pattern.rstrip("/")
            if "/" in dir_pat:
                pat_parts = dir_pat.split("/")
                pat_len = len(pat_parts)
                if (is_dir and _match_path_segments(parts, pat_parts)) or (
                    len(parts) > pat_len and _match_path_segments(parts[:pat_len], pat_parts)
                ):
                    return True
            else:
                if any(fnmatch.fnmatchcase(part, dir_pat) for part in dir_parts):
                    return True
        elif not is_dir:
            if "/" in pattern:
                if _match_path_segments(parts, pattern.split("/")):
                    return True
            else:
                if fnmatch.fnmatchcase(leaf, pattern):
                    return True
    return False


def _has_nested_disposable_glob(dir_rel: str, globs: Sequence[str]) -> bool:
    """Return True if any multi-segment glob targets entries inside `dir_rel`."""
    rel = dir_rel.rstrip("/")
    if not rel:
        return False
    rel_parts = rel.split("/")
    depth = len(rel_parts)
    for pattern in globs:
        pat_body = pattern.rstrip("/")
        if "/" not in pat_body:
            continue
        pat_parts = pat_body.split("/")
        if len(pat_parts) <= depth:
            continue
        if _match_path_segments(rel_parts, pat_parts[:depth]):
            return True
    return False


def _classify_ignored_child(
    parent_fd: int,
    cur_parts: tuple[str, ...],
    name: str,
    globs: Sequence[str],
) -> tuple[tuple[str, ...] | None, str | None]:
    """Classify one entry inside a collapsed ignored dir; return `(child_parts, error)`."""
    child_parts = (*cur_parts, name)
    child_rel = "/".join(child_parts)
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except OSError as exc:
        return None, f"cannot stat ignored entry {child_rel}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return None, f"unrecognized ignored symlink: {child_rel}"
    if stat.S_ISDIR(st.st_mode):
        child_dir_rel = f"{child_rel}/"
        if _matches_disposable_glob(child_dir_rel, _PROTECTED_IGNORED_GLOBS, case_insensitive=True):
            return None, f"unrecognized ignored file: {child_dir_rel} (protected)"
        if not _matches_disposable_glob(child_dir_rel, globs) and not _has_nested_disposable_glob(
            child_rel, globs
        ):
            return None, f"unrecognized ignored file: {child_dir_rel}"
        if len(child_parts) - 1 >= _MAX_WALK_OPEN_FDS:
            return None, f"ignored directory nesting exceeds depth limit: {child_dir_rel}"
        return child_parts, None
    if not stat.S_ISREG(st.st_mode):
        return None, f"unrecognized ignored non-regular file: {child_rel}"
    if _matches_disposable_glob(child_rel, _PROTECTED_IGNORED_GLOBS, case_insensitive=True):
        return None, f"unrecognized ignored file: {child_rel} (protected)"
    if not _matches_disposable_glob(child_rel, globs):
        return None, f"unrecognized ignored file: {child_rel}"
    return None, None


def _is_bare_git_repo_entries(names: Sequence[str]) -> bool:
    """Return True if a directory listing looks like a bare Git repository."""
    folded = {n.casefold() for n in names}
    return "head" in folded and "objects" in folded and "refs" in folded


def _verify_ignored_dir_allowlisted(
    root_real: Path,
    dir_rel: str,
    globs: Sequence[str],
    *,
    max_entries: int = 100_000,
    timeout_seconds: float = 5.0,
) -> tuple[bool, str | None]:
    """Safely verify every descendant of a collapsed ignored directory is disposable."""
    rel = dir_rel.rstrip("/")
    if not rel:
        return False, f"unrecognized ignored file: {dir_rel}"
    parts = tuple(rel.split("/"))
    if any(not p or p in (".", "..") for p in parts):
        return False, f"unrecognized ignored file: {dir_rel}"

    deadline = time.monotonic() + timeout_seconds
    try:
        root_fd = _open_walk_dir_nofollow(root_real)
    except ProofWalkError as exc:
        return False, f"cannot inspect ignored directory {dir_rel}: {exc}"

    stack: list[tuple[tuple[str, ...], int, list[str]]] = []
    count = 0
    try:
        try:
            root_dev = os.fstat(root_fd).st_dev
            start_fd = _open_walk_rel_dir_nofollow(root_fd, parts, expected_dev=root_dev)
            try:
                start_names = os.listdir(start_fd)
            except Exception:
                os.close(start_fd)
                raise
            if _is_bare_git_repo_entries(start_names):
                os.close(start_fd)
                return False, f"unrecognized ignored bare git repository: {dir_rel}"
            stack.append((parts, start_fd, start_names))
        except (ProofWalkError, OSError) as exc:
            return False, f"cannot inspect ignored directory {dir_rel}: {exc}"

        while stack:
            if time.monotonic() > deadline:
                return False, f"ignored directory scan timed out: {dir_rel}"
            cur_parts, cur_fd, remaining = stack[-1]
            if not remaining:
                stack.pop()
                os.close(cur_fd)
                continue
            name = remaining.pop()
            count += 1
            if count > max_entries:
                return False, f"ignored directory exceeds entry limit: {dir_rel}"
            if count % 256 == 0 and time.monotonic() > deadline:
                return False, f"ignored directory scan timed out: {dir_rel}"
            child_parts, err = _classify_ignored_child(cur_fd, cur_parts, name, globs)
            if err is not None:
                return False, err
            if child_parts is not None:
                child_dir_rel = "/".join(child_parts) + "/"
                try:
                    child_fd = _open_walk_dir_nofollow(name, dir_fd=cur_fd)
                    try:
                        if os.fstat(child_fd).st_dev != root_dev:
                            raise ProofWalkError("crosses filesystem boundary")
                        child_names = os.listdir(child_fd)
                        if _is_bare_git_repo_entries(child_names):
                            os.close(child_fd)
                            return (
                                False,
                                f"unrecognized ignored bare git repository: {child_dir_rel}",
                            )
                    except Exception:
                        os.close(child_fd)
                        raise
                except (ProofWalkError, OSError) as exc:
                    return False, f"cannot inspect ignored directory {child_dir_rel}: {exc}"
                stack.append((child_parts, child_fd, child_names))
    finally:
        for _, fd, _ in stack:
            os.close(fd)
        os.close(root_fd)

    return True, None


def _verify_ignored_file_allowlisted(
    root_real: Path,
    file_rel: str,
    globs: Sequence[str],
) -> tuple[bool, str | None]:
    """Safely verify an individually listed ignored path is a disposable regular file."""
    *parent, name = file_rel.split("/")
    parent_parts = tuple(parent)
    try:
        root_fd = _open_walk_dir_nofollow(root_real)
        try:
            parent_fd = _open_walk_rel_dir_nofollow(
                root_fd, parent_parts, expected_dev=os.fstat(root_fd).st_dev
            )
            try:
                child_parts, err = _classify_ignored_child(parent_fd, parent_parts, name, globs)
            finally:
                if parent_fd != root_fd:  # Same descriptor when the file is at the root.
                    os.close(parent_fd)
        finally:
            os.close(root_fd)
    except (ProofWalkError, OSError) as exc:
        return False, f"cannot inspect ignored file {file_rel}: {exc}"
    if child_parts is not None:
        return False, f"ignored file became a directory: {file_rel}"
    return err is None, err


def _is_ignored_path_allowlisted(
    root_real: Path,
    ignored_path: str,
    disposable_globs: Sequence[str],
) -> tuple[bool, str | None]:
    """Check whether an ignored path (or every entry in a collapsed dir) is disposable."""
    if _matches_disposable_glob(ignored_path, _PROTECTED_IGNORED_GLOBS, case_insensitive=True):
        return False, f"unrecognized ignored file: {ignored_path} (protected)"
    matched = _matches_disposable_glob(ignored_path, disposable_globs)
    if ignored_path.endswith("/") and (
        matched or _has_nested_disposable_glob(ignored_path, disposable_globs)
    ):
        return _verify_ignored_dir_allowlisted(root_real, ignored_path, disposable_globs)
    if matched:
        return _verify_ignored_file_allowlisted(root_real, ignored_path, disposable_globs)
    return False, f"unrecognized ignored file: {ignored_path}"


def _parse_worktree_porcelain(stdout: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "path": line[len("worktree ") :],
                "head": None,
                "branch": None,
                "detached": False,
                "locked": False,
                "prunable": False,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :]
            elif line.startswith("branch "):
                current["branch"] = line[len("branch ") :]
            elif line == "detached":
                current["detached"] = True
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = True
            elif line == "prunable" or line.startswith("prunable "):
                current["prunable"] = True
    if current is not None:
        entries.append(current)
    return entries


def resolve_main_repo_for_worktree(worktree_path: Path) -> Path | None:
    """Resolve the main repository worktree root for a given git worktree path."""
    try:
        proc = _run_cmd(
            ["git", "-C", str(worktree_path), "worktree", "list", "--porcelain"],
            timeout=10.0,
        )
    except ProofError:
        return None
    if proc.returncode != 0:
        return None
    entries = _parse_worktree_porcelain(proc.stdout)
    if not entries:
        return None
    return Path(os.path.realpath(entries[0]["path"]))


def _check_hidden_index_flags(repo_path: Path) -> tuple[bool, str | None]:
    """Fail closed if any tracked file has assume-unchanged (lowercase) or skip-worktree (S)."""
    proc = _run_cmd(
        ["git", "-C", str(repo_path), "ls-files", "-v", "-z"],
        preserve_newlines=True,
    )
    if proc.returncode != 0:
        return False, f"git ls-files -v failed: {proc.stderr.strip() or proc.returncode}"
    for rec in proc.stdout.split("\x00"):
        if not rec:
            continue
        if len(rec) < 2 or rec[1] != " ":
            return False, f"unexpected git ls-files entry: {rec[:40]}"
        tag, path = rec[0], rec[2:]
        if tag.islower():
            return (
                False,
                f"tracked file has assume-unchanged/skip-worktree flag ({tag}): {path}",
            )
        if tag == "S":
            target_path = repo_path / path
            if target_path.exists() or target_path.is_symlink():
                return (
                    False,
                    f"tracked file has assume-unchanged/skip-worktree flag ({tag}): {path}",
                )
    return True, None


def _check_uninitialized_submodule_empty(wt_real: Path, sub_rel: str) -> tuple[bool, str | None]:
    """Verify an uninitialized submodule path is absent or an empty real directory."""
    parts = tuple(p for p in sub_rel.split("/") if p)
    if not parts or any(p in (".", "..") for p in parts):
        return False, f"unparseable uninitialized submodule path: {sub_rel}"
    try:
        root_fd = _open_walk_dir_nofollow(wt_real)
    except ProofWalkError as exc:
        return False, f"cannot inspect uninitialized submodule {sub_rel}: {exc}"
    try:
        root_dev = os.fstat(root_fd).st_dev
        try:
            sub_fd = _open_walk_rel_dir_nofollow(root_fd, parts, expected_dev=root_dev)
        except ProofWalkError as exc:
            # Absent directory is safe; symlink/non-dir/unreadable fails closed.
            try:
                cur_fd = root_fd
                opened: list[int] = []
                try:
                    for seg in parts[:-1]:
                        nxt = _open_walk_dir_nofollow(seg, dir_fd=cur_fd)
                        opened.append(nxt)
                        cur_fd = nxt
                    os.lstat(parts[-1], dir_fd=cur_fd)
                except FileNotFoundError:
                    return True, None
                finally:
                    for fd in reversed(opened):
                        os.close(fd)
            except (ProofWalkError, OSError):
                pass
            return False, f"uninitialized submodule {sub_rel} cannot be inspected: {exc}"
        try:
            entries = os.listdir(sub_fd)
        except OSError as exc:
            return False, f"cannot list uninitialized submodule {sub_rel}: {exc}"
        finally:
            os.close(sub_fd)
        if entries:
            return False, f"uninitialized submodule {sub_rel} is non-empty"
        return True, None
    finally:
        os.close(root_fd)


def _check_submodules_clean_and_pushed(
    wt_real: Path,
    disposable_globs: Sequence[str],
) -> tuple[bool, str | None]:
    """Verify submodules (initialized and uninitialized) have no unpreserved user state."""
    gitmodules = wt_real / ".gitmodules"
    if not gitmodules.exists() and not gitmodules.is_symlink():
        return True, None

    proc = _run_cmd(["git", "-C", str(wt_real), "submodule", "status", "--recursive"])
    if proc.returncode != 0:
        return False, f"git submodule status failed: {proc.stderr.strip() or proc.returncode}"

    for raw_line in proc.stdout.splitlines():
        if not raw_line:
            continue
        if raw_line[0] == "-":
            parts = raw_line[1:].strip().split(" ", 1)
            if len(parts) < 2 or not parts[1].strip():
                return False, f"unparseable submodule status line: {raw_line.strip()}"
            sub_rel = parts[1].strip()
            ok, reason = _check_uninitialized_submodule_empty(wt_real, sub_rel)
            if not ok:
                return False, reason
            continue
        if raw_line[0] in ("+", "U"):
            return False, f"submodule has modified or conflicted commit: {raw_line.strip()}"
        parts = raw_line[1:].strip().split()
        if len(parts) < 2:
            return False, f"unparseable submodule status line: {raw_line.strip()}"
        sub_rel = parts[1]
        sub_path = wt_real / sub_rel
        sub_status = _run_cmd(
            [
                "git",
                "-C",
                str(sub_path),
                "status",
                "--porcelain=v2",
                "--untracked-files=all",
                "--ignored=matching",
                "--ignore-submodules=none",
                "-z",
            ],
            preserve_newlines=True,
        )
        if sub_status.returncode != 0:
            return False, f"submodule {sub_rel} git status failed"
        for rec in sub_status.stdout.split("\x00"):
            if not rec:
                continue
            if rec.startswith("! "):
                ok, reason = _is_ignored_path_allowlisted(sub_path, rec[2:], disposable_globs)
                if not ok:
                    return False, f"submodule {sub_rel} has {reason}"
            else:
                return False, f"submodule {sub_rel} has uncommitted or untracked changes"

        flags_ok, flags_reason = _check_hidden_index_flags(sub_path)
        if not flags_ok:
            return False, f"submodule {sub_rel}: {flags_reason}"

        head_proc = _run_cmd(["git", "-C", str(sub_path), "rev-parse", "--verify", "HEAD"])
        if head_proc.returncode != 0:
            return False, f"submodule {sub_rel} cannot resolve HEAD"
        sub_head = head_proc.stdout.strip()
        rem_proc = _run_cmd(["git", "-C", str(sub_path), "branch", "-r", "--contains", sub_head])
        if rem_proc.returncode != 0 or not any(
            line.strip() for line in rem_proc.stdout.splitlines()
        ):
            return False, f"submodule {sub_rel} has unpushed commits ({sub_head[:12]})"
    return True, None


def _check_git_status_clean_and_allowlisted(
    wt_real: Path,
    disposable_globs: Sequence[str],
) -> tuple[bool, str | None]:
    proc = _run_cmd(
        [
            "git",
            "-C",
            str(wt_real),
            "status",
            "--porcelain=v2",
            "--untracked-files=all",
            "--ignored=matching",
            "--ignore-submodules=none",
            "-z",
        ],
        preserve_newlines=True,
    )
    if proc.returncode != 0:
        return False, f"git status failed: {proc.stderr.strip() or proc.returncode}"

    tokens = proc.stdout.split("\x00")
    idx = 0
    while idx < len(tokens):
        rec = tokens[idx]
        idx += 1
        if not rec:
            continue
        if rec.startswith("2 "):
            # Rename/copy record consumes an additional NUL-terminated original path token.
            idx += 1
            return False, "uncommitted changes present"
        if rec.startswith(("1 ", "u ")):
            return False, "uncommitted changes present"
        if rec.startswith("? "):
            return False, f"untracked file present: {rec[2:]}"
        if rec.startswith("! "):
            ignored_path = rec[2:]
            ok, reason = _is_ignored_path_allowlisted(wt_real, ignored_path, disposable_globs)
            if not ok:
                return False, reason
        else:
            return False, f"unexpected git status entry: {rec[:40]}"

    flags_ok, flags_reason = _check_hidden_index_flags(wt_real)
    if not flags_ok:
        return False, flags_reason

    return _check_submodules_clean_and_pushed(wt_real, disposable_globs)


def _load_t3_active_worktrees(
    t3_db_path: Path,
) -> tuple[dict[str, list[str]], str | None]:
    """Snapshot active/unsettled T3 thread IDs per canonical worktreePath (fail-closed)."""
    if not t3_db_path.exists() and not t3_db_path.is_symlink():
        if t3_db_path.parent.exists():
            return (
                {},
                f"T3 state DB missing under existing directory {t3_db_path.parent} (fail-closed)",
            )
        return {}, None

    uri = f"file:{t3_db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        return {}, f"T3 state DB error (fail-closed): {exc}"

    conn.row_factory = sqlite3.Row
    active_by_wt: dict[str, list[str]] = {}
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        cursor = conn.execute(
            """
            SELECT thread_id, archived_at, deleted_at, payload_json
            FROM orchestration_v2_projection_threads
            """
        )
        for row in cursor:
            tid = str(row["thread_id"])
            raw_payload = row["payload_json"]
            if not isinstance(raw_payload, str):
                return {}, f"T3 thread {tid} has non-string payload_json (fail-closed)"
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError as exc:
                return {}, f"T3 thread {tid} has malformed payload_json (fail-closed): {exc}"
            if not isinstance(payload, dict):
                return {}, f"T3 thread {tid} payload_json is not a JSON object (fail-closed)"

            wt_field = payload.get("worktreePath")
            if not _is_nonempty_str(wt_field):
                continue

            archived = _is_nonempty_str(row["archived_at"])
            deleted = _is_nonempty_str(row["deleted_at"])
            settled = _is_nonempty_str(payload.get("settledAt"))
            unsettled = _is_truthy_marker(payload.get("unsettledAt"))
            session_obj = payload.get("session")
            session_active = False
            if isinstance(session_obj, dict) and "status" in session_obj:
                raw_status = session_obj.get("status")
                if raw_status is not None:
                    session_active = str(raw_status).strip().lower() not in (
                        _INACTIVE_T3_SESSION_STATUSES
                    )
            if not archived and not deleted and (not settled or unsettled or session_active):
                # Resolve realpath only for active/unsettled rows (avoids syscalls on history).
                candidate_real = os.path.realpath(os.path.expanduser(str(wt_field)))
                active_by_wt.setdefault(candidate_real, []).append(tid)
    except sqlite3.Error as exc:
        return {}, f"T3 state DB query error (fail-closed): {exc}"
    finally:
        conn.close()

    return active_by_wt, None


def _check_t3_worktree_unbound(
    wt_real: Path,
    t3_db_path: Path,
    *,
    exclude_thread_id: str | None = None,
    t3_snapshot: tuple[dict[str, list[str]], str | None] | None = None,
) -> tuple[bool, str | None]:
    """Fail-closed check against T3 statev2.sqlite orchestration_v2_projection_threads."""
    active_by_wt, db_error = (
        _load_t3_active_worktrees(t3_db_path) if t3_snapshot is None else t3_snapshot
    )
    if db_error is not None:
        return False, db_error
    for tid in active_by_wt.get(str(wt_real), ()):
        if exclude_thread_id is not None and tid == exclude_thread_id:
            continue
        return False, f"bound to active/unsettled T3 thread {tid}"
    return True, None


def _is_under_synology_root(target_real: Path, synology_roots: Sequence[str]) -> bool:
    for raw_root in synology_roots:
        expanded = Path(os.path.realpath(os.path.expanduser(raw_root)))
        if target_real == expanded or target_real.is_relative_to(expanded):
            return True
    return False


# ---------------------------------------------------------------------------
# 1. Worktrees
# ---------------------------------------------------------------------------


def prove_worktree(
    worktree_path: Path,
    policy: Policy,
    *,
    open_paths: set[str],
    t3_db_path: Path | None = None,
    idle_hours: int | None = None,
    exclude_thread_id: str | None = None,
    cwd: Path | None = None,
    now_epoch: float | None = None,
    wt_entries: list[dict[str, Any]] | None = None,
    t3_snapshot: tuple[dict[str, list[str]], str | None] | None = None,
) -> ProofCandidate:
    """Verify every fail-closed proof condition for removing a git worktree."""
    target_str = str(worktree_path)
    try:
        st = os.lstat(worktree_path)
    except OSError as exc:
        return ProofCandidate(
            "worktree", target_str, False, skip_reason=f"path inaccessible: {exc}"
        )
    if stat.S_ISLNK(st.st_mode):
        return ProofCandidate(
            "worktree", target_str, False, skip_reason="worktree path is a symlink"
        )
    if not stat.S_ISDIR(st.st_mode):
        return ProofCandidate("worktree", target_str, False, skip_reason="path is not a directory")

    wt_real = Path(os.path.realpath(worktree_path))
    target_str = str(wt_real)

    cwd_real = Path(os.path.realpath(Path.cwd() if cwd is None else cwd))
    if cwd_real == wt_real or cwd_real.is_relative_to(wt_real):
        return ProofCandidate(
            "worktree",
            target_str,
            False,
            skip_reason="current working directory is inside worktree",
        )

    try:
        top_proc = _run_cmd(["git", "-C", target_str, "rev-parse", "--show-toplevel"])
    except ProofError as exc:
        return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))
    if top_proc.returncode != 0:
        return ProofCandidate("worktree", target_str, False, skip_reason="not a git worktree")
    if Path(os.path.realpath(top_proc.stdout.strip())) != wt_real:
        return ProofCandidate(
            "worktree", target_str, False, skip_reason="path is not a git worktree root"
        )

    if wt_entries is None:
        try:
            wt_list_proc = _run_cmd(["git", "-C", target_str, "worktree", "list", "--porcelain"])
        except ProofError as exc:
            return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))
        if wt_list_proc.returncode != 0:
            return ProofCandidate(
                "worktree",
                target_str,
                False,
                skip_reason=f"git worktree list failed: {wt_list_proc.stderr.strip()}",
            )
        wt_entries = _parse_worktree_porcelain(wt_list_proc.stdout)
    if not wt_entries:
        return ProofCandidate("worktree", target_str, False, skip_reason="empty git worktree list")

    main_real = Path(os.path.realpath(wt_entries[0]["path"]))
    if wt_real == main_real:
        return ProofCandidate("worktree", target_str, False, skip_reason="is the main worktree")

    matched: dict[str, Any] | None = None
    for entry in wt_entries:
        if Path(os.path.realpath(entry["path"])) == wt_real:
            matched = entry
            break
    if matched is None:
        return ProofCandidate(
            "worktree", target_str, False, skip_reason="not registered in git worktree list"
        )
    if matched["locked"]:
        return ProofCandidate("worktree", target_str, False, skip_reason="worktree is locked")

    # Step 2: clean working tree + allowlisted ignored files only + clean/pushed submodules.
    try:
        is_clean, dirty_reason = _check_git_status_clean_and_allowlisted(
            wt_real, policy.disposable_ignored_globs
        )
    except ProofError as exc:
        return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))
    if not is_clean:
        return ProofCandidate("worktree", target_str, False, skip_reason=dirty_reason)

    # Step 3: zero unpushed commits (verify @{upstream} is a remote-tracking ref).
    head_sha = matched.get("head") if isinstance(matched.get("head"), str) else ""
    if not head_sha:
        try:
            head_proc = _run_cmd(["git", "-C", target_str, "rev-parse", "--verify", "HEAD"])
        except ProofError as exc:
            return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))
        if head_proc.returncode != 0:
            return ProofCandidate("worktree", target_str, False, skip_reason="cannot resolve HEAD")
        head_sha = head_proc.stdout.strip()

    branch_ref: str | None = matched.get("branch")
    branch_name = (
        branch_ref[len("refs/heads/") :]
        if isinstance(branch_ref, str) and branch_ref.startswith("refs/heads/")
        else None
    )

    pushed = False
    if branch_name is not None:
        try:
            sym_up = _run_cmd(
                ["git", "-C", target_str, "rev-parse", "--symbolic-full-name", "@{upstream}"]
            )
            if sym_up.returncode == 0 and sym_up.stdout.strip().startswith("refs/remotes/"):
                up_proc = _run_cmd(
                    ["git", "-C", target_str, "rev-list", "--count", "@{upstream}..HEAD"]
                )
                if up_proc.returncode == 0 and up_proc.stdout.strip() == "0":
                    pushed = True
        except ProofError:
            pushed = False
    if not pushed:
        try:
            rem_proc = _run_cmd(["git", "-C", target_str, "branch", "-r", "--contains", head_sha])
            if rem_proc.returncode == 0 and any(
                line.strip() for line in rem_proc.stdout.splitlines()
            ):
                pushed = True
        except ProofError as exc:
            return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))
    if not pushed:
        reason = (
            "detached HEAD not contained in any remote branch"
            if branch_name is None
            else "unpushed commits (no remote branch contains HEAD)"
        )
        return ProofCandidate("worktree", target_str, False, skip_reason=reason)

    # Step 4: not bound to an active/unsettled T3 thread.
    resolved_t3_db = default_t3_db_path() if t3_db_path is None else t3_db_path
    unbound, t3_reason = _check_t3_worktree_unbound(
        wt_real,
        resolved_t3_db,
        exclude_thread_id=exclude_thread_id,
        t3_snapshot=t3_snapshot,
    )
    if not unbound:
        return ProofCandidate("worktree", target_str, False, skip_reason=t3_reason)

    # Step 5: zero open file handles.
    busy = has_open_fds_under(wt_real, open_paths)
    if busy:
        return ProofCandidate(
            "worktree", target_str, False, skip_reason=f"open file descriptors detected ({busy[0]})"
        )

    # Step 6: idle age & bounded sizing (future mtimes fail closed).
    try:
        # Git status never lists special files, so this walk is what blocks them.
        bytes_est, max_mtime = walk_size_and_max_mtime(wt_real, reject_special=True)
    except ProofWalkError as exc:
        return ProofCandidate("worktree", target_str, False, skip_reason=str(exc))

    now_ts = time.time() if now_epoch is None else now_epoch
    if max_mtime > now_ts:
        return ProofCandidate(
            "worktree",
            target_str,
            False,
            skip_reason="future mtime detected (clock skew or sync in progress)",
        )
    req_idle_hours = policy.worktree_idle_hours if idle_hours is None else idle_hours
    if req_idle_hours > 0 and (now_ts - max_mtime) < req_idle_hours * 3600:
        return ProofCandidate(
            "worktree",
            target_str,
            False,
            skip_reason=f"worktree modified within last {req_idle_hours}h",
        )

    warnings: list[str] = []
    synology_synced = _is_under_synology_root(wt_real, policy.synology_sync_roots)
    if synology_synced:
        warnings.append(
            "synology_synced: deletion propagates to NAS and is not recoverable from Recycle Bin"
        )

    return ProofCandidate(
        kind="worktree",
        target=target_str,
        eligible=True,
        proof=f"clean, pushed ({head_sha[:12]}), no active T3 thread, 0 open FDs",
        bytes_estimate=bytes_est,
        precondition={
            "canonical_path": target_str,
            "main_repo": str(main_real),
            "head_sha": head_sha,
            "branch": branch_name,
            "max_mtime": max_mtime,
        },
        warnings=tuple(warnings),
        metadata={
            "main_repo": str(main_real),
            "head_sha": head_sha,
            "branch": branch_name,
            "synology_synced": synology_synced,
        },
    )


def discover_worktrees(
    repo_path: Path,
    policy: Policy,
    *,
    open_paths: set[str],
    t3_db_path: Path | None = None,
    cwd: Path | None = None,
    now_epoch: float | None = None,
) -> list[ProofCandidate]:
    """List and evaluate all non-main worktrees registered under `repo_path`."""
    proc = _run_cmd(["git", "-C", str(repo_path), "worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        raise ProofError(f"git worktree list failed for {repo_path}: {proc.stderr.strip()}")
    entries = _parse_worktree_porcelain(proc.stdout)
    resolved_t3_db = default_t3_db_path() if t3_db_path is None else t3_db_path
    t3_snapshot = _load_t3_active_worktrees(resolved_t3_db)
    results: list[ProofCandidate] = []
    for entry in entries[1:]:
        results.append(
            prove_worktree(
                Path(entry["path"]),
                policy,
                open_paths=open_paths,
                t3_db_path=resolved_t3_db,
                cwd=cwd,
                now_epoch=now_epoch,
                wt_entries=entries,
                t3_snapshot=t3_snapshot,
            )
        )
    return results


def apply_worktree_delete(
    plan_item: dict[str, Any],
    policy: Policy,
    *,
    run_id: str,
    state_dir: Path | None = None,
    t3_db_path: Path | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    idle_hours: int | None = None,
    exclude_thread_id: str | None = None,
    cwd: Path | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> ApplyResult:
    """Re-verify worktree proof right before `git worktree remove` (never `--force`)."""
    pre = plan_item.get("precondition", {})
    wt_path = Path(str(pre.get("canonical_path") or plan_item["target"]))
    expected_head = str(pre.get("head_sha", ""))
    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn

    try:
        fresh_open = get_open_paths()
    except SafetyError as exc:
        return ApplyResult("worktree", str(wt_path), "skipped", skip_reason=str(exc))

    recheck = prove_worktree(
        wt_path,
        policy,
        open_paths=fresh_open,
        t3_db_path=t3_db_path,
        idle_hours=idle_hours,
        exclude_thread_id=exclude_thread_id,
        cwd=cwd,
        now_epoch=now_epoch,
    )
    if not recheck.eligible:
        return ApplyResult(
            "worktree",
            str(wt_path),
            "skipped",
            skip_reason=f"pre-apply re-verification failed: {recheck.skip_reason}",
        )
    if expected_head and recheck.precondition.get("head_sha") != expected_head:
        return ApplyResult(
            "worktree",
            str(wt_path),
            "skipped",
            skip_reason="HEAD SHA changed since dry-run",
        )

    main_repo = str(recheck.precondition["main_repo"])
    proof_note = (
        f"{recheck.proof}; branch={recheck.precondition.get('branch') or 'detached'} "
        f"head={recheck.precondition.get('head_sha')}"
    )

    # Stage aside in the same parent directory before removing so a file created at the
    # original path between pre-check and `git worktree remove` cannot be deleted.
    staged_path = Path(recheck.target).parent / f".safe-clean-wt-{secrets.token_hex(8)}"
    if staged_path.exists() or staged_path.is_symlink():
        return ApplyResult(
            "worktree",
            recheck.target,
            "skipped",
            proof=proof_note,
            skip_reason="worktree staging name collision",
        )
    move_proc = _run_cmd(
        ["git", "-C", main_repo, "worktree", "move", "--", recheck.target, str(staged_path)]
    )
    if move_proc.returncode != 0:
        err = move_proc.stderr.strip() or f"git worktree move exited {move_proc.returncode}"
        return ApplyResult(
            "worktree",
            recheck.target,
            "skipped",
            proof=proof_note,
            skip_reason=f"cannot stage worktree for safe removal: {err}",
        )

    def _try_rollback_worktree() -> bool:
        target_p = Path(recheck.target)
        # Refuse if target was recreated; `git worktree move` would nest staged_path inside it.
        if target_p.exists() or target_p.is_symlink():
            return False
        try:
            rb = _run_cmd(
                [
                    "git",
                    "-C",
                    main_repo,
                    "worktree",
                    "move",
                    "--",
                    str(staged_path),
                    recheck.target,
                ]
            )
            return rb.returncode == 0
        except ProofError:
            return False

    def _rollback_staged_worktree(reason: str) -> ApplyResult:
        if _try_rollback_worktree():
            return ApplyResult(
                "worktree",
                recheck.target,
                "skipped",
                proof=proof_note,
                skip_reason=f"post-stage re-verification failed (restored): {reason}",
            )
        return ApplyResult(
            "worktree",
            recheck.target,
            "skipped",
            proof=proof_note,
            skip_reason=f"post-stage re-verification failed (kept at {staged_path}): {reason}",
        )

    try:
        try:
            post_open = get_open_paths()
        except SafetyError as exc:
            return _rollback_staged_worktree(str(exc))

        staged_recheck = prove_worktree(
            staged_path,
            policy,
            open_paths=post_open,
            t3_db_path=t3_db_path,
            idle_hours=0,
            exclude_thread_id=exclude_thread_id,
            cwd=cwd,
            now_epoch=now_epoch,
        )
        if not staged_recheck.eligible:
            return _rollback_staged_worktree(
                staged_recheck.skip_reason or "worktree no longer clean"
            )
        if expected_head and staged_recheck.precondition.get("head_sha") != expected_head:
            return _rollback_staged_worktree("HEAD SHA changed during staging")

        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="worktree",
            target=recheck.target,
            status="pending",
            bytes_freed=0,
            proof=proof_note,
            now=now,
        )
    except BaseException:
        _try_rollback_worktree()
        raise

    def _restore_on_remove_failure(err_msg: str) -> str:
        if _try_rollback_worktree():
            return f"{err_msg} (restored to {recheck.target})"
        return f"{err_msg} (staged copy kept at {staged_path})"

    try:
        rm_proc = _run_cmd(
            ["git", "-C", main_repo, "worktree", "remove", "--", staged_recheck.target]
        )
        if rm_proc.returncode != 0:
            err = _restore_on_remove_failure(
                rm_proc.stderr.strip() or f"git worktree remove exited {rm_proc.returncode}"
            )
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="worktree",
                target=recheck.target,
                status="failed",
                proof=proof_note,
                error=err,
                now=now,
            )
            return ApplyResult("worktree", recheck.target, "failed", proof=proof_note, error=err)
    except ProofError as exc:
        err = _restore_on_remove_failure(str(exc))
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="worktree",
            target=recheck.target,
            status="failed",
            proof=proof_note,
            error=err,
            now=now,
        )
        return ApplyResult("worktree", recheck.target, "failed", proof=proof_note, error=err)

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="worktree",
        target=recheck.target,
        status="deleted",
        bytes_freed=recheck.bytes_estimate,
        proof=proof_note,
        now=now,
    )
    return ApplyResult(
        "worktree",
        recheck.target,
        "removed",
        proof=proof_note,
        bytes_freed=recheck.bytes_estimate,
    )


# ---------------------------------------------------------------------------
# 2. Local Branches, Backup Refs, Restore, Expiry
# ---------------------------------------------------------------------------


def _resolve_base_ref(repo_real: Path, base_ref: str | None) -> str | None:
    if base_ref is not None:
        if not base_ref or base_ref.startswith("-"):
            return None
        proc = _run_cmd(
            ["git", "-C", str(repo_real), "rev-parse", "--verify", "--end-of-options", base_ref]
        )
        return base_ref if proc.returncode == 0 else None

    sym = _run_cmd(
        ["git", "-C", str(repo_real), "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"]
    )
    if sym.returncode == 0:
        ref = sym.stdout.strip()
        if (
            ref.startswith("refs/remotes/")
            and _run_cmd(
                [
                    "git",
                    "-C",
                    str(repo_real),
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    ref,
                ]
            ).returncode
            == 0
        ):
            return ref

    for candidate in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        if (
            _run_cmd(
                [
                    "git",
                    "-C",
                    str(repo_real),
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    candidate,
                ]
            ).returncode
            == 0
        ):
            return candidate
    return None


def _checked_out_branches(repo_real: Path) -> set[str]:
    proc = _run_cmd(["git", "-C", str(repo_real), "worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        raise ProofError(f"git worktree list failed: {proc.stderr.strip()}")
    checked_out: set[str] = set()
    for entry in _parse_worktree_porcelain(proc.stdout):
        branch_ref = entry.get("branch")
        if isinstance(branch_ref, str) and branch_ref.startswith("refs/heads/"):
            checked_out.add(branch_ref[len("refs/heads/") :])
    return checked_out


def _branch_latest_timestamp(repo_real: Path, branch_name: str) -> float | None:
    ts_values: list[float] = []
    commit_proc = _run_cmd(
        ["git", "-C", str(repo_real), "show", "-s", "--format=%ct", f"refs/heads/{branch_name}"]
    )
    if commit_proc.returncode != 0:
        return None
    try:
        ts_values.append(float(commit_proc.stdout.strip()))
    except ValueError:
        return None

    # Use `--date=unix --format=%gd` so we read the actual reflog creation timestamp
    # (`<branch>@{<epoch>}`), not the commit's committer date (`%ct`).
    reflog_proc = _run_cmd(
        [
            "git",
            "-C",
            str(repo_real),
            "reflog",
            "show",
            "-n",
            "1",
            "--date=unix",
            "--format=%gd",
            f"refs/heads/{branch_name}",
        ]
    )
    if reflog_proc.returncode == 0 and reflog_proc.stdout.strip():
        epoch_match = re.search(r"@\{(\d+)\}", reflog_proc.stdout.strip())
        if epoch_match:
            with contextlib.suppress(ValueError):
                ts_values.append(float(epoch_match.group(1)))

    # Fallback: loose ref file mtime catches freshly created refs even if reflogs are disabled.
    git_dir_proc = _run_cmd(["git", "-C", str(repo_real), "rev-parse", "--git-common-dir"])
    if git_dir_proc.returncode == 0 and git_dir_proc.stdout.strip():
        common_dir = Path(git_dir_proc.stdout.strip())
        if not common_dir.is_absolute():
            common_dir = repo_real / common_dir
        loose_ref = common_dir / "refs" / "heads" / branch_name
        with contextlib.suppress(OSError):
            ts_values.append(os.lstat(loose_ref).st_mtime)

    return max(ts_values)


def prove_branch(
    repo_path: Path,
    branch_name: str,
    policy: Policy,
    *,
    base_ref: str | None = None,
    now_epoch: float | None = None,
    checked_out: set[str] | None = None,
    branch_oid: str | None = None,
    resolved_base_info: tuple[str, str, str] | None = None,
) -> ProofCandidate:
    """Verify a local branch is safe to delete with backup ref and CAS."""
    repo_real = Path(os.path.realpath(repo_path))

    for pat in policy.protected_branch_patterns:
        if fnmatch.fnmatchcase(branch_name, pat):
            return ProofCandidate(
                "branch",
                branch_name,
                False,
                skip_reason=f"matches protected_branch_patterns ({pat})",
            )

    if checked_out is None:
        try:
            checked_out = _checked_out_branches(repo_real)
        except ProofError as exc:
            return ProofCandidate("branch", branch_name, False, skip_reason=str(exc))
    if branch_name in checked_out:
        return ProofCandidate(
            "branch", branch_name, False, skip_reason="branch is checked out in a worktree"
        )

    if branch_oid is None:
        oid_proc = _run_cmd(
            ["git", "-C", str(repo_real), "rev-parse", "--verify", f"refs/heads/{branch_name}"]
        )
        if oid_proc.returncode != 0:
            return ProofCandidate("branch", branch_name, False, skip_reason="branch does not exist")
        branch_oid = oid_proc.stdout.strip()

    if resolved_base_info is not None:
        resolved_base, base_oid, base_tree = resolved_base_info
    else:
        resolved_base = _resolve_base_ref(repo_real, base_ref)
        if resolved_base is None:
            return ProofCandidate(
                "branch",
                branch_name,
                False,
                skip_reason="no verified remote-tracking base ref found",
            )
        base_oid_proc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "rev-parse",
                "--verify",
                "--end-of-options",
                resolved_base,
            ]
        )
        base_tree_proc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{resolved_base}^{{tree}}",
            ]
        )
        if base_oid_proc.returncode != 0 or base_tree_proc.returncode != 0:
            return ProofCandidate(
                "branch", branch_name, False, skip_reason="cannot resolve base or branch tree"
            )
        base_oid = base_oid_proc.stdout.strip()
        base_tree = base_tree_proc.stdout.strip()

    branch_tree_proc = _run_cmd(
        ["git", "-C", str(repo_real), "rev-parse", "--verify", f"refs/heads/{branch_name}^{{tree}}"]
    )
    if branch_tree_proc.returncode != 0:
        return ProofCandidate(
            "branch", branch_name, False, skip_reason="cannot resolve base or branch tree"
        )
    branch_tree = branch_tree_proc.stdout.strip()

    merge_proof: str | None = None
    anc_proc = _run_cmd(
        [
            "git",
            "-C",
            str(repo_real),
            "merge-base",
            "--is-ancestor",
            "--",
            f"refs/heads/{branch_name}",
            resolved_base,
        ]
    )
    if anc_proc.returncode == 0:
        merge_proof = f"ancestor of {resolved_base}"
    else:
        mt_proc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "merge-tree",
                "--write-tree",
                "--no-messages",
                "--",
                resolved_base,
                f"refs/heads/{branch_name}",
            ]
        )
        if mt_proc.returncode == 0:
            merged_tree = mt_proc.stdout.splitlines()[0].strip() if mt_proc.stdout.strip() else ""
            if merged_tree == base_tree:
                merge_proof = f"squash-merged into {resolved_base} (merge-tree identical)"

    if merge_proof is None:
        return ProofCandidate(
            "branch",
            branch_name,
            False,
            skip_reason=f"branch has unmerged changes relative to {resolved_base}",
        )

    # Guard against deleting brand-new 0-commit or empty-commit branches cut from base
    # (including when origin/main has since advanced past the branch's creation commit):
    # - 0-commit branch on base or on base's first-parent history
    # - empty-commit branch: base tip is an ancestor of branch AND tree is identical to base
    is_zero_or_empty_on_base = branch_oid == base_oid
    if not is_zero_or_empty_on_base and anc_proc.returncode == 0:
        fp_proc = _run_cmd(
            ["git", "-C", str(repo_real), "rev-list", "--first-parent", "-n", "200", resolved_base]
        )
        if fp_proc.returncode == 0 and branch_oid in fp_proc.stdout.splitlines():
            is_zero_or_empty_on_base = True
    if not is_zero_or_empty_on_base and branch_tree == base_tree:
        base_is_anc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "merge-base",
                "--is-ancestor",
                "--",
                resolved_base,
                f"refs/heads/{branch_name}",
            ]
        )
        is_zero_or_empty_on_base = base_is_anc.returncode == 0

    if is_zero_or_empty_on_base:
        now_ts = time.time() if now_epoch is None else now_epoch
        latest_ts = _branch_latest_timestamp(repo_real, branch_name)
        if latest_ts is None or latest_ts > now_ts:
            return ProofCandidate(
                "branch", branch_name, False, skip_reason="cannot verify 0-commit branch age"
            )
        if (now_ts - latest_ts) < policy.branch_idle_hours * 3600:
            return ProofCandidate(
                "branch",
                branch_name,
                False,
                skip_reason=f"0-commit/empty branch newer than {policy.branch_idle_hours}h",
            )

    return ProofCandidate(
        kind="branch",
        target=branch_name,
        eligible=True,
        proof=f"{merge_proof} ({branch_oid[:12]})",
        precondition={
            "repo_path": str(repo_real),
            "branch": branch_name,
            "expected_oid": branch_oid,
            "base_ref": resolved_base,
        },
        metadata={
            "repo_path": str(repo_real),
            "expected_oid": branch_oid,
            "base_ref": resolved_base,
        },
    )


def discover_branches(
    repo_path: Path,
    policy: Policy,
    *,
    base_ref: str | None = None,
    now_epoch: float | None = None,
) -> list[ProofCandidate]:
    repo_real = Path(os.path.realpath(repo_path))
    proc = _run_cmd(
        [
            "git",
            "-C",
            str(repo_real),
            "for-each-ref",
            "--format=%(refname:short)\t%(objectname)",
            "refs/heads/",
        ]
    )
    if proc.returncode != 0:
        raise ProofError(f"git for-each-ref failed for {repo_real}: {proc.stderr.strip()}")

    checked_out = _checked_out_branches(repo_real)
    resolved_base_info: tuple[str, str, str] | None = None
    resolved_base = _resolve_base_ref(repo_real, base_ref)
    if resolved_base is not None:
        base_oid_proc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "rev-parse",
                "--verify",
                "--end-of-options",
                resolved_base,
            ]
        )
        base_tree_proc = _run_cmd(
            [
                "git",
                "-C",
                str(repo_real),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{resolved_base}^{{tree}}",
            ]
        )
        if base_oid_proc.returncode == 0 and base_tree_proc.returncode == 0:
            resolved_base_info = (
                resolved_base,
                base_oid_proc.stdout.strip(),
                base_tree_proc.stdout.strip(),
            )

    results: list[ProofCandidate] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        name = parts[0].strip()
        oid = parts[1].strip() if len(parts) == 2 and parts[1].strip() else None
        if not name:
            continue
        results.append(
            prove_branch(
                repo_real,
                name,
                policy,
                base_ref=base_ref,
                now_epoch=now_epoch,
                checked_out=checked_out,
                branch_oid=oid,
                resolved_base_info=resolved_base_info,
            )
        )
    return results


def _choose_backup_ref(
    repo_real: Path,
    *,
    kind: str,
    name: str,
    expected_oid: str,
    now_dt: datetime,
) -> str:
    day_str = now_dt.strftime("%Y-%m-%d")
    candidate = f"{BACKUP_REF_PREFIX}{day_str}/{kind}/{name}"
    fmt = _run_cmd(["git", "-C", str(repo_real), "check-ref-format", candidate])
    if fmt.returncode != 0:
        safe_name = re.sub(r"[^A-Za-z0-9._/-]+", "-", name).strip("/") or "unnamed"
        candidate = f"{BACKUP_REF_PREFIX}{day_str}/{kind}/{safe_name}"
        if _run_cmd(["git", "-C", str(repo_real), "check-ref-format", candidate]).returncode != 0:
            candidate = f"{BACKUP_REF_PREFIX}{day_str}/{kind}/ref-{expected_oid[:12]}"

    existing = _run_cmd(["git", "-C", str(repo_real), "rev-parse", "--verify", candidate])
    if existing.returncode == 0 and existing.stdout.strip() != expected_oid:
        if kind == "branch":
            suffix_name = candidate.split(f"/{kind}/", 1)[1]
            candidate = f"{BACKUP_REF_PREFIX}{day_str}/branch-dup/{expected_oid[:8]}/{suffix_name}"
        else:
            candidate = f"{candidate}.{expected_oid[:8]}"
    return candidate


def _delete_git_ref_with_backup(
    repo_real: Path,
    *,
    kind: str,
    target: str,
    backup_name: str,
    expected_oid: str,
    proof: str,
    delete_cmd: Sequence[str] | Callable[[], str | None],
    delete_err_default: str,
    policy: Policy,
    run_id: str,
    state_dir: Path | None,
    now: datetime | None,
) -> ApplyResult:
    """Shared two-phase audited backup-ref creation + verification + deletion.

    `delete_cmd` is an argv, or a callable returning an error message (None on success).
    """
    now_dt = utc_now(now)
    expires_dt = now_dt + timedelta(days=policy.backup_ref_ttl_days)
    expires_iso = format_iso(expires_dt)
    backup_ref = _choose_backup_ref(
        repo_real, kind=kind, name=backup_name, expected_oid=expected_oid, now_dt=now_dt
    )

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind=kind,
        target=target,
        status="pending",
        proof=proof,
        backup_ref=backup_ref,
        expires_at=expires_iso,
        now=now_dt,
    )

    # Create and verify backup ref BEFORE deleting the branch or stash.
    bk_proc = _run_cmd(["git", "-C", str(repo_real), "update-ref", backup_ref, expected_oid])
    verify_proc = _run_cmd(["git", "-C", str(repo_real), "rev-parse", "--verify", backup_ref])
    if (
        bk_proc.returncode != 0
        or verify_proc.returncode != 0
        or verify_proc.stdout.strip() != expected_oid
    ):
        err = bk_proc.stderr.strip() or f"failed to create/verify {kind} backup ref"
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind=kind,
            target=target,
            status="failed",
            proof=proof,
            backup_ref=backup_ref,
            expires_at=expires_iso,
            error=err,
            now=now_dt,
        )
        return ApplyResult(kind, target, "failed", proof=proof, error=err)

    if callable(delete_cmd):
        err = delete_cmd()
    else:
        del_proc = _run_cmd(delete_cmd)
        err = (del_proc.stderr.strip() or delete_err_default) if del_proc.returncode != 0 else None
    if err is not None:
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind=kind,
            target=target,
            status="failed",
            proof=proof,
            backup_ref=backup_ref,
            expires_at=expires_iso,
            error=err,
            now=now_dt,
        )
        return ApplyResult(kind, target, "failed", proof=proof, backup_ref=backup_ref, error=err)

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind=kind,
        target=target,
        status="deleted",
        proof=proof,
        backup_ref=backup_ref,
        expires_at=expires_iso,
        now=now_dt,
    )
    return ApplyResult(kind, target, "removed", proof=proof, backup_ref=backup_ref)


def apply_branch_delete(
    plan_item: dict[str, Any],
    policy: Policy,
    *,
    run_id: str,
    state_dir: Path | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> ApplyResult:
    """Re-verify branch, write 14-day backup ref, then CAS-delete `refs/heads/<branch>`."""
    pre = plan_item.get("precondition", {})
    repo_real = Path(os.path.realpath(str(pre["repo_path"])))
    branch_name = str(pre.get("branch") or plan_item["target"])
    expected_oid = str(pre["expected_oid"])
    base_ref = pre.get("base_ref")

    recheck = prove_branch(
        repo_real,
        branch_name,
        policy,
        base_ref=str(base_ref) if base_ref else None,
        now_epoch=now_epoch,
    )
    if not recheck.eligible:
        return ApplyResult(
            "branch",
            branch_name,
            "skipped",
            skip_reason=f"pre-apply re-verification failed: {recheck.skip_reason}",
        )
    if recheck.precondition.get("expected_oid") != expected_oid:
        return ApplyResult(
            "branch",
            branch_name,
            "skipped",
            skip_reason="branch tip moved since dry-run",
        )

    return _delete_git_ref_with_backup(
        repo_real,
        kind="branch",
        target=branch_name,
        backup_name=branch_name,
        expected_oid=expected_oid,
        proof=recheck.proof,
        delete_cmd=[
            "git",
            "-C",
            str(repo_real),
            "update-ref",
            "-d",
            f"refs/heads/{branch_name}",
            expected_oid,
        ],
        delete_err_default="CAS branch deletion failed (branch moved concurrently)",
        policy=policy,
        run_id=run_id,
        state_dir=state_dir,
        now=now,
    )


def restore_backup_ref(repo_path: Path, backup_ref: str) -> dict[str, str]:
    """Restore a `refs/safe-clean/<YYYY-MM-DD>/<branch|branch-dup/<oid8>|stash>/...` ref."""
    repo_real = Path(os.path.realpath(repo_path))
    match = _BACKUP_REF_RE.fullmatch(backup_ref)
    if match is None:
        raise ProofError(
            f"Invalid backup ref {backup_ref!r}: "
            "must match refs/safe-clean/<YYYY-MM-DD>/<branch|stash>/<name>"
        )
    if _run_cmd(["git", "-C", str(repo_real), "check-ref-format", backup_ref]).returncode != 0:
        raise ProofError(f"Malformed git ref format: {backup_ref!r}")

    oid_proc = _run_cmd(["git", "-C", str(repo_real), "rev-parse", "--verify", backup_ref])
    if oid_proc.returncode != 0:
        raise ProofError(f"Backup ref not found: {backup_ref}")
    oid = oid_proc.stdout.strip()
    dup_name = match.group("dup_name")
    kind = "branch" if dup_name is not None else match.group("kind")
    name = dup_name if dup_name is not None else match.group("name")

    if kind == "branch":
        target_ref = f"refs/heads/{name}"
        existing = _run_cmd(["git", "-C", str(repo_real), "rev-parse", "--verify", target_ref])
        if existing.returncode == 0:
            if existing.stdout.strip() == oid:
                return {
                    "kind": "branch",
                    "target": target_ref,
                    "oid": oid,
                    "status": "already_present",
                }
            raise ProofError(
                f"Refusing to overwrite existing branch {name!r} at {existing.stdout.strip()[:12]} "
                f"(backup ref is {oid[:12]})"
            )
        create_proc = _run_cmd(
            ["git", "-C", str(repo_real), "update-ref", target_ref, oid, _ZERO_OID]
        )
        if create_proc.returncode != 0:
            raise ProofError(f"Failed to restore branch {name!r}: {create_proc.stderr.strip()}")
        return {"kind": "branch", "target": target_ref, "oid": oid, "status": "restored"}

    store_proc = _run_cmd(
        ["git", "-C", str(repo_real), "stash", "store", "-m", f"restored from {backup_ref}", oid]
    )
    if store_proc.returncode != 0:
        raise ProofError(f"Failed to restore stash {backup_ref}: {store_proc.stderr.strip()}")
    return {"kind": "stash", "target": "refs/stash", "oid": oid, "status": "restored"}


def expire_backup_refs(
    repo_path: Path,
    policy: Policy,
    *,
    dry_run: bool = True,
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """Prune `refs/safe-clean/<YYYY-MM-DD>/...` older than `policy.backup_ref_ttl_days`."""
    repo_real = Path(os.path.realpath(repo_path))
    today = utc_now(now).date()
    proc = _run_cmd(
        [
            "git",
            "-C",
            str(repo_real),
            "for-each-ref",
            "--format=%(refname)\t%(objectname)",
            BACKUP_REF_PREFIX,
        ]
    )
    if proc.returncode != 0:
        raise ProofError(f"git for-each-ref failed: {proc.stderr.strip()}")

    results: list[dict[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        refname, oid = parts
        match = _BACKUP_REF_RE.fullmatch(refname)
        if match is None:
            results.append(
                {
                    "ref": refname,
                    "oid": oid,
                    "status": "skipped",
                    "reason": "unrecognized ref format",
                }
            )
            continue
        try:
            ref_date = date.fromisoformat(match.group("day"))
        except ValueError:
            results.append(
                {"ref": refname, "oid": oid, "status": "skipped", "reason": "invalid date"}
            )
            continue

        age_days = (today - ref_date).days
        if age_days < 0:
            results.append(
                {
                    "ref": refname,
                    "oid": oid,
                    "status": "skipped",
                    "reason": "future backup ref date",
                }
            )
            continue
        if age_days <= policy.backup_ref_ttl_days:
            results.append(
                {
                    "ref": refname,
                    "oid": oid,
                    "status": "kept",
                    "reason": f"age {age_days}d <= {policy.backup_ref_ttl_days}d",
                }
            )
            continue

        if dry_run:
            results.append(
                {
                    "ref": refname,
                    "oid": oid,
                    "status": "would_remove",
                    "reason": f"age {age_days}d > {policy.backup_ref_ttl_days}d",
                }
            )
        else:
            del_proc = _run_cmd(["git", "-C", str(repo_real), "update-ref", "-d", refname, oid])
            if del_proc.returncode == 0:
                results.append(
                    {
                        "ref": refname,
                        "oid": oid,
                        "status": "removed",
                        "reason": f"age {age_days}d > {policy.backup_ref_ttl_days}d",
                    }
                )
            else:
                results.append(
                    {
                        "ref": refname,
                        "oid": oid,
                        "status": "failed",
                        "reason": del_proc.stderr.strip(),
                    }
                )
    return results


# ---------------------------------------------------------------------------
# 3. Git Stashes
# ---------------------------------------------------------------------------


def _prove_stash_entry(
    repo_real: Path,
    stash_ref: str,
    stash_oid: str,
    parents: Sequence[str],
) -> ProofCandidate:
    if not parents:
        return ProofCandidate("stash", stash_ref, False, skip_reason="stash has no base parent")
    base_parent = parents[0]

    # Check staged index parent (2nd parent) if present.
    if len(parents) >= 2:
        idx_quiet = _run_cmd(
            ["git", "-C", str(repo_real), "diff", "--quiet", base_parent, parents[1]]
        )
        if idx_quiet.returncode != 0:
            return ProofCandidate(
                "stash",
                stash_ref,
                False,
                skip_reason="stash contains staged index changes",
            )

    # Check untracked files parent (3rd parent) if present.
    if len(parents) >= 3:
        untracked_proc = _run_cmd(
            ["git", "-C", str(repo_real), "ls-tree", "-r", "--name-only", "-z", parents[2]],
            preserve_newlines=True,
        )
        if untracked_proc.returncode != 0 or untracked_proc.stdout != "":
            return ProofCandidate(
                "stash",
                stash_ref,
                False,
                skip_reason="stash contains untracked files",
            )

    diff_proc = _run_cmd(
        ["git", "-C", str(repo_real), "diff", "--shortstat", f"{base_parent}..{stash_oid}"]
    )
    quiet_proc = _run_cmd(["git", "-C", str(repo_real), "diff", "--quiet", base_parent, stash_oid])
    if quiet_proc.returncode == 0 and not diff_proc.stdout.strip():
        idx_match = re.search(r"\{(\d+)\}", stash_ref)
        stash_idx = int(idx_match.group(1)) if idx_match else 0
        return ProofCandidate(
            kind="stash",
            target=stash_ref,
            eligible=True,
            proof=f"0 unique diff lines against base {base_parent[:12]}",
            precondition={
                "repo_path": str(repo_real),
                "stash_ref": stash_ref,
                "stash_index": stash_idx,
                "expected_oid": stash_oid,
                "base_parent": base_parent,
            },
            metadata={"repo_path": str(repo_real), "expected_oid": stash_oid},
        )
    stat_summary = diff_proc.stdout.strip() or "non-empty diff"
    return ProofCandidate(
        "stash",
        stash_ref,
        False,
        skip_reason=f"stash has unique changes ({stat_summary})",
    )


def discover_stashes(repo_path: Path) -> list[ProofCandidate]:
    """Evaluate all stashes; only 0-unique-line stashes are auto-eligible."""
    repo_real = Path(os.path.realpath(repo_path))
    proc = _run_cmd(["git", "-C", str(repo_real), "stash", "list", "--format=%gd\t%H\t%P\t%gs"])
    if proc.returncode != 0:
        raise ProofError(f"git stash list failed: {proc.stderr.strip()}")

    results: list[ProofCandidate] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 3)
        if len(parts) < 3:
            continue
        stash_ref, stash_oid, parents_str = parts[0], parts[1], parts[2]
        results.append(_prove_stash_entry(repo_real, stash_ref, stash_oid, parents_str.split()))
    return results


def _delete_sole_stash(
    repo_real: Path, log_path: Path, expected_oid: str, expected_log: bytes
) -> str | None:
    """Delete refs/stash and its reflog only if both are unchanged; return an error or None.

    A prepared ref transaction holds git's own `refs/stash.lock` while the reflog is compared, since
    a matching tip alone does not prove that no other stash was pushed beneath it.
    """
    argv = ["git", "-C", str(repo_real), "update-ref", "--no-deref", "--stdin"]
    try:
        with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            timer = threading.Timer(15.0, proc.terminate)  # SIGTERM lets git remove its locks.
            timer.start()
            try:
                proc.stdin.write(f"start\ndelete refs/stash {expected_oid}\nprepare\n")
                proc.stdin.flush()
                prepared = any(line == "prepare: ok\n" for line in proc.stdout)
                unchanged = prepared and log_path.read_bytes() == expected_log
                _, stderr = proc.communicate("commit\n" if unchanged else "abort\n")
            finally:
                timer.cancel()
    except OSError as exc:
        return f"cannot safely drop stash: {exc}"
    if not unchanged or proc.returncode != 0:
        return stderr.strip() or "stash moved concurrently"
    return None


def _drop_stash_by_oid(repo_real: Path, expected_oid: str) -> str | None:
    """Drop the stash entry whose OID is `expected_oid`; return an error message or None.

    `git stash drop` only accepts a mutable index, which it resolves before locking. Instead, hold
    git's own `refs/stash.lock` (which every stash writer must take) while matching by OID and
    rewriting the reflog. Fails closed when there is no files-backend reflog (e.g. reftable) or
    when the same commit OID appears more than once in the stash reflog.
    """
    git = ["git", "-C", str(repo_real)]
    paths_proc = _run_cmd(
        [*git, "rev-parse", "--path-format=absolute"]
        + ["--git-path", "refs/stash", "--git-path", "logs/refs/stash"]
    )
    paths = paths_proc.stdout.splitlines()
    if paths_proc.returncode != 0 or len(paths) != 2:
        return paths_proc.stderr.strip() or "cannot locate stash reflog"
    ref_path, log_path = Path(paths[0]), Path(paths[1])
    ref_lock: Path | None = None
    log_lock: Path | None = None
    ref_fd: int | None = None
    log_fd: int | None = None

    def _lock(path: Path, mode: int) -> tuple[Path, int]:
        lock_path = path.with_name(f"{path.name}.lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, mode)
        except Exception:
            os.close(fd)
            lock_path.unlink(missing_ok=True)
            raise
        return lock_path, fd

    def _write(fd: int, data: bytes) -> None:
        with os.fdopen(fd, "wb", closefd=False) as fh:
            fh.write(data)
        os.fsync(fd)

    try:
        mode = stat.S_IMODE(log_path.stat().st_mode)
        ref_lock, ref_fd = _lock(ref_path, mode)
        log_lock, log_fd = _lock(log_path, mode)

        # Exit 1 means a regular ref; dropping through a symbolic one could hit another branch.
        if _run_cmd([*git, "symbolic-ref", "-q", "refs/stash"]).returncode != 1:
            return "refs/stash is a symbolic ref or unreadable"

        # Reflog lines are "<old-oid> <new-oid> <ident/message>", oldest first.
        log = log_path.read_bytes()
        entries = [ln.split(b" ", 2) for ln in log.splitlines(keepends=True)]
        top_proc = _run_cmd([*git, "rev-parse", "--verify", "refs/stash"])
        top = top_proc.stdout.strip().encode()
        if (
            top_proc.returncode != 0
            or any(len(entry) != 3 for entry in entries)
            or not entries
            or entries[-1][1] != top
        ):
            return "stash reflog is inconsistent with refs/stash"
        want = expected_oid.encode()
        matches = [i for i in range(len(entries)) if entries[i][1] == want]
        if not matches:
            return "verified stash vanished before drop"
        if len(matches) > 1:
            return "ambiguous stash OID appears multiple times in reflog"
        pos = matches[0]

        removed = entries.pop(pos)
        if entries:
            if pos < len(entries):
                entries[pos][0] = removed[0]  # Keep the old-OID chain contiguous.
            _write(log_fd, b"".join(b" ".join(entry) for entry in entries))
            new_top = entries[-1][1]
            if new_top != top:
                _write(ref_fd, new_top + b"\n")
            # Commit logs/refs/stash while refs/stash.lock is still held so a concurrent
            # `git stash push` (which locks refs/stash.lock, not logs/refs/stash.lock) cannot
            # append and be overwritten before refs/stash is replaced.
            os.replace(log_lock, log_path)
            log_lock = None
            if new_top != top:
                os.replace(ref_lock, ref_path)
                ref_lock = None
            return None
    except OSError as exc:
        return f"cannot safely drop stash: {exc}"
    finally:
        for fd in (log_fd, ref_fd):
            if fd is not None:
                os.close(fd)
        for lock_path in (log_lock, ref_lock):
            if lock_path is not None:
                lock_path.unlink(missing_ok=True)

    # Sole entry: git must delete the ref itself (it may be packed), so release our locks first.
    return _delete_sole_stash(repo_real, log_path, expected_oid, log)


def apply_stash_delete(
    plan_item: dict[str, Any],
    policy: Policy,
    *,
    run_id: str,
    state_dir: Path | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    """Re-verify single stash OID and 0-diff proof, write+verify backup ref, then drop stash."""
    pre = plan_item.get("precondition", {})
    repo_real = Path(os.path.realpath(str(pre["repo_path"])))
    stash_ref = str(pre.get("stash_ref") or plan_item["target"])
    expected_oid = str(pre["expected_oid"])

    if not _STASH_REF_RE.fullmatch(stash_ref):
        return ApplyResult("stash", stash_ref, "skipped", skip_reason="invalid stash ref format")

    cur_proc = _run_cmd(
        ["git", "-C", str(repo_real), "rev-parse", "--verify", "--end-of-options", stash_ref]
    )
    if cur_proc.returncode != 0 or cur_proc.stdout.strip() != expected_oid:
        return ApplyResult(
            "stash",
            stash_ref,
            "skipped",
            skip_reason="stash moved or vanished since dry-run",
        )

    parents_proc = _run_cmd(
        ["git", "-C", str(repo_real), "show", "-s", "--format=%P", expected_oid]
    )
    if parents_proc.returncode != 0:
        return ApplyResult(
            "stash", stash_ref, "skipped", skip_reason="cannot inspect stash parents"
        )
    recheck = _prove_stash_entry(repo_real, stash_ref, expected_oid, parents_proc.stdout.split())
    if not recheck.eligible:
        return ApplyResult("stash", stash_ref, "skipped", skip_reason=recheck.skip_reason)

    idx_num = pre.get("stash_index", 0)
    return _delete_git_ref_with_backup(
        repo_real,
        kind="stash",
        target=stash_ref,
        backup_name=f"{idx_num}-{expected_oid[:8]}",
        expected_oid=expected_oid,
        proof=recheck.proof,
        delete_cmd=lambda: _drop_stash_by_oid(repo_real, expected_oid),
        delete_err_default="git stash drop failed",
        policy=policy,
        run_id=run_id,
        state_dir=state_dir,
        now=now,
    )


# ---------------------------------------------------------------------------
# 4. Scratch Caches (standard `run --kind cache` — NEVER touches legacy ~/.cache)
# ---------------------------------------------------------------------------


def prove_scratch_caches(
    policy: Policy,
    *,
    state_dir: Path | None = None,
    scratch_root: Path | None = None,
    open_paths: set[str],
    now: datetime | None = None,
) -> list[ProofCandidate]:
    """Evaluate expired/ended `~/.cache/agent-scratch/*` entries and `.deleting/` orphans."""
    resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
    resolved_root = default_scratch_root() if scratch_root is None else Path(scratch_root)
    results: list[ProofCandidate] = []
    protected = set(policy.protected_cache_names)

    db_path = resolved_state / DB_FILENAME
    active_entry_ids: set[str] = set()
    if db_path.exists() or db_path.is_symlink():
        conn = connect_registry(resolved_state, create=False)
        try:
            candidates = list_gc_candidates(conn, now=now)
            active_entry_ids = list_active_entry_ids(conn, now=now)
        finally:
            conn.close()

        for entry in candidates:
            target = f"{entry.session_id}/{entry.id}"
            try:
                validate_session_id(entry.session_id)
                validate_entry_id(entry.id)
            except RegistryError as exc:
                results.append(ProofCandidate("cache", target, False, skip_reason=str(exc)))
                continue

            if entry.session_id in protected or entry.id in protected:
                results.append(
                    ProofCandidate(
                        "cache", target, False, skip_reason="matches protected_cache_names"
                    )
                )
                continue

            entry_path = resolved_root / entry.session_id / entry.id
            if not entry_path.exists() and not entry_path.is_symlink():
                results.append(
                    ProofCandidate(
                        "cache", target, False, skip_reason="scratch directory already absent"
                    )
                )
                continue

            try:
                lease_free, resolved_entry = inspect_entry_lease(
                    resolved_root, entry.session_id, entry.id
                )
            except (RegistryError, SafetyError, OSError) as exc:
                results.append(ProofCandidate("cache", target, False, skip_reason=str(exc)))
                continue
            if not lease_free:
                results.append(
                    ProofCandidate("cache", target, False, skip_reason="flock lease held")
                )
                continue

            busy = has_open_fds_under(resolved_entry, open_paths)
            if busy:
                results.append(
                    ProofCandidate(
                        "cache",
                        target,
                        False,
                        skip_reason=f"open file descriptors detected ({busy[0]})",
                    )
                )
                continue

            try:
                entry_st = os.lstat(resolved_entry)
                bytes_est, _ = walk_size_and_max_mtime(resolved_entry)
            except (ProofWalkError, OSError) as exc:
                results.append(ProofCandidate("cache", target, False, skip_reason=str(exc)))
                continue

            results.append(
                ProofCandidate(
                    kind="cache",
                    target=str(resolved_entry),
                    eligible=True,
                    proof=(
                        f"scratch {entry.state} (expires_at={entry.expires_at}), "
                        "flock free, 0 open FDs"
                    ),
                    bytes_estimate=bytes_est,
                    precondition={
                        "scratch_type": "entry",
                        "session_id": entry.session_id,
                        "entry_id": entry.id,
                        "scratch_root": str(resolved_root),
                        "dir_dev": entry_st.st_dev,
                        "dir_ino": entry_st.st_ino,
                    },
                )
            )

    # Also inspect `.deleting/` orphans.
    if resolved_root.exists() and not resolved_root.is_symlink():
        orphan_rows = sweep_orphaned_deleting(
            resolved_root,
            dry_run=True,
            open_paths_fn=lambda: open_paths,
            skip_entry_ids=active_entry_ids,
        )
        orphan_conn: sqlite3.Connection | None = None
        if protected and (db_path.exists() or db_path.is_symlink()):
            orphan_conn = connect_registry(resolved_state, create=False)
        try:
            for item in orphan_rows:
                name = str(item["name"])
                orphan_target = str(resolved_root / DELETING_DIR_NAME / name)
                if _is_orphan_protected(name, protected, orphan_conn):
                    results.append(
                        ProofCandidate(
                            "cache",
                            orphan_target,
                            False,
                            skip_reason="matches protected_cache_names",
                        )
                    )
                    continue
                if item["status"] == "would_remove":
                    try:
                        bytes_est, _ = walk_size_and_max_mtime(Path(orphan_target))
                    except ProofWalkError as exc:
                        results.append(
                            ProofCandidate("cache", orphan_target, False, skip_reason=str(exc))
                        )
                        continue
                    results.append(
                        ProofCandidate(
                            kind="cache",
                            target=orphan_target,
                            eligible=True,
                            proof="orphaned .deleting staging directory, flock free, 0 open FDs",
                            bytes_estimate=bytes_est,
                            precondition={
                                "scratch_type": "orphan",
                                "orphan_name": name,
                                "scratch_root": str(resolved_root),
                            },
                        )
                    )
                else:
                    results.append(
                        ProofCandidate(
                            "cache",
                            orphan_target,
                            False,
                            skip_reason=str(item.get("reason") or "orphan not eligible"),
                        )
                    )
        finally:
            if orphan_conn is not None:
                orphan_conn.close()

    return results


def _is_orphan_protected(
    name: str,
    protected: set[str],
    conn: sqlite3.Connection | None,
) -> bool:
    """Return True if an orphan `.deleting/` name, entry ID, or session ID is protected."""
    if not protected:
        return False
    if name in protected:
        return True
    if not STAGED_NAME_RE.fullmatch(name):
        return False
    entry_id = name.rsplit("-", 1)[0]
    if entry_id in protected:
        return True
    if conn is not None:
        row = get_entry(conn, entry_id)
        if row is not None and row.session_id in protected:
            return True
    return False


def apply_scratch_cache_delete(
    plan_item: dict[str, Any],
    *,
    run_id: str,
    policy: Policy | None = None,
    state_dir: Path | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    now: datetime | None = None,
) -> ApplyResult:
    pre = plan_item.get("precondition", {})
    scratch_type = str(pre.get("scratch_type", "entry"))
    scratch_root = Path(str(pre["scratch_root"]))
    target = str(plan_item["target"])
    proof = str(plan_item.get("proof", ""))

    if scratch_type == "orphan":
        orphan_name = str(pre["orphan_name"])
        resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
        active_entry_ids: set[str] = set()
        protected = set(policy.protected_cache_names) if policy is not None else set()
        is_protected = _is_orphan_protected(orphan_name, protected, None)
        db_path = resolved_state / DB_FILENAME
        if db_path.exists() or db_path.is_symlink():
            try:
                conn = connect_registry(resolved_state, create=False)
                try:
                    active_entry_ids = list_active_entry_ids(conn, now=now)
                    if not is_protected and protected:
                        is_protected = _is_orphan_protected(orphan_name, protected, conn)
                finally:
                    conn.close()
            except (RegistryError, sqlite3.Error, OSError) as exc:
                return ApplyResult("cache", target, "skipped", proof=proof, skip_reason=str(exc))
        if is_protected:
            return ApplyResult(
                "cache",
                target,
                "skipped",
                proof=proof,
                skip_reason="matches protected_cache_names",
            )
        try:
            preview = sweep_orphaned_deleting(
                scratch_root,
                dry_run=True,
                open_paths_fn=open_paths_fn,
                target_names={orphan_name},
                skip_entry_ids=active_entry_ids,
            )
        except (SafetyError, RegistryError, OSError) as exc:
            return ApplyResult("cache", target, "skipped", proof=proof, skip_reason=str(exc))
        preview_matched = [r for r in preview if str(r["name"]) == orphan_name]
        if not preview_matched or preview_matched[0]["status"] != "would_remove":
            reason = (
                str(preview_matched[0].get("reason"))
                if preview_matched
                else "orphan vanished or busy"
            )
            return ApplyResult("cache", target, "skipped", proof=proof, skip_reason=reason)

        def _claim_orphan_entry(eid: str) -> bool:
            if not db_path.exists() and not db_path.is_symlink():
                return True
            check_conn = connect_registry(resolved_state, create=False)
            try:
                return claim_orphan_entry(check_conn, eid, now=now)
            finally:
                check_conn.close()

        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="cache",
            target=target,
            status="pending",
            proof=proof,
            now=now,
        )
        try:
            swept = sweep_orphaned_deleting(
                scratch_root,
                dry_run=False,
                open_paths_fn=open_paths_fn,
                target_names={orphan_name},
                skip_entry_ids=active_entry_ids,
                claim_orphan=_claim_orphan_entry,
            )
            matched = [r for r in swept if str(r["name"]) == orphan_name]
            if matched and matched[0]["status"] == "removed":
                freed = int(matched[0]["bytes_freed"])  # type: ignore[arg-type]
                append_audit_record(
                    state_dir,
                    run_id=run_id,
                    kind="cache",
                    target=target,
                    status="deleted",
                    bytes_freed=freed,
                    proof=proof,
                    now=now,
                )
                return ApplyResult("cache", target, "removed", proof=proof, bytes_freed=freed)
            reason = str(matched[0].get("reason")) if matched else "orphan vanished"
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="cache",
                target=target,
                status="failed",
                proof=proof,
                error=reason,
                now=now,
            )
            if matched and matched[0]["status"] == "skipped":
                return ApplyResult("cache", target, "skipped", proof=proof, skip_reason=reason)
            return ApplyResult("cache", target, "failed", proof=proof, error=reason)
        except (SafetyError, RegistryError, OSError) as exc:
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="cache",
                target=target,
                status="failed",
                proof=proof,
                error=str(exc),
                now=now,
            )
            return ApplyResult("cache", target, "failed", proof=proof, error=str(exc))

    session_id = str(pre["session_id"])
    entry_id = str(pre["entry_id"])
    if policy is not None:
        protected = set(policy.protected_cache_names)
        if session_id in protected or entry_id in protected:
            return ApplyResult(
                "cache",
                target,
                "skipped",
                proof=proof,
                skip_reason="matches protected_cache_names",
            )

    # Re-verify scratch.db eligibility right before deleting (catches renewed/re-activated entries).
    try:
        conn = connect_registry(state_dir, create=False)
        try:
            still_eligible = any(
                c.id == entry_id and c.session_id == session_id
                for c in list_gc_candidates(conn, now=now)
            )
        finally:
            conn.close()
    except (RegistryError, sqlite3.Error, OSError) as exc:
        return ApplyResult(
            "cache",
            target,
            "skipped",
            proof=proof,
            skip_reason=f"pre-apply scratch.db check failed: {exc}",
        )
    if not still_eligible:
        return ApplyResult(
            "cache",
            target,
            "skipped",
            proof=proof,
            skip_reason="scratch entry is no longer expired or session_ended",
        )

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="cache",
        target=target,
        status="pending",
        proof=proof,
        now=now,
    )
    expected_dev = pre.get("dir_dev")
    expected_ino = pre.get("dir_ino")
    try:
        conn = connect_registry(state_dir, create=False)
        try:
            ended_at_raw = get_session_ended_at(conn, session_id)
            ended_dt = parse_iso(ended_at_raw) if ended_at_raw else None
            max_allowed_mtime = (
                ended_dt.timestamp() if ended_dt is not None and now is None else None
            )
            freed = safe_remove_scratch_dir(
                scratch_root,
                session_id,
                entry_id,
                open_paths_fn=open_paths_fn,
                before_unlink=lambda: claim_gc_entry(conn, entry_id, now=now),
                expected_dev=int(expected_dev) if expected_dev is not None else None,
                expected_ino=int(expected_ino) if expected_ino is not None else None,
                max_allowed_mtime=max_allowed_mtime,
            )
        finally:
            conn.close()
    except NotEligibleError as exc:
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="cache",
            target=target,
            status="failed",
            proof=proof,
            error=str(exc),
            now=now,
        )
        return ApplyResult("cache", target, "skipped", proof=proof, skip_reason=str(exc))
    except (SafetyError, RegistryError, sqlite3.Error, OSError) as exc:
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="cache",
            target=target,
            status="failed",
            proof=proof,
            error=str(exc),
            now=now,
        )
        return ApplyResult("cache", target, "failed", proof=proof, error=str(exc))

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="cache",
        target=target,
        status="deleted",
        bytes_freed=freed,
        proof=proof,
        now=now,
    )
    return ApplyResult("cache", target, "removed", proof=proof, bytes_freed=freed)


# ---------------------------------------------------------------------------
# 5. Backlog Legacy Caches (`--mode backlog` ONLY)
# ---------------------------------------------------------------------------


def prove_legacy_cache_entry(
    cache_root: Path,
    entry_name: str,
    policy: Policy,
    *,
    open_paths: set[str],
    now_epoch: float | None = None,
    max_entries: int = 100_000,
    per_folder_timeout: float = 5.0,
) -> ProofCandidate:
    """Evaluate a single top-level directory under `~/.cache` for backlog cleanup."""
    entry_path = cache_root / entry_name
    target = str(entry_path)

    if entry_name == "agent-scratch":
        return ProofCandidate(
            "legacy_cache", target, False, skip_reason="managed by safe-scratch (agent-scratch)"
        )
    if entry_name in policy.protected_cache_names:
        return ProofCandidate(
            "legacy_cache",
            target,
            False,
            skip_reason="protected tool cache (protected_cache_names)",
        )

    try:
        st = os.lstat(entry_path)
    except OSError as exc:
        return ProofCandidate("legacy_cache", target, False, skip_reason=f"inaccessible: {exc}")
    if stat.S_ISLNK(st.st_mode):
        return ProofCandidate("legacy_cache", target, False, skip_reason="symlink (O_NOFOLLOW)")
    if not stat.S_ISDIR(st.st_mode):
        return ProofCandidate("legacy_cache", target, False, skip_reason="not a directory")

    entry_real = Path(os.path.realpath(entry_path))
    target = str(entry_real)
    busy = has_open_fds_under(entry_real, open_paths)
    if busy:
        return ProofCandidate(
            "legacy_cache", target, False, skip_reason=f"open file descriptors detected ({busy[0]})"
        )

    try:
        bytes_est, max_mtime = walk_size_and_max_mtime(
            entry_real, max_entries=max_entries, timeout_seconds=per_folder_timeout
        )
    except ProofWalkError as exc:
        return ProofCandidate("legacy_cache", target, False, skip_reason=str(exc))

    now_ts = time.time() if now_epoch is None else now_epoch
    if max_mtime > now_ts:
        return ProofCandidate(
            "legacy_cache", target, False, skip_reason="future mtime detected (fail-closed)"
        )
    if (now_ts - max_mtime) < policy.cache_idle_hours * 3600:
        return ProofCandidate(
            "legacy_cache",
            target,
            False,
            skip_reason=f"modified within last {policy.cache_idle_hours}h",
        )

    return ProofCandidate(
        kind="legacy_cache",
        target=target,
        eligible=True,
        proof=f"legacy cache idle >= {policy.cache_idle_hours}h, not protected, 0 open FDs",
        bytes_estimate=bytes_est,
        precondition={
            "cache_root": str(Path(os.path.realpath(cache_root))),
            "entry_name": entry_name,
            "canonical_path": target,
            "max_mtime": max_mtime,
        },
    )


def prove_legacy_caches(
    policy: Policy,
    *,
    cache_root: Path | None = None,
    open_paths: set[str],
    now_epoch: float | None = None,
    max_entries: int = 100_000,
    per_folder_timeout: float = 5.0,
) -> list[ProofCandidate]:
    """Scan top-level `~/.cache/*` entries lazily one folder at a time (backlog mode only)."""
    resolved_cache = default_cache_root() if cache_root is None else Path(cache_root)
    if not resolved_cache.exists() or resolved_cache.is_symlink():
        return []
    cache_real = Path(os.path.realpath(resolved_cache))
    scoped_open = filter_open_paths_under(cache_real, open_paths)

    results: list[ProofCandidate] = []
    for name in sorted(os.listdir(cache_real)):
        results.append(
            prove_legacy_cache_entry(
                cache_real,
                name,
                policy,
                open_paths=scoped_open,
                now_epoch=now_epoch,
                max_entries=max_entries,
                per_folder_timeout=per_folder_timeout,
            )
        )
    return results


def apply_legacy_cache_delete(
    plan_item: dict[str, Any],
    policy: Policy,
    *,
    run_id: str,
    state_dir: Path | None = None,
    open_paths_fn: OpenPathsFn | None = None,
    now: datetime | None = None,
    now_epoch: float | None = None,
) -> ApplyResult:
    """Re-verify legacy cache entry right before dir_fd-pinned deletion."""
    pre = plan_item.get("precondition", {})
    cache_root = Path(str(pre["cache_root"]))
    entry_name = str(pre["entry_name"])
    expected_max_mtime = float(pre.get("max_mtime", 0.0))
    get_open_paths = snapshot_open_paths if open_paths_fn is None else open_paths_fn

    try:
        fresh_open = get_open_paths()
    except SafetyError as exc:
        return ApplyResult(
            "legacy_cache", str(plan_item["target"]), "skipped", skip_reason=str(exc)
        )

    recheck = prove_legacy_cache_entry(
        cache_root,
        entry_name,
        policy,
        open_paths=fresh_open,
        now_epoch=now_epoch,
    )
    if not recheck.eligible:
        return ApplyResult(
            "legacy_cache",
            str(plan_item["target"]),
            "skipped",
            skip_reason=f"pre-apply re-verification failed: {recheck.skip_reason}",
        )
    if float(recheck.precondition.get("max_mtime", 0.0)) > expected_max_mtime:
        return ApplyResult(
            "legacy_cache",
            recheck.target,
            "skipped",
            skip_reason="directory was modified after dry-run",
        )

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="legacy_cache",
        target=recheck.target,
        status="pending",
        proof=recheck.proof,
        now=now,
    )
    try:
        freed = safe_remove_tree_nofollow(
            cache_root,
            entry_name,
            open_paths_fn=open_paths_fn,
            pre_open_paths=fresh_open,
        )
    except (SafetyError, OSError) as exc:
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="legacy_cache",
            target=recheck.target,
            status="failed",
            proof=recheck.proof,
            error=str(exc),
            now=now,
        )
        return ApplyResult(
            "legacy_cache", recheck.target, "failed", proof=recheck.proof, error=str(exc)
        )

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="legacy_cache",
        target=recheck.target,
        status="deleted",
        bytes_freed=freed,
        proof=recheck.proof,
        now=now,
    )
    return ApplyResult(
        "legacy_cache", recheck.target, "removed", proof=recheck.proof, bytes_freed=freed
    )


# ---------------------------------------------------------------------------
# 6. Docker
# ---------------------------------------------------------------------------


def _is_docker_protected(
    names: Sequence[str],
    labels: dict[str, str],
    policy: Policy,
) -> str | None:
    for raw_name in names:
        cleaned = raw_name.lstrip("/")
        if not cleaned or cleaned == "<none>:<none>" or cleaned == "<none>":
            continue
        candidates = [cleaned]
        if "/" in cleaned:
            candidates.append(cleaned.rsplit("/", 1)[-1])
        for cand in candidates:
            cand_cf = cand.casefold()
            for prefix in policy.protected_docker_prefixes:
                if cand_cf.startswith(prefix.casefold()):
                    return f"matches protected_docker_prefixes ({prefix})"

    for rule in policy.protected_docker_labels:
        if "=" in rule:
            k, v = rule.split("=", 1)
            if labels.get(k) == v:
                return f"matches protected_docker_labels ({rule})"
        elif rule in labels:
            return f"matches protected_docker_labels ({rule})"
    return None


def _parse_docker_timestamp(raw: str) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    # Docker timestamps use RFC 3339 or "YYYY-MM-DD HH:MM:SS +0000 UTC".
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})$", s)
    if iso_match:
        normalized = iso_match.group(1) + (
            "+00:00" if iso_match.group(2) == "Z" else iso_match.group(2)
        )
        try:
            return datetime.fromisoformat(normalized).astimezone(UTC).timestamp()
        except ValueError:
            return None
    space_match = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ([+-]\d{4})", s)
    if space_match:
        try:
            return datetime.strptime(
                f"{space_match.group(1)} {space_match.group(2)}", "%Y-%m-%d %H:%M:%S %z"
            ).timestamp()
        except ValueError:
            return None
    return None


def _parse_docker_size(raw: str) -> int:
    if not raw:
        return 0
    s = raw.strip().split()[0]
    match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([kKmMgGtTpP]?i?[bB]?)$", s)
    if not match:
        return 0
    val = float(match.group(1))
    unit = match.group(2).lower()
    mult = {
        "": 1,
        "b": 1,
        "kb": 1_000,
        "kib": 1024,
        "mb": 1_000_000,
        "mib": 1024**2,
        "gb": 1_000_000_000,
        "gib": 1024**3,
        "tb": 1_000_000_000_000,
        "tib": 1024**4,
    }.get(unit, 1)
    return int(val * mult)


def _session_is_ended(session_id: str, state_dir: Path | None) -> bool:
    """Fail-closed check: returns True ONLY if scratch.db confirms non-empty sessions.ended_at."""
    resolved_state = default_state_dir() if state_dir is None else Path(state_dir)
    db_path = resolved_state / DB_FILENAME
    if not db_path.exists() or db_path.is_symlink():
        return False
    try:
        conn = connect_registry(resolved_state, create=False)
    except RegistryError:
        return False
    try:
        row = conn.execute(
            "SELECT ended_at FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return row is not None and _is_nonempty_str(row["ended_at"])


def _docker_json_lines(argv: Sequence[str], *, timeout: float = 15.0) -> list[dict[str, Any]]:
    proc = _run_cmd(argv, timeout=timeout)
    if proc.returncode != 0:
        raise ProofError(f"{' '.join(argv[:3])} failed: {proc.stderr.strip() or proc.returncode}")
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ProofError(f"Malformed JSON from docker: {exc}") from exc
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _parse_missing_container_errors(stderr: str) -> list[str] | None:
    """Return missing container IDs ONLY if every non-empty stderr line is 'No such container'."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return None
    missing: list[str] = []
    for line in lines:
        match = _DOCKER_NO_SUCH_CONTAINER_RE.match(line)
        if not match:
            return None
        missing.append(match.group(1))
    return missing


def _parse_docker_inspect_json(stdout: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ProofError(f"Malformed JSON from docker inspect: {exc}") from exc
    if not isinstance(parsed, list):
        raise ProofError("docker inspect did not return a JSON array")
    return [x for x in parsed if isinstance(x, dict)]


def _validate_docker_ids(ids: Sequence[str]) -> None:
    for oid in ids:
        if not oid or oid.startswith("-"):
            raise ProofError(f"Invalid Docker object ID: {oid!r}")


def _docker_id_matches(a: str, b: str) -> bool:
    """Return True if two Docker IDs are identical or a >=12-char prefix match."""
    if a == b:
        return True
    if len(a) >= 12 and b.startswith(a):
        return True
    return len(b) >= 12 and a.startswith(b)


def _docker_inspect(docker_bin: str, obj_type: str, ids: Sequence[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    if obj_type not in ("container", "image", "volume"):
        raise ProofError(f"Unsupported docker inspect type: {obj_type!r}")
    _validate_docker_ids(ids)
    proc = _run_cmd([docker_bin, "inspect", "--type", obj_type, "--", *ids], timeout=15.0)
    if proc.returncode != 0:
        raise ProofError(
            f"docker inspect --type {obj_type} failed: {proc.stderr.strip() or proc.returncode}"
        )
    return _parse_docker_inspect_json(proc.stdout)


def _verified_missing_container_tokens(
    stderr: str, candidate_ids: Sequence[str]
) -> list[str] | None:
    """Return missing container tokens only if every stderr line matches a requested ID."""
    tokens = _parse_missing_container_errors(stderr)
    if tokens is None:
        return None
    if not all(any(_docker_id_matches(tok, cid) for cid in candidate_ids) for tok in tokens):
        return None
    return tokens


def _docker_inspect_containers_tolerate_vanished(
    docker_bin: str,
    ids: Sequence[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Inspect containers, skipping vanished ones while failing closed on real errors."""
    if not ids:
        return [], []
    _validate_docker_ids(ids)

    remaining = list(ids)
    vanished_all: list[str] = []
    # Up to 3 batch attempts handle concurrent container disappearances without N per-ID spawns.
    for _ in range(3):
        proc = _run_cmd(
            [docker_bin, "inspect", "--type", "container", "--", *remaining], timeout=15.0
        )
        if proc.returncode == 0:
            return _parse_docker_inspect_json(proc.stdout), vanished_all

        missing_from_stderr = _verified_missing_container_tokens(proc.stderr, remaining)
        if missing_from_stderr is None:
            detail = proc.stderr.strip() or proc.returncode
            raise ProofError(f"docker inspect --type container failed: {detail}")

        if proc.stdout.strip():
            inspected = _parse_docker_inspect_json(proc.stdout)
            found_ids = {str(obj.get("Id", "")) for obj in inspected}
            absent = [
                cid
                for cid in remaining
                if not any(_docker_id_matches(fid, cid) for fid in found_ids)
            ]
            if absent and all(
                any(_docker_id_matches(tok, cid) for tok in missing_from_stderr) for cid in absent
            ):
                vanished_all.extend(absent)
                return inspected, vanished_all

        newly_missing = [
            cid
            for cid in remaining
            if any(_docker_id_matches(tok, cid) for tok in missing_from_stderr)
        ]
        newly_missing_set = set(newly_missing)
        vanished_all.extend(newly_missing)
        remaining = [cid for cid in remaining if cid not in newly_missing_set]
        if not remaining:
            return [], vanished_all

    inspected_all: list[dict[str, Any]] = []
    for cid in remaining:
        single = _run_cmd([docker_bin, "inspect", "--type", "container", "--", cid], timeout=15.0)
        if single.returncode == 0:
            inspected_all.extend(_parse_docker_inspect_json(single.stdout))
            continue
        if _verified_missing_container_tokens(single.stderr, (cid,)) is not None:
            vanished_all.append(cid)
            continue
        detail = single.stderr.strip() or single.returncode
        raise ProofError(f"docker inspect --type container failed: {detail}")
    return inspected_all, vanished_all


def _collect_docker_container_refs(
    docker_bin: str,
) -> tuple[list[dict[str, Any]], set[str], set[str], list[str]]:
    """Inspect ALL containers (running and stopped) to gather referenced images and volumes."""
    ps_rows = _docker_json_lines([docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"])
    c_ids = [str(r.get("ID", "")).strip() for r in ps_rows if str(r.get("ID", "")).strip()]
    inspected, vanished_ids = _docker_inspect_containers_tolerate_vanished(docker_bin, c_ids)
    ref_images, ref_volumes = _docker_container_refs(inspected)
    return inspected, ref_images, ref_volumes, vanished_ids


def _docker_container_refs(containers: Sequence[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """Return the image and volume names referenced by already-inspected containers."""
    ref_images: set[str] = set()
    ref_volumes: set[str] = set()
    for c in containers:
        img_id = c.get("Image")
        if isinstance(img_id, str) and img_id:
            ref_images.add(img_id)
        cfg_img = (
            (c.get("Config") or {}).get("Image") if isinstance(c.get("Config"), dict) else None
        )
        if isinstance(cfg_img, str) and cfg_img:
            ref_images.add(cfg_img)
        mounts = c.get("Mounts")
        if isinstance(mounts, list):
            for m in mounts:
                if isinstance(m, dict) and m.get("Type") == "volume":
                    vname = m.get("Name")
                    if isinstance(vname, str) and vname:
                        ref_volumes.add(vname)
    return ref_images, ref_volumes


def _docker_labels(obj: dict[str, Any], *, from_config: bool = True) -> dict[str, str]:
    raw_source = (obj.get("Config") or {}) if from_config else obj
    raw_labels = raw_source.get("Labels") if isinstance(raw_source, dict) else None
    if not isinstance(raw_labels, dict):
        return {}
    return {str(k): str(v) for k, v in raw_labels.items()}


def _container_image_ref(container: dict[str, Any]) -> str:
    """Return the container's image ID or name reference for label-inheritance checks."""
    img_id = str(container.get("Image", "")).strip()
    if img_id:
        return img_id
    raw_cfg = container.get("Config")
    if isinstance(raw_cfg, dict):
        return str(raw_cfg.get("Image", "")).strip()
    return ""


def _image_session_labels_from_inspected(
    inspected: Sequence[dict[str, Any]],
) -> dict[str, str]:
    """Map image IDs and repo tags from inspected images to their `dev-guard.session` label."""
    by_ref: dict[str, str] = {}
    for img in inspected:
        sid = _docker_labels(img, from_config=True).get(_DOCKER_SESSION_LABEL)
        if not sid:
            continue
        img_id = str(img.get("Id", "")).strip()
        if img_id:
            by_ref[img_id] = sid
        tags = img.get("RepoTags")
        if isinstance(tags, list):
            for tag in tags:
                if isinstance(tag, str) and tag.strip():
                    by_ref[tag.strip()] = sid
    return by_ref


def _image_session_labels(docker_bin: str, image_refs: Sequence[str]) -> dict[str, str]:
    """Inspect `image_refs` and map existing images to their `dev-guard.session` label."""
    unique = sorted({ref for ref in image_refs if ref and not ref.startswith("-")})
    if not unique:
        return {}
    proc = _run_cmd([docker_bin, "inspect", "--type", "image", "--", *unique])
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        if "no such image" in stderr.lower() or "no such object" in stderr.lower():
            if not proc.stdout.strip():
                return {}
        else:
            raise ProofError(f"docker inspect --type image failed: {stderr or proc.returncode}")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ProofError(f"Invalid JSON from docker inspect --type image: {exc}") from exc
    if not isinstance(parsed, list):
        raise ProofError("Unexpected non-list output from docker inspect --type image")
    return _image_session_labels_from_inspected([x for x in parsed if isinstance(x, dict)])


def _prove_docker_containers(
    containers: Sequence[dict[str, Any]],
    policy: Policy,
    *,
    image_sids: dict[str, str],
    state_dir: Path | None,
    target_session_ids: set[str] | None,
) -> list[ProofCandidate]:
    results: list[ProofCandidate] = []
    for c in containers:
        cid = str(c.get("Id", ""))
        cname = str(c.get("Name", "")).lstrip("/")
        raw_state = c.get("State")
        raw_cfg = c.get("Config")
        cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
        labels_str = _docker_labels(c, from_config=True)
        img_name = str(cfg.get("Image", ""))
        sid = labels_str.get(_DOCKER_SESSION_LABEL)

        if target_session_ids is not None and sid not in target_session_ids:
            continue
        target_label = f"container:{cname or cid[:12]}"
        stopped, stop_reason = _container_is_definitely_stopped(raw_state)
        if not stopped:
            results.append(ProofCandidate("docker", target_label, False, skip_reason=stop_reason))
            continue
        prot = _is_docker_protected([cname, img_name, cid], labels_str, policy)
        if prot:
            results.append(ProofCandidate("docker", target_label, False, skip_reason=prot))
            continue
        if not sid:
            results.append(
                ProofCandidate(
                    "docker",
                    target_label,
                    False,
                    skip_reason="stopped container lacks dev-guard.session label",
                )
            )
            continue
        img_ref = _container_image_ref(c)
        if img_ref and image_sids.get(img_ref) == sid:
            results.append(
                ProofCandidate(
                    "docker",
                    target_label,
                    False,
                    skip_reason="container may have inherited dev-guard.session label from image",
                )
            )
            continue
        if target_session_ids is None and not _session_is_ended(sid, state_dir):
            results.append(
                ProofCandidate(
                    "docker",
                    target_label,
                    False,
                    skip_reason=f"session {sid} is not marked ended in scratch.db",
                )
            )
            continue
        results.append(
            ProofCandidate(
                kind="docker",
                target=target_label,
                eligible=True,
                proof=f"stopped session container ({_DOCKER_SESSION_LABEL}={sid}), unprotected",
                precondition={"docker_type": "container", "object_id": cid, "session_id": sid},
                metadata={"docker_type": "container", "object_id": cid},
            )
        )
    return results


def _prove_docker_images(
    docker_bin: str,
    ref_images: set[str],
    policy: Policy,
    *,
    state_dir: Path | None,
    now_ts: float,
    target_session_ids: set[str] | None,
    inspected_images: list[dict[str, Any]] | None = None,
) -> tuple[list[ProofCandidate], list[dict[str, Any]]]:
    if inspected_images is None:
        img_rows = _docker_json_lines(
            [docker_bin, "images", "--no-trunc", "--format", "{{json .}}"]
        )
        seen_img_ids: set[str] = set()
        unique_img_ids: list[str] = []
        for row in img_rows:
            iid = str(row.get("ID", "")).strip()
            if iid and iid not in seen_img_ids:
                seen_img_ids.add(iid)
                unique_img_ids.append(iid)

        inspected_images = _docker_inspect(docker_bin, "image", unique_img_ids)
    results: list[ProofCandidate] = []
    for img in inspected_images:
        iid = str(img.get("Id", ""))
        raw_repo_tags = img.get("RepoTags")
        repo_tags_str = (
            [str(t) for t in raw_repo_tags if isinstance(t, str)]
            if isinstance(raw_repo_tags, list)
            else []
        )
        labels_str = _docker_labels(img, from_config=True)
        size_bytes = int(img.get("Size", 0) or 0)
        sid = labels_str.get(_DOCKER_SESSION_LABEL)

        if target_session_ids is not None and sid not in target_session_ids:
            continue
        is_dangling = not repo_tags_str or all(t == "<none>:<none>" for t in repo_tags_str)
        display_name = repo_tags_str[0] if repo_tags_str and not is_dangling else iid[:19]
        target_label = f"image:{display_name}"

        if iid in ref_images or any(t in ref_images for t in repo_tags_str):
            results.append(
                ProofCandidate(
                    "docker", target_label, False, skip_reason="image referenced by container"
                )
            )
            continue
        prot = _is_docker_protected([*repo_tags_str, iid], labels_str, policy)
        if prot:
            results.append(ProofCandidate("docker", target_label, False, skip_reason=prot))
            continue
        if target_session_ids is not None:
            results.append(
                ProofCandidate(
                    kind="docker",
                    target=target_label,
                    eligible=True,
                    proof=f"unreferenced thread image ({_DOCKER_SESSION_LABEL}={sid}), unprotected",
                    bytes_estimate=size_bytes,
                    precondition={"docker_type": "image", "object_id": iid, "session_id": sid},
                    metadata={"docker_type": "image", "object_id": iid},
                )
            )
            continue
        if not is_dangling:
            results.append(
                ProofCandidate(
                    "docker",
                    target_label,
                    False,
                    skip_reason="unused tagged image retained for manual review",
                    bytes_estimate=size_bytes,
                )
            )
            continue
        if sid:
            if not _session_is_ended(sid, state_dir):
                results.append(
                    ProofCandidate(
                        "docker",
                        target_label,
                        False,
                        skip_reason=f"session {sid} is not marked ended in scratch.db",
                    )
                )
                continue
            proof_str = f"dangling unreferenced ended-session image ({_DOCKER_SESSION_LABEL}={sid})"
        else:
            created_ts = _parse_docker_timestamp(str(img.get("Created", "")))
            if created_ts is None or created_ts > now_ts:
                results.append(
                    ProofCandidate(
                        "docker",
                        target_label,
                        False,
                        skip_reason="cannot verify dangling image age",
                    )
                )
                continue
            if (now_ts - created_ts) < policy.docker_until_hours * 3600:
                results.append(
                    ProofCandidate(
                        "docker",
                        target_label,
                        False,
                        skip_reason=f"dangling image newer than {policy.docker_until_hours}h",
                    )
                )
                continue
            proof_str = f"dangling unreferenced image older than {policy.docker_until_hours}h"
        results.append(
            ProofCandidate(
                kind="docker",
                target=target_label,
                eligible=True,
                proof=proof_str,
                bytes_estimate=size_bytes,
                precondition={"docker_type": "image", "object_id": iid, "session_id": sid},
                metadata={"docker_type": "image", "object_id": iid},
            )
        )
    return results, inspected_images


def _normalize_docker_repo(repo_or_tag: str) -> str:
    """Normalize a Docker repository/tag string to its bare repository name."""
    s = repo_or_tag.strip()
    if "@" in s:
        s = s.split("@", 1)[0]
    last_colon = s.rfind(":")
    last_slash = s.rfind("/")
    if last_colon > last_slash:
        s = s[:last_colon]
    for prefix in ("docker.io/library/", "registry-1.docker.io/library/", "library/"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    return s.lower()


def _select_preferred_helper_image(by_repo: dict[str, str]) -> str | None:
    for preferred in _DOCKER_HELPER_IMAGE_REPOS:
        if preferred in by_repo:
            return by_repo[preferred]
    return None


def _pick_helper_image_from_inspected(images: Sequence[dict[str, Any]]) -> str | None:
    """Select an already-local busybox/alpine image ID for read-only volume emptiness probes."""
    by_repo: dict[str, str] = {}
    for img in images:
        iid = str(img.get("Id", "")).strip()
        if not iid or iid.startswith("-"):
            continue
        raw_tags = img.get("RepoTags")
        if not isinstance(raw_tags, list):
            continue
        for tag in raw_tags:
            if not isinstance(tag, str) or not tag or tag == "<none>:<none>":
                continue
            repo = _normalize_docker_repo(tag)
            if repo in _DOCKER_HELPER_IMAGE_REPOS and repo not in by_repo:
                by_repo[repo] = iid
    return _select_preferred_helper_image(by_repo)


def find_local_helper_image(docker_bin: str) -> str | None:
    """Find an already-local busybox/alpine image without ever pulling from a registry."""
    try:
        img_rows = _docker_json_lines(
            [docker_bin, "images", "--no-trunc", "--format", "{{json .}}"]
        )
    except ProofError:
        # Fail closed: returning None causes callers to retain anonymous volumes.
        return None
    by_repo: dict[str, str] = {}
    missing_repo_ids: list[str] = []
    seen_ids: set[str] = set()
    for row in img_rows:
        iid = str(row.get("ID", "")).strip()
        if not iid or iid.startswith("-"):
            continue
        repo_raw = row.get("Repository")
        tag_raw = row.get("Tag")
        if isinstance(repo_raw, str) and repo_raw and repo_raw != "<none>":
            if tag_raw == "<none>":
                continue
            repo = _normalize_docker_repo(repo_raw)
            if repo in _DOCKER_HELPER_IMAGE_REPOS and repo not in by_repo:
                by_repo[repo] = iid
        elif iid not in seen_ids:
            seen_ids.add(iid)
            missing_repo_ids.append(iid)
    picked = _select_preferred_helper_image(by_repo)
    if picked is not None:
        return picked
    if not missing_repo_ids:
        return None
    try:
        inspected = _docker_inspect(docker_bin, "image", missing_repo_ids)
    except ProofError:
        # Fail closed: returning None causes callers to retain anonymous volumes.
        return None
    return _pick_helper_image_from_inspected(inspected)


def _run_volcheck_helper(
    docker_bin: str,
    helper_image: str,
    mounts: Sequence[tuple[str, str]],
    script: str,
    *,
    timeout: float,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Run a hardened, labelled, read-only, networkless local helper container with cleanup."""
    helper_name = f"safe-clean-volcheck-{secrets.token_hex(8)}"
    cmd = [
        docker_bin,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        helper_name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--label",
        f"{_DOCKER_HELPER_LABEL_KEY}={_DOCKER_HELPER_LABEL_VAL}",
    ]
    for vname, target in mounts:
        cmd.extend(["--mount", f"type=volume,source={vname},target={target},readonly"])
    cmd.extend(["--entrypoint", "/bin/sh", helper_image, "-c", script])

    needs_cleanup = True
    try:
        proc = _run_cmd(cmd, timeout=timeout)
        if proc.returncode != 0:
            return None, proc.stderr.strip() or f"exit {proc.returncode}"
        needs_cleanup = False
        return proc, None
    except ProofError as exc:
        return None, str(exc)
    finally:
        if needs_cleanup:
            with contextlib.suppress(ProofError, OSError):
                _run_cmd([docker_bin, "rm", "-f", "--", helper_name], timeout=10.0)


def _is_docker_volume_empty(
    docker_bin: str,
    vname: str,
    helper_image: str | None,
) -> tuple[bool, str | None]:
    """Prove a Docker volume is empty via a labelled, read-only, networkless helper container."""
    if not helper_image:
        return (
            False,
            "cannot verify anonymous volume is empty (no local busybox/alpine helper image)",
        )
    if not _DOCKER_VOLUME_NAME_RE.fullmatch(vname):
        return False, f"cannot safely mount volume {vname!r} for emptiness check"

    proc, err = _run_volcheck_helper(
        docker_bin,
        helper_image,
        [(vname, "/mnt/vol")],
        "ls -A /mnt/vol",
        timeout=15.0,
    )
    if proc is None:
        return False, f"cannot verify anonymous volume is empty: {err}"
    if proc.stderr.strip():
        snippet = proc.stderr.strip()[:120]
        return False, f"cannot verify anonymous volume is empty: unexpected stderr ({snippet})"
    if proc.stdout != "":
        return False, "anonymous volume is not empty"
    return True, None


def _probe_docker_volumes_empty_chunk(
    docker_bin: str,
    vnames: Sequence[str],
    helper_image: str,
) -> dict[str, tuple[bool, str | None]] | None:
    """Batch-probe a chunk of validated volumes in one read-only helper container.

    Returns None on any unexpected error/output so callers fall back to per-volume probes.
    """
    mounts = [(vname, f"/mnt/v{idx}") for idx, vname in enumerate(vnames)]
    mount_to_vol = {target: vname for vname, target in mounts}
    targets = [target for _vname, target in mounts]
    # Append sentinel `x` after `ls -A` so filenames containing only newlines are preserved.
    script = (
        f"for d in {' '.join(targets)}; do "
        '[ -d "$d" ] || exit 2; '
        'out=$(ls -A "$d" && printf x) || exit 2; '
        'if [ "$out" = x ]; then printf "EMPTY %s\\n" "$d"; '
        'else printf "NONEMPTY %s\\n" "$d"; fi; '
        "done"
    )
    proc, _err = _run_volcheck_helper(docker_bin, helper_image, mounts, script, timeout=20.0)
    if proc is None or proc.stderr.strip():
        return None
    parsed: dict[str, tuple[bool, str | None]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split(" ", 1)
        if len(parts) != 2 or parts[1] not in mount_to_vol:
            return None
        status, target = parts
        vname = mount_to_vol[target]
        if vname in parsed:
            return None
        if status == "EMPTY":
            parsed[vname] = (True, None)
        elif status == "NONEMPTY":
            parsed[vname] = (False, "anonymous volume is not empty")
        else:
            return None
    if len(parsed) != len(vnames):
        return None
    return parsed


def _check_docker_volumes_empty(
    docker_bin: str,
    vnames: Sequence[str],
    helper_image: str | None,
) -> dict[str, tuple[bool, str | None]]:
    """Verify emptiness for multiple anonymous volumes, batching when >1 valid volume."""
    if not helper_image:
        reason = "cannot verify anonymous volume is empty (no local busybox/alpine helper image)"
        return {v: (False, reason) for v in vnames}
    outcomes: dict[str, tuple[bool, str | None]] = {}
    valid: list[str] = []
    for vname in vnames:
        if not _DOCKER_VOLUME_NAME_RE.fullmatch(vname):
            outcomes[vname] = (False, f"cannot safely mount volume {vname!r} for emptiness check")
        else:
            valid.append(vname)
    if len(valid) == 1:
        outcomes[valid[0]] = _is_docker_volume_empty(docker_bin, valid[0], helper_image)
        return outcomes
    for start in range(0, len(valid), _DOCKER_VOLCHECK_BATCH_SIZE):
        chunk = valid[start : start + _DOCKER_VOLCHECK_BATCH_SIZE]
        batch = _probe_docker_volumes_empty_chunk(docker_bin, chunk, helper_image)
        if batch is not None:
            outcomes.update(batch)
        else:
            for vname in chunk:
                outcomes[vname] = _is_docker_volume_empty(docker_bin, vname, helper_image)
    return outcomes


def _prove_docker_volumes(
    docker_bin: str,
    ref_volumes: set[str],
    policy: Policy,
    *,
    state_dir: Path | None,
    target_session_ids: set[str] | None,
    helper_image: str | None = None,
) -> list[ProofCandidate]:
    vol_rows = _docker_json_lines([docker_bin, "volume", "ls", "--format", "{{json .}}"])
    vol_names = [str(r.get("Name", "")).strip() for r in vol_rows if str(r.get("Name", "")).strip()]
    inspected_vols = _docker_inspect(docker_bin, "volume", vol_names)

    # Pre-check unattached anonymous volumes without session labels in batches.
    anon_to_probe: list[str] = []
    if target_session_ids is None:
        for vol in inspected_vols:
            vname = str(vol.get("Name", ""))
            labels_str = _docker_labels(vol, from_config=False)
            if (
                vname not in ref_volumes
                and not _is_docker_protected([vname], labels_str, policy)
                and not labels_str.get(_DOCKER_SESSION_LABEL)
                and _DOCKER_ANON_VOL_LABEL in labels_str
            ):
                anon_to_probe.append(vname)
    empty_results = (
        _check_docker_volumes_empty(docker_bin, anon_to_probe, helper_image)
        if anon_to_probe
        else {}
    )

    results: list[ProofCandidate] = []
    for vol in inspected_vols:
        vname = str(vol.get("Name", ""))
        labels_str = _docker_labels(vol, from_config=False)
        sid = labels_str.get(_DOCKER_SESSION_LABEL)

        if target_session_ids is not None and sid not in target_session_ids:
            continue
        target_label = f"volume:{vname}"
        if vname in ref_volumes:
            results.append(
                ProofCandidate(
                    "docker", target_label, False, skip_reason="volume attached to container"
                )
            )
            continue
        prot = _is_docker_protected([vname], labels_str, policy)
        if prot:
            results.append(ProofCandidate("docker", target_label, False, skip_reason=prot))
            continue
        is_anon = _DOCKER_ANON_VOL_LABEL in labels_str
        if sid:
            if target_session_ids is None and not _session_is_ended(sid, state_dir):
                results.append(
                    ProofCandidate(
                        "docker",
                        target_label,
                        False,
                        skip_reason=f"session {sid} is not marked ended in scratch.db",
                    )
                )
                continue
            if not is_anon:
                # A session label proves who created a named volume, not that it is disposable.
                results.append(
                    ProofCandidate(
                        "docker", target_label, False, skip_reason="named volume retained"
                    )
                )
                continue
            proof_str = f"unattached ended-session volume ({_DOCKER_SESSION_LABEL}={sid})"
        elif is_anon and target_session_ids is None:
            is_empty, empty_reason = empty_results.get(
                vname, (False, "anonymous volume is not provably empty")
            )
            if not is_empty:
                results.append(
                    ProofCandidate(
                        "docker",
                        target_label,
                        False,
                        skip_reason=empty_reason or "anonymous volume is not provably empty",
                    )
                )
                continue
            proof_str = "unattached anonymous volume verified empty (read-only probe)"
        else:
            results.append(
                ProofCandidate("docker", target_label, False, skip_reason="named volume retained")
            )
            continue
        results.append(
            ProofCandidate(
                kind="docker",
                target=target_label,
                eligible=True,
                proof=proof_str,
                precondition={"docker_type": "volume", "object_id": vname, "session_id": sid},
                metadata={"docker_type": "volume", "object_id": vname},
            )
        )
    return results


def _prove_docker_build_cache(docker_bin: str, policy: Policy) -> list[ProofCandidate]:
    df_rows = _docker_json_lines([docker_bin, "system", "df", "--format", "{{json .}}"])
    for row in df_rows:
        if str(row.get("Type", "")).lower() == "build cache":
            reclaimable_bytes = _parse_docker_size(str(row.get("Reclaimable", "0B")))
            if reclaimable_bytes > 0:
                return [
                    ProofCandidate(
                        kind="docker",
                        target=f"build-cache:until={policy.docker_until_hours}h",
                        eligible=True,
                        proof=f"build cache older than {policy.docker_until_hours}h",
                        bytes_estimate=reclaimable_bytes,
                        precondition={
                            "docker_type": "build_cache",
                            "until_hours": policy.docker_until_hours,
                        },
                        metadata={"docker_type": "build_cache"},
                    )
                ]
            break
    return []


def prove_docker(
    policy: Policy,
    *,
    state_dir: Path | None = None,
    docker_bin: str = "docker",
    now_epoch: float | None = None,
    target_session_ids: set[str] | None = None,
    assume_containers_removed: bool = False,
) -> list[ProofCandidate]:
    """Enumerate and prove Docker cleanup candidates (fail-closed on missing prefixes/errors).

    With `assume_containers_removed`, references held only by eligible containers are ignored,
    so a dry-run can preview callers that re-prove images/volumes after removing containers.
    """
    if not policy.protected_docker_prefixes:
        raise PolicyError(
            "protected_docker_prefixes must be non-empty in policy.json before Docker cleanup"
        )

    now_ts = time.time() if now_epoch is None else now_epoch
    containers, ref_images, ref_volumes, vanished_cids = _collect_docker_container_refs(docker_bin)
    results: list[ProofCandidate] = []
    if target_session_ids is None:
        for vcid in vanished_cids:
            results.append(
                ProofCandidate(
                    "docker",
                    f"container:{vcid[:12]}",
                    False,
                    skip_reason="container vanished during scan",
                )
            )
    img_rows = _docker_json_lines([docker_bin, "images", "--no-trunc", "--format", "{{json .}}"])
    img_ids = list(
        dict.fromkeys(
            str(r.get("ID", "")).strip() for r in img_rows if str(r.get("ID", "")).strip()
        )
    )
    inspected_images = _docker_inspect(docker_bin, "image", img_ids)
    image_sids = _image_session_labels_from_inspected(inspected_images)

    container_results = _prove_docker_containers(
        containers,
        policy,
        image_sids=image_sids,
        state_dir=state_dir,
        target_session_ids=target_session_ids,
    )
    results.extend(container_results)
    if assume_containers_removed:
        removable_ids = {c.metadata["object_id"] for c in container_results if c.eligible}
        ref_images, ref_volumes = _docker_container_refs(
            [c for c in containers if str(c.get("Id", "")) not in removable_ids]
        )
    image_results, _ = _prove_docker_images(
        docker_bin,
        ref_images,
        policy,
        state_dir=state_dir,
        now_ts=now_ts,
        target_session_ids=target_session_ids,
        inspected_images=inspected_images,
    )
    results.extend(image_results)
    helper_image = _pick_helper_image_from_inspected(inspected_images)
    results.extend(
        _prove_docker_volumes(
            docker_bin,
            ref_volumes,
            policy,
            state_dir=state_dir,
            target_session_ids=target_session_ids,
            helper_image=helper_image,
        )
    )
    if target_session_ids is None:
        results.extend(_prove_docker_build_cache(docker_bin, policy))
    return results


def apply_docker_delete(
    plan_item: dict[str, Any],
    policy: Policy,
    *,
    run_id: str,
    state_dir: Path | None = None,
    docker_bin: str = "docker",
    now: datetime | None = None,
    now_epoch: float | None = None,
    target_session_ids: set[str] | None = None,
    helper_image: str | None | object = _UNSET_HELPER_IMAGE,
) -> ApplyResult:
    """Re-verify Docker object references, policy, dangling, and session state before deletion."""
    if not policy.protected_docker_prefixes:
        raise PolicyError(
            "protected_docker_prefixes must be non-empty in policy.json before Docker deletion"
        )

    pre = plan_item.get("precondition", {})
    docker_type = str(pre.get("docker_type", ""))
    target = str(plan_item["target"])
    proof = str(plan_item.get("proof", ""))
    bytes_est = int(plan_item.get("bytes_estimate", 0))

    if docker_type == "build_cache":
        raw_until = pre.get("until_hours", policy.docker_until_hours)
        if isinstance(raw_until, bool) or not isinstance(raw_until, int) or raw_until <= 0:
            return ApplyResult(
                "docker",
                target,
                "skipped",
                skip_reason=f"invalid build_cache until_hours: {raw_until!r}",
            )
        until_hours = max(raw_until, policy.docker_until_hours)
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="docker",
            target=target,
            status="pending",
            proof=proof,
            now=now,
        )
        proc = _run_cmd(
            [docker_bin, "builder", "prune", "--force", "--filter", f"until={until_hours}h"],
            timeout=60.0,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"docker builder prune exited {proc.returncode}"
            append_audit_record(
                state_dir,
                run_id=run_id,
                kind="docker",
                target=target,
                status="failed",
                proof=proof,
                error=err,
                now=now,
            )
            return ApplyResult("docker", target, "failed", proof=proof, error=err)
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="docker",
            target=target,
            status="deleted",
            bytes_freed=bytes_est,
            proof=proof,
            now=now,
        )
        return ApplyResult("docker", target, "removed", proof=proof, bytes_freed=bytes_est)

    if docker_type not in ("container", "image", "volume"):
        return ApplyResult(
            "docker", target, "skipped", skip_reason=f"unsupported docker_type {docker_type!r}"
        )

    object_id = str(pre.get("object_id", ""))
    if not object_id or object_id.startswith("-"):
        return ApplyResult("docker", target, "skipped", skip_reason="invalid Docker object_id")

    # Re-verify container references (for images/volumes) and object state right before deleting.
    try:
        if docker_type in ("image", "volume"):
            _, ref_images, ref_volumes, _ = _collect_docker_container_refs(docker_bin)
        else:
            ref_images, ref_volumes = set(), set()
        inspected = _docker_inspect(docker_bin, docker_type, [object_id])
    except ProofError as exc:
        return ApplyResult(
            "docker", target, "skipped", skip_reason=f"pre-apply inspect failed: {exc}"
        )

    if not inspected:
        return ApplyResult("docker", target, "skipped", skip_reason="Docker object vanished")
    obj = inspected[0]
    now_ts = time.time() if now_epoch is None else now_epoch

    if docker_type == "container":
        stopped, stop_reason = _container_is_definitely_stopped(obj.get("State"))
        if not stopped:
            return ApplyResult(
                "docker",
                target,
                "skipped",
                skip_reason=f"container not stopped since dry-run: {stop_reason}",
            )
        raw_cfg = obj.get("Config")
        cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
        labels = _docker_labels(obj, from_config=True)
        prot = _is_docker_protected(
            [str(obj.get("Name", "")), str(cfg.get("Image", "")), object_id], labels, policy
        )
        if prot:
            return ApplyResult("docker", target, "skipped", skip_reason=prot)
        sid = labels.get(_DOCKER_SESSION_LABEL)
        if sid:
            img_ref = _container_image_ref(obj)
            if img_ref:
                try:
                    img_sids = _image_session_labels(docker_bin, [img_ref])
                except ProofError as exc:
                    return ApplyResult(
                        "docker",
                        target,
                        "skipped",
                        skip_reason=f"pre-apply image inspect failed: {exc}",
                    )
                if img_sids.get(img_ref) == sid:
                    return ApplyResult(
                        "docker",
                        target,
                        "skipped",
                        skip_reason=(
                            "container may have inherited dev-guard.session label from image"
                        ),
                    )
        if target_session_ids is not None:
            if sid not in target_session_ids:
                return ApplyResult(
                    "docker", target, "skipped", skip_reason="container session mismatch"
                )
        elif not sid or not _session_is_ended(sid, state_dir):
            return ApplyResult(
                "docker", target, "skipped", skip_reason="session active or label missing"
            )
        # Never pass `-v` here: attached volumes go through full volume policy & ref checks.
        del_cmd = [docker_bin, "rm", "--", object_id]
    elif docker_type == "image":
        raw_repo_tags = obj.get("RepoTags")
        repo_tags = (
            [str(t) for t in raw_repo_tags if isinstance(t, str)]
            if isinstance(raw_repo_tags, list)
            else []
        )
        if object_id in ref_images or any(t in ref_images for t in repo_tags):
            return ApplyResult(
                "docker", target, "skipped", skip_reason="image now referenced by a container"
            )
        labels = _docker_labels(obj, from_config=True)
        prot = _is_docker_protected([*repo_tags, object_id], labels, policy)
        if prot:
            return ApplyResult("docker", target, "skipped", skip_reason=prot)
        sid = labels.get(_DOCKER_SESSION_LABEL)
        if target_session_ids is not None:
            if sid not in target_session_ids:
                return ApplyResult(
                    "docker", target, "skipped", skip_reason="image session mismatch"
                )
        else:
            is_dangling = not repo_tags or all(t == "<none>:<none>" for t in repo_tags)
            if not is_dangling:
                return ApplyResult(
                    "docker", target, "skipped", skip_reason="image was tagged after dry-run"
                )
            if sid:
                if not _session_is_ended(sid, state_dir):
                    return ApplyResult(
                        "docker", target, "skipped", skip_reason="image session no longer ended"
                    )
            else:
                created_ts = _parse_docker_timestamp(str(obj.get("Created", "")))
                if (
                    created_ts is None
                    or created_ts > now_ts
                    or (now_ts - created_ts) < policy.docker_until_hours * 3600
                ):
                    return ApplyResult(
                        "docker", target, "skipped", skip_reason="dangling image age check failed"
                    )
        del_cmd = [docker_bin, "rmi", "--", object_id]
    else:
        if object_id in ref_volumes:
            return ApplyResult(
                "docker", target, "skipped", skip_reason="volume now attached to a container"
            )
        labels = _docker_labels(obj, from_config=False)
        prot = _is_docker_protected([object_id], labels, policy)
        if prot:
            return ApplyResult("docker", target, "skipped", skip_reason=prot)
        sid = labels.get(_DOCKER_SESSION_LABEL)
        if target_session_ids is not None:
            if sid not in target_session_ids:
                return ApplyResult(
                    "docker", target, "skipped", skip_reason="volume session mismatch"
                )
        elif sid and not _session_is_ended(sid, state_dir):
            return ApplyResult("docker", target, "skipped", skip_reason="session active")
        if _DOCKER_ANON_VOL_LABEL not in labels:
            return ApplyResult("docker", target, "skipped", skip_reason="named volume retained")
        if not sid:
            resolved_helper = (
                find_local_helper_image(docker_bin)
                if helper_image is _UNSET_HELPER_IMAGE
                else (helper_image if isinstance(helper_image, str) else None)
            )
            is_empty, empty_reason = _is_docker_volume_empty(docker_bin, object_id, resolved_helper)
            if not is_empty:
                return ApplyResult(
                    "docker",
                    target,
                    "skipped",
                    skip_reason=f"pre-apply volume emptiness check failed: {empty_reason}",
                )
        del_cmd = [docker_bin, "volume", "rm", "--", object_id]

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="docker",
        target=target,
        status="pending",
        proof=proof,
        now=now,
    )
    proc = _run_cmd(del_cmd, timeout=30.0)
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"{' '.join(del_cmd[:2])} exited {proc.returncode}"
        append_audit_record(
            state_dir,
            run_id=run_id,
            kind="docker",
            target=target,
            status="failed",
            proof=proof,
            error=err,
            now=now,
        )
        return ApplyResult("docker", target, "failed", proof=proof, error=err)

    append_audit_record(
        state_dir,
        run_id=run_id,
        kind="docker",
        target=target,
        status="deleted",
        bytes_freed=bytes_est,
        proof=proof,
        now=now,
    )
    return ApplyResult("docker", target, "removed", proof=proof, bytes_freed=bytes_est)
