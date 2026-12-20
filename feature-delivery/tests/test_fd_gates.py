from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from feature_delivery import gates

REPO = "example-org/example-repo"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
DOORBELL_RE = re.compile(
    r"^\[featctl doorbell [A-Z][A-Z0-9]+-[0-9]+; automatic, not from the user\] "
    r"events: (none|E-[0-9]+( E-[0-9]+)*); dispatchable: [0-9]+\. "
    r"Run: events list --unacked --handler orchestrator; next$"
)


def _pr_payload(
    number: int = 7,
    *,
    state: str = "OPEN",
    is_draft: bool = True,
    head: str = SHA_A,
    merged_at: str | None = None,
    author_login: str = "operator",
    ci_conclusion: str | None = "SUCCESS",
    bot_state: str | None = None,
    bot_head: str | None = None,
    bot_open_threads: int = 0,
    human_open_comments: int = 0,
) -> dict[str, Any]:
    contexts: list[dict[str, Any]] = []
    if ci_conclusion is not None:
        contexts.append(
            {
                "__typename": "CheckRun",
                "name": "ci/test",
                "status": "COMPLETED",
                "conclusion": ci_conclusion,
                "startedAt": "2026-12-01T11:50:00Z",
            }
        )
    reviews: list[dict[str, Any]] = []
    if bot_state is not None:
        reviews.append(
            {
                "databaseId": 100 + number,
                "state": bot_state,
                "submittedAt": "2026-12-01T11:55:00Z",
                "author": {"login": "review-bot", "__typename": "User"},
                "commit": {"oid": bot_head or head},
            }
        )
    threads: list[dict[str, Any]] = []
    for i in range(bot_open_threads):
        threads.append(
            {
                "isResolved": False,
                "firstComment": {
                    "nodes": [
                        {
                            "databaseId": 200 + i,
                            "author": {"login": "review-bot", "__typename": "User"},
                        }
                    ]
                },
                "lastComment": {
                    "nodes": [
                        {
                            "databaseId": 200 + i,
                            "createdAt": "2026-12-01T11:56:00Z",
                            "author": {"login": "review-bot", "__typename": "User"},
                        }
                    ]
                },
            }
        )
    comments: list[dict[str, Any]] = []
    for i in range(human_open_comments):
        comments.append(
            {
                "databaseId": 300 + i,
                "createdAt": "2026-12-01T11:57:00Z",
                "author": {"login": "reviewer-a", "__typename": "User"},
                "bodyText": "Please check this.",
            }
        )
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "number": number,
                    "state": state,
                    "isDraft": is_draft,
                    "headRefOid": head,
                    "mergedAt": merged_at,
                    "closedAt": None,
                    "author": {"login": author_login, "__typename": "User"},
                    "commits": {
                        "nodes": [
                            {"commit": {"statusCheckRollup": {"contexts": {"nodes": contexts}}}}
                        ]
                    },
                    "reviews": {"nodes": reviews},
                    "comments": {"nodes": comments},
                    "reviewThreads": {"nodes": threads},
                }
            }
        }
    }


def _route_pr(tmp_path: Path, name: str, number: int, payload: dict[str, Any]) -> dict[str, Any]:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return {"tool": "gh", "match": ["graphql", f"number={number}"], "stdout_file": str(path)}


def _route_review_requests(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "rr.json"
    path.write_text(json.dumps({"data": {"search": {"nodes": []}}}), encoding="utf-8")
    return {"tool": "gh", "match": ["review-requested"], "stdout_file": str(path)}


def _collect_prs(
    cli: Any,
    fake_tools: Any,
    tmp_path: Path,
    prs: list[tuple[str, int, dict[str, Any]]],
) -> None:
    routes = [_route_pr(tmp_path, name, num, payload) for name, num, payload in prs]
    routes.append(_route_review_requests(tmp_path))
    fake_tools.set_routes(routes)
    rc, _, err = cli("collect")
    assert rc == 0, err


def _add_epic_and_story(
    cli: Any,
    story: str = "DEMO-11",
    epic: str = "DEMO-2",
    deps: list[str] | None = None,
    base: str = "main",
) -> None:
    state = json.loads(cli("show", "--json")[1])
    if not any(e["key"] == epic for e in state["epics"]):
        assert cli("epic", "add", epic, "--title", "Epic")[0] == 0
    args = ["story", "add", story, "--epic", epic, "--title", f"Story {story}", "--repo", REPO]
    for dep in deps or []:
        args.extend(["--dep", dep])
    args.extend(["--base", base])
    assert cli(*args)[0] == 0


def _read_state(feature_dir: Path) -> dict[str, Any]:
    return json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))


def _next(cli: Any) -> dict[str, Any]:
    rc, out, err = cli("next")
    assert rc == 0, err
    return json.loads(out)


