from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fd_fakes import FakeTools, synthetic_profile

REHEARSAL_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rehearsal"

REPO = "example-org/example-repo"
SHA_7_A = "1" * 40
SHA_7_B = "2" * 40
SHA_8_A = "8" * 40

DOORBELL_RE = re.compile(
    r"^\[featctl doorbell [A-Z][A-Z0-9]+-[0-9]+; automatic, not from the user\] "
    r"events: (none|E-[0-9]+( E-[0-9]+)*); dispatchable: [0-9]+\. "
    r"Run: events list --unacked --handler orchestrator; next$"
)

FORBIDDEN_BODIES = (
    "REHEARSAL_COMMENT_BODY_HUMAN_1",
    "REHEARSAL_COMMENT_BODY_OP_REPLY",
    "REHEARSAL_BOT_REVIEW_BODY",
    "REHEARSAL_SLACK_TEXT_REVIEWER_A",
    "REHEARSAL_SLACK_TEXT_OPERATOR",
)


class _HtmlChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _route_fixture(
    tool: str, match: list[str], filename: str, exit_code: int = 0
) -> dict[str, Any]:
    return {
        "tool": tool,
        "match": match,
        "stdout_file": str(REHEARSAL_FIXTURES / filename),
        "exit": exit_code,
    }


def _baseline_routes() -> dict[str, dict[str, Any]]:
    return {
        "gh_rr": _route_fixture(
            "gh", ["graphql", "review-requested:"], "review_requests_empty.json"
        ),
        "gh_pr7": _route_fixture("gh", ["graphql", "number=7"], "pr7_s3_draft.json"),
        "gh_pr8": _route_fixture("gh", ["graphql", "number=8"], "pr8_s3_draft.json"),
        "gh_pr99": _route_fixture("gh", ["graphql", "number=99"], "pr99_watch.json"),
        "gh_pr7_rest": _route_fixture("gh", ["api", f"repos/{REPO}/pulls/7"], "pr7_rest.json"),
        "gh_pr7_ready": {"tool": "gh", "match": ["pr", "ready", "7"], "stdout": "", "exit": 0},
        "jira_demo11": _route_fixture("jira", ["issue", "view", "DEMO-11"], "jira_demo_11.json"),
        "jira_move_demo11": {
            "tool": "jira",
            "match": ["issue", "move", "DEMO-11", "Closed"],
            "stdout": "",
            "exit": 0,
        },
        "slack_search": _route_fixture("slacksearch", ["--since"], "slack_empty.json"),
        "slack_dm": {"tool": "slackdm", "match": ["--file"], "stdout": "", "exit": 0},
    }


@dataclass
class RehearsalCtx:
    feature_dir: Path
    fake_tools: FakeTools
    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]
    dry_run: bool = False
    now: str = "2026-12-01T12:00:00Z"
    routes: dict[str, dict[str, Any]] = field(default_factory=_baseline_routes)
    doorbell_lines: list[str] = field(default_factory=list)
    bot_changes_id: str = ""
    unhandled_id: str = ""

    def __post_init__(self) -> None:
        self.monkeypatch.setenv("FEATCTL_NOW", self.now)
        self.fake_tools.set_routes(list(self.routes.values()))

    def set_now(self, iso_ts: str) -> None:
        self.now = iso_ts
        self.monkeypatch.setenv("FEATCTL_NOW", self.now)

    def advance(self, *, minutes: int = 0, hours: int = 0) -> None:
        dt = _parse_iso(self.now) + timedelta(minutes=minutes, hours=hours)
        self.set_now(_format_iso(dt))

    def set_route(self, name: str, route: dict[str, Any]) -> None:
        self.routes[name] = route
        self.fake_tools.set_routes(list(self.routes.values()))

    def cli(self, *args: str) -> tuple[int, str, str]:
        from feature_delivery.cli import main

        try:
            rc = main(["--feature-dir", str(self.feature_dir), *args])
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        captured = self.capsys.readouterr()
        return rc, captured.out, captured.err

    def cli_ok(self, *args: str) -> str:
        rc, out, err = self.cli(*args)
        assert rc == 0, f"cmd {args!r} failed (rc={rc}): out={out!r} err={err!r}"
        return out

    def collect_events(self, *extra: str) -> list[dict[str, Any]]:
        out = self.cli_ok("collect", *extra)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def next_dispatch(self) -> dict[str, Any]:
        return json.loads(self.cli_ok("next"))

    def doorbell(self) -> dict[str, str] | None:
        out = self.cli_ok("pulse", "doorbell").strip()
        if not out:
            return None
        payload = json.loads(out)
        text = payload["message"]
        assert DOORBELL_RE.fullmatch(text), f"invalid doorbell line: {text!r}"
        self.doorbell_lines.append(text)
        return payload

    def render_html(self) -> tuple[dict[str, Any], str]:
        meta = json.loads(self.cli_ok("render", "html", "--min-interval-minutes", "0"))
        html_doc = Path(meta["path"]).read_text(encoding="utf-8")
        checker = _HtmlChecker()
        checker.feed(html_doc)
        checker.close()
        assert "script" not in checker.tags
        return meta, html_doc

    def check_stage(self) -> str:
        state_out = self.cli_ok("show", "--json")
        state = json.loads(state_out)
        assert state["feature"]["key"] == "DEMO-1"
        _, html_doc = self.render_html()
        return html_doc


