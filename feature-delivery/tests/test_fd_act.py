from __future__ import annotations

import ast
import fcntl
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from fd_fakes import SCRIPTS_DIR, synthetic_profile

FIXTURES_ACT = Path(__file__).resolve().parent / "fixtures" / "act"


def _setup_story_pr(
    cli: Any,
    *,
    story: str = "DEMO-12",
    epic: str = "DEMO-2",
    pr_number: int = 7,
    pr_review_done: bool = True,
) -> None:
    assert cli("epic", "add", epic, "--title", "Epic Two")[0] == 0
    assert (
        cli(
            "story",
            "add",
            story,
            "--epic",
            epic,
            "--title",
            "Demo Story",
            "--repo",
            "example-org/example-repo",
        )[0]
        == 0
    )
    for k in ("plan", "plan-review", "build"):
        assert cli("story", "cycle", story, "--kind", k, "--status", "done")[0] == 0
    assert cli("pr", "add", story, "--number", str(pr_number), "--branch", "DEMO-12-slug")[0] == 0
    if pr_review_done:
        assert (
            cli("pr", "cycle", story, str(pr_number), "--kind", "pr-review", "--status", "done")[0]
            == 0
        )


def _pr_gql_payload(
    *,
    number: int = 7,
    head: str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    is_draft: bool = True,
    ci_conclusion: str = "SUCCESS",
    bot_head: str | None = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    bot_state: str = "APPROVED",
    bot_threads: int = 0,
) -> dict[str, Any]:
    reviews = []
    if bot_head is not None:
        reviews.append(
            {
                "databaseId": 1001,
                "state": bot_state,
                "submittedAt": "2026-12-01T11:00:00Z",
                "author": {"login": "review-bot[bot]", "__typename": "Bot"},
                "commit": {"oid": bot_head},
            }
        )
    threads = []
    for idx in range(bot_threads):
        threads.append(
            {
                "isResolved": False,
                "firstComment": {
                    "nodes": [
                        {
                            "databaseId": 2000 + idx,
                            "author": {"login": "review-bot[bot]", "__typename": "Bot"},
                        }
                    ]
                },
                "lastComment": {
                    "nodes": [
                        {
                            "databaseId": 2000 + idx,
                            "createdAt": "2026-12-01T11:05:00Z",
                            "author": {"login": "review-bot[bot]", "__typename": "Bot"},
                        }
                    ]
                },
            }
        )
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "number": number,
                    "state": "OPEN",
                    "isDraft": is_draft,
                    "headRefOid": head,
                    "mergedAt": None,
                    "closedAt": None,
                    "author": {"login": "operator", "__typename": "User"},
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "statusCheckRollup": {
                                        "contexts": {
                                            "nodes": [
                                                {
                                                    "__typename": "CheckRun",
                                                    "name": "ci/test",
                                                    "status": "COMPLETED",
                                                    "conclusion": ci_conclusion,
                                                    "startedAt": "2026-12-01T10:00:00Z",
                                                }
                                            ]
                                        }
                                    }
                                }
                            }
                        ]
                    },
                    "reviews": {"nodes": reviews},
                    "comments": {"nodes": []},
                    "reviewThreads": {"nodes": threads},
                }
            }
        }
    }


def _write_profile(feature_dir: Path, prof: dict[str, Any]) -> None:
    prof_path = feature_dir.parent / "profile.json"
    prof_path.write_text(json.dumps(prof, indent=2) + "\n", encoding="utf-8")
    os.chmod(prof_path, 0o600)


def test_pr_comment_test_and_suite_validation(cli: Any, fake_tools: Any) -> None:
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    rc, _, _ = cli(
        "act", "pr-comment", "--repo", "example-org/example-repo", "--number", "7", "--kind", "test"
    )
    assert rc == 0
    writes = fake_tools.writes()
    assert len(writes) == 1
    assert writes[0]["argv"] == [
        "pr",
        "comment",
        "7",
        "--repo",
        "example-org/example-repo",
        "--body",
        "/test",
    ]

    rc2, _, _ = cli(
        "act",
        "pr-comment",
        "--repo",
        "example-org/example-repo",
        "--number",
        "7",
        "--kind",
        "test",
        "--suite",
        "it-core",
    )
    assert rc2 == 0
    writes2 = fake_tools.writes()
    assert len(writes2) == 2
    assert writes2[1]["argv"][-1] == "/test it-core"

    before_calls = len(fake_tools.calls())
    rc_bad, _, _ = cli(
        "act",
        "pr-comment",
        "--repo",
        "example-org/example-repo",
        "--number",
        "7",
        "--kind",
        "test",
        "--suite",
        "x; rm",
    )
    assert rc_bad == 1
    assert len(fake_tools.calls()) == before_calls