def test_next_story_progression(cli: Any) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert _next(cli) == {"dispatch": [{"story": "DEMO-11", "kind": "plan"}], "waiting": 0}

    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [{"story": "DEMO-11", "kind": "plan-review"}], "waiting": 0}

    assert cli("story", "cycle", "DEMO-11", "--kind", "plan-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [{"story": "DEMO-11", "kind": "build"}], "waiting": 0}


def test_next_respects_story_dependencies(cli: Any) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12", deps=["DEMO-11"])

    for s in ("DEMO-11", "DEMO-12"):
        assert cli("story", "cycle", s, "--kind", "plan", "--status", "done")[0] == 0
        assert cli("story", "cycle", s, "--kind", "plan-review", "--status", "done")[0] == 0

    assert _next(cli) == {"dispatch": [{"story": "DEMO-11", "kind": "build"}], "waiting": 0}

    assert cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [{"story": "DEMO-12", "kind": "build"}], "waiting": 0}


def test_next_caps_build_and_total(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12")
    _add_epic_and_story(cli, "DEMO-13")
    for s in ("DEMO-11", "DEMO-12", "DEMO-13"):
        assert cli("story", "cycle", s, "--kind", "plan", "--status", "done")[0] == 0
        assert cli("story", "cycle", s, "--kind", "plan-review", "--status", "done")[0] == 0

    assert cli("story", "cycle", "DEMO-13", "--kind", "build", "--status", "done")[0] == 0
    assert cli("pr", "add", "DEMO-13", "--number", "13", "--branch", "feat/13")[0] == 0
    _collect_prs(cli, fake_tools, tmp_path, [("pr13", 13, _pr_payload(13, is_draft=True))])

    assert cli("settings", "set", "caps.build", "1")[0] == 0
    assert cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "running")[0] == 0

    # DEMO-12 wants build (blocked by caps.build=1 -> waiting), DEMO-13 PR#13 gets pr-review
    res = _next(cli)
    assert res == {
        "dispatch": [{"story": "DEMO-13", "kind": "pr-review", "number": 13}],
        "waiting": 1,
    }

    # With caps.total=2 and two cycles running (DEMO-11 build + DEMO-13 pr-review),
    # dispatch is empty
    assert cli("settings", "set", "caps.total", "2")[0] == 0
    assert cli("pr", "cycle", "DEMO-13", "13", "--kind", "pr-review", "--status", "running")[0] == 0
    res2 = _next(cli)
    assert res2 == {"dispatch": [], "waiting": 1}


def test_next_running_or_blocked_produces_no_candidate(
    cli: Any, fake_tools: Any, tmp_path: Path
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12")
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "running")[0] == 0
    assert cli("story", "cycle", "DEMO-12", "--kind", "plan", "--status", "blocked")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "done")[0] == 0
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan-review", "--status", "done")[0] == 0
    assert cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "done")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    _collect_prs(cli, fake_tools, tmp_path, [("pr11", 11, _pr_payload(11, is_draft=True))])

    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "running")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "blocked")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}


def test_next_pr_lifecycle_draft_ready_requeued_merged(
    cli: Any, fake_tools: Any, tmp_path: Path
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    for k in ("plan", "plan-review", "build"):
        assert cli("story", "cycle", "DEMO-11", "--kind", k, "--status", "done")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    _collect_prs(cli, fake_tools, tmp_path, [("pr11", 11, _pr_payload(11, is_draft=True))])

    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "pr-review", "number": 11}],
        "waiting": 0,
    }
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # Ready PR -> post-ready once; running or done not offered; queued offers again
    _collect_prs(cli, fake_tools, tmp_path, [("pr11r", 11, _pr_payload(11, is_draft=False))])
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "post-ready", "number": 11}],
        "waiting": 0,
    }

    assert (
        cli(
            "pr",
            "cycle",
            "DEMO-11",
            "11",
            "--kind",
            "post-ready",
            "--status",
            "running",
            "--thread",
            "th-pr11",
        )[0]
        == 0
    )
    assert _next(cli) == {"dispatch": [], "waiting": 0}
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "post-ready", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "post-ready", "--status", "queued")[0] == 0
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "post-ready", "number": 11}],
        "waiting": 0,
    }

    # Merged PR gets nothing
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11m",
                11,
                _pr_payload(11, state="MERGED", is_draft=False, merged_at="2026-12-01T12:00:00Z"),
            )
        ],
    )
    assert _next(cli) == {"dispatch": [], "waiting": 0}


