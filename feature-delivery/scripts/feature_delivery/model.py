from __future__ import annotations

import json
import os
import re
from typing import Any, TypeGuard

from feature_delivery import SCHEMA_VERSION, clock

KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
NEED_ID_RE = re.compile(r"^N-([0-9]+)$")

STORY_CYCLE_KINDS = ("plan", "plan-review", "build")
PR_CYCLE_KINDS = ("pr-review", "post-ready", "restack")
CYCLE_STATUSES = ("queued", "running", "done", "blocked")
PR_STATES = ("none", "draft", "ready", "merged", "closed")
CI_STATES = ("none", "running", "green", "red")
BOT_STATES = ("none", "commented", "changes", "approved", "paused")
HANDLERS = ("watch", "orchestrator")
BASE_KINDS = ("main", "story")
REBUILD_MODES = ("warm", "cold")
MANIFEST_RESULTS = ("pass", "fail")
FEATURE_KINDS = ("feature", "epic")
NEED_UNTIL_VALUES = ("manual", "thread-question", "reply", "jira-status", "slack-reply")
NOTE_SOURCES = ("status", "gate", "e2e", "nudge", "post")
THREAD_ROLES = ("orchestrator", "tracker", "e2e")

TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "rev",
        "feature",
        "settings",
        "threads",
        "epics",
        "stories",
        "needs",
        "watch",
        "manifests",
        "thread_obs",
        "cursors",
        "unacked",
        "meta",
    }
)


class Invalid(Exception):
    pass


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def is_valid_key(key: Any) -> TypeGuard[str]:
    return isinstance(key, str) and bool(KEY_RE.fullmatch(key))


def is_valid_branch(branch: Any) -> bool:
    if not isinstance(branch, str) or not BRANCH_RE.fullmatch(branch):
        return False
    if ".." in branch or "@{" in branch or "//" in branch:
        return False
    return not (branch.endswith("/") or branch.endswith(".lock") or ".lock/" in branch)


def is_valid_sha(sha: Any) -> bool:
    return isinstance(sha, str) and bool(SHA_RE.fullmatch(sha))


def validate_link(link: Any) -> str | None:
    if not isinstance(link, dict):
        return "link must be an object"
    kind = link.get("kind")
    if kind == "jira":
        if set(link.keys()) != {"kind", "key"} or not is_valid_key(link.get("key")):
            return "jira link must have valid key"
        return None
    if kind == "pr":
        if (
            set(link.keys()) != {"kind", "repo", "number"}
            or not isinstance(link.get("repo"), str)
            or not link["repo"]
            or not _is_int(link.get("number"))
            or link["number"] <= 0
        ):
            return "pr link must have repo (str) and positive int number"
        return None
    if kind in ("pr-comment", "pr-review-comment"):
        if (
            set(link.keys()) != {"kind", "repo", "number", "comment_id"}
            or not isinstance(link.get("repo"), str)
            or not link["repo"]
            or not _is_int(link.get("number"))
            or link["number"] <= 0
        ):
            return f"{kind} link must have repo, positive int number, and comment_id"
        cid = link.get("comment_id")
        if not _is_int(cid) or cid <= 0:
            return f"{kind} link comment_id must be a positive int"
        return None
    if kind == "thread":
        if (
            set(link.keys()) != {"kind", "id"}
            or not isinstance(link.get("id"), str)
            or not link["id"]
        ):
            return "thread link must have non-empty id"
        return None
    if kind == "slack":
        if (
            set(link.keys()) != {"kind", "channel", "ts"}
            or not isinstance(link.get("channel"), str)
            or not link["channel"]
            or not isinstance(link.get("ts"), str)
            or not link["ts"]
        ):
            return "slack link must have non-empty channel and ts"
        return None
    return f"unknown link kind: {kind!r}"


def new_state(key: str, title: str, kind: str = "feature") -> dict[str, Any]:
    if not is_valid_key(key):
        raise Invalid(f"invalid feature key: {key!r}")
    if kind not in FEATURE_KINDS:
        raise Invalid(f"invalid feature kind: {kind!r}")
    return {
        "schema_version": SCHEMA_VERSION,
        "rev": 0,
        "feature": {"key": key, "kind": kind, "title": title, "jira_status": ""},
        "settings": {
            "caps": {"build": 2, "total": 4},
            "e2e": {"settle_hours": 2, "rebuild": "warm", "auto_include_authors": []},
            "need_age_dm_minutes": 120,
        },
        "threads": {"orchestrator": "", "tracker": "", "e2e": []},
        "epics": [],
        "stories": [],
        "needs": [],
        "watch": [],
        "manifests": [],
        "thread_obs": {},
        "cursors": {},
        "unacked": [],
        "meta": {
            "last_pulse_ok_at": None,
            "last_pulse_error": None,
            "pulse_lock": None,
            "pulse_failures": 0,
            "render_hash": None,
            "last_render_at": None,
            "updated_at": "",
            "rung": {},
            "last_ring_at": None,
            "last_dispatchable": [],
        },
    }