def test_pr_comment_test_head_dedup_and_dry_run(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    pr_v1 = json.loads((FIXTURES_ACT / "pr.json").read_text(encoding="utf-8"))
    pr_v2 = dict(pr_v1, head={"sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
    p1 = tmp_path / "pr1.json"
    p2 = tmp_path / "pr2.json"
    p1.write_text(json.dumps(pr_v1), encoding="utf-8")
    p2.write_text(json.dumps(pr_v2), encoding="utf-8")

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(p1),
            },
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    rc_dry, out_dry, _ = cli(
        "act",
        "pr-comment",
        "--repo",
        "example-org/example-repo",
        "--number",
        "7",
        "--kind",
        "test",
        "--dry-run",
    )
    assert rc_dry == 0
    assert out_dry.startswith("would run: ")
    assert fake_tools.writes() == []

    rc1, _, _ = cli(
        "act", "pr-comment", "--repo", "example-org/example-repo", "--number", "7", "--kind", "test"
    )
    assert rc1 == 0
    assert len(fake_tools.writes()) == 1

    rc2, out2, _ = cli(
        "act", "pr-comment", "--repo", "example-org/example-repo", "--number", "7", "--kind", "test"
    )
    assert rc2 == 0
    assert "already posted on this head" in out2
    assert len(fake_tools.writes()) == 1

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(p2),
            },
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    rc3, _, _ = cli(
        "act", "pr-comment", "--repo", "example-org/example-repo", "--number", "7", "--kind", "test"
    )
    assert rc3 == 0
    assert len(fake_tools.writes()) == 2


@pytest.mark.parametrize("kind", ["test", "bot-resume", "bot-review", "bot-approve", "bot-reply"])
def test_pr_comment_rejects_non_operator_and_non_profile_repo(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path, kind: str
) -> None:
    body_file = feature_dir / "outbox" / "reply.txt"
    body_file.write_text("Fixed the check.", encoding="utf-8")

    other_pr = json.loads((FIXTURES_ACT / "pr.json").read_text(encoding="utf-8"))
    other_pr["user"]["login"] = "reviewer-a"
    other_path = tmp_path / "other_pr.json"
    other_path.write_text(json.dumps(other_pr), encoding="utf-8")

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(other_path),
            },
        ]
    )

    extra: list[str] = []
    if kind == "bot-reply":
        extra = [
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "501",
            "--body-file",
            str(body_file),
        ]

    rc_author, _, _ = cli(
        "act",
        "pr-comment",
        "--repo",
        "example-org/example-repo",
        "--number",
        "7",
        "--kind",
        kind,
        *extra,
    )
    assert rc_author == 2
    assert fake_tools.writes() == []

    rc_repo, _, _ = cli(
        "act",
        "pr-comment",
        "--repo",
        "example-org/not-in-profile",
        "--number",
        "7",
        "--kind",
        kind,
        *extra,
    )
    assert rc_repo == 2
    assert fake_tools.writes() == []


def test_bot_resume_review_and_profile_checks(cli: Any, fake_tools: Any, feature_dir: Path) -> None:
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-resume",
        )[0]
        == 0
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-review",
        )[0]
        == 0
    )
    assert [w["argv"][-1] for w in fake_tools.writes()] == [
        "@review-bot resume",
        "@review-bot review",
    ]

    prof = synthetic_profile()
    prof["review_bot"]["resume"] = ""  # type: ignore[index]
    _write_profile(feature_dir, prof)
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-resume",
        )[0]
        == 2
    )

    prof["review_bot"]["resume"] = "@review-bot resume 10.1.2.3"  # type: ignore[index]
    _write_profile(feature_dir, prof)
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-resume",
        )[0]
        == 2
    )

    prof["review_bot"]["approve"] = "@review-bot approve 10.1.2.3"  # type: ignore[index]
    _write_profile(feature_dir, prof)
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-approve",
        )[0]
        == 2
    )


def test_outbound_check_direct(tmp_path: Path) -> None:
    from feature_delivery import textsafe

    prof = synthetic_profile()
    assert textsafe.outbound_check("172.15.0.1 and 100.63.0.1 are public", prof) == []
    assert textsafe.outbound_check("Clean status update with zero secrets.", prof) == []

    bad_inputs = [
        "ip 172.16.0.1",
        "cgnat 100.64.0.1",
        "ula fd00::1",
        "link fe80::1",
        "mapped ::ffff:10.1.2.3",
        "host NODE.EXAMPLE.TS.NET",
        "jira https://jira.example.com/browse/DEMO-1",
        "slack https://example.slack.com/archives/C1/p1",
        "tok gho_abcdefghijklmnop",
        "tok xapp-1-abcdefghijklmn",
        "Authorization: Bearer secret123",
    ]
    for sample in bad_inputs:
        assert textsafe.outbound_check(sample, prof), f"expected refusal for {sample!r}"

    deny = tmp_path / "denylist.txt"
    deny.write_text("# comment-only-ignored\nsecret-codename\n", encoding="utf-8")
    prof["private_denylist_path"] = str(deny)
    assert textsafe.outbound_check("just comment-only-ignored here", prof) == []
    assert textsafe.outbound_check("contains SECRET-CODENAME", prof) == ["private denylist match"]

    prof["private_denylist_path"] = None
    assert textsafe.outbound_check("contains SECRET-CODENAME", prof) == []

    prof["private_denylist_path"] = str(tmp_path / "missing-denylist.txt")
    assert textsafe.outbound_check("clean text", prof) == ["private denylist unreadable"]

    # Non-backtracking IPv6 scan on long hex/dot runs with 0 or 1 colon,
    # and colon-adjacent prose/log/scp forms
    long_run = "a" * 6000 + ":" + "b" * 6000
    assert textsafe.outbound_check(long_run, None) == []
    assert textsafe.outbound_check(long_run + " [::1]", None) == ["private IPv6 address"]
    for colon_sample in (
        "On fe80::1: connection refused",
        "scp root@fd00::1:/etc/hosts",
        "host:fe80::1",
        "host:fd00::1",
        "addr:::1",
        "host:::ffff:a00:1",
        "fe80::.",
        "::1:",
    ):
        assert textsafe.outbound_check(colon_sample, None) == ["private IPv6 address"], (
            f"expected private IPv6 refusal for {colon_sample!r}"
        )


