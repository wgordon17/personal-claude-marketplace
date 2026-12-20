"""Record findings, outcomes, suppressions, reconciliation, merge checks, finalize, and stats."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import selectors
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from review_rules import db
from review_rules.paths import (
    StoreInsecure,
    get_scratch_root,
    get_store_dir,
    load_config,
    read_json_nofollow,
    validate_repo,
    validate_repo_relpath,
    validate_sha,
    verify_private_path,
    verify_scratch_dir,
)
from review_rules.redact import redact_event
from review_rules.reviewers import resolve_finding_reviewer, resolve_reviewer
from review_rules.rules import RulesUnavailable, load_rules, run_git, run_git_bytes
from review_rules.select import resolve_repo

__all__ = [
    "MAX_FILE_READ_BYTES",
    "MAX_GH_FETCH_BYTES",
    "MAX_PAYLOAD_BYTES",
    "VALID_CLASSIFICATIONS",
    "VALID_OUTCOME_KINDS",
    "VALID_OUTCOME_SOURCES",
    "VALID_OUTCOME_STRENGTHS",
    "VALID_VERDICTS",
    "RecordInputError",
    "anchor_in_file",
    "compute_finding_key",
    "fetch_file_at_ref",
    "finalize_run",
    "get_stats",
    "merge_check",
    "normalize_finding_path",
    "reconcile_run",
    "record_findings",
    "record_outcomes",
    "register_subparsers",
    "run_safe_git",
    "validate_branch",
]

MAX_FILE_READ_BYTES = 2_097_152
MAX_PAYLOAD_BYTES = 5_242_880
MAX_GH_FETCH_BYTES = 10 * 1024 * 1024
MAX_MERGE_CHECK_RUNS = 50
MERGE_CHECK_PR_WAIT_DAYS = 30
MERGE_CHECK_MAX_ATTEMPTS = 3

VALID_VERDICTS: frozenset[str] = frozenset(
    {"verified", "false_positive", "needs_context", "unverified"}
)
VALID_CLASSIFICATIONS: frozenset[str] = frozenset({"needs-fix", "needs-input", "user-deferred"})
VALID_OUTCOME_KINDS: frozenset[str] = frozenset({"accepted", "dismissed", "fixed"})
VALID_OUTCOME_STRENGTHS: frozenset[str] = frozenset({"strong", "weak"})
VALID_OUTCOME_SOURCES: frozenset[str] = frozenset({"user-answer", "fix", "anchor-diff", "merge"})

_WS_RE = re.compile(r"\s+")
_HEX40_LOWER_RE = re.compile(r"^[0-9a-f]{40}$")
_HTTP_STATUS_RE = re.compile(r"^HTTP/\d+(?:\.\d+)?\s+(\d{3})\b")
_DP_MAX_FIELD_LEN = 512
_MEMORY_DIR_CANDIDATES: tuple[str, ...] = ("hack", ".local", "scratch", ".dev")
_CORE_MEMORY_FILES: tuple[str, ...] = (
    "PROJECT.md",
    "TODO.md",
    "SESSIONS.md",
    "NEXT.md",
    "LESSONS.md",
)
_REDACTION_MARKERS: tuple[str, ...] = (
    "[REDACTED:",
    "[EMAIL]",
    "[HOST]",
    "[TRUNCATED:",
    "[PASTE:",
)


class RecordInputError(ValueError):
    """Raised on malformed JSON, invalid CLI arguments, unknown run_id, or finalized run."""


def _now_utc(now_fn: Callable[[], datetime] | None = None) -> datetime:
    dt = now_fn() if now_fn is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_dt(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def normalize_finding_path(raw_path: Any) -> str:
    """Normalize and validate a finding's repo-relative POSIX path."""
    if not isinstance(raw_path, str):
        raise RecordInputError(f"Invalid path: expected string, got {type(raw_path).__name__}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        raise RecordInputError(f"Invalid path {raw_path!r}: control character disallowed")
    s = raw_path.strip(" ").replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    try:
        return validate_repo_relpath(s, reject_dot_git=True)
    except ValueError as exc:
        raise RecordInputError(str(exc)) from exc


def validate_branch(branch: str) -> str:
    """Validate a git branch name for safe use in gh CLI arguments."""
    if not isinstance(branch, str) or not branch:
        raise RecordInputError("Branch name must be a non-empty string")
    if branch.startswith("-"):
        raise RecordInputError(f"Invalid branch name {branch!r}: cannot start with '-'")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch):
        raise RecordInputError(
            f"Invalid branch name {branch!r}: whitespace/control char disallowed"
        )
    if ".." in branch:
        raise RecordInputError(f"Invalid branch name {branch!r}: '..' disallowed")
    return branch