def stage_1(ctx: RehearsalCtx) -> None:
    ctx.cli_ok("init", "--title", "Demo Feature")
    ctx.cli_ok("epic", "add", "DEMO-2", "--title", "Epic Two")
    ctx.cli_ok("epic", "add", "DEMO-3", "--title", "Epic Three")
    ctx.cli_ok("story", "add", "DEMO-11", "--epic", "DEMO-2", "--title", "Story 11", "--repo", REPO)
    ctx.cli_ok(
        "story",
        "add",
        "DEMO-12",
        "--epic",
        "DEMO-2",
        "--title",
        "Story 12",
        "--repo",
        REPO,
        "--dep",
        "DEMO-11",
    )
    ctx.cli_ok("story", "add", "DEMO-13", "--epic", "DEMO-3", "--title", "Story 13", "--repo", REPO)
    ctx.cli_ok("watch", "add", "--repo", REPO, "--number", "99")
    ctx.cli_ok("settings", "set", "caps.build", "1")
    ctx.cli_ok("thread", "set", "orchestrator", "t-orch")
    ctx.cli_ok("thread", "set", "tracker", "t-track")

    nxt = ctx.next_dispatch()
    assert nxt["dispatch"] == [
        {"story": "DEMO-11", "kind": "plan"},
        {"story": "DEMO-12", "kind": "plan"},
        {"story": "DEMO-13", "kind": "plan"},
    ]
    assert nxt["waiting"] == 0

    evs = ctx.collect_events("--slack")
    assert evs == []
    ctx.check_stage()


def stage_2(ctx: RehearsalCtx) -> None:
    for skey in ("DEMO-11", "DEMO-12", "DEMO-13"):
        ctx.cli_ok("story", "cycle", skey, "--kind", "plan", "--status", "done")
        ctx.cli_ok("story", "cycle", skey, "--kind", "plan-review", "--status", "done")

    nxt = ctx.next_dispatch()
    assert nxt["dispatch"] == [{"story": "DEMO-11", "kind": "build"}]
    assert nxt["waiting"] == 1
    ctx.check_stage()