def test_check_outbound_cli_and_outbox_containment(
    cli: Any, feature_dir: Path, tmp_path: Path
) -> None:
    clean_file = feature_dir / "outbox" / "clean.txt"
    clean_file.write_text("Clean reply text.", encoding="utf-8")
    assert cli("check-outbound", "--file", str(clean_file))[0] == 0

    bad_file = feature_dir / "outbox" / "bad.txt"
    bad_file.write_text("Host is 10.1.2.3", encoding="utf-8")
    assert cli("check-outbound", "--file", str(bad_file))[0] == 2

    outside = tmp_path / "outside.txt"
    outside.write_text("Clean outside.", encoding="utf-8")
    assert cli("check-outbound", "--file", str(outside))[0] == 2

    escape_dir = tmp_path / "escape_target"
    escape_dir.mkdir()
    (escape_dir / "msg.txt").write_text("Clean escaped.", encoding="utf-8")
    (feature_dir / "outbox" / "escape").symlink_to(escape_dir)
    assert (
        cli("check-outbound", "--file", str(feature_dir / "outbox" / "escape" / "msg.txt"))[0] == 2
    )


def test_pr_ready_ownership_fail_closed_and_dry_run(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path
) -> None:
    _setup_story_pr(cli)
    gql_path = tmp_path / "gql.json"
    gql_path.write_text(json.dumps(_pr_gql_payload()), encoding="utf-8")
    fake_tools.set_routes(
        [
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(gql_path)},
            {"tool": "gh", "match": ["search"], "stdout": '{"data":{"search":{"nodes":[]}}}'},
        ]
    )
    assert cli("collect")[0] == 0

    state_before = (feature_dir / "state.json").read_bytes()
    events_before = (feature_dir / "events.jsonl").read_bytes()

    other_pr = json.loads((FIXTURES_ACT / "pr.json").read_text(encoding="utf-8"))
    other_pr["user"]["login"] = "reviewer-a"
    other_path = tmp_path / "other_pr.json"
    other_path.write_text(json.dumps(other_pr), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(other_path),
            },
        ]
    )
    rc_non_op, _, _ = cli("act", "pr-ready", "--story", "DEMO-12", "--number", "7")
    assert rc_non_op == 2
    assert (feature_dir / "state.json").read_bytes() == state_before
    assert (feature_dir / "events.jsonl").read_bytes() == events_before

    # Live collect fails -> exit 4, no gh pr ready
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["api", "graphql"], "exit": 1, "stderr": "network error"},
        ]
    )
    rc_fail, _, _ = cli("act", "pr-ready", "--story", "DEMO-12", "--number", "7")
    assert rc_fail == 4
    assert fake_tools.writes() == []

    # Dry-run leaves state.json and events.jsonl byte-identical
    state_before_dry = (feature_dir / "state.json").read_bytes()
    events_before_dry = (feature_dir / "events.jsonl").read_bytes()
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
        ]
    )
    rc_dry, out_dry, _ = cli("act", "pr-ready", "--story", "DEMO-12", "--number", "7", "--dry-run")
    assert rc_dry == 0
    assert out_dry.startswith("would run: ")
    assert (feature_dir / "state.json").read_bytes() == state_before_dry
    assert (feature_dir / "events.jsonl").read_bytes() == events_before_dry
    assert fake_tools.writes() == []


def test_pr_ready_gate_fail_and_pass(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    _setup_story_pr(cli, pr_review_done=False)
    gql_path = tmp_path / "gql.json"
    gql_path.write_text(json.dumps(_pr_gql_payload()), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(gql_path)},
            {"tool": "gh", "match": ["pr", "ready", "7"], "stdout": "ok\n"},
        ]
    )
    rc_fail, out_fail, err_fail = cli("act", "pr-ready", "--story", "DEMO-12", "--number", "7")
    assert rc_fail == 2
    assert "pr-review cycle is not done" in (out_fail + err_fail)
    assert fake_tools.writes() == []

    assert cli("pr", "cycle", "DEMO-12", "7", "--kind", "pr-review", "--status", "done")[0] == 0
    rc_ok, _, _ = cli("act", "pr-ready", "--story", "DEMO-12", "--number", "7")
    assert rc_ok == 0
    assert len(fake_tools.writes()) == 1
    assert fake_tools.writes()[0]["argv"] == [
        "pr",
        "ready",
        "7",
        "--repo",
        "example-org/example-repo",
    ]


