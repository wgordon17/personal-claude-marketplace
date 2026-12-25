"""Read-only GitHub PR review thread and conversation comment ingest adapter via `gh`."""

from __future__ import annotations

import contextlib
import email.utils
import json
import math
import os
import re
import selectors
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from review_rules import db, record
from review_rules.ingest.common import (
    IngestStats,
    RepoResolver,
    ingest_event,
    update_edited_text,
    upsert_thread_state,
)
from review_rules.redact import PRE_SLICE_LIMIT, normalize_hash_whitespace, redact_event

__all__ = [
    "GitHubIngestStats",
    "clean_comment_body",
    "ingest_github",
    "validate_date_iso",
    "validate_graphql_var",
    "validate_repo_slug",
    "validate_slug_segment",
]

_SLUG_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ADDRESSED_BY_RE = re.compile(r"Confirmed as addressed by @([A-Za-z0-9_-]+)(?![A-Za-z0-9_-])")
_ADDRESSED_COMMIT_RE = re.compile(r"✅\s*Addressed in commit", re.IGNORECASE)
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_EXCESS_BLANKS_RE = re.compile(r"\n{3,}")

_CODERABBIT_LOGINS: frozenset[str] = frozenset({"coderabbitai", "coderabbitai[bot]"})
_MEMBER_ASSOCIATIONS: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_DROP_DETAILS_SUMMARIES: tuple[str, ...] = (
    "prompt for ai agents",
    "committable suggestion",
    "proposed fix",
    "analysis chain",
)
_WALKTHROUGH_MARKERS: tuple[str, ...] = (
    "walkthrough_start",
    "summarize by coderabbit.ai",
)
_DROP_FENCE_LANGS: frozenset[str] = frozenset({"suggestion", "diff"})

_MAX_VAR_LEN = 256
_MAX_PAGES = 200
_SEARCH_LIMIT = 1000
_SEARCH_ROLE_FLAGS: tuple[str, ...] = ("--author", "--commenter", "--reviewed-by")
_MAX_RATE_LIMIT_WAIT_SECONDS = 900.0
_MAX_GH_STDOUT_BYTES = 32 * 1024 * 1024
_MAX_GH_STDERR_BYTES = 1 * 1024 * 1024
_GH_TIMEOUT_SECONDS = 60.0

_INITIAL_PR_QUERY = """\
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      url
      headRefName
      state
      merged
      mergedAt
      mergeCommit { oid }
      author { __typename login }
      authorAssociation
      reviews(first: 100) {
        pageInfo { hasNextPage endCursor }
        nodes {
          author { __typename login }
          authorAssociation
        }
      }
      reviewThreads(first: 100) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          resolvedBy { __typename login }
          path
          line
          comments(first: 50) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id
              author { __typename login }
              authorAssociation
              body
              createdAt
              url
              diffHunk
            }
          }
        }
      }
      comments(first: 100) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          author { __typename login }
          authorAssociation
          body
          createdAt
          url
        }
      }
    }
  }
}"""

_REVIEWS_PAGE_QUERY = """\
query($owner: String!, $name: String!, $number: Int!, $cursor: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          author { __typename login }
          authorAssociation
        }
      }
    }
  }
}"""

_THREADS_PAGE_QUERY = """\
query($owner: String!, $name: String!, $number: Int!, $cursor: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          resolvedBy { __typename login }
          path
          line
          comments(first: 50) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id
              author { __typename login }
              authorAssociation
              body
              createdAt
              url
              diffHunk
            }
          }
        }
      }
    }
  }
}"""

_THREAD_COMMENTS_PAGE_QUERY = """\
query($threadId: ID!, $cursor: String!) {
  node(id: $threadId) {
    ... on PullRequestReviewThread {
      comments(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          author { __typename login }
          authorAssociation
          body
          createdAt
          url
          diffHunk
        }
      }
    }
  }
}"""

_PR_COMMENTS_PAGE_QUERY = """\
query($owner: String!, $name: String!, $number: Int!, $cursor: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          author { __typename login }
          authorAssociation
          body
          createdAt
          url
        }
      }
    }
  }
}"""


@dataclass
class GitHubIngestStats(IngestStats):
    """Counters and summary reporting for GitHub PR review thread ingest."""

    source: str = "github"
    prs_scanned: int = 0
    threads: int = 0
    comments_kept: int = 0
    comments_skipped: int = 0
    comments_dropped: int = 0
    rate_limit_waits: int = 0
    truncation_warnings: int = 0
    pr_errors: int = 0
    search_errors: int = 0
    all_repo_searches_failed: bool = False

    def format_summary(self) -> str:
        return (
            f"{self.source}, prs_scanned={self.prs_scanned}, threads={self.threads}, "
            f"comments_kept={self.comments_kept}, comments_skipped={self.comments_skipped}, "
            f"comments_dropped={self.comments_dropped}, rate_limit_waits={self.rate_limit_waits}, "
            f"truncation_warnings={self.truncation_warnings}, pr_errors={self.pr_errors}, "
            f"search_errors={self.search_errors}"
        )


@dataclass(frozen=True)
class _GhResult:
    returncode: int | None
    stdout: str
    stderr: str
    error: str | None = None


@dataclass(frozen=True)
class _PrRef:
    url: str
    owner: str
    name: str
    number: int

    @property
    def repo_slug(self) -> str:
        return f"{self.owner}/{self.name}"


class _PrFetchError(Exception):
    """Raised when fetching a single PR fails so that PR is skipped cleanly."""