def test_next_draft_fix_cycles_ci_red_and_bot(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    for k in ("plan", "plan-review", "build"):
        assert cli("story", "cycle", "DEMO-11", "--kind", k, "--status", "done")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [("pr11_ok", 11, _pr_payload(11, is_draft=True, head=SHA_A, ci_conclusion="SUCCESS"))],
    )
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # CI turns red -> offered once
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [("pr11_red", 11, _pr_payload(11, is_draft=True, head=SHA_A, ci_conclusion="FAILURE"))],
    )
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "pr-review", "number": 11}],
        "waiting": 0,
    }

    # Running then done on same head with CI still red -> not offered again
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # New head SHA_B with bot changes -> offered once
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_bot_chg",
                11,
                _pr_payload(
                    11,
                    is_draft=True,
                    head=SHA_B,
                    ci_conclusion="SUCCESS",
                    bot_state="CHANGES_REQUESTED",
                    bot_head=SHA_B,
                ),
            )
        ],
    )
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "pr-review", "number": 11}],
        "waiting": 0,
    }
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # New head SHA_C with bot commented + bot_open_threads=1 -> offered once
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_bot_thr",
                11,
                _pr_payload(
                    11,
                    is_draft=True,
                    head=SHA_C,
                    ci_conclusion="SUCCESS",
                    bot_state="COMMENTED",
                    bot_head=SHA_C,
                    bot_open_threads=1,
                ),
            )
        ],
    )
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-11", "kind": "pr-review", "number": 11}],
        "waiting": 0,
    }
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}


def test_next_restack_and_supersedes_thread(
    cli: Any, fake_tools: Any, tmp_path: Path, feature_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12", deps=["DEMO-11"], base=f"story:DEMO-11@{SHA_A}")
    for s in ("DEMO-11", "DEMO-12"):
        for k in ("plan", "plan-review", "build"):
            assert cli("story", "cycle", s, "--kind", k, "--status", "done")[0] == 0

    # Parent has no PR yet -> child with PR never gets restack
    assert cli("pr", "add", "DEMO-12", "--number", "12", "--branch", "feat/12")[0] == 0
    _collect_prs(cli, fake_tools, tmp_path, [("pr12", 12, _pr_payload(12, is_draft=True))])
    assert cli("pr", "cycle", "DEMO-12", "12", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # Add parent PR at SHA_B; before settle_hours -> no restack
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            ("pr11_b", 11, _pr_payload(11, is_draft=True, head=SHA_B)),
            ("pr12_b", 12, _pr_payload(12, is_draft=True, head=SHA_A)),
        ],
    )
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    assert _next(cli) == {"dispatch": [], "waiting": 0}

    # After 2 hours (settle_hours=2) -> restack takes precedence over pr-review (even if CI red)
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            ("pr11_b2", 11, _pr_payload(11, is_draft=True, head=SHA_B)),
            ("pr12_red", 12, _pr_payload(12, is_draft=True, head=SHA_A, ci_conclusion="FAILURE")),
        ],
    )
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T14:05:00Z")
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-12", "kind": "restack", "number": 12}],
        "waiting": 0,
    }

    # Ready PR with running post-ready gets restack with supersedes_thread,
    # slot-neutral against caps.total
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_m",
                11,
                _pr_payload(
                    11, state="MERGED", is_draft=False, head=SHA_B, merged_at="2026-12-01T14:00:00Z"
                ),
            ),
            ("pr12_r", 12, _pr_payload(12, is_draft=False, head=SHA_A)),
        ],
    )
    assert (
        cli(
            "pr",
            "cycle",
            "DEMO-12",
            "12",
            "--kind",
            "post-ready",
            "--status",
            "running",
            "--thread",
            "th-post-12",
        )[0]
        == 0
    )
    assert cli("settings", "set", "caps.total", "1")[0] == 0
    assert _next(cli) == {
        "dispatch": [
            {
                "story": "DEMO-12",
                "kind": "restack",
                "number": 12,
                "supersedes_thread": "th-post-12",
            }
        ],
        "waiting": 0,
    }

    # After `story base DEMO-12 --base main` and marking restack done,
    # next neither crashes nor re-offers restack
    assert cli("story", "base", "DEMO-12", "--base", "main")[0] == 0
    assert cli("pr", "cycle", "DEMO-12", "12", "--kind", "restack", "--status", "done")[0] == 0
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-12", "kind": "post-ready", "number": 12}],
        "waiting": 0,
    }
    assert _read_state(feature_dir)["stories"][1]["base"] == {"kind": "main"}