def test_bot_approve_checks(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    old_head = tmp_path / "old_head.json"
    old_head.write_text(
        json.dumps(_pr_gql_payload(bot_head="cccccccccccccccccccccccccccccccccccccccc")),
        encoding="utf-8",
    )
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(old_head)},
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-approve",
        )[0]
        == 2
    )

    open_threads = tmp_path / "open_threads.json"
    open_threads.write_text(json.dumps(_pr_gql_payload(bot_threads=1)), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(open_threads)},
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-approve",
        )[0]
        == 2
    )

    good = tmp_path / "good.json"
    good.write_text(json.dumps(_pr_gql_payload()), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(good)},
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-approve",
        )[0]
        == 0
    )
    assert fake_tools.writes()[-1]["argv"][-1] == "@review-bot approve"


def test_bot_reply_validation_and_calls(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path
) -> None:
    outbox = feature_dir / "outbox"
    clean_body = outbox / "reply.txt"
    clean_body.write_text("Handled in the latest commit.", encoding="utf-8")

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/comments/501"],
                "stdout_file": str(FIXTURES_ACT / "bot_review_comment.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/issues/comments/601"],
                "stdout_file": str(FIXTURES_ACT / "human_issue_comment.json"),
            },
        ]
    )

    outside = tmp_path / "outside.txt"
    outside.write_text("Handled.", encoding="utf-8")
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "501",
            "--body-file",
            str(outside),
        )[0]
        == 2
    )

    escape_dir = tmp_path / "escape_dir"
    escape_dir.mkdir()
    (escape_dir / "r.txt").write_text("Handled.", encoding="utf-8")
    (outbox / "escape").symlink_to(escape_dir)
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "501",
            "--body-file",
            str(outbox / "escape" / "r.txt"),
        )[0]
        == 2
    )

    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "0",
            "--body-file",
            str(clean_body),
        )[0]
        == 2
    )

    # Wrong PR URL
    wrong_pr = json.loads((FIXTURES_ACT / "bot_review_comment.json").read_text(encoding="utf-8"))
    wrong_pr["pull_request_url"] = "https://github.com/repos/example-org/example-repo/pulls/99"
    wrong_pr_path = tmp_path / "wrong_pr.json"
    wrong_pr_path.write_text(json.dumps(wrong_pr), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/comments/502"],
                "stdout_file": str(wrong_pr_path),
            },
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "502",
            "--body-file",
            str(clean_body),
        )[0]
        == 2
    )

    # Non-null in_reply_to_id
    non_root = json.loads((FIXTURES_ACT / "bot_review_comment.json").read_text(encoding="utf-8"))
    non_root["in_reply_to_id"] = 500
    non_root_path = tmp_path / "non_root.json"
    non_root_path.write_text(json.dumps(non_root), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/comments/503"],
                "stdout_file": str(non_root_path),
            },
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "503",
            "--body-file",
            str(clean_body),
        )[0]
        == 2
    )

    # Author reviewer-a
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/issues/comments/601"],
                "stdout_file": str(FIXTURES_ACT / "human_issue_comment.json"),
            },
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "issue-comment",
            "--in-reply-to",
            "601",
            "--body-file",
            str(clean_body),
        )[0]
        == 2
    )

    # User named review-bot-x
    fake_bot = json.loads((FIXTURES_ACT / "bot_review_comment.json").read_text(encoding="utf-8"))
    fake_bot["user"] = {"login": "review-bot-x", "type": "User"}
    fake_bot_path = tmp_path / "fake_bot.json"
    fake_bot_path.write_text(json.dumps(fake_bot), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/comments/504"],
                "stdout_file": str(fake_bot_path),
            },
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "504",
            "--body-file",
            str(clean_body),
        )[0]
        == 2
    )

    # Bad bodies: /approve, @reviewer-a, empty, 4001 chars
    for bad_text in ("  /approve", "thanks @reviewer-a", "   ", "a" * 4001):
        bf = outbox / "bad_body.txt"
        bf.write_text(bad_text, encoding="utf-8")
        assert (
            cli(
                "act",
                "pr-comment",
                "--repo",
                "example-org/example-repo",
                "--number",
                "7",
                "--kind",
                "bot-reply",
                "--reply-kind",
                "review-comment",
                "--in-reply-to",
                "501",
                "--body-file",
                str(bf),
            )[0]
            == 2
        )

    # Private-data filter cases: kind named, matched text not repeated
    deny = tmp_path / "deny.txt"
    deny.write_text("secret-project-xyz\n", encoding="utf-8")
    prof = synthetic_profile()
    prof["private_denylist_path"] = str(deny)
    _write_profile(feature_dir, prof)
    leak_samples = [
        "10.1.2.3",
        "100.64.0.9",
        "node.example.ts.net",
        "https://t3.example.com/threads/x",
        "https://jira.example.com/browse/DEMO-1",
        "https://example.slack.com/archives/C1/p1",
        "ghp_abcdefghijklmnop",
        "secret-project-xyz",
    ]
    for leak in leak_samples:
        bf = outbox / "leak.txt"
        bf.write_text(f"see {leak}", encoding="utf-8")
        rc, out, err = cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "501",
            "--body-file",
            str(bf),
        )
        assert rc == 2
        combined = out + err
        assert leak not in combined

    # Clean review-comment and issue-comment succeed
    bot_issue = {
        "id": 602,
        "issue_url": "https://github.com/repos/example-org/example-repo/issues/7",
        "user": {"login": "review-bot[bot]", "type": "Bot"},
        "body": "Please check.",
    }
    bot_issue_path = tmp_path / "bot_issue.json"
    bot_issue_path.write_text(json.dumps(bot_issue), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/comments/501"],
                "stdout_file": str(FIXTURES_ACT / "bot_review_comment.json"),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/issues/comments/602"],
                "stdout_file": str(bot_issue_path),
            },
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7/comments/501/replies"],
                "stdout": "{}\n",
            },
            {"tool": "gh", "match": ["pr", "comment", "7"], "stdout": "ok\n"},
        ]
    )
    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "review-comment",
            "--in-reply-to",
            "501",
            "--body-file",
            str(clean_body),
        )[0]
        == 0
    )
    assert fake_tools.writes()[-1]["argv"] == [
        "api",
        "repos/example-org/example-repo/pulls/7/comments/501/replies",
        "-f",
        "body=Handled in the latest commit.",
    ]

    assert (
        cli(
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "bot-reply",
            "--reply-kind",
            "issue-comment",
            "--in-reply-to",
            "602",
            "--body-file",
            str(clean_body),
        )[0]
        == 0
    )
    assert fake_tools.writes()[-1]["argv"] == [
        "pr",
        "comment",
        "7",
        "--repo",
        "example-org/example-repo",
        "--body",
        "@review-bot Handled in the latest commit.",
    ]


