from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from feature_delivery import clock, gates, model, profile, store, textsafe

PR_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number
      state
      isDraft
      headRefOid
      mergedAt
      closedAt
      author { login __typename }
      commits(last: 1) {
        nodes {
          commit {
            statusCheckRollup {
              contexts(last: 100) {
                nodes {
                  __typename
                  ... on CheckRun { name status conclusion startedAt }
                  ... on StatusContext { context state createdAt }
                }
              }
            }
          }
        }
      }
      reviews(last: 50) {
        nodes {
          databaseId
          state
          submittedAt
          author { login __typename }
          commit { oid }
        }
      }
      comments(last: 50) {
        nodes {
          databaseId
          createdAt
          author { login __typename }
          bodyText
        }
      }
      reviewThreads(first: 100) {
        nodes {
          isResolved
          firstComment: comments(first: 1) {
            nodes {
              databaseId
              author { login __typename }
            }
          }
          lastComment: comments(last: 1) {
            nodes {
              databaseId
              createdAt
              author { login __typename }
            }
          }
        }
      }
    }
  }
}"""

REVIEW_REQUESTS_QUERY = """query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    nodes {
      ... on PullRequest {
        number
        repository { nameWithOwner }
      }
    }
  }
}"""

BOT_THREADS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviews(last: 20) {
        nodes {
          state
          submittedAt
          bodyText
          author { login __typename }
        }
      }
      reviewThreads(first: 100) {
        nodes {
          isResolved
          path
          line
          firstComment: comments(first: 1) {
            nodes {
              databaseId
              bodyText
              author { login __typename }
            }
          }
        }
      }
    }
  }
}"""

PR_HANDLER_EVENTS = frozenset(
    {
        "head-moved",
        "ci-red",
        "ci-green",
        "bot-changes",
        "bot-commented",
        "bot-approved",
        "bot-paused",
    }
)

T3_STATUSES = frozenset(
    {
        "idle",
        "preparing",
        "queued",
        "starting",
        "running",
        "waiting",
        "completed",
        "interrupted",
        "failed",
        "cancelled",
        "rolled_back",
    }
)
_FAILED_T3_STATUSES = frozenset({"failed", "cancelled", "interrupted", "rolled_back"})
_STALL_MINUTES = 10
_QUESTION_MINUTES = 15