def _find_story(state: dict[str, Any], key: str) -> dict[str, Any]:
    for story in state.get("stories", []):
        if story.get("key") == key:
            return story
    raise Invalid(f"unknown story: {key}")


def _find_pr(story: dict[str, Any], number: int) -> dict[str, Any]:
    for pr in story.get("prs", []):
        if pr.get("number") == number:
            return pr
    raise Invalid(f"unknown PR #{number} on story {story.get('key')}")


def _find_watch(state: dict[str, Any], repo: str, number: int) -> dict[str, Any]:
    for row in state.get("watch", []):
        if row.get("repo") == repo and row.get("number") == number:
            return row
    raise Invalid(f"unknown watch PR {repo}#{number}")


def _has_dep_cycle(stories: list[dict[str, Any]]) -> bool:
    adj: dict[str, list[str]] = {}
    for story in stories:
        key = story.get("key")
        if isinstance(key, str):
            deps = story.get("deps", [])
            adj[key] = [d for d in deps if isinstance(d, str)]
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in adj.get(node, ()):
            if nxt in adj and dfs(nxt):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(dfs(k) for k in adj)


def validate(state: Any) -> list[str]:
    if not isinstance(state, dict):
        return ["state must be a JSON object"]

    errors: list[str] = []

    sv = state.get("schema_version")
    if not _is_int(sv):
        errors.append("schema_version must be an integer")
    elif sv > SCHEMA_VERSION:
        errors.append("state was written by a newer featctl")
    elif sv != SCHEMA_VERSION:
        errors.append(f"unsupported schema_version: {sv}")

    extra_top = sorted(set(state.keys()) - TOP_LEVEL_KEYS)
    if extra_top:
        errors.append(f"unknown top-level keys: {', '.join(extra_top)}")

    if not _is_int(state.get("rev")) or state["rev"] < 0:
        errors.append("rev must be a non-negative integer")

    # feature
    feature = state.get("feature")
    feature_key = ""
    feature_kind = "feature"
    if not isinstance(feature, dict):
        errors.append("feature must be an object")
    else:
        fk = feature.get("key")
        if not is_valid_key(fk):
            errors.append(f"invalid feature key: {fk!r}")
        else:
            feature_key = fk
        fkind = feature.get("kind")
        if fkind not in FEATURE_KINDS:
            errors.append(f"invalid feature.kind: {fkind!r}")
        else:
            feature_kind = fkind
        if not isinstance(feature.get("title"), str):
            errors.append("feature.title must be a string")
        if not isinstance(feature.get("jira_status"), str):
            errors.append("feature.jira_status must be a string")

    # settings
    settings = state.get("settings")
    if not isinstance(settings, dict):
        errors.append("settings must be an object")
    else:
        caps = settings.get("caps")
        if not isinstance(caps, dict):
            errors.append("settings.caps must be an object")
        else:
            for field in ("build", "total"):
                if not _is_int(caps.get(field)) or caps[field] < 1:
                    errors.append(f"settings.caps.{field} must be an integer >= 1")
        e2e = settings.get("e2e")
        if not isinstance(e2e, dict):
            errors.append("settings.e2e must be an object")
        else:
            if not _is_int(e2e.get("settle_hours")) or e2e["settle_hours"] < 1:
                errors.append("settings.e2e.settle_hours must be an integer >= 1")
            if e2e.get("rebuild") not in REBUILD_MODES:
                errors.append("settings.e2e.rebuild must be warm or cold")
            authors = e2e.get("auto_include_authors")
            if not isinstance(authors, list) or not all(isinstance(a, str) for a in authors):
                errors.append("settings.e2e.auto_include_authors must be a list of strings")
        need_age = settings.get("need_age_dm_minutes")
        if not _is_int(need_age) or need_age < 1:
            errors.append("settings.need_age_dm_minutes must be an integer >= 1")

    # threads
    threads = state.get("threads")
    if not isinstance(threads, dict):
        errors.append("threads must be an object")
    else:
        for role in ("orchestrator", "tracker"):
            if not isinstance(threads.get(role), str):
                errors.append(f"threads.{role} must be a string")
        e2e_threads = threads.get("e2e")
        if not isinstance(e2e_threads, list) or not all(isinstance(t, str) for t in e2e_threads):
            errors.append("threads.e2e must be a list of strings")

    # keys tracking
    seen_keys: set[str] = set()
    if feature_key:
        seen_keys.add(feature_key)

    # epics
    epics = state.get("epics")
    epic_keys: set[str] = set()
    if not isinstance(epics, list):
        errors.append("epics must be a list")
    else:
        if feature_kind == "epic" and epics:
            errors.append("epics must be empty when feature.kind is epic")
        for idx, epic in enumerate(epics):
            if not isinstance(epic, dict):
                errors.append(f"epics[{idx}] must be an object")
                continue
            ek = epic.get("key")
            if not is_valid_key(ek):
                errors.append(f"epics[{idx}].key is invalid: {ek!r}")
            else:
                if ek in seen_keys:
                    errors.append(f"duplicate key: {ek}")
                seen_keys.add(ek)
                epic_keys.add(ek)
            if not isinstance(epic.get("title"), str):
                errors.append(f"epics[{idx}].title must be a string")
            if not isinstance(epic.get("jira_status"), str):
                errors.append(f"epics[{idx}].jira_status must be a string")

    # stories
    stories = state.get("stories")
    story_keys: set[str] = set()
    story_pr_pairs: set[tuple[str, int]] = set()
    if not isinstance(stories, list):
        errors.append("stories must be a list")
        stories = []
    else:
        for idx, story in enumerate(stories):
            if not isinstance(story, dict):
                errors.append(f"stories[{idx}] must be an object")
                continue
            sk = story.get("key")
            if not is_valid_key(sk):
                errors.append(f"stories[{idx}].key is invalid: {sk!r}")
            else:
                if sk in seen_keys:
                    errors.append(f"duplicate key: {sk}")
                seen_keys.add(sk)
                story_keys.add(sk)

        for idx, story in enumerate(stories):
            if not isinstance(story, dict):
                continue
            sk = story.get("key", f"stories[{idx}]")
            epic_ref = story.get("epic")
            if feature_kind == "epic":
                if epic_ref != feature_key:
                    errors.append(
                        f"story {sk} epic must equal root key {feature_key!r}: {epic_ref!r}"
                    )
            else:
                if epic_ref not in epic_keys:
                    errors.append(f"story {sk} references unknown epic: {epic_ref!r}")

            if not isinstance(story.get("title"), str):
                errors.append(f"story {sk}.title must be a string")
            if not isinstance(story.get("jira_status"), str):
                errors.append(f"story {sk}.jira_status must be a string")
            repo = story.get("repo")
            if not isinstance(repo, str):
                errors.append(f"story {sk}.repo must be a string")
                repo = ""

            deps = story.get("deps")
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                errors.append(f"story {sk}.deps must be a list of strings")
            else:
                for dep in deps:
                    if dep == sk:
                        errors.append(f"story {sk} cannot depend on itself")
                    elif dep not in story_keys:
                        errors.append(f"story {sk} depends on unknown story: {dep!r}")

            base = story.get("base")
            if not isinstance(base, dict):
                errors.append(f"story {sk}.base must be an object")
            else:
                bkind = base.get("kind")
                if bkind == "main":
                    pass
                elif bkind == "story":
                    bkey = base.get("key")
                    bat = base.get("at")
                    if bkey not in story_keys:
                        errors.append(f"story {sk}.base.key names unknown story: {bkey!r}")
                    elif bkey == sk:
                        errors.append(f"story {sk}.base.key cannot name itself")
                    if not is_valid_sha(bat):
                        errors.append(f"story {sk}.base.at must be a 7-40 char hex SHA: {bat!r}")
                else:
                    errors.append(f"story {sk}.base.kind invalid: {bkind!r}")

            if not isinstance(story.get("plan_file"), str):
                errors.append(f"story {sk}.plan_file must be a string")
            if not isinstance(story.get("no_pr"), bool):
                errors.append(f"story {sk}.no_pr must be a bool")
            if not isinstance(story.get("build_worktree"), str):
                errors.append(f"story {sk}.build_worktree must be a string")

            cycle = story.get("cycle")
            if not isinstance(cycle, dict):
                errors.append(f"story {sk}.cycle must be an object")
            else:
                if cycle.get("kind") not in STORY_CYCLE_KINDS:
                    errors.append(f"story {sk}.cycle.kind invalid: {cycle.get('kind')!r}")
                if cycle.get("status") not in CYCLE_STATUSES:
                    errors.append(f"story {sk}.cycle.status invalid: {cycle.get('status')!r}")
                if not isinstance(cycle.get("thread"), str):
                    errors.append(f"story {sk}.cycle.thread must be a string")
                if not isinstance(cycle.get("since"), str):
                    errors.append(f"story {sk}.cycle.since must be a string")

            cdone = story.get("cycles_done")
            if not isinstance(cdone, list) or not all(c in STORY_CYCLE_KINDS for c in cdone):
                errors.append(f"story {sk}.cycles_done contains invalid cycle kind")

            notes = story.get("notes")
            if not isinstance(notes, dict):
                errors.append(f"story {sk}.notes must be an object")
            else:
                for src, note in notes.items():
                    if src not in NOTE_SOURCES:
                        errors.append(f"story {sk}.notes has invalid source: {src!r}")
                        continue
                    if not isinstance(note, dict):
                        errors.append(f"story {sk}.notes.{src} must be an object")
                        continue
                    ntext = note.get("text")
                    if not isinstance(ntext, str) or len(ntext) > 200:
                        errors.append(f"story {sk}.notes.{src}.text must be <= 200 chars")
                    if not isinstance(note.get("at"), str):
                        errors.append(f"story {sk}.notes.{src}.at must be a string")
                    nlinks = note.get("links")
                    if not isinstance(nlinks, list):
                        errors.append(f"story {sk}.notes.{src}.links must be a list")
                    else:
                        for lk in nlinks:
                            err = validate_link(lk)
                            if err:
                                errors.append(f"story {sk}.notes.{src}.links: {err}")

            prs = story.get("prs")
            if not isinstance(prs, list):
                errors.append(f"story {sk}.prs must be a list")
            else:
                for pidx, pr in enumerate(prs):
                    if not isinstance(pr, dict):
                        errors.append(f"story {sk}.prs[{pidx}] must be an object")
                        continue
                    num = pr.get("number")
                    if not _is_int(num) or num <= 0:
                        errors.append(f"story {sk}.prs[{pidx}].number must be a positive int")
                    elif repo:
                        pair = (repo, num)
                        if pair in story_pr_pairs:
                            errors.append(f"duplicate PR {repo}#{num}")
                        story_pr_pairs.add(pair)
                    if not is_valid_branch(pr.get("branch")):
                        errors.append(
                            f"story {sk}.prs[{pidx}].branch is invalid: {pr.get('branch')!r}"
                        )
                    if not isinstance(pr.get("worktree"), str):
                        errors.append(f"story {sk}.prs[{pidx}].worktree must be a string")
                    if pr.get("handler") not in HANDLERS:
                        errors.append(
                            f"story {sk}.prs[{pidx}].handler invalid: {pr.get('handler')!r}"
                        )
                    pcycle = pr.get("cycle")
                    if not isinstance(pcycle, dict):
                        errors.append(f"story {sk}.prs[{pidx}].cycle must be an object")
                    else:
                        if pcycle.get("kind") not in PR_CYCLE_KINDS:
                            errors.append(
                                f"story {sk}.prs[{pidx}].cycle.kind invalid: {pcycle.get('kind')!r}"
                            )
                        if pcycle.get("status") not in CYCLE_STATUSES:
                            errors.append(
                                f"story {sk}.prs[{pidx}].cycle.status invalid: "
                                f"{pcycle.get('status')!r}"
                            )
                        if not isinstance(pcycle.get("thread"), str):
                            errors.append(f"story {sk}.prs[{pidx}].cycle.thread must be a string")
                        if not isinstance(pcycle.get("since"), str):
                            errors.append(f"story {sk}.prs[{pidx}].cycle.since must be a string")
                    pcdone = pr.get("cycles_done")
                    if not isinstance(pcdone, list) or not all(c in PR_CYCLE_KINDS for c in pcdone):
                        errors.append(
                            f"story {sk}.prs[{pidx}].cycles_done contains invalid cycle kind"
                        )
                    fix_head = pr.get("fix_head")
                    if (
                        not isinstance(fix_head, dict)
                        or set(fix_head.keys()) != {"ci", "bot"}
                        or not isinstance(fix_head.get("ci"), str)
                        or not isinstance(fix_head.get("bot"), str)
                    ):
                        errors.append(
                            f"story {sk}.prs[{pidx}].fix_head must have exact string keys ci, bot"
                        )
                    obs = pr.get("observed")
                    if not isinstance(obs, dict):
                        errors.append(f"story {sk}.prs[{pidx}].observed must be an object")
                    else:
                        if obs.get("pr_state") not in PR_STATES:
                            errors.append(
                                f"story {sk}.prs[{pidx}].observed.pr_state invalid: "
                                f"{obs.get('pr_state')!r}"
                            )
                        if obs.get("ci") not in CI_STATES:
                            errors.append(
                                f"story {sk}.prs[{pidx}].observed.ci invalid: {obs.get('ci')!r}"
                            )
                        if obs.get("bot") not in BOT_STATES:
                            errors.append(
                                f"story {sk}.prs[{pidx}].observed.bot invalid: {obs.get('bot')!r}"
                            )
                        for sfield in ("head", "bot_head"):
                            if not isinstance(obs.get(sfield), str):
                                errors.append(
                                    f"story {sk}.prs[{pidx}].observed.{sfield} must be a string"
                                )
                        for ifield in ("bot_open_threads", "human_open"):
                            if not _is_int(obs.get(ifield)) or obs[ifield] < 0:
                                errors.append(
                                    f"story {sk}.prs[{pidx}].observed.{ifield} "
                                    "must be a non-negative int"
                                )
                        if not isinstance(obs.get("restack_needed"), bool):
                            errors.append(
                                f"story {sk}.prs[{pidx}].observed.restack_needed must be a bool"
                            )

        if _has_dep_cycle(stories):
            errors.append("story deps contain a cycle")

    # needs
    needs = state.get("needs")
    if not isinstance(needs, list):
        errors.append("needs must be a list")
    else:
        for idx, need in enumerate(needs):
            if not isinstance(need, dict):
                errors.append(f"needs[{idx}] must be an object")
                continue
            if not isinstance(need.get("id"), str) or not need["id"]:
                errors.append(f"needs[{idx}].id must be a non-empty string")
            if not isinstance(need.get("since"), str):
                errors.append(f"needs[{idx}].since must be a string")
            ask = need.get("ask")
            if not isinstance(ask, str) or len(ask) > 200:
                errors.append(f"needs[{idx}].ask must be a string <= 200 chars")
            nstory = need.get("story")
            if not isinstance(nstory, str):
                errors.append(f"needs[{idx}].story must be a string")
            elif nstory and nstory not in story_keys:
                errors.append(f"needs[{idx}].story names unknown story: {nstory!r}")
            err = validate_link(need.get("link"))
            if err:
                errors.append(f"needs[{idx}].link: {err}")
            if need.get("until") not in NEED_UNTIL_VALUES:
                errors.append(f"needs[{idx}].until invalid: {need.get('until')!r}")
            for nullable_str in ("resolved_at", "dm_at"):
                val = need.get(nullable_str)
                if val is not None and not isinstance(val, str):
                    errors.append(f"needs[{idx}].{nullable_str} must be null or string")

    # watch
    watch = state.get("watch")
    watch_pairs: set[tuple[str, int]] = set()
    if not isinstance(watch, list):
        errors.append("watch must be a list")
    else:
        for idx, row in enumerate(watch):
            if not isinstance(row, dict):
                errors.append(f"watch[{idx}] must be an object")
                continue
            wrepo = row.get("repo")
            wnum = row.get("number")
            if not isinstance(wrepo, str) or not wrepo:
                errors.append(f"watch[{idx}].repo must be a non-empty string")
            if not _is_int(wnum) or wnum <= 0:
                errors.append(f"watch[{idx}].number must be a positive int")
            if isinstance(wrepo, str) and wrepo and _is_int(wnum) and wnum > 0:
                pair = (wrepo, wnum)
                if pair in watch_pairs:
                    errors.append(f"duplicate watch PR {wrepo}#{wnum}")
                if pair in story_pr_pairs:
                    errors.append(f"watch PR {wrepo}#{wnum} duplicates a story PR")
                watch_pairs.add(pair)
            overlaps = row.get("overlaps")
            if not isinstance(overlaps, list) or not all(isinstance(s, str) for s in overlaps):
                errors.append(f"watch[{idx}].overlaps must be a list of strings")
            else:
                for skey in overlaps:
                    if skey not in story_keys:
                        errors.append(f"watch[{idx}].overlaps names unknown story: {skey!r}")
            wnote = row.get("note")
            if not isinstance(wnote, str) or len(wnote) > 200:
                errors.append(f"watch[{idx}].note must be a string <= 200 chars")
            if not isinstance(row.get("thread"), str):
                errors.append(f"watch[{idx}].thread must be a string")
            wobs = row.get("observed")
            if not isinstance(wobs, dict):
                errors.append(f"watch[{idx}].observed must be an object")
            else:
                if wobs.get("pr_state") not in PR_STATES:
                    errors.append(
                        f"watch[{idx}].observed.pr_state invalid: {wobs.get('pr_state')!r}"
                    )
                for sfield in ("head", "author"):
                    if not isinstance(wobs.get(sfield), str):
                        errors.append(f"watch[{idx}].observed.{sfield} must be a string")

    # manifests
    manifests = state.get("manifests")
    if not isinstance(manifests, list):
        errors.append("manifests must be a list")
    else:
        if len(manifests) > 5:
            errors.append("manifests must have at most 5 entries")
        for idx, mf in enumerate(manifests):
            if not isinstance(mf, dict):
                errors.append(f"manifests[{idx}] must be an object")
                continue
            if not isinstance(mf.get("id"), str) or not mf["id"]:
                errors.append(f"manifests[{idx}].id must be a non-empty string")
            if not isinstance(mf.get("at"), str):
                errors.append(f"manifests[{idx}].at must be a string")
            heads = mf.get("heads")
            if not isinstance(heads, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in heads.items()
            ):
                errors.append(f"manifests[{idx}].heads must be an object of string->string")
            if mf.get("result") not in MANIFEST_RESULTS:
                errors.append(f"manifests[{idx}].result invalid: {mf.get('result')!r}")
            criteria = mf.get("criteria")
            if (
                not isinstance(criteria, dict)
                or not _is_int(criteria.get("passed"))
                or criteria["passed"] < 0
                or not _is_int(criteria.get("total"))
                or criteria["total"] < 0
            ):
                errors.append(f"manifests[{idx}].criteria must have non-negative int passed/total")

    return errors