def test_jira_move_checks_and_resolution(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path
) -> None:
    _setup_story_pr(cli)
    fake_tools.set_routes(
        [
            {
                "tool": "jira",
                "match": ["issue", "view", "DEMO-12"],
                "stdout_file": str(FIXTURES_ACT / "jira_issue.json"),
            },
            {"tool": "jira", "match": ["issue", "move", "DEMO-12"], "stdout": "ok\n"},
        ]
    )

    assert cli("act", "jira-move", "DEMO-999", "--to", "in_progress")[0] == 2
    assert cli("act", "jira-move", "DEMO-1", "--to", "done")[0] == 2
    assert cli("act", "jira-move", "DEMO-2", "--to", "done")[0] == 2
    assert cli("act", "jira-move", "DEMO-12", "--to", "closed")[0] == 1

    unassigned = json.loads((FIXTURES_ACT / "jira_issue.json").read_text(encoding="utf-8"))
    unassigned["fields"]["assignee"] = None
    unassigned_path = tmp_path / "unassigned.json"
    unassigned_path.write_text(json.dumps(unassigned), encoding="utf-8")
    fake_tools.set_routes(
        [
            {
                "tool": "jira",
                "match": ["issue", "view", "DEMO-12"],
                "stdout_file": str(unassigned_path),
            }
        ]
    )
    assert cli("act", "jira-move", "DEMO-12", "--to", "in_progress")[0] == 2

    other = json.loads((FIXTURES_ACT / "jira_issue.json").read_text(encoding="utf-8"))
    other["fields"]["assignee"] = {"displayName": "Someone Else"}
    other_path = tmp_path / "other_assignee.json"
    other_path.write_text(json.dumps(other), encoding="utf-8")
    fake_tools.set_routes(
        [{"tool": "jira", "match": ["issue", "view", "DEMO-12"], "stdout_file": str(other_path)}]
    )
    assert cli("act", "jira-move", "DEMO-12", "--to", "in_progress")[0] == 2

    prof = synthetic_profile()
    prof["jira"]["access"] = "ro"  # type: ignore[index]
    _write_profile(feature_dir, prof)
    rc_ro, out_ro, err_ro = cli("act", "jira-move", "DEMO-12", "--to", "in_progress")
    assert rc_ro == 2
    assert "raise a need" in (out_ro + err_ro)

    prof["jira"]["access"] = "rw"  # type: ignore[index]
    _write_profile(feature_dir, prof)
    fake_tools.set_routes(
        [
            {
                "tool": "jira",
                "match": ["issue", "view", "DEMO-12"],
                "stdout_file": str(FIXTURES_ACT / "jira_issue.json"),
            },
            {"tool": "jira", "match": ["issue", "move", "DEMO-12"], "stdout": "ok\n"},
        ]
    )
    assert cli("act", "jira-move", "DEMO-12", "--to", "in_progress")[0] == 0
    assert fake_tools.writes()[-1]["argv"] == ["issue", "move", "DEMO-12", "In Progress"]
    assert cli("act", "jira-move", "DEMO-12", "--to", "done")[0] == 0
    assert fake_tools.writes()[-1]["argv"] == ["issue", "move", "DEMO-12", "Closed"]

    prof["jira"]["done_resolution"] = "Done"  # type: ignore[index]
    _write_profile(feature_dir, prof)
    assert cli("act", "jira-move", "DEMO-12", "--to", "done")[0] == 0
    assert fake_tools.writes()[-1]["argv"] == ["issue", "move", "DEMO-12", "Closed", "-R", "Done"]
    assert cli("act", "jira-move", "DEMO-12", "--to", "in_progress")[0] == 0
    assert fake_tools.writes()[-1]["argv"] == ["issue", "move", "DEMO-12", "In Progress"]