def test_next_restack_immediate_when_parent_merged(
    cli: Any, fake_tools: Any, tmp_path: Path
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12", deps=["DEMO-11"], base=f"story:DEMO-11@{SHA_A}")
    for s in ("DEMO-11", "DEMO-12"):
        for k in ("plan", "plan-review", "build"):
            assert cli("story", "cycle", s, "--kind", k, "--status", "done")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    assert cli("pr", "add", "DEMO-12", "--number", "12", "--branch", "feat/12")[0] == 0

    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11m",
                11,
                _pr_payload(
                    11, state="MERGED", is_draft=False, head=SHA_A, merged_at="2026-12-01T12:00:00Z"
                ),
            ),
            ("pr12d", 12, _pr_payload(12, is_draft=True, head=SHA_B)),
        ],
    )
    assert cli("pr", "cycle", "DEMO-12", "12", "--kind", "pr-review", "--status", "done")[0] == 0
    # Immediately offered without waiting for settle_hours
    assert _next(cli) == {
        "dispatch": [{"story": "DEMO-12", "kind": "restack", "number": 12}],
        "waiting": 0,
    }


def test_gate_ready_all_conditions(cli: Any, fake_tools: Any, tmp_path: Path) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12", deps=["DEMO-11"])
    for s in ("DEMO-11", "DEMO-12"):
        for k in ("plan", "plan-review", "build"):
            assert cli("story", "cycle", s, "--kind", k, "--status", "done")[0] == 0

    assert cli("pr", "add", "DEMO-12", "--number", "12", "--branch", "feat/12")[0] == 0
    _collect_prs(
        cli, fake_tools, tmp_path, [("pr12", 12, _pr_payload(12, is_draft=True, head=SHA_B))]
    )
    assert cli("pr", "cycle", "DEMO-12", "12", "--kind", "pr-review", "--status", "done")[0] == 0

    # Dependency DEMO-11 has finished build but has no PR
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert out.strip() == "dependency DEMO-11 has no PR"

    # Dependency with no_pr passes
    assert (
        cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "done", "--no-pr")[0] == 0
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 0
    assert out.strip() == "ok"

    # Unknown story / PR exit 1
    assert cli("gate", "ready", "DEMO-999", "12")[0] == 1
    assert cli("gate", "ready", "DEMO-12", "999")[0] == 1

    # Bot changes on older head SHA_A passes when current head is SHA_B
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr12_old_bot",
                12,
                _pr_payload(
                    12,
                    is_draft=True,
                    head=SHA_B,
                    bot_state="CHANGES_REQUESTED",
                    bot_head=SHA_A,
                ),
            )
        ],
    )
    assert cli("gate", "ready", "DEMO-12", "12")[0] == 0

    # Bot commented with bot_open_threads=1 on current head fails, then passes when 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr12_open_thr",
                12,
                _pr_payload(
                    12,
                    is_draft=True,
                    head=SHA_B,
                    bot_state="COMMENTED",
                    bot_head=SHA_B,
                    bot_open_threads=1,
                ),
            )
        ],
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert "1 open threads" in out

    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr12_thr0",
                12,
                _pr_payload(12, is_draft=True, head=SHA_B, bot_state="COMMENTED", bot_head=SHA_B),
            )
        ],
    )
    assert cli("gate", "ready", "DEMO-12", "12")[0] == 0

    # Breaking each gate-ready condition one at a time
    # 1. Not draft
    _collect_prs(
        cli, fake_tools, tmp_path, [("pr12_ready", 12, _pr_payload(12, is_draft=False, head=SHA_B))]
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert out.strip() == "PR state is ready, expected draft"

    # 2. CI not green
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [("pr12_red", 12, _pr_payload(12, is_draft=True, head=SHA_B, ci_conclusion="FAILURE"))],
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert out.strip() == f"ci is red on {SHA_B[:7]}"

    # 3. Bot changes on current head
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr12_chg",
                12,
                _pr_payload(
                    12, is_draft=True, head=SHA_B, bot_state="CHANGES_REQUESTED", bot_head=SHA_B
                ),
            )
        ],
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert out.strip() == f"review bot requested changes on {SHA_B[:7]}"

    # Restore clean PR12, test pr-review not done on PR13
    _collect_prs(
        cli, fake_tools, tmp_path, [("pr12_clean", 12, _pr_payload(12, is_draft=True, head=SHA_B))]
    )
    assert cli("pr", "add", "DEMO-12", "--number", "13", "--branch", "feat/13")[0] == 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            ("pr12_clean2", 12, _pr_payload(12, is_draft=True, head=SHA_B)),
            ("pr13_nodone", 13, _pr_payload(13, is_draft=True, head=SHA_B)),
        ],
    )
    rc, out, _ = cli("gate", "ready", "DEMO-12", "13")
    assert rc == 2
    assert out.strip() == "pr-review cycle is not done"

    # 4. Dependency has draft PR
    _add_epic_and_story(cli, "DEMO-14", deps=["DEMO-12"])
    assert cli("pr", "add", "DEMO-14", "--number", "14", "--branch", "feat/14")[0] == 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            ("pr12_clean3", 12, _pr_payload(12, is_draft=True, head=SHA_B)),
            ("pr13_clean3", 13, _pr_payload(13, is_draft=True, head=SHA_B)),
            ("pr14_clean3", 14, _pr_payload(14, is_draft=True, head=SHA_B)),
        ],
    )
    assert cli("pr", "cycle", "DEMO-14", "14", "--kind", "pr-review", "--status", "done")[0] == 0
    rc, out, _ = cli("gate", "ready", "DEMO-14", "14")
    assert rc == 2
    assert out.strip() == "dependency DEMO-12 has a PR that is draft"

    # 5. Open need linked to PR
    rc, need_out, _ = cli(
        "need", "add", "--ask", "Confirm", "--story", "DEMO-12", "--link", f"pr:{REPO}#12"
    )
    assert rc == 0
    nid = need_out.strip()
    rc, out, _ = cli("gate", "ready", "DEMO-12", "12")
    assert rc == 2
    assert out.strip() == f"need {nid} is open for this PR"


