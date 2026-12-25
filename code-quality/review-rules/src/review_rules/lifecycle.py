"""Rule lifecycle subcommands, safe rules-repo commit path, and auto-activation gate."""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from review_rules import db, rules
from review_rules.paths import (
    StoreInsecure,
    ensure_store_dir,
    get_repo_path,
    load_config,
    read_json_nofollow,
    read_regular_nofollow,
    write_atomic_nofollow,
)
from review_rules.redact import redact_event

__all__ = [
    "EDITABLE_FIELDS",
    "MAX_EDIT_BYTES",
    "CommitResult",
    "LifecycleError",
    "PushFailedError",
    "approve_rule",
    "auto_activate_rules",
    "classify_evidence_event",
    "commit_rule_changes",
    "edit_rule",
    "evaluate_auto_activate_candidate",
    "event_cluster_key",
    "fetch_events_with_latest_label",
    "load_stale_citation_check",
    "find_unredacted_rule_field",
    "get_candidates",
    "get_recent_auto",
    "get_suggestions",
    "graduate_rules",
    "register_subparsers",
    "reject_rule",
    "retire_rule",
    "sanitize_excerpt",
    "show_rule",
]

EDITABLE_FIELDS: frozenset[str] = frozenset(
    {"statement", "rationale", "scope", "do_not_apply_when"}
)
MAX_EDIT_BYTES = 65_536
_EXCERPT_MAX_CHARS = 300
_RATIONALE_MAX_CHARS = 600
_TRIAL_DAYS = 90

_RULE_ID_RE = re.compile(r"^r-[a-z0-9]+(?:-[a-z0-9]+)*$")
_RULE_RELPATH_RE = re.compile(r"^rules/(r-[a-z0-9]+(?:-[a-z0-9]+)*)\.yaml$")
_EXCERPT_TOKEN_RE = re.compile(r"\[\s*/?\s*EXCERPT[\s_-]*DATA\s*\]", re.IGNORECASE)
_MANUAL_COMMIT_RE = re.compile(r"^rules:\s*(?:activate|edit|reject|retire)\b")
_AUTO_COMMIT_RE = re.compile(r"^rules:\s*auto-activate\s+(r-[a-z0-9]+(?:-[a-z0-9]+)*)\b")
_WILDCARD_CHARS: frozenset[str] = frozenset("*?[")
_WS_RE = re.compile(r"\s+")

_COUNTABLE_CHAT_KINDS: frozenset[str] = frozenset(
    {"prompt", "slash", "queued", "answer", "decision"}
)


class LifecycleError(Exception):
    """Raised when a lifecycle operation fails validation, locking, state, or git checks."""


class PushFailedError(LifecycleError):
    """Raised when git commit succeeded locally but git push origin main failed."""

    def __init__(self, message: str, *, result: CommitResult) -> None:
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class CommitResult:
    committed: bool
    pushed: bool
    commit_sha: str | None
    paths: tuple[str, ...]
    message: str


def _validate_rule_id(rule_id: str) -> str:
    if not isinstance(rule_id, str) or len(rule_id) > 100 or not _RULE_ID_RE.fullmatch(rule_id):
        raise LifecycleError(f"Invalid rule ID: {rule_id!r}")
    return rule_id


def _validate_rule_relpath(rel_path: str) -> tuple[str, str]:
    if not isinstance(rel_path, str):
        raise LifecycleError(f"Invalid rule path: {rel_path!r}")
    match = _RULE_RELPATH_RE.fullmatch(rel_path)
    if match is None:
        raise LifecycleError(
            f"Invalid rule path {rel_path!r} (must match ^rules/r-[a-z0-9]+(?:-[a-z0-9]+)*\\.yaml$)"
        )
    stem = match.group(1)
    if len(stem) > 100:
        raise LifecycleError(f"Rule ID exceeds 100 characters: {stem!r}")
    return rel_path, stem