def stage_3(ctx: RehearsalCtx) -> None:
    ctx.cli_ok("story", "cycle", "DEMO-11", "--kind", "build", "--status", "done")
    ctx.cli_ok(
        "pr",
        "add",
        "DEMO-11",
        "--number",
        "7",
        "--branch",
        "DEMO-11-slug",
        "--worktree",
        "/abs/path/wt-11",
    )
    evs1 = ctx.collect_events()
    assert evs1 == []

    nxt = ctx.next_dispatch()
    assert nxt["dispatch"] == [
        {"story": "DEMO-11", "kind": "pr-review", "number": 7},
        {"story": "DEMO-12", "kind": "build"},
    ]
    assert nxt["waiting"] == 1

    ctx.cli_ok("story", "base", "DEMO-12", "--base", f"story:DEMO-11@{SHA_7_A}")
    ctx.cli_ok("story", "cycle", "DEMO-12", "--kind", "build", "--status", "done")
    ctx.cli_ok(
        "pr",
        "add",
        "DEMO-12",
        "--number",
        "8",
        "--branch",
        "DEMO-12-slug",
        "--worktree",
        "/abs/path/wt-12",
    )
    evs2 = ctx.collect_events()
    assert evs2 == []
    ctx.check_stage()


def stage_4(ctx: RehearsalCtx) -> None:
    ctx.cli_ok("pr", "cycle", "DEMO-11", "7", "--kind", "pr-review", "--status", "done")
    ctx.set_route("gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s4_ci_green.json"))
    evs1 = ctx.collect_events()
    assert [e["type"] for e in evs1] == ["ci-green"]

    assert ctx.cli_ok("gate", "ready", "DEMO-11", "7").strip() == "ok"

    ready_args = ["act", "pr-ready", "--story", "DEMO-11", "--number", "7"]
    if ctx.dry_run:
        ready_args.append("--dry-run")
    ctx.cli_ok(*ready_args)

    ctx.set_route("gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s4_ready.json"))
    evs2 = ctx.collect_events()
    assert [e["type"] for e in evs2] == ["to-ready"]

    nxt = ctx.next_dispatch()
    assert {"story": "DEMO-11", "kind": "post-ready", "number": 7} in nxt["dispatch"]
    ctx.cli_ok(
        "pr",
        "cycle",
        "DEMO-11",
        "7",
        "--kind",
        "post-ready",
        "--status",
        "running",
        "--thread",
        "t-pr7-watch",
    )
    ctx.check_stage()


def stage_5(ctx: RehearsalCtx) -> None:
    ctx.doorbell()

    ctx.cli_ok("pr", "handler", "DEMO-11", "7", "watch")
    ctx.set_route(
        "gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s5_bot_changes.json")
    )
    evs1 = ctx.collect_events()
    bot_evs = [e for e in evs1 if e["type"] == "bot-changes"]
    assert len(bot_evs) == 1
    assert bot_evs[0]["handler"] == "watch"
    ctx.bot_changes_id = str(bot_evs[0]["id"])

    assert ctx.doorbell() is None

    ctx.advance(minutes=60)
    evs2 = ctx.collect_events()
    unhandled_evs = [e for e in evs2 if e["type"] == "unhandled"]
    assert len(unhandled_evs) == 1
    assert unhandled_evs[0]["handler"] == "orchestrator"
    ctx.unhandled_id = str(unhandled_evs[0]["id"])

    bell = ctx.doorbell()
    assert bell is not None
    ev_segment = bell["message"].split("events: ", 1)[1].split("; dispatchable:", 1)[0].split()
    assert ctx.unhandled_id in ev_segment
    assert ctx.bot_changes_id not in ev_segment

    ctx.cli_ok("events", "ack", ctx.bot_changes_id)
    ctx.cli_ok("events", "ack", ctx.unhandled_id)
    ctx.check_stage()


def stage_6(ctx: RehearsalCtx) -> None:
    ctx.set_route(
        "gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s6_human_comment.json")
    )
    evs1 = ctx.collect_events()
    human_evs = [e for e in evs1 if e["type"] == "human-comment"]
    assert len(human_evs) == 1
    assert human_evs[0]["handler"] == "orchestrator"

    ctx.cli_ok(
        "need",
        "add",
        "--ask",
        "Review human feedback on PR 7",
        "--story",
        "DEMO-11",
        "--link",
        f"pr:{REPO}#7",
    )

    dm_args = ["act", "slack-dm", "--needs"]
    if ctx.dry_run:
        dm_args.append("--dry-run")

    out_early = ctx.cli_ok(*dm_args)
    assert out_early.strip() == "nothing to send"

    ctx.advance(minutes=120)
    evs2 = ctx.collect_events()
    assert any(e["type"] == "need-aged" for e in evs2)

    writes_before = len(ctx.fake_tools.writes())
    ctx.cli_ok(*dm_args)
    writes_after = len(ctx.fake_tools.writes())
    if ctx.dry_run:
        assert writes_after == writes_before
    else:
        assert writes_after == writes_before + 1
        assert ctx.fake_tools.writes()[-1]["tool"] == "slackdm"
        out_second = ctx.cli_ok(*dm_args)
        assert out_second.strip() == "nothing to send"
        assert len(ctx.fake_tools.writes()) == writes_after

    ctx.check_stage()