# --- Domain mutations ---


def add_epic(state: dict[str, Any], key: str, title: str) -> None:
    if state["feature"]["kind"] == "epic":
        raise Invalid("cannot add epics when root feature.kind is epic")
    if not is_valid_key(key):
        raise Invalid(f"invalid epic key: {key!r}")
    existing = (
        {state["feature"]["key"]}
        | {e["key"] for e in state["epics"]}
        | {s["key"] for s in state["stories"]}
    )
    if key in existing:
        raise Invalid(f"duplicate key: {key}")
    state["epics"].append({"key": key, "title": title, "jira_status": ""})


def add_story(
    state: dict[str, Any],
    key: str,
    epic: str,
    title: str,
    repo: str,
    deps: list[str] | None = None,
    base: dict[str, Any] | None = None,
) -> None:
    if not is_valid_key(key):
        raise Invalid(f"invalid story key: {key!r}")
    existing = (
        {state["feature"]["key"]}
        | {e["key"] for e in state["epics"]}
        | {s["key"] for s in state["stories"]}
    )
    if key in existing:
        raise Invalid(f"duplicate key: {key}")
    if state["feature"]["kind"] == "epic":
        if epic != state["feature"]["key"]:
            raise Invalid(f"story epic must be root key {state['feature']['key']}")
    else:
        if epic not in {e["key"] for e in state["epics"]}:
            raise Invalid(f"unknown epic: {epic}")
    dep_list = list(deps or [])
    story_keys = {s["key"] for s in state["stories"]}
    for dep in dep_list:
        if dep == key:
            raise Invalid(f"story {key} cannot depend on itself")
        if dep not in story_keys:
            raise Invalid(f"unknown dependency story: {dep}")
    base_obj = dict(base) if base is not None else {"kind": "main"}
    if base_obj.get("kind") == "story":
        if base_obj.get("key") not in story_keys:
            raise Invalid(f"unknown base story: {base_obj.get('key')!r}")
        if not is_valid_sha(base_obj.get("at")):
            raise Invalid(f"invalid base SHA: {base_obj.get('at')!r}")
    elif base_obj.get("kind") != "main":
        raise Invalid(f"invalid base kind: {base_obj.get('kind')!r}")

    state["stories"].append(
        {
            "key": key,
            "epic": epic,
            "title": title,
            "jira_status": "",
            "repo": repo,
            "deps": dep_list,
            "base": base_obj,
            "plan_file": "",
            "cycle": {"kind": "plan", "thread": "", "status": "queued", "since": clock.now()},
            "cycles_done": [],
            "no_pr": False,
            "build_worktree": "",
            "notes": {},
            "prs": [],
        }
    )


