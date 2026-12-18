from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

from feature_delivery import (
    act,
    clock,
    collect,
    gates,
    launcher,
    model,
    profile,
    render,
    store,
    textsafe,
)


class _FeatctlParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def _pointer_path() -> Path:
    override = os.environ.get("FEATCTL_HOME_POINTER", "").strip()
    if override:
        return Path(os.path.abspath(override))
    return Path(os.path.expanduser("~/.config/feature-delivery/home"))


def _read_home_pointer() -> Path:
    ptr = _pointer_path()
    try:
        raw = ptr.read_text(encoding="utf-8").strip()
    except OSError:
        raise model.Invalid("run setup first") from None
    if not raw:
        raise model.Invalid("run setup first")
    return Path(raw)


def _resolve_feature_dir(args: argparse.Namespace) -> Path:
    if args.feature_dir:
        if not os.path.isabs(args.feature_dir):
            raise model.Invalid(f"--feature-dir must be an absolute path: {args.feature_dir!r}")
        return Path(os.path.abspath(args.feature_dir))
    if args.key:
        home = _read_home_pointer()
        return Path(os.path.abspath(os.path.join(home, args.key)))
    raise model.Invalid("must pass --feature-dir or --key")


def _parse_link(raw: str) -> dict[str, Any]:
    if ":" not in raw:
        raise model.Invalid(f"malformed --link: {raw!r}")
    kind, rest = raw.split(":", 1)
    if kind == "jira":
        link: dict[str, Any] = {"kind": "jira", "key": rest}
    elif kind == "pr":
        if "#" not in rest:
            raise model.Invalid(f"malformed pr --link: {raw!r}")
        repo, num_str = rest.rsplit("#", 1)
        try:
            num = int(num_str)
        except ValueError as exc:
            raise model.Invalid(f"invalid PR number in --link: {raw!r}") from exc
        link = {"kind": "pr", "repo": repo, "number": num}
    elif kind in ("pr-comment", "pr-review-comment"):
        if "#" not in rest or ":" not in rest:
            raise model.Invalid(f"malformed {kind} --link: {raw!r}")
        repo, tail = rest.split("#", 1)
        if ":" not in tail:
            raise model.Invalid(f"malformed {kind} --link: {raw!r}")
        num_str, cid_str = tail.split(":", 1)
        try:
            num = int(num_str)
        except ValueError as exc:
            raise model.Invalid(f"invalid PR number in --link: {raw!r}") from exc
        try:
            cid = int(cid_str)
        except ValueError as exc:
            raise model.Invalid(f"invalid comment_id in --link: {raw!r}") from exc
        link = {"kind": kind, "repo": repo, "number": num, "comment_id": cid}
    elif kind == "thread":
        link = {"kind": "thread", "id": rest}
    elif kind == "slack":
        if ":" not in rest:
            raise model.Invalid(f"malformed slack --link: {raw!r}")
        channel, ts = rest.split(":", 1)
        link = {"kind": "slack", "channel": channel, "ts": ts}
    else:
        raise model.Invalid(f"unknown --link kind: {kind!r}")

    err = model.validate_link(link)
    if err:
        raise model.Invalid(err)
    return link


def _parse_base(raw: str) -> dict[str, Any]:
    if raw == "main":
        return {"kind": "main"}
    if raw.startswith("story:") and "@" in raw:
        body = raw[len("story:") :]
        key, sha = body.split("@", 1)
        if not model.is_valid_key(key):
            raise model.Invalid(f"invalid story key in --base: {key!r}")
        if not model.is_valid_sha(sha):
            raise model.Invalid(f"invalid SHA in --base: {sha!r}")
        return {"kind": "story", "key": key, "at": sha}
    raise model.Invalid(f"malformed --base: {raw!r} (expected main or story:KEY@SHA)")