def test_gate_merge_recommend_and_e2e_manifests(
    cli: Any, fake_tools: Any, tmp_path: Path, feature_dir: Path
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_ok",
                11,
                _pr_payload(11, is_draft=False, head=SHA_B, bot_state="APPROVED", bot_head=SHA_B),
            )
        ],
    )

    assert gates.e2e_light(_read_state(feature_dir), REPO, 11) == "none"
    assert cli("gate", "merge-recommend", "DEMO-11", "11")[0] == 2

    # Record passing manifest
    rc, mf_id, err = cli(
        "e2e",
        "record",
        "--heads",
        f"{REPO}#11={SHA_B}",
        "--result",
        "pass",
        "--passed",
        "4",
        "--total",
        "4",
    )
    assert rc == 0, err
    assert mf_id.strip() == "M-1"
    assert gates.e2e_light(_read_state(feature_dir), REPO, 11) == "pass"

    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 0
    assert out.strip() == "ok"

    # Unknown story / PR exit 1
    assert cli("gate", "merge-recommend", "DEMO-999", "11")[0] == 1
    assert cli("gate", "merge-recommend", "DEMO-11", "999")[0] == 1

    # Break each condition one by one:
    # 1. Not ready
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_draft",
                11,
                _pr_payload(11, is_draft=True, head=SHA_B, bot_state="APPROVED", bot_head=SHA_B),
            )
        ],
    )
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    assert out.strip() == "PR state is draft, expected ready"

    # 2. CI red
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_red",
                11,
                _pr_payload(
                    11,
                    is_draft=False,
                    head=SHA_B,
                    ci_conclusion="FAILURE",
                    bot_state="APPROVED",
                    bot_head=SHA_B,
                ),
            )
        ],
    )
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    assert out.strip() == f"ci is red on {SHA_B[:7]}"

    # 3. Bot not approved
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_bot_com",
                11,
                _pr_payload(11, is_draft=False, head=SHA_B, bot_state="COMMENTED", bot_head=SHA_B),
            )
        ],
    )
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    assert out.strip() == "review bot state is commented, expected approved"

    # 4. Bot open threads > 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_bot_thr",
                11,
                _pr_payload(
                    11,
                    is_draft=False,
                    head=SHA_B,
                    bot_state="APPROVED",
                    bot_head=SHA_B,
                    bot_open_threads=1,
                ),
            )
        ],
    )
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    assert out.strip() == "review bot has 1 open threads"

    # 5. Human open > 0
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_hum",
                11,
                _pr_payload(
                    11,
                    is_draft=False,
                    head=SHA_B,
                    bot_state="APPROVED",
                    bot_head=SHA_B,
                    human_open_comments=1,
                ),
            )
        ],
    )
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    assert out.strip() == "human feedback is open (1)"

    # 6. Head moves -> bot approved older head AND e2e stale
    _collect_prs(
        cli,
        fake_tools,
        tmp_path,
        [
            (
                "pr11_c",
                11,
                _pr_payload(11, is_draft=False, head=SHA_C, bot_state="APPROVED", bot_head=SHA_B),
            )
        ],
    )
    assert gates.e2e_light(_read_state(feature_dir), REPO, 11) == "stale"
    rc, out, _ = cli("gate", "merge-recommend", "DEMO-11", "11")
    assert rc == 2
    lines = out.strip().splitlines()
    assert f"review bot approved {SHA_B[:7]} but the head is {SHA_C[:7]}" in lines
    assert "e2e is stale" in lines

    # Failing manifest -> e2e_light == "fail"
    assert (
        cli(
            "e2e",
            "record",
            "--heads",
            f"{REPO}#11={SHA_C}",
            "--result",
            "fail",
            "--passed",
            "2",
            "--total",
            "4",
        )[0]
        == 0
    )
    assert gates.e2e_light(_read_state(feature_dir), REPO, 11) == "fail"

    # 6th manifest drops the oldest (keeps 5)
    for _ in range(4):
        assert (
            cli(
                "e2e",
                "record",
                "--heads",
                f"{REPO}#11={SHA_C}",
                "--result",
                "pass",
                "--passed",
                "4",
                "--total",
                "4",
            )[0]
            == 0
        )
    manifests = _read_state(feature_dir)["manifests"]
    assert [m["id"] for m in manifests] == ["M-2", "M-3", "M-4", "M-5", "M-6"]

    # e2e record rejections
    assert (
        cli(
            "e2e",
            "record",
            "--heads",
            f"{REPO}#999={SHA_C}",
            "--result",
            "pass",
            "--passed",
            "1",
            "--total",
            "1",
        )[0]
        == 1
    )
    assert (
        cli(
            "e2e",
            "record",
            "--heads",
            f"{REPO}#11=abc12",
            "--result",
            "pass",
            "--passed",
            "1",
            "--total",
            "1",
        )[0]
        == 1
    )
    assert (
        cli(
            "e2e",
            "record",
            "--heads",
            f"{REPO}#11={SHA_C}",
            "--result",
            "pass",
            "--passed",
            "3",
            "--total",
            "2",
        )[0]
        == 1
    )
    assert (
        cli(
            "e2e",
            "record",
            "--heads",
            f"{REPO}#11={SHA_C}",
            "--result",
            "maybe",
            "--passed",
            "1",
            "--total",
            "1",
        )[0]
        == 1
    )