def set_story_cycle(
    state: dict[str, Any],
    key: str,
    kind: str,
    status: str,
    thread: str | None = None,
    no_pr: bool = False,
) -> None:
    if kind not in STORY_CYCLE_KINDS:
        raise Invalid(f"invalid story cycle kind: {kind!r}")
    if status not in CYCLE_STATUSES:
        raise Invalid(f"invalid cycle status: {status!r}")
    if no_pr and not (kind == "build" and status == "done"):
        raise Invalid("--no-pr is only valid with --kind build --status done")
    story = _find_story(state, key)
    cycle = story["cycle"]
    changed = cycle["kind"] != kind or cycle["status"] != status
    cycle["kind"] = kind
    cycle["status"] = status
    if thread is not None:
        cycle["thread"] = thread
    if changed:
        cycle["since"] = clock.now()
    if status == "done" and kind not in story["cycles_done"]:
        story["cycles_done"].append(kind)
    if no_pr:
        story["no_pr"] = True


def set_story_plan(state: dict[str, Any], key: str, plan_file: str) -> None:
    story = _find_story(state, key)
    story["plan_file"] = plan_file


def set_story_note(
    state: dict[str, Any],
    key: str,
    source: str,
    text: str,
    links: list[dict[str, Any]] | None = None,
) -> None:
    if source not in NOTE_SOURCES:
        raise Invalid(f"invalid note source: {source!r}")
    if len(text) > 200:
        raise Invalid("note text must be at most 200 characters")
    link_list = list(links or [])
    for lk in link_list:
        err = validate_link(lk)
        if err:
            raise Invalid(err)
    story = _find_story(state, key)
    if text == "":
        story["notes"].pop(source, None)
        return
    existing = story["notes"].get(source)
    if (
        isinstance(existing, dict)
        and existing.get("text") == text
        and existing.get("links") == link_list
    ):
        return
    story["notes"][source] = {"text": text, "links": link_list, "at": clock.now()}