def _parse_suite(raw: str) -> str:
    if not act.SUITE_RE.fullmatch(raw):
        raise argparse.ArgumentTypeError(f"invalid suite {raw!r} (expected ^[a-z0-9-]+$)")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = _FeatctlParser(prog="featctl", description="Feature delivery CLI")
    parser.add_argument("--feature-dir", help="Absolute path to the feature directory")
    parser.add_argument("--key", help="Feature key (e.g. DEMO-1)")

    sub = parser.add_subparsers(dest="command", required=True)

    # home
    home_p = sub.add_parser("home", help="Manage feature-delivery home pointer")
    home_sub = home_p.add_subparsers(dest="home_cmd", required=True)
    home_set_p = home_sub.add_parser("set", help="Set home directory pointer")
    home_set_p.add_argument("path", help="Absolute path to existing directory")
    home_sub.add_parser("show", help="Print home directory pointer")

    # init
    init_p = sub.add_parser("init", help="Initialize a feature directory")
    init_p.add_argument("--title", required=True, help="Feature title")
    init_p.add_argument(
        "--kind",
        choices=model.FEATURE_KINDS,
        default="feature",
        help="Root issue kind",
    )

    # profile
    prof_p = sub.add_parser("profile", help="Profile operations")
    prof_sub = prof_p.add_subparsers(dest="profile_cmd", required=True)
    prof_sub.add_parser("check", help="Validate profile.json")

    # show
    show_p = sub.add_parser("show", help="Show feature state")
    show_p.add_argument("--story", help="Limit output to one story key")
    show_p.add_argument("--json", action="store_true", help="Output JSON")

    # epic
    epic_p = sub.add_parser("epic", help="Epic commands")
    epic_sub = epic_p.add_subparsers(dest="epic_cmd", required=True)
    epic_add_p = epic_sub.add_parser("add", help="Add an epic")
    epic_add_p.add_argument("epic_key", help="Epic key")
    epic_add_p.add_argument("--title", required=True, help="Epic title")

    # story
    story_p = sub.add_parser("story", help="Story commands")
    story_sub = story_p.add_subparsers(dest="story_cmd", required=True)

    s_add = story_sub.add_parser("add", help="Add a story")
    s_add.add_argument("story_key", help="Story key")
    s_add.add_argument("--epic", required=True, help="Epic key")
    s_add.add_argument("--title", required=True, help="Story title")
    s_add.add_argument("--repo", required=True, help="Repository owner/name")
    s_add.add_argument("--dep", action="append", default=[], help="Dependency story key")
    s_add.add_argument("--base", default="main", help="Base: main or story:KEY@SHA")

    s_cycle = story_sub.add_parser("cycle", help="Set story cycle")
    s_cycle.add_argument("story_key", help="Story key")
    s_cycle.add_argument("--kind", required=True, choices=model.STORY_CYCLE_KINDS)
    s_cycle.add_argument("--status", required=True, choices=model.CYCLE_STATUSES)
    s_cycle.add_argument("--thread", default=None, help="Thread id")
    s_cycle.add_argument("--no-pr", action="store_true", help="Story completed without a PR")

    s_plan = story_sub.add_parser("plan", help="Set story plan file")
    s_plan.add_argument("story_key", help="Story key")
    s_plan.add_argument("--file", required=True, help="Plan file path")

    s_note = story_sub.add_parser("note", help="Set or clear a story note")
    s_note.add_argument("story_key", help="Story key")
    s_note.add_argument("--source", default="status", choices=model.NOTE_SOURCES)
    s_note.add_argument("--text", required=True, help="Note text (empty clears)")
    s_note.add_argument("--link", action="append", default=[], help="Typed link")

    s_base = story_sub.add_parser("base", help="Set story base")
    s_base.add_argument("story_key", help="Story key")
    s_base.add_argument("--base", required=True, help="Base: main or story:KEY@SHA")

    s_deps = story_sub.add_parser("deps", help="Replace story dependencies")
    s_deps.add_argument("story_key", help="Story key")
    s_deps.add_argument("--dep", action="append", default=[], help="Dependency story key")

    s_drop = story_sub.add_parser("drop", help="Drop a story")
    s_drop.add_argument("story_key", help="Story key")

    s_wt = story_sub.add_parser("worktree", help="Record story build worktree")
    s_wt.add_argument("story_key", help="Story key")
    s_wt.add_argument("path", help="Absolute worktree path")

    # pr
    pr_p = sub.add_parser("pr", help="PR commands")
    pr_sub = pr_p.add_subparsers(dest="pr_cmd", required=True)

    p_add = pr_sub.add_parser("add", help="Track a PR on a story")
    p_add.add_argument("story_key", help="Story key")
    p_add.add_argument("--number", required=True, type=int, help="PR number")
    p_add.add_argument("--branch", required=True, help="Branch name")
    p_add.add_argument("--worktree", default="", help="Absolute worktree path")

    p_wt = pr_sub.add_parser("worktree", help="Set PR worktree")
    p_wt.add_argument("story_key", help="Story key")
    p_wt.add_argument("number", type=int, help="PR number")
    p_wt.add_argument("path", help="Absolute worktree path")

    p_cycle = pr_sub.add_parser("cycle", help="Set PR cycle")
    p_cycle.add_argument("story_key", help="Story key")
    p_cycle.add_argument("number", type=int, help="PR number")
    p_cycle.add_argument("--kind", required=True, choices=model.PR_CYCLE_KINDS)
    p_cycle.add_argument("--status", required=True, choices=model.CYCLE_STATUSES)
    p_cycle.add_argument("--thread", default=None, help="Thread id")

    p_handler = pr_sub.add_parser("handler", help="Set PR handler")
    p_handler.add_argument("story_key", help="Story key")
    p_handler.add_argument("number", type=int, help="PR number")
    p_handler.add_argument("handler", choices=model.HANDLERS)

    # need
    need_p = sub.add_parser("need", help="Need commands")
    need_sub = need_p.add_subparsers(dest="need_cmd", required=True)

    n_add = need_sub.add_parser("add", help="Add an operator need")
    n_add.add_argument("--ask", required=True, help="Need description (<= 200 chars)")
    n_add.add_argument("--story", default="", help="Story key")
    n_add.add_argument("--until", default="manual", choices=model.NEED_UNTIL_VALUES)
    n_add.add_argument("--link", action="append", required=True, help="Typed link (exactly one)")

    n_res = need_sub.add_parser("resolve", help="Resolve a need")
    n_res.add_argument("need_id", help="Need id (e.g. N-1)")

    # watch
    watch_p = sub.add_parser("watch", help="Watch PR commands")
    watch_sub = watch_p.add_subparsers(dest="watch_cmd", required=True)

    w_add = watch_sub.add_parser("add", help="Add a watched PR")
    w_add.add_argument("--repo", required=True, help="Repository owner/name")
    w_add.add_argument("--number", required=True, type=int, help="PR number")
    w_add.add_argument("--overlaps", nargs="*", default=[], help="Overlapping story keys")

    w_rm = watch_sub.add_parser("remove", help="Remove a watched PR")
    w_rm.add_argument("--repo", required=True, help="Repository owner/name")
    w_rm.add_argument("--number", required=True, type=int, help="PR number")

    w_note = watch_sub.add_parser("note", help="Set watch note")
    w_note.add_argument("--repo", required=True, help="Repository owner/name")
    w_note.add_argument("--number", required=True, type=int, help="PR number")
    w_note.add_argument("--text", required=True, help="Note text (<= 200 chars)")

    w_thread = watch_sub.add_parser("thread", help="Set or clear watch peer-review thread")
    w_thread.add_argument("--repo", required=True, help="Repository owner/name")
    w_thread.add_argument("--number", required=True, type=int, help="PR number")
    w_thread.add_argument("--thread", required=True, help="Thread id (empty clears)")

    # thread
    thread_p = sub.add_parser("thread", help="Role thread commands")
    thread_sub = thread_p.add_subparsers(dest="thread_cmd", required=True)

    t_set = thread_sub.add_parser("set", help="Record role thread id")
    t_set.add_argument("role", choices=model.THREAD_ROLES)
    t_set.add_argument("thread_id", help="Thread id")

    t_rm = thread_sub.add_parser("remove", help="Remove an e2e thread id")
    t_rm.add_argument("role", choices=("e2e",))
    t_rm.add_argument("thread_id", help="Thread id")

    # settings
    settings_p = sub.add_parser("settings", help="Settings commands")
    settings_sub = settings_p.add_subparsers(dest="settings_cmd", required=True)
    set_p = settings_sub.add_parser("set", help="Set a configuration value")
    set_p.add_argument("path", help="Setting path")
    set_p.add_argument("value", help="Value (JSON or string)")

    # collect
    collect_p = sub.add_parser("collect", help="Collect external state and emit events")
    collect_p.add_argument("--jira", action="store_true", help="Include Jira issues")
    collect_p.add_argument("--slack", action="store_true", help="Include Slack search")
    collect_p.add_argument("--pr", dest="pr_filter", help="Collect single PR (REPO#N)")
    collect_p.add_argument("--dry-run", action="store_true", help="Do not write state or events")

    # threads
    threads_p = sub.add_parser("threads", help="Thread observation commands")
    threads_sub = threads_p.add_subparsers(dest="threads_cmd", required=True)
    t_obs = threads_sub.add_parser("observe", help="Record thread statuses and emit events")
    t_obs.add_argument(
        "--json", required=True, dest="obs_json", help="JSON list of {id, status, pending}"
    )

    # events
    events_p = sub.add_parser("events", help="Event log commands")
    events_sub = events_p.add_subparsers(dest="events_cmd", required=True)
    ev_list = events_sub.add_parser("list", help="List events")
    ev_list.add_argument("--unacked", action="store_true", help="Only unacknowledged events")
    ev_list.add_argument("--handler", choices=model.HANDLERS, help="Filter by handler")
    ev_show = events_sub.add_parser("show", help="Show one event with live details")
    ev_show.add_argument("event_id", help="Event id (e.g. E-1)")
    ev_ack = events_sub.add_parser("ack", help="Acknowledge an event")
    ev_ack.add_argument("event_id", help="Event id (e.g. E-1)")

    # jira
    jira_p = sub.add_parser("jira", help="Jira read commands")
    jira_sub = jira_p.add_subparsers(dest="jira_cmd", required=True)
    j_show = jira_sub.add_parser("show", help="Read and print a Jira issue")
    j_show.add_argument("issue_key", help="Jira issue key (e.g. DEMO-1)")

    # next
    sub.add_parser("next", help="Print dispatchable cycles as JSON")

    # gate
    gate_p = sub.add_parser("gate", help="Check readiness or merge-recommendation gates")
    gate_sub = gate_p.add_subparsers(dest="gate_cmd", required=True)
    g_ready = gate_sub.add_parser("ready", help="Check if a draft PR is ready for review")
    g_ready.add_argument("story_key", help="Story key")
    g_ready.add_argument("number", type=int, help="PR number")
    g_merge = gate_sub.add_parser("merge-recommend", help="Check if a ready PR is merge-ready")
    g_merge.add_argument("story_key", help="Story key")
    g_merge.add_argument("number", type=int, help="PR number")

    # e2e
    e2e_p = sub.add_parser("e2e", help="Combined e2e manifest commands")
    e2e_sub = e2e_p.add_subparsers(dest="e2e_cmd", required=True)
    e2e_rec = e2e_sub.add_parser("record", help="Record a combined-run e2e manifest")
    e2e_rec.add_argument(
        "--heads",
        action="extend",
        nargs="+",
        required=True,
        help="PR heads in REPO#N=SHA format",
    )
    e2e_rec.add_argument("--result", required=True, choices=model.MANIFEST_RESULTS)
    e2e_rec.add_argument("--passed", required=True, type=int, help="Passed criteria count")
    e2e_rec.add_argument("--total", required=True, type=int, help="Total criteria count")

    # pulse
    pulse_p = sub.add_parser("pulse", help="Pulse lock, status, and doorbell commands")
    pulse_sub = pulse_p.add_subparsers(dest="pulse_cmd", required=True)
    pulse_sub.add_parser("begin", help="Acquire the pulse lock")
    p_end = pulse_sub.add_parser("end", help="Release the pulse lock and record outcome")
    p_end_grp = p_end.add_mutually_exclusive_group(required=True)
    p_end_grp.add_argument("--ok", action="store_true", help="Record successful pulse")
    p_end_grp.add_argument("--error", help="Record pulse failure message")
    p_end.add_argument("--token", default=None, help="Optional lease token from pulse begin")
    pulse_sub.add_parser("doorbell", help="Evaluate and print doorbell payload if triggered")

    # render
    render_p = sub.add_parser("render", help="Render tracker HTML or Slack text")
    render_sub = render_p.add_subparsers(dest="render_cmd", required=True)
    r_html = render_sub.add_parser("html", help="Render tracker.html")
    r_html.add_argument(
        "--min-interval-minutes",
        type=int,
        default=10,
        help="Minimum minutes between rewrites when hash changes",
    )
    r_slack = render_sub.add_parser("slack", help="Render Slack text to outbox")
    r_slack.add_argument("--kind", required=True, choices=("needs", "digest"))

    # act
    act_p = sub.add_parser("act", help="Checked outward actions")
    act_sub = act_p.add_subparsers(dest="act_cmd", required=True)

    a_comment = act_sub.add_parser("pr-comment", help="Post a checked PR comment or bot reply")
    a_comment.add_argument("--repo", required=True, help="Repository owner/name")
    a_comment.add_argument("--number", required=True, type=int, help="PR number")
    a_comment.add_argument(
        "--kind",
        required=True,
        choices=("test", "bot-resume", "bot-review", "bot-approve", "bot-reply"),
    )
    a_comment.add_argument("--suite", type=_parse_suite, default=None, help="Test suite name")
    a_comment.add_argument(
        "--reply-kind",
        choices=("review-comment", "issue-comment"),
        default=None,
        help="Target comment kind for bot-reply",
    )
    a_comment.add_argument("--in-reply-to", default=None, help="Target comment id for bot-reply")
    a_comment.add_argument("--body-file", default=None, help="Outbox file with reply body")
    a_comment.add_argument("--dry-run", action="store_true", help="Run checks without writing")

    a_ready = act_sub.add_parser("pr-ready", help="Mark a draft PR ready for review")
    a_ready.add_argument("--story", required=True, help="Story key")
    a_ready.add_argument("--number", required=True, type=int, help="PR number")
    a_ready.add_argument("--dry-run", action="store_true", help="Run checks without writing")

    a_jira = act_sub.add_parser("jira-move", help="Transition a Jira issue")
    a_jira.add_argument("issue_key", help="Jira issue key")
    a_jira.add_argument("--to", required=True, choices=("in_progress", "done"))
    a_jira.add_argument("--dry-run", action="store_true", help="Run checks without writing")

    a_slack = act_sub.add_parser("slack-dm", help="Send a Slack DM to the operator")
    a_slack_grp = a_slack.add_mutually_exclusive_group(required=True)
    a_slack_grp.add_argument("--file", dest="dm_file", help="Outbox file to send")
    a_slack_grp.add_argument("--needs", action="store_true", help="Send aged open needs")
    a_slack.add_argument("--dry-run", action="store_true", help="Run checks without writing")

    # check-outbound
    co_p = sub.add_parser("check-outbound", help="Check an outbox file for private data")
    co_p.add_argument("--file", required=True, help="Outbox file path")

    # decide
    dec_p = sub.add_parser("decide", help="Manage orchestrator implementation decisions")
    dec_sub = dec_p.add_subparsers(dest="decide_cmd", required=True)

    d_add = dec_sub.add_parser("add", help="Append an implementation decision")
    d_add.add_argument("--class", required=True, dest="question_class", help="Decision class")
    d_add.add_argument("--question", required=True, help="Question text")
    d_add.add_argument("--answer", required=True, help="Answer text")
    d_add.add_argument("--story", default=None, help="Story key")

    d_list = dec_sub.add_parser("list", help="List decisions")
    d_list.add_argument("--pending", action="store_true", help="Only pending-review decisions")

    d_ack = dec_sub.add_parser("ack", help="Acknowledge decisions")
    d_ack.add_argument("decision_ids", nargs="+", help="Decision ids (e.g. D-1)")

    # voice
    voice_p = sub.add_parser("voice", help="Operator voice sample commands")
    voice_sub = voice_p.add_subparsers(dest="voice_cmd", required=True)
    v_col = voice_sub.add_parser("collect", help="Collect public PR comments as voice samples")
    v_col.add_argument("--limit", type=int, default=30, help="Maximum comments to fetch")

    return parser