def stage_7(ctx: RehearsalCtx) -> None:
    ctx.set_route(
        "gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s7_bot_approved.json")
    )
    ctx.collect_events()

    ctx.cli_ok(
        "e2e",
        "record",
        "--heads",
        f"{REPO}#7={SHA_7_A}",
        f"{REPO}#8={SHA_8_A}",
        "--result",
        "pass",
        "--passed",
        "5",
        "--total",
        "5",
    )

    rc_fail, out_fail, _ = ctx.cli("gate", "merge-recommend", "DEMO-11", "7")
    assert rc_fail == 2
    assert "human feedback is open" in out_fail

    ctx.set_route("gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s7_op_replied.json"))
    ctx.collect_events()

    state = json.loads(ctx.cli_ok("show", "--json"))
    pr7 = state["stories"][0]["prs"][0]
    assert pr7["observed"]["human_open"] == 0
    assert ctx.cli_ok("gate", "merge-recommend", "DEMO-11", "7").strip() == "ok"

    html_doc = ctx.check_stage()
    assert "pass" in html_doc


def stage_8(ctx: RehearsalCtx) -> None:
    ctx.set_route("gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s8_new_head.json"))
    evs1 = ctx.collect_events()
    assert any(e["type"] == "restack-needed" and e["number"] == 8 for e in evs1)

    rc_stale, out_stale, _ = ctx.cli("gate", "merge-recommend", "DEMO-11", "7")
    assert rc_stale == 2
    assert "e2e is stale" in out_stale

    nxt_early = ctx.next_dispatch()
    assert not any(
        c.get("kind") == "restack" and c.get("number") == 8 for c in nxt_early["dispatch"]
    )

    ctx.advance(hours=2)
    nxt_settled = ctx.next_dispatch()
    assert {"story": "DEMO-12", "kind": "restack", "number": 8} in nxt_settled["dispatch"]

    ctx.cli_ok("story", "base", "DEMO-12", "--base", f"story:DEMO-11@{SHA_7_B}")
    ctx.cli_ok("pr", "cycle", "DEMO-12", "8", "--kind", "restack", "--status", "done")
    ctx.collect_events()
    state = json.loads(ctx.cli_ok("show", "--json"))
    pr8 = next(s["prs"][0] for s in state["stories"] if s["key"] == "DEMO-12")
    assert pr8["observed"]["restack_needed"] is False

    ctx.set_route("gh_pr8", _route_fixture("gh", ["graphql", "number=8"], "pr8_s8_ready.json"))
    ctx.collect_events()
    ctx.cli_ok(
        "pr",
        "cycle",
        "DEMO-12",
        "8",
        "--kind",
        "post-ready",
        "--status",
        "running",
        "--thread",
        "t-pr8-watch",
    )
    ctx.cli_ok("pr", "handler", "DEMO-12", "8", "watch")
    ctx.check_stage()