def set_story_base(state: dict[str, Any], key: str, base: dict[str, Any]) -> None:
    story = _find_story(state, key)
    if base.get("kind") == "main":
        story["base"] = {"kind": "main"}
        return
    if base.get("kind") == "story":
        bkey = base.get("key")
        bat = base.get("at")
        if bkey == key:
            raise Invalid(f"story {key} cannot use itself as base")
        if bkey not in {s["key"] for s in state["stories"]}:
            raise Invalid(f"unknown base story: {bkey!r}")
        if not is_valid_sha(bat):
            raise Invalid(f"invalid base SHA: {bat!r}")
        story["base"] = {"kind": "story", "key": bkey, "at": bat}
        return
    raise Invalid(f"invalid base kind: {base.get('kind')!r}")


def set_story_deps(state: dict[str, Any], key: str, deps: list[str]) -> None:
    story = _find_story(state, key)
    story_keys = {s["key"] for s in state["stories"]}
    for dep in deps:
        if dep == key:
            raise Invalid(f"story {key} cannot depend on itself")
        if dep not in story_keys:
            raise Invalid(f"unknown dependency story: {dep}")
    old_deps = story["deps"]
    story["deps"] = list(deps)
    if _has_dep_cycle(state["stories"]):
        story["deps"] = old_deps
        raise Invalid(f"dependency cycle involving {key}")