def _cmd_home(args: argparse.Namespace) -> int:
    if args.home_cmd == "set":
        target = args.path
        if not os.path.isabs(target) or not os.path.isdir(target):
            raise model.Invalid(f"home path must be an existing absolute directory: {target!r}")
        ptr = _pointer_path()
        ptr.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(ptr.parent, 0o700)
        store.atomic_write_text(ptr, os.path.abspath(target) + "\n")
        return 0
    home = _read_home_pointer()
    print(str(home))
    return 0


def _cmd_profile(args: argparse.Namespace) -> int:
    if args.feature_dir:
        fdir = _resolve_feature_dir(args)
        prof_path = fdir.parent / "profile.json"
    else:
        home = _read_home_pointer()
        prof_path = home / "profile.json"
    try:
        prof = profile.load(prof_path)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    problems = profile.check(prof, prof_path)
    if problems:
        for prob in problems:
            print(prob, file=sys.stderr)
        return 1
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    fdir = _resolve_feature_dir(args)
    key = fdir.name
    if not model.is_valid_key(key):
        raise model.Invalid(f"invalid feature key from directory name: {key!r}")

    fdir.mkdir(parents=True, exist_ok=True)
    os.chmod(fdir, 0o700)
    for sub_name in ("outbox", "runs", "e2e", "bin"):
        sub_dir = fdir / sub_name
        sub_dir.mkdir(exist_ok=True)
        os.chmod(sub_dir, 0o700)

    st = store.Store(fdir)
    initial = model.new_state(key, args.title, kind=args.kind)
    st.create(initial)

    for fname in ("state.json.lock", "events.jsonl"):
        fpath = fdir / fname
        if not fpath.exists():
            fd = os.open(fpath, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        os.chmod(fpath, 0o600)

    launcher.write(fdir)
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    fdir = _resolve_feature_dir(args)
    st = store.Store(fdir)
    state = st.read_validated()

    stories = state["stories"]
    if args.story:
        matched = [s for s in stories if s["key"] == args.story]
        if not matched:
            raise model.Invalid(f"unknown story: {args.story}")
        if args.json:
            print(json.dumps(matched[0], indent=2))
            return 0
        stories = matched
    elif args.json:
        print(json.dumps(state, indent=2))
        return 0

    for s in stories:
        cyc = s["cycle"]
        parts = [f"{s['key']} {cyc['kind']} {cyc['status']}"]
        for pr in s["prs"]:
            obs = pr["observed"]
            head_short = obs["head"][:7] if obs["head"] else "-"
            bot_head_short = obs["bot_head"][:7] if obs["bot_head"] else "-"
            parts.append(
                f"PR#{pr['number']} {obs['pr_state']} head={head_short} "
                f"ci={obs['ci']} bot={obs['bot']} bot_head={bot_head_short} "
                f"bot_open={obs['bot_open_threads']} human_open={obs['human_open']}"
            )
        print(" | ".join(parts))

    for need in state["needs"]:
        if need.get("resolved_at") is not None:
            continue
        if args.story and need.get("story") != args.story:
            continue
        age = clock.format_age(need.get("since", ""))
        story_part = f" {need['story']}" if need.get("story") else ""
        link_kind = need.get("link", {}).get("kind", "")
        print(f"{need['id']} {age}{story_part} [{need['until']}] {need['ask']} ({link_kind})")
    return 0


def _load_profile(fdir: Path) -> dict[str, Any]:
    prof_path = fdir.parent / "profile.json"
    try:
        return profile.load(prof_path)
    except (OSError, ValueError) as exc:
        raise model.Invalid(f"cannot load profile {prof_path}: {exc}") from exc


def _cmd_jira(args: argparse.Namespace) -> int:
    if args.jira_cmd == "show":
        info = collect.read_issue(args.issue_key)
        clean_type = (
            textsafe.clean(str(info.get("type") or ""), 100).replace("\r", " ").replace("\n", " ")
        )
        clean_status = (
            textsafe.clean(str(info.get("status") or ""), 100).replace("\r", " ").replace("\n", " ")
        )
        clean_assignee = (
            textsafe.clean(str(info.get("assignee") or ""), 100)
            .replace("\r", " ")
            .replace("\n", " ")
        )
        print(
            f"key={info['key']} type={clean_type} status={clean_status} "
            f"assignee={clean_assignee} description_hash={info['description_hash']}"
        )
        body = f"{info['title']}\n\n{info['description_text']}"
        print(textsafe.wrap_untrusted("jira-issue", info["key"], body))
        return 0
    raise model.Invalid(f"unsupported jira command: {args.jira_cmd}")


def _update_render_meta(state: dict[str, Any], render_hash: str, now_str: str) -> None:
    state["meta"]["render_hash"] = render_hash
    state["meta"]["last_render_at"] = now_str


def _cmd_voice(args: argparse.Namespace) -> int:
    if args.voice_cmd != "collect":
        raise model.Invalid(f"unsupported voice command: {args.voice_cmd}")
    if args.feature_dir:
        fdir = _resolve_feature_dir(args)
        home_dir = fdir.parent
    else:
        home_dir = _read_home_pointer()
    prof_path = home_dir / "profile.json"
    prof_opt: dict[str, Any] | None = None
    if prof_path.exists():
        try:
            prof_opt = profile.load(prof_path)
        except (OSError, ValueError) as exc:
            raise model.Invalid(f"cannot load profile {prof_path}: {exc}") from exc
    return act.voice_collect(home_dir, prof_opt, limit=args.limit)


def _cmd_story(args: argparse.Namespace, st: store.Store) -> int:
    sc = args.story_cmd
    if sc == "add":
        base = _parse_base(args.base)
        st.mutate(
            lambda s: model.add_story(
                s, args.story_key, args.epic, args.title, args.repo, args.dep, base
            )
        )
        return 0
    if sc == "cycle":
        st.mutate(
            lambda s: model.set_story_cycle(
                s, args.story_key, args.kind, args.status, args.thread, args.no_pr
            )
        )
        return 0
    if sc == "plan":
        st.mutate(lambda s: model.set_story_plan(s, args.story_key, args.file))
        return 0
    if sc == "note":
        links = [_parse_link(raw) for raw in args.link]
        st.mutate(lambda s: model.set_story_note(s, args.story_key, args.source, args.text, links))
        return 0
    if sc == "base":
        base = _parse_base(args.base)
        st.mutate(lambda s: model.set_story_base(s, args.story_key, base))
        return 0
    if sc == "deps":
        st.mutate(lambda s: model.set_story_deps(s, args.story_key, args.dep))
        return 0
    if sc == "drop":
        st.mutate(lambda s: model.drop_story(s, args.story_key))
        return 0
    if sc == "worktree":
        st.mutate(lambda s: model.set_story_worktree(s, args.story_key, args.path))
        return 0
    raise model.Invalid(f"unsupported story command: {sc}")


def _cmd_pr(args: argparse.Namespace, st: store.Store) -> int:
    pc = args.pr_cmd
    if pc == "add":
        st.mutate(
            lambda s: model.add_pr(s, args.story_key, args.number, args.branch, args.worktree)
        )
        return 0
    if pc == "worktree":
        st.mutate(lambda s: model.set_pr_worktree(s, args.story_key, args.number, args.path))
        return 0
    if pc == "cycle":
        st.mutate(
            lambda s: model.set_pr_cycle(
                s, args.story_key, args.number, args.kind, args.status, args.thread
            )
        )
        return 0
    if pc == "handler":
        st.mutate(lambda s: model.set_pr_handler(s, args.story_key, args.number, args.handler))
        return 0
    raise model.Invalid(f"unsupported pr command: {pc}")


def _cmd_need(args: argparse.Namespace, st: store.Store) -> int:
    nc = args.need_cmd
    if nc == "add":
        if len(args.link) != 1:
            raise model.Invalid("need add requires exactly one --link")
        link = _parse_link(args.link[0])
        created: list[str] = []

        def _add_need(s: dict[str, Any]) -> None:
            created.append(model.add_need(s, args.ask, link, story=args.story, until=args.until))

        st.mutate(_add_need)
        print(created[0])
        return 0
    if nc == "resolve":
        st.mutate(lambda s: model.resolve_need(s, args.need_id))
        return 0
    raise model.Invalid(f"unsupported need command: {nc}")


def _cmd_watch(args: argparse.Namespace, st: store.Store) -> int:
    wc = args.watch_cmd
    if wc == "add":
        st.mutate(lambda s: model.add_watch(s, args.repo, args.number, args.overlaps))
        return 0
    if wc == "remove":
        st.mutate(lambda s: model.remove_watch(s, args.repo, args.number))
        return 0
    if wc == "note":
        st.mutate(lambda s: model.set_watch_note(s, args.repo, args.number, args.text))
        return 0
    if wc == "thread":
        st.mutate(lambda s: model.set_watch_thread(s, args.repo, args.number, args.thread))
        return 0
    raise model.Invalid(f"unsupported watch command: {wc}")


def _cmd_events(args: argparse.Namespace, fdir: Path, st: store.Store) -> int:
    ec = args.events_cmd
    if ec == "list":
        for ev in collect.events_list(st, unacked=args.unacked, handler=args.handler):
            print(json.dumps(ev))
        return 0
    if ec == "show":
        prof_opt: dict[str, Any] | None = None
        prof_path = fdir.parent / "profile.json"
        if prof_path.exists():
            prof_opt = _load_profile(fdir)
        print(collect.events_show(st, prof_opt, args.event_id))
        return 0
    if ec == "ack":
        collect.events_ack(st, args.event_id)
        return 0
    raise model.Invalid(f"unsupported events command: {ec}")


def _cmd_pulse(args: argparse.Namespace, st: store.Store) -> int:
    pc = args.pulse_cmd
    if pc == "begin":
        tok_out: list[str] = []
        st.mutate(lambda s: tok_out.append(gates.pulse_begin(s, clock.now(), os.getpid())))
        print(json.dumps({"token": tok_out[0]}))
        return 0
    if pc == "end":
        if args.ok:
            st.mutate(lambda s: gates.pulse_end(s, clock.now(), error=None, token=args.token))
            return 0
        failures_out: list[int] = []

        def _end_err(s: dict[str, Any]) -> None:
            failures_out.append(gates.pulse_end(s, clock.now(), error=args.error, token=args.token))

        st.mutate(_end_err)
        print(json.dumps({"consecutive_failures": failures_out[0]}))
        return 0
    if pc == "doorbell":
        bell_out: list[dict[str, str] | None] = []

        def _bell(s: dict[str, Any]) -> None:
            ev_map = collect.read_events_by_ids(st, set(s.get("unacked", [])))
            bell_out.append(gates.doorbell(s, clock.now(), lookup=ev_map.get))

        st.mutate(_bell)
        if bell_out[0] is not None:
            print(json.dumps(bell_out[0]))
        return 0
    raise model.Invalid(f"unsupported pulse command: {pc}")


def _cmd_render(args: argparse.Namespace, fdir: Path, st: store.Store) -> int:
    prof = _load_profile(fdir)
    now_str = clock.now()
    if args.render_cmd == "html":
        if args.min_interval_minutes < 0:
            raise model.Invalid("--min-interval-minutes must be non-negative")
        tracker_path = fdir / "tracker.html"

        def _evaluate(s: dict[str, Any]) -> tuple[str, bool, bool]:
            hash_doc = render.html(s, prof, now_str, for_hash=True)
            new_hash = hashlib.sha256(hash_doc.encode("utf-8")).hexdigest()
            meta = s["meta"]
            old_hash = meta.get("render_hash")
            last_render_at = meta.get("last_render_at")
            if new_hash == old_hash:
                return new_hash, False, False
            now_dt = clock.parse_iso(now_str)
            last_dt = clock.parse_iso(str(last_render_at)) if last_render_at else None
            interval_ok = (
                last_dt is None
                or now_dt is None
                or (now_dt - last_dt) >= timedelta(minutes=args.min_interval_minutes)
            )
            return new_hash, interval_ok, not interval_ok

        def _finalize(
            s: dict[str, Any],
            eff_change: bool,
            eff_deferred: bool,
            eff_hash: str,
            *,
            allow_write: bool = True,
        ) -> dict[str, Any]:
            written_bytes: int | None = None
            if allow_write and eff_change:
                doc = render.html(s, prof, now_str, for_hash=False)
                store.atomic_write_text(tracker_path, doc)
                _update_render_meta(s, eff_hash, now_str)
                written_bytes = len(doc.encode("utf-8"))
            elif allow_write and not eff_deferred and not tracker_path.exists():
                doc = render.html(s, prof, now_str, for_hash=False)
                store.atomic_write_text(tracker_path, doc)
                written_bytes = len(doc.encode("utf-8"))
            if written_bytes is not None:
                byte_size = written_bytes
            else:
                try:
                    byte_size = tracker_path.stat().st_size
                except FileNotFoundError:
                    byte_size = len(render.html(s, prof, now_str, for_hash=False).encode("utf-8"))
            return {
                "changed": eff_change,
                "deferred": eff_deferred,
                "hash": eff_hash,
                "bytes": byte_size,
                "height": render.estimate_height(s),
                "path": str(tracker_path),
                "tracker": str((s.get("threads") or {}).get("tracker") or ""),
            }

        state = st.read_validated()
        snap_rev = state["rev"]
        new_hash, should_change, deferred = _evaluate(state)
        needs_backfill = not should_change and not deferred and not tracker_path.exists()

        if should_change or needs_backfill:
            out_info: dict[str, Any] = {}

            def _apply_render(s: dict[str, Any]) -> bool:
                if s["rev"] == snap_rev:
                    eff_hash, eff_change, eff_deferred = new_hash, should_change, deferred
                else:
                    eff_hash, eff_change, eff_deferred = _evaluate(s)
                out_info.update(_finalize(s, eff_change, eff_deferred, eff_hash, allow_write=True))
                return eff_change

            st.mutate_if(_apply_render)
            print(json.dumps(out_info))
            return 0

        print(json.dumps(_finalize(state, False, deferred, new_hash, allow_write=False)))
        return 0

    if args.render_cmd == "slack":
        state = st.read_validated()
        text = render.slack(state, prof, args.kind, now_str)
        if args.kind == "needs" and not text:
            print(json.dumps({"path": None, "lines": 0}))
            return 0
        now_dt = clock.parse_iso(now_str) or datetime.now(UTC)
        ts_slug = now_dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        outbox = fdir / "outbox"
        outbox.mkdir(exist_ok=True)
        os.chmod(outbox, 0o700)
        out_path = outbox / f"{args.kind}-{ts_slug}.txt"
        store.atomic_write_text(out_path, text + "\n")
        print(json.dumps({"path": str(out_path), "lines": len(text.splitlines())}))
        return 0

    raise model.Invalid(f"unsupported render command: {args.render_cmd}")


def _cmd_act(args: argparse.Namespace, fdir: Path, st: store.Store) -> int:
    prof = _load_profile(fdir)
    ac = args.act_cmd
    if ac == "pr-comment":
        return act.pr_comment(
            st,
            prof,
            args.repo,
            args.number,
            args.kind,
            suite=args.suite,
            reply_kind=args.reply_kind,
            in_reply_to=args.in_reply_to,
            body_file=args.body_file,
            dry_run=args.dry_run,
        )
    if ac == "pr-ready":
        return act.pr_ready(st, prof, args.story, args.number, dry_run=args.dry_run)
    if ac == "jira-move":
        return act.jira_move(st, prof, args.issue_key, args.to, dry_run=args.dry_run)
    if ac == "slack-dm":
        if args.needs:
            return act.slack_dm_needs(st, prof, dry_run=args.dry_run)
        return act.slack_dm(st, prof, args.dm_file, dry_run=args.dry_run)
    raise model.Invalid(f"unsupported act command: {ac}")


def _cmd_decide(args: argparse.Namespace, st: store.Store) -> int:
    dc = args.decide_cmd
    if dc == "add":
        return act.decide_add(
            st,
            args.question_class,
            args.question,
            args.answer,
            story=args.story,
        )
    if dc == "list":
        return act.decide_list(st, pending=args.pending)
    if dc == "ack":
        return act.decide_ack(st, args.decision_ids)
    raise model.Invalid(f"unsupported decide command: {dc}")


def _cmd_collect(args: argparse.Namespace, fdir: Path, st: store.Store) -> int:
    prof = _load_profile(fdir)
    events, failures = collect.run(
        st,
        prof,
        jira=args.jira,
        slack=args.slack,
        pr_filter=args.pr_filter,
        dry_run=args.dry_run,
    )
    for ev in events:
        print(json.dumps(ev))
    for fail in failures:
        print(textsafe.strip_tokens(fail), file=sys.stderr)
    return 4 if failures else 0


def _cmd_gate(args: argparse.Namespace, st: store.Store) -> int:
    state = st.read_validated()
    if args.gate_cmd == "ready":
        reasons = gates.gate_ready(state, args.story_key, args.number)
    else:
        reasons = gates.gate_merge_recommend(state, args.story_key, args.number)
    if reasons:
        for reason in reasons:
            print(reason)
        return 2
    print("ok")
    return 0


def _cmd_e2e(args: argparse.Namespace, st: store.Store) -> int:
    if args.e2e_cmd != "record":
        raise model.Invalid(f"unsupported e2e command: {args.e2e_cmd}")
    heads: dict[str, str] = {}
    for item in args.heads:
        if "=" not in item:
            raise model.Invalid(f"malformed --heads entry (expected REPO#N=SHA): {item!r}")
        pr_key, sha = item.split("=", 1)
        heads[pr_key] = sha
    recorded_ids: list[str] = []

    def _rec(s: dict[str, Any]) -> None:
        recorded_ids.append(gates.record_manifest(s, heads, args.result, args.passed, args.total))

    st.mutate(_rec)
    print(recorded_ids[0])
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    if args.key is not None and not model.is_valid_key(args.key):
        raise model.Invalid(f"invalid --key: {args.key!r}")

    cmd = args.command
    if cmd == "home":
        return _cmd_home(args)
    if cmd == "profile":
        return _cmd_profile(args)
    if cmd == "init":
        return _cmd_init(args)
    if cmd == "show":
        return _cmd_show(args)
    if cmd == "jira":
        return _cmd_jira(args)
    if cmd == "voice":
        return _cmd_voice(args)

    fdir = _resolve_feature_dir(args)
    st = store.Store(fdir)

    if cmd == "epic" and args.epic_cmd == "add":
        st.mutate(lambda s: model.add_epic(s, args.epic_key, args.title))
        return 0
    if cmd == "story":
        return _cmd_story(args, st)
    if cmd == "pr":
        return _cmd_pr(args, st)
    if cmd == "need":
        return _cmd_need(args, st)
    if cmd == "watch":
        return _cmd_watch(args, st)
    if cmd == "thread":
        if args.thread_cmd == "set":
            st.mutate(lambda s: model.set_thread(s, args.role, args.thread_id))
            return 0
        if args.thread_cmd == "remove":
            st.mutate(lambda s: model.remove_thread(s, args.role, args.thread_id))
            return 0
    if cmd == "settings" and args.settings_cmd == "set":
        st.mutate(lambda s: model.set_setting(s, args.path, args.value))
        return 0
    if cmd == "collect":
        return _cmd_collect(args, fdir, st)
    if cmd == "threads" and args.threads_cmd == "observe":
        try:
            items = json.loads(args.obs_json)
        except json.JSONDecodeError as exc:
            raise model.Invalid(f"invalid --json: {exc}") from exc
        for ev in collect.threads_observe(st, items):
            print(json.dumps(ev))
        return 0
    if cmd == "events":
        return _cmd_events(args, fdir, st)
    if cmd == "next":
        print(json.dumps(gates.next_cycles(st.read_validated(), clock.now())))
        return 0
    if cmd == "gate":
        return _cmd_gate(args, st)
    if cmd == "e2e":
        return _cmd_e2e(args, st)
    if cmd == "pulse":
        return _cmd_pulse(args, st)
    if cmd == "render":
        return _cmd_render(args, fdir, st)
    if cmd == "act":
        return _cmd_act(args, fdir, st)
    if cmd == "check-outbound":
        prof = _load_profile(fdir)
        findings = act.check_outbound(fdir, args.file, prof)
        if findings:
            for item in findings:
                print(item, file=sys.stderr)
            return 2
        return 0
    if cmd == "decide":
        return _cmd_decide(args, st)

    raise model.Invalid(f"unsupported command: {cmd}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (model.Invalid, store.Corrupt, collect.NotAReadCommand) as exc:
        print(textsafe.strip_tokens(str(exc)), file=sys.stderr)
        return 1
    except act.NotAllowed as exc:
        print(textsafe.strip_tokens(str(exc)), file=sys.stderr)
        return 2
    except act.CheckFailed as exc:
        for reason in exc.reasons:
            print(textsafe.strip_tokens(reason), file=sys.stderr)
        return 2
    except (store.Busy, gates.PulseBusy) as exc:
        print(textsafe.strip_tokens(str(exc)), file=sys.stderr)
        return 3
    except (
        collect.ToolMissing,
        collect.ReadFailed,
        collect.RateLimitError,
        act.WriteFailed,
    ) as exc:
        print(textsafe.strip_tokens(str(exc)), file=sys.stderr)
        return 4