def run_safe_git(
    repo_path: Path | str,
    args: Sequence[str],
    *,
    timeout: float = 10.0,
    env_overrides: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git safely with fsmonitor/ext/external-diff/pager disabled and GIT_* env stripped."""
    return run_git(
        Path(repo_path),
        args,
        timeout=timeout,
        env_overrides=env_overrides,
        ceiling=False,
        extra_config=("diff.external=", "core.pager=cat"),
    )


_LS_TREE_BATCH_SIZE = 200


def _inspect_committed_files(
    repo_path: Path,
    head_sha: str,
    rel_paths: Sequence[str],
) -> dict[str, tuple[str, str | None]]:
    """Safely inspect committed blobs at head_sha in batched git subprocess calls.

    Returns a mapping from each requested rel_path to ('ok', text), ('missing', None)
    when the path is absent in head_sha's tree, or ('unavailable', None) when non-blob,
    >2 MB, non-UTF-8, or git fails.
    """
    unique_paths = list(dict.fromkeys(rel_paths))
    if not unique_paths:
        return {}

    validate_sha(head_sha)
    for rel_path in unique_paths:
        validate_repo_relpath(rel_path, reject_dot_git=True)

    results: dict[str, tuple[str, str | None]] = {}
    to_read: list[tuple[str, str]] = []

    for start in range(0, len(unique_paths), _LS_TREE_BATCH_SIZE):
        chunk = unique_paths[start : start + _LS_TREE_BATCH_SIZE]
        try:
            ls_proc = run_safe_git(
                repo_path,
                ["ls-tree", "-l", "-z", head_sha, "--", *chunk],
                timeout=10.0,
                env_overrides={"GIT_LITERAL_PATHSPECS": "1"},
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            for rel_path in chunk:
                results[rel_path] = ("unavailable", None)
            continue

        if ls_proc.returncode != 0:
            for rel_path in chunk:
                results[rel_path] = ("unavailable", None)
            continue

        entries_by_path: dict[str, tuple[str, str, str, str] | None] = {}
        ancestor_dirs: set[str] = set()
        for entry in ls_proc.stdout.split("\0"):
            if not entry:
                continue
            meta_part, sep, entry_path = entry.partition("\t")
            if not sep:
                continue
            parts = meta_part.split()
            if len(parts) != 4:
                entries_by_path[entry_path] = None
            else:
                entries_by_path[entry_path] = (parts[0], parts[1], parts[2], parts[3])
            slash = entry_path.find("/")
            while slash != -1:
                ancestor_dirs.add(entry_path[:slash])
                slash = entry_path.find("/", slash + 1)

        for rel_path in chunk:
            if rel_path not in entries_by_path:
                if rel_path in ancestor_dirs:
                    results[rel_path] = ("unavailable", None)
                else:
                    results[rel_path] = ("missing", None)
                continue
            parsed = entries_by_path[rel_path]
            if parsed is None:
                results[rel_path] = ("unavailable", None)
                continue
            mode, obj_type, oid, size_str = parsed
            if mode not in {"100644", "100755"} or obj_type != "blob":
                results[rel_path] = ("unavailable", None)
                continue
            try:
                blob_size = int(size_str)
            except ValueError:
                results[rel_path] = ("unavailable", None)
                continue
            if blob_size < 0 or blob_size > MAX_FILE_READ_BYTES:
                results[rel_path] = ("unavailable", None)
                continue
            to_read.append((rel_path, oid))

    if not to_read:
        return results

    unique_oids = list(dict.fromkeys(oid for _path, oid in to_read))
    stdin_payload = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
    oid_results: dict[str, tuple[str, str | None]] = {}

    try:
        batch_proc = run_git_bytes(
            repo_path,
            ["cat-file", "--batch"],
            timeout=10.0,
            input_bytes=stdin_payload,
            ceiling=False,
            extra_config=("diff.external=", "core.pager=cat"),
        )
    except (OSError, subprocess.TimeoutExpired):
        batch_proc = None

    if batch_proc is not None and batch_proc.returncode == 0:
        raw = batch_proc.stdout
        pos = 0
        total = len(raw)
        for expected_oid in unique_oids:
            nl_idx = raw.find(b"\n", pos)
            if nl_idx == -1:
                break
            header = raw[pos:nl_idx].decode("utf-8", errors="replace")
            pos = nl_idx + 1
            if header == f"{expected_oid} missing":
                oid_results[expected_oid] = ("unavailable", None)
                continue
            hdr_parts = header.split()
            if len(hdr_parts) != 3 or hdr_parts[0] != expected_oid or hdr_parts[1] != "blob":
                break
            try:
                blob_size = int(hdr_parts[2])
            except ValueError:
                break
            if blob_size < 0 or pos + blob_size > total:
                break
            blob_bytes = raw[pos : pos + blob_size]
            pos += blob_size
            if pos < total and raw[pos : pos + 1] == b"\n":
                pos += 1
            if len(blob_bytes) > MAX_FILE_READ_BYTES:
                oid_results[expected_oid] = ("unavailable", None)
                continue
            try:
                text = blob_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                oid_results[expected_oid] = ("unavailable", None)
                continue
            oid_results[expected_oid] = ("ok", text)

    for rel_path, oid in to_read:
        results[rel_path] = oid_results.get(oid, ("unavailable", None))

    return results


def _read_worktree_file(repo_path: Path, rel_path: str) -> str | None:
    """Read a working-tree file via dir_fd O_NOFOLLOW traversal from repo_path.resolve()."""
    validate_repo_relpath(rel_path, reject_dot_git=True)
    resolved_root = repo_path.resolve()
    parts = rel_path.split("/")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    try:
        cur_fd = os.open(resolved_root, dir_flags)
    except OSError:
        return None

    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError:
                return None
            finally:
                os.close(cur_fd)
            cur_fd = next_fd

        try:
            leaf_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError:
            return None
        finally:
            os.close(cur_fd)
    except BaseException:
        # cur_fd is already closed in inner finally blocks when opened
        raise

    try:
        st = os.fstat(leaf_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_READ_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(leaf_fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_READ_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(leaf_fd)


def _anchor_in_file(stored_anchor: str, file_text: str) -> bool:
    has_marker = any(marker in stored_anchor for marker in _REDACTION_MARKERS)
    for line in file_text.splitlines():
        if _normalize_ws(line) == stored_anchor or has_marker:
            red = redact_event(line)
            if red.action != "drop" and _normalize_ws(red.text) == stored_anchor:
                return True
    return False


def anchor_in_file(stored_anchor: str, file_text: str) -> bool:
    """Return True if stored_anchor (whitespace-normalized) matches a line in file_text."""
    norm_anchor = _normalize_ws(stored_anchor)
    if not norm_anchor:
        return False
    return _anchor_in_file(norm_anchor, file_text)


def _parse_http_response(raw: bytes) -> tuple[int, dict[str, str], bytes] | None:
    pos = 0
    status: int | None = None
    headers: dict[str, str] = {}
    while pos < len(raw):
        idx_crlf = raw.find(b"\r\n\r\n", pos)
        idx_lf = raw.find(b"\n\n", pos)
        if idx_crlf == -1 and idx_lf == -1:
            return None
        if idx_crlf != -1 and (idx_lf == -1 or idx_crlf < idx_lf):
            sep_idx = idx_crlf
            sep_len = 4
        else:
            sep_idx = idx_lf
            sep_len = 2

        header_text = raw[pos:sep_idx].decode("iso-8859-1", errors="replace")
        lines = header_text.splitlines()
        if not lines:
            return None
        status_match = _HTTP_STATUS_RE.match(lines[0])
        if status_match is None:
            return None
        cur_status = int(status_match.group(1))
        cur_headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, _, v = line.partition(":")
                cur_headers[k.strip().lower()] = v.strip()

        status = cur_status
        headers = cur_headers
        pos = sep_idx + sep_len

        is_interim = 100 <= cur_status < 200
        is_redirect = 300 <= cur_status < 400 and raw[pos : pos + 5] == b"HTTP/"
        if is_interim or is_redirect:
            if is_interim and raw[pos : pos + 5] != b"HTTP/":
                return None
            continue
        break

    if status is None:
        return None
    return status, headers, raw[pos:]


def fetch_file_at_ref(
    repo: str,
    path: str,
    merge_commit: str,
    *,
    timeout: float = 30.0,
    on_rate_limit: Callable[[dict[str, str]], bool] | None = None,
) -> tuple[str, str | None]:
    """Fetch a file via `gh api -i` at a 40-char lowercase commit SHA.

    Returns ('ok', text), ('not_found', None), or ('error', None).
    Raises ValueError on invalid repo, path, or merge_commit.
    When ``on_rate_limit`` is supplied and GitHub returns HTTP 429 or a rate-limit
    HTTP 403 (``x-ratelimit-remaining == "0"`` or ``retry-after`` header present),
    invokes ``on_rate_limit(headers)`` once and retries once if it returns True.
    """
    validate_repo(repo)
    if not isinstance(merge_commit, str) or not _HEX40_LOWER_RE.fullmatch(merge_commit):
        raise ValueError(f"Invalid 40-char lowercase merge commit SHA: {merge_commit!r}")
    validate_repo_relpath(path, reject_dot_git=False)

    encoded_path = "/".join(urllib.parse.quote(seg, safe="") for seg in path.split("/"))
    cmd = [
        "gh",
        "api",
        "-i",
        "-X",
        "GET",
        "-H",
        "Accept: application/vnd.github.raw",
        f"repos/{repo}/contents/{encoded_path}?ref={merge_commit}",
    ]
    env = os.environ.copy()
    env["GH_PROMPT_DISABLED"] = "1"

    for attempt in range(2):
        try:
            with subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                env=env,
            ) as proc:
                assert proc.stdout is not None
                deadline = time.monotonic() + timeout
                chunks: list[bytes] = []
                total = 0
                failed = False
                completed_read = False
                sel = selectors.DefaultSelector()
                try:
                    sel.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            failed = True
                            break
                        events = sel.select(timeout=remaining)
                        if not events:
                            failed = True
                            break
                        chunk = proc.stdout.read(65_536)
                        if not chunk:
                            completed_read = True
                            break
                        total += len(chunk)
                        if total > MAX_GH_FETCH_BYTES:
                            failed = True
                            break
                        chunks.append(chunk)
                except OSError:
                    failed = True
                finally:
                    sel.close()
                    if failed or not completed_read:
                        with contextlib.suppress(OSError):
                            proc.kill()
                        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                            proc.wait(timeout=5)
                    else:
                        rem = max(0.1, deadline - time.monotonic())
                        try:
                            proc.wait(timeout=rem)
                        except subprocess.TimeoutExpired:
                            with contextlib.suppress(OSError):
                                proc.kill()
                            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                                proc.wait(timeout=5)
                            failed = True
                returncode = proc.returncode
        except OSError:
            return "error", None

        if failed:
            return "error", None

        parsed = _parse_http_response(b"".join(chunks))
        if parsed is None:
            return "error", None
        status, headers, body = parsed
        if status == 404:
            return "not_found", None
        if status == 200:
            if returncode != 0:
                return "error", None
            ctype = headers.get("content-type", "").lower()
            if ctype.startswith("application/json"):
                return "not_found", None
            return "ok", body.decode("utf-8", errors="replace")
        is_rate_limit = status == 429 or (
            status == 403
            and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers)
        )
        if attempt == 0 and on_rate_limit is not None and is_rate_limit and on_rate_limit(headers):
            continue
        return "error", None

    return "error", None


def compute_finding_key(
    *,
    repo: str | None,
    path: str,
    cls: str,
    anchor_part: str,
    occurrence: int,
) -> str:
    """Compute the deterministic 32-hex finding_key."""
    payload = json.dumps(
        [(repo or "").lower(), path, cls, anchor_part, occurrence],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def _read_bounded_stdin(stdin_stream: BinaryIO | None, *, max_bytes: int) -> bytes:
    stream = stdin_stream if stdin_stream is not None else sys.stdin.buffer
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65_536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise RecordInputError(f"stdin payload exceeds max size {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _read_json_input(source: str | Path, *, stdin_stream: BinaryIO | None = None) -> Any:
    if str(source) == "-":
        raw = _read_bounded_stdin(stdin_stream, max_bytes=MAX_PAYLOAD_BYTES)
        try:
            return json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RecordInputError(f"Malformed JSON on stdin: {exc}") from exc
    try:
        return read_json_nofollow(Path(source), max_bytes=MAX_PAYLOAD_BYTES, require_private=False)
    except StoreInsecure:
        raise
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecordInputError(f"Cannot read JSON input {source}: {exc}") from exc


def _resolve_and_verify_anchor(
    *,
    raw_anchor: str | None,
    line: int | None,
    file_text: str | None,
    desc_sha256: str,
) -> tuple[str | None, int, str, int]:
    """Resolve, verify, and redact an anchor.

    Returns (stored_anchor, anchor_verified, anchor_part, occurrence).
    """
    candidate = raw_anchor
    if candidate is None and line is not None and line >= 1 and file_text is not None:
        file_lines = file_text.splitlines()
        if 1 <= line <= len(file_lines):
            candidate = file_lines[line - 1]

    if candidate is None or not _normalize_ws(candidate):
        return None, 0, f"desc:{desc_sha256[:16]}", 0

    raw_norm = _normalize_ws(candidate)
    anchor_verified = 0
    occurrence = 0
    if file_text is not None:
        file_lines = file_text.splitlines()
        matching_lines = [
            idx + 1 for idx, ln in enumerate(file_lines) if _normalize_ws(ln) == raw_norm
        ]
        if matching_lines:
            anchor_verified = 1
            if line is not None and line >= 1:
                occurrence = min(
                    range(len(matching_lines)),
                    key=lambda idx: abs(matching_lines[idx] - line),
                )
            else:
                occurrence = 0

    red_anchor = redact_event(candidate)
    if red_anchor.action == "drop":
        return None, 0, f"desc:{desc_sha256[:16]}", 0

    red_norm = _normalize_ws(red_anchor.text)
    if not red_norm:
        return None, 0, f"desc:{desc_sha256[:16]}", 0

    return red_norm, anchor_verified, red_norm, occurrence


def _validate_finding_item(item: Any, idx: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise RecordInputError(f"Finding[{idx}] must be an object")

    reviewer = item.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise RecordInputError(f"Finding[{idx}].reviewer must be a non-empty string")

    category = item.get("category")
    if not isinstance(category, str) or not category.strip():
        raise RecordInputError(f"Finding[{idx}].category must be a non-empty string")

    raw_rule = item.get("rule")
    if raw_rule is not None and not isinstance(raw_rule, str):
        raise RecordInputError(f"Finding[{idx}].rule must be a string or null")

    norm_path = normalize_finding_path(item.get("path"))

    line = item.get("line")
    if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0):
        raise RecordInputError(f"Finding[{idx}].line must be a non-negative integer or null")

    anchor = item.get("anchor")
    if anchor is not None and not isinstance(anchor, str):
        raise RecordInputError(f"Finding[{idx}].anchor must be a string or null")

    description = item.get("description")
    if not isinstance(description, str):
        raise RecordInputError(f"Finding[{idx}].description must be a string")

    verdict = item.get("verdict")
    if verdict not in VALID_VERDICTS:
        raise RecordInputError(f"Finding[{idx}].verdict invalid: {verdict!r}")

    classification = item.get("classification")
    if classification not in VALID_CLASSIFICATIONS:
        raise RecordInputError(f"Finding[{idx}].classification invalid: {classification!r}")

    return {
        "reviewer": reviewer.strip(),
        "category": category.strip(),
        "raw_rule": raw_rule,
        "path": norm_path,
        "line": line,
        "anchor": anchor,
        "description": description,
        "verdict": verdict,
        "classification": classification,
    }


def record_findings(
    *,
    run_id: str,
    findings_file: str | Path,
    now_fn: Callable[[], datetime] | None = None,
    stdin_stream: BinaryIO | None = None,
) -> dict[str, Any]:
    """Record reviewed findings for an open run and report suppressions/duplicates."""
    payload = _read_json_input(findings_file, stdin_stream=stdin_stream)
    if not isinstance(payload, list):
        raise RecordInputError("Findings payload must be a JSON array")

    validated_items = [_validate_finding_item(item, i) for i, item in enumerate(payload)]
    now = _now_utc(now_fn)

    conn = db.connect()
    try:
        run_row = conn.execute(
            """
            SELECT run_id, skill, repo, repo_path, head_sha, worktree_anchors, status
            FROM runs WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise RecordInputError(f"Unknown run_id: {run_id}")
        if run_row["status"] == "finalized":
            raise RecordInputError(f"Cannot record findings into finalized run: {run_id}")

        skill = str(run_row["skill"])
        repo = str(run_row["repo"]) if run_row["repo"] is not None else None
        repo_path = Path(run_row["repo_path"]) if run_row["repo_path"] is not None else None
        head_sha = str(run_row["head_sha"]) if run_row["head_sha"] is not None else None
        worktree_anchors = bool(run_row["worktree_anchors"])

        loaded_by_rule: dict[str, set[str]] = {}
        for row in conn.execute(
            "SELECT rule_id, reviewer FROM loaded WHERE run_id = ?",
            (run_id,),
        ):
            loaded_by_rule.setdefault(str(row["rule_id"]), set()).add(str(row["reviewer"]))

        active_suppressions: set[str] = set()
        for sup_row in conn.execute("SELECT finding_key, expires_at FROM suppressions"):
            try:
                if _parse_iso_dt(str(sup_row["expires_at"])) > now:
                    active_suppressions.add(str(sup_row["finding_key"]))
            except ValueError:
                continue

        file_cache: dict[str, str | None] = {}
        if repo_path is not None and not worktree_anchors and head_sha is not None:
            unique_paths = list(dict.fromkeys(item["path"] for item in validated_items))
            if unique_paths:
                inspected = _inspect_committed_files(repo_path, head_sha, unique_paths)
                for norm_path, (status, text) in inspected.items():
                    file_cache[norm_path] = text if status == "ok" else None
        seen_keys: set[str] = set()
        db_rows: list[tuple[Any, ...]] = []
        results: list[dict[str, Any]] = []
        invalid_citations = 0

        for idx, item in enumerate(validated_items):
            reviewer = item["reviewer"]
            category = item["category"]
            norm_path = item["path"]
            line = item["line"]

            if norm_path not in file_cache:
                file_cache[norm_path] = (
                    _read_worktree_file(repo_path, norm_path)
                    if repo_path is not None and worktree_anchors
                    else None
                )
            file_text = file_cache[norm_path]

            raw_rule = item["raw_rule"]
            cited_rule: str | None = None
            if isinstance(raw_rule, str):
                stripped_rule = raw_rule.strip()
                if stripped_rule and stripped_rule.lower() != "none":
                    cited_rule = stripped_rule

            mapped = resolve_reviewer(skill, reviewer)
            rule_id: str | None = None
            if cited_rule is not None:
                loaded_reviewers = loaded_by_rule.get(cited_rule, set())
                if any(r in mapped or r in {"verifier", "*"} for r in loaded_reviewers):
                    rule_id = cited_rule
                else:
                    invalid_citations += 1

            primary_reviewer = resolve_finding_reviewer(skill, reviewer)
            cls = rule_id if rule_id is not None else f"{primary_reviewer}:{category}"

            red_desc = redact_event(item["description"])
            norm_red_desc = "" if red_desc.action == "drop" else _normalize_ws(red_desc.text)
            desc_sha256 = hashlib.sha256(norm_red_desc.encode("utf-8")).hexdigest()

            stored_anchor, anchor_verified, anchor_part, occurrence = _resolve_and_verify_anchor(
                raw_anchor=item["anchor"],
                line=line,
                file_text=file_text,
                desc_sha256=desc_sha256,
            )

            finding_key = compute_finding_key(
                repo=repo,
                path=norm_path,
                cls=cls,
                anchor_part=anchor_part,
                occurrence=occurrence,
            )

            is_duplicate = finding_key in seen_keys
            seen_keys.add(finding_key)

            db_rows.append(
                (
                    run_id,
                    finding_key,
                    reviewer,
                    category,
                    rule_id,
                    cited_rule,
                    norm_path,
                    line,
                    stored_anchor,
                    anchor_verified,
                    item["verdict"],
                    item["classification"],
                    desc_sha256,
                )
            )
            results.append(
                {
                    "index": idx,
                    "finding_key": finding_key,
                    "suppressed": finding_key in active_suppressions,
                    "duplicate": is_duplicate,
                }
            )

        with db.transaction(conn):
            live_run = conn.execute(
                "SELECT status FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if live_run is None:
                raise RecordInputError(f"Unknown run_id: {run_id}")
            if live_run["status"] == "finalized":
                raise RecordInputError(f"Cannot record findings into finalized run: {run_id}")
            if db_rows:
                conn.executemany(
                    """
                    INSERT INTO findings (
                        run_id, finding_key, reviewer, category, rule_id, cited_rule,
                        path, line, anchor, anchor_verified, verdict, classification,
                        description_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, finding_key) DO UPDATE SET
                        rule_id = COALESCE(findings.rule_id, excluded.rule_id),
                        cited_rule = COALESCE(findings.cited_rule, excluded.cited_rule),
                        anchor = COALESCE(findings.anchor, excluded.anchor),
                        anchor_verified = MAX(findings.anchor_verified, excluded.anchor_verified),
                        verdict = CASE
                            WHEN (
                                CASE excluded.verdict
                                    WHEN 'verified' THEN 4
                                    WHEN 'needs_context' THEN 3
                                    WHEN 'unverified' THEN 2
                                    WHEN 'false_positive' THEN 1
                                    ELSE 0
                                END
                            ) > (
                                CASE findings.verdict
                                    WHEN 'verified' THEN 4
                                    WHEN 'needs_context' THEN 3
                                    WHEN 'unverified' THEN 2
                                    WHEN 'false_positive' THEN 1
                                    ELSE 0
                                END
                            ) THEN excluded.verdict
                            ELSE findings.verdict
                        END,
                        classification = CASE
                            WHEN (
                                CASE excluded.verdict
                                    WHEN 'verified' THEN 4
                                    WHEN 'needs_context' THEN 3
                                    WHEN 'unverified' THEN 2
                                    WHEN 'false_positive' THEN 1
                                    ELSE 0
                                END
                            ) > (
                                CASE findings.verdict
                                    WHEN 'verified' THEN 4
                                    WHEN 'needs_context' THEN 3
                                    WHEN 'unverified' THEN 2
                                    WHEN 'false_positive' THEN 1
                                    ELSE 0
                                END
                            ) THEN excluded.classification
                            ELSE findings.classification
                        END
                    """,
                    db_rows,
                )

        return {"findings": results, "invalid_citations": invalid_citations}
    finally:
        conn.close()


def _dp_sanitize_path_field(value: str) -> str:
    if any(part == ".." for part in Path(value).parts) or value.startswith("/"):
        return "<invalid>"
    clean = re.sub(r"[^\w./_-]", "_", value)
    return clean[:_DP_MAX_FIELD_LEN]


def _dp_fingerprint(file_val: str, category: str, line_val: str, skill: str) -> str:
    line_num = int(line_val) if line_val.isdigit() else 0
    normalized = f"{file_val}|{category}|{line_num}|{skill}"
    return hashlib.sha256(normalized.encode()).hexdigest()[:32]


def _find_main_worktree_safe(start_dir: Path) -> Path:
    try:
        proc = run_safe_git(start_dir, ["worktree", "list", "--porcelain"], timeout=10.0)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return start_dir
    if proc.returncode != 0:
        return start_dir
    for block in proc.stdout.split("\n\n"):
        lines = block.splitlines()
        if "bare" in lines:
            continue
        for line in lines:
            if line.startswith("worktree "):
                return Path(line[len("worktree ") :].strip())
    return start_dir


def _find_validated_memory_dir(root: Path) -> Path | None:
    for name in _MEMORY_DIR_CANDIDATES:
        candidate = root / name
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        core_count = 0
        for core_file in _CORE_MEMORY_FILES:
            try:
                fst = os.lstat(candidate / core_file)
            except OSError:
                continue
            if not stat.S_ISLNK(fst.st_mode) and stat.S_ISREG(fst.st_mode):
                core_count += 1
        if core_count >= 2:
            return candidate
    return None


def _load_dp_earliest_index(checkout_dir: Path) -> dict[str, datetime]:
    """Load main worktree's review-decisions.json as fingerprint -> earliest decided_at UTC."""
    try:
        main_root = _find_main_worktree_safe(checkout_dir)
        mem_dir = _find_validated_memory_dir(main_root)
        if mem_dir is None:
            return {}
        dec_path = mem_dir / "review-decisions.json"
        data = read_json_nofollow(dec_path, max_bytes=MAX_FILE_READ_BYTES, require_private=False)
    except (OSError, ValueError, StoreInsecure, json.JSONDecodeError, UnicodeDecodeError):
        return {}

    if not isinstance(data, dict):
        return {}
    decisions = data.get("decisions")
    if not isinstance(decisions, list):
        return {}

    index: dict[str, datetime] = {}
    for entry in decisions:
        if not isinstance(entry, dict):
            continue
        fp = entry.get("fingerprint")
        decided_at = entry.get("decided_at")
        if not isinstance(fp, str) or not fp or not isinstance(decided_at, str) or not decided_at:
            continue
        try:
            dt = _parse_iso_dt(decided_at)
        except ValueError:
            continue
        prev = index.get(fp)
        if prev is None or dt < prev:
            index[fp] = dt
    return index


def _is_dp_carried_over(
    *,
    dp: str,
    checkout_dir: Path,
    run_started_at: str | None,
    dp_index: dict[str, datetime] | None = None,
) -> bool:
    """Best-effort check against main worktree's review-decisions.json."""
    if not run_started_at:
        return False
    parts = [p.strip() for p in dp.split(",")]
    if len(parts) != 4:
        return False
    raw_file, raw_line, cat, skill = parts
    if not raw_file or not cat:
        return False
    sanitized_file = _dp_sanitize_path_field(raw_file)
    if sanitized_file == "<invalid>":
        return False
    fp = _dp_fingerprint(sanitized_file, cat, raw_line or "0", skill or "unknown")

    try:
        started_dt = _parse_iso_dt(run_started_at)
    except ValueError:
        return False

    index = dp_index if dp_index is not None else _load_dp_earliest_index(checkout_dir)
    earliest = index.get(fp)
    return earliest is not None and earliest < started_dt


def _detect_current_branch(repo_path: Path) -> str | None:
    try:
        proc = run_safe_git(repo_path, ["branch", "--show-current"], timeout=10.0)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return None
    if proc.returncode != 0:
        return None
    br = proc.stdout.strip()
    return br if br else None


def _validate_outcome_item(item: Any, idx: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise RecordInputError(f"Outcome[{idx}] must be an object")

    finding_key = item.get("finding_key")
    if not isinstance(finding_key, str) or not finding_key.strip():
        raise RecordInputError(f"Outcome[{idx}].finding_key must be a non-empty string")

    kind = item.get("kind")
    if kind not in VALID_OUTCOME_KINDS:
        raise RecordInputError(f"Outcome[{idx}].kind invalid: {kind!r}")

    strength = item.get("strength")
    if strength not in VALID_OUTCOME_STRENGTHS:
        raise RecordInputError(f"Outcome[{idx}].strength invalid: {strength!r}")

    source = item.get("source")
    if source not in VALID_OUTCOME_SOURCES:
        raise RecordInputError(f"Outcome[{idx}].source invalid: {source!r}")

    ref = item.get("ref")
    if not isinstance(ref, str) or not ref:
        raise RecordInputError(f"Outcome[{idx}].ref must be a non-empty string")

    run_id = item.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise RecordInputError(f"Outcome[{idx}].run_id must be a non-empty string or null")

    raw_repo = item.get("repo")
    repo: str | None = None
    if raw_repo is not None:
        if not isinstance(raw_repo, str):
            raise RecordInputError(f"Outcome[{idx}].repo must be a string or null")
        if raw_repo.strip():
            try:
                repo = validate_repo(raw_repo.strip())
            except ValueError as exc:
                raise RecordInputError(str(exc)) from exc

    raw_branch = item.get("branch")
    branch: str | None = None
    if raw_branch is not None:
        if not isinstance(raw_branch, str):
            raise RecordInputError(f"Outcome[{idx}].branch must be a string or null")
        if raw_branch.strip():
            branch = validate_branch(raw_branch.strip())

    carried_over = item.get("carried_over", False)
    if not isinstance(carried_over, bool):
        raise RecordInputError(f"Outcome[{idx}].carried_over must be a boolean")

    dp = item.get("dp")
    if dp is not None and not isinstance(dp, str):
        raise RecordInputError(f"Outcome[{idx}].dp must be a string or null")

    return {
        "finding_key": finding_key.strip(),
        "kind": kind,
        "strength": strength,
        "source": source,
        "ref": ref,
        "run_id": run_id.strip() if isinstance(run_id, str) else None,
        "repo": repo,
        "branch": branch,
        "carried_over": carried_over,
        "dp": dp,
    }


def record_outcomes(
    outcomes: Sequence[dict[str, Any]],
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Record one or more review finding outcomes and update suppressions."""
    validated = [_validate_outcome_item(item, i) for i, item in enumerate(outcomes)]
    now = _now_utc(now_fn)
    now_iso = _format_iso_utc(now)

    conn = db.connect()
    try:
        cfg = load_config()
        suppression_days = int(cfg.get("suppression_days", 90))
        expires_iso = _format_iso_utc(now + timedelta(days=suppression_days))

        run_cache: dict[str, sqlite3.Row] = {}
        checkout_cache: dict[Path, tuple[str | None, str | None]] = {}
        dp_index_cache: dict[Path, dict[str, datetime]] = {}
        resolved_items: list[dict[str, Any]] = []

        all_fks = list(dict.fromkeys(item["finding_key"] for item in validated))
        existing_fks: set[str] = set()
        for start in range(0, len(all_fks), 500):
            chunk = all_fks[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT DISTINCT finding_key FROM findings WHERE finding_key IN ({placeholders})",
                tuple(chunk),
            ):
                existing_fks.add(str(row["finding_key"]))

        for item in validated:
            fk = item["finding_key"]
            if fk not in existing_fks:
                raise RecordInputError(f"Unknown finding_key: {fk}")

        needed_started_fks = list(
            dict.fromkeys(
                item["finding_key"]
                for item in validated
                if item["run_id"] is None
                and item["strength"] == "strong"
                and item["source"] != "fix"
                and not item["carried_over"]
                and item["dp"]
            )
        )
        latest_started_cache: dict[str, str] = {}
        for start in range(0, len(needed_started_fks), 500):
            chunk = needed_started_fks[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"""
                SELECT finding_key, started_at
                FROM (
                    SELECT
                        f.finding_key,
                        r.started_at,
                        ROW_NUMBER() OVER (
                            PARTITION BY f.finding_key
                            ORDER BY r.started_at DESC, r.rowid DESC
                        ) AS rn
                    FROM findings f
                    JOIN runs r ON r.run_id = f.run_id
                    WHERE f.finding_key IN ({placeholders})
                )
                WHERE rn = 1
                """,
                tuple(chunk),
            ):
                latest_started_cache[str(row["finding_key"])] = str(row["started_at"])

        for item in validated:
            fk = item["finding_key"]

            run_id = item["run_id"]
            run_row: sqlite3.Row | None = None
            if run_id is not None:
                run_row = run_cache.get(run_id)
                if run_row is None:
                    run_row = conn.execute(
                        """
                        SELECT run_id, repo, repo_path, branch, started_at
                        FROM runs WHERE run_id = ?
                        """,
                        (run_id,),
                    ).fetchone()
                    if run_row is None:
                        raise RecordInputError(f"Unknown run_id: {run_id}")
                    run_cache[run_id] = run_row

            checkout_dir = (
                Path(run_row["repo_path"])
                if run_row is not None and run_row["repo_path"] is not None
                else Path.cwd()
            )
            if checkout_dir not in checkout_cache:
                if checkout_dir.is_dir():
                    checkout_cache[checkout_dir] = (
                        resolve_repo(checkout_dir),
                        _detect_current_branch(checkout_dir),
                    )
                else:
                    checkout_cache[checkout_dir] = (None, None)
            cwd_repo, cwd_branch = checkout_cache[checkout_dir]

            repo = (
                item["repo"]
                or (str(run_row["repo"]) if run_row and run_row["repo"] is not None else None)
                or cwd_repo
            )
            branch = (
                item["branch"]
                or (str(run_row["branch"]) if run_row and run_row["branch"] is not None else None)
                or cwd_branch
            )

            eff_strength = item["strength"]
            if item["source"] == "fix" or item["carried_over"]:
                eff_strength = "weak"
            elif eff_strength == "strong" and item["dp"]:
                started_at = (
                    str(run_row["started_at"])
                    if run_row is not None
                    else latest_started_cache.get(fk)
                )
                if checkout_dir not in dp_index_cache:
                    dp_index_cache[checkout_dir] = (
                        _load_dp_earliest_index(checkout_dir) if checkout_dir.is_dir() else {}
                    )
                if _is_dp_carried_over(
                    dp=item["dp"],
                    checkout_dir=checkout_dir,
                    run_started_at=started_at,
                    dp_index=dp_index_cache[checkout_dir],
                ):
                    eff_strength = "weak"

            resolved_items.append(
                {
                    "finding_key": fk,
                    "kind": item["kind"],
                    "strength": eff_strength,
                    "source": item["source"],
                    "ref": item["ref"],
                    "run_id": run_id,
                    "repo": repo,
                    "branch": branch,
                }
            )

        out_results: list[dict[str, Any]] = []
        if resolved_items:
            with db.transaction(conn):
                for entry in resolved_items:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO outcomes (
                            finding_key, kind, strength, source, ref, run_id, repo, branch, ts
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry["finding_key"],
                            entry["kind"],
                            entry["strength"],
                            entry["source"],
                            entry["ref"],
                            entry["run_id"],
                            entry["repo"],
                            entry["branch"],
                            now_iso,
                        ),
                    )
                    inserted = cur.rowcount > 0
                    if inserted and entry["strength"] == "strong":
                        if entry["kind"] == "dismissed":
                            reason = f"dismissed ({entry['source']}: {entry['ref'][:120]})"
                            conn.execute(
                                """
                                INSERT INTO suppressions (
                                    finding_key, reason, created_at, expires_at
                                ) VALUES (?, ?, ?, ?)
                                ON CONFLICT(finding_key) DO UPDATE SET
                                    reason = excluded.reason,
                                    created_at = excluded.created_at,
                                    expires_at = excluded.expires_at
                                """,
                                (entry["finding_key"], reason, now_iso, expires_iso),
                            )
                        elif entry["kind"] == "accepted":
                            conn.execute(
                                "DELETE FROM suppressions WHERE finding_key = ?",
                                (entry["finding_key"],),
                            )

                    out_results.append(
                        {
                            "finding_key": entry["finding_key"],
                            "kind": entry["kind"],
                            "strength": entry["strength"],
                            "inserted": inserted,
                        }
                    )

        return {"recorded": sum(1 for r in out_results if r["inserted"]), "outcomes": out_results}
    finally:
        conn.close()


def reconcile_run(
    *,
    run_id: str,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Record weak anchor-diff fixed outcomes for earlier PR findings whose anchor disappeared."""
    now_iso = _format_iso_utc(_now_utc(now_fn))
    conn = db.connect()
    try:
        run_row = conn.execute(
            """
            SELECT rowid, run_id, repo, repo_path, pr, branch, head_sha, started_at
            FROM runs WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise RecordInputError(f"Unknown run_id: {run_id}")

        pr = run_row["pr"]
        head_sha = run_row["head_sha"]
        repo = run_row["repo"]
        repo_path_str = run_row["repo_path"]
        branch = run_row["branch"]
        if pr is None or head_sha is None or repo is None or repo_path_str is None:
            return {"reconciled": 0, "skipped": "missing pr, head_sha, repo, or repo_path"}

        try:
            validated_sha = validate_sha(str(head_sha))
        except ValueError as exc:
            raise RecordInputError(str(exc)) from exc

        repo_path = Path(str(repo_path_str))
        if not repo_path.is_dir():
            return {"reconciled": 0, "skipped": "repo_path missing"}

        try:
            commit_check = run_safe_git(
                repo_path,
                ["rev-parse", "--verify", f"{validated_sha}^{{commit}}"],
                timeout=10.0,
            )
        except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
            return {"reconciled": 0, "skipped": "head_sha unverifiable"}
        if commit_check.returncode != 0:
            return {"reconciled": 0, "skipped": "head_sha unverifiable"}

        candidates = conn.execute(
            """
            SELECT f.finding_key, f.path, f.anchor
            FROM findings f
            JOIN runs r ON r.run_id = f.run_id
            WHERE LOWER(r.repo) = LOWER(?)
              AND r.pr = ?
              AND r.run_id != ?
              AND (r.started_at < ? OR (r.started_at = ? AND r.rowid < ?))
              AND f.anchor_verified = 1
              AND f.anchor IS NOT NULL
              AND f.path IS NOT NULL
              AND (f.verdict IS NULL OR f.verdict != 'false_positive')
              AND COALESCE(
                  (
                      SELECT o.kind
                      FROM outcomes o
                      WHERE o.finding_key = f.finding_key
                        AND o.strength = 'strong'
                        AND o.kind IN ('accepted', 'dismissed')
                      ORDER BY o.ts DESC, o.rowid DESC
                      LIMIT 1
                  ),
                  ''
              ) != 'dismissed'
              AND NOT EXISTS (
                  SELECT 1 FROM findings cur
                  WHERE cur.run_id = ? AND cur.finding_key = f.finding_key
              )
            ORDER BY r.started_at DESC, r.rowid DESC
            """,
            (
                str(repo),
                int(pr),
                run_id,
                str(run_row["started_at"]),
                str(run_row["started_at"]),
                int(run_row["rowid"]),
                run_id,
            ),
        ).fetchall()

        seen_keys: set[str] = set()
        valid_candidates: list[tuple[str, str, str]] = []
        unique_paths: list[str] = []
        seen_paths: set[str] = set()

        for row in candidates:
            fk = str(row["finding_key"])
            if fk in seen_keys:
                continue
            seen_keys.add(fk)

            rel_path = str(row["path"])
            stored_anchor = str(row["anchor"])
            try:
                validate_repo_relpath(rel_path, reject_dot_git=True)
            except ValueError:
                continue

            valid_candidates.append((fk, rel_path, stored_anchor))
            if rel_path not in seen_paths:
                seen_paths.add(rel_path)
                unique_paths.append(rel_path)

        file_cache = _inspect_committed_files(repo_path, validated_sha, unique_paths)
        fixed_keys: list[str] = []

        for fk, rel_path, stored_anchor in valid_candidates:
            status, file_text = file_cache[rel_path]
            if status == "missing" or (
                status == "ok"
                and file_text is not None
                and not _anchor_in_file(stored_anchor, file_text)
            ):
                fixed_keys.append(fk)

        inserted = 0
        if fixed_keys:
            with db.transaction(conn):
                for fk in fixed_keys:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO outcomes (
                            finding_key, kind, strength, source, ref, run_id, repo, branch, ts
                        ) VALUES (?, 'fixed', 'weak', 'anchor-diff', ?, ?, ?, ?, ?)
                        """,
                        (
                            fk,
                            validated_sha,
                            run_id,
                            str(repo),
                            str(branch) if branch is not None else None,
                            now_iso,
                        ),
                    )
                    inserted += cur.rowcount

        return {"reconciled": inserted}
    finally:
        conn.close()


def _run_gh_command(
    args: Sequence[str], *, timeout: float = 15.0
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GH_PROMPT_DISABLED"] = "1"
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _lookup_default_branch(repo: str) -> str | None:
    try:
        proc = _run_gh_command(
            [
                "repo",
                "view",
                "--json",
                "defaultBranchRef",
                "-q",
                ".defaultBranchRef.name",
                "--",
                repo,
            ]
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    name = proc.stdout.strip()
    return name if name else None


def _select_pr_from_list(
    prs: list[dict[str, Any]], started_at_dt: datetime
) -> tuple[int, str] | None:
    """Select PR: (1) OPEN, (2) earliest MERGED > started_at, (3) CLOSED > started_at."""
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        num = pr.get("number")
        if (
            pr.get("state") == "OPEN"
            and isinstance(num, int)
            and not isinstance(num, bool)
            and num > 0
        ):
            return num, "OPEN"

    merged_after: list[tuple[datetime, int]] = []
    for pr in prs:
        if not isinstance(pr, dict) or pr.get("state") != "MERGED":
            continue
        num = pr.get("number")
        merged_at_raw = pr.get("mergedAt")
        if (
            not isinstance(num, int)
            or isinstance(num, bool)
            or num <= 0
            or not isinstance(merged_at_raw, str)
            or not merged_at_raw
        ):
            continue
        try:
            merged_dt = _parse_iso_dt(merged_at_raw)
        except ValueError:
            continue
        if merged_dt > started_at_dt:
            merged_after.append((merged_dt, num))
    if merged_after:
        merged_after.sort(key=lambda item: (item[0], item[1]))
        return merged_after[0][1], "MERGED"

    for pr in prs:
        if not isinstance(pr, dict) or pr.get("state") != "CLOSED":
            continue
        num = pr.get("number")
        closed_at_raw = pr.get("closedAt")
        if (
            not isinstance(num, int)
            or isinstance(num, bool)
            or num <= 0
            or not isinstance(closed_at_raw, str)
            or not closed_at_raw
        ):
            continue
        try:
            closed_dt = _parse_iso_dt(closed_at_raw)
        except ValueError:
            continue
        if closed_dt > started_at_dt:
            return num, "CLOSED"

    return None


_TERMINAL_MERGE_STATES: frozenset[str] = frozenset({"merged", "closed", "unresolvable"})


def _upsert_merge_check(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    pr: int | None,
    state: str,
    attempts: int,
    checked_at: str,
) -> bool:
    cur = conn.execute(
        """
        INSERT INTO merge_checks (run_id, pr, state, attempts, checked_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(run_id) DO UPDATE SET
            pr = COALESCE(excluded.pr, merge_checks.pr),
            state = excluded.state,
            attempts = excluded.attempts,
            checked_at = excluded.checked_at
        WHERE merge_checks.state = 'open'
        """,
        (run_id, pr, state, attempts, checked_at),
    )
    return cur.rowcount > 0


def _mark_unresolvable(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    pr: int | None,
    attempts: int,
    checked_at: str,
    counts: dict[str, int],
) -> None:
    with db.transaction(conn):
        live = conn.execute(
            "SELECT state, attempts FROM merge_checks WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if live is not None and live["state"] in _TERMINAL_MERGE_STATES:
            return
        cur_attempts = int(live["attempts"]) if live is not None else attempts
        updated = _upsert_merge_check(
            conn,
            run_id=run_id,
            pr=pr,
            state="unresolvable",
            attempts=cur_attempts,
            checked_at=checked_at,
        )
    if updated:
        counts["unresolvable"] += 1


def _record_merge_error(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    pr: int | None,
    checked_at: str,
    counts: dict[str, int],
    in_transaction: bool = False,
) -> None:
    def _apply() -> str | None:
        live = conn.execute(
            "SELECT state, attempts FROM merge_checks WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if live is not None and live["state"] in _TERMINAL_MERGE_STATES:
            return None
        current_attempts = int(live["attempts"]) if live is not None else 0
        next_attempts = current_attempts + 1
        next_state = "unresolvable" if next_attempts >= MERGE_CHECK_MAX_ATTEMPTS else "open"
        updated = _upsert_merge_check(
            conn,
            run_id=run_id,
            pr=pr,
            state=next_state,
            attempts=next_attempts,
            checked_at=checked_at,
        )
        return next_state if updated else None

    if in_transaction:
        next_state = _apply()
    else:
        with db.transaction(conn):
            next_state = _apply()
    if next_state is not None:
        counts["errors"] += 1
        counts[next_state] += 1


def _resolve_run_pr(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    valid_repo: str,
    branch: str | None,
    prev_attempts: int,
    started_at_dt: datetime,
    now: datetime,
    now_iso: str,
    default_branch_cache: dict[str, str | None],
    counts: dict[str, int],
) -> tuple[int | None, bool]:
    if branch is None or branch == "":
        _mark_unresolvable(
            conn,
            run_id=run_id,
            pr=None,
            attempts=prev_attempts,
            checked_at=now_iso,
            counts=counts,
        )
        return None, True

    try:
        valid_branch = validate_branch(branch)
    except RecordInputError:
        _mark_unresolvable(
            conn,
            run_id=run_id,
            pr=None,
            attempts=prev_attempts,
            checked_at=now_iso,
            counts=counts,
        )
        return None, True

    repo_key = valid_repo.lower()
    if repo_key not in default_branch_cache:
        default_branch_cache[repo_key] = _lookup_default_branch(valid_repo)
    default_branch = default_branch_cache[repo_key]
    if default_branch is None:
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=None,
            checked_at=now_iso,
            counts=counts,
        )
        return None, True

    if valid_branch == default_branch:
        _mark_unresolvable(
            conn,
            run_id=run_id,
            pr=None,
            attempts=prev_attempts,
            checked_at=now_iso,
            counts=counts,
        )
        return None, True

    try:
        list_proc = _run_gh_command(
            [
                "pr",
                "list",
                f"-R={valid_repo}",
                f"--head={valid_branch}",
                "--author=@me",
                "--state=all",
                "--json",
                "number,state,mergedAt,closedAt,createdAt",
            ]
        )
        if list_proc.returncode != 0:
            raise RuntimeError("gh pr list failed")
        pr_list = json.loads(list_proc.stdout)
        if not isinstance(pr_list, list):
            raise ValueError("gh pr list output not a list")
    except (
        OSError,
        subprocess.TimeoutExpired,
        RuntimeError,
        ValueError,
        json.JSONDecodeError,
    ):
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=None,
            checked_at=now_iso,
            counts=counts,
        )
        return None, True

    selected = _select_pr_from_list(pr_list, started_at_dt)
    if selected is None:
        age = now - started_at_dt
        if age <= timedelta(days=MERGE_CHECK_PR_WAIT_DAYS):
            with db.transaction(conn):
                live = conn.execute(
                    "SELECT state, attempts FROM merge_checks WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if live is None or live["state"] == "open":
                    cur_attempts = int(live["attempts"]) if live is not None else prev_attempts
                    if _upsert_merge_check(
                        conn,
                        run_id=run_id,
                        pr=None,
                        state="open",
                        attempts=cur_attempts,
                        checked_at=now_iso,
                    ):
                        counts["open"] += 1
        else:
            _mark_unresolvable(
                conn,
                run_id=run_id,
                pr=None,
                attempts=prev_attempts,
                checked_at=now_iso,
                counts=counts,
            )
        return None, True

    return selected[0], False


def _process_merged_pr(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    pr_num: int,
    valid_repo: str,
    branch: str | None,
    prev_attempts: int,
    started_at_dt: datetime,
    pr_info: dict[str, Any],
    findings_list: list[tuple[str, str, str]],
    file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]],
    now_iso: str,
    counts: dict[str, int],
) -> None:
    merged_at_raw = pr_info.get("mergedAt")
    try:
        if not isinstance(merged_at_raw, str) or not merged_at_raw:
            raise ValueError("missing mergedAt")
        merged_at_dt = _parse_iso_dt(merged_at_raw)
    except ValueError:
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=pr_num,
            checked_at=now_iso,
            counts=counts,
        )
        return

    if merged_at_dt <= started_at_dt:
        _mark_unresolvable(
            conn,
            run_id=run_id,
            pr=pr_num,
            attempts=prev_attempts,
            checked_at=now_iso,
            counts=counts,
        )
        return

    raw_mc = pr_info.get("mergeCommit")
    merge_commit = raw_mc.get("oid") if isinstance(raw_mc, dict) else raw_mc
    if not isinstance(merge_commit, str) or not _HEX40_LOWER_RE.fullmatch(merge_commit):
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=pr_num,
            checked_at=now_iso,
            counts=counts,
        )
        return

    had_error = False
    to_upgrade: list[str] = []
    for fk, rel_path, stored_anchor in findings_list:
        cache_key = (valid_repo.lower(), merge_commit, rel_path)
        if cache_key not in file_fetch_cache:
            try:
                file_fetch_cache[cache_key] = fetch_file_at_ref(valid_repo, rel_path, merge_commit)
            except ValueError:
                file_fetch_cache[cache_key] = ("error", None)

        fetch_status, body_text = file_fetch_cache[cache_key]
        if fetch_status == "error":
            had_error = True
        elif fetch_status == "not_found" or (
            fetch_status == "ok"
            and body_text is not None
            and not _anchor_in_file(stored_anchor, body_text)
        ):
            to_upgrade.append(fk)

    with db.transaction(conn):
        for fk in to_upgrade:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outcomes (
                    finding_key, kind, strength, source, ref, run_id, repo, branch, ts
                ) VALUES (?, 'accepted', 'strong', 'merge', ?, ?, ?, ?, ?)
                """,
                (fk, merge_commit, run_id, valid_repo, branch, now_iso),
            )
            if cur.rowcount > 0:
                counts["upgraded"] += cur.rowcount
                conn.execute("DELETE FROM suppressions WHERE finding_key = ?", (fk,))

        if had_error:
            _record_merge_error(
                conn,
                run_id=run_id,
                pr=pr_num,
                checked_at=now_iso,
                counts=counts,
                in_transaction=True,
            )
        else:
            live = conn.execute(
                "SELECT state, attempts FROM merge_checks WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if live is None or live["state"] == "open":
                cur_attempts = int(live["attempts"]) if live is not None else prev_attempts
                if _upsert_merge_check(
                    conn,
                    run_id=run_id,
                    pr=pr_num,
                    state="merged",
                    attempts=cur_attempts,
                    checked_at=now_iso,
                ):
                    counts["merged"] += 1


def _collect_merge_check_candidates(
    conn: sqlite3.Connection,
    *,
    filter_repo: str | None,
) -> tuple[
    list[str],
    dict[str, sqlite3.Row],
    dict[str, list[tuple[str, str, str]]],
]:
    """Load weak fix outcomes, attribute them to eligible runs, and cap to MAX_MERGE_CHECK_RUNS."""
    raw_outcomes = conn.execute(
        """
        SELECT o.finding_key, o.run_id, o.repo, o.branch
        FROM outcomes o
        WHERE o.kind = 'accepted'
          AND o.strength = 'weak'
          AND o.source = 'fix'
          AND NOT EXISTS (
              SELECT 1 FROM outcomes m
              WHERE m.finding_key = o.finding_key AND m.source = 'merge'
          )
        ORDER BY o.rowid ASC
        """
    ).fetchall()

    all_fks = list(dict.fromkeys(str(r["finding_key"]) for r in raw_outcomes))
    all_out_run_ids = list(
        dict.fromkeys(str(r["run_id"]) for r in raw_outcomes if r["run_id"] is not None)
    )

    runs_by_id: dict[str, sqlite3.Row] = {}
    for start in range(0, len(all_out_run_ids), 500):
        chunk = all_out_run_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""
            SELECT r.run_id, r.repo, COALESCE(r.pr, mc.pr) AS pr, r.branch, r.started_at,
                   mc.state AS mc_state, mc.attempts AS mc_attempts,
                   mc.checked_at AS mc_checked_at
            FROM runs r
            LEFT JOIN merge_checks mc ON mc.run_id = r.run_id
            WHERE r.run_id IN ({placeholders})
            """,
            tuple(chunk),
        ):
            runs_by_id[str(r["run_id"])] = r

    findings_by_run_fk: dict[tuple[str, str], sqlite3.Row] = {}
    latest_by_fk_repo_branch: dict[tuple[str, str, str], sqlite3.Row] = {}
    for start in range(0, len(all_fks), 500):
        chunk = all_fks[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""
            SELECT r.run_id, r.repo, COALESCE(r.pr, mc.pr) AS pr, r.branch, r.started_at,
                   mc.state AS mc_state, mc.attempts AS mc_attempts,
                   mc.checked_at AS mc_checked_at,
                   f.finding_key AS finding_key,
                   f.path AS path, f.anchor AS anchor, f.anchor_verified AS anchor_verified
            FROM findings f
            JOIN runs r ON r.run_id = f.run_id
            LEFT JOIN merge_checks mc ON mc.run_id = r.run_id
            WHERE f.finding_key IN ({placeholders})
            ORDER BY r.started_at DESC, r.rowid DESC
            """,
            tuple(chunk),
        ):
            r_id = str(r["run_id"])
            r_fk = str(r["finding_key"])
            findings_by_run_fk[(r_id, r_fk)] = r
            if r["repo"] is not None and r["branch"] is not None and r["branch"] != "":
                rb_key = (r_fk, str(r["repo"]).lower(), str(r["branch"]))
                if rb_key not in latest_by_fk_repo_branch:
                    latest_by_fk_repo_branch[rb_key] = r

    run_info: dict[str, sqlite3.Row] = {}
    run_findings: dict[str, list[tuple[str, str, str]]] = {}
    seen_run_fk: set[tuple[str, str]] = set()

    for row in raw_outcomes:
        fk = str(row["finding_key"])
        out_run_id = str(row["run_id"]) if row["run_id"] is not None else None
        out_repo = str(row["repo"]) if row["repo"] is not None else None
        out_branch = str(row["branch"]) if row["branch"] is not None else None

        attributed_run: sqlite3.Row | None = (
            runs_by_id.get(out_run_id) if out_run_id is not None else None
        )
        finding_row: sqlite3.Row | None = (
            findings_by_run_fk.get((out_run_id, fk))
            if attributed_run is not None and out_run_id is not None
            else None
        )

        if finding_row is None:
            fb_repo = out_repo or (
                str(attributed_run["repo"])
                if attributed_run is not None and attributed_run["repo"] is not None
                else None
            )
            fb_branch = out_branch or (
                str(attributed_run["branch"])
                if attributed_run is not None and attributed_run["branch"] is not None
                else None
            )
            if fb_repo is not None and fb_branch is not None and fb_branch != "":
                matched = latest_by_fk_repo_branch.get((fk, fb_repo.lower(), fb_branch))
                if matched is not None:
                    attributed_run = matched
                    finding_row = matched

        if attributed_run is None or finding_row is None:
            continue
        if finding_row["anchor"] is None or int(finding_row["anchor_verified"]) != 1:
            continue
        if finding_row["path"] is None:
            continue

        if attributed_run["mc_state"] in _TERMINAL_MERGE_STATES:
            continue

        run_repo = str(attributed_run["repo"]) if attributed_run["repo"] is not None else None
        if filter_repo is not None and (
            run_repo is None or run_repo.lower() != filter_repo.lower()
        ):
            continue

        rid = str(attributed_run["run_id"])
        run_info[rid] = attributed_run
        if (rid, fk) not in seen_run_fk:
            seen_run_fk.add((rid, fk))
            run_findings.setdefault(rid, []).append(
                (fk, str(finding_row["path"]), str(finding_row["anchor"]))
            )

    ordered_run_ids = sorted(
        run_info.keys(),
        key=lambda rid: (
            str(run_info[rid]["mc_checked_at"] or ""),
            str(run_info[rid]["started_at"]),
            rid,
        ),
    )[:MAX_MERGE_CHECK_RUNS]
    return ordered_run_ids, run_info, run_findings


def _view_and_dispatch_pr(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    pr_num: int,
    valid_repo: str,
    branch: str | None,
    prev_attempts: int,
    started_at_dt: datetime,
    findings_list: list[tuple[str, str, str]],
    pr_view_cache: dict[tuple[str, int], dict[str, Any] | None],
    file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]],
    now_iso: str,
    counts: dict[str, int],
) -> None:
    """Fetch PR state via cached gh pr view and apply the matching merge_checks transition."""
    view_key = (valid_repo.lower(), pr_num)
    if view_key not in pr_view_cache:
        try:
            view_proc = _run_gh_command(
                [
                    "pr",
                    "view",
                    str(pr_num),
                    f"-R={valid_repo}",
                    "--json",
                    "state,mergedAt,mergeCommit",
                ]
            )
            if view_proc.returncode != 0:
                pr_view_cache[view_key] = None
            else:
                parsed_view = json.loads(view_proc.stdout)
                pr_view_cache[view_key] = parsed_view if isinstance(parsed_view, dict) else None
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            pr_view_cache[view_key] = None

    pr_info = pr_view_cache[view_key]
    if pr_info is None:
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=pr_num,
            checked_at=now_iso,
            counts=counts,
        )
        return

    pr_state = pr_info.get("state")
    if pr_state == "OPEN":
        with db.transaction(conn):
            live = conn.execute(
                "SELECT state FROM merge_checks WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if (live is None or live["state"] == "open") and _upsert_merge_check(
                conn,
                run_id=run_id,
                pr=pr_num,
                state="open",
                attempts=0,
                checked_at=now_iso,
            ):
                counts["open"] += 1
        return

    if pr_state == "CLOSED":
        with db.transaction(conn):
            live = conn.execute(
                "SELECT state, attempts FROM merge_checks WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if live is None or live["state"] == "open":
                cur_attempts = int(live["attempts"]) if live is not None else prev_attempts
                if _upsert_merge_check(
                    conn,
                    run_id=run_id,
                    pr=pr_num,
                    state="closed",
                    attempts=cur_attempts,
                    checked_at=now_iso,
                ):
                    counts["closed"] += 1
        return

    if pr_state != "MERGED":
        _record_merge_error(
            conn,
            run_id=run_id,
            pr=pr_num,
            checked_at=now_iso,
            counts=counts,
        )
        return

    _process_merged_pr(
        conn,
        run_id=run_id,
        pr_num=pr_num,
        valid_repo=valid_repo,
        branch=branch,
        prev_attempts=prev_attempts,
        started_at_dt=started_at_dt,
        pr_info=pr_info,
        findings_list=findings_list,
        file_fetch_cache=file_fetch_cache,
        now_iso=now_iso,
        counts=counts,
    )


def merge_check(
    *,
    repo: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Upgrade weak fix outcomes to strong accepted once merged PRs remove the anchor."""
    filter_repo: str | None = None
    if repo is not None:
        try:
            filter_repo = validate_repo(repo)
        except ValueError as exc:
            raise RecordInputError(str(exc)) from exc

    now = _now_utc(now_fn)
    now_iso = _format_iso_utc(now)

    conn = db.connect()
    try:
        ordered_run_ids, run_info, run_findings = _collect_merge_check_candidates(
            conn, filter_repo=filter_repo
        )

        default_branch_cache: dict[str, str | None] = {}
        pr_view_cache: dict[tuple[str, int], dict[str, Any] | None] = {}
        file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]] = {}

        counts = {
            "runs_checked": 0,
            "upgraded": 0,
            "merged": 0,
            "closed": 0,
            "open": 0,
            "unresolvable": 0,
            "errors": 0,
        }

        for rid in ordered_run_ids:
            counts["runs_checked"] += 1
            rrow = run_info[rid]
            prev_attempts = int(rrow["mc_attempts"]) if rrow["mc_attempts"] is not None else 0
            raw_repo = str(rrow["repo"]) if rrow["repo"] is not None else None
            pr_num: int | None = int(rrow["pr"]) if rrow["pr"] is not None else None
            branch = str(rrow["branch"]) if rrow["branch"] is not None else None
            started_at_str = str(rrow["started_at"])

            try:
                started_at_dt = _parse_iso_dt(started_at_str)
            except ValueError:
                _mark_unresolvable(
                    conn,
                    run_id=rid,
                    pr=pr_num,
                    attempts=prev_attempts,
                    checked_at=now_iso,
                    counts=counts,
                )
                continue

            if raw_repo is None:
                _mark_unresolvable(
                    conn,
                    run_id=rid,
                    pr=pr_num,
                    attempts=prev_attempts,
                    checked_at=now_iso,
                    counts=counts,
                )
                continue

            try:
                valid_repo = validate_repo(raw_repo)
            except ValueError:
                _mark_unresolvable(
                    conn,
                    run_id=rid,
                    pr=pr_num,
                    attempts=prev_attempts,
                    checked_at=now_iso,
                    counts=counts,
                )
                continue

            if pr_num is None:
                pr_num, handled = _resolve_run_pr(
                    conn,
                    run_id=rid,
                    valid_repo=valid_repo,
                    branch=branch,
                    prev_attempts=prev_attempts,
                    started_at_dt=started_at_dt,
                    now=now,
                    now_iso=now_iso,
                    default_branch_cache=default_branch_cache,
                    counts=counts,
                )
                if handled:
                    continue

            if pr_num is None or pr_num <= 0:
                _mark_unresolvable(
                    conn,
                    run_id=rid,
                    pr=pr_num,
                    attempts=prev_attempts,
                    checked_at=now_iso,
                    counts=counts,
                )
                continue

            _view_and_dispatch_pr(
                conn,
                run_id=rid,
                pr_num=pr_num,
                valid_repo=valid_repo,
                branch=branch,
                prev_attempts=prev_attempts,
                started_at_dt=started_at_dt,
                findings_list=run_findings[rid],
                pr_view_cache=pr_view_cache,
                file_fetch_cache=file_fetch_cache,
                now_iso=now_iso,
                counts=counts,
            )

        return counts
    finally:
        conn.close()


def finalize_run(
    *,
    run_id: str,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Finalize a run and safely remove its scratch directory if under scratch_root."""
    now_iso = _format_iso_utc(_now_utc(now_fn))
    conn = db.connect()
    try:
        with db.transaction(conn):
            row = conn.execute(
                "SELECT run_id, status, finalized_at, scratch_dir FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RecordInputError(f"Unknown run_id: {run_id}")

            scratch_raw = row["scratch_dir"]
            if row["status"] != "finalized":
                cur = conn.execute(
                    """
                    UPDATE runs
                    SET status = 'finalized', finalized_at = ?
                    WHERE run_id = ? AND status != 'finalized'
                    """,
                    (now_iso, run_id),
                )
                if cur.rowcount > 0:
                    finalized_at = now_iso
                else:
                    refetched = conn.execute(
                        "SELECT finalized_at FROM runs WHERE run_id = ?",
                        (run_id,),
                    ).fetchone()
                    finalized_at = (
                        str(refetched["finalized_at"] or now_iso)
                        if refetched is not None
                        else now_iso
                    )
            else:
                finalized_at = str(row["finalized_at"] or now_iso)

        if scratch_raw is not None:
            verify_private_path(get_store_dir(), is_dir=True)
            verify_private_path(get_scratch_root(), is_dir=True)
            try:
                verified_scratch = verify_scratch_dir(str(scratch_raw))
            except FileNotFoundError:
                pass
            except ValueError as exc:
                raise StoreInsecure(f"Refusing unsafe scratch_dir cleanup: {exc}") from exc
            else:
                shutil.rmtree(verified_scratch, ignore_errors=True)

        return {"run_id": run_id, "status": "finalized", "finalized_at": finalized_at}
    finally:
        conn.close()


def get_stats(
    *,
    rule_id: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Return rule counters and operational warnings."""
    now = _now_utc(now_fn)
    today = now.date()
    open_cutoff = now - timedelta(hours=24)
    citation_cutoff = now - timedelta(days=30)

    conn = db.connect()
    try:
        if rule_id is not None:
            rules_list = [db.counters(conn, rule_id)]
        else:
            rows = conn.execute(
                """
                SELECT rule_id, loaded, fired, verified, false_positive,
                       accepted, dismissed, last_fired
                FROM rule_counters
                ORDER BY rule_id ASC
                """
            ).fetchall()
            rules_list = [
                {
                    "rule_id": str(r["rule_id"]),
                    "loaded": int(r["loaded"]),
                    "fired": int(r["fired"]),
                    "verified": int(r["verified"]),
                    "false_positive": int(r["false_positive"]),
                    "accepted": int(r["accepted"]),
                    "dismissed": int(r["dismissed"]),
                    "last_fired": r["last_fired"],
                }
                for r in rows
            ]

        open_runs: list[dict[str, Any]] = []
        for r in conn.execute(
            """
            SELECT run_id, skill, repo, started_at
            FROM runs WHERE status = 'open'
            ORDER BY started_at ASC, run_id ASC
            """
        ):
            try:
                if _parse_iso_dt(str(r["started_at"])) <= open_cutoff:
                    open_runs.append(
                        {
                            "run_id": str(r["run_id"]),
                            "skill": str(r["skill"]),
                            "repo": r["repo"],
                            "started_at": str(r["started_at"]),
                        }
                    )
            except ValueError:
                continue

        invalid_citations_30d = 0
        for r in conn.execute(
            """
            SELECT r.started_at
            FROM findings f
            JOIN runs r ON r.run_id = f.run_id
            WHERE f.cited_rule IS NOT NULL AND f.rule_id IS NULL
            """
        ):
            try:
                if _parse_iso_dt(str(r["started_at"])) >= citation_cutoff:
                    invalid_citations_30d += 1
            except ValueError:
                continue

        never_fired: list[dict[str, Any]] = []
        overdue_review: list[dict[str, Any]] = []
        try:
            loaded_rules = load_rules(fetch=False)
        except (RulesUnavailable, StoreInsecure, OSError):
            loaded_rules = None

        if loaded_rules is not None:
            if rule_id is None:
                counters_by_id: dict[str, dict[str, Any]] = {
                    entry["rule_id"]: entry for entry in rules_list
                }
            elif loaded_rules.active:
                counters_by_id = {
                    str(r["rule_id"]): {"loaded": int(r["loaded"]), "fired": int(r["fired"])}
                    for r in conn.execute("SELECT rule_id, loaded, fired FROM rule_counters")
                }
            else:
                counters_by_id = {}
            for rule in sorted(loaded_rules.active, key=lambda r: r.id):
                c = counters_by_id.get(rule.id)
                if c is not None and int(c["loaded"]) >= 10 and int(c["fired"]) == 0:
                    never_fired.append({"rule_id": rule.id, "loaded": int(c["loaded"])})
                try:
                    if date.fromisoformat(rule.review_by) <= today:
                        overdue_review.append({"rule_id": rule.id, "review_by": rule.review_by})
                except ValueError:
                    continue

        return {
            "rules": rules_list,
            "warnings": {
                "open_runs": open_runs,
                "never_fired": never_fired,
                "overdue_review": overdue_review,
                "invalid_citations_30d": invalid_citations_30d,
            },
        }
    finally:
        conn.close()


def _format_stats_table(data: dict[str, Any]) -> str:
    rules = data["rules"]
    lines: list[str] = []
    if not rules:
        lines.append("(no rule counters)")
    else:
        headers = (
            "RULE",
            "LOADED",
            "FIRED",
            "VERIFIED",
            "FP",
            "ACCEPTED",
            "DISMISSED",
            "LAST_FIRED",
        )
        rows = [
            (
                str(r["rule_id"]),
                str(r["loaded"]),
                str(r["fired"]),
                str(r["verified"]),
                str(r["false_positive"]),
                str(r["accepted"]),
                str(r["dismissed"]),
                str(r["last_fired"] or "-"),
            )
            for r in rules
        ]
        widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
        fmt = "  ".join(f"{{:<{w}}}" if i in (0, 7) else f"{{:>{w}}}" for i, w in enumerate(widths))
        lines.append(fmt.format(*headers))
        for row in rows:
            lines.append(fmt.format(*row))

    warnings = data["warnings"]
    if warnings["open_runs"]:
        lines.append(
            "WARN open_runs (>24h): " + ", ".join(item["run_id"] for item in warnings["open_runs"])
        )
    if warnings["never_fired"]:
        lines.append(
            "WARN never_fired (>=10 loaded): "
            + ", ".join(f"{item['rule_id']}({item['loaded']})" for item in warnings["never_fired"])
        )
    if warnings["overdue_review"]:
        lines.append(
            "WARN overdue_review: "
            + ", ".join(
                f"{item['rule_id']}({item['review_by']})" for item in warnings["overdue_review"]
            )
        )
    if warnings["invalid_citations_30d"] > 0:
        lines.append(f"WARN invalid_citations_30d: {warnings['invalid_citations_30d']}")
    return "\n".join(lines)


def _cmd_record(args: argparse.Namespace) -> int:
    try:
        res = record_findings(run_id=args.run_id, findings_file=args.findings_file)
    except RecordInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res))
    return 0