def test_slack_dm_containment_and_needs(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outbox = feature_dir / "outbox"
    outside = tmp_path / "outside.txt"
    outside.write_text("hi", encoding="utf-8")
    sibling = feature_dir / "outbox-evil"
    sibling.mkdir()
    (sibling / "msg.txt").write_text("hi", encoding="utf-8")
    (outbox / "link.txt").symlink_to(outside)
    escape_dir = tmp_path / "escape_dir"
    escape_dir.mkdir()
    (escape_dir / "msg.txt").write_text("hi", encoding="utf-8")
    (outbox / "escape").symlink_to(escape_dir)

    assert cli("act", "slack-dm", "--file", str(outside))[0] == 2
    assert cli("act", "slack-dm", "--file", str(sibling / "msg.txt"))[0] == 2
    assert cli("act", "slack-dm", "--file", str(outbox / ".." / "outbox-evil" / "msg.txt"))[0] == 2
    assert cli("act", "slack-dm", "--file", str(outbox / "link.txt"))[0] == 2
    assert cli("act", "slack-dm", "--file", str(outbox / "escape" / "msg.txt"))[0] == 2

    real_msg = outbox / "msg.txt"
    real_msg.write_text("hello operator", encoding="utf-8")
    fake_tools.set_routes([{"tool": "slackdm", "match": ["--file"], "stdout": "ok\n"}])
    assert cli("act", "slack-dm", "--file", str(real_msg))[0] == 0
    assert fake_tools.writes()[-1]["argv"] == ["--file", str(real_msg)]

    # slack-dm --needs
    rc0, out0, _ = cli("act", "slack-dm", "--needs")
    assert rc0 == 0
    assert "nothing to send" in out0
    assert len(fake_tools.writes()) == 1

    # Add two needs: N-1 (aged) and N-2 (resolved)
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T08:00:00Z")
    assert cli("need", "add", "--ask", "Approve deploy", "--link", "jira:DEMO-1")[0] == 0
    assert cli("need", "add", "--ask", "Already done", "--link", "jira:DEMO-1")[0] == 0
    assert cli("need", "resolve", "N-2")[0] == 0

    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:00:00Z")
    fake_tools.set_routes(
        [{"tool": "slackdm", "match": ["--file"], "exit": 1, "stderr": "slack down"}]
    )
    assert cli("act", "slack-dm", "--needs")[0] == 4
    st_fail = json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))
    assert st_fail["needs"][0]["dm_at"] is None
    assert st_fail["needs"][1]["dm_at"] is None

    fake_tools.set_routes([{"tool": "slackdm", "match": ["--file"], "stdout": "ok\n"}])
    assert cli("act", "slack-dm", "--needs")[0] == 0
    assert len(fake_tools.writes()) == 3
    st_ok = json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))
    assert st_ok["needs"][0]["dm_at"] == "2026-12-01T12:00:00Z"
    assert st_ok["needs"][1]["dm_at"] is None

    rc_again, out_again, _ = cli("act", "slack-dm", "--needs")
    assert rc_again == 0
    assert "nothing to send" in out_again
    assert len(fake_tools.writes()) == 3