def validate_slug_segment(value: str, *, label: str = "segment") -> str:
    """Validate a GitHub org, owner, or repository name segment."""
    if not isinstance(value, str) or not value or len(value) > _MAX_VAR_LEN:
        raise ValueError(f"Invalid GitHub {label}: {value!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"Invalid GitHub {label} (control char): {value!r}")
    if value in {".", ".."} or value.startswith(("-", "@")):
        raise ValueError(f"Invalid GitHub {label}: {value!r}")
    if _SLUG_SEGMENT_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid GitHub {label}: {value!r}")
    return value


def validate_repo_slug(repo: str) -> tuple[str, str]:
    """Validate an OWNER/REPO slug and return (owner, name)."""
    if not isinstance(repo, str) or repo.count("/") != 1:
        raise ValueError(f"Invalid GitHub repo slug: {repo!r}")
    owner, name = repo.split("/", 1)
    validate_slug_segment(owner, label="repo owner")
    validate_slug_segment(name, label="repo name")
    return owner, name


def validate_graphql_var(value: str, *, label: str = "variable") -> str:
    """Validate a GraphQL string variable before passing `-f` to `gh api graphql`."""
    if not isinstance(value, str) or not value or len(value) > _MAX_VAR_LEN:
        raise ValueError(f"Invalid GraphQL {label}: {value!r}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"Invalid GraphQL {label} (control char): {value!r}")
    if value.startswith("@"):
        raise ValueError(f"Invalid GraphQL {label} (cannot start with '@'): {value!r}")
    return value


def validate_date_iso(value: str) -> str:
    """Validate a strict YYYY-MM-DD calendar date string."""
    if not isinstance(value, str) or _DATE_ISO_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid date {value!r}; expected YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def _validate_pr_number(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Invalid PR number: {value!r}")
    return value


def _now_utc(now_fn: Callable[[], datetime] | None) -> datetime:
    dt = now_fn() if now_fn is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _run_gh(
    args: Sequence[str],
    *,
    timeout: float = _GH_TIMEOUT_SECONDS,
    max_stdout_bytes: int = _MAX_GH_STDOUT_BYTES,
    max_stderr_bytes: int = _MAX_GH_STDERR_BYTES,
) -> _GhResult:
    """Run `gh` via argv list with timeout, GH_PROMPT_DISABLED=1, and bounded pipe reads."""
    env = os.environ.copy()
    env["GH_PROMPT_DISABLED"] = "1"
    cmd = ["gh", *args]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        return _GhResult(returncode=None, stdout="", stderr="", error=str(exc))

    assert proc.stdout is not None and proc.stderr is not None
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_total = 0
    err_total = 0
    error: str | None = None
    deadline = time.monotonic() + timeout

    sel = selectors.DefaultSelector()
    try:
        sel.register(out_fd, selectors.EVENT_READ, data="out")
        sel.register(err_fd, selectors.EVENT_READ, data="err")
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                error = f"gh timed out after {timeout:.0f}s"
                break
            events = sel.select(timeout=remaining)
            if not events:
                error = f"gh timed out after {timeout:.0f}s"
                break
            for key, _mask in events:
                fd = key.fd
                kind = key.data
                try:
                    chunk = os.read(fd, 65_536)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    error = str(exc)
                    break
                if not chunk:
                    sel.unregister(fd)
                    continue
                if kind == "out":
                    out_total += len(chunk)
                    if out_total > max_stdout_bytes:
                        error = f"gh stdout exceeded {max_stdout_bytes} bytes"
                        break
                    out_chunks.append(chunk)
                else:
                    err_total += len(chunk)
                    if err_total > max_stderr_bytes:
                        error = f"gh stderr exceeded {max_stderr_bytes} bytes"
                        break
                    err_chunks.append(chunk)
            if error is not None:
                break
    finally:
        sel.close()
        if error is not None:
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
                error = f"gh timed out waiting for exit after {timeout:.0f}s"
        with contextlib.suppress(OSError):
            proc.stdout.close()
        with contextlib.suppress(OSError):
            proc.stderr.close()

    if error is not None:
        return _GhResult(returncode=proc.returncode, stdout="", stderr="", error=error)
    stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace")
    return _GhResult(returncode=proc.returncode, stdout=stdout_text, stderr=stderr_text, error=None)


def _is_graphql_rate_limited(payload: Any, stderr: str) -> bool:
    if isinstance(payload, Mapping):
        msg = payload.get("message")
        if isinstance(msg, str) and "rate limit" in msg.lower():
            return True
        errors = payload.get("errors")
        if isinstance(errors, list):
            for err in errors:
                if not isinstance(err, Mapping):
                    continue
                if err.get("type") == "RATE_LIMITED":
                    return True
                msg = err.get("message")
                if isinstance(msg, str) and "rate limit" in msg.lower():
                    return True
    lower_err = stderr.lower()
    if "429" in lower_err or "api rate limit exceeded" in lower_err:
        return True
    if "secondary rate limit" in lower_err:
        return True
    return "403" in lower_err and "rate limit" in lower_err


def _clamp_wait(seconds: float) -> float:
    return min(max(0.0, seconds), _MAX_RATE_LIMIT_WAIT_SECONDS)


def _compute_header_wait(
    headers: Mapping[str, str],
    now_fn: Callable[[], datetime] | None,
) -> float | None:
    now_ts = _now_utc(now_fn).timestamp()
    retry_after = headers.get("retry-after")
    if isinstance(retry_after, str) and retry_after.strip():
        raw = retry_after.strip()
        try:
            val = float(raw)
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return _clamp_wait(dt.timestamp() - now_ts)
            except (TypeError, ValueError, OverflowError):
                pass
        else:
            if math.isfinite(val):
                return _clamp_wait(val)

    reset_hdr = headers.get("x-ratelimit-reset")
    if isinstance(reset_hdr, str) and reset_hdr.strip():
        try:
            reset_val = float(reset_hdr.strip())
        except ValueError:
            return None
        return _clamp_wait(reset_val - now_ts) if math.isfinite(reset_val) else None
    return None


def _fetch_rate_limit_wait(
    now_fn: Callable[[], datetime] | None,
    *,
    resource: str = "graphql",
) -> float:
    res = _run_gh(["api", "rate_limit", "-q", f".resources.{resource}.reset"], timeout=15.0)
    if res.error is not None or res.returncode != 0:
        return 0.0
    raw = res.stdout.strip()
    if not raw:
        return 0.0
    try:
        reset_epoch = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(reset_epoch):
        return 0.0
    return _clamp_wait(reset_epoch - _now_utc(now_fn).timestamp())


def _wait_for_rate_limit(
    *,
    stats: GitHubIngestStats,
    now_fn: Callable[[], datetime] | None,
    sleep_fn: Callable[[float], None],
    headers: Mapping[str, str] | None = None,
    resource: str = "graphql",
) -> None:
    wait_secs: float | None = None
    if headers is not None:
        wait_secs = _compute_header_wait(headers, now_fn)
    if wait_secs is None:
        wait_secs = _fetch_rate_limit_wait(now_fn, resource=resource)
    sleep_fn(wait_secs)
    stats.rate_limit_waits += 1


def _strip_html_comments(text: str) -> str:
    """Strip HTML comments in linear O(n) time, truncating unclosed '<!--' to EOF."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(out)


@dataclass
class _DetailsFrame:
    start_abs: int
    in_summary: bool = False
    summary_done: bool = False
    summary_parts: list[str] = field(default_factory=list)
    drop: bool = False


class _DetailsStripper(HTMLParser):
    """Depth-tracking HTMLParser locating <details> subtrees with targeted <summary> text."""

    CDATA_CONTENT_ELEMENTS = ()  # pyright: ignore[reportGeneralTypeIssues]
    RCDATA_CONTENT_ELEMENTS = ()  # pyright: ignore[reportGeneralTypeIssues]

    def set_cdata_mode(self, *_args: Any, **_kwargs: Any) -> None:
        return

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self._text = text
        self._line_starts: list[int] = [0]
        pos = text.find("\n")
        while pos != -1:
            self._line_starts.append(pos + 1)
            pos = text.find("\n", pos + 1)
        self._stack: list[_DetailsFrame] = []
        self.drop_ranges: list[tuple[int, int]] = []

    def _abs_pos(self) -> int:
        lineno, offset = self.getpos()
        if 1 <= lineno <= len(self._line_starts):
            return min(self._line_starts[lineno - 1] + offset, len(self._text))
        return len(self._text)

    @staticmethod
    def _matches_drop_summary(parts: Sequence[str]) -> bool:
        lower = " ".join("".join(parts).split()).lower()
        return any(marker in lower for marker in _DROP_DETAILS_SUMMARIES)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        if tag == "details":
            self._stack.append(_DetailsFrame(start_abs=self._abs_pos()))
        elif tag == "summary" and self._stack:
            top = self._stack[-1]
            if not top.summary_done:
                top.in_summary = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "summary" and self._stack:
            top = self._stack[-1]
            if top.in_summary:
                top.in_summary = False
                top.summary_done = True
                if self._matches_drop_summary(top.summary_parts):
                    top.drop = True
        elif tag == "details" and self._stack:
            frame = self._stack.pop()
            should_drop = frame.drop or (
                not frame.summary_done and self._matches_drop_summary(frame.summary_parts)
            )
            if should_drop and not any(ancestor.drop for ancestor in self._stack):
                close_start = self._abs_pos()
                close_gt = self._text.find(">", close_start)
                close_end = len(self._text) if close_gt == -1 else close_gt + 1
                self.drop_ranges.append((frame.start_abs, close_end))

    def handle_data(self, data: str) -> None:
        if self._stack and self._stack[-1].in_summary:
            self._stack[-1].summary_parts.append(data)

    def finish(self) -> list[tuple[int, int]]:
        self.close()
        for frame in self._stack:
            if frame.drop or self._matches_drop_summary(frame.summary_parts):
                self.drop_ranges.append((frame.start_abs, len(self._text)))
                break
        if not self.drop_ranges:
            return []
        self.drop_ranges.sort()
        merged: list[tuple[int, int]] = [self.drop_ranges[0]]
        for start, end in self.drop_ranges[1:]:
            prev_start, prev_end = merged[-1]
            if start <= prev_end:
                merged[-1] = (prev_start, max(prev_end, end))
            else:
                merged.append((start, end))
        return merged


def _strip_targeted_details(text: str) -> str:
    stripper = _DetailsStripper(text)
    stripper.feed(text)
    ranges = stripper.finish()
    if not ranges:
        return text
    out: list[str] = []
    pos = 0
    for start, end in ranges:
        if start > pos:
            out.append(text[pos:start])
        pos = max(pos, end)
    if pos < len(text):
        out.append(text[pos:])
    return "".join(out)


def _strip_dropped_fences(text: str) -> str:
    """Remove fenced `suggestion` and `diff` blocks using linear CommonMark fence tracking."""
    out: list[str] = []
    open_fence: tuple[str, int, bool] | None = None
    for line in text.split("\n"):
        if open_fence is None:
            match = _FENCE_OPEN_RE.match(line)
            if match is not None:
                fence, info = match.group(1), match.group(2)
                if not (fence[0] == "`" and "`" in info):
                    lang = info.strip().split(maxsplit=1)[0].lower() if info.strip() else ""
                    dropping = lang in _DROP_FENCE_LANGS
                    open_fence = (fence[0], len(fence), dropping)
                    if not dropping:
                        out.append(line)
                    continue
            out.append(line)
            continue

        fence_char, fence_len, dropping = open_fence
        stripped = line.lstrip(" ")
        leading_spaces = len(line) - len(stripped)
        is_closing = False
        if leading_spaces <= 3:
            run_end = 0
            while run_end < len(stripped) and stripped[run_end] == fence_char:
                run_end += 1
            if run_end >= fence_len and stripped[run_end:].strip(" \t") == "":
                is_closing = True

        if not dropping:
            out.append(line)
        if is_closing:
            open_fence = None
    return "\n".join(out)


def _is_walkthrough_comment(raw_body: str) -> bool:
    lower = raw_body.lower()
    return any(marker in lower for marker in _WALKTHROUGH_MARKERS)


def clean_comment_body(raw_body: str) -> str:
    """Cap raw body at PRE_SLICE_LIMIT and strip HTML comments, targeted <details>, and diffs."""
    if not raw_body:
        return ""
    capped = raw_body[:PRE_SLICE_LIMIT].replace("\r\n", "\n").replace("\r", "\n")
    no_comments = _strip_html_comments(capped)
    no_details = _strip_targeted_details(no_comments)
    no_fences = _strip_dropped_fences(no_details)
    return _EXCESS_BLANKS_RE.sub("\n\n", no_fences).strip()


def _classify_author(
    author: Mapping[str, Any] | None,
    author_association: str | None,
    me_lower: str,
) -> str:
    if not isinstance(author, Mapping):
        return "unknown"
    login = author.get("login")
    typename = author.get("__typename")
    login_lower = login.lower() if isinstance(login, str) else ""
    if login_lower in _CODERABBIT_LOGINS:
        return "coderabbit"
    if typename == "Bot" or login_lower.endswith("[bot]"):
        return "bot"
    if typename == "User" and login_lower and login_lower == me_lower:
        return "owner"
    if (
        typename == "User"
        and isinstance(author_association, str)
        and author_association in _MEMBER_ASSOCIATIONS
    ):
        return "member"
    return "unknown"


def _add_verified_member(
    members: set[str],
    author: Any,
    author_association: Any,
) -> None:
    if not isinstance(author, Mapping):
        return
    if author.get("__typename") != "User":
        return
    if not isinstance(author_association, str) or author_association not in _MEMBER_ASSOCIATIONS:
        return
    login = author.get("login")
    if isinstance(login, str) and login:
        members.add(login.lower())


def _collect_verified_members(
    *,
    me_lower: str,
    pr: Mapping[str, Any],
    reviews: Sequence[Mapping[str, Any]],
    threads: Sequence[Mapping[str, Any]],
    thread_comments_by_id: Mapping[str, Sequence[Mapping[str, Any]]],
    pr_comments: Sequence[Mapping[str, Any]],
) -> frozenset[str]:
    members: set[str] = set()
    if me_lower:
        members.add(me_lower)
    _add_verified_member(members, pr.get("author"), pr.get("authorAssociation"))
    for rev in reviews:
        _add_verified_member(members, rev.get("author"), rev.get("authorAssociation"))
    for thread in threads:
        tid = thread.get("id")
        if isinstance(tid, str):
            for cmt in thread_comments_by_id.get(tid, ()):
                _add_verified_member(members, cmt.get("author"), cmt.get("authorAssociation"))
    for cmt in pr_comments:
        _add_verified_member(members, cmt.get("author"), cmt.get("authorAssociation"))
    return frozenset(members)


def _classify_resolved_by(
    is_resolved: bool,
    resolved_by: Any,
    verified_members: frozenset[str],
) -> str:
    if not is_resolved or not isinstance(resolved_by, Mapping):
        return "unknown"
    login = resolved_by.get("login")
    typename = resolved_by.get("__typename")
    login_lower = login.lower() if isinstance(login, str) else ""
    if typename == "Bot" or login_lower.endswith("[bot]"):
        return "bot"
    if typename == "User" and login_lower and login_lower in verified_members:
        return "human"
    return "unknown"


def _scan_thread_addressed_markers(
    comments: Sequence[Mapping[str, Any]],
    me_lower: str,
    verified_members: frozenset[str],
) -> tuple[bool, str | None]:
    """Inspect raw coderabbit comments outside blockquotes, fences, and HTML comments."""
    addressed_marker = False
    addressed_by_class: str | None = None

    for cmt in comments:
        author = cmt.get("author")
        assoc = cmt.get("authorAssociation")
        if (
            _classify_author(author if isinstance(author, Mapping) else None, assoc, me_lower)
            != "coderabbit"
        ):
            continue
        raw_body = cmt.get("body")
        if not isinstance(raw_body, str) or not raw_body:
            continue
        capped = raw_body[:PRE_SLICE_LIMIT].replace("\r\n", "\n").replace("\r", "\n")
        visible = _strip_html_comments(capped)

        open_fence: tuple[str, int] | None = None
        for line in visible.split("\n"):
            if open_fence is None:
                match = _FENCE_OPEN_RE.match(line)
                if match is not None:
                    fence, info = match.group(1), match.group(2)
                    if not (fence[0] == "`" and "`" in info):
                        open_fence = (fence[0], len(fence))
                        continue
            else:
                fence_char, fence_len = open_fence
                stripped = line.lstrip(" ")
                if len(line) - len(stripped) <= 3:
                    run_end = 0
                    while run_end < len(stripped) and stripped[run_end] == fence_char:
                        run_end += 1
                    if run_end >= fence_len and stripped[run_end:].strip(" \t") == "":
                        open_fence = None
                continue

            if line.lstrip().startswith(">"):
                continue

            for m in _ADDRESSED_BY_RE.finditer(line):
                if m.group(1).lower() in verified_members:
                    addressed_marker = True
                    addressed_by_class = "human"
            if _ADDRESSED_COMMIT_RE.search(line):
                addressed_marker = True
                if addressed_by_class != "human":
                    addressed_by_class = "bot"

    return addressed_marker, addressed_by_class


def _extract_diff_hunk_anchor(diff_hunk: Any) -> str | None:
    if not isinstance(diff_hunk, str) or not diff_hunk:
        return None
    # GitHub ends diffHunk at the commented line. A deleted line has no merged-file anchor.
    lines = [line for line in diff_hunk.splitlines() if not line.startswith("\\")]
    allowed = ("+", " ")
    # A comment on a blank added line anchors to the added line directly above the blank run.
    while lines and lines[-1].startswith("+") and not lines[-1][1:].strip():
        lines.pop()
        allowed = ("+",)
    if not lines or not lines[-1].startswith(allowed) or not lines[-1][1:].strip():
        return None
    red = redact_event(lines[-1][1:])
    if red.action == "drop":
        return None
    norm = normalize_hash_whitespace(red.text)
    return norm if norm else None


def _get_authenticated_login() -> str | None:
    res = _run_gh(["api", "user", "-q", ".login"], timeout=15.0)
    if res.error is not None or res.returncode != 0:
        print(
            f"[github] failed to get authenticated login: {res.error or res.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    login = res.stdout.strip()
    if not login or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in login):
        print("[github] invalid authenticated login returned by gh", file=sys.stderr)
        return None
    return login


def _search_prs_for_target(
    *,
    scope_flag: str,
    scope_value: str,
    since_date: str | None,
    stats: GitHubIngestStats,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[_PrRef], bool]:
    """Run 3 gh search prs queries (--author, --commenter, --reviewed-by) for an org or repo."""
    found: list[_PrRef] = []
    had_error = False

    for role_flag in _SEARCH_ROLE_FLAGS:
        cmd = [
            "search",
            "prs",
            scope_flag,
            scope_value,
            role_flag,
            "@me",
            "--json",
            "url,repository,number,updatedAt",
            "-L",
            str(_SEARCH_LIMIT),
        ]
        if since_date is not None:
            cmd.extend(["--updated", f">={since_date}"])

        res = _run_gh(cmd)
        if res.error is None and res.returncode != 0 and _is_graphql_rate_limited(None, res.stderr):
            _wait_for_rate_limit(
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                resource="search",
            )
            res = _run_gh(cmd)

        if res.error is not None or res.returncode != 0:
            print(
                f"[github] search failed ({scope_flag} {scope_value} {role_flag}): "
                f"{res.error or res.stderr.strip()}",
                file=sys.stderr,
            )
            stats.search_errors += 1
            had_error = True
            continue

        try:
            items = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            print(
                f"[github] malformed JSON from gh search ({scope_flag} {scope_value} {role_flag}): "
                f"{exc}",
                file=sys.stderr,
            )
            stats.search_errors += 1
            had_error = True
            continue

        if not isinstance(items, list):
            print(
                f"[github] unexpected non-list JSON from gh search "
                f"({scope_flag} {scope_value} {role_flag})",
                file=sys.stderr,
            )
            stats.search_errors += 1
            had_error = True
            continue

        if len(items) >= _SEARCH_LIMIT:
            stats.truncation_warnings += 1
            had_error = True
            print(
                f"[github] warning: gh search ({scope_flag} {scope_value} {role_flag}) "
                f"returned {len(items)} results (possible truncation at limit {_SEARCH_LIMIT})",
                file=sys.stderr,
            )

        found_before = len(found)
        rejected = False
        for item in items:
            if not isinstance(item, Mapping):
                continue
            url = item.get("url")
            number = item.get("number")
            repo_obj = item.get("repository")
            if not isinstance(url, str) or not url.strip():
                continue
            try:
                pr_num = _validate_pr_number(number)
            except ValueError:
                print(
                    f"[github] skipping search item with invalid PR number: {number!r}",
                    file=sys.stderr,
                )
                had_error = rejected = True
                continue
            repo_slug: str | None = None
            if isinstance(repo_obj, Mapping):
                nwo = repo_obj.get("nameWithOwner")
                if isinstance(nwo, str) and nwo:
                    repo_slug = nwo
            elif isinstance(repo_obj, str) and repo_obj:
                repo_slug = repo_obj
            if repo_slug is None:
                continue
            try:
                owner, name = validate_repo_slug(repo_slug)
            except ValueError:
                print(
                    f"[github] skipping search item with invalid repo slug: {repo_slug!r}",
                    file=sys.stderr,
                )
                had_error = rejected = True
                continue
            found.append(_PrRef(url=url.strip(), owner=owner, name=name, number=pr_num))
        if rejected and len(found) == found_before:
            stats.search_errors += 1

    return found, had_error


def _run_graphql(
    query: str,
    *,
    string_vars: Mapping[str, str],
    int_vars: Mapping[str, int] | None = None,
    stats: GitHubIngestStats,
    now_fn: Callable[[], datetime] | None,
    sleep_fn: Callable[[float], None],
) -> dict[str, Any]:
    """Execute a validated GraphQL query with a single rate-limit wait-and-retry."""
    args: list[str] = ["api", "graphql", "-f", f"query={query}"]
    for key, val in string_vars.items():
        validated = validate_graphql_var(val, label=key)
        args.extend(["-f", f"{key}={validated}"])
    for key, ival in (int_vars or {}).items():
        validated_int = _validate_pr_number(ival)
        args.extend(["-F", f"{key}={validated_int}"])

    for attempt in range(2):
        res = _run_gh(args)
        payload: Any = None
        if res.stdout.strip():
            with contextlib.suppress(json.JSONDecodeError):
                payload = json.loads(res.stdout)

        if res.error is not None:
            raise _PrFetchError(res.error)

        if _is_graphql_rate_limited(payload, res.stderr):
            if attempt == 0:
                _wait_for_rate_limit(stats=stats, now_fn=now_fn, sleep_fn=sleep_fn)
                continue
            raise _PrFetchError("rate limited after retry")

        if res.returncode != 0:
            raise _PrFetchError(res.stderr.strip() or f"gh api graphql exited {res.returncode}")

        if not isinstance(payload, dict):
            raise _PrFetchError("malformed JSON from gh api graphql")

        errors = payload.get("errors")
        if errors:
            raise _PrFetchError(f"GraphQL errors: {errors!r}")

        data = payload.get("data")
        if not isinstance(data, dict):
            raise _PrFetchError("GraphQL response missing data object")
        return data

    raise _PrFetchError("GraphQL retry exhausted")


def _extract_page_info(conn_obj: Any) -> tuple[bool, str | None, list[dict[str, Any]]]:
    if not isinstance(conn_obj, Mapping):
        return False, None, []
    raw_nodes = conn_obj.get("nodes")
    nodes: list[dict[str, Any]] = (
        [n for n in raw_nodes if isinstance(n, dict)] if isinstance(raw_nodes, list) else []
    )
    page_info = conn_obj.get("pageInfo")
    has_next = False
    end_cursor: str | None = None
    if isinstance(page_info, Mapping):
        has_next = bool(page_info.get("hasNextPage") is True)
        raw_cursor = page_info.get("endCursor")
        if isinstance(raw_cursor, str):
            end_cursor = raw_cursor
    return has_next, end_cursor, nodes


def _paginate_connection(
    *,
    initial_conn: Any,
    fetch_page: Callable[[str], Any],
    label: str,
) -> list[dict[str, Any]]:
    has_next, cursor, items = _extract_page_info(initial_conn)
    seen_cursors: set[str] = set()
    pages = 1
    while has_next:
        if pages >= _MAX_PAGES:
            raise _PrFetchError(f"{label} exceeded max pagination pages ({_MAX_PAGES})")
        if cursor is None:
            raise _PrFetchError(f"{label} missing endCursor with hasNextPage=true")
        try:
            valid_cursor = validate_graphql_var(cursor, label=f"{label}.endCursor")
        except ValueError as exc:
            raise _PrFetchError(str(exc)) from exc
        if valid_cursor in seen_cursors:
            raise _PrFetchError(f"{label} cursor cycle detected")
        seen_cursors.add(valid_cursor)
        next_conn = fetch_page(valid_cursor)
        has_next, cursor, page_nodes = _extract_page_info(next_conn)
        items.extend(page_nodes)
        pages += 1
    return items


def _fetch_pr_bundle(
    pr_ref: _PrRef,
    *,
    stats: GitHubIngestStats,
    now_fn: Callable[[], datetime] | None,
    sleep_fn: Callable[[float], None],
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    list[dict[str, Any]],
]:
    base_str_vars = {"owner": pr_ref.owner, "name": pr_ref.name}
    base_int_vars = {"number": pr_ref.number}

    data = _run_graphql(
        _INITIAL_PR_QUERY,
        string_vars=base_str_vars,
        int_vars=base_int_vars,
        stats=stats,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
    )
    repo_data = data.get("repository")
    pr = repo_data.get("pullRequest") if isinstance(repo_data, Mapping) else None
    if not isinstance(pr, dict):
        raise _PrFetchError("GraphQL response missing repository.pullRequest")

    def _make_pr_connection_fetcher(query: str, field: str) -> Callable[[str], Any]:
        def _fetch_page(cursor: str) -> Any:
            page_data = _run_graphql(
                query,
                string_vars={**base_str_vars, "cursor": cursor},
                int_vars=base_int_vars,
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            r = page_data.get("repository")
            p = r.get("pullRequest") if isinstance(r, Mapping) else None
            return p.get(field) if isinstance(p, Mapping) else None

        return _fetch_page

    reviews = _paginate_connection(
        initial_conn=pr.get("reviews"),
        fetch_page=_make_pr_connection_fetcher(_REVIEWS_PAGE_QUERY, "reviews"),
        label="reviews",
    )
    threads = _paginate_connection(
        initial_conn=pr.get("reviewThreads"),
        fetch_page=_make_pr_connection_fetcher(_THREADS_PAGE_QUERY, "reviewThreads"),
        label="reviewThreads",
    )
    thread_comments_by_id: dict[str, list[dict[str, Any]]] = {}
    for thread in threads:
        raw_tid = thread.get("id")
        if not isinstance(raw_tid, str) or not raw_tid:
            continue
        try:
            valid_tid = validate_graphql_var(raw_tid, label="threadId")
        except ValueError as exc:
            raise _PrFetchError(str(exc)) from exc

        def _fetch_thread_comments_page(cursor: str, tid: str = valid_tid) -> Any:
            page_data = _run_graphql(
                _THREAD_COMMENTS_PAGE_QUERY,
                string_vars={"threadId": tid, "cursor": cursor},
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            node = page_data.get("node")
            return node.get("comments") if isinstance(node, Mapping) else None

        thread_comments_by_id[raw_tid] = _paginate_connection(
            initial_conn=thread.get("comments"),
            fetch_page=_fetch_thread_comments_page,
            label=f"thread({valid_tid}).comments",
        )

    pr_comments = _paginate_connection(
        initial_conn=pr.get("comments"),
        fetch_page=_make_pr_connection_fetcher(_PR_COMMENTS_PAGE_QUERY, "comments"),
        label="comments",
    )
    return pr, reviews, threads, thread_comments_by_id, pr_comments


def _record_ingest_outcome(stats: GitHubIngestStats, outcome: str) -> None:
    if outcome == "kept":
        stats.comments_kept += 1
    elif outcome == "dropped":
        stats.comments_dropped += 1
    else:
        stats.comments_skipped += 1


def _resolve_anchor_gone_at_merge(
    *,
    repo_slug: str,
    merged: bool,
    merge_commit: str | None,
    path: str | None,
    anchor: str | None,
    file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]],
    on_rate_limit: Callable[[dict[str, str]], bool],
) -> tuple[bool | None, bool]:
    if not (merged and merge_commit and path and anchor):
        return None, False
    cache_key = (repo_slug.lower(), merge_commit, path)
    if cache_key not in file_fetch_cache:
        try:
            file_fetch_cache[cache_key] = record.fetch_file_at_ref(
                repo_slug,
                path,
                merge_commit,
                on_rate_limit=on_rate_limit,
            )
        except ValueError:
            file_fetch_cache[cache_key] = ("error", None)
    status, content = file_fetch_cache[cache_key]
    if status == "not_found":
        return True, False
    if status == "ok" and content is not None:
        return not record.anchor_in_file(anchor, content), False
    return None, True


@dataclass(frozen=True)
class _PreparedThread:
    comments: list[dict[str, Any]]
    thread_state_json: str
    anchor_fetch_err: bool


def _lookup_persisted_anchor_state(
    conn: sqlite3.Connection,
    comments: Sequence[Mapping[str, Any]],
    *,
    merge_commit: str,
    path: str,
    anchor: str,
) -> bool | None:
    """Reuse an already-verified boolean anchor_gone_at_merge for an immutable merge commit."""
    comment_ids = list(
        dict.fromkeys(
            cid for cmt in comments if isinstance((cid := cmt.get("id")), str) and bool(cid)
        )
    )
    if not comment_ids:
        return None
    for start in range(0, len(comment_ids), 500):
        chunk = comment_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT thread_state FROM events WHERE source = 'github' "
            f"AND native_id IN ({placeholders})",
            tuple(chunk),
        ).fetchall()
        for row in rows:
            if not isinstance(row["thread_state"], str):
                continue
            try:
                existing = json.loads(row["thread_state"])
            except json.JSONDecodeError:
                continue
            if (
                isinstance(existing, dict)
                and existing.get("merged") is True
                and existing.get("mergeCommit") == merge_commit
                and existing.get("path") == path
                and existing.get("anchor") == anchor
                and isinstance(existing.get("anchor_gone_at_merge"), bool)
            ):
                return existing["anchor_gone_at_merge"]
    return None


def _preserve_existing_anchor_state(
    conn: sqlite3.Connection,
    source: str,
    native_id: str,
    new_thread_state_json: str,
) -> str:
    row = conn.execute(
        "SELECT thread_state FROM events WHERE source = ? AND native_id = ?",
        (source, native_id),
    ).fetchone()
    if row is None or not isinstance(row["thread_state"], str):
        return new_thread_state_json
    try:
        existing = json.loads(row["thread_state"])
    except json.JSONDecodeError:
        return new_thread_state_json
    updated = json.loads(new_thread_state_json)
    if (
        isinstance(existing, dict)
        and isinstance(existing.get("anchor_gone_at_merge"), bool)
        and all(existing.get(k) == updated.get(k) for k in ("mergeCommit", "path", "anchor"))
    ):
        updated["anchor_gone_at_merge"] = existing["anchor_gone_at_merge"]
        return json.dumps(updated, separators=(",", ":"))
    return new_thread_state_json


def _prepare_thread_states(
    conn: sqlite3.Connection,
    *,
    pr_ref: _PrRef,
    threads: Sequence[Mapping[str, Any]],
    thread_comments_by_id: Mapping[str, list[dict[str, Any]]],
    merged: bool,
    merge_commit: str | None,
    me_lower: str,
    verified_members: frozenset[str],
    stats: GitHubIngestStats,
    file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]],
    on_rate_limit: Callable[[dict[str, str]], bool],
) -> tuple[list[_PreparedThread], bool]:
    prepared_threads: list[_PreparedThread] = []
    had_anchor_error = False
    for thread in threads:
        stats.threads += 1
        tid = thread.get("id")
        comments = thread_comments_by_id.get(tid, []) if isinstance(tid, str) else []
        is_resolved = bool(thread.get("isResolved") is True)
        is_outdated = bool(thread.get("isOutdated") is True)
        resolved_by = thread.get("resolvedBy")
        resolved_by_login = (
            resolved_by["login"]
            if isinstance(resolved_by, Mapping) and isinstance(resolved_by.get("login"), str)
            else None
        )
        resolved_by_class = _classify_resolved_by(is_resolved, resolved_by, verified_members)
        addressed_marker, addressed_by_class = _scan_thread_addressed_markers(
            comments, me_lower, verified_members
        )
        raw_path = thread.get("path")
        path = raw_path if isinstance(raw_path, str) and raw_path else None
        raw_line = thread.get("line")
        line_val = (
            raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
        )
        first_diff_hunk = comments[0].get("diffHunk") if comments else None
        anchor = _extract_diff_hunk_anchor(first_diff_hunk)
        persisted = (
            _lookup_persisted_anchor_state(
                conn,
                comments,
                merge_commit=merge_commit,
                path=path,
                anchor=anchor,
            )
            if (merged and merge_commit and path and anchor)
            else None
        )
        if persisted is not None:
            anchor_gone_at_merge: bool | None = persisted
            anchor_fetch_err = False
        else:
            anchor_gone_at_merge, anchor_fetch_err = _resolve_anchor_gone_at_merge(
                repo_slug=pr_ref.repo_slug,
                merged=merged,
                merge_commit=merge_commit,
                path=path,
                anchor=anchor,
                file_fetch_cache=file_fetch_cache,
                on_rate_limit=on_rate_limit,
            )
        if anchor_fetch_err:
            had_anchor_error = True
        thread_state_obj = {
            "isResolved": is_resolved,
            "isOutdated": is_outdated,
            "resolvedBy": resolved_by_login,
            "resolved_by_class": resolved_by_class,
            "addressed_marker": addressed_marker,
            "addressed_by_class": addressed_by_class,
            "path": path,
            "line": line_val,
            "anchor": anchor,
            "merged": merged,
            "mergeCommit": merge_commit,
            "anchor_gone_at_merge": anchor_gone_at_merge,
        }
        prepared_threads.append(
            _PreparedThread(
                comments=comments,
                thread_state_json=json.dumps(thread_state_obj, separators=(",", ":")),
                anchor_fetch_err=anchor_fetch_err,
            )
        )
    return prepared_threads, had_anchor_error


def _ingest_github_comment(
    conn: sqlite3.Connection,
    cmt: Mapping[str, Any],
    *,
    comment_id: str,
    cleaned: str,
    pr_ref: _PrRef,
    pr_url: str | None,
    head_ref_name: str | None,
    me_lower: str,
    thread_state: str | None,
    stats: GitHubIngestStats,
) -> None:
    author = cmt.get("author")
    author_map = author if isinstance(author, Mapping) else None
    author_login = (
        author_map["login"]
        if author_map is not None and isinstance(author_map.get("login"), str)
        else None
    )
    author_assoc = (
        cmt.get("authorAssociation") if isinstance(cmt.get("authorAssociation"), str) else None
    )
    author_class = _classify_author(author_map, author_assoc, me_lower)
    created_at = cmt.get("createdAt") if isinstance(cmt.get("createdAt"), str) else None
    outcome = ingest_event(
        conn,
        {
            "source": "github",
            "native_id": comment_id,
            "session_id": pr_url,
            "ts": created_at,
            "repo": pr_ref.repo_slug,
            "branch": head_ref_name,
            "pr_url": pr_url,
            "author": author_login,
            "author_class": author_class,
            "kind": "review_comment",
            "text": cleaned,
            "thread_state": thread_state,
        },
        stats=stats,
    )
    _record_ingest_outcome(stats, outcome)


def _process_pr(
    conn: sqlite3.Connection,
    pr_ref: _PrRef,
    *,
    me_lower: str,
    stats: GitHubIngestStats,
    now_fn: Callable[[], datetime] | None,
    sleep_fn: Callable[[float], None],
) -> bool:
    file_fetch_cache: dict[tuple[str, str, str], tuple[str, str | None]] = {}
    pr, reviews, threads, thread_comments_by_id, pr_comments = _fetch_pr_bundle(
        pr_ref,
        stats=stats,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
    )
    stats.prs_scanned += 1

    pr_url = pr.get("url") if isinstance(pr.get("url"), str) and pr.get("url") else pr_ref.url
    head_ref_name = pr.get("headRefName") if isinstance(pr.get("headRefName"), str) else None
    merged = bool(pr.get("merged") is True)
    raw_mc = pr.get("mergeCommit")
    merge_commit: str | None = (
        raw_mc["oid"]
        if isinstance(raw_mc, Mapping) and isinstance(raw_mc.get("oid"), str) and raw_mc["oid"]
        else None
    )

    verified_members = _collect_verified_members(
        me_lower=me_lower,
        pr=pr,
        reviews=reviews,
        threads=threads,
        thread_comments_by_id=thread_comments_by_id,
        pr_comments=pr_comments,
    )

    def _on_rest_rate_limit(headers: dict[str, str]) -> bool:
        _wait_for_rate_limit(
            stats=stats,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
            headers=headers,
            resource="core",
        )
        return True

    # Perform all network anchor checks before opening the SQLite write transaction.
    prepared_threads, had_anchor_error = _prepare_thread_states(
        conn,
        pr_ref=pr_ref,
        threads=threads,
        thread_comments_by_id=thread_comments_by_id,
        merged=merged,
        merge_commit=merge_commit,
        me_lower=me_lower,
        verified_members=verified_members,
        stats=stats,
        file_fetch_cache=file_fetch_cache,
        on_rate_limit=_on_rest_rate_limit,
    )

    with db.transaction(conn):
        for prepared in prepared_threads:
            for cmt in prepared.comments:
                comment_id = cmt.get("id")
                if not isinstance(comment_id, str) or not comment_id:
                    stats.comments_skipped += 1
                    continue
                effective_state = (
                    _preserve_existing_anchor_state(
                        conn, "github", comment_id, prepared.thread_state_json
                    )
                    if prepared.anchor_fetch_err
                    else prepared.thread_state_json
                )
                exists = upsert_thread_state(conn, "github", comment_id, effective_state)
                raw_body = cmt.get("body")
                if not isinstance(raw_body, str):
                    stats.comments_skipped += 1
                    continue
                cleaned = clean_comment_body(raw_body)
                if exists:
                    outcome = update_edited_text(conn, "github", comment_id, cleaned, stats=stats)
                    _record_ingest_outcome(stats, outcome)
                    continue
                if not cleaned:
                    stats.comments_skipped += 1
                    continue
                _ingest_github_comment(
                    conn,
                    cmt,
                    comment_id=comment_id,
                    cleaned=cleaned,
                    pr_ref=pr_ref,
                    pr_url=pr_url,
                    head_ref_name=head_ref_name,
                    me_lower=me_lower,
                    thread_state=prepared.thread_state_json,
                    stats=stats,
                )

        for cmt in pr_comments:
            comment_id = cmt.get("id")
            if not isinstance(comment_id, str) or not comment_id:
                stats.comments_skipped += 1
                continue
            raw_body = cmt.get("body")
            if not isinstance(raw_body, str):
                stats.comments_skipped += 1
                continue
            author = cmt.get("author")
            author_map = author if isinstance(author, Mapping) else None
            author_assoc = (
                cmt.get("authorAssociation")
                if isinstance(cmt.get("authorAssociation"), str)
                else None
            )
            author_class = _classify_author(author_map, author_assoc, me_lower)
            capped = raw_body[:PRE_SLICE_LIMIT]
            is_walkthrough = author_class in {"coderabbit", "bot"} and _is_walkthrough_comment(
                capped
            )
            cleaned = "" if is_walkthrough else clean_comment_body(capped)
            outcome = update_edited_text(conn, "github", comment_id, cleaned, stats=stats)
            if outcome != "duplicate":
                _record_ingest_outcome(stats, outcome)
                continue
            if not cleaned:
                stats.comments_skipped += 1
                continue
            _ingest_github_comment(
                conn,
                cmt,
                comment_id=comment_id,
                cleaned=cleaned,
                pr_ref=pr_ref,
                pr_url=pr_url,
                head_ref_name=head_ref_name,
                me_lower=me_lower,
                thread_state=None,
                stats=stats,
            )
    return had_anchor_error


def _read_org_watermark(conn: sqlite3.Connection, org: str) -> str | None:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?",
        (f"github_watermark:{org}",),
    ).fetchone()
    if row is None or not isinstance(row["value"], str):
        return None
    try:
        return validate_date_iso(row["value"])
    except ValueError:
        print(
            f"[github] warning: ignoring malformed watermark for {org}: {row['value']!r}",
            file=sys.stderr,
        )
        return None


def ingest_github(
    conn: sqlite3.Connection,
    *,
    config: dict[str, Any],
    roots: Sequence[Path] = (),
    since: str | None = None,
    resolver: RepoResolver | None = None,
    orgs: Sequence[str] = (),
    repos: Sequence[str] = (),
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> GitHubIngestStats:
    """Ingest GitHub PR review threads and conversation comments into the events table."""
    _ = roots, resolver
    stats = GitHubIngestStats()
    sleep = sleep_fn if sleep_fn is not None else time.sleep

    validated_since: str | None = None
    if since is not None:
        validated_since = validate_date_iso(since)

    validated_repos: list[str] = []
    validated_orgs: list[str] = []
    if repos:
        for raw_repo in repos:
            owner, name = validate_repo_slug(raw_repo)
            validated_repos.append(f"{owner}/{name}")
        validated_repos = list(dict.fromkeys(validated_repos))
    else:
        raw_orgs = list(orgs) if orgs else list(config.get("github_orgs") or [])
        for raw_org in raw_orgs:
            validated_orgs.append(validate_slug_segment(raw_org, label="org"))
        validated_orgs = list(dict.fromkeys(validated_orgs))

    if not validated_repos and not validated_orgs:
        return stats

    me = _get_authenticated_login()
    if me is None:
        stats.pr_errors += 1
        stats.all_repo_searches_failed = bool(validated_repos)
        return stats
    me_lower = me.lower()

    run_started_date = (_now_utc(now_fn) - timedelta(days=1)).strftime("%Y-%m-%d")
    prs_by_url: dict[str, _PrRef] = {}
    pr_orgs: dict[str, set[str]] = {}
    org_can_advance: dict[str, bool] = {}
    org_had_error: dict[str, bool] = {}
    org_existing_wm: dict[str, str | None] = {}

    if validated_repos:
        for repo_slug in validated_repos:
            found, _ = _search_prs_for_target(
                scope_flag="--repo",
                scope_value=repo_slug,
                since_date=validated_since,
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep,
            )
            for pr_ref in found:
                prs_by_url.setdefault(pr_ref.url, pr_ref)
        stats.all_repo_searches_failed = stats.search_errors == len(validated_repos) * len(
            _SEARCH_ROLE_FLAGS
        )
    else:
        for org in validated_orgs:
            if validated_since is not None:
                org_since = validated_since
                org_can_advance[org] = False
            else:
                org_since = _read_org_watermark(conn, org)
                org_existing_wm[org] = org_since
                org_can_advance[org] = True
            found, had_err = _search_prs_for_target(
                scope_flag="--owner",
                scope_value=org,
                since_date=org_since,
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep,
            )
            org_had_error[org] = org_had_error.get(org, False) or had_err
            for pr_ref in found:
                prs_by_url.setdefault(pr_ref.url, pr_ref)
                pr_orgs.setdefault(pr_ref.url, set()).add(org)

    for pr_url, pr_ref in prs_by_url.items():
        try:
            had_anchor_err = _process_pr(
                conn,
                pr_ref,
                me_lower=me_lower,
                stats=stats,
                now_fn=now_fn,
                sleep_fn=sleep,
            )
            if had_anchor_err:
                for org in pr_orgs.get(pr_url, ()):
                    org_had_error[org] = True
        except _PrFetchError as exc:
            stats.pr_errors += 1
            for org in pr_orgs.get(pr_url, ()):
                org_had_error[org] = True
            print(f"[github] skipping PR {pr_url}: {exc}", file=sys.stderr)

    to_advance = [
        org
        for org in validated_orgs
        if org_can_advance.get(org, False) and not org_had_error.get(org, False)
    ]
    if to_advance:
        with db.transaction(conn):
            for org in to_advance:
                prev_wm = org_existing_wm.get(org)
                new_wm = max(prev_wm, run_started_date) if prev_wm is not None else run_started_date
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (f"github_watermark:{org}", new_wm),
                )

    return stats