def _cmd_outcome(args: argparse.Namespace) -> int:
    single_flags = (
        args.finding_key,
        args.kind,
        args.strength,
        args.source,
        args.ref,
    )
    extra_single_flags = (
        args.run_id,
        args.repo,
        args.branch,
        args.dp,
    )
    try:
        if args.outcomes_file is not None:
            if (
                any(v is not None for v in single_flags)
                or any(v is not None for v in extra_single_flags)
                or args.carried_over
            ):
                raise RecordInputError(
                    "Cannot combine --outcomes-file with single-item outcome flags"
                )
            raw = _read_json_input(args.outcomes_file)
            if not isinstance(raw, list):
                raise RecordInputError("--outcomes-file must contain a JSON array")
            items = raw
        else:
            if any(v is None for v in single_flags):
                raise RecordInputError(
                    "Must pass --outcomes-file or all of "
                    "--finding-key, --kind, --strength, --source, --ref"
                )
            items = [
                {
                    "finding_key": args.finding_key,
                    "kind": args.kind,
                    "strength": args.strength,
                    "source": args.source,
                    "ref": args.ref,
                    "run_id": args.run_id,
                    "repo": args.repo,
                    "branch": args.branch,
                    "carried_over": bool(args.carried_over),
                    "dp": args.dp,
                }
            ]
        res = record_outcomes(items)
    except RecordInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res))
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    try:
        res = reconcile_run(run_id=args.run_id)
    except RecordInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res))
    return 0