def test_timed_events_heads_settled_with_watch_and_merge(
    cli: Any, fake_tools: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "12", "--branch", "feat/12")[0] == 0
    assert cli("watch", "add", "--repo", REPO, "--number", "20")[0] == 0
    assert cli("watch", "add", "--repo", REPO, "--number", "21")[0] == 0
    assert cli("settings", "set", "e2e.auto_include_authors", '["reviewer-a"]')[0] == 0

    def _collect_all(
        tag: str, pr11_state: str = "OPEN", w20_head: str = SHA_A
    ) -> list[dict[str, Any]]:
        fake_tools.set_routes(
            [
                _route_pr(
                    tmp_path,
                    f"11_{tag}",
                    11,
                    _pr_payload(11, state=pr11_state, is_draft=True, head=SHA_A),
                ),
                _route_pr(tmp_path, f"12_{tag}", 12, _pr_payload(12, is_draft=False, head=SHA_A)),
                _route_pr(
                    tmp_path,
                    f"20_{tag}",
                    20,
                    _pr_payload(20, is_draft=False, head=w20_head, author_login="reviewer-a"),
                ),
                _route_pr(
                    tmp_path,
                    f"21_{tag}",
                    21,
                    _pr_payload(21, is_draft=False, head=SHA_A, author_login="reviewer-b"),
                ),
                _route_review_requests(tmp_path),
            ]
        )
        rc, out, err = cli("collect")
        assert rc == 0, err
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    # First collect at 12:00: records head_since, emits nothing
    assert _collect_all("t0") == []

    # At 13:59 (younger than 2h) -> no heads-settled
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T13:59:00Z")
    assert [e for e in _collect_all("t1") if e["type"] == "heads-settled"] == []

    # At 14:00 -> heads-settled fires once with PR 11, 12, and watch 20 (not watch 21)
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T14:00:00Z")
    evs = [e for e in _collect_all("t2") if e["type"] == "heads-settled"]
    assert len(evs) == 1
    assert evs[0]["ref"] == {f"{REPO}#11": SHA_A, f"{REPO}#12": SHA_A, f"{REPO}#20": SHA_A}

    # Not again for the same set
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T15:00:00Z")
    assert [e for e in _collect_all("t3") if e["type"] == "heads-settled"] == []

    # Watch 20 moves head -> head_since resets, so at 16:59 not settled, at 17:00 fires again
    assert [e for e in _collect_all("t4", w20_head=SHA_B) if e["type"] == "heads-settled"] == []
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T16:59:00Z")
    assert [e for e in _collect_all("t5", w20_head=SHA_B) if e["type"] == "heads-settled"] == []
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T17:00:00Z")
    evs2 = [e for e in _collect_all("t6", w20_head=SHA_B) if e["type"] == "heads-settled"]
    assert len(evs2) == 1
    assert evs2[0]["ref"][f"{REPO}#20"] == SHA_B

    # Story PR 11 merges -> leaves the head set -> later heads-settled has different key
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T18:00:00Z")
    evs3 = [
        e
        for e in _collect_all("t7", pr11_state="MERGED", w20_head=SHA_B)
        if e["type"] == "heads-settled"
    ]
    assert len(evs3) == 1
    assert f"{REPO}#11" not in evs3[0]["ref"]