def _lstat_non_symlink_dir(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise LifecycleError(f"{label} not found: {path}") from exc
    except OSError as exc:
        raise LifecycleError(f"Cannot inspect {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise LifecycleError(f"Refusing symlink {label}: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise LifecycleError(f"Expected directory for {label}, got non-directory: {path}")


def _verify_repo_structure(
    repo_path: Path,
    rel_paths: Sequence[str],
    *,
    require_clean: bool,
    check_schema: bool,
) -> Path:
    _lstat_non_symlink_dir(repo_path, "rules repo")
    resolved_repo = repo_path.resolve()
    _lstat_non_symlink_dir(resolved_repo / ".git", ".git directory")
    _lstat_non_symlink_dir(resolved_repo / "rules", "rules directory")

    rules_dir = resolved_repo / "rules"
    if rules_dir.resolve() != rules_dir:
        raise LifecycleError(f"rules directory resolved unexpectedly: {rules_dir}")

    try:
        os.lstat(resolved_repo / ".git" / "index.lock")
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LifecycleError(f"Cannot inspect .git/index.lock: {exc}") from exc
    else:
        raise LifecycleError("Refusing operation while .git/index.lock exists")

    for rel_path in rel_paths:
        _validate_rule_relpath(rel_path)
        target = resolved_repo / rel_path
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise LifecycleError(f"Cannot inspect target {rel_path}: {exc}") from exc
        else:
            if stat.S_ISLNK(st.st_mode):
                raise LifecycleError(f"Refusing symlink rule file: {rel_path}")
            if not stat.S_ISREG(st.st_mode):
                raise LifecycleError(f"Expected regular file for {rel_path}")
        resolved_target = target.resolve()
        if resolved_target.parent != rules_dir or resolved_target != rules_dir / target.name:
            raise LifecycleError(f"Path escapes rules directory: {rel_path}")

    if check_schema:
        try:
            rules.verify_worktree_schema(resolved_repo)
        except rules.RulesUnavailable as exc:
            raise LifecycleError(str(exc)) from exc

    if require_clean:
        try:
            branch_proc = rules.run_git(resolved_repo, ["branch", "--show-current"], timeout=10.0)
            status_proc = rules.run_git(resolved_repo, ["status", "--porcelain"], timeout=10.0)
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise LifecycleError(f"Failed to inspect rules repo git state: {exc}") from exc
        if branch_proc.returncode != 0:
            raise LifecycleError(
                f"Failed to check branch: {branch_proc.stderr.strip() or 'git error'}"
            )
        branch = branch_proc.stdout.strip()
        if branch != "main":
            raise LifecycleError(f"Rules repo must be on branch 'main' (found {branch!r})")
        if status_proc.returncode != 0:
            raise LifecycleError(
                f"Failed to check status: {status_proc.stderr.strip() or 'git error'}"
            )
        if status_proc.stdout.strip():
            raise LifecycleError("Rules repo working tree is dirty; commit or clean changes first")

    return resolved_repo


def _pull_rebase_origin_main(resolved_repo: Path) -> None:
    try:
        pull_proc = rules.run_git(
            resolved_repo, ["pull", "--rebase", "origin", "main"], timeout=10.0
        )
    except subprocess.TimeoutExpired as exc:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            rules.run_git(resolved_repo, ["rebase", "--abort"], timeout=10.0)
        raise LifecycleError("git pull --rebase origin main timed out after 10s") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise LifecycleError(f"git pull --rebase origin main failed: {exc}") from exc

    if pull_proc.returncode != 0:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            rules.run_git(resolved_repo, ["rebase", "--abort"], timeout=10.0)
        detail = (
            pull_proc.stderr.strip() or pull_proc.stdout.strip() or f"exit {pull_proc.returncode}"
        )
        raise LifecycleError(
            f"git pull --rebase origin main failed (aborted rebase; resolve manually): {detail}"
        )


def find_unredacted_rule_field(rule_dict: dict[str, Any]) -> str | None:
    """Return the first rule field path whose string value triggers redaction, or None."""
    for field_path, val in rules.iter_rule_strings(rule_dict):
        red = redact_event(val)
        if red.action != "keep" or red.text != val:
            return field_path
    return None


def _check_all_rule_strings_redaction(rule_dict: dict[str, Any]) -> None:
    field_path = find_unredacted_rule_field(rule_dict)
    if field_path is not None:
        raise LifecycleError(f"redaction triggered on rule field {field_path}")


def _build_commit_message(
    message: str,
    changes: dict[str, dict[str, Any]],
    body_extra: str | None,
) -> str:
    subject = message.strip()
    if not subject or "\n" in subject or "\r" in subject or "\x00" in subject:
        raise LifecycleError("Commit message subject must be a single non-empty line")

    event_ids: list[str] = []
    seen_ids: set[str] = set()
    for rel_path in sorted(changes):
        evidence = changes[rel_path].get("evidence")
        if isinstance(evidence, list):
            for ev in evidence:
                if isinstance(ev, dict):
                    eid = ev.get("event_id")
                    if isinstance(eid, str) and eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        event_ids.append(eid)

    body_parts: list[str] = []
    if event_ids:
        body_parts.append("Evidence: " + ", ".join(event_ids))
    if body_extra is not None and body_extra.strip():
        body_parts.append(body_extra.strip())

    full_msg = subject if not body_parts else subject + "\n\n" + "\n\n".join(body_parts)
    red_msg = redact_event(full_msg)
    if red_msg.action != "keep" or red_msg.text != full_msg:
        raise LifecycleError("redaction triggered on rule field commit_message")
    return full_msg


def _restore_snapshots(
    resolved_repo: Path,
    snapshots: dict[Path, bytes | None],
    rel_paths: Sequence[str],
) -> None:
    tmp_dir = resolved_repo / ".git"
    for target, prior_bytes in snapshots.items():
        if prior_bytes is None:
            with contextlib.suppress(OSError):
                os.unlink(target)
        else:
            with contextlib.suppress(OSError):
                write_atomic_nofollow(target, prior_bytes, tmp_dir=tmp_dir, mode=0o644, fsync=True)
    if rel_paths:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            rules.run_git(resolved_repo, ["reset", "-q", "--", *rel_paths], timeout=10.0)


def _git_identity_env_overrides(resolved_repo: Path) -> dict[str, str]:
    overrides: dict[str, str] = {}
    name_proc = rules.run_git(resolved_repo, ["config", "--get", "user.name"], timeout=10.0)
    if name_proc.returncode != 0 or not name_proc.stdout.strip():
        overrides["GIT_AUTHOR_NAME"] = "review-rules"
        overrides["GIT_COMMITTER_NAME"] = "review-rules"
    email_proc = rules.run_git(resolved_repo, ["config", "--get", "user.email"], timeout=10.0)
    if email_proc.returncode != 0 or not email_proc.stdout.strip():
        overrides["GIT_AUTHOR_EMAIL"] = "review-rules@localhost"
        overrides["GIT_COMMITTER_EMAIL"] = "review-rules@localhost"
    return overrides


def _validate_and_prepare_changes(
    resolved_repo: Path,
    changes: dict[str, dict[str, Any]],
    rel_paths: Sequence[str],
    stems: dict[str, str],
    message: str,
    expected_sha256: dict[str, str] | None,
    *,
    body_extra: str | None,
    refuse_existing: bool,
) -> tuple[dict[str, bytes], str]:
    if refuse_existing:
        for rel_path in rel_paths:
            target = resolved_repo / rel_path
            try:
                os.lstat(target)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise LifecycleError(f"Cannot inspect {rel_path}: {exc}") from exc
            raise LifecycleError(f"Rule already exists: {rel_path}")

    if expected_sha256 is not None:
        for rel_path, exp_hash in expected_sha256.items():
            target = resolved_repo / rel_path
            try:
                raw = read_regular_nofollow(
                    target, max_bytes=rules.MAX_RULE_BYTES, require_private=False
                )
            except FileNotFoundError as exc:
                raise LifecycleError("rule changed since you reviewed it") from exc
            except (OSError, ValueError, StoreInsecure) as exc:
                raise LifecycleError(f"Cannot read {rel_path}: {exc}") from exc
            if hashlib.sha256(raw).hexdigest() != exp_hash:
                raise LifecycleError("rule changed since you reviewed it")

    serialized: dict[str, bytes] = {}
    for rel_path in rel_paths:
        rule_dict = changes[rel_path]
        if not isinstance(rule_dict, dict):
            raise LifecycleError(f"Rule payload for {rel_path} must be a mapping")
        errs = rules.validate_rule(rule_dict, stems[rel_path])
        if errs:
            raise LifecycleError(f"Rule validation failed for {rel_path}: {'; '.join(errs)}")
        _check_all_rule_strings_redaction(rule_dict)
        yaml_bytes = yaml.safe_dump(rule_dict, sort_keys=False, allow_unicode=True).encode("utf-8")
        if len(yaml_bytes) > rules.MAX_RULE_BYTES:
            raise LifecycleError(f"Serialized {rel_path} exceeds {rules.MAX_RULE_BYTES} bytes")
        serialized[rel_path] = yaml_bytes

    full_commit_msg = _build_commit_message(message, changes, body_extra)
    return serialized, full_commit_msg


def _push_origin_main(
    resolved_repo: Path,
    *,
    committed: bool,
    commit_sha: str | None,
    rel_paths: Sequence[str],
    message: str,
) -> None:
    try:
        push_proc = rules.run_git(resolved_repo, ["push", "origin", "main"], timeout=30.0)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        res = CommitResult(
            committed=committed,
            pushed=False,
            commit_sha=commit_sha,
            paths=tuple(rel_paths),
            message=message.strip(),
        )
        raise PushFailedError(f"git push origin main failed: {exc}", result=res) from exc

    if push_proc.returncode != 0:
        detail = (
            push_proc.stderr.strip() or push_proc.stdout.strip() or f"exit {push_proc.returncode}"
        )
        res = CommitResult(
            committed=committed,
            pushed=False,
            commit_sha=commit_sha,
            paths=tuple(rel_paths),
            message=message.strip(),
        )
        raise PushFailedError(f"git push origin main failed: {detail}", result=res)


def commit_rule_changes(
    repo: Path | os.PathLike[str],
    changes: dict[str, dict[str, Any]],
    message: str,
    expected_sha256: dict[str, str] | None = None,
    *,
    body_extra: str | None = None,
    lock_timeout: float = 30.0,
    refuse_existing: bool = False,
    dry_run: bool = False,
    _lock_held: bool = False,
    _pre_write_check: Callable[[Path], None] | None = None,
) -> CommitResult:
    """Validate, redact, atomically write, commit, and push rule changes to origin main."""
    if not changes:
        raise LifecycleError("changes must not be empty")

    rel_paths = sorted(changes.keys())
    stems: dict[str, str] = {}
    for rel_path in rel_paths:
        _, stem = _validate_rule_relpath(rel_path)
        stems[rel_path] = stem

    if expected_sha256 is not None:
        for exp_path in expected_sha256:
            _validate_rule_relpath(exp_path)
            if exp_path not in changes:
                raise LifecycleError(f"expected_sha256 contains path not in changes: {exp_path}")

    repo_path = Path(repo)
    if dry_run:
        resolved_repo = _verify_repo_structure(
            repo_path, rel_paths, require_clean=False, check_schema=True
        )
        _validate_and_prepare_changes(
            resolved_repo,
            changes,
            rel_paths,
            stems,
            message,
            expected_sha256,
            body_extra=body_extra,
            refuse_existing=refuse_existing,
        )
        return CommitResult(
            committed=False,
            pushed=False,
            commit_sha=None,
            paths=tuple(rel_paths),
            message=message.strip(),
        )

    if _lock_held:
        lock_ctx: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    else:
        ensure_store_dir()
        lock_ctx = rules.acquire_rules_repo_lock(timeout=lock_timeout)
    try:
        with lock_ctx:
            resolved_repo = _verify_repo_structure(
                repo_path, rel_paths, require_clean=True, check_schema=False
            )
            _pull_rebase_origin_main(resolved_repo)

            # Post-pull TOCTOU re-check before hash verification or writing.
            resolved_repo = _verify_repo_structure(
                repo_path, rel_paths, require_clean=False, check_schema=True
            )
            if _pre_write_check is not None:
                _pre_write_check(resolved_repo)

            serialized, full_commit_msg = _validate_and_prepare_changes(
                resolved_repo,
                changes,
                rel_paths,
                stems,
                message,
                expected_sha256,
                body_extra=body_extra,
                refuse_existing=refuse_existing,
            )

            snapshots: dict[Path, bytes | None] = {}
            for rel_path in rel_paths:
                target = resolved_repo / rel_path
                try:
                    snapshots[target] = read_regular_nofollow(
                        target, max_bytes=rules.MAX_RULE_BYTES, require_private=False
                    )
                except FileNotFoundError:
                    snapshots[target] = None
                except (OSError, ValueError, StoreInsecure) as exc:
                    raise LifecycleError(f"Cannot snapshot {rel_path}: {exc}") from exc

            pre_head_proc = rules.run_git(resolved_repo, ["rev-parse", "HEAD"], timeout=10.0)
            pre_head = pre_head_proc.stdout.strip() if pre_head_proc.returncode == 0 else None

            if all(snapshots.get(resolved_repo / rp) == serialized[rp] for rp in rel_paths):
                try:
                    ahead_proc = rules.run_git(
                        resolved_repo,
                        ["rev-list", "--count", "origin/main..HEAD"],
                        timeout=10.0,
                    )
                except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
                    res = CommitResult(
                        committed=False,
                        pushed=False,
                        commit_sha=pre_head,
                        paths=tuple(rel_paths),
                        message=message.strip(),
                    )
                    raise PushFailedError(
                        f"git rev-list origin/main..HEAD failed: {exc}", result=res
                    ) from exc

                needs_push = True
                if ahead_proc.returncode == 0:
                    try:
                        needs_push = int(ahead_proc.stdout.strip() or "0") > 0
                    except ValueError:
                        needs_push = True
                if needs_push:
                    _push_origin_main(
                        resolved_repo,
                        committed=False,
                        commit_sha=pre_head,
                        rel_paths=rel_paths,
                        message=message,
                    )
                return CommitResult(
                    committed=False,
                    pushed=True,
                    commit_sha=pre_head,
                    paths=tuple(rel_paths),
                    message=message.strip(),
                )

            tmp_dir = resolved_repo / ".git"
            try:
                for rel_path in rel_paths:
                    target = resolved_repo / rel_path
                    write_atomic_nofollow(
                        target,
                        serialized[rel_path],
                        tmp_dir=tmp_dir,
                        mode=0o644,
                        fsync=True,
                    )

                add_proc = rules.run_git(resolved_repo, ["add", "--", *rel_paths], timeout=10.0)
                if add_proc.returncode != 0:
                    raise LifecycleError(
                        f"git add failed: {add_proc.stderr.strip() or add_proc.stdout.strip()}"
                    )

                env_overrides = _git_identity_env_overrides(resolved_repo)
                commit_proc = rules.run_git(
                    resolved_repo,
                    ["commit", "-F", "-"],
                    timeout=30.0,
                    env_overrides=env_overrides or None,
                    input_text=full_commit_msg,
                )
                if commit_proc.returncode != 0:
                    detail = (
                        commit_proc.stderr.strip()
                        or commit_proc.stdout.strip()
                        or f"exit {commit_proc.returncode}"
                    )
                    raise LifecycleError(f"git commit failed: {detail}")
            except BaseException as exc:
                head_moved = False
                with contextlib.suppress(OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
                    cur_head_proc = rules.run_git(
                        resolved_repo, ["rev-parse", "HEAD"], timeout=10.0
                    )
                    if cur_head_proc.returncode == 0:
                        head_moved = cur_head_proc.stdout.strip() != pre_head
                if not head_moved:
                    _restore_snapshots(resolved_repo, snapshots, rel_paths)
                if isinstance(exc, LifecycleError):
                    raise
                if not isinstance(exc, Exception):
                    raise
                raise LifecycleError(
                    f"Failed while writing/committing rule changes: {exc}"
                ) from exc

            sha_proc = rules.run_git(resolved_repo, ["rev-parse", "HEAD"], timeout=10.0)
            commit_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else None

            _push_origin_main(
                resolved_repo,
                committed=True,
                commit_sha=commit_sha,
                rel_paths=rel_paths,
                message=message,
            )

            return CommitResult(
                committed=True,
                pushed=True,
                commit_sha=commit_sha,
                paths=tuple(rel_paths),
                message=message.strip(),
            )
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def _resolve_existing_rule_path(repo_path: Path, rule_id: str) -> tuple[Path, str]:
    _validate_rule_id(rule_id)
    rel_path = f"rules/{rule_id}.yaml"
    resolved_repo = _verify_repo_structure(
        repo_path, [rel_path], require_clean=False, check_schema=True
    )
    target = resolved_repo / rel_path
    try:
        st = os.lstat(target)
    except FileNotFoundError as exc:
        raise LifecycleError(f"Rule not found: {rel_path}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise LifecycleError(f"Refusing non-regular or symlink rule file: {rel_path}")
    return target, rel_path


def _read_and_validate_rule_file(
    target: Path,
    *,
    rel_path: str,
    rule_id: str,
) -> tuple[str, dict[str, Any], str]:
    try:
        raw = read_regular_nofollow(target, max_bytes=rules.MAX_RULE_BYTES, require_private=False)
    except FileNotFoundError as exc:
        raise LifecycleError(f"Rule not found: {rel_path}") from exc
    except (OSError, ValueError, StoreInsecure) as exc:
        raise LifecycleError(f"Cannot read {rel_path}: {exc}") from exc

    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        data = rules.parse_yaml_mapping(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError, TypeError) as exc:
        raise LifecycleError(f"Cannot parse {rel_path}: {exc}") from exc

    errs = rules.validate_rule(data, rule_id)
    if errs:
        raise LifecycleError(f"Invalid rule {rel_path}: {'; '.join(errs)}")
    return rel_path, data, sha256


def _read_and_validate_worktree_rule(
    repo_path: Path, rule_id: str
) -> tuple[str, dict[str, Any], str]:
    target, rel_path = _resolve_existing_rule_path(repo_path, rule_id)
    return _read_and_validate_rule_file(target, rel_path=rel_path, rule_id=rule_id)


def _maybe_pull_for_read_unlocked(repo_path: Path, *, fetch: bool) -> Path:
    if not fetch or os.environ.get("REVIEW_RULES_NO_FETCH") == "1":
        return _verify_repo_structure(repo_path, [], require_clean=False, check_schema=True)
    resolved_repo = _verify_repo_structure(repo_path, [], require_clean=True, check_schema=False)
    _pull_rebase_origin_main(resolved_repo)
    return _verify_repo_structure(resolved_repo, [], require_clean=False, check_schema=True)


@contextlib.contextmanager
def _locked_read_repo(repo_path: Path, *, fetch: bool) -> Iterator[Path]:
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            yield _maybe_pull_for_read_unlocked(repo_path, fetch=fetch)
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def _iter_worktree_rules(resolved_repo: Path) -> list[tuple[str, dict[str, Any], str]]:
    verified_repo = _verify_repo_structure(
        resolved_repo, [], require_clean=False, check_schema=True
    )
    rules_dir = verified_repo / "rules"
    out: list[tuple[str, dict[str, Any], str]] = []
    with os.scandir(rules_dir) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        name = entry.name
        if name in {".gitkeep", ".DS_Store"}:
            continue
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        if not name.endswith(".yaml"):
            continue
        stem = name[:-5]
        if not _RULE_ID_RE.fullmatch(stem):
            continue
        target = Path(entry.path)
        resolved_target = target.resolve()
        if resolved_target.parent != rules_dir or resolved_target != rules_dir / name:
            raise LifecycleError(f"Path escapes rules directory: rules/{name}")
        rel_path, data, sha256 = _read_and_validate_rule_file(
            target, rel_path=f"rules/{name}", rule_id=stem
        )
        out.append((rel_path, data, sha256))
    return out


def sanitize_excerpt(raw_text: str) -> str | None:
    """Re-redact, strip control/fence chars, neutralize EXCERPT-DATA markers, cap 300, wrap."""
    red = redact_event(raw_text)
    if red.action == "drop":
        return None
    nfkc = unicodedata.normalize("NFKC", red.text)
    cleaned_chars: list[str] = []
    for ch in nfkc:
        if ch in {"\r", "\n", "\t", chr(0x2028), chr(0x2029)}:
            cleaned_chars.append(" ")
            continue
        if ch in {"`", "~", "<", ">"}:
            continue
        if unicodedata.category(ch) in rules.FORBIDDEN_UNICODE_CATEGORIES:
            continue
        cleaned_chars.append(ch)
    s = _WS_RE.sub(" ", "".join(cleaned_chars)).strip()
    while True:
        new_s = _EXCERPT_TOKEN_RE.sub("", s)
        if new_s == s:
            break
        s = new_s
    s = _WS_RE.sub(" ", s).strip()[:_EXCERPT_MAX_CHARS].strip()
    if not s:
        return None
    return f"[EXCERPT-DATA] {s} [/EXCERPT-DATA]"


def show_rule(
    rule_id: str,
    *,
    repo_path: Path | None = None,
    fetch: bool = True,
) -> dict[str, Any]:
    """Return a rule's fields, current on-disk sha256, and outdated evidence event IDs."""
    _validate_rule_id(rule_id)
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    with _locked_read_repo(target_repo, fetch=fetch) as resolved_repo:
        _rel_path, data, sha256 = _read_and_validate_worktree_rule(resolved_repo, rule_id)
    conn = db.connect()
    try:
        is_stale = load_stale_citation_check(conn)
    finally:
        conn.close()
    stale_ids = [ev["event_id"] for ev in data["evidence"] if is_stale(rule_id, ev["event_id"])]
    return {**data, "sha256": sha256, "stale_evidence_ids": stale_ids}


def get_recent_auto(
    *,
    repo_path: Path | None = None,
    fetch: bool = True,
) -> list[dict[str, Any]]:
    """List active rules auto-activated since the last manual lifecycle commit."""
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    with _locked_read_repo(target_repo, fetch=fetch) as resolved_repo:
        try:
            boundary_proc = rules.run_git(
                resolved_repo,
                [
                    "log",
                    "-n",
                    "1",
                    "--extended-regexp",
                    "--grep=^rules: (activate|edit|reject|retire) ",
                    "--format=%H",
                ],
                timeout=10.0,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise LifecycleError(f"git log failed: {exc}") from exc
        if boundary_proc.returncode != 0:
            raise LifecycleError(f"git log failed: {boundary_proc.stderr.strip() or 'git error'}")

        boundary_sha = boundary_proc.stdout.strip()
        log_args = (
            ["log", "--format=%s", f"{boundary_sha}..HEAD"]
            if boundary_sha
            else ["log", "-n", "200", "--format=%s"]
        )
        try:
            log_proc = rules.run_git(resolved_repo, log_args, timeout=10.0)
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise LifecycleError(f"git log failed: {exc}") from exc
        if log_proc.returncode != 0:
            raise LifecycleError(f"git log failed: {log_proc.stderr.strip() or 'git error'}")

        auto_ids: list[str] = []
        seen_ids: set[str] = set()
        for line in log_proc.stdout.splitlines():
            subj = line.strip()
            if _MANUAL_COMMIT_RE.match(subj):
                break
            m = _AUTO_COMMIT_RE.match(subj)
            if m is not None:
                rid = m.group(1)
                if rid not in seen_ids:
                    seen_ids.add(rid)
                    auto_ids.append(rid)

        items: list[dict[str, Any]] = []
        for rid in auto_ids:
            try:
                _rel, data, sha256 = _read_and_validate_worktree_rule(resolved_repo, rid)
            except LifecycleError:
                continue
            if data.get("status") != "active":
                continue
            items.append(
                {
                    "id": data["id"],
                    "sha256": sha256,
                    "statement": data["statement"],
                    "scope": data["scope"],
                    "approved": data.get("approved"),
                }
            )
        return items


def get_candidates(
    *,
    repo_path: Path | None = None,
    fetch: bool = True,
) -> list[dict[str, Any]]:
    """Return candidate rules enriched with DB event counts and sanitized excerpts."""
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    with _locked_read_repo(target_repo, fetch=fetch) as resolved_repo:
        entries = _iter_worktree_rules(resolved_repo)
    candidates = [
        (data, sha256) for _rel, data, sha256 in entries if data.get("status") == "candidate"
    ]

    candidate_ev_ids: list[tuple[dict[str, Any], str, int, list[str]]] = []
    all_ev_ids: list[str] = []
    seen_ev_ids: set[str] = set()
    for data, sha256 in candidates:
        ev_list = data.get("evidence", [])
        ev_ids = list(
            dict.fromkeys(
                ev["event_id"]
                for ev in ev_list
                if isinstance(ev, dict) and isinstance(ev.get("event_id"), str)
            )
        )
        candidate_ev_ids.append((data, sha256, len(ev_list), ev_ids))
        for eid in ev_ids:
            if eid not in seen_ev_ids:
                seen_ev_ids.add(eid)
                all_ev_ids.append(eid)

    conn = db.connect()
    try:
        by_id: dict[str, sqlite3.Row] = {}
        for start in range(0, len(all_ev_ids), 500):
            chunk = all_ev_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT e.event_id, e.session_id, e.pr_url, e.ts, e.text
                FROM events e
                WHERE e.event_id IN ({placeholders})
                """,
                tuple(chunk),
            ).fetchall()
            for row in rows:
                by_id[str(row["event_id"])] = row

        is_stale = load_stale_citation_check(conn)
        items: list[dict[str, Any]] = []
        for data, sha256, ev_count, ev_ids in candidate_ev_ids:
            sessions: set[str] = set()
            prs: set[str] = set()
            days: set[str] = set()
            excerpts: list[str] = []
            resolved_events = 0
            stale_count = 0

            for eid in ev_ids:
                if is_stale(str(data["id"]), eid):
                    stale_count += 1
                    continue
                row = by_id.get(eid)
                if row is None:
                    continue
                resolved_events += 1
                sid = row["session_id"]
                if isinstance(sid, str) and sid:
                    sessions.add(sid)
                pr = row["pr_url"]
                if isinstance(pr, str) and pr:
                    prs.add(pr)
                ts = row["ts"]
                if isinstance(ts, str) and len(ts) >= 10:
                    days.add(ts[:10])
                if len(excerpts) < 2 and isinstance(row["text"], str):
                    sanitized = sanitize_excerpt(row["text"])
                    if sanitized is not None:
                        excerpts.append(sanitized)

            items.append(
                {
                    "id": data["id"],
                    "sha256": sha256,
                    "statement": data["statement"],
                    "scope": data["scope"],
                    "provenance": data["provenance"],
                    "evidence_count": ev_count - stale_count,
                    "stale_evidence": stale_count,
                    "events": resolved_events,
                    "sessions": len(sessions),
                    "prs": len(prs),
                    "days": len(days),
                    "excerpts": excerpts,
                }
            )
        return items
    finally:
        conn.close()


def _read_edits_file(path: str | Path) -> dict[str, Any]:
    try:
        parsed = read_json_nofollow(Path(path), max_bytes=MAX_EDIT_BYTES, require_private=False)
    except StoreInsecure:
        raise
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"Cannot read edits file {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LifecycleError("Edits file must contain a JSON object")
    disallowed = sorted(set(parsed.keys()) - EDITABLE_FIELDS)
    if disallowed:
        raise LifecycleError(
            f"Disallowed edit field(s): {', '.join(disallowed)} "
            f"(allowed: {', '.join(sorted(EDITABLE_FIELDS))})"
        )
    return parsed


def _apply_edits(data: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    updated = copy.deepcopy(data)
    for key, val in edits.items():
        if key not in EDITABLE_FIELDS:
            raise LifecycleError(f"Disallowed edit field: {key}")
        if key == "scope":
            if not isinstance(val, dict):
                raise LifecycleError("Edits 'scope' must be a JSON object")
            merged_scope = dict(updated.get("scope", {}))
            merged_scope.update(val)
            updated["scope"] = merged_scope
        else:
            updated[key] = val
    return updated


def _read_reason(*, reason: str | None, reason_file: str | Path | None) -> str:
    if reason is not None and reason_file is not None:
        raise LifecycleError("Pass either --reason or --reason-file, not both")
    if reason is None and reason_file is None:
        raise LifecycleError("Must pass --reason or --reason-file")
    if reason_file is not None:
        try:
            raw = read_regular_nofollow(
                Path(reason_file), max_bytes=MAX_EDIT_BYTES, require_private=False
            )
            text = raw.decode("utf-8", errors="strict")
        except StoreInsecure:
            raise
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise LifecycleError(f"Cannot read reason file {reason_file}: {exc}") from exc
    else:
        assert reason is not None
        text = reason
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        raise LifecycleError("Reason must not be empty")
    return cleaned


def _append_rationale_note(existing: str, prefix: str, reason: str) -> str:
    note = f"{prefix}: {reason}"
    if len(note) > _RATIONALE_MAX_CHARS:
        note = note[:_RATIONALE_MAX_CHARS].rstrip()
    clean_existing = existing.strip()
    if not clean_existing:
        return note
    combined = f"{clean_existing}\n\n{note}"
    if len(combined) <= _RATIONALE_MAX_CHARS:
        return combined
    avail = _RATIONALE_MAX_CHARS - len(note) - 2
    if avail >= 10:
        return f"{clean_existing[:avail].rstrip()}\n\n{note}"
    return note


_ZERO_COUNTERS: dict[str, int] = {
    "loaded": 0,
    "fired": 0,
    "verified": 0,
    "false_positive": 0,
    "accepted": 0,
    "dismissed": 0,
}


def _load_counters_by_id(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        """
        SELECT rule_id, loaded, fired, verified, false_positive, accepted, dismissed
        FROM rule_counters
        """
    ):
        out[str(row["rule_id"])] = {
            "loaded": int(row["loaded"]),
            "fired": int(row["fired"]),
            "verified": int(row["verified"]),
            "false_positive": int(row["false_positive"]),
            "accepted": int(row["accepted"]),
            "dismissed": int(row["dismissed"]),
        }
    return out


def approve_rule(
    rule_id: str,
    *,
    expect_sha256: str,
    edits_file: str | Path | None = None,
    repo_path: Path | None = None,
    today_fn: Callable[[], date] | None = None,
) -> CommitResult:
    """Approve a candidate rule (candidate -> active) and commit/push."""
    _validate_rule_id(rule_id)
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            rel_path, data, sha256 = _read_and_validate_worktree_rule(target_repo, rule_id)
            if sha256 != expect_sha256:
                raise LifecycleError("rule changed since you reviewed it")
            if data.get("status") != "candidate":
                status_val = data.get("status")
                raise LifecycleError(
                    f"approve requires status 'candidate' (rule {rule_id} is {status_val!r})"
                )

            edits = _read_edits_file(edits_file) if edits_file is not None else {}
            updated = _apply_edits(data, edits)
            today = today_fn() if today_fn is not None else date.today()
            today_iso = today.isoformat()
            updated["status"] = "active"
            updated["trial"] = True
            updated["approved"] = {"by": "owner", "at": today_iso}
            updated["review_by"] = (today + timedelta(days=_TRIAL_DAYS)).isoformat()

            return commit_rule_changes(
                target_repo,
                {rel_path: updated},
                f"rules: activate {rule_id}",
                expected_sha256={rel_path: expect_sha256},
                _lock_held=True,
            )
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def edit_rule(
    rule_id: str,
    *,
    expect_sha256: str,
    edits_file: str | Path,
    repo_path: Path | None = None,
    today_fn: Callable[[], date] | None = None,
) -> CommitResult:
    """Edit an active rule (or refresh review_by with {}) and promote approved.by to owner."""
    _validate_rule_id(rule_id)
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            rel_path, data, sha256 = _read_and_validate_worktree_rule(target_repo, rule_id)
            if sha256 != expect_sha256:
                raise LifecycleError("rule changed since you reviewed it")
            if data.get("status") != "active":
                raise LifecycleError(
                    f"edit requires status 'active' (rule {rule_id} is {data.get('status')!r})"
                )

            edits = _read_edits_file(edits_file)
            updated = _apply_edits(data, edits)
            today = today_fn() if today_fn is not None else date.today()
            today_iso = today.isoformat()
            existing_approved = updated.get("approved")
            existing_at = (
                existing_approved.get("at")
                if isinstance(existing_approved, dict)
                and isinstance(existing_approved.get("at"), str)
                else None
            )
            updated["approved"] = {"by": "owner", "at": existing_at or today_iso}
            updated["review_by"] = (today + timedelta(days=_TRIAL_DAYS)).isoformat()

            return commit_rule_changes(
                target_repo,
                {rel_path: updated},
                f"rules: edit {rule_id}",
                expected_sha256={rel_path: expect_sha256},
                _lock_held=True,
            )
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def reject_rule(
    rule_id: str,
    *,
    expect_sha256: str,
    reason: str | None = None,
    reason_file: str | Path | None = None,
    repo_path: Path | None = None,
) -> CommitResult:
    """Reject a candidate rule (candidate -> retired) and commit/push."""
    _validate_rule_id(rule_id)
    reason_text = _read_reason(reason=reason, reason_file=reason_file)
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            rel_path, data, sha256 = _read_and_validate_worktree_rule(target_repo, rule_id)
            if sha256 != expect_sha256:
                raise LifecycleError("rule changed since you reviewed it")
            if data.get("status") != "candidate":
                raise LifecycleError(
                    f"reject requires status 'candidate' (rule {rule_id} is {data.get('status')!r})"
                )

            updated = copy.deepcopy(data)
            updated["status"] = "retired"
            updated["rationale"] = _append_rationale_note(
                str(updated.get("rationale", "")), "Rejected", reason_text
            )
            return commit_rule_changes(
                target_repo,
                {rel_path: updated},
                f"rules: reject {rule_id}",
                expected_sha256={rel_path: expect_sha256},
                _lock_held=True,
            )
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def retire_rule(
    rule_id: str,
    *,
    reason: str | None = None,
    reason_file: str | Path | None = None,
    expect_sha256: str | None = None,
    repo_path: Path | None = None,
) -> CommitResult:
    """Retire an active rule (active -> retired) and commit/push."""
    _validate_rule_id(rule_id)
    reason_text = _read_reason(reason=reason, reason_file=reason_file)
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            read_repo = (
                _maybe_pull_for_read_unlocked(target_repo, fetch=True)
                if expect_sha256 is None
                else target_repo
            )
            rel_path, data, sha256 = _read_and_validate_worktree_rule(read_repo, rule_id)
            if expect_sha256 is not None and sha256 != expect_sha256:
                raise LifecycleError("rule changed since you reviewed it")
            if data.get("status") != "active":
                raise LifecycleError(
                    f"retire requires status 'active' (rule {rule_id} is {data.get('status')!r})"
                )

            updated = copy.deepcopy(data)
            updated["status"] = "retired"
            updated["rationale"] = _append_rationale_note(
                str(updated.get("rationale", "")), "Retired", reason_text
            )
            return commit_rule_changes(
                read_repo,
                {rel_path: updated},
                f"rules: retire {rule_id}",
                expected_sha256={rel_path: expect_sha256 or sha256},
                _lock_held=True,
            )
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def graduate_rules(
    *,
    dry_run: bool = False,
    repo_path: Path | None = None,
) -> dict[str, Any]:
    """Graduate active trial rules with >=1 strong accepted outcome to trial=False."""
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            resolved_repo = _maybe_pull_for_read_unlocked(target_repo, fetch=True)
            entries = _iter_worktree_rules(resolved_repo)

            conn = db.connect()
            try:
                counters_by_id = _load_counters_by_id(conn)
            finally:
                conn.close()

            changes: dict[str, dict[str, Any]] = {}
            expected_sha256: dict[str, str] = {}
            graduated_ids: list[str] = []
            for rel_path, data, sha256 in entries:
                if data.get("status") != "active" or data.get("trial") is not True:
                    continue
                rid = str(data["id"])
                counters = counters_by_id.get(rid, _ZERO_COUNTERS)
                if counters["accepted"] >= 1:
                    updated = copy.deepcopy(data)
                    updated["trial"] = False
                    changes[rel_path] = updated
                    expected_sha256[rel_path] = sha256
                    graduated_ids.append(rid)

            if not graduated_ids:
                return {"graduated": [], "dry_run": dry_run, "committed": False, "pushed": False}
            if dry_run:
                return {
                    "graduated": graduated_ids,
                    "dry_run": True,
                    "committed": False,
                    "pushed": False,
                }

            res = commit_rule_changes(
                resolved_repo,
                changes,
                f"rules: graduate ({len(graduated_ids)})",
                expected_sha256=expected_sha256,
                _lock_held=True,
            )
            return {
                "graduated": graduated_ids,
                "dry_run": False,
                "committed": res.committed,
                "pushed": res.pushed,
            }
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc


def get_suggestions(
    *,
    repo_path: Path | None = None,
    fetch: bool = True,
    today_fn: Callable[[], date] | None = None,
) -> list[dict[str, Any]]:
    """Suggest active rules for retirement or periodic review based on local DB counters."""
    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    with _locked_read_repo(target_repo, fetch=fetch) as resolved_repo:
        entries = _iter_worktree_rules(resolved_repo)
    today = today_fn() if today_fn is not None else date.today()

    conn = db.connect()
    try:
        counters_by_id = _load_counters_by_id(conn)
    finally:
        conn.close()

    suggestions: list[dict[str, Any]] = []
    for _rel_path, data, sha256 in entries:
        if data.get("status") != "active":
            continue
        rid = str(data["id"])
        c = counters_by_id.get(rid, _ZERO_COUNTERS)
        reasons: list[str] = []

        dismissed = c["dismissed"]
        accepted = c["accepted"]
        verified = c["verified"]
        fp = c["false_positive"]
        loaded = c["loaded"]
        fired = c["fired"]

        if dismissed >= 3 and accepted == 0:
            reasons.append(f"dismissed {dismissed} times with 0 acceptances")

        adjudicated = verified + fp
        if adjudicated >= 5 and (fp / adjudicated) >= 0.5:
            pct = round((100 * fp) / adjudicated)
            reasons.append(f"false-positive rate {pct}% ({fp}/{adjudicated} adjudicated)")

        if loaded >= 10 and fired == 0:
            reasons.append(f"loaded {loaded} times and never fired")

        review_by_raw = data.get("review_by")
        if isinstance(review_by_raw, str):
            try:
                if date.fromisoformat(review_by_raw) <= today:
                    reasons.append(f"periodic review due ({review_by_raw})")
            except ValueError:
                pass

        if reasons:
            suggestions.append(
                {
                    "id": rid,
                    "sha256": sha256,
                    "statement": data["statement"],
                    "review_by": data.get("review_by"),
                    "reason": "; ".join(reasons),
                    "reasons": reasons,
                    "loaded": loaded,
                    "fired": fired,
                    "verified": verified,
                    "false_positive": fp,
                    "accepted": accepted,
                    "dismissed": dismissed,
                }
            )
    return suggestions


def _is_broad_glob(glob: str) -> bool:
    g = re.sub(r"/+", "/", glob.strip())
    while g.startswith("./"):
        g = g[2:]
    g = g.strip("/")
    if not g:
        return True
    segments: list[str] = []
    for seg in g.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)
    if not segments:
        return True
    dir_segments, final = segments[:-1], segments[-1]
    if not all(any(ch in _WILDCARD_CHARS for ch in seg) for seg in dir_segments):
        return False
    final_wildcard_only = all(ch in "*?[]" for ch in final)
    return final_wildcard_only or final[0] in _WILDCARD_CHARS


def _event_work_unit(row: MappingLike) -> str | None:
    pr_url = row["pr_url"]
    if isinstance(pr_url, str) and pr_url:
        return pr_url
    branch = row["branch"]
    if isinstance(branch, str) and branch:
        repo = row["repo"]
        cwd = row["cwd"]
        prefix = (
            repo
            if (isinstance(repo, str) and repo)
            else (cwd if (isinstance(cwd, str) and cwd) else "")
        )
        return f"{prefix}:{branch}"
    session_id = row["session_id"]
    if isinstance(session_id, str) and session_id:
        return f"session:{session_id}"
    return None


MappingLike = sqlite3.Row | Mapping[str, Any]


def classify_evidence_event(
    row: MappingLike,
    *,
    require_label: bool = True,
) -> tuple[bool, bool]:
    """Return (countable, is_strong) for an event row under the shared evidence contract."""
    label = row["label"] if require_label else None
    if require_label and label not in {"correction", "preference"}:
        return False, False

    kind = row["kind"]
    author_class = row["author_class"]

    raw_ts_state = row["thread_state"]
    thread_state: dict[str, Any] = {}
    if isinstance(raw_ts_state, str) and raw_ts_state:
        try:
            parsed = json.loads(raw_ts_state)
            if isinstance(parsed, dict):
                thread_state = parsed
        except json.JSONDecodeError:
            thread_state = {}
    elif isinstance(raw_ts_state, dict):
        thread_state = raw_ts_state

    if kind in _COUNTABLE_CHAT_KINDS and author_class == "owner":
        strong = (label == "correction") if require_label else False
        return True, strong
    if kind == "review_comment" and author_class in {"owner", "member"}:
        strong = (
            thread_state.get("resolved_by_class") == "human"
            or thread_state.get("addressed_by_class") == "human"
        )
        return True, strong
    if kind == "review_comment" and author_class == "coderabbit":
        human_handled = (
            thread_state.get("resolved_by_class") == "human"
            or thread_state.get("addressed_by_class") == "human"
        )
        merged = thread_state.get("merged") is True
        anchor_gone = thread_state.get("anchor_gone_at_merge") is True
        if human_handled and merged and anchor_gone:
            return True, True
    return False, False


def event_cluster_key(row: MappingLike) -> str | None:
    """Return the cluster key for an event: pr_url if non-empty, else session_id, else None."""
    pr_url = row["pr_url"]
    if isinstance(pr_url, str) and pr_url:
        return pr_url
    session_id = row["session_id"]
    if isinstance(session_id, str) and session_id:
        return session_id
    return None


def evaluate_auto_activate_candidate(
    rule_dict: dict[str, Any],
    event_rows: Sequence[MappingLike],
    active_statements: set[str],
) -> tuple[bool, str | None]:
    """Pure decision function for auto-activating a candidate from (rule, DB rows)."""
    scope = rule_dict.get("scope", {})
    repos = scope.get("repos", [])
    globs = scope.get("globs", [])
    if "*" in repos and any(_is_broad_glob(g) for g in globs if isinstance(g, str)):
        return False, "broad scope (repos=['*'] with broad glob)"

    norm_stmt = rules.normalize_text(str(rule_dict.get("statement", "")))
    if norm_stmt in active_statements:
        return False, "duplicate active statement"

    clusters: set[str] = set()
    sessions: set[str] = set()
    days: set[str] = set()
    work_units: set[str] = set()
    strong_count = 0

    for row in event_rows:
        countable, strong = classify_evidence_event(row, require_label=True)
        if not countable:
            continue

        if strong:
            strong_count += 1

        cluster_key = event_cluster_key(row)
        if cluster_key is not None:
            clusters.add(cluster_key)

        session_id = row["session_id"]
        if isinstance(session_id, str) and session_id:
            sessions.add(session_id)

        ts = row["ts"]
        if isinstance(ts, str) and len(ts) >= 10:
            days.add(ts[:10])

        wu = _event_work_unit(row)
        if wu is not None:
            work_units.add(wu)

    if len(clusters) < 3:
        return False, f"clusters {len(clusters)} < 3"
    if len(sessions) < 2:
        return False, f"sessions {len(sessions)} < 2"
    if len(days) < 2:
        return False, f"days {len(days)} < 2"
    if len(work_units) < 2:
        return False, f"work_units {len(work_units)} < 2"
    if strong_count < 1:
        return False, "no strong countable event"
    return True, None


class _DuplicateStatementSkip(Exception):
    """Internal control-flow signal when post-pull active_statements collides."""


def fetch_events_with_latest_label(
    conn: sqlite3.Connection, event_ids: Sequence[str]
) -> dict[str, sqlite3.Row]:
    """Fetch events with their latest event_labels.label in 500-ID chunks, keyed by event_id."""
    deduped = list(dict.fromkeys(event_ids))
    if not deduped:
        return {}
    by_id: dict[str, sqlite3.Row] = {}
    for start in range(0, len(deduped), 500):
        chunk = deduped[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT
                e.event_id,
                e.source,
                e.session_id,
                e.ts,
                e.cwd,
                e.repo,
                e.branch,
                e.pr_url,
                e.author_class,
                e.kind,
                e.text_sha256,
                e.thread_state,
                (
                    SELECT el.label
                    FROM event_labels el
                    WHERE el.event_id = e.event_id
                    ORDER BY el.labeled_at DESC, el.rowid DESC
                    LIMIT 1
                ) AS label
            FROM events e
            WHERE e.event_id IN ({placeholders})
            """,
            tuple(chunk),
        ).fetchall()
        for row in rows:
            by_id[str(row["event_id"])] = row
    return by_id


def load_stale_citation_check(conn: sqlite3.Connection) -> Callable[[str, str], bool]:
    """Return is_stale(rule_id, event_id): whether the event's text changed since it was cited.

    A citation without a rule_citations row counts as made from the event's original text.
    """
    changed_events = {
        str(r["event_id"])
        for r in conn.execute(
            """
            SELECT e.event_id
            FROM event_original_text o
            JOIN events e ON e.event_id = o.event_id
            WHERE e.text_sha256 != o.text_sha256
            """
        )
    }
    recorded = {
        (str(r["rule_id"]), str(r["event_id"])): bool(r["stale"])
        for r in conn.execute(
            """
            SELECT rc.rule_id, rc.event_id, rc.text_sha256 != e.text_sha256 AS stale
            FROM rule_citations rc
            JOIN events e ON e.event_id = rc.event_id
            """
        )
    }

    def _is_stale(rule_id: str, event_id: str) -> bool:
        return recorded.get((rule_id, event_id), event_id in changed_events)

    return _is_stale


def _fetch_evidence_rows(conn: sqlite3.Connection, event_ids: Sequence[str]) -> list[sqlite3.Row]:
    deduped = list(dict.fromkeys(event_ids))
    by_id = fetch_events_with_latest_label(conn, deduped)
    return [by_id[eid] for eid in deduped if eid in by_id]


def _rev_parse_head(resolved_repo: Path) -> str | None:
    try:
        proc = rules.run_git(resolved_repo, ["rev-parse", "HEAD"], timeout=10.0)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def auto_activate_rules(
    *,
    dry_run: bool = False,
    repo_path: Path | None = None,
    today_fn: Callable[[], date] | None = None,
) -> dict[str, Any]:
    """Evaluate candidates against local DB evidence and activate those passing all gates."""
    cfg = load_config()
    if cfg.get("auto_activate") is not True:
        return {
            "disabled": True,
            "activated": [],
            "skipped": [],
            "pushed": False,
        }

    target_repo = Path(repo_path) if repo_path is not None else get_repo_path()
    today = today_fn() if today_fn is not None else date.today()
    today_iso = today.isoformat()
    review_by_iso = (today + timedelta(days=_TRIAL_DAYS)).isoformat()

    activated: list[str] = []
    skipped: list[tuple[str, str]] = []
    any_pushed = False

    ensure_store_dir()
    try:
        with rules.acquire_rules_repo_lock(timeout=30.0):
            resolved_repo = _maybe_pull_for_read_unlocked(target_repo, fetch=True)
            entries = _iter_worktree_rules(resolved_repo)
            known_head = _rev_parse_head(resolved_repo)

            active_statements: set[str] = {
                rules.normalize_text(str(data["statement"]))
                for _rel, data, _sha in entries
                if data.get("status") == "active"
            }
            candidates = [
                (rel_path, data, sha256)
                for rel_path, data, sha256 in entries
                if data.get("status") == "candidate"
            ]

            candidate_entries: list[tuple[str, dict[str, Any], str, list[str]]] = []
            all_ev_ids: list[str] = []
            for rel_path, data, sha256 in candidates:
                ev_ids = list(
                    dict.fromkeys(
                        ev["event_id"]
                        for ev in data.get("evidence", [])
                        if isinstance(ev, dict) and isinstance(ev.get("event_id"), str)
                    )
                )
                candidate_entries.append((rel_path, data, sha256, ev_ids))
                all_ev_ids.extend(ev_ids)

            conn = db.connect()
            try:
                all_rows = _fetch_evidence_rows(conn, all_ev_ids)
                rows_by_id: dict[str, sqlite3.Row] = {str(row["event_id"]): row for row in all_rows}
                is_stale = load_stale_citation_check(conn)
            finally:
                conn.close()

            for rel_path, data, sha256, ev_ids in candidate_entries:
                rid = str(data["id"])
                ev_rows = [
                    rows_by_id[eid]
                    for eid in ev_ids
                    if eid in rows_by_id and not is_stale(rid, eid)
                ]
                ok, reason = evaluate_auto_activate_candidate(data, ev_rows, active_statements)
                if not ok:
                    skipped.append((rid, reason or "threshold not met"))
                    continue

                norm_stmt = rules.normalize_text(str(data["statement"]))
                if dry_run:
                    active_statements.add(norm_stmt)
                    activated.append(rid)
                    continue

                updated = copy.deepcopy(data)
                updated["status"] = "active"
                updated["trial"] = True
                updated["approved"] = {"by": "auto-activate", "at": today_iso}
                updated["review_by"] = review_by_iso

                def _check_post_pull_duplicates(repo_root: Path, stmt: str = norm_stmt) -> None:
                    nonlocal known_head
                    post_pull_head = _rev_parse_head(repo_root)
                    if (
                        known_head is not None
                        and post_pull_head is not None
                        and post_pull_head == known_head
                    ):
                        if stmt in active_statements:
                            raise _DuplicateStatementSkip
                        return
                    latest_entries = _iter_worktree_rules(repo_root)
                    latest_active = {
                        rules.normalize_text(str(d["statement"]))
                        for _p, d, _s in latest_entries
                        if d.get("status") == "active"
                    }
                    active_statements.update(latest_active)
                    known_head = post_pull_head
                    if stmt in latest_active:
                        raise _DuplicateStatementSkip

                try:
                    res = commit_rule_changes(
                        resolved_repo,
                        {rel_path: updated},
                        f"rules: auto-activate {rid}",
                        expected_sha256={rel_path: sha256},
                        _lock_held=True,
                        _pre_write_check=_check_post_pull_duplicates,
                    )
                except _DuplicateStatementSkip:
                    skipped.append((rid, "duplicate active statement"))
                    continue

                any_pushed = res.pushed
                known_head = res.commit_sha
                active_statements.add(norm_stmt)
                activated.append(rid)
    except TimeoutError as exc:
        raise LifecycleError(str(exc)) from exc

    return {
        "disabled": False,
        "activated": activated,
        "skipped": skipped,
        "dry_run": dry_run,
        "pushed": any_pushed,
    }


def _handle_write_cli(fn: Callable[[], CommitResult]) -> int:
    try:
        fn()
    except PushFailedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("pushed: no")
        return 1
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("pushed: yes")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    try:
        res = show_rule(args.id, fetch=not bool(args.no_fetch))
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res))
    else:
        print(f"id:        {res['id']}")
        print(f"status:    {res['status']}")
        print(f"trial:     {res['trial']}")
        print(f"category:  {res['category']}")
        print(f"sha256:    {res['sha256']}")
        print(f"review_by: {res['review_by']}")
        print(f"statement: {res['statement']}")
    return 0


def _cmd_recent_auto(args: argparse.Namespace) -> int:
    try:
        items = get_recent_auto(fetch=not bool(args.no_fetch))
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items))
    else:
        if not items:
            print("(no recent auto-activated rules)")
        else:
            for item in items:
                print(f"{item['id']}  {item['sha256'][:12]}  {item['statement']}")
    return 0