def _cmd_merge_check(args: argparse.Namespace) -> int:
    try:
        res = merge_check(repo=args.repo)
    except RecordInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res))
    return 0


def _cmd_finalize(args: argparse.Namespace) -> int:
    try:
        res = finalize_run(run_id=args.run_id)
    except RecordInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res))
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    res = get_stats(rule_id=args.rule)
    if args.json:
        print(json.dumps(res))
    else:
        print(_format_stats_table(res))
    return 0


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register record, outcome, reconcile, merge-check, finalize, and stats subcommands."""
    rec_p = subparsers.add_parser("record", help="Record verified findings for a review run.")
    rec_p.add_argument("--run-id", required=True, help="Target review run ID.")
    rec_p.add_argument(
        "--findings-file",
        required=True,
        help="Path to JSON array of findings, or '-' for stdin.",
    )
    rec_p.set_defaults(func=_cmd_record)

    out_p = subparsers.add_parser("outcome", help="Record finding outcome(s) and suppressions.")
    out_p.add_argument("--outcomes-file", default=None, help="Path to JSON array of outcomes.")
    out_p.add_argument("--finding-key", default=None, help="Finding key.")
    out_p.add_argument("--kind", default=None, choices=sorted(VALID_OUTCOME_KINDS))
    out_p.add_argument("--strength", default=None, choices=sorted(VALID_OUTCOME_STRENGTHS))
    out_p.add_argument("--source", default=None, choices=sorted(VALID_OUTCOME_SOURCES))
    out_p.add_argument("--ref", default=None, help="Outcome reference.")
    out_p.add_argument("--run-id", default=None, help="Associated run ID.")
    out_p.add_argument("--repo", default=None, help="GitHub owner/repo slug.")
    out_p.add_argument("--branch", default=None, help="Branch name.")
    out_p.add_argument(
        "--carried-over",
        action="store_true",
        help="Force weak strength due to dev-guard carry-over.",
    )
    out_p.add_argument(
        "--dp",
        default=None,
        help="Decision persistence metadata (FILE,LINE,CAT,SKILL).",
    )
    out_p.set_defaults(func=_cmd_outcome)

    rconc_p = subparsers.add_parser(
        "reconcile", help="Infer weak fixed outcomes for earlier PR findings no longer present."
    )
    rconc_p.add_argument("--run-id", required=True, help="Current review run ID.")
    rconc_p.set_defaults(func=_cmd_reconcile)

    mc_p = subparsers.add_parser(
        "merge-check", help="Upgrade weak fix outcomes on merged PRs to strong accepted."
    )
    mc_p.add_argument("--repo", default=None, help="Optional owner/repo filter.")
    mc_p.set_defaults(func=_cmd_merge_check)

    fin_p = subparsers.add_parser(
        "finalize", help="Finalize a run and remove its scratch directory."
    )
    fin_p.add_argument("--run-id", required=True, help="Target review run ID.")
    fin_p.set_defaults(func=_cmd_finalize)

    st_p = subparsers.add_parser("stats", help="Show rule counters and operational warnings.")
    st_p.add_argument("--rule", default=None, help="Optional rule ID filter.")
    st_p.add_argument("--json", action="store_true", help="Output JSON.")
    st_p.set_defaults(func=_cmd_stats)