_REST_ENDPOINT_RE = re.compile(
    r"^repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/"
    r"(pulls/[1-9][0-9]*|pulls/comments/[1-9][0-9]*|issues/comments/[1-9][0-9]*|"
    r"pulls/[1-9][0-9]*/reviews/[1-9][0-9]*|commits/[0-9a-fA-F]{7,40}/check-runs)$"
)
_GQL_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GQL_QUERY_START_RE = re.compile(r"^\s*query\b")
_GQL_MUTATION_WORD_RE = re.compile(r"\b(?:mutation|subscription)\b")
_SLACK_CHANNEL_RE = re.compile(r"^[A-Z0-9]+$")
_SLACK_TS_RE = re.compile(r"^[0-9]+\.[0-9]+$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_ISO_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_FAIL_CONCLUSIONS = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)


class NotAReadCommand(Exception):
    pass


class ToolMissing(Exception):
    pass


class ReadFailed(Exception):
    pass


class RateLimitError(Exception):
    pass


def _is_gh_read(argv: list[str]) -> bool:
    if len(argv) >= 2 and argv[0] == "api" and argv[1] == "graphql":
        rest = argv[2:]
        if len(rest) % 2 != 0:
            return False
        query_count = 0
        for idx in range(0, len(rest), 2):
            flag = rest[idx]
            kv = rest[idx + 1]
            if flag not in ("-f", "-F") or "=" not in kv:
                return False
            key, val = kv.split("=", 1)
            if not _GQL_VAR_RE.fullmatch(key):
                return False
            if flag == "-F":
                if key == "query" or not val.isdigit():
                    return False
            else:
                if key == "query":
                    query_count += 1
                    if not _GQL_QUERY_START_RE.match(val):
                        return False
                    if _GQL_MUTATION_WORD_RE.search(val):
                        return False
        return query_count == 1

    if len(argv) == 2 and argv[0] == "api":
        m = _REST_ENDPOINT_RE.fullmatch(argv[1])
        if not m:
            return False
        return textsafe.is_valid_repo(f"{m.group(1)}/{m.group(2)}")

    return False


def _is_jira_read(argv: list[str]) -> bool:
    if len(argv) >= 2 and argv[0] == "issue" and argv[1] == "view":
        rest = argv[2:]
        key_seen: str | None = None
        raw_seen = False
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok == "--raw":
                raw_seen = True
                idx += 1
            elif tok == "-p":
                if idx + 1 >= len(rest) or not rest[idx + 1] or rest[idx + 1].startswith("-"):
                    return False
                idx += 2
            elif not tok.startswith("-") and key_seen is None and model.is_valid_key(tok):
                key_seen = tok
                idx += 1
            else:
                return False
        return key_seen is not None and raw_seen

    if len(argv) >= 2 and argv[0] == "issue" and argv[1] == "list":
        rest = argv[2:]
        value_flags = {"-p", "-q", "--columns", "--paginate"}
        bool_flags = {"--plain", "--no-headers", "--raw"}
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok in bool_flags:
                idx += 1
            elif tok in value_flags:
                if idx + 1 >= len(rest):
                    return False
                idx += 2
            else:
                return False
        return True

    return False


def _match_slack_template(tool: str, argv: list[str], template: Any, kind: str) -> bool:
    if (
        not isinstance(template, list)
        or not template
        or not all(isinstance(t, str) for t in template)
    ):
        return False
    if tool != template[0]:
        return False
    if len(argv) != len(template) - 1:
        return False
    for tmpl, actual in zip(template[1:], argv, strict=True):
        if kind == "search" and "{since}" in tmpl:
            pattern = (
                "^"
                + re.escape(tmpl).replace(
                    re.escape("{since}"),
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
                )
                + "$"
            )
            if not re.fullmatch(pattern, actual):
                return False
        elif kind == "read" and ("{channel}" in tmpl or "{ts}" in tmpl):
            pattern = (
                "^"
                + (
                    re.escape(tmpl)
                    .replace(re.escape("{channel}"), r"[A-Z0-9]+")
                    .replace(re.escape("{ts}"), r"[0-9]+\.[0-9]+")
                )
                + "$"
            )
            if not re.fullmatch(pattern, actual):
                return False
        else:
            if actual != tmpl:
                return False
    return True


def is_read_command(tool: str, argv: list[str], profile: dict[str, Any] | None = None) -> bool:
    if not isinstance(tool, str) or not tool:
        return False
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return False
    for arg in argv:
        if "\x00" in arg or arg == "--debug" or arg.startswith("--debug="):
            return False

    if tool == "gh":
        return _is_gh_read(argv)
    if tool == "jira":
        return _is_jira_read(argv)
    if profile is not None:
        slack_cfg = profile.get("slack") or {}
        if _match_slack_template(tool, argv, slack_cfg.get("search_command"), "search"):
            return True
        if _match_slack_template(tool, argv, slack_cfg.get("read_command"), "read"):
            return True
    return False


def _run_read(argv: list[str], timeout: int = 60, profile: dict[str, Any] | None = None) -> str:
    if not argv:
        raise NotAReadCommand("empty command")
    tool = argv[0]
    if not is_read_command(tool, argv[1:], profile=profile):
        raise NotAReadCommand(f"refused non-read command: {tool}")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ToolMissing(f"{tool} not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReadFailed(f"{tool} timed out after {timeout}s") from exc

    stderr_clean = textsafe.strip_tokens(proc.stderr.strip())
    lower_err = stderr_clean.lower()
    if "rate limit" in lower_err or "http 403" in lower_err:
        raise RateLimitError(stderr_clean or f"{tool} rate limited")
    if proc.returncode != 0:
        raise ReadFailed(stderr_clean or f"{tool} exited {proc.returncode}")
    return proc.stdout


def read_pr(repo: str, number: int) -> dict[str, Any]:
    if not textsafe.is_valid_repo(repo):
        raise model.Invalid(f"invalid repository: {repo!r}")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise model.Invalid(f"invalid PR number: {number!r}")
    owner, name = repo.split("/", 1)
    out = _run_read(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={PR_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
    )
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise ReadFailed(f"invalid JSON from gh for {repo}#{number}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReadFailed(f"unexpected response from gh for {repo}#{number}")
    pr = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pr, dict):
        raise ReadFailed(f"pullRequest missing in response for {repo}#{number}")
    return pr


def _derive_ci(pr: dict[str, Any], ignore_checks: list[str]) -> str:
    commits = (pr.get("commits") or {}).get("nodes") or []
    if not commits:
        return "none"
    last_commit = commits[-1]
    if not isinstance(last_commit, dict):
        return "none"
    rollup = (last_commit.get("commit") or {}).get("statusCheckRollup")
    if not isinstance(rollup, dict):
        return "none"
    contexts = (rollup.get("contexts") or {}).get("nodes") or []
    if not isinstance(contexts, list) or not contexts:
        return "none"

    latest_by_name: dict[str, tuple[str, int, dict[str, Any]]] = {}
    for idx, ctx in enumerate(contexts):
        if not isinstance(ctx, dict):
            continue
        name = ctx.get("name") or ctx.get("context") or ""
        if not isinstance(name, str) or not name:
            continue
        if any(ign in name for ign in ignore_checks if ign):
            continue
        ts = ctx.get("startedAt") or ctx.get("createdAt") or ""
        ts_str = ts if isinstance(ts, str) else ""
        prev = latest_by_name.get(name)
        if prev is None or (ts_str, idx) > (prev[0], prev[1]):
            latest_by_name[name] = (ts_str, idx, ctx)

    has_red = False
    has_running = False
    has_green = False
    for _, _, ctx in latest_by_name.values():
        if "status" in ctx or "conclusion" in ctx:
            status = (ctx.get("status") or "").upper()
            conclusion = (ctx.get("conclusion") or "").upper()
            if status and status != "COMPLETED":
                has_running = True
            elif conclusion in _FAIL_CONCLUSIONS:
                has_red = True
            elif conclusion == "SUCCESS":
                has_green = True
        else:
            state = (ctx.get("state") or "").upper()
            if state in ("FAILURE", "ERROR"):
                has_red = True
            elif state in ("PENDING", "EXPECTED"):
                has_running = True
            elif state == "SUCCESS":
                has_green = True

    if has_red:
        return "red"
    if has_running:
        return "running"
    if has_green:
        return "green"
    return "none"


def _author_login(author: Any) -> str:
    if not isinstance(author, dict):
        return ""
    login = author.get("login")
    return login if isinstance(login, str) else ""


def _is_person(author: Any, op_login: str, bot_login: str) -> bool:
    if not isinstance(author, dict) or author.get("__typename") != "User":
        return False
    login = _author_login(author)
    if not login:
        return False
    return not textsafe.same_login(login, op_login) and not textsafe.same_login(login, bot_login)


def _is_bot(author: Any, bot_login: str) -> bool:
    if not bot_login or not isinstance(author, dict):
        return False
    login = _author_login(author)
    return bool(login) and textsafe.same_login(login, bot_login)


def _is_operator(author: Any, op_login: str) -> bool:
    if not op_login or not isinstance(author, dict):
        return False
    login = _author_login(author)
    return bool(login) and textsafe.same_login(login, op_login)


def _is_operator_reply(body: Any, bot_login: str) -> bool:
    if not isinstance(body, str):
        return True
    stripped = body.lstrip()
    if stripped.startswith("/"):
        return True
    return bool(bot_login and stripped.lower().startswith(f"@{bot_login.lower()}"))


def derive(pr: dict[str, Any], prof: dict[str, Any]) -> dict[str, Any]:
    raw_state = pr.get("state")
    if raw_state == "MERGED":
        pr_state = "merged"
    elif raw_state == "CLOSED":
        pr_state = "closed"
    elif pr.get("isDraft"):
        pr_state = "draft"
    else:
        pr_state = "ready"

    head = pr.get("headRefOid") or ""
    if not isinstance(head, str):
        head = ""

    ignore_checks = (prof.get("ci") or {}).get("ignore_checks") or []
    ci = _derive_ci(pr, ignore_checks)

    op_login = (prof.get("operator") or {}).get("github_login") or ""
    bot_cfg = prof.get("review_bot") or {}
    bot_login = bot_cfg.get("login") or ""
    paused_marker = bot_cfg.get("paused_marker") or ""

    reviews = (pr.get("reviews") or {}).get("nodes") or []
    comments = (pr.get("comments") or {}).get("nodes") or []
    threads = (pr.get("reviewThreads") or {}).get("nodes") or []

    # Bot review state
    bot_reviews: list[tuple[str, int, dict[str, Any]]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        submitted_at = rev.get("submittedAt")
        if not submitted_at or not isinstance(submitted_at, str):
            continue
        if _is_bot(rev.get("author"), bot_login):
            bot_reviews.append((submitted_at, idx, rev))

    bot_state = "none"
    bot_head = ""
    newest_bot_review_at = ""
    if bot_reviews:
        newest_bot_review_at, _, newest_rev = max(bot_reviews, key=lambda x: (x[0], x[1]))
        rstate = newest_rev.get("state") or ""
        if rstate == "APPROVED":
            bot_state = "approved"
        elif rstate == "CHANGES_REQUESTED":
            bot_state = "changes"
        else:
            bot_state = "commented"
        commit_obj = newest_rev.get("commit")
        if isinstance(commit_obj, dict) and isinstance(commit_obj.get("oid"), str):
            bot_head = commit_obj["oid"]

    if paused_marker and bot_login:
        bot_comments: list[tuple[str, int, dict[str, Any]]] = []
        for idx, com in enumerate(comments):
            if not isinstance(com, dict):
                continue
            if _is_bot(com.get("author"), bot_login):
                cat = com.get("createdAt")
                bot_comments.append((cat if isinstance(cat, str) else "", idx, com))
        if bot_comments:
            newest_cat, _, newest_bcom = max(bot_comments, key=lambda x: (x[0], x[1]))
            body_text = newest_bcom.get("bodyText") or ""
            if (
                isinstance(body_text, str)
                and paused_marker in body_text
                and (not newest_bot_review_at or newest_cat > newest_bot_review_at)
            ):
                bot_state = "paused"

    bot_open_threads = 0
    human_open_threads = 0
    for thread in threads:
        if not isinstance(thread, dict) or thread.get("isResolved"):
            continue
        first_nodes = (thread.get("firstComment") or {}).get("nodes") or []
        if (
            first_nodes
            and isinstance(first_nodes[0], dict)
            and _is_bot(first_nodes[0].get("author"), bot_login)
        ):
            bot_open_threads += 1
        last_nodes = (thread.get("lastComment") or {}).get("nodes") or []
        if (
            last_nodes
            and isinstance(last_nodes[0], dict)
            and _is_person(last_nodes[0].get("author"), op_login, bot_login)
        ):
            human_open_threads += 1

    # Unanswered person conversation comments
    newest_op_reply_at = ""
    for com in comments:
        if not isinstance(com, dict):
            continue
        if _is_operator(com.get("author"), op_login) and not _is_operator_reply(
            com.get("bodyText"), bot_login
        ):
            cat = com.get("createdAt")
            if isinstance(cat, str) and cat > newest_op_reply_at:
                newest_op_reply_at = cat

    human_open_comments = 0
    for com in comments:
        if not isinstance(com, dict):
            continue
        if _is_person(com.get("author"), op_login, bot_login):
            cat = com.get("createdAt")
            cat_str = cat if isinstance(cat, str) else ""
            if not newest_op_reply_at or cat_str > newest_op_reply_at:
                human_open_comments += 1

    # Persons whose newest submitted review is CHANGES_REQUESTED
    latest_person_review: dict[str, tuple[str, int, str]] = {}
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        submitted_at = rev.get("submittedAt")
        if not submitted_at or not isinstance(submitted_at, str):
            continue
        author = rev.get("author")
        if _is_person(author, op_login, bot_login):
            login_key = _author_login(author).lower()
            rstate = rev.get("state") or ""
            prev = latest_person_review.get(login_key)
            if prev is None or (submitted_at, idx) > (prev[0], prev[1]):
                latest_person_review[login_key] = (
                    submitted_at,
                    idx,
                    rstate if isinstance(rstate, str) else "",
                )

    human_changes_requested = sum(
        1 for _, _, st in latest_person_review.values() if st == "CHANGES_REQUESTED"
    )

    return {
        "pr_state": pr_state,
        "head": head,
        "ci": ci,
        "bot": bot_state,
        "bot_head": bot_head,
        "bot_open_threads": bot_open_threads,
        "human_open": human_open_threads + human_open_comments + human_changes_requested,
        "restack_needed": False,
    }


def read_review_requests(prof: dict[str, Any]) -> list[tuple[str, int]]:
    repos = [r for r in (prof.get("repos") or {}) if textsafe.is_valid_repo(r)]
    op_login = (prof.get("operator") or {}).get("github_login") or ""
    if not repos or not op_login:
        return []
    repo_terms = " ".join(f"repo:{r}" for r in repos)
    q = f"is:pr is:open review-requested:{op_login} {repo_terms}"
    out = _run_read(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={REVIEW_REQUESTS_QUERY}",
            "-f",
            f"q={q}",
        ]
    )
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise ReadFailed(f"invalid JSON from gh review requests: {exc}") from exc
    nodes = ((data.get("data") or {}).get("search") or {}).get("nodes") or []
    allowed = set(repos)
    results: list[tuple[str, int]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        repo_name = ((node.get("repository") or {}).get("nameWithOwner")) or ""
        num = node.get("number")
        if (
            isinstance(repo_name, str)
            and repo_name in allowed
            and isinstance(num, int)
            and not isinstance(num, bool)
            and num > 0
        ):
            results.append((repo_name, num))
    return results


def _extract_adf_text(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    ntype = node.get("type")
    if ntype == "text":
        text = node.get("text")
        return text if isinstance(text, str) else ""
    if ntype == "hardBreak":
        return "\n"
    if ntype == "inlineCard":
        url = (node.get("attrs") or {}).get("url")
        return url if isinstance(url, str) else ""
    content = node.get("content")
    if not isinstance(content, list):
        return ""
    parts = [_extract_adf_text(child) for child in content]
    joined = "".join(parts)
    if ntype in ("paragraph", "heading", "listItem", "blockquote", "codeBlock"):
        return joined + "\n"
    return joined


def read_issue(key: str) -> dict[str, str]:
    if not model.is_valid_key(key):
        raise model.Invalid(f"invalid Jira key: {key!r}")
    out = _run_read(["jira", "issue", "view", key, "--raw"])
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise ReadFailed(f"invalid JSON from jira for {key}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReadFailed(f"unexpected response from jira for {key}")
    fields = data.get("fields") or {}
    if not isinstance(fields, dict):
        fields = {}
    issue_type = (fields.get("issuetype") or {}).get("name") or ""
    title = fields.get("summary") or ""
    status = (fields.get("status") or {}).get("name") or ""
    assignee = (fields.get("assignee") or {}).get("displayName") or ""
    raw_desc = fields.get("description")
    desc_text = _extract_adf_text(raw_desc).strip()
    canonical = json.dumps(raw_desc, sort_keys=True, separators=(",", ":"))
    desc_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "key": key,
        "type": issue_type if isinstance(issue_type, str) else "",
        "title": title if isinstance(title, str) else "",
        "status": status if isinstance(status, str) else "",
        "assignee": assignee if isinstance(assignee, str) else "",
        "description_text": desc_text,
        "description_hash": desc_hash,
    }


def read_slack(prof: dict[str, Any], since: str) -> list[dict[str, Any]]:
    search_cmd = (prof.get("slack") or {}).get("search_command")
    if search_cmd is None:
        return []
    if not _ISO_SINCE_RE.fullmatch(since):
        raise model.Invalid(f"invalid Slack since timestamp: {since!r}")
    argv = [arg.replace("{since}", since) for arg in search_cmd]
    out = _run_read(argv, profile=prof)
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise ReadFailed(f"invalid JSON from slack search: {exc}") from exc
    if not isinstance(data, list):
        raise ReadFailed("slack search output must be a JSON array")
    cleaned: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        channel = item.get("channel")
        ts = item.get("ts")
        if not isinstance(channel, str) or not _SLACK_CHANNEL_RE.fullmatch(channel):
            continue
        if not isinstance(ts, str) or not _SLACK_TS_RE.fullmatch(ts):
            continue
        raw_thread_ts = item.get("thread_ts")
        thread_ts = (
            raw_thread_ts
            if isinstance(raw_thread_ts, str) and _SLACK_TS_RE.fullmatch(raw_thread_ts)
            else ts
        )
        cleaned.append(
            {
                "channel": channel,
                "ts": ts,
                "thread_ts": thread_ts,
                "from_operator": bool(item.get("from_operator", False)),
            }
        )
    return cleaned


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _default_slack_since(now_str: str) -> str:
    dt = _parse_iso(now_str) - timedelta(hours=24)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_item_ids(
    pr_raw: dict[str, Any], prof: dict[str, Any]
) -> tuple[list[int | str], list[tuple[int | str, int | str | None]], list[int | str]]:
    op_login = (prof.get("operator") or {}).get("github_login") or ""
    bot_login = (prof.get("review_bot") or {}).get("login") or ""

    issue_comment_ids: list[int | str] = []
    for com in (pr_raw.get("comments") or {}).get("nodes") or []:
        if not isinstance(com, dict):
            continue
        cid = com.get("databaseId")
        if cid is not None and _is_person(com.get("author"), op_login, bot_login):
            issue_comment_ids.append(cid)

    review_comment_pairs: list[tuple[int | str, int | str | None]] = []
    for thread in (pr_raw.get("reviewThreads") or {}).get("nodes") or []:
        if not isinstance(thread, dict) or thread.get("isResolved"):
            continue
        last_nodes = (thread.get("lastComment") or {}).get("nodes") or []
        first_nodes = (thread.get("firstComment") or {}).get("nodes") or []
        if not last_nodes or not isinstance(last_nodes[0], dict):
            continue
        last = last_nodes[0]
        last_cid = last.get("databaseId")
        root_cid = (
            first_nodes[0].get("databaseId")
            if first_nodes and isinstance(first_nodes[0], dict)
            else None
        )
        if last_cid is not None and _is_person(last.get("author"), op_login, bot_login):
            review_comment_pairs.append((last_cid, root_cid))

    review_ids: list[int | str] = []
    for rev in (pr_raw.get("reviews") or {}).get("nodes") or []:
        if not isinstance(rev, dict) or not rev.get("submittedAt"):
            continue
        rid = rev.get("databaseId")
        if rid is not None and _is_person(rev.get("author"), op_login, bot_login):
            review_ids.append(rid)

    return issue_comment_ids, review_comment_pairs, review_ids


def _make_event(
    etype: str,
    now_str: str,
    story: str,
    repo: str,
    number: int,
    pr_handler: str,
    ref: dict[str, Any],
) -> dict[str, Any]:
    handler = pr_handler if etype in PR_HANDLER_EVENTS else "orchestrator"
    return {
        "at": now_str,
        "type": etype,
        "story": story,
        "repo": repo,
        "number": number,
        "handler": handler,
        "ref": ref,
    }


def _parse_pr_filter(pr_filter: str) -> tuple[str, int]:
    if "#" not in pr_filter:
        raise model.Invalid(f"invalid --pr filter (expected REPO#N): {pr_filter!r}")
    repo, num_str = pr_filter.rsplit("#", 1)
    if not textsafe.is_valid_repo(repo) or not _POS_INT_RE.fullmatch(num_str):
        raise model.Invalid(f"invalid --pr filter (expected REPO#N): {pr_filter!r}")
    return repo, int(num_str)


def _is_stale_cursor(cursors: dict[str, Any], key: str, snap_fetched_at: str) -> bool:
    cur = cursors.get(key)
    if not isinstance(cur, dict):
        return False
    stored_raw = cur.get("fetched_at")
    if not isinstance(stored_raw, str) or not stored_raw:
        return False
    stored_dt = _parse_iso(stored_raw)
    snap_dt = _parse_iso(snap_fetched_at)
    return stored_dt is not None and snap_dt is not None and stored_dt > snap_dt


def run(
    st: store.Store,
    prof: dict[str, Any],
    jira: bool = False,
    slack: bool = False,
    pr_filter: str | None = None,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    problems = profile.check(prof)
    if problems:
        raise model.Invalid("; ".join(problems))

    snapshot_state = st.read()
    errs = model.validate(snapshot_state)
    if errs:
        raise model.Invalid("\n".join(errs))

    now_str = clock.now()
    failures: list[str] = []
    pr_snapshots: dict[tuple[str, int], tuple[str, dict[str, Any]]] = {}
    watch_snapshots: dict[tuple[str, int], tuple[str, dict[str, Any]]] = {}
    review_requests: list[tuple[str, int]] | None = None
    jira_snapshots: dict[str, tuple[str, dict[str, str]]] = {}
    slack_messages: tuple[str, list[dict[str, Any]]] | None = None

    target_pair: tuple[str, int] | None = None
    if pr_filter is not None:
        target_pair = _parse_pr_filter(pr_filter)
        found = any(
            story["repo"] == target_pair[0] and pr["number"] == target_pair[1]
            for story in snapshot_state["stories"]
            for pr in story["prs"]
        )
        if not found:
            raise model.Invalid(f"unknown tracked PR: {pr_filter}")
        try:
            fetched_at = clock.now()
            pr_snapshots[target_pair] = (fetched_at, read_pr(*target_pair))
        except (ToolMissing, RateLimitError):
            raise
        except ReadFailed as exc:
            failures.append(f"{target_pair[0]}#{target_pair[1]}: {exc}")
    else:

        def _timed_call(fn: Any, *args: Any) -> tuple[str, Any]:
            ts = clock.now()
            return ts, fn(*args)

        tasks: list[tuple[str, Any, Future[tuple[str, Any]]]] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for story in snapshot_state["stories"]:
                repo = story["repo"]
                for pr in story["prs"]:
                    pair = (repo, pr["number"])
                    fut = pool.submit(_timed_call, read_pr, repo, pr["number"])
                    tasks.append(("pr", pair, fut))

            for row in snapshot_state["watch"]:
                pair = (row["repo"], row["number"])
                fut = pool.submit(_timed_call, read_pr, row["repo"], row["number"])
                tasks.append(("watch", pair, fut))

            rr_fut = pool.submit(_timed_call, read_review_requests, prof)
            tasks.append(("review_requests", None, rr_fut))

            if jira:
                jira_access = (prof.get("jira") or {}).get("access", "none")
                if jira_access == "none":
                    print("jira.access is none; skipping Jira read", file=sys.stderr)
                else:
                    keys_to_read = [snapshot_state["feature"]["key"]]
                    keys_to_read.extend(e["key"] for e in snapshot_state["epics"])
                    keys_to_read.extend(s["key"] for s in snapshot_state["stories"])
                    for jkey in keys_to_read:
                        tasks.append(("jira", jkey, pool.submit(_timed_call, read_issue, jkey)))

            if slack and (prof.get("slack") or {}).get("search_command") is not None:
                scur = snapshot_state["cursors"].get("slack")
                raw_since = scur.get("since") if isinstance(scur, dict) else None
                since = raw_since if isinstance(raw_since, str) else _default_slack_since(now_str)
                tasks.append(("slack", None, pool.submit(_timed_call, read_slack, prof, since)))

            for kind, key, fut in tasks:
                if kind == "pr":
                    try:
                        pr_snapshots[key] = fut.result()
                    except (ToolMissing, RateLimitError):
                        raise
                    except ReadFailed as exc:
                        failures.append(f"{key[0]}#{key[1]}: {exc}")
                elif kind == "watch":
                    try:
                        watch_snapshots[key] = fut.result()
                    except (ToolMissing, RateLimitError):
                        raise
                    except ReadFailed as exc:
                        failures.append(f"{key[0]}#{key[1]}: {exc}")
                elif kind == "review_requests":
                    try:
                        _, review_requests = fut.result()
                    except (ToolMissing, RateLimitError):
                        raise
                    except ReadFailed as exc:
                        failures.append(f"review-requests: {exc}")
                elif kind == "jira":
                    try:
                        jira_snapshots[key] = fut.result()
                    except (ToolMissing, ReadFailed) as exc:
                        failures.append(f"jira {key}: {exc}")
                elif kind == "slack":
                    try:
                        slack_messages = fut.result()
                    except (ToolMissing, ReadFailed, model.Invalid) as exc:
                        failures.append(f"slack: {exc}")

    events: list[dict[str, Any]] = []

    def _apply(state: dict[str, Any]) -> None:
        cursors = state["cursors"]
        newly_seen: set[str] = set()

        for story in state["stories"]:
            repo = story["repo"]
            for pr in story["prs"]:
                pair = (repo, pr["number"])
                if target_pair is not None and pair != target_pair:
                    continue
                snap = pr_snapshots.get(pair)
                if snap is None:
                    continue
                snap_fetched_at, pr_raw = snap
                ckey = f"{repo}#{pr['number']}"
                if _is_stale_cursor(cursors, ckey, snap_fetched_at):
                    continue
                first_seen = ckey not in cursors
                if first_seen:
                    newly_seen.add(ckey)

                new_obs = derive(pr_raw, prof)
                old_obs = pr["observed"]
                issue_cids, review_cpairs, review_ids = _extract_item_ids(pr_raw, prof)

                if first_seen:
                    cursors[ckey] = {
                        "fetched_at": snap_fetched_at,
                        "head_since": now_str,
                        "seen_comments": [str(x) for x in issue_cids[-200:]],
                        "seen_review_comments": [str(x[0]) for x in review_cpairs[-200:]],
                        "seen_reviews": [str(x) for x in review_ids[-200:]],
                    }
                    new_obs["restack_needed"] = old_obs.get("restack_needed", False)
                    pr["observed"] = new_obs
                    continue

                cur = cursors[ckey]
                cur["fetched_at"] = snap_fetched_at
                pr_handler = pr["handler"]

                old_head = old_obs["head"]
                new_head = new_obs["head"]
                if new_head != old_head:
                    cur["head_since"] = now_str
                    events.append(
                        _make_event(
                            "head-moved",
                            now_str,
                            story["key"],
                            repo,
                            pr["number"],
                            pr_handler,
                            {"head": new_head},
                        )
                    )

                old_st = old_obs["pr_state"]
                new_st = new_obs["pr_state"]
                if new_st != old_st:
                    if old_st == "draft" and new_st == "ready":
                        events.append(
                            _make_event(
                                "to-ready",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"head": new_head},
                            )
                        )
                    elif old_st == "ready" and new_st == "draft":
                        events.append(
                            _make_event(
                                "to-draft",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"head": new_head},
                            )
                        )
                    elif new_st == "merged":
                        events.append(
                            _make_event(
                                "merged",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"merged_at": pr_raw.get("mergedAt") or ""},
                            )
                        )
                    elif old_st in ("draft", "ready") and new_st == "closed":
                        events.append(
                            _make_event(
                                "closed",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"closed_at": pr_raw.get("closedAt") or ""},
                            )
                        )
                    elif old_st in ("closed", "merged") and new_st in ("draft", "ready"):
                        events.append(
                            _make_event(
                                "reopened",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"head": new_head},
                            )
                        )

                old_ci = old_obs["ci"]
                new_ci = new_obs["ci"]
                if (new_ci, new_head) != (old_ci, old_head) and new_ci in ("red", "green"):
                    events.append(
                        _make_event(
                            f"ci-{new_ci}",
                            now_str,
                            story["key"],
                            repo,
                            pr["number"],
                            pr_handler,
                            {"head": new_head},
                        )
                    )

                old_bot = old_obs["bot"]
                new_bot = new_obs["bot"]
                old_bot_head = old_obs["bot_head"]
                new_bot_head = new_obs["bot_head"]
                old_bot_open = old_obs["bot_open_threads"]
                new_bot_open = new_obs["bot_open_threads"]

                if new_bot == "paused" and old_bot != "paused":
                    events.append(
                        _make_event(
                            "bot-paused",
                            now_str,
                            story["key"],
                            repo,
                            pr["number"],
                            pr_handler,
                            {"head": new_head},
                        )
                    )

                if (
                    (new_bot, new_bot_head) != (old_bot, old_bot_head)
                    and new_bot in ("approved", "changes")
                    and new_head
                    and new_bot_head == new_head
                ):
                    events.append(
                        _make_event(
                            f"bot-{new_bot}",
                            now_str,
                            story["key"],
                            repo,
                            pr["number"],
                            pr_handler,
                            {"head": new_head, "bot_head": new_bot_head},
                        )
                    )

                if (
                    new_head
                    and new_bot_head == new_head
                    and new_bot_open > 0
                    and (
                        (
                            new_bot == "commented"
                            and (new_bot, new_bot_head, new_bot_open)
                            != (old_bot, old_bot_head, old_bot_open)
                        )
                        or new_bot_open > old_bot_open
                    )
                ):
                    events.append(
                        _make_event(
                            "bot-commented",
                            now_str,
                            story["key"],
                            repo,
                            pr["number"],
                            pr_handler,
                            {
                                "head": new_head,
                                "bot_head": new_bot_head,
                                "bot_open_threads": new_bot_open,
                            },
                        )
                    )

                # Item events
                seen_com = list(cur.get("seen_comments", []))
                seen_com_set = set(seen_com)
                for cid in issue_cids:
                    scid = str(cid)
                    if scid not in seen_com_set:
                        events.append(
                            _make_event(
                                "human-comment",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"kind": "issue-comment", "comment_id": cid},
                            )
                        )
                        seen_com_set.add(scid)
                        seen_com.append(scid)
                cur["seen_comments"] = seen_com[-200:]

                seen_rcom = list(cur.get("seen_review_comments", []))
                seen_rcom_set = set(seen_rcom)
                for last_cid, root_cid in review_cpairs:
                    slcid = str(last_cid)
                    if slcid not in seen_rcom_set:
                        ref: dict[str, Any] = {
                            "kind": "review-comment",
                            "comment_id": last_cid,
                        }
                        if root_cid is not None:
                            ref["root_comment_id"] = root_cid
                        events.append(
                            _make_event(
                                "human-comment",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                ref,
                            )
                        )
                        seen_rcom_set.add(slcid)
                        seen_rcom.append(slcid)
                cur["seen_review_comments"] = seen_rcom[-200:]

                seen_rev = list(cur.get("seen_reviews", []))
                seen_rev_set = set(seen_rev)
                for rid in review_ids:
                    srid = str(rid)
                    if srid not in seen_rev_set:
                        events.append(
                            _make_event(
                                "human-review",
                                now_str,
                                story["key"],
                                repo,
                                pr["number"],
                                pr_handler,
                                {"kind": "review", "review_id": rid},
                            )
                        )
                        seen_rev_set.add(srid)
                        seen_rev.append(srid)
                cur["seen_reviews"] = seen_rev[-200:]

                new_obs["restack_needed"] = old_obs.get("restack_needed", False)
                pr["observed"] = new_obs

        # Restack check after all PR observed states are updated
        story_map = {s["key"]: s for s in state["stories"]}
        for story in state["stories"]:
            base = story["base"]
            needs_restack = False
            parent_key = ""
            parent_head = ""
            if base["kind"] == "story":
                parent_key = base["key"]
                parent = story_map.get(parent_key)
                if parent and parent["prs"]:
                    parent_pr = parent["prs"][0]
                    parent_obs = parent_pr["observed"]
                    parent_head = parent_obs.get("head", "")
                    parent_merged = parent_obs.get("pr_state") == "merged"
                    if parent_merged or (parent_head and parent_head != base["at"]):
                        needs_restack = True

            for pr in story["prs"]:
                pair = (story["repo"], pr["number"])
                if target_pair is not None and pair != target_pair:
                    continue
                ckey = f"{story['repo']}#{pr['number']}"
                old_restack = pr["observed"]["restack_needed"]
                pr["observed"]["restack_needed"] = needs_restack
                if needs_restack and not old_restack and ckey in cursors and ckey not in newly_seen:
                    events.append(
                        _make_event(
                            "restack-needed",
                            now_str,
                            story["key"],
                            story["repo"],
                            pr["number"],
                            pr["handler"],
                            {"parent_story": parent_key, "parent_head": parent_head},
                        )
                    )

        if target_pair is None:
            # Watch rows
            for row in state["watch"]:
                pair = (row["repo"], row["number"])
                snap = watch_snapshots.get(pair)
                if snap is None:
                    continue
                snap_fetched_at, pr_raw = snap
                ckey = f"{row['repo']}#{row['number']}"
                if _is_stale_cursor(cursors, ckey, snap_fetched_at):
                    continue
                new_obs = derive(pr_raw, prof)
                author_login = _author_login(pr_raw.get("author"))
                watch_obs = {
                    "pr_state": new_obs["pr_state"],
                    "head": new_obs["head"],
                    "author": author_login,
                }
                if ckey not in cursors:
                    cursors[ckey] = {"head_since": now_str, "fetched_at": snap_fetched_at}
                    row["observed"] = watch_obs
                    continue
                cursors[ckey]["fetched_at"] = snap_fetched_at
                old_obs = row["observed"]
                if watch_obs["head"] != old_obs["head"]:
                    cursors[ckey]["head_since"] = now_str
                if watch_obs["pr_state"] == "merged" and old_obs["pr_state"] != "merged":
                    events.append(
                        _make_event(
                            "watch-merged",
                            now_str,
                            "",
                            row["repo"],
                            row["number"],
                            "orchestrator",
                            {"head": watch_obs["head"]},
                        )
                    )
                elif (
                    watch_obs["head"] != old_obs["head"]
                    or watch_obs["pr_state"] != old_obs["pr_state"]
                ):
                    events.append(
                        _make_event(
                            "watch-moved",
                            now_str,
                            "",
                            row["repo"],
                            row["number"],
                            "orchestrator",
                            {"head": watch_obs["head"], "pr_state": watch_obs["pr_state"]},
                        )
                    )
                row["observed"] = watch_obs

            # Review requests
            if review_requests is not None:
                tracked = {(s["repo"], p["number"]) for s in state["stories"] for p in s["prs"]} | {
                    (w["repo"], w["number"]) for w in state["watch"]
                }
                seen_reqs = list(cursors.get("review-requests", []))
                seen_req_set = set(seen_reqs)
                for rr_repo, rr_num in review_requests:
                    if (rr_repo, rr_num) in tracked:
                        continue
                    rr_key = f"{rr_repo}#{rr_num}"
                    if rr_key not in seen_req_set:
                        events.append(
                            _make_event(
                                "review-requested",
                                now_str,
                                "",
                                rr_repo,
                                rr_num,
                                "orchestrator",
                                {"repo": rr_repo, "number": rr_num},
                            )
                        )
                        seen_req_set.add(rr_key)
                        seen_reqs.append(rr_key)
                cursors["review-requests"] = seen_reqs[-200:]

            # Jira
            if jira_snapshots:
                fkey = state["feature"]["key"]
                if fkey in jira_snapshots:
                    snap_fetched_at, info = jira_snapshots[fkey]
                    jkey = f"jira:{fkey}"
                    if not _is_stale_cursor(cursors, jkey, snap_fetched_at):
                        prev = cursors.get(jkey)
                        if isinstance(prev, dict):
                            if info["status"] != prev.get("status"):
                                events.append(
                                    _make_event(
                                        "jira-status",
                                        now_str,
                                        "",
                                        "",
                                        0,
                                        "orchestrator",
                                        {"key": fkey, "status": info["status"]},
                                    )
                                )
                            if info["description_hash"] != prev.get("description_hash"):
                                events.append(
                                    _make_event(
                                        "acceptance-changed",
                                        now_str,
                                        "",
                                        "",
                                        0,
                                        "orchestrator",
                                        {
                                            "key": fkey,
                                            "description_hash": info["description_hash"],
                                        },
                                    )
                                )
                        cursors[jkey] = {
                            "status": info["status"],
                            "description_hash": info["description_hash"],
                            "fetched_at": snap_fetched_at,
                        }
                        state["feature"]["jira_status"] = info["status"]

                for epic in state["epics"]:
                    ekey = epic["key"]
                    if ekey not in jira_snapshots:
                        continue
                    snap_fetched_at, info = jira_snapshots[ekey]
                    jkey = f"jira:{ekey}"
                    if _is_stale_cursor(cursors, jkey, snap_fetched_at):
                        continue
                    prev = cursors.get(jkey)
                    if isinstance(prev, dict):
                        if info["status"] != prev.get("status"):
                            events.append(
                                _make_event(
                                    "jira-status",
                                    now_str,
                                    "",
                                    "",
                                    0,
                                    "orchestrator",
                                    {"key": ekey, "status": info["status"]},
                                )
                            )
                        if info["description_hash"] != prev.get("description_hash"):
                            events.append(
                                _make_event(
                                    "acceptance-changed",
                                    now_str,
                                    "",
                                    "",
                                    0,
                                    "orchestrator",
                                    {
                                        "key": ekey,
                                        "description_hash": info["description_hash"],
                                    },
                                )
                            )
                    cursors[jkey] = {
                        "status": info["status"],
                        "description_hash": info["description_hash"],
                        "fetched_at": snap_fetched_at,
                    }
                    epic["jira_status"] = info["status"]

                for story in state["stories"]:
                    skey = story["key"]
                    if skey not in jira_snapshots:
                        continue
                    snap_fetched_at, info = jira_snapshots[skey]
                    jkey = f"jira:{skey}"
                    if _is_stale_cursor(cursors, jkey, snap_fetched_at):
                        continue
                    prev = cursors.get(jkey)
                    if isinstance(prev, dict) and info["status"] != prev.get("status"):
                        events.append(
                            _make_event(
                                "jira-status",
                                now_str,
                                skey,
                                "",
                                0,
                                "orchestrator",
                                {"status": info["status"]},
                            )
                        )
                    cursors[jkey] = {"status": info["status"], "fetched_at": snap_fetched_at}
                    story["jira_status"] = info["status"]

            # Slack
            if slack_messages is not None:
                slack_fetched_at, slack_msgs = slack_messages
                if not _is_stale_cursor(cursors, "slack", slack_fetched_at):
                    scur = cursors.get("slack")
                    if not isinstance(scur, dict):
                        cursors["slack"] = {
                            "since": now_str,
                            "seen": [f"{m['channel']}:{m['ts']}" for m in slack_msgs][-500:],
                            "fetched_at": slack_fetched_at,
                        }
                    else:
                        seen_list = list(scur.get("seen", []))
                        seen_set = set(seen_list)
                        for msg in slack_msgs:
                            mid = f"{msg['channel']}:{msg['ts']}"
                            if mid not in seen_set:
                                events.append(
                                    _make_event(
                                        "slack-message",
                                        now_str,
                                        "",
                                        "",
                                        0,
                                        "orchestrator",
                                        {
                                            "channel": msg["channel"],
                                            "ts": msg["ts"],
                                            "thread_ts": msg["thread_ts"],
                                            "from_operator": msg["from_operator"],
                                        },
                                    )
                                )
                                seen_set.add(mid)
                                seen_list.append(mid)
                        cursors["slack"] = {
                            "since": now_str,
                            "seen": seen_list[-500:],
                            "fetched_at": slack_fetched_at,
                        }

        if target_pair is None:
            all_ev_map: dict[str, dict[str, Any]] | None = None

            def _lookup_event(ev_id: str) -> dict[str, Any] | None:
                nonlocal all_ev_map
                if all_ev_map is None:
                    all_ev_map = _read_events_by_ids(st, set(state.get("unacked", [])))
                return all_ev_map.get(ev_id)

            events.extend(gates.timed_events(state, prof, now_str, lookup=_lookup_event))

        if not dry_run and events:
            pre_ev_errors = model.validate(state)
            if pre_ev_errors:
                raise model.Invalid("\n".join(pre_ev_errors))
            ids = st.append_events(events)
            for ev, ev_id in zip(events, ids, strict=True):
                ev["id"] = ev_id
            state["unacked"].extend(ids)

    if dry_run:
        _apply(copy.deepcopy(snapshot_state))
    else:
        st.mutate(_apply)

    return events, failures