def test_timed_events_need_aged_and_unhandled(
    cli: Any, fake_tools: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    assert cli("pr", "handler", "DEMO-11", "11", "watch")[0] == 0

    rc1, n1_out, _ = cli(
        "need", "add", "--ask", "Need 1", "--story", "DEMO-11", "--link", f"pr:{REPO}#11"
    )
    rc2, n2_out, _ = cli(
        "need", "add", "--ask", "Need 2", "--story", "DEMO-11", "--link", f"pr:{REPO}#11"
    )
    assert rc1 == 0 and rc2 == 0
    n1, n2 = n1_out.strip(), n2_out.strip()
    assert cli("need", "resolve", n2)[0] == 0

    # First collect + second collect with ci-red (handler=watch)
    fake_tools.set_routes(
        [
            _route_pr(tmp_path, "11_0", 11, _pr_payload(11, is_draft=False, head=SHA_A)),
            _route_review_requests(tmp_path),
        ]
    )
    assert cli("collect")[0] == 0
    fake_tools.set_routes(
        [
            _route_pr(
                tmp_path,
                "11_red",
                11,
                _pr_payload(11, is_draft=False, head=SHA_A, ci_conclusion="FAILURE"),
            ),
            _route_review_requests(tmp_path),
        ]
    )
    rc, out, _ = cli("collect")
    assert rc == 0
    ci_ev = next(json.loads(ln) for ln in out.splitlines() if json.loads(ln)["type"] == "ci-red")
    assert ci_ev["handler"] == "watch"

    # At +120m (need_age_dm_minutes=120, watch_timeout_minutes=60):
    # both need-aged (for n1 only) and unhandled fire once
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T14:00:00Z")
    fake_tools.set_routes(
        [
            _route_pr(
                tmp_path,
                "11_red2",
                11,
                _pr_payload(11, is_draft=False, head=SHA_A, ci_conclusion="FAILURE"),
            ),
            _route_review_requests(tmp_path),
        ]
    )
    rc, out, _ = cli("collect")
    assert rc == 0
    evs = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    aged = [e for e in evs if e["type"] == "need-aged"]
    unh = [e for e in evs if e["type"] == "unhandled"]
    assert len(aged) == 1 and aged[0]["ref"] == {"need_id": n1}
    assert (
        len(unh) == 1
        and unh[0]["handler"] == "orchestrator"
        and unh[0]["ref"] == {"event": ci_ev["id"]}
    )

    # Repeat collect does not re-emit
    rc, out2, _ = cli("collect")
    assert rc == 0
    assert [json.loads(ln) for ln in out2.splitlines() if ln.strip()] == []

    # Acked watch event never emits unhandled
    fake_tools.set_routes(
        [
            _route_pr(
                tmp_path,
                "11_grn",
                11,
                _pr_payload(11, is_draft=False, head=SHA_B, ci_conclusion="SUCCESS"),
            ),
            _route_review_requests(tmp_path),
        ]
    )
    rc, out3, _ = cli("collect")
    assert rc == 0
    new_watch_ids = [
        json.loads(ln)["id"] for ln in out3.splitlines() if json.loads(ln)["handler"] == "watch"
    ]
    for wid in new_watch_ids:
        assert cli("events", "ack", wid)[0] == 0

    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T16:00:00Z")
    rc, out4, _ = cli("collect")
    assert rc == 0
    assert [
        json.loads(ln) for ln in out4.splitlines() if json.loads(ln)["type"] == "unhandled"
    ] == []


def test_pulse_begin_end_and_failures(
    cli: Any, feature_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli("pulse", "begin")[0] == 0
    assert cli("pulse", "begin")[0] == 3

    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:31:00Z")
    assert cli("pulse", "begin")[0] == 0

    long_err = "ghp_1234567890abcdef " + ("x" * 250)
    rc, out1, _ = cli("pulse", "end", "--error", long_err)
    assert rc == 0
    assert json.loads(out1) == {"consecutive_failures": 1}

    st = _read_state(feature_dir)
    stored_err = st["meta"]["last_pulse_error"]
    assert "ghp_" not in stored_err
    assert "[token removed]" in stored_err
    assert len(stored_err) <= 210  # 200 chars + " [cut]"

    rc, out2, _ = cli("pulse", "end", "--error", "second failure")
    assert rc == 0
    assert json.loads(out2) == {"consecutive_failures": 2}

    assert cli("pulse", "end", "--ok")[0] == 0
    st2 = _read_state(feature_dir)
    assert st2["meta"]["last_pulse_ok_at"] == "2026-12-01T12:31:00Z"
    assert st2["meta"]["last_pulse_error"] is None
    assert st2["meta"]["pulse_failures"] == 0
    assert st2["meta"]["pulse_lock"] is None


def test_pulse_doorbell_and_rung_cleanup(
    cli: Any, fake_tools: Any, tmp_path: Path, feature_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exits 1 when no orchestrator thread recorded
    assert cli("pulse", "doorbell")[0] == 1

    assert cli("thread", "set", "orchestrator", "th-orch")[0] == 0
    # Prints nothing with no orchestrator events and nothing dispatchable
    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    assert out == ""

    # Add story -> dispatchable=1 -> rings once
    _add_epic_and_story(cli, "DEMO-11")
    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    payload = json.loads(out)
    assert payload["thread"] == "th-orch"
    assert DOORBELL_RE.fullmatch(payload["message"])
    assert "events: none; dispatchable: 1." in payload["message"]

    # Next call prints nothing
    assert cli("pulse", "doorbell")[1] == ""

    # Dispatch list changes -> rings
    _add_epic_and_story(cli, "DEMO-12")
    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    payload2 = json.loads(out)
    assert DOORBELL_RE.fullmatch(payload2["message"])
    assert "dispatchable: 2." in payload2["message"]

    # Mark stories running so dispatchable=0, then create an orchestrator event via collect
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "running")[0] == 0
    assert cli("story", "cycle", "DEMO-12", "--kind", "plan", "--status", "running")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "11", "--branch", "feat/11")[0] == 0
    fake_tools.set_routes(
        [
            _route_pr(tmp_path, "11_0", 11, _pr_payload(11, is_draft=True, head=SHA_A)),
            _route_review_requests(tmp_path),
        ]
    )
    assert cli("collect")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "11", "--kind", "pr-review", "--status", "done")[0] == 0
    fake_tools.set_routes(
        [
            _route_pr(tmp_path, "11_r", 11, _pr_payload(11, is_draft=False, head=SHA_A)),
            _route_review_requests(tmp_path),
        ]
    )
    rc, ev_out, _ = cli("collect")
    assert rc == 0
    ev1 = next(json.loads(ln) for ln in ev_out.splitlines() if json.loads(ln)["type"] == "to-ready")

    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    payload3 = json.loads(out)
    assert DOORBELL_RE.fullmatch(payload3["message"])
    assert f"events: {ev1['id']};" in payload3["message"]

    # Next call prints nothing; after 60 minutes prints again for same unacked event
    assert cli("pulse", "doorbell")[1] == ""
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T13:00:00Z")
    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    assert DOORBELL_RE.fullmatch(json.loads(out)["message"])

    # Ack event -> gone from meta.rung; new event rings again
    assert cli("events", "ack", ev1["id"])[0] == 0
    assert cli("pulse", "doorbell")[1] == ""
    assert ev1["id"] not in _read_state(feature_dir)["meta"]["rung"]

    fake_tools.set_routes(
        [
            _route_pr(tmp_path, "11_d", 11, _pr_payload(11, is_draft=True, head=SHA_A)),
            _route_review_requests(tmp_path),
        ]
    )
    rc, ev_out2, _ = cli("collect")
    assert rc == 0
    ev2 = next(
        json.loads(ln) for ln in ev_out2.splitlines() if json.loads(ln)["type"] == "to-draft"
    )
    rc, out, _ = cli("pulse", "doorbell")
    assert rc == 0
    payload4 = json.loads(out)
    assert DOORBELL_RE.fullmatch(payload4["message"])
    assert f"events: {ev2['id']};" in payload4["message"]