def stage_9(ctx: RehearsalCtx) -> None:
    ctx.set_route("gh_pr7", _route_fixture("gh", ["graphql", "number=7"], "pr7_s9_merged.json"))
    evs1 = ctx.collect_events()
    merged_evs = [e for e in evs1 if e["type"] == "merged" and e["number"] == 7]
    assert len(merged_evs) == 1
    assert merged_evs[0]["handler"] == "orchestrator"

    nxt = ctx.next_dispatch()
    assert {
        "story": "DEMO-12",
        "kind": "restack",
        "number": 8,
        "supersedes_thread": "t-pr8-watch",
    } in nxt["dispatch"]

    ctx.cli_ok("pr", "handler", "DEMO-12", "8", "orchestrator")
    ctx.cli_ok("story", "base", "DEMO-12", "--base", "main")
    ctx.collect_events("--pr", f"{REPO}#8")
    ctx.cli_ok("pr", "cycle", "DEMO-12", "8", "--kind", "restack", "--status", "done")

    state = json.loads(ctx.cli_ok("show", "--json"))
    pr8 = next(s["prs"][0] for s in state["stories"] if s["key"] == "DEMO-12")
    assert pr8["observed"]["restack_needed"] is False

    nxt2 = ctx.next_dispatch()
    assert {"story": "DEMO-12", "kind": "post-ready", "number": 8} in nxt2["dispatch"]

    move_args = ["act", "jira-move", "DEMO-11", "--to", "done"]
    if ctx.dry_run:
        move_args.append("--dry-run")
    ctx.cli_ok(*move_args)

    html_doc = ctx.check_stage()
    assert "Merged" in html_doc


def stage_10(ctx: RehearsalCtx) -> None:
    ctx.set_route(
        "slack_search",
        _route_fixture("slacksearch", ["--since"], "slack_s10_messages.json"),
    )
    evs = ctx.collect_events("--slack")
    slack_evs = [e for e in evs if e["type"] == "slack-message"]
    assert len(slack_evs) == 2
    assert [e["ref"]["from_operator"] for e in slack_evs] == [False, True]
    ctx.check_stage()


def _make_ctx(
    tmp_path: Path,
    fake_tools: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    dry_run: bool,
) -> RehearsalCtx:
    home_dir = tmp_path / ("rehearsal-dry" if dry_run else "rehearsal-live")
    home_dir.mkdir(parents=True, exist_ok=True)
    prof_path = home_dir / "profile.json"
    prof_path.write_text(json.dumps(synthetic_profile(), indent=2) + "\n", encoding="utf-8")
    prof_path.chmod(0o600)
    fake_tools.profile_path = prof_path
    return RehearsalCtx(
        feature_dir=home_dir / "DEMO-1",
        fake_tools=fake_tools,
        monkeypatch=monkeypatch,
        capsys=capsys,
        dry_run=dry_run,
    )


def test_rehearsal_full_lifecycle(
    tmp_path: Path,
    fake_tools: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = _make_ctx(tmp_path, fake_tools, monkeypatch, capsys, dry_run=False)
    for stage in (
        stage_1,
        stage_2,
        stage_3,
        stage_4,
        stage_5,
        stage_6,
        stage_7,
        stage_8,
        stage_9,
        stage_10,
    ):
        stage(ctx)

    writes = fake_tools.writes()
    assert len(writes) == 3, f"expected 3 writes, got {writes!r}"
    assert writes[0]["tool"] == "gh"
    assert writes[0]["argv"] == ["pr", "ready", "7", "--repo", REPO]
    assert writes[1]["tool"] == "slackdm"
    assert writes[1]["argv"][0] == "--file"
    assert writes[2]["tool"] == "jira"
    assert writes[2]["argv"] == ["issue", "move", "DEMO-11", "Closed"]

    state_text = (ctx.feature_dir / "state.json").read_text(encoding="utf-8")
    events_text = (ctx.feature_dir / "events.jsonl").read_text(encoding="utf-8")
    for body in FORBIDDEN_BODIES:
        assert body not in state_text
        assert body not in events_text


def test_rehearsal_dry_run_zero_writes(
    tmp_path: Path,
    fake_tools: FakeTools,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = _make_ctx(tmp_path, fake_tools, monkeypatch, capsys, dry_run=True)
    for stage in (
        stage_1,
        stage_2,
        stage_3,
        stage_4,
        stage_5,
        stage_6,
        stage_7,
        stage_8,
        stage_9,
        stage_10,
    ):
        stage(ctx)

    assert fake_tools.writes() == []