def test_all_act_dry_run_make_zero_writes(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_story_pr(cli)
    gql_path = tmp_path / "gql.json"
    gql_path.write_text(json.dumps(_pr_gql_payload()), encoding="utf-8")
    fake_tools.set_routes(
        [
            {"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(gql_path)},
            {"tool": "gh", "match": ["search"], "stdout": '{"data":{"search":{"nodes":[]}}}'},
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "jira",
                "match": ["issue", "view", "DEMO-12"],
                "stdout_file": str(FIXTURES_ACT / "jira_issue.json"),
            },
        ]
    )
    assert cli("collect")[0] == 0
    msg = feature_dir / "outbox" / "msg.txt"
    msg.write_text("hi", encoding="utf-8")
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T08:00:00Z")
    assert cli("need", "add", "--ask", "Need age", "--link", "jira:DEMO-1")[0] == 0
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:00:00Z")

    for cmd in (
        (
            "act",
            "pr-comment",
            "--repo",
            "example-org/example-repo",
            "--number",
            "7",
            "--kind",
            "test",
            "--dry-run",
        ),
        ("act", "pr-ready", "--story", "DEMO-12", "--number", "7", "--dry-run"),
        ("act", "jira-move", "DEMO-12", "--to", "in_progress", "--dry-run"),
        ("act", "slack-dm", "--file", str(msg), "--dry-run"),
        ("act", "slack-dm", "--needs", "--dry-run"),
    ):
        rc, out, _ = cli(*cmd)
        assert rc == 0
        assert out.startswith("would run: ")
    assert fake_tools.writes() == []


def test_run_write_rejects_disallowed_and_strips_tokens(cli: Any, fake_tools: Any) -> None:
    from feature_delivery import act

    bad_argvs = [
        ["gh", "pr", "merge", "7", "--repo", "example-org/example-repo"],
        [
            "gh",
            "pr",
            "comment",
            "7",
            "--repo",
            "example-org/example-repo",
            "--body",
            "hi",
            "--edit-last",
        ],
        ["git", "push"],
        ["jira", "issue", "create"],
        ["jira", "issue", "move", "DEMO-12", "Closed", "--debug"],
        ["jira", "issue", "move", "DEMO-12", "--status"],
        ["jira", "issue", "move", "DEMO-12", "Closed", "-R", "-bad"],
        [
            "gh",
            "api",
            "repos/example-org/example-repo/pulls/7/comments/501/replies",
            "-f",
            "body=hi",
            "-X",
            "DELETE",
        ],
        [
            "gh",
            "api",
            "repos/example-org/example-repo/pulls/7/comments/501/replies",
            "-f",
            "other=hi",
        ],
    ]
    for argv in bad_argvs:
        with pytest.raises(act.NotAllowed):
            act._run_write(argv)

    secret = "ghp_abcdefghijklmnop"
    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "repos/example-org/example-repo/pulls/7"],
                "stdout_file": str(FIXTURES_ACT / "pr.json"),
            },
            {
                "tool": "gh",
                "match": ["pr", "comment", "7"],
                "exit": 1,
                "stderr": f"auth failed {secret}",
            },
        ]
    )
    rc, out, err = cli(
        "act", "pr-comment", "--repo", "example-org/example-repo", "--number", "7", "--kind", "test"
    )
    assert rc == 4
    assert secret not in (out + err)