def drop_story(state: dict[str, Any], key: str) -> None:
    story = _find_story(state, key)
    if story["prs"]:
        raise Invalid(f"cannot drop story {key}: has tracked PRs")
    for other in state["stories"]:
        if other["key"] == key:
            continue
        if key in other["deps"]:
            raise Invalid(f"cannot drop story {key}: {other['key']} depends on it")
        if other["base"].get("kind") == "story" and other["base"].get("key") == key:
            raise Invalid(f"cannot drop story {key}: {other['key']} uses it as base")
    for need in state["needs"]:
        if need.get("story") == key and need.get("resolved_at") is None:
            raise Invalid(f"cannot drop story {key}: open need {need['id']} names it")
    state["stories"] = [s for s in state["stories"] if s["key"] != key]
    for row in state["watch"]:
        row["overlaps"] = [s for s in row["overlaps"] if s != key]
    for need in state["needs"]:
        if need.get("story") == key:
            need["story"] = ""


def set_story_worktree(state: dict[str, Any], key: str, path: str) -> None:
    if not os.path.isabs(path):
        raise Invalid(f"worktree must be an absolute path: {path!r}")
    story = _find_story(state, key)
    story["build_worktree"] = path


def add_pr(
    state: dict[str, Any],
    story_key: str,
    number: int,
    branch: str,
    worktree: str = "",
) -> None:
    story = _find_story(state, story_key)
    if not _is_int(number) or number <= 0:
        raise Invalid(f"PR number must be a positive integer: {number!r}")
    if not is_valid_branch(branch):
        raise Invalid(f"invalid branch name: {branch!r}")
    if worktree and not os.path.isabs(worktree):
        raise Invalid(f"worktree must be an absolute path: {worktree!r}")
    repo = story["repo"]
    for other in state["stories"]:
        if other["repo"] == repo and any(p["number"] == number for p in other["prs"]):
            raise Invalid(f"duplicate PR {repo}#{number}")
    for row in state["watch"]:
        if row["repo"] == repo and row["number"] == number:
            raise Invalid(f"PR {repo}#{number} is already in watch")
    story["prs"].append(
        {
            "number": number,
            "branch": branch,
            "worktree": worktree,
            "handler": "orchestrator",
            "cycle": {
                "kind": "pr-review",
                "thread": "",
                "status": "queued",
                "since": clock.now(),
            },
            "cycles_done": [],
            "fix_head": {"ci": "", "bot": ""},
            "observed": {
                "pr_state": "draft",
                "head": "",
                "ci": "none",
                "bot": "none",
                "bot_head": "",
                "bot_open_threads": 0,
                "human_open": 0,
                "restack_needed": False,
            },
        }
    )


