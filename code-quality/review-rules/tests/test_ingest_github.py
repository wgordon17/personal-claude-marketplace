"""Tests for review_rules.ingest.github and `review-rules ingest github` CLI."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from review_rules import cli, db
from review_rules.ingest.common import ingest_event
from review_rules.ingest.github import (
    _INITIAL_PR_QUERY,
    _MAX_PAGES,
    _PR_COMMENTS_PAGE_QUERY,
    _REVIEWS_PAGE_QUERY,
    _THREAD_COMMENTS_PAGE_QUERY,
    _THREADS_PAGE_QUERY,
    _WALKTHROUGH_MARKERS,
    GitHubIngestStats,
    _compute_header_wait,
    _extract_diff_hunk_anchor,
    _lookup_persisted_anchor_state,
    _paginate_connection,
    _preserve_existing_anchor_state,
    _PrFetchError,
    _run_gh,
    clean_comment_body,
    ingest_github,
    validate_graphql_var,
    validate_repo_slug,
)
from review_rules.redact import PRE_SLICE_LIMIT, redact_event

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "github"
_FIXED_NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)
_MERGE_SHA_1 = "1111111111111111111111111111111111111111"
_MERGE_SHA_2 = "2222222222222222222222222222222222222222"
_EXPECTED_THREAD_STATE_KEYS = frozenset(
    {
        "isResolved",
        "isOutdated",
        "resolvedBy",
        "resolved_by_class",
        "addressed_marker",
        "addressed_by_class",
        "path",
        "line",
        "anchor",
        "merged",
        "mergeCommit",
        "anchor_gone_at_merge",
    }
)

_FAKE_GH_SCRIPT = """\
import json
import os
import sys

def _load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)

def _save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)

def _append_log(log_path, args):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

def _next_entry(state, key, value):
    if isinstance(value, list):
        idx = state.get(key, 0)
        state[key] = idx + 1
        return value[idx] if idx < len(value) else value[-1]
    return value

def _emit(entry):
    if "stdout_bytes_latin1" in entry:
        sys.stdout.buffer.write(entry["stdout_bytes_latin1"].encode("latin-1"))
        sys.stdout.buffer.flush()
    elif "stdout" in entry:
        out = entry["stdout"]
        if not isinstance(out, str):
            out = json.dumps(out)
        sys.stdout.write(out)
        sys.stdout.flush()
    if "stderr" in entry:
        sys.stderr.write(entry["stderr"])
        sys.stderr.flush()
    raise SystemExit(int(entry.get("returncode", 0)))

def _parse_flag_values(args):
    vars_map = {}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-f", "-F") and i + 1 < len(args):
            item = args[i + 1]
            if "=" in item:
                k, v = item.split("=", 1)
                vars_map[k] = v
            i += 2
            continue
        i += 1
    return vars_map

def _find_opt(args, flag):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

def main():
    args = sys.argv[1:]
    cfg_path = os.environ["FAKE_GH_CONFIG"]
    state_path = os.environ["FAKE_GH_STATE"]
    log_path = os.environ["FAKE_GH_LOG"]
    _append_log(log_path, args)

    cfg = _load_json(cfg_path)
    state = _load_json(state_path) if os.path.exists(state_path) else {}

    if args[:2] == ["api", "user"]:
        login_cfg = cfg.get("login", "alice")
        _emit(login_cfg if isinstance(login_cfg, dict) else {"stdout": login_cfg + "\\n"})

    if args[:2] == ["api", "rate_limit"]:
        val = cfg.get("rate_limit_reset", "")
        _emit(val if isinstance(val, dict) else {"stdout": str(val) + "\\n"})

    if args[:2] == ["search", "prs"]:
        scope = _find_opt(args, "--owner") or _find_opt(args, "--repo") or ""
        role = ""
        for cand in ("--author", "--commenter", "--reviewed-by"):
            if cand in args:
                role = cand
                break
        searches = cfg.get("searches", {})
        key = f"{scope}|{role}"
        entry = searches.get(key, searches.get(scope, {"stdout": []}))
        chosen = _next_entry(state, f"search:{key}", entry)
        _save_json(state_path, state)
        _emit(chosen)

    if args[:2] == ["api", "graphql"]:
        vars_map = _parse_flag_values(args)
        query = vars_map.get("query", "")
        qkind = "unknown"
        if "reviewThreads(first: 100, after:" in query:
            qkind = "threads_page"
        elif "reviews(first: 100, after:" in query:
            qkind = "reviews_page"
        elif "comments(first: 100, after:" in query:
            qkind = "pr_comments_page"
        elif "PullRequestReviewThread" in query:
            qkind = "thread_comments_page"
        elif "pullRequest(number: $number)" in query:
            qkind = "initial"

        owner = vars_map.get("owner", "")
        name = vars_map.get("name", "")
        number = vars_map.get("number", "")
        cursor = vars_map.get("cursor", "")
        thread_id = vars_map.get("threadId", "")

        gql = cfg.get("graphql", {})
        candidates = [
            f"{qkind}|{owner}/{name}#{number}|{cursor}",
            f"{qkind}|{thread_id}|{cursor}",
            f"{qkind}|{owner}/{name}#{number}",
            f"{qkind}|{cursor}",
            qkind,
        ]
        for k in candidates:
            if k in gql:
                chosen = _next_entry(state, f"gql:{k}", gql[k])
                _save_json(state_path, state)
                _emit(chosen)
        _emit({"returncode": 1, "stderr": f"no fake graphql response for {candidates[0]}"})

    if args[:2] == ["api", "-i"]:
        endpoint = args[-1] if args else ""
        rest = cfg.get("rest", {})
        if endpoint in rest:
            chosen = _next_entry(state, f"rest:{endpoint}", rest[endpoint])
            _save_json(state_path, state)
            _emit(chosen)
        for prefix, entry in rest.items():
            if endpoint.startswith(prefix):
                chosen = _next_entry(state, f"rest:{prefix}", entry)
                _save_json(state_path, state)
                _emit(chosen)
        _emit({
            "stdout_bytes_latin1": (
                "HTTP/1.1 404 Not Found\\r\\n"
                "Content-Type: application/json\\r\\n\\r\\n"
                "{}"
            )
        })

    _emit({"returncode": 1, "stderr": f"unexpected gh args: {args!r}"})

if __name__ == "__main__":
    main()