def threads_observe(st: store.Store, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        raise model.Invalid("threads observe input must be a JSON list")
    validated: dict[str, tuple[str, int]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise model.Invalid("each thread observation must be an object")
        tid = item.get("id")
        status = item.get("status")
        pending = item.get("pending")
        if not isinstance(tid, str) or not tid:
            raise model.Invalid("thread observation id must be a non-empty string")
        if status not in T3_STATUSES:
            raise model.Invalid(f"invalid thread status: {status!r}")
        if not isinstance(pending, int) or isinstance(pending, bool) or pending < 0:
            raise model.Invalid("thread observation pending must be a non-negative integer")
        validated[tid] = (status, pending)

    now_str = clock.now()
    now_dt = _parse_iso(now_str)
    events: list[dict[str, Any]] = []

    def _apply(state: dict[str, Any]) -> None:
        # Build referenced thread metadata
        # Entry: (is_role, is_watch, story_key, repo, number, cycle_dict_or_none)
        refs: dict[str, tuple[bool, bool, str, str, int, dict[str, Any] | None]] = {}
        threads = state["threads"]
        if threads.get("orchestrator"):
            refs[threads["orchestrator"]] = (True, False, "", "", 0, None)
        if threads.get("tracker"):
            refs[threads["tracker"]] = (True, False, "", "", 0, None)
        for tid in threads.get("e2e", []):
            if tid:
                refs[tid] = (True, False, "", "", 0, None)
        for story in state["stories"]:
            cyc = story["cycle"]
            if cyc.get("thread"):
                refs[cyc["thread"]] = (False, False, story["key"], "", 0, cyc)
            for pr in story["prs"]:
                pcyc = pr["cycle"]
                if pcyc.get("thread"):
                    refs[pcyc["thread"]] = (
                        False,
                        False,
                        story["key"],
                        story["repo"],
                        pr["number"],
                        pcyc,
                    )
        for row in state["watch"]:
            if row.get("thread"):
                refs[row["thread"]] = (False, True, "", row["repo"], row["number"], None)

        obs_map = state["thread_obs"]
        for tid, (status, pending) in validated.items():
            if tid not in refs:
                continue
            prev = obs_map.get(tid)
            if (
                not isinstance(prev, dict)
                or prev.get("status") != status
                or prev.get("pending") != pending
            ):
                since = now_str
            else:
                since = prev.get("since") or now_str
            obs_map[tid] = {"status": status, "pending": pending, "since": since}

        seen_te = list(state["cursors"].get("thread-events", []))
        seen_te_set = set(seen_te)

        for tid, (is_role, is_watch, story_key, repo, number, cyc) in refs.items():
            obs = obs_map.get(tid)
            if not isinstance(obs, dict):
                continue
            status = obs.get("status", "")
            pending = obs.get("pending", 0)
            since = obs.get("since", "")
            if not since:
                continue
            age_minutes = (now_dt - _parse_iso(since)).total_seconds() / 60.0

            cycle_running = cyc is not None and cyc.get("status") == "running"
            cycle_kind = cyc.get("kind", "") if cyc is not None else ""

            emitted_types: list[str] = []
            if status in _FAILED_T3_STATUSES and (is_role or is_watch or cycle_running):
                emitted_types.append("thread-failed")
            if (
                not is_role
                and (is_watch or (cycle_running and cycle_kind != "post-ready"))
                and status in ("idle", "completed")
                and pending == 0
                and age_minutes >= _STALL_MINUTES
            ):
                emitted_types.append("thread-stalled")
            if pending > 0 and age_minutes >= _QUESTION_MINUTES:
                emitted_types.append("question-waiting")

            for etype in emitted_types:
                dedup_key = f"{etype}:{tid}:{since}"
                if dedup_key not in seen_te_set:
                    events.append(
                        _make_event(
                            etype,
                            now_str,
                            story_key,
                            repo,
                            number,
                            "orchestrator",
                            {"thread": tid, "since": since, "status": status},
                        )
                    )
                    seen_te_set.add(dedup_key)
                    seen_te.append(dedup_key)

        state["cursors"]["thread-events"] = seen_te[-500:]
        if events:
            pre_ev_errors = model.validate(state)
            if pre_ev_errors:
                raise model.Invalid("\n".join(pre_ev_errors))
            ids = st.append_events(events)
            for ev, ev_id in zip(events, ids, strict=True):
                ev["id"] = ev_id
            state["unacked"].extend(ids)

    st.mutate(_apply)
    return events


def _iter_events(st: store.Store) -> Iterator[dict[str, Any]]:
    if not st.events_path.exists():
        return
    with open(st.events_path, encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise store.Corrupt(f"{st.events_path}: invalid JSON line: {exc}") from exc
            if isinstance(obj, dict):
                yield obj


def _read_events_by_ids(st: store.Store, wanted_ids: set[str]) -> dict[str, dict[str, Any]]:
    if not wanted_ids:
        return {}
    found: dict[str, dict[str, Any]] = {}
    for ev in _iter_events(st):
        ev_id = ev.get("id")
        if ev_id is not None:
            sid = str(ev_id)
            if sid in wanted_ids:
                found[sid] = ev
                if len(found) == len(wanted_ids):
                    break
    return found


def events_list(
    st: store.Store, unacked: bool = False, handler: str | None = None
) -> list[dict[str, Any]]:
    state = st.read()
    unacked_set = set(state.get("unacked", []))
    if unacked and not unacked_set:
        return []
    results: list[dict[str, Any]] = []
    for ev in _iter_events(st):
        if unacked and ev.get("id") not in unacked_set:
            continue
        if handler is not None and ev.get("handler") != handler:
            continue
        results.append(ev)
    return results


def events_ack(st: store.Store, event_id: str) -> None:
    def _apply(state: dict[str, Any]) -> None:
        unacked = state["unacked"]
        if event_id not in unacked:
            raise model.Invalid(f"event {event_id} is not in unacked")
        unacked.remove(event_id)

    st.mutate(_apply)


def _validate_pos_id(val: Any, label: str) -> str:
    s = str(val) if isinstance(val, int) and not isinstance(val, bool) else val
    if not isinstance(s, str) or not _POS_INT_RE.fullmatch(s):
        raise model.Invalid(f"invalid {label}: {val!r}")
    return s


def _load_json_dict(raw: str, context: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReadFailed(f"invalid JSON from {context}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReadFailed(f"{context} did not return a JSON object")
    return data


def events_show(st: store.Store, prof: dict[str, Any] | None, event_id: str) -> str:
    target: dict[str, Any] | None = None
    for ev in _iter_events(st):
        if ev.get("id") == event_id:
            target = ev
            break
    if target is None:
        raise model.Invalid(f"unknown event: {event_id}")

    lines: list[str] = [json.dumps(target)]
    repo = target.get("repo") or ""
    number = target.get("number") or 0
    if repo or number:
        if not textsafe.is_valid_repo(repo):
            raise model.Invalid(f"invalid repo in event: {repo!r}")
        num_str = _validate_pos_id(number, "PR number")
        lines.append(f"https://github.com/{repo}/pull/{num_str}")

    etype = target.get("type", "")
    ref = target.get("ref") or {}
    rkind = ref.get("kind", "")

    if rkind == "issue-comment":
        cid = _validate_pos_id(ref.get("comment_id"), "comment_id")
        raw = _run_read(["gh", "api", f"repos/{repo}/issues/comments/{cid}"])
        item = _load_json_dict(raw, "gh api issue comment")
        author = _author_login(item.get("user"))
        lines.append(f"{author} {item.get('created_at', '')} {item.get('html_url', '')}")
        lines.append(textsafe.wrap_untrusted("github-comment", cid, item.get("body") or ""))
    elif rkind == "review-comment":
        cid = _validate_pos_id(ref.get("comment_id"), "comment_id")
        raw = _run_read(["gh", "api", f"repos/{repo}/pulls/comments/{cid}"])
        item = _load_json_dict(raw, "gh api review comment")
        author = _author_login(item.get("user"))
        lines.append(f"{author} {item.get('created_at', '')} {item.get('html_url', '')}")
        lines.append(textsafe.wrap_untrusted("github-review-comment", cid, item.get("body") or ""))
    elif rkind == "review":
        rid = _validate_pos_id(ref.get("review_id"), "review_id")
        num_str = _validate_pos_id(number, "PR number")
        raw = _run_read(["gh", "api", f"repos/{repo}/pulls/{num_str}/reviews/{rid}"])
        item = _load_json_dict(raw, "gh api PR review")
        author = _author_login(item.get("user"))
        lines.append(f"{author} {item.get('submitted_at', '')} {item.get('html_url', '')}")
        lines.append(textsafe.wrap_untrusted("github-review", rid, item.get("body") or ""))
    elif etype in ("bot-changes", "bot-commented"):
        num_str = _validate_pos_id(number, "PR number")
        owner, name = repo.split("/", 1)
        raw = _run_read(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={BOT_THREADS_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={num_str}",
            ]
        )
        data = _load_json_dict(raw, "gh api bot threads graphql")
        pr_node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        bot_login = ((prof or {}).get("review_bot") or {}).get("login") or ""
        parts: list[str] = []
        for th in (pr_node.get("reviewThreads") or {}).get("nodes") or []:
            if not isinstance(th, dict) or th.get("isResolved"):
                continue
            fnodes = (th.get("firstComment") or {}).get("nodes") or []
            if not fnodes or not isinstance(fnodes[0], dict):
                continue
            fc = fnodes[0]
            if bot_login and not _is_bot(fc.get("author"), bot_login):
                continue
            parts.append(
                f"root_comment_id={fc.get('databaseId')} path={th.get('path', '')} "
                f"line={th.get('line', '')}\n{fc.get('bodyText', '')}"
            )
        bot_revs = [
            r
            for r in ((pr_node.get("reviews") or {}).get("nodes") or [])
            if isinstance(r, dict)
            and r.get("state") == "CHANGES_REQUESTED"
            and (not bot_login or _is_bot(r.get("author"), bot_login))
            and r.get("bodyText")
        ]
        if bot_revs:
            latest = max(bot_revs, key=lambda r: r.get("submittedAt") or "")
            parts.append(f"review_body:\n{latest.get('bodyText', '')}")
        lines.append(
            textsafe.wrap_untrusted("review-bot-threads", f"{repo}#{num_str}", "\n\n".join(parts))
        )
    elif etype == "ci-red":
        head = ref.get("head", "")
        if not model.is_valid_sha(head):
            raise model.Invalid(f"invalid commit SHA in ci-red event: {head!r}")
        raw = _run_read(["gh", "api", f"repos/{repo}/commits/{head}/check-runs"])
        data = _load_json_dict(raw, "gh api check-runs")
        ignore_checks = ((prof or {}).get("ci") or {}).get("ignore_checks") or []
        failed_lines: list[str] = []
        for cr in data.get("check_runs") or []:
            if not isinstance(cr, dict):
                continue
            cname = cr.get("name") or ""
            conc = (cr.get("conclusion") or "").upper()
            if any(ign in cname for ign in ignore_checks if ign):
                continue
            if conc in _FAIL_CONCLUSIONS:
                failed_lines.append(f"{cname} {conc} {cr.get('html_url', '')}")
        lines.append(textsafe.wrap_untrusted("check-runs", head, "\n".join(failed_lines)))
    elif etype == "acceptance-changed":
        jkey = ref.get("key") or target.get("story") or ""
        info = read_issue(jkey)
        lines.append(
            textsafe.wrap_untrusted(
                "jira-issue", jkey, f"{info['title']}\n\n{info['description_text']}"
            )
        )
    elif etype == "slack-message":
        channel = ref.get("channel", "")
        ts = ref.get("ts", "")
        if not isinstance(channel, str) or not _SLACK_CHANNEL_RE.fullmatch(channel):
            raise model.Invalid(f"invalid Slack channel in event: {channel!r}")
        if not isinstance(ts, str) or not _SLACK_TS_RE.fullmatch(ts):
            raise model.Invalid(f"invalid Slack ts in event: {ts!r}")
        archive_base = ((prof or {}).get("slack") or {}).get("archive_base") or ""
        lines.append(f"{archive_base.rstrip('/')}/{channel}/p{ts.replace('.', '')}")
        read_cmd = ((prof or {}).get("slack") or {}).get("read_command")
        if isinstance(read_cmd, list) and read_cmd:
            argv = [arg.replace("{channel}", channel).replace("{ts}", ts) for arg in read_cmd]
            msg_out = _run_read(argv, profile=prof)
            lines.append(textsafe.wrap_untrusted("slack-message", f"{channel}:{ts}", msg_out))

    return "\n".join(lines)