def set_pr_worktree(state: dict[str, Any], story_key: str, number: int, path: str) -> None:
    if not os.path.isabs(path):
        raise Invalid(f"worktree must be an absolute path: {path!r}")
    story = _find_story(state, story_key)
    pr = _find_pr(story, number)
    pr["worktree"] = path


def set_pr_cycle(
    state: dict[str, Any],
    story_key: str,
    number: int,
    kind: str,
    status: str,
    thread: str | None = None,
) -> None:
    if kind not in PR_CYCLE_KINDS:
        raise Invalid(f"invalid PR cycle kind: {kind!r}")
    if status not in CYCLE_STATUSES:
        raise Invalid(f"invalid cycle status: {status!r}")
    story = _find_story(state, key=story_key)
    pr = _find_pr(story, number)
    cycle = pr["cycle"]
    changed = cycle["kind"] != kind or cycle["status"] != status
    cycle["kind"] = kind
    cycle["status"] = status
    if thread is not None:
        cycle["thread"] = thread
    if changed:
        cycle["since"] = clock.now()
    if status == "done" and kind not in pr["cycles_done"]:
        pr["cycles_done"].append(kind)
    if kind == "pr-review" and status == "running":
        obs = pr["observed"]
        head = obs.get("head", "")
        if obs.get("ci") == "red":
            pr["fix_head"]["ci"] = head
        if (
            head
            and obs.get("bot_head") == head
            and (obs.get("bot") == "changes" or obs.get("bot_open_threads", 0) > 0)
        ):
            pr["fix_head"]["bot"] = head


def set_pr_handler(state: dict[str, Any], story_key: str, number: int, handler: str) -> None:
    if handler not in HANDLERS:
        raise Invalid(f"invalid handler: {handler!r}")
    story = _find_story(state, story_key)
    pr = _find_pr(story, number)
    pr["handler"] = handler