"""


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _setup_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store = tmp_path / "store"
    db_path = store / "review.db"
    spool_path = store / "spool.jsonl"
    monkeypatch.setenv("REVIEW_RULES_DB", str(db_path))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(spool_path))
    conn = db.connect()
    conn.close()
    return db_path


def _install_fake_gh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: Mapping[str, Any],
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh_path = bin_dir / "gh"
    gh_path.write_text(f"#!{sys.executable}\n{_FAKE_GH_SCRIPT}", encoding="utf-8")
    os.chmod(gh_path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    cfg_path = tmp_path / "fake_gh_config.json"
    state_path = tmp_path / "fake_gh_state.json"
    log_path = tmp_path / "fake_gh_log.jsonl"
    cfg_path.write_text(json.dumps(config), encoding="utf-8")

    monkeypatch.setenv("FAKE_GH_CONFIG", str(cfg_path))
    monkeypatch.setenv("FAKE_GH_STATE", str(state_path))
    monkeypatch.setenv("FAKE_GH_LOG", str(log_path))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_path


def _read_gh_log(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _http_response(
    status: int,
    reason: str,
    body: str = "",
    *,
    content_type: str = "text/plain; charset=utf-8",
    extra_headers: Mapping[str, str] | None = None,
    returncode: int = 0,
) -> dict[str, Any]:
    lines = [f"HTTP/1.1 {status} {reason}", f"Content-Type: {content_type}"]
    for k, v in (extra_headers or {}).items():
        lines.append(f"{k}: {v}")
    raw = "\r\n".join(lines) + "\r\n\r\n" + body
    return {"stdout_bytes_latin1": raw, "returncode": returncode}


def _search_item(
    repo: str, number: int, updated_at: str = "2026-11-19T10:00:00Z"
) -> dict[str, Any]:
    return {
        "url": f"https://github.com/{repo}/pull/{number}",
        "repository": {"nameWithOwner": repo},
        "number": number,
        "updatedAt": updated_at,
    }


def _make_pr_payload(
    *,
    repo: str = "acme-org/widget-api",
    number: int = 10,
    branch: str = "feat/demo",
    merged: bool = False,
    merge_commit: str | None = None,
    pr_author: Mapping[str, Any] | None = None,
    pr_author_assoc: str = "OWNER",
    reviews: Sequence[Mapping[str, Any]] = (),
    threads: Sequence[Mapping[str, Any]] = (),
    pr_comments: Sequence[Mapping[str, Any]] = (),
    reviews_page_info: Mapping[str, Any] | None = None,
    threads_page_info: Mapping[str, Any] | None = None,
    comments_page_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    author = dict(pr_author) if pr_author is not None else {"__typename": "User", "login": "alice"}
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "url": f"https://github.com/{repo}/pull/{number}",
                    "headRefName": branch,
                    "state": "MERGED" if merged else "OPEN",
                    "merged": merged,
                    "mergedAt": "2026-11-19T12:00:00Z" if merged else None,
                    "mergeCommit": {"oid": merge_commit} if merge_commit else None,
                    "author": author,
                    "authorAssociation": pr_author_assoc,
                    "reviews": {
                        "pageInfo": dict(
                            reviews_page_info or {"hasNextPage": False, "endCursor": None}
                        ),
                        "nodes": list(reviews),
                    },
                    "reviewThreads": {
                        "pageInfo": dict(
                            threads_page_info or {"hasNextPage": False, "endCursor": None}
                        ),
                        "nodes": list(threads),
                    },
                    "comments": {
                        "pageInfo": dict(
                            comments_page_info or {"hasNextPage": False, "endCursor": None}
                        ),
                        "nodes": list(pr_comments),
                    },
                }
            }
        }
    }


def _make_thread(
    tid: str,
    comments: Sequence[Mapping[str, Any]],
    *,
    is_resolved: bool = False,
    is_outdated: bool = False,
    resolved_by: Mapping[str, Any] | None = None,
    path: str = "src/widgets/service.py",
    line: int | None = 12,
    comments_page_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": tid,
        "isResolved": is_resolved,
        "isOutdated": is_outdated,
        "resolvedBy": dict(resolved_by) if resolved_by is not None else None,
        "path": path,
        "line": line,
        "comments": {
            "pageInfo": dict(comments_page_info or {"hasNextPage": False, "endCursor": None}),
            "nodes": list(comments),
        },
    }


def _make_comment(
    cid: str,
    body: str,
    *,
    author: Mapping[str, Any] | None = None,
    author_assoc: str = "NONE",
    created_at: str = "2026-11-19T10:00:00Z",
    diff_hunk: str | None = "@@ -1,2 +1,3 @@\n+    value = compute_widget()",
    number: int = 10,
) -> dict[str, Any]:
    return {
        "id": cid,
        "author": dict(author) if author is not None else None,
        "authorAssociation": author_assoc,
        "body": body,
        "createdAt": created_at,
        "url": f"https://github.com/acme-org/widget-api/pull/{number}#discussion_{cid}",
        "diffHunk": diff_hunk,
    }


def _build_runtime_high_entropy_token() -> str:
    """Assemble a >=32-char high-entropy mixed token at runtime from short fragments."""
    parts = [
        "aB3",
        "cD4",
        "eF5",
        "gH6",
        "iJ7",
        "kL8",
        "mN9",
        "pQ0",
        "rS1",
        "tU2",
        "vW3",
        "xY4",
    ]
    return "".join(parts)


# ---------------------------------------------------------------------------
# -k find
# ---------------------------------------------------------------------------


def test_find_union_deduplicates_across_three_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr1 = _search_item("acme-org/widget-api", 1)
    pr2 = _search_item("acme-org/widget-api", 2)
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [pr1]},
                "acme-org|--commenter": {"stdout": [pr1, pr2]},
                "acme-org|--reviewed-by": {"stdout": [pr2]},
            },
            "graphql": {
                "initial|acme-org/widget-api#1": {"stdout": _make_pr_payload(number=1)},
                "initial|acme-org/widget-api#2": {"stdout": _make_pr_payload(number=2)},
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    assert stats.prs_scanned == 2
    assert stats.pr_errors == 0
    calls = _read_gh_log(log_path)
    search_roles = [c[c.index("--owner") + 2] for c in calls if c[:2] == ["search", "prs"]]
    assert search_roles == ["--author", "--commenter", "--reviewed-by"]


def test_find_watermark_limits_second_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_store(tmp_path, monkeypatch)
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": []},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
        assert wm is not None
        assert wm["value"] == "2026-11-19"

        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    search_calls = [c for c in _read_gh_log(log_path) if c[:2] == ["search", "prs"]]
    assert len(search_calls) == 6
    assert all("--updated" not in c for c in search_calls[:3])
    for call in search_calls[3:]:
        idx = call.index("--updated")
        assert call[idx + 1] == ">=2026-11-19"


@pytest.mark.parametrize("case", ["repo_filter", "since_filter", "search_error", "pr_error"])
def test_find_watermark_not_advanced_on_filtered_or_errored_runs(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_ok = _search_item("acme-org/widget-api", 1)
    pr_bad = _search_item("acme-org/widget-api", 2)

    searches: dict[str, Any] = {
        "acme-org|--author": {"stdout": [pr_ok]},
        "acme-org|--commenter": {"stdout": []},
        "acme-org|--reviewed-by": {"stdout": []},
        "acme-org/widget-api|--author": {"stdout": [pr_ok]},
        "acme-org/widget-api|--commenter": {"stdout": []},
        "acme-org/widget-api|--reviewed-by": {"stdout": []},
    }
    graphql: dict[str, Any] = {
        "initial|acme-org/widget-api#1": {"stdout": _make_pr_payload(number=1)},
    }
    orgs: tuple[str, ...] = ("acme-org",)
    repos: tuple[str, ...] = ()
    since: str | None = None

    if case == "repo_filter":
        repos = ("acme-org/widget-api",)
    elif case == "since_filter":
        since = "2026-11-01"
    elif case == "search_error":
        searches["acme-org|--commenter"] = {"returncode": 1, "stderr": "search outage"}
    elif case == "pr_error":
        searches["acme-org|--author"] = {"stdout": [pr_ok, pr_bad]}
        graphql["initial|acme-org/widget-api#2"] = {
            "returncode": 1,
            "stderr": "HTTP 500 Internal Server Error",
        }

    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {"login": "alice", "searches": searches, "graphql": graphql},
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": []},
            orgs=orgs,
            repos=repos,
            since=since,
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert wm is None
    if case == "pr_error":
        assert stats.prs_scanned == 1
        assert stats.pr_errors == 1


def test_find_duplicate_orgs_deduplicated_and_error_state_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_bad = _search_item("acme-org/widget-api", 9)
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [pr_bad]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#9": {"returncode": 1, "stderr": "HTTP 500"},
            },
        },
    )

    conn = db.connect()
    try:
        stats_cli = ingest_github(
            conn,
            config={"github_orgs": ["acme-org", "acme-org"]},
            orgs=("acme-org", "acme-org"),
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        stats_cfg = ingest_github(
            conn,
            config={"github_orgs": ["acme-org", "acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert stats_cli.pr_errors == 1
    assert stats_cfg.pr_errors == 1
    assert wm is None
    search_calls = [c for c in _read_gh_log(log_path) if c[:2] == ["search", "prs"]]
    assert len(search_calls) == 6  # 3 per run, never 6 per run


def test_find_truncation_warning_at_1000_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_store(tmp_path, monkeypatch)
    # Reuse the same PR URL so deduplication leaves 1 PR to fetch while hitting len == 1000.
    items = [_search_item("acme-org/widget-api", 42) for _ in range(1000)]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": items},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#42": {"stdout": _make_pr_payload(number=42)},
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    err = capsys.readouterr().err
    assert stats.truncation_warnings == 1
    assert "truncation" in err.lower()
    assert "1000" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["ingest", "github", "--org", "-evil"],
        ["ingest", "github", "--repo", "../bad"],
    ],
)
def test_find_cli_invalid_org_and_repo_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(argv)
    assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# -k fetch
# ---------------------------------------------------------------------------


def test_fetch_paginates_threads_comments_reviews_and_thread_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    page1 = _load_fixture("pr_threads_page1.json")
    threads_p2 = _load_fixture("pr_threads_page2.json")
    thread_comments_p2 = _load_fixture("thread_comments_page2.json")
    pr_comments_p2 = _load_fixture("pr_comments_page2.json")
    reviews_p2 = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviews": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            {
                                "author": {"__typename": "User", "login": "carol-collab"},
                                "authorAssociation": "COLLABORATOR",
                            }
                        ],
                    }
                }
            }
        }
    }

    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 42)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#42": {"stdout": page1},
                "reviews_page|acme-org/widget-api#42|rev-cursor-1": {"stdout": reviews_p2},
                "threads_page|acme-org/widget-api#42|thread-cursor-1": {"stdout": threads_p2},
                "thread_comments_page|PRRT_thread_001|tc-cursor-1": {"stdout": thread_comments_p2},
                "pr_comments_page|acme-org/widget-api#42|pc-cursor-1": {"stdout": pr_comments_p2},
            },
            "rest": {
                "repos/acme-org/widget-api/contents/": _http_response(
                    200, "OK", "def placeholder():\n    pass\n"
                ),
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rows = conn.execute("SELECT native_id, thread_state FROM events").fetchall()
    finally:
        conn.close()

    assert stats.prs_scanned == 1
    assert stats.threads == 4
    assert stats.pr_errors == 0
    native_ids = {r["native_id"] for r in rows}
    assert {
        "PRRC_comment_001",
        "PRRC_comment_001_p2",
        "PRRC_comment_002",
        "PRRC_comment_003",
        "PRRC_comment_004",
        "IC_comment_page1_human",
        "IC_comment_page2_member",
    } == native_ids
    assert "IC_comment_walkthrough" not in native_ids

    by_id = {r["native_id"]: r["thread_state"] for r in rows}
    # carol-collab came from reviews page 2, confirming pagination populates verified_members.
    assert json.loads(by_id["PRRC_comment_004"])["resolved_by_class"] == "human"

    gql_calls = [c for c in _read_gh_log(log_path) if c[:2] == ["api", "graphql"]]
    queries_seen = [
        c[c.index("-f") + 1] for c in gql_calls if c[c.index("-f") + 1].startswith("query=")
    ]
    assert f"query={_INITIAL_PR_QUERY}" in queries_seen
    assert f"query={_REVIEWS_PAGE_QUERY}" in queries_seen
    assert f"query={_THREADS_PAGE_QUERY}" in queries_seen
    assert f"query={_THREAD_COMMENTS_PAGE_QUERY}" in queries_seen
    assert f"query={_PR_COMMENTS_PAGE_QUERY}" in queries_seen


def test_fetch_rejects_malicious_cursors_repos_and_control_chars_before_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)

    with pytest.raises(ValueError):
        validate_graphql_var("@/etc/passwd")
    with pytest.raises(ValueError):
        validate_graphql_var("bad\x00cursor")
    with pytest.raises(ValueError):
        validate_graphql_var("bad\ncursor")
    for bad_repo in ("../bad", "acme/..", "-bad/repo", "acme/-bad"):
        with pytest.raises(ValueError):
            validate_repo_slug(bad_repo)

    pr_bad_cursor = _make_pr_payload(
        number=7,
        threads_page_info={"hasNextPage": True, "endCursor": "@/etc/passwd"},
    )
    pr_ctrl_cursor = _make_pr_payload(
        number=8,
        threads_page_info={"hasNextPage": True, "endCursor": "abc\x00def"},
    )
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {
                    "stdout": [
                        _search_item("acme-org/widget-api", 7),
                        _search_item("acme-org/widget-api", 8),
                    ]
                },
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#7": {"stdout": pr_bad_cursor},
                "initial|acme-org/widget-api#8": {"stdout": pr_ctrl_cursor},
            },
        },
    )

    conn = db.connect()
    try:
        with pytest.raises(ValueError):
            ingest_github(conn, config={}, repos=("acme-org/..",))
        assert _read_gh_log(log_path) == []

        with pytest.raises(ValueError):
            ingest_github(conn, config={}, repos=("-bad/widget-api",))
        assert _read_gh_log(log_path) == []

        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    assert stats.pr_errors == 2
    for call in _read_gh_log(log_path):
        assert "@/etc/passwd" not in " ".join(call)
        assert "abc\x00def" not in " ".join(call)


@pytest.mark.parametrize(
    "rl_response",
    [
        {
            "returncode": 0,
            "stdout": {
                "errors": [{"type": "RATE_LIMITED", "message": "API rate limit already exceeded"}]
            },
        },
        {
            "returncode": 1,
            "stdout": {"message": "API rate limit exceeded for user"},
            "stderr": "gh: HTTP 403",
        },
    ],
)
def test_fetch_rate_limit_waits_clamped_and_retries_once(
    rl_response: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    # Set reset 5000s ahead so wait must clamp to 900.0s.
    reset_epoch = int(_FIXED_NOW.timestamp()) + 5000
    good_pr = _make_pr_payload(
        number=11,
        threads=[
            _make_thread(
                "PRRT_rl",
                [
                    _make_comment(
                        "PRRC_rl",
                        "Keep this comment.",
                        author={"__typename": "User", "login": "bob-member"},
                        author_assoc="MEMBER",
                    )
                ],
            )
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "rate_limit_reset": str(reset_epoch),
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 11)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#11": [rl_response, {"stdout": good_pr}],
            },
        },
    )

    sleeps: list[float] = []
    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=sleeps.append,
        )
        count = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    finally:
        conn.close()

    assert sleeps == [900.0]
    assert stats.rate_limit_waits == 1
    assert stats.pr_errors == 0
    assert stats.prs_scanned == 1
    assert count == 1


@pytest.mark.parametrize("stderr", ["HTTP 403 Forbidden", "HTTP 500 Internal Server Error"])
def test_fetch_non_rate_limit_error_skips_pr_and_continues(
    stderr: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    good_pr = _make_pr_payload(
        number=2,
        threads=[
            _make_thread(
                "PRRT_ok",
                [
                    _make_comment(
                        "PRRC_ok",
                        "Valid review feedback.",
                        author={"__typename": "User", "login": "bob-member"},
                        author_assoc="MEMBER",
                        number=2,
                    )
                ],
            )
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {
                    "stdout": [
                        _search_item("acme-org/widget-api", 1),
                        _search_item("acme-org/widget-api", 2),
                    ]
                },
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#1": {"returncode": 1, "stderr": stderr},
                "initial|acme-org/widget-api#2": {"stdout": good_pr},
            },
        },
    )

    sleeps: list[float] = []
    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=sleeps.append,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
        count = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    finally:
        conn.close()

    assert sleeps == []
    assert stats.rate_limit_waits == 0
    assert stats.pr_errors == 1
    assert stats.prs_scanned == 1
    assert count == 1
    assert wm is None


def test_fetch_repeated_end_cursor_cycle_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    initial = _make_pr_payload(
        number=5,
        threads_page_info={"hasNextPage": True, "endCursor": "loop-1"},
    )
    loop_page = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "loop-1"},
                        "nodes": [],
                    }
                }
            }
        }
    }
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 5)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#5": {"stdout": initial},
                "threads_page|acme-org/widget-api#5|loop-1": {"stdout": loop_page},
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    assert stats.pr_errors == 1
    page_calls = [
        c for c in _read_gh_log(log_path) if c[:2] == ["api", "graphql"] and "cursor=loop-1" in c
    ]
    assert len(page_calls) == 1


# ---------------------------------------------------------------------------
# -k clean
# ---------------------------------------------------------------------------


@pytest.mark.timing
def test_clean_coderabbit_complex_body_and_69kb_unclosed_comment_fast() -> None:
    fixtures = _load_fixture("coderabbit_cleaning.json")
    body = fixtures["complex_inline"] + "\n<!--" + ("x" * PRE_SLICE_LIMIT)
    start = time.perf_counter()
    cleaned = clean_comment_body(body)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert elapsed_ms < 100.0
    assert "_Potential issue_ | _Critical_" in cleaned
    assert "Reject negative retry counts before sleeping." in cleaned
    assert "Keep this non-targeted detail note." in cleaned
    assert "assert retries >= 0" in cleaned
    assert "Keep this trailing explanation." in cleaned
    assert "hidden metadata" not in cleaned
    assert "Top prompt instructions." not in cleaned
    assert "Should not close outer prompt early." not in cleaned
    assert "Still inside prompt block." not in cleaned
    assert "Committable suggestion" not in cleaned
    assert "Proposed fix" not in cleaned
    assert "Analysis chain" not in cleaned
    assert "Nested analysis output." not in cleaned
    assert "return max(retries, 0)" not in cleaned
    assert "-sleep(retries)" not in cleaned


def test_clean_unclosed_targeted_details_fails_closed_and_non_targeted_preserved() -> None:
    fixtures = _load_fixture("coderabbit_cleaning.json")
    targeted = clean_comment_body(fixtures["unclosed_targeted"])
    assert "Keep this opening finding." in targeted
    assert "Drop everything from here to EOF" not in targeted
    assert "Trailing text that must be dropped." not in targeted

    non_targeted = clean_comment_body(fixtures["unclosed_non_targeted"])
    assert "Keep this opening finding." in non_targeted
    assert "Keep this non-targeted content too." in non_targeted


def test_clean_skips_walkthrough_conversation_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    fixtures = _load_fixture("coderabbit_cleaning.json")
    cr_author = {"__typename": "Bot", "login": "coderabbitai[bot]"}
    pr = _make_pr_payload(
        number=15,
        pr_comments=[
            _make_comment(
                "IC_wt1",
                fixtures["walkthrough_html_marker"],
                author=cr_author,
                diff_hunk=None,
            ),
            _make_comment(
                "IC_wt2",
                fixtures["walkthrough_text_marker"],
                author=cr_author,
                diff_hunk=None,
            ),
            _make_comment(
                "IC_keep",
                "Human summary note.",
                author={"__typename": "User", "login": "alice"},
                author_assoc="OWNER",
                diff_hunk=None,
            ),
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 15)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#15": {"stdout": pr}},
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rows = conn.execute("SELECT native_id, thread_state FROM events").fetchall()
    finally:
        conn.close()

    assert [r["native_id"] for r in rows] == ["IC_keep"]
    assert rows[0]["thread_state"] is None
    assert stats.comments_skipped == 2


def test_clean_addressed_marker_spoofing_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    fixtures = _load_fixture("coderabbit_cleaning.json")
    cr = {"__typename": "Bot", "login": "coderabbitai[bot]"}
    human = {"__typename": "User", "login": "bob-member"}
    threads = [
        _make_thread(
            "PRRT_spoof_author",
            [
                _make_comment(
                    "c1",
                    fixtures["spoof_non_coderabbit_author"],
                    author=human,
                    author_assoc="MEMBER",
                )
            ],
        ),
        _make_thread(
            "PRRT_spoof_quote",
            [_make_comment("c2", fixtures["spoof_blockquote"], author=cr)],
        ),
        _make_thread(
            "PRRT_spoof_fence",
            [_make_comment("c3", fixtures["spoof_fenced_code"], author=cr)],
        ),
        _make_thread(
            "PRRT_spoof_html",
            [_make_comment("c4", fixtures["spoof_html_comment"], author=cr)],
        ),
        _make_thread(
            "PRRT_spoof_prefix",
            [_make_comment("c5", fixtures["spoof_prefix_login"], author=cr)],
        ),
        _make_thread(
            "PRRT_valid_human",
            [_make_comment("c6", fixtures["valid_addressed_by_owner"], author=cr)],
        ),
        _make_thread(
            "PRRT_valid_bot",
            [_make_comment("c7", fixtures["valid_addressed_by_commit"], author=cr)],
        ),
        _make_thread(
            "PRRT_no_downgrade",
            [
                _make_comment("c8a", fixtures["valid_addressed_by_owner"], author=cr),
                _make_comment("c8b", fixtures["valid_addressed_by_commit"], author=cr),
            ],
        ),
    ]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 16)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#16": {
                    "stdout": _make_pr_payload(number=16, threads=threads)
                }
            },
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        states = {
            r["native_id"]: json.loads(r["thread_state"])
            for r in conn.execute("SELECT native_id, thread_state FROM events").fetchall()
        }
    finally:
        conn.close()

    for cid in ("c1", "c2", "c3", "c4", "c5"):
        assert states[cid]["addressed_marker"] is False
        assert states[cid]["addressed_by_class"] is None

    assert states["c6"]["addressed_marker"] is True
    assert states["c6"]["addressed_by_class"] == "human"
    assert states["c7"]["addressed_marker"] is True
    assert states["c7"]["addressed_by_class"] == "bot"
    assert states["c8a"]["addressed_marker"] is True
    assert states["c8a"]["addressed_by_class"] == "human"
    assert states["c8b"]["addressed_by_class"] == "human"


def test_clean_author_class_precedence_and_resolved_by_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    threads = [
        _make_thread(
            "PRRT_a1",
            [
                _make_comment(
                    "cr_plain",
                    "CodeRabbit plain login.",
                    author={"__typename": "Bot", "login": "coderabbitai"},
                ),
                _make_comment(
                    "cr_bot",
                    "CodeRabbit bot login.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                ),
                _make_comment(
                    "dep_bot",
                    "Dependabot note.",
                    author={"__typename": "Bot", "login": "dependabot[bot]"},
                ),
                _make_comment(
                    "app_bot",
                    "Generic GitHub App note.",
                    author={"__typename": "Bot", "login": "ci-helper"},
                ),
                _make_comment(
                    "owner_c",
                    "Owner comment.",
                    author={"__typename": "User", "login": "Alice"},
                    author_assoc="OWNER",
                ),
                _make_comment(
                    "member_c",
                    "Member comment.",
                    author={"__typename": "User", "login": "bob-member"},
                    author_assoc="MEMBER",
                ),
                _make_comment(
                    "collab_c",
                    "Collaborator comment.",
                    author={"__typename": "User", "login": "carol-collab"},
                    author_assoc="COLLABORATOR",
                ),
                _make_comment(
                    "ext_c",
                    "External comment.",
                    author={"__typename": "User", "login": "outsider"},
                    author_assoc="CONTRIBUTOR",
                ),
                _make_comment(
                    "null_c",
                    "Deleted author comment.",
                    author=None,
                    author_assoc="NONE",
                ),
            ],
            is_resolved=True,
            resolved_by={"__typename": "User", "login": "reviewer-silent"},
        ),
        _make_thread(
            "PRRT_res_author",
            [
                _make_comment(
                    "r_author",
                    "Resolved by PR author without replying.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                )
            ],
            is_resolved=True,
            resolved_by={"__typename": "User", "login": "alice"},
        ),
        _make_thread(
            "PRRT_res_bot",
            [
                _make_comment(
                    "r_bot",
                    "Resolved by bot.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                )
            ],
            is_resolved=True,
            resolved_by={"__typename": "Bot", "login": "coderabbitai[bot]"},
        ),
        _make_thread(
            "PRRT_res_open",
            [
                _make_comment(
                    "r_open",
                    "Unresolved thread.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                )
            ],
            is_resolved=False,
            resolved_by={"__typename": "User", "login": "bob-member"},
        ),
        _make_thread(
            "PRRT_res_ext",
            [
                _make_comment(
                    "r_ext",
                    "Resolved by external user.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                )
            ],
            is_resolved=True,
            resolved_by={"__typename": "User", "login": "outsider"},
        ),
    ]
    pr = _make_pr_payload(
        number=17,
        reviews=[
            {
                "author": {"__typename": "User", "login": "reviewer-silent"},
                "authorAssociation": "MEMBER",
            }
        ],
        threads=threads,
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 17)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#17": {"stdout": pr}},
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rows = {
            r["native_id"]: (r["author_class"], json.loads(r["thread_state"]))
            for r in conn.execute(
                "SELECT native_id, author_class, thread_state FROM events"
            ).fetchall()
        }
    finally:
        conn.close()

    assert rows["cr_plain"][0] == "coderabbit"
    assert rows["cr_bot"][0] == "coderabbit"
    assert rows["dep_bot"][0] == "bot"
    assert rows["app_bot"][0] == "bot"
    assert rows["owner_c"][0] == "owner"
    assert rows["member_c"][0] == "member"
    assert rows["collab_c"][0] == "member"
    assert rows["ext_c"][0] == "unknown"
    assert rows["null_c"][0] == "unknown"

    assert rows["cr_plain"][1]["resolved_by_class"] == "human"
    assert rows["r_author"][1]["resolved_by_class"] == "human"
    assert rows["r_bot"][1]["resolved_by_class"] == "bot"
    assert rows["r_open"][1]["resolved_by_class"] == "unknown"
    assert rows["r_ext"][1]["resolved_by_class"] == "unknown"


# ---------------------------------------------------------------------------
# -k store
# ---------------------------------------------------------------------------


def test_store_event_fields_and_12_key_thread_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_url = "https://github.com/acme-org/widget-api/pull/20"
    pr = _make_pr_payload(
        number=20,
        branch="feat/widget-retry",
        threads=[
            _make_thread(
                "PRRT_s1",
                [
                    _make_comment(
                        "PRRC_s1",
                        "Normalize retry backoff.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        created_at="2026-11-18T08:30:00Z",
                        diff_hunk=(
                            "@@ -4,2 +4,3 @@\n+    retry_ms   =   compute_backoff(  attempt )"
                        ),
                        number=20,
                    )
                ],
                path="src/widgets/retry.py",
                line=5,
            )
        ],
        pr_comments=[
            _make_comment(
                "IC_s1",
                "General PR note.",
                author={"__typename": "User", "login": "bob-member"},
                author_assoc="MEMBER",
                created_at="2026-11-18T09:00:00Z",
                diff_hunk=None,
                number=20,
            )
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 20)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#20": {"stdout": pr}},
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rows = {r["native_id"]: dict(r) for r in conn.execute("SELECT * FROM events").fetchall()}
    finally:
        conn.close()

    tc = rows["PRRC_s1"]
    assert tc["source"] == "github"
    assert tc["kind"] == "review_comment"
    assert tc["session_id"] == pr_url
    assert tc["pr_url"] == pr_url
    assert tc["repo"] == "acme-org/widget-api"
    assert tc["branch"] == "feat/widget-retry"
    assert tc["ts"] == "2026-11-18T08:30:00Z"
    assert tc["author"] == "coderabbitai[bot]"
    assert tc["author_class"] == "coderabbit"
    state = json.loads(tc["thread_state"])
    assert set(state.keys()) == _EXPECTED_THREAD_STATE_KEYS
    assert state["anchor"] == "retry_ms = compute_backoff( attempt )"
    assert state["path"] == "src/widgets/retry.py"
    assert state["line"] == 5
    assert state["anchor_gone_at_merge"] is None

    pc = rows["IC_s1"]
    assert pc["source"] == "github"
    assert pc["kind"] == "review_comment"
    assert pc["session_id"] == pr_url
    assert pc["thread_state"] is None


def test_store_merged_pr_anchor_checks_and_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    threads = [
        _make_thread(
            "PRRT_absent",
            [
                _make_comment(
                    "c_absent",
                    "Remove old helper call.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                    diff_hunk="@@ -1,2 +1,2 @@\n+    return old_helper()",
                )
            ],
            path="src/widgets/cached.py",
        ),
        _make_thread(
            "PRRT_cached_present",
            [
                _make_comment(
                    "c_present",
                    "Line still present with indentation.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                    diff_hunk="@@ -2,2 +2,2 @@\n+return new_helper()",
                )
            ],
            path="src/widgets/cached.py",
        ),
        _make_thread(
            "PRRT_404",
            [
                _make_comment(
                    "c_404",
                    "File deleted at merge.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                    diff_hunk="@@ -1,1 +1,1 @@\n+    obsolete_fn()",
                )
            ],
            path="src/widgets/deleted.py",
        ),
        _make_thread(
            "PRRT_500",
            [
                _make_comment(
                    "c_500",
                    "Server error during check.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                    diff_hunk="@@ -1,1 +1,1 @@\n+    maybe_fn()",
                )
            ],
            path="src/widgets/err500.py",
        ),
        _make_thread(
            "PRRT_403",
            [
                _make_comment(
                    "c_403",
                    "Permission error during check.",
                    author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                    diff_hunk="@@ -1,1 +1,1 @@\n+    restricted_fn()",
                )
            ],
            path="src/widgets/err403.py",
        ),
    ]
    pr = _make_pr_payload(
        number=21,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=threads,
    )
    prefix = "repos/acme-org/widget-api/contents/"
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 21)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#21": {"stdout": pr}},
            "rest": {
                f"{prefix}src/widgets/cached.py?ref={_MERGE_SHA_1}": _http_response(
                    200, "OK", "def run():\n        return new_helper()\n"
                ),
                f"{prefix}src/widgets/deleted.py?ref={_MERGE_SHA_1}": _http_response(
                    404, "Not Found", "{}", content_type="application/json"
                ),
                f"{prefix}src/widgets/err500.py?ref={_MERGE_SHA_1}": _http_response(
                    500, "Internal Server Error", "oops"
                ),
                f"{prefix}src/widgets/err403.py?ref={_MERGE_SHA_1}": _http_response(
                    403, "Forbidden", "denied"
                ),
            },
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        states = {
            r["native_id"]: json.loads(r["thread_state"])
            for r in conn.execute("SELECT native_id, thread_state FROM events").fetchall()
        }
    finally:
        conn.close()

    assert states["c_absent"]["anchor_gone_at_merge"] is True
    assert states["c_present"]["anchor_gone_at_merge"] is False
    assert states["c_404"]["anchor_gone_at_merge"] is True
    assert states["c_500"]["anchor_gone_at_merge"] is None
    assert states["c_403"]["anchor_gone_at_merge"] is None

    cached_fetches = [
        c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"] and "cached.py" in c[-1]
    ]
    assert len(cached_fetches) == 1


def test_store_rest_rate_limit_403_waits_and_retries_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=22,
        merged=True,
        merge_commit=_MERGE_SHA_2,
        threads=[
            _make_thread(
                "PRRT_rest_rl",
                [
                    _make_comment(
                        "c_rest_rl",
                        "Check REST retry.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,1 +1,1 @@\n+    return keep_me()",
                    )
                ],
                path="src/widgets/rl.py",
            )
        ],
    )
    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/rl.py?ref={_MERGE_SHA_2}"
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 22)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#22": {"stdout": pr}},
            "rest": {
                endpoint: [
                    _http_response(
                        403,
                        "Forbidden",
                        "rate limit exceeded",
                        extra_headers={
                            "x-ratelimit-remaining": "0",
                            "retry-after": "1200",
                        },
                    ),
                    _http_response(200, "OK", "def f():\n    return keep_me()\n"),
                ]
            },
        },
    )

    sleeps: list[float] = []
    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=sleeps.append,
        )
        state = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_rest_rl'"
            ).fetchone()["thread_state"]
        )
    finally:
        conn.close()

    assert sleeps == [900.0]
    assert stats.rate_limit_waits == 1
    assert state["anchor_gone_at_merge"] is False


def test_store_entropy_dropped_diff_hunk_anchor_stores_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    token = _build_runtime_high_entropy_token()
    assert redact_event(token).action == "drop"

    pr = _make_pr_payload(
        number=23,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_ent",
                [
                    _make_comment(
                        "c_ent",
                        "Avoid hardcoding values.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk=f"@@ -1,1 +1,1 @@\n+val = '{token}'",
                    )
                ],
                path="src/widgets/cfg.py",
            )
        ],
    )
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 23)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#23": {"stdout": pr}},
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        state = json.loads(
            conn.execute("SELECT thread_state FROM events WHERE native_id = 'c_ent'").fetchone()[
                "thread_state"
            ]
        )
    finally:
        conn.close()

    assert state["anchor"] is None
    assert state["anchor_gone_at_merge"] is None
    rest_calls = [c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"]]
    assert rest_calls == []


def test_store_reingest_updates_edited_text_and_thread_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_v1 = _make_pr_payload(
        number=24,
        merged=False,
        threads=[
            _make_thread(
                "PRRT_re",
                [
                    _make_comment(
                        "c_re",
                        "Original feedback body.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,1 +1,1 @@\n+    old_call()",
                    )
                ],
                is_resolved=False,
                path="src/widgets/re.py",
            )
        ],
    )
    pr_v2 = copy.deepcopy(pr_v1)
    pr_node = pr_v2["data"]["repository"]["pullRequest"]
    pr_node["merged"] = True
    pr_node["state"] = "MERGED"
    pr_node["mergeCommit"] = {"oid": _MERGE_SHA_1}
    thread_node = pr_node["reviewThreads"]["nodes"][0]
    thread_node["isResolved"] = True
    thread_node["resolvedBy"] = {"__typename": "User", "login": "bob-member"}
    thread_node["comments"]["nodes"][0]["body"] = "Edited feedback body."
    pr_node["reviews"]["nodes"] = [
        {"author": {"__typename": "User", "login": "bob-member"}, "authorAssociation": "MEMBER"}
    ]

    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 24)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#24": [{"stdout": pr_v1}, {"stdout": pr_v2}],
            },
            "rest": {
                f"repos/acme-org/widget-api/contents/src/widgets/re.py?ref={_MERGE_SHA_1}": (
                    _http_response(404, "Not Found", "{}", content_type="application/json")
                ),
            },
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        before = dict(conn.execute("SELECT text, ingested_at, thread_state FROM events").fetchone())
        assert json.loads(before["thread_state"])["isResolved"] is False

        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rows = conn.execute("SELECT text, ingested_at, thread_state FROM events").fetchall()
    finally:
        conn.close()

    assert len(rows) == 1
    after = dict(rows[0])
    assert before["text"] == "Original feedback body."
    assert after["text"] == "Edited feedback body."
    assert after["ingested_at"] == before["ingested_at"]
    after_state = json.loads(after["thread_state"])
    assert after_state["isResolved"] is True
    assert after_state["resolved_by_class"] == "human"
    assert after_state["merged"] is True
    assert after_state["anchor_gone_at_merge"] is True


def _seed_label_and_batches(conn: sqlite3.Connection, event_id: str) -> None:
    """Label the event and reference it from in-flight and collected batches."""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO event_labels (event_id, label, prompt_version, labeled_at) "
            "VALUES (?, 'correction', 'v1', '2026-11-19T11:00:00Z')",
            (event_id,),
        )
        for batch_id, stage, status in (
            ("b-live", "label", "submitted"),
            ("b-ended", "label", "ended"),
            ("b-synth", "synthesize", "submitted"),
            ("b-done", "label", "collected"),
        ):
            conn.execute(
                "INSERT INTO classify_batches "
                "(batch_id, stage, model, prompt_version, submitted_at, status) "
                "VALUES (?, ?, 'm', 'v1', '2026-11-19T11:00:00Z', ?)",
                (batch_id, stage, status),
            )
            conn.execute(
                "INSERT INTO classify_requests (batch_id, custom_id, item_ids) VALUES (?, 'r', ?)",
                (batch_id, json.dumps([event_id, "ev-other"])),
            )


def _reingest_with_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conn: sqlite3.Connection,
    *,
    in_thread: bool,
    body: str,
    is_resolved: bool = False,
) -> GitHubIngestStats:
    comment = _make_comment(
        "c_edit", body, author={"__typename": "Bot", "login": "coderabbitai[bot]"}
    )
    pr = _make_pr_payload(
        number=26,
        threads=[_make_thread("PRRT_edit", [comment], is_resolved=is_resolved)]
        if in_thread
        else [],
        pr_comments=[] if in_thread else [comment],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 26)]},
            },
            "graphql": {"initial|acme-org/widget-api#26": {"stdout": pr}},
        },
    )
    return ingest_github(
        conn,
        config={"github_orgs": ["acme-org"]},
        now_fn=lambda: _FIXED_NOW,
        sleep_fn=lambda _s: None,
    )


def _label_state(conn: sqlite3.Connection) -> tuple[int, dict[str, list[str]]]:
    labels = conn.execute("SELECT COUNT(*) FROM event_labels").fetchone()[0]
    rows = conn.execute("SELECT batch_id, item_ids FROM classify_requests").fetchall()
    return labels, {r["batch_id"]: json.loads(r["item_ids"]) for r in rows}


@pytest.mark.parametrize("in_thread", [True, False])
@pytest.mark.parametrize(
    ("case", "expected_text", "counter"),
    [
        ("edited", "Edited feedback.", "comments_kept"),
        ("empty", "", "comments_dropped"),
        ("html_only", "", "comments_dropped"),
        ("redaction_drop", "", "comments_dropped"),
    ],
)
def test_store_reingest_edited_comment_replaces_text_and_discards_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_thread: bool,
    case: str,
    expected_text: str,
    counter: str,
) -> None:
    _setup_store(tmp_path, monkeypatch)
    body = {
        "edited": "Edited feedback.",
        "empty": "",
        "html_only": "<!-- nothing left -->",
        "redaction_drop": _build_runtime_high_entropy_token(),
    }[case]
    conn = db.connect()
    try:
        _reingest_with_body(
            tmp_path, monkeypatch, conn, in_thread=in_thread, body="Original feedback."
        )
        before = dict(conn.execute("SELECT * FROM events").fetchone())
        event_id = before["event_id"]
        _seed_label_and_batches(conn, event_id)

        stats = _reingest_with_body(tmp_path, monkeypatch, conn, in_thread=in_thread, body=body)

        (row,) = conn.execute("SELECT * FROM events").fetchall()
        assert row["text"] == expected_text
        assert row["text_sha256"] == hashlib.sha256(expected_text.encode()).hexdigest()
        assert row["ts"] == before["ts"]
        assert getattr(stats, counter) == 1
        assert stats.dropped_by_redaction == int(case == "redaction_drop")
        assert _label_state(conn) == (
            0,
            {
                "b-live": ["ev-other"],
                "b-ended": ["ev-other"],
                "b-synth": ["ev-other"],
                "b-done": [event_id, "ev-other"],
            },
        )

        # The edit is applied once: another run with the same body changes nothing.
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO event_labels (event_id, label, prompt_version, labeled_at) "
                "VALUES (?, 'noise', 'v1', '2026-11-20T11:00:00Z')",
                (event_id,),
            )
        _reingest_with_body(tmp_path, monkeypatch, conn, in_thread=in_thread, body=body)
        assert _label_state(conn)[0] == 1
    finally:
        conn.close()


def test_store_reingest_comment_edited_into_walkthrough_clears_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    walkthrough = f"{_WALKTHROUGH_MARKERS[0]}\nGenerated summary."
    conn = db.connect()
    try:
        for body in ("Original feedback.", walkthrough):
            _reingest_with_body(tmp_path, monkeypatch, conn, in_thread=False, body=body)
        assert [r["text"] for r in conn.execute("SELECT text FROM events")] == [""]
    finally:
        conn.close()


@pytest.mark.parametrize("in_thread", [True, False])
def test_store_reingest_unchanged_text_keeps_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_thread: bool
) -> None:
    _setup_store(tmp_path, monkeypatch)
    conn = db.connect()
    try:
        _reingest_with_body(
            tmp_path, monkeypatch, conn, in_thread=in_thread, body="Original feedback."
        )
        event_id = conn.execute("SELECT event_id FROM events").fetchone()[0]
        _seed_label_and_batches(conn, event_id)
        # A whitespace-only difference has the same text_sha256.
        stats = _reingest_with_body(
            tmp_path,
            monkeypatch,
            conn,
            in_thread=in_thread,
            body="Original  feedback.",
            is_resolved=True,
        )
        row = conn.execute("SELECT text, thread_state FROM events").fetchone()
        assert row["text"] == "Original feedback."
        assert stats.comments_skipped == 1
        labels, batches = _label_state(conn)
        assert labels == 1
        assert batches["b-live"] == [event_id, "ev-other"]
        if in_thread:
            assert json.loads(row["thread_state"])["isResolved"] is True
    finally:
        conn.close()


@pytest.mark.parametrize("in_thread", [True, False])
@pytest.mark.parametrize("body", ["Edited GitHub copy.", ""])
def test_store_reingest_edited_alias_keeps_other_source_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_thread: bool, body: str
) -> None:
    _setup_store(tmp_path, monkeypatch)
    conn = db.connect()
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "cc-26",
                    "author_class": "owner",
                    "kind": "prompt",
                    "text": "Session copy.",
                },
            )
            event_id = conn.execute("SELECT event_id FROM events").fetchone()[0]
            conn.execute(
                "INSERT INTO event_aliases (source, native_id, event_id) "
                "VALUES ('github', 'c_edit', ?)",
                (event_id,),
            )
        _seed_label_and_batches(conn, event_id)

        _reingest_with_body(
            tmp_path, monkeypatch, conn, in_thread=in_thread, body=body, is_resolved=True
        )

        (row,) = conn.execute("SELECT source, text, thread_state FROM events").fetchall()
        assert (row["source"], row["text"]) == ("claude_code", "Session copy.")
        labels, batches = _label_state(conn)
        assert labels == 1
        assert batches["b-live"] == [event_id, "ev-other"]
        if in_thread:
            assert json.loads(row["thread_state"])["isResolved"] is True
    finally:
        conn.close()


def test_store_github_events_never_merged_with_other_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_url = "https://github.com/acme-org/widget-api/pull/25"
    shared_text = "Always validate widget bounds before indexing."
    shared_ts = "2026-11-19T10:00:00Z"

    conn = db.connect()
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "claude_code",
                    "native_id": "cc-25",
                    "session_id": pr_url,
                    "ts": shared_ts,
                    "repo": "acme-org/widget-api",
                    "author_class": "owner",
                    "kind": "prompt",
                    "text": shared_text,
                },
            )
    finally:
        conn.close()

    pr = _make_pr_payload(
        number=25,
        threads=[
            _make_thread(
                "PRRT_nomerge",
                [
                    _make_comment(
                        "c_nomerge",
                        shared_text,
                        author={"__typename": "User", "login": "alice"},
                        author_assoc="OWNER",
                        created_at=shared_ts,
                        number=25,
                    )
                ],
            )
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 25)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#25": {"stdout": pr}},
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        sources = sorted(r["source"] for r in conn.execute("SELECT source FROM events").fetchall())
        alias_count = conn.execute("SELECT COUNT(*) AS n FROM event_aliases").fetchone()["n"]
    finally:
        conn.close()

    assert stats.merged == 0
    assert stats.comments_kept == 1
    assert sources == ["claude_code", "github"]
    assert alias_count == 0


# ---------------------------------------------------------------------------
# Rate limits, watermarks, anchor preservation, CLI, and _run_gh
# ---------------------------------------------------------------------------


def test_find_cli_org_and_repo_mutually_exclusive_exit_2() -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["ingest", "github", "--org", "acme-org", "--repo", "acme-org/widget-api"])
    assert exc_info.value.code == 2


def test_rest_rate_limit_header_wait_variants() -> None:
    def _now() -> datetime:
        return _FIXED_NOW

    reset_epoch = int(_FIXED_NOW.timestamp()) + 120

    # HTTP 403 with x-ratelimit-reset (no retry-after)
    assert (
        _compute_header_wait(
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset_epoch)},
            _now,
        )
        == 120.0
    )

    # HTTP-date retry-after
    assert (
        _compute_header_wait(
            {"retry-after": "Fri, 20 Nov 2026 12:03:00 GMT"},
            _now,
        )
        == 180.0
    )

    # Unparseable retry-after falls through to x-ratelimit-reset
    assert (
        _compute_header_wait(
            {"retry-after": "not-a-valid-date", "x-ratelimit-reset": str(reset_epoch)},
            _now,
        )
        == 120.0
    )

    # Unparseable retry-after with no reset returns None
    assert _compute_header_wait({"retry-after": "garbage"}, _now) is None


def test_graphql_rate_limit_retry_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    reset_epoch = int(_FIXED_NOW.timestamp()) + 60
    rl_err = {
        "returncode": 0,
        "stdout": {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
    }
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "rate_limit_reset": str(reset_epoch),
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 77)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#77": [rl_err, rl_err],
            },
        },
    )

    sleeps: list[float] = []
    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=sleeps.append,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert sleeps == [60.0]
    assert stats.rate_limit_waits == 1
    assert stats.pr_errors == 1
    assert stats.prs_scanned == 0
    assert wm is None


def test_api_user_failure_increments_pr_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": {"returncode": 1, "stderr": "authentication required"},
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
    finally:
        conn.close()

    assert stats.pr_errors == 1
    assert stats.prs_scanned == 0


def test_malformed_watermark_recovers_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_store(tmp_path, monkeypatch)
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": []},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
        },
    )

    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('github_watermark:acme-org', 'not-a-date')"
            )
        capsys.readouterr()
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    err = capsys.readouterr().err
    assert "ignoring malformed watermark" in err
    assert wm is not None
    assert wm["value"] == "2026-11-19"
    search_calls = [c for c in _read_gh_log(log_path) if c[:2] == ["search", "prs"]]
    assert all("--updated" not in c for c in search_calls)


def test_run_gh_timeout_and_stdout_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir()
    gh_path = bin_dir / "gh"
    gh_path.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "if sys.argv[1:] == ['sleep']:\n"
        "    time.sleep(5)\n"
        "elif sys.argv[1:] == ['big']:\n"
        "    sys.stdout.write('x' * 1024)\n"
        "    sys.stdout.flush()\n"
        "elif sys.argv[1:] == ['big_err']:\n"
        "    sys.stderr.write('e' * 1024)\n"
        "    sys.stderr.flush()\n",
        encoding="utf-8",
    )
    os.chmod(gh_path, stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    timeout_res = _run_gh(["sleep"], timeout=0.1)
    assert timeout_res.error is not None
    assert "timed out" in timeout_res.error
    assert timeout_res.stdout == ""
    assert timeout_res.stderr == ""

    cap_res = _run_gh(["big"], timeout=5.0, max_stdout_bytes=100)
    assert cap_res.error is not None
    assert "exceeded" in cap_res.error
    assert cap_res.stdout == ""
    assert cap_res.stderr == ""

    err_cap_res = _run_gh(["big_err"], timeout=5.0, max_stderr_bytes=100)
    assert err_cap_res.error is not None
    assert "stderr exceeded" in err_cap_res.error
    assert err_cap_res.stdout == ""
    assert err_cap_res.stderr == ""


def test_transient_anchor_error_blocks_watermark_and_preserves_verified_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=30,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_anchor_err",
                [
                    _make_comment(
                        "c_anchor_err",
                        "Check anchor preservation.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,1 +1,1 @@\n+    removed_line()",
                        number=30,
                    )
                ],
                path="src/widgets/anchor.py",
            )
        ],
    )
    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/anchor.py?ref={_MERGE_SHA_1}"
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 30)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#30": {"stdout": pr}},
            "rest": {
                endpoint: [
                    _http_response(500, "Internal Server Error", "transient"),
                    _http_response(404, "Not Found", "{}", content_type="application/json"),
                    _http_response(500, "Internal Server Error", "transient again"),
                ]
            },
        },
    )

    conn = db.connect()
    try:
        # 1. Transient REST 500 blocks watermark advancement and leaves anchor_gone_at_merge=None
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm1 = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
        st1 = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_anchor_err'"
            ).fetchone()["thread_state"]
        )
        assert wm1 is None
        assert st1["anchor_gone_at_merge"] is None

        # 2. Successful 404 sets anchor_gone_at_merge=True and advances watermark
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm2 = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
        st2 = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_anchor_err'"
            ).fetchone()["thread_state"]
        )
        assert wm2 is not None and wm2["value"] == "2026-11-19"
        assert st2["anchor_gone_at_merge"] is True

        # 3. Re-ingest reuses persisted anchor_gone_at_merge=True without hitting REST 500
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        st3 = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_anchor_err'"
            ).fetchone()["thread_state"]
        )
        assert st3["anchor_gone_at_merge"] is True
        preserved = json.loads(
            _preserve_existing_anchor_state(
                conn,
                "github",
                "c_anchor_err",
                json.dumps({**st3, "anchor_gone_at_merge": None}, separators=(",", ":")),
            )
        )
        assert preserved["anchor_gone_at_merge"] is True
    finally:
        conn.close()


def test_truncation_blocks_watermark_advancement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    items = [_search_item("acme-org/widget-api", 42) for _ in range(1000)]
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": items},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#42": {"stdout": _make_pr_payload(number=42)},
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert stats.truncation_warnings == 1
    assert wm is None


def test_watermark_monotonic_never_regresses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": []},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
        },
    )

    conn = db.connect()
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('github_watermark:acme-org', '2026-12-01')"
            )
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert wm is not None
    assert wm["value"] == "2026-12-01"


def test_store_reingest_merged_pr_skips_redundant_anchor_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr_v1 = _make_pr_payload(
        number=55,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_cached_reingest",
                [
                    _make_comment(
                        "c_cached_reingest",
                        "Avoid bare except blocks.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,1 +1,1 @@\n+    except:",
                        number=55,
                    )
                ],
                path="src/widgets/cached.py",
                is_resolved=False,
            )
        ],
    )
    pr_v2 = copy.deepcopy(pr_v1)
    pr_v2["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["isResolved"] = True
    pr_v2["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["resolvedBy"] = {
        "__typename": "User",
        "login": "alice",
    }

    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/cached.py?ref={_MERGE_SHA_1}"
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 55)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {
                "initial|acme-org/widget-api#55": [{"stdout": pr_v1}, {"stdout": pr_v2}],
            },
            "rest": {
                endpoint: _http_response(404, "Not Found", "{}", content_type="application/json"),
            },
        },
    )

    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rest_after_first = [c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"]]
        assert len(rest_after_first) == 1

        # Second ingest of the same merged PR must reuse persisted bool anchor_gone_at_merge
        # without issuing any additional REST file fetches, while still updating isResolved.
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        rest_after_second = [c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"]]
        assert len(rest_after_second) == 1
        st = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_cached_reingest'"
            ).fetchone()["thread_state"]
        )
        assert st["anchor_gone_at_merge"] is True
        assert st["isResolved"] is True
        assert st["resolved_by_class"] == "human"
    finally:
        conn.close()


def test_paginate_connection_max_pages_cap() -> None:
    calls = 0

    def _next_page(_cursor: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "nodes": [{"id": f"n{calls}"}],
            "pageInfo": {"hasNextPage": True, "endCursor": f"c{calls}"},
        }

    with pytest.raises(_PrFetchError, match=rf"exceeded max pagination pages \({_MAX_PAGES}\)"):
        _paginate_connection(
            initial_conn={
                "nodes": [{"id": "n0"}],
                "pageInfo": {"hasNextPage": True, "endCursor": "c0"},
            },
            fetch_page=_next_page,
            label="reviewThreads",
        )
    assert calls == _MAX_PAGES - 1


def test_paginate_connection_missing_end_cursor() -> None:
    def _should_not_call(_cursor: str) -> dict[str, Any]:
        raise AssertionError("fetch_page should not be called when endCursor is missing")

    with pytest.raises(_PrFetchError, match="missing endCursor with hasNextPage=true"):
        _paginate_connection(
            initial_conn={
                "nodes": [{"id": "n0"}],
                "pageInfo": {"hasNextPage": True, "endCursor": None},
            },
            fetch_page=_should_not_call,
            label="comments",
        )


@pytest.mark.parametrize(
    "search_stdout",
    [
        "{not-json",
        {"items": []},
        [
            {
                "url": "https://github.com/acme-org/widget-api/pull/1",
                "repository": {"nameWithOwner": "acme-org/widget-api"},
                "number": "1",
            }
        ],
        [
            {
                "url": "https://github.com/acme-org/widget-api/pull/1",
                "repository": {"nameWithOwner": "../evil"},
                "number": 1,
            }
        ],
    ],
)
def test_search_prs_malformed_and_invalid_items_block_watermark(
    search_stdout: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_store(tmp_path, monkeypatch)
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": search_stdout},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
        },
    )

    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert stats.prs_scanned == 0
    assert wm is None
    assert not [c for c in _read_gh_log(log_path) if c[:2] == ["api", "graphql"]]


@pytest.mark.parametrize(
    ("stored_state", "expected"),
    [
        (
            json.dumps(
                {
                    "merged": True,
                    "mergeCommit": _MERGE_SHA_1,
                    "path": "src/a.py",
                    "anchor": "x = 1",
                    "anchor_gone_at_merge": False,
                }
            ),
            False,
        ),
        (
            json.dumps(
                {
                    "merged": True,
                    "mergeCommit": _MERGE_SHA_2,
                    "path": "src/a.py",
                    "anchor": "x = 1",
                    "anchor_gone_at_merge": True,
                }
            ),
            None,
        ),
        (
            json.dumps(
                {
                    "merged": True,
                    "mergeCommit": _MERGE_SHA_1,
                    "path": "src/other.py",
                    "anchor": "x = 1",
                    "anchor_gone_at_merge": True,
                }
            ),
            None,
        ),
        (
            json.dumps(
                {
                    "merged": True,
                    "mergeCommit": _MERGE_SHA_1,
                    "path": "src/a.py",
                    "anchor": "x = 2",
                    "anchor_gone_at_merge": True,
                }
            ),
            None,
        ),
        (
            json.dumps(
                {
                    "merged": True,
                    "mergeCommit": _MERGE_SHA_1,
                    "path": "src/a.py",
                    "anchor": "x = 1",
                    "anchor_gone_at_merge": None,
                }
            ),
            None,
        ),
        (
            json.dumps(
                {
                    "merged": False,
                    "mergeCommit": _MERGE_SHA_1,
                    "path": "src/a.py",
                    "anchor": "x = 1",
                    "anchor_gone_at_merge": True,
                }
            ),
            None,
        ),
        ("{bad-json", None),
    ],
)
def test_lookup_persisted_anchor_state_edge_cases(
    stored_state: str,
    expected: bool | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_store(tmp_path, monkeypatch)
    conn = db.connect()
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "github",
                    "native_id": "c_edge_1",
                    "session_id": "https://github.com/acme-org/widget-api/pull/99",
                    "ts": "2026-11-19T10:00:00Z",
                    "repo": "acme-org/widget-api",
                    "branch": "main",
                    "pr_url": "https://github.com/acme-org/widget-api/pull/99",
                    "author": "alice",
                    "author_class": "owner",
                    "kind": "review_comment",
                    "text": "Check edge case",
                    "thread_state": stored_state,
                },
            )
        got = _lookup_persisted_anchor_state(
            conn,
            [{"id": "c_missing"}, {"id": "c_edge_1"}],
            merge_commit=_MERGE_SHA_1,
            path="src/a.py",
            anchor="x = 1",
        )
        assert got is expected
    finally:
        conn.close()


def test_store_reingest_merged_pr_reuses_false_anchor_without_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=56,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_false_reingest",
                [
                    _make_comment(
                        "c_false_reingest",
                        "Line still present after merge.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,1 +1,1 @@\n+    kept_line()",
                        number=56,
                    )
                ],
                path="src/widgets/kept.py",
            )
        ],
    )
    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/kept.py?ref={_MERGE_SHA_1}"
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 56)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#56": {"stdout": pr}},
            "rest": {
                endpoint: _http_response(200, "OK", "def f():\n    kept_line()\n"),
            },
        },
    )
    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        assert len([c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"]]) == 1
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        assert len([c for c in _read_gh_log(log_path) if c[:2] == ["api", "-i"]]) == 1
        st = json.loads(
            conn.execute(
                "SELECT thread_state FROM events WHERE native_id = 'c_false_reingest'"
            ).fetchone()["thread_state"]
        )
        assert st["anchor_gone_at_merge"] is False
    finally:
        conn.close()


def test_extract_diff_hunk_anchor_skips_trailing_blank_added_line() -> None:
    hunk = "@@ -1,2 +1,4 @@\n def f():\n+    return compute()\n+   \n+"
    assert _extract_diff_hunk_anchor(hunk) == "return compute()"


@pytest.mark.parametrize(
    ("hunk", "expected"),
    [
        ("@@ -1,2 +1,3 @@\n+    unrelated()\n     return target()", "return target()"),
        ("@@ -1,1 +1,2 @@\n     keep()\n+    added()", "added()"),
        # A deleted line has no counterpart in the merged file, so it cannot be an anchor.
        ("@@ -1,2 +1,2 @@\n+    unrelated()\n-    deleted()", None),
        # A blank context line has no usable anchor; never borrow a neighbouring line.
        ("@@ -1,1 +1,2 @@\n+    unrelated()\n ", None),
        ("@@ -1,1 +1,3 @@\n+    unrelated()\n \n+", None),
        ("@@ -1,1 +1,2 @@\n     keep()\n+", None),
        ("@@ -1,1 +1,1 @@\n+    added()\n\\ No newline at end of file", "added()"),
    ],
)
def test_extract_diff_hunk_anchor_uses_commented_line(hunk: str, expected: str | None) -> None:
    assert _extract_diff_hunk_anchor(hunk) == expected


def test_store_context_line_comment_survives_unrelated_added_line_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=57,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_context",
                [
                    _make_comment(
                        "c_context",
                        "This return value is wrong.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,2 +1,3 @@\n+    unrelated()\n     return target()",
                    )
                ],
                path="src/widgets/context.py",
            )
        ],
    )
    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/context.py?ref={_MERGE_SHA_1}"
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 57)]},
            },
            "graphql": {"initial|acme-org/widget-api#57": {"stdout": pr}},
            "rest": {endpoint: _http_response(200, "OK", "def f():\n    return target()\n")},
        },
    )
    conn = db.connect()
    try:
        ingest_github(conn, config={"github_orgs": ["acme-org"]}, now_fn=lambda: _FIXED_NOW)
        state = json.loads(conn.execute("SELECT thread_state FROM events").fetchone()[0])
    finally:
        conn.close()

    assert state["anchor"] == "return target()"
    assert state["anchor_gone_at_merge"] is False


def test_transient_error_does_not_copy_result_from_different_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=59,
        merged=True,
        merge_commit=_MERGE_SHA_1,
        threads=[
            _make_thread(
                "PRRT_upgrade",
                [
                    _make_comment(
                        "c_upgrade",
                        "This return value is wrong.",
                        author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                        diff_hunk="@@ -1,2 +1,3 @@\n+    unrelated()\n     return target()",
                    )
                ],
                path="src/widgets/up.py",
            )
        ],
    )
    endpoint = f"repos/acme-org/widget-api/contents/src/widgets/up.py?ref={_MERGE_SHA_1}"
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 59)]},
            },
            "graphql": {"initial|acme-org/widget-api#59": {"stdout": pr}},
            "rest": {
                endpoint: [
                    _http_response(500, "Internal Server Error", "transient"),
                    _http_response(200, "OK", "def f():\n    return target()\n"),
                ]
            },
        },
    )
    old_state = {
        "path": "src/widgets/up.py",
        "anchor": "unrelated()",
        "merged": True,
        "mergeCommit": _MERGE_SHA_1,
        "anchor_gone_at_merge": True,
    }
    results: list[bool | None] = []
    conn = db.connect()
    try:
        with db.transaction(conn):
            ingest_event(
                conn,
                {
                    "source": "github",
                    "native_id": "c_upgrade",
                    "kind": "review_comment",
                    "text": "This return value is wrong.",
                    "thread_state": json.dumps(old_state),
                },
            )
        for _ in range(2):
            ingest_github(conn, config={"github_orgs": ["acme-org"]}, now_fn=lambda: _FIXED_NOW)
            row = conn.execute("SELECT thread_state FROM events").fetchone()
            results.append(json.loads(row["thread_state"])["anchor_gone_at_merge"])
    finally:
        conn.close()

    assert results == [None, False]


@pytest.mark.parametrize(
    ("bad_items", "expected_code", "expected_errors"),
    [
        ([_search_item("acme-org/widget-api", 0)], 1, 3),
        ([_search_item("bad slug", 1)], 1, 3),
        ([_search_item("acme-org/widget-api", 0), _search_item("acme-org/widget-api", 60)], 0, 0),
    ],
)
def test_find_cli_explicit_repo_rejected_results(
    bad_items: list[dict[str, Any]],
    expected_code: int,
    expected_errors: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_store(tmp_path, monkeypatch)
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "searches": {"acme-org/widget-api": {"stdout": bad_items}},
            "graphql": {"initial": {"stdout": _make_pr_payload(number=60)}},
        },
    )
    code = cli.main(["ingest", "github", "--repo", "acme-org/widget-api"])

    assert code == expected_code
    assert f"search_errors={expected_errors}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("ok_searches", "expected_code", "expected_errors"),
    [
        ((), 1, 6),
        (("acme-org/widget-api|--author",), 0, 5),
        (("acme-org/other|--reviewed-by",), 0, 5),
    ],
)
def test_find_cli_explicit_repo_search_failures(
    ok_searches: tuple[str, ...],
    expected_code: int,
    expected_errors: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_store(tmp_path, monkeypatch)
    failure = {"returncode": 1, "stderr": "HTTP 502"}
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "searches": {
                "acme-org/widget-api": failure,
                "acme-org/other": failure,
                **{key: {"stdout": []} for key in ok_searches},
            },
        },
    )

    code = cli.main(
        ["ingest", "github", "--repo", "acme-org/widget-api", "--repo", "acme-org/other"]
    )

    captured = capsys.readouterr()
    assert code == expected_code
    assert f"search_errors={expected_errors}" in captured.out
    assert ("no GitHub search succeeded" in captured.err) is (expected_code == 1)


@pytest.mark.parametrize(
    ("gh_config", "target", "expected_code"),
    [
        ({"searches": {"acme-org/widget-api": {"stdout": "not json"}}}, "--repo", 1),
        ({"searches": {"acme-org/widget-api": {"stdout": {}}}}, "--repo", 1),
        ({"login": {"returncode": 1, "stderr": "authentication required"}}, "--repo", 1),
        ({"searches": {"acme-org": {"returncode": 1, "stderr": "HTTP 502"}}}, "--org", 0),
    ],
    ids=["invalid-json", "non-list-json", "login-failed", "org-scope"],
)
def test_find_cli_exit_code_when_no_search_succeeds(
    gh_config: dict[str, Any],
    target: str,
    expected_code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_store(tmp_path, monkeypatch)
    _install_fake_gh(tmp_path, monkeypatch, gh_config)
    value = "acme-org/widget-api" if target == "--repo" else "acme-org"

    assert cli.main(["ingest", "github", target, value]) == expected_code
    assert ("no GitHub search succeeded" in capsys.readouterr().err) is (expected_code == 1)


def test_search_prs_rate_limit_waits_and_retries_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    reset_ts = int(_FIXED_NOW.timestamp()) + 30
    log_path = _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": [
                    {
                        "returncode": 1,
                        "stderr": "gh: API rate limit exceeded for user (HTTP 403)",
                    },
                    {"stdout": [_search_item("acme-org/widget-api", 77)]},
                ],
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "rate_limit_reset": reset_ts,
            "graphql": {
                "initial|acme-org/widget-api#77": {"stdout": _make_pr_payload(number=77)},
            },
        },
    )
    slept: list[float] = []
    conn = db.connect()
    try:
        stats = ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=slept.append,
        )
        wm = conn.execute(
            "SELECT value FROM meta WHERE key = 'github_watermark:acme-org'"
        ).fetchone()
    finally:
        conn.close()

    assert stats.prs_scanned == 1
    assert stats.rate_limit_waits == 1
    assert len(slept) == 1 and slept[0] > 0.0
    assert ["api", "rate_limit", "-q", ".resources.search.reset"] in _read_gh_log(log_path)
    assert wm is not None and wm["value"] == "2026-11-19"


def test_human_comment_quoting_walkthrough_marker_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_store(tmp_path, monkeypatch)
    pr = _make_pr_payload(
        number=78,
        pr_comments=[
            _make_comment(
                "IC_human_quotes_wt",
                "We skip bot comments with walkthrough_start or summarize by coderabbit.ai.",
                author={"__typename": "User", "login": "alice"},
                author_assoc="OWNER",
                diff_hunk=None,
            ),
            _make_comment(
                "IC_bot_wt",
                "<!-- walkthrough_start -->\nSummary by coderabbit.ai",
                author={"__typename": "Bot", "login": "coderabbitai[bot]"},
                diff_hunk=None,
            ),
        ],
    )
    _install_fake_gh(
        tmp_path,
        monkeypatch,
        {
            "login": "alice",
            "searches": {
                "acme-org|--author": {"stdout": [_search_item("acme-org/widget-api", 78)]},
                "acme-org|--commenter": {"stdout": []},
                "acme-org|--reviewed-by": {"stdout": []},
            },
            "graphql": {"initial|acme-org/widget-api#78": {"stdout": pr}},
        },
    )
    conn = db.connect()
    try:
        ingest_github(
            conn,
            config={"github_orgs": ["acme-org"]},
            now_fn=lambda: _FIXED_NOW,
            sleep_fn=lambda _s: None,
        )
        ids = {r["native_id"] for r in conn.execute("SELECT native_id FROM events").fetchall()}
    finally:
        conn.close()

    assert ids == {"IC_human_quotes_wt"}