def _cmd_candidates(args: argparse.Namespace) -> int:
    try:
        items = get_candidates(fetch=not bool(args.no_fetch))
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items))
    else:
        if not items:
            print("(no candidate rules)")
        else:
            for item in items:
                print(
                    f"{item['id']}  sha256={item['sha256'][:12]}  "
                    f"evidence={item['evidence_count']} stale={item['stale_evidence']} "
                    f"(events={item['events']}, "
                    f"sessions={item['sessions']}, prs={item['prs']}, days={item['days']})"
                )
                print(f"  statement: {item['statement']}")
                for ex in item["excerpts"]:
                    print(f"  excerpt:   {ex}")
    return 0


def _cmd_approve(args: argparse.Namespace) -> int:
    return _handle_write_cli(
        lambda: approve_rule(
            args.id,
            expect_sha256=args.expect_sha256,
            edits_file=args.edits_file,
        )
    )


def _cmd_edit(args: argparse.Namespace) -> int:
    return _handle_write_cli(
        lambda: edit_rule(
            args.id,
            expect_sha256=args.expect_sha256,
            edits_file=args.edits_file,
        )
    )


def _cmd_reject(args: argparse.Namespace) -> int:
    return _handle_write_cli(
        lambda: reject_rule(
            args.id,
            expect_sha256=args.expect_sha256,
            reason=args.reason,
            reason_file=args.reason_file,
        )
    )