def add_need(
    state: dict[str, Any],
    ask: str,
    link: dict[str, Any],
    story: str = "",
    until: str = "manual",
) -> str:
    if len(ask) > 200:
        raise Invalid("need ask must be at most 200 characters")
    if until not in NEED_UNTIL_VALUES:
        raise Invalid(f"invalid need until: {until!r}")
    if story and story not in {s["key"] for s in state["stories"]}:
        raise Invalid(f"unknown story: {story}")
    err = validate_link(link)
    if err:
        raise Invalid(err)
    max_num = 0
    for need in state["needs"]:
        m = NEED_ID_RE.fullmatch(str(need.get("id", "")))
        if m:
            max_num = max(max_num, int(m.group(1)))
    new_id = f"N-{max_num + 1}"
    state["needs"].append(
        {
            "id": new_id,
            "since": clock.now(),
            "ask": ask,
            "story": story,
            "link": link,
            "until": until,
            "resolved_at": None,
            "dm_at": None,
        }
    )
    return new_id


def resolve_need(state: dict[str, Any], need_id: str) -> None:
    for need in state["needs"]:
        if need.get("id") == need_id:
            need["resolved_at"] = clock.now()
            return
    raise Invalid(f"unknown need: {need_id}")


def add_watch(
    state: dict[str, Any],
    repo: str,
    number: int,
    overlaps: list[str] | None = None,
) -> None:
    if not repo:
        raise Invalid("watch repo must be non-empty")
    if not _is_int(number) or number <= 0:
        raise Invalid(f"watch PR number must be a positive integer: {number!r}")
    overlap_list = list(overlaps or [])
    story_keys = {s["key"] for s in state["stories"]}
    for skey in overlap_list:
        if skey not in story_keys:
            raise Invalid(f"unknown story in overlaps: {skey}")
    for row in state["watch"]:
        if row["repo"] == repo and row["number"] == number:
            raise Invalid(f"duplicate watch PR {repo}#{number}")
    for story in state["stories"]:
        if story["repo"] == repo and any(p["number"] == number for p in story["prs"]):
            raise Invalid(f"PR {repo}#{number} is already tracked on story {story['key']}")
    state["watch"].append(
        {
            "repo": repo,
            "number": number,
            "overlaps": overlap_list,
            "observed": {"pr_state": "none", "head": "", "author": ""},
            "note": "",
            "thread": "",
        }
    )


def remove_watch(state: dict[str, Any], repo: str, number: int) -> None:
    before = len(state["watch"])
    state["watch"] = [
        row for row in state["watch"] if not (row["repo"] == repo and row["number"] == number)
    ]
    if len(state["watch"]) == before:
        raise Invalid(f"unknown watch PR {repo}#{number}")


def set_watch_note(state: dict[str, Any], repo: str, number: int, text: str) -> None:
    if len(text) > 200:
        raise Invalid("watch note must be at most 200 characters")
    row = _find_watch(state, repo, number)
    row["note"] = text


def set_watch_thread(state: dict[str, Any], repo: str, number: int, thread_id: str) -> None:
    row = _find_watch(state, repo, number)
    row["thread"] = thread_id


def set_thread(state: dict[str, Any], role: str, thread_id: str) -> None:
    if role not in THREAD_ROLES:
        raise Invalid(f"invalid thread role: {role!r}")
    if role == "e2e":
        if thread_id not in state["threads"]["e2e"]:
            state["threads"]["e2e"].append(thread_id)
    else:
        state["threads"][role] = thread_id


def remove_thread(state: dict[str, Any], role: str, thread_id: str) -> None:
    if role != "e2e":
        raise Invalid("thread remove is only supported for role e2e")
    e2e_list = state["threads"]["e2e"]
    if thread_id not in e2e_list:
        raise Invalid(f"unknown e2e thread: {thread_id}")
    e2e_list.remove(thread_id)


def set_setting(state: dict[str, Any], path: str, raw_value: str) -> None:
    try:
        parsed: Any = json.loads(raw_value)
    except json.JSONDecodeError:
        parsed = raw_value

    settings = state["settings"]
    if path in ("caps.build", "caps.total"):
        field = path.split(".", 1)[1]
        if not _is_int(parsed) or parsed < 1:
            raise Invalid(f"{path} must be an integer >= 1")
        settings["caps"][field] = parsed
        return
    if path == "e2e.settle_hours":
        if not _is_int(parsed) or parsed < 1:
            raise Invalid("e2e.settle_hours must be an integer >= 1")
        settings["e2e"]["settle_hours"] = parsed
        return
    if path == "e2e.rebuild":
        if parsed not in REBUILD_MODES:
            raise Invalid("e2e.rebuild must be warm or cold")
        settings["e2e"]["rebuild"] = parsed
        return
    if path == "e2e.auto_include_authors":
        if not isinstance(parsed, list) or not all(isinstance(a, str) for a in parsed):
            raise Invalid("e2e.auto_include_authors must be a JSON list of strings")
        settings["e2e"]["auto_include_authors"] = parsed
        return
    if path == "need_age_dm_minutes":
        if not _is_int(parsed) or parsed < 1:
            raise Invalid("need_age_dm_minutes must be an integer >= 1")
        settings["need_age_dm_minutes"] = parsed
        return
    raise Invalid(f"unknown setting path: {path!r}")