def test_ast_subprocess_audit() -> None:
    pkg_dir = SCRIPTS_DIR / "feature_delivery"
    importers: set[str] = set()
    act_subproc_funcs: set[str] = set()

    for py_file in sorted(pkg_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            is_imp = isinstance(node, ast.Import) and any(
                a.name == "subprocess" for a in node.names
            )
            is_from = isinstance(node, ast.ImportFrom) and node.module == "subprocess"
            if is_imp or is_from:
                importers.add(py_file.name)

        if py_file.name == "act.py":
            for node in tree.body:
                if isinstance(node, ast.FunctionDef):
                    for sub in ast.walk(node):
                        if (
                            isinstance(sub, ast.Attribute)
                            and isinstance(sub.value, ast.Name)
                            and sub.value.id == "subprocess"
                        ):
                            act_subproc_funcs.add(node.name)

    assert importers == {"collect.py", "act.py", "profile.py"}
    assert act_subproc_funcs == {"_run_write"}


def test_decide_add_list_ack_and_locking(
    cli: Any, feature_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli("epic", "add", "DEMO-2", "--title", "Epic")[0] == 0
    assert (
        cli(
            "story",
            "add",
            "DEMO-12",
            "--epic",
            "DEMO-2",
            "--title",
            "Story",
            "--repo",
            "example-org/example-repo",
        )[0]
        == 0
    )

    # Missing decisions.md -> exit 1
    assert cli("decide", "add", "--class", "impl", "--question", "Q", "--answer", "A")[0] == 1

    dec_path = feature_dir / "decisions.md"
    dec_path.write_text("# Decisions\n\n", encoding="utf-8")

    # --class scope -> exit 2, writes nothing
    assert cli("decide", "add", "--class", "scope", "--question", "Q", "--answer", "A")[0] == 2
    assert dec_path.read_text(encoding="utf-8") == "# Decisions\n\n"

    # Unknown --story -> exit 1
    assert (
        cli(
            "decide",
            "add",
            "--class",
            "impl",
            "--question",
            "Q",
            "--answer",
            "A",
            "--story",
            "DEMO-999",
        )[0]
        == 1
    )

    rev0 = json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))["rev"]

    rc1, out1, _ = cli(
        "decide",
        "add",
        "--class",
        "impl",
        "--question",
        "Line1\nLine2",
        "--answer",
        "x" * 1500,
        "--story",
        "DEMO-12",
    )
    assert rc1 == 0
    assert out1.splitlines()[0] == "D-1"
    assert "[cut]" in out1.splitlines()[1]
    assert "Line1 Line2" in dec_path.read_text(encoding="utf-8")

    rc2, out2, _ = cli(
        "decide", "add", "--class", "impl", "--question", "Second?", "--answer", "Use B"
    )
    assert rc2 == 0
    assert out2.splitlines() == ["D-2", "[orchestrator decision D-2; not the operator] Use B"]
    assert "- Story: -" in dec_path.read_text(encoding="utf-8")

    assert json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))["rev"] == rev0

    rc_list, out_list, _ = cli("decide", "list", "--pending")
    assert rc_list == 0
    assert out_list.splitlines() == ["D-1", "D-2"]

    assert cli("decide", "ack", "D-1")[0] == 0
    assert json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))["rev"] == rev0
    dec_text = dec_path.read_text(encoding="utf-8")
    assert "### D-1 (2026-12-01T12:00:00Z) [acknowledged 2026-12-01]" in dec_text

    rc_list2, out_list2, _ = cli("decide", "list", "--pending")
    assert rc_list2 == 0
    assert out_list2.splitlines() == ["D-2"]

    # Already acked / missing / partial batch fails atomically
    assert cli("decide", "ack", "D-1")[0] == 1
    assert cli("decide", "ack", "D-9")[0] == 1
    assert cli("decide", "ack", "D-2", "D-9")[0] == 1
    assert cli("decide", "list", "--pending")[1].splitlines() == ["D-2"]

    # Out-of-order headings D-1, D-4, D-2 -> next is D-5
    dec_path.write_text(
        "# Decisions\n\n"
        "### D-1 (2026-12-01T12:00:00Z) [acknowledged 2026-12-01]\n\n"
        "### D-4 (2026-12-01T12:00:00Z) [pending-review]\n\n"
        "### D-2 (2026-12-01T12:00:00Z) [pending-review]\n",
        encoding="utf-8",
    )
    rc5, out5, _ = cli("decide", "add", "--class", "impl", "--question", "Q5", "--answer", "A5")
    assert rc5 == 0
    assert out5.splitlines()[0] == "D-5"

    # Held lock -> exit 3
    monkeypatch.setenv("FEATCTL_LOCK_TIMEOUT", "0.5")
    lock_fd = os.open(feature_dir / "state.json.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli("decide", "add", "--class", "impl", "--question", "Q", "--answer", "A")[0] == 3
        assert cli("decide", "ack", "D-5")[0] == 3
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def test_voice_collect(
    cli: Any, fake_tools: Any, feature_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pointer = tmp_path / "home_ptr"
    home_dir = feature_dir.parent
    pointer.write_text(str(home_dir) + "\n", encoding="utf-8")
    monkeypatch.setenv("FEATCTL_HOME_POINTER", str(pointer))

    multiline = (
        "First line of a genuine public comment that is long enough to keep.\n"
        "Second line of the same comment."
    )
    long_900 = "w" * 900
    payload = json.loads((FIXTURES_ACT / "voice_query.json").read_text(encoding="utf-8"))
    payload["data"]["viewer"]["issueComments"]["nodes"].extend(
        [
            {
                "bodyText": multiline,
                "repository": {"isPrivate": False, "nameWithOwner": "example-org/example-repo"},
            },
            {
                "bodyText": long_900,
                "repository": {"isPrivate": False, "nameWithOwner": "example-org/example-repo"},
            },
        ]
    )
    vq_path = tmp_path / "vq.json"
    vq_path.write_text(json.dumps(payload), encoding="utf-8")
    fake_tools.set_routes(
        [{"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(vq_path)}]
    )

    rc, _, _ = cli("voice", "collect", with_dir=False)
    assert rc == 0
    assert fake_tools.writes() == []

    vs_path = home_dir / "voice-samples.md"
    assert vs_path.exists()
    assert stat.S_IMODE(vs_path.stat().st_mode) == 0o600
    content = vs_path.read_text(encoding="utf-8")
    assert '<untrusted-data source="voice-samples" id="local">' in content
    assert "quoted text from another user" not in content
    assert "private repository" not in content
    assert "10.1.2.3" not in content
    assert "Too short." not in content
    assert "> First line of a genuine public comment" in content
    assert "> Second line of the same comment." in content
    assert ("w" * 500 + " [cut]") in content

    # Failing gh -> exit 4, leaves existing file unchanged
    before_bytes = vs_path.read_bytes()
    fake_tools.set_routes(
        [{"tool": "gh", "match": ["api", "graphql"], "exit": 1, "stderr": "boom"}]
    )
    assert cli("voice", "collect", with_dir=False)[0] == 4
    assert vs_path.read_bytes() == before_bytes

    # With --feature-dir and no pointer file -> writes in parent of feature_dir
    monkeypatch.setenv("FEATCTL_HOME_POINTER", str(tmp_path / "nonexistent_ptr"))
    vs_path.unlink()
    fake_tools.set_routes(
        [{"tool": "gh", "match": ["api", "graphql"], "stdout_file": str(vq_path)}]
    )
    assert cli("voice", "collect")[0] == 0
    assert vs_path.exists()

    # Non-dict JSON or non-list nodes -> exit 4 (ReadFailed)
    fake_tools.set_routes([{"tool": "gh", "match": ["api", "graphql"], "stdout": "[]"}])
    rc_list, _, err_list = cli("voice", "collect")
    assert rc_list == 4
    assert "JSON object" in err_list

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["api", "graphql"],
                "stdout": '{"data":{"viewer":{"issueComments":{"nodes":"bad"}}}}',
            }
        ]
    )
    rc_nodes, _, err_nodes = cli("voice", "collect")
    assert rc_nodes == 4
    assert "nodes must be a list" in err_nodes
