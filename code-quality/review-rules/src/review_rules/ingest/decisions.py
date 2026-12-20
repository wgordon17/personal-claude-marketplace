"""dev-guard review-decisions.json ingest adapter."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review_rules import db, rules
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    ingest_event,
)
from review_rules.paths import StoreInsecure, read_json_nofollow
from review_rules.redact import redact_event

_MEMORY_DIRS = frozenset({"hack", ".local", "scratch", ".dev"})
_PRUNE_DIRS = frozenset({".git", ".venv", "node_modules"})
_MAX_DEPTH = 6
_MAX_GIT_HOPS = 64
_MAX_DECISIONS_BYTES = 1_048_576


def _verify_no_symlink_segments(walk_root: Path, target: Path) -> bool:
    try:
        rel_parts = target.relative_to(walk_root).parts
    except ValueError:
        return False
    cur = walk_root
    try:
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
    except OSError:
        return False
    for part in rel_parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
    try:
        st = os.lstat(target)
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)


def _has_git_ancestor(start_dir: Path) -> bool:
    cur = start_dir
    for _ in range(_MAX_GIT_HOPS):
        try:
            os.lstat(cur / ".git")
            return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent
    return True


def _is_safe_untracked(file_dir: Path) -> bool:
    try:
        proc = rules.run_git(
            file_dir,
            ["ls-files", "--error-unmatch", "--", "review-decisions.json"],
            ceiling=False,
            env_overrides={"LC_ALL": "C"},
        )
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError):
        return False
    if proc.returncode == 0:
        return False
    if proc.returncode == 1:
        return True
    if proc.returncode == 128:
        return "not a git repository" in proc.stderr.lower() and not _has_git_ancestor(file_dir)
    return False


def _derive_repo_root(file_dir: Path, walk_root: Path) -> str:
    try:
        proc = rules.run_git(file_dir, ["rev-parse", "--show-toplevel"], ceiling=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (subprocess.TimeoutExpired, OSError, UnicodeDecodeError):
        pass
    cur = file_dir
    while True:
        if cur.name in _MEMORY_DIRS and cur.parent != cur:
            return str(cur.parent)
        if cur == walk_root:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return str(file_dir)


def _redact_optional_field(val: Any) -> str | None:
    if not isinstance(val, str) or not val.strip():
        return None
    res = redact_event(val)
    if res.action == "drop" or not res.text.strip():
        return None
    return res.text


def _discover_decision_files(cli_roots: Sequence[Path]) -> list[tuple[Path, Path]]:
    if cli_roots:
        walk_roots = [Path(os.path.abspath(os.path.expanduser(str(r)))) for r in cli_roots]
    else:
        walk_roots = [Path.home() / "SynologyDrive" / "ActiveProjects"]

    found: list[tuple[Path, Path]] = []
    for walk_root in walk_roots:
        try:
            st = os.lstat(walk_root)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        for dirpath, dirnames, filenames in os.walk(walk_root, followlinks=False):
            cur_dir = Path(dirpath)
            rel_parts = cur_dir.relative_to(walk_root).parts
            if len(rel_parts) >= _MAX_DEPTH:
                dirnames[:] = []
            else:
                dirnames[:] = sorted(d for d in dirnames if d not in _PRUNE_DIRS)
            if "review-decisions.json" not in filenames:
                continue
            in_memory_dir = any(seg in _MEMORY_DIRS for seg in rel_parts) or (
                walk_root.name in _MEMORY_DIRS
            )
            if not in_memory_dir:
                continue
            target = cur_dir / "review-decisions.json"
            if not _verify_no_symlink_segments(walk_root, target):
                continue
            found.append((walk_root, target))
    return found


def ingest_decisions(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
) -> IngestStats:
    """Ingest untracked dev-guard review-decisions.json files."""
    _ = config, since
    stats = IngestStats(source="dev_guard")
    repo_resolver = resolver or RepoResolver()

    for walk_root, file_path in _discover_decision_files(roots):
        file_dir = file_path.parent
        if not _is_safe_untracked(file_dir):
            continue
        try:
            payload = read_json_nofollow(
                file_path, max_bytes=_MAX_DECISIONS_BYTES, require_private=False
            )
        except (OSError, ValueError, StoreInsecure, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        decisions = payload.get("decisions")
        if not isinstance(decisions, list):
            continue

        stats.files += 1
        repo_root = _derive_repo_root(file_dir, walk_root)
        repo = repo_resolver.resolve(repo_root)
        session_id = f"dg:{repo_root}"

        with db.transaction(conn):
            for entry in decisions:
                if not isinstance(entry, dict):
                    continue
                stats.read += 1
                stats.maybe_report_progress()

                decision = entry.get("decision")
                if not isinstance(decision, str) or not decision.strip():
                    continue
                if decision.strip().lower() == "defer":
                    continue

                fingerprint = entry.get("fingerprint")
                if not isinstance(fingerprint, str) or not fingerprint:
                    continue

                native_id = hashlib.sha256(f"{file_dir}|{fingerprint}".encode()).hexdigest()[:32]
                thread_state = json.dumps(
                    {
                        "file": _redact_optional_field(entry.get("file")),
                        "category": _redact_optional_field(entry.get("category")),
                        "description_snippet": _redact_optional_field(
                            entry.get("description_snippet")
                        ),
                    }
                )
                ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": native_id,
                        "session_id": session_id,
                        "ts": entry.get("decided_at"),
                        "cwd": repo_root,
                        "repo": repo,
                        "branch": None,
                        "author_class": "owner",
                        "kind": "decision",
                        "text": decision,
                        "thread_state": thread_state,
                    },
                    allow_redecision=True,
                    stats=stats,
                )

    return stats