def _cmd_retire(args: argparse.Namespace) -> int:
    return _handle_write_cli(
        lambda: retire_rule(
            args.id,
            reason=args.reason,
            reason_file=args.reason_file,
            expect_sha256=args.expect_sha256,
        )
    )


def _cmd_graduate(args: argparse.Namespace) -> int:
    try:
        res = graduate_rules(dry_run=bool(args.dry_run))
    except PushFailedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("pushed: no")
        return 1
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    graduated = res["graduated"]
    if not graduated:
        print("graduated: 0 (no-op)")
        return 0
    if args.dry_run:
        for rid in graduated:
            print(f"would graduate: {rid}")
        return 0
    print(f"graduated: {len(graduated)}")
    print("pushed: yes" if res["pushed"] else "pushed: no")
    return 0


def _cmd_suggestions(args: argparse.Namespace) -> int:
    try:
        items = get_suggestions(fetch=not bool(args.no_fetch))
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items))
    else:
        if not items:
            print("(no retirement suggestions)")
        else:
            headers = (
                "RULE",
                "REASON",
                "LOADED",
                "FIRED",
                "VERIFIED",
                "FP",
                "ACCEPTED",
                "DISMISSED",
            )
            rows = [
                (
                    str(it["id"]),
                    str(it["reason"]),
                    str(it["loaded"]),
                    str(it["fired"]),
                    str(it["verified"]),
                    str(it["false_positive"]),
                    str(it["accepted"]),
                    str(it["dismissed"]),
                )
                for it in items
            ]
            widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
            fmt = "  ".join(
                f"{{:<{w}}}" if i in (0, 1) else f"{{:>{w}}}" for i, w in enumerate(widths)
            )
            print(fmt.format(*headers))
            for r in rows:
                print(fmt.format(*r))
    return 0