def test_pulse_end_preserves_newer_lock_token_and_doorbell_clears_last_dispatchable(
    feature_dir: Path,
) -> None:
    from feature_delivery import store

    st = store.Store(feature_dir)
    state = st.read()
    state["threads"]["orchestrator"] = "t-orch"
    tok1 = gates.pulse_begin(state, "2026-12-01T12:00:00Z", 101)
    # After 30m TTL, another pulse takes over with tok2
    tok2 = gates.pulse_begin(state, "2026-12-01T12:35:00Z", 102)
    assert tok1 != tok2
    # Stale pulse ending with tok1 must not clear tok2's lock
    gates.pulse_end(state, "2026-12-01T12:36:00Z", error=None, token=tok1)
    assert state["meta"]["pulse_lock"]["token"] == tok2
    # Matching tok2 clears the lock
    gates.pulse_end(state, "2026-12-01T12:37:00Z", error=None, token=tok2)
    assert state["meta"]["pulse_lock"] is None

    # Doorbell clears stale last_dispatchable when dispatchable becomes empty
    state["meta"]["last_dispatchable"] = [{"story": "DEMO-11", "kind": "plan"}]
    assert gates.doorbell(state, "2026-12-01T12:38:00Z") is None
    assert state["meta"]["last_dispatchable"] == []