def _cmd_auto_activate(args: argparse.Namespace) -> int:
    try:
        res = auto_activate_rules(dry_run=bool(args.dry_run))
    except PushFailedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("pushed: no")
        return 1
    except LifecycleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if res["disabled"]:
        print("auto-activation disabled (config auto_activate = false)")
        return 0

    for rid, reason in res["skipped"]:
        print(f"skipped {rid}: {reason}")
    for rid in res["activated"]:
        prefix = "would activate" if args.dry_run else "activated"
        print(f"{prefix}: {rid}")
    print(f"activated {len(res['activated'])}, skipped {len(res['skipped'])}")
    if res["activated"] and not args.dry_run:
        print("pushed: yes" if res["pushed"] else "pushed: no")
    return 0


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register lifecycle subcommands (show, recent-auto, candidates, approve, edit, etc.)."""
    show_p = subparsers.add_parser("show", help="Show a rule's fields and current sha256.")
    show_p.add_argument("id", help="Rule ID (r-...).")
    show_p.add_argument(
        "--no-fetch", action="store_true", help="Skip git pull --rebase origin main."
    )
    show_p.add_argument("--json", action="store_true", help="Output JSON.")
    show_p.set_defaults(func=_cmd_show)

    ra_p = subparsers.add_parser(
        "recent-auto",
        help="List active rules auto-activated since the last manual lifecycle commit.",
    )
    ra_p.add_argument("--no-fetch", action="store_true", help="Skip git pull --rebase origin main.")
    ra_p.add_argument("--json", action="store_true", help="Output JSON.")
    ra_p.set_defaults(func=_cmd_recent_auto)

    cand_p = subparsers.add_parser("candidates", help="List candidate rules with evidence counts.")
    cand_p.add_argument(
        "--no-fetch", action="store_true", help="Skip git pull --rebase origin main."
    )
    cand_p.add_argument("--json", action="store_true", help="Output JSON.")
    cand_p.set_defaults(func=_cmd_candidates)

    app_p = subparsers.add_parser("approve", help="Approve a candidate rule to active.")
    app_p.add_argument("id", help="Rule ID (r-...).")
    app_p.add_argument("--expect-sha256", required=True, help="Expected on-disk rule SHA-256.")
    app_p.add_argument("--edits-file", default=None, help="Optional JSON edits file.")
    app_p.set_defaults(func=_cmd_approve)

    edit_p = subparsers.add_parser("edit", help="Edit an active rule or refresh review_by.")
    edit_p.add_argument("id", help="Rule ID (r-...).")
    edit_p.add_argument("--expect-sha256", required=True, help="Expected on-disk rule SHA-256.")
    edit_p.add_argument("--edits-file", required=True, help="JSON edits file ({} allowed).")
    edit_p.set_defaults(func=_cmd_edit)

    rej_p = subparsers.add_parser("reject", help="Reject a candidate rule to retired.")
    rej_p.add_argument("id", help="Rule ID (r-...).")
    rej_p.add_argument("--expect-sha256", required=True, help="Expected on-disk rule SHA-256.")
    rej_reason = rej_p.add_mutually_exclusive_group(required=True)
    rej_reason.add_argument("--reason", default=None, help="Rejection reason text.")
    rej_reason.add_argument("--reason-file", default=None, help="File containing rejection reason.")
    rej_p.set_defaults(func=_cmd_reject)

    ret_p = subparsers.add_parser("retire", help="Retire an active rule.")
    ret_p.add_argument("id", help="Rule ID (r-...).")
    ret_p.add_argument("--expect-sha256", default=None, help="Optional expected rule SHA-256.")
    ret_reason = ret_p.add_mutually_exclusive_group(required=True)
    ret_reason.add_argument("--reason", default=None, help="Retirement reason text.")
    ret_reason.add_argument(
        "--reason-file", default=None, help="File containing retirement reason."
    )
    ret_p.set_defaults(func=_cmd_retire)

    grad_p = subparsers.add_parser("graduate", help="Graduate trial rules with strong acceptances.")
    grad_p.add_argument(
        "--dry-run", action="store_true", help="List qualifying rules without committing."
    )
    grad_p.set_defaults(func=_cmd_graduate)

    sug_p = subparsers.add_parser("suggestions", help="Show retirement/review suggestions.")
    sug_p.add_argument(
        "--no-fetch", action="store_true", help="Skip git pull --rebase origin main."
    )
    sug_p.add_argument("--json", action="store_true", help="Output JSON.")
    sug_p.set_defaults(func=_cmd_suggestions)

    aa_p = subparsers.add_parser(
        "auto-activate", help="Evaluate candidates against local DB evidence."
    )
    aa_p.add_argument(
        "--dry-run", action="store_true", help="Report eligible candidates without committing."
    )
    aa_p.set_defaults(func=_cmd_auto_activate)
