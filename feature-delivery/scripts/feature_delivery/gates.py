from __future__ import annotations

import hashlib
import heapq
import json
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from feature_delivery import clock, model, textsafe

_MANIFEST_ID_RE = re.compile(r"^M-([0-9]+)$")
_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")


class PulseBusy(Exception):
    pass


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _parse_pr_key(key: str) -> tuple[str, int]:
    if "#" not in key:
        raise model.Invalid(f"invalid PR key (expected repo#number): {key!r}")
    repo, num_str = key.rsplit("#", 1)
    if not textsafe.is_valid_repo(repo) or not _POS_INT_RE.fullmatch(num_str):
        raise model.Invalid(f"invalid PR key (expected repo#number): {key!r}")
    return repo, int(num_str)


def e2e_light(state: dict[str, Any], repo: str, number: int) -> str:
    pr_key = f"{repo}#{number}"
    pr_head: str | None = None
    for story in state.get("stories", []):
        if story.get("repo") == repo:
            for pr in story.get("prs", []):
                if pr.get("number") == number:
                    pr_head = (pr.get("observed") or {}).get("head", "")
                    break
        if pr_head is not None:
            break
    if pr_head is None:
        for row in state.get("watch", []):
            if row.get("repo") == repo and row.get("number") == number:
                pr_head = (row.get("observed") or {}).get("head", "")
                break

    for mf in reversed(state.get("manifests", [])):
        heads = mf.get("heads") or {}
        if pr_key in heads:
            if heads[pr_key] != (pr_head or ""):
                return "stale"
            return str(mf.get("result", "none"))
    return "none"


def record_manifest(
    state: dict[str, Any],
    heads: dict[str, str],
    result: str,
    passed: int,
    total: int,
    now: str | None = None,
) -> str:
    if result not in model.MANIFEST_RESULTS:
        raise model.Invalid(f"invalid manifest result: {result!r}")
    if (
        isinstance(passed, bool)
        or not isinstance(passed, int)
        or passed < 0
        or isinstance(total, bool)
        or not isinstance(total, int)
        or total < 0
        or passed > total
    ):
        raise model.Invalid(f"invalid manifest criteria: passed={passed!r}, total={total!r}")
    if not isinstance(heads, dict) or not heads:
        raise model.Invalid("manifest heads must be a non-empty mapping")

    known_prs: set[tuple[str, int]] = set()
    for story in state.get("stories", []):
        repo = story.get("repo", "")
        for pr in story.get("prs", []):
            known_prs.add((repo, pr["number"]))
    for row in state.get("watch", []):
        known_prs.add((row["repo"], row["number"]))

    clean_heads: dict[str, str] = {}
    for raw_key, sha in heads.items():
        repo, num = _parse_pr_key(raw_key)
        if (repo, num) not in known_prs:
            raise model.Invalid(f"unknown PR in manifest heads: {raw_key}")
        if not model.is_valid_sha(sha):
            raise model.Invalid(f"invalid SHA for {raw_key}: {sha!r}")
        clean_heads[f"{repo}#{num}"] = sha

    max_num = 0
    for mf in state.get("manifests", []):
        m = _MANIFEST_ID_RE.fullmatch(str(mf.get("id", "")))
        if m:
            max_num = max(max_num, int(m.group(1)))
    mf_id = f"M-{max_num + 1}"
    ts = now if now is not None else clock.now()

    state["manifests"].append(
        {
            "id": mf_id,
            "at": ts,
            "heads": clean_heads,
            "result": result,
            "criteria": {"passed": passed, "total": total},
        }
    )
    state["manifests"] = state["manifests"][-5:]
    return mf_id


def _stories_in_dep_order(stories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(stories) <= 1:
        return list(stories)
    key_to_idx = {s["key"]: idx for idx, s in enumerate(stories)}
    in_degree = [0] * len(stories)
    dependents: list[list[int]] = [[] for _ in stories]
    for idx, story in enumerate(stories):
        seen_deps: set[int] = set()
        for dep in story.get("deps", []):
            d_idx = key_to_idx.get(dep)
            if d_idx is not None and d_idx not in seen_deps:
                seen_deps.add(d_idx)
                in_degree[idx] += 1
                dependents[d_idx].append(idx)

    heap = [idx for idx, deg in enumerate(in_degree) if deg == 0]
    heapq.heapify(heap)
    ordered: list[dict[str, Any]] = []
    emitted = [False] * len(stories)
    while heap:
        idx = heapq.heappop(heap)
        emitted[idx] = True
        ordered.append(stories[idx])
        for dep_idx in dependents[idx]:
            in_degree[dep_idx] -= 1
            if in_degree[dep_idx] == 0:
                heapq.heappush(heap, dep_idx)

    if len(ordered) < len(stories):
        for idx, story in enumerate(stories):
            if not emitted[idx]:
                ordered.append(story)
    return ordered


def _is_settled(head_since: Any, now_dt: datetime | None, settle_hours: int) -> bool:
    if not isinstance(head_since, str) or not head_since or now_dt is None:
        return False
    since_dt = _parse_iso(head_since)
    if since_dt is None:
        return False
    return (now_dt - since_dt) >= timedelta(hours=settle_hours)


def next_cycles(state: dict[str, Any], now: str) -> dict[str, Any]:
    now_dt = _parse_iso(now)
    stories = state.get("stories", [])
    story_map = {s["key"]: s for s in stories}
    cursors = state.get("cursors", {})
    settle_hours = int(state["settings"]["e2e"]["settle_hours"])

    candidates: list[dict[str, Any]] = []
    for story in _stories_in_dep_order(stories):
        skey = story["key"]
        scyc = story["cycle"]
        if scyc["status"] not in ("running", "blocked"):
            sdone = set(story.get("cycles_done", []))
            if "plan" not in sdone:
                candidates.append({"story": skey, "kind": "plan"})
            elif "plan-review" not in sdone:
                candidates.append({"story": skey, "kind": "plan-review"})
            elif "build" not in sdone and all(
                "build" in story_map[d]["cycles_done"]
                for d in story.get("deps", [])
                if d in story_map
            ):
                candidates.append({"story": skey, "kind": "build"})

        # Check whether this story needs restack from its base story's first PR
        base = story.get("base") or {"kind": "main"}
        restack_ready = False
        if base.get("kind") == "story":
            parent = story_map.get(base.get("key", ""))
            if parent and parent.get("prs"):
                parent_pr = parent["prs"][0]
                p_obs = parent_pr["observed"]
                p_state = p_obs.get("pr_state", "none")
                p_head = p_obs.get("head", "")
                if p_state == "merged":
                    restack_ready = True
                elif p_head and p_head != base.get("at"):
                    p_ckey = f"{parent['repo']}#{parent_pr['number']}"
                    p_cur = cursors.get(p_ckey)
                    head_since = p_cur.get("head_since") if isinstance(p_cur, dict) else None
                    if _is_settled(head_since, now_dt, settle_hours):
                        restack_ready = True

        for pr in story.get("prs", []):
            obs = pr["observed"]
            pr_state = obs.get("pr_state", "none")
            pcyc = pr["cycle"]
            pstatus = pcyc["status"]
            if pr_state in ("merged", "closed") or pstatus == "blocked":
                continue

            if restack_ready:
                if pstatus == "running":
                    if pcyc["kind"] == "post-ready":
                        candidates.append(
                            {
                                "story": skey,
                                "kind": "restack",
                                "number": pr["number"],
                                "supersedes_thread": pcyc["thread"],
                            }
                        )
                else:
                    candidates.append({"story": skey, "kind": "restack", "number": pr["number"]})
                continue

            if pstatus == "running":
                continue

            if pr_state == "draft":
                head = obs.get("head", "")
                fix_head = pr.get("fix_head") or {"ci": "", "bot": ""}
                need_review = (
                    "pr-review" not in pr.get("cycles_done", [])
                    or (obs.get("ci") == "red" and fix_head.get("ci") != head)
                    or (
                        bool(head)
                        and obs.get("bot_head") == head
                        and (obs.get("bot") == "changes" or obs.get("bot_open_threads", 0) > 0)
                        and fix_head.get("bot") != head
                    )
                )
                if need_review:
                    candidates.append({"story": skey, "kind": "pr-review", "number": pr["number"]})
            elif pr_state == "ready":
                if pcyc["kind"] != "post-ready" or pstatus == "queued":
                    candidates.append({"story": skey, "kind": "post-ready", "number": pr["number"]})

    caps = state["settings"]["caps"]
    cap_build = int(caps["build"])
    cap_total = int(caps["total"])

    running_total = 0
    running_build = 0
    for story in stories:
        if story["cycle"]["status"] == "running":
            running_total += 1
            if story["cycle"]["kind"] == "build":
                running_build += 1
        for pr in story.get("prs", []):
            if pr["cycle"]["status"] == "running":
                running_total += 1

    dispatch: list[dict[str, Any]] = []
    waiting = 0
    accepted_non_superseding = 0
    accepted_build = 0

    for cand in candidates:
        if "supersedes_thread" in cand:
            dispatch.append(cand)
            continue
        if accepted_non_superseding + running_total >= cap_total:
            waiting += 1
            continue
        if cand["kind"] == "build" and accepted_build + running_build >= cap_build:
            waiting += 1
            continue
        dispatch.append(cand)
        accepted_non_superseding += 1
        if cand["kind"] == "build":
            accepted_build += 1

    return {"dispatch": dispatch, "waiting": waiting}


def _find_story_and_pr(
    state: dict[str, Any], key: str, number: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    for story in state.get("stories", []):
        if story.get("key") == key:
            for pr in story.get("prs", []):
                if pr.get("number") == number:
                    return story, pr
            raise model.Invalid(f"unknown PR #{number} on story {key}")
    raise model.Invalid(f"unknown story: {key}")


def gate_ready(state: dict[str, Any], key: str, number: int) -> list[str]:
    story, pr = _find_story_and_pr(state, key, number)
    obs = pr["observed"]
    reasons: list[str] = []

    if obs["pr_state"] != "draft":
        reasons.append(f"PR state is {obs['pr_state']}, expected draft")

    if "pr-review" not in pr.get("cycles_done", []):
        reasons.append("pr-review cycle is not done")

    head = obs.get("head", "")
    head_short = head[:7] if head else "none"
    if obs["ci"] != "green":
        reasons.append(f"ci is {obs['ci']} on {head_short}")

    if head and obs.get("bot_head") == head:
        if obs.get("bot") == "changes":
            reasons.append(f"review bot requested changes on {head_short}")
        if obs.get("bot_open_threads", 0) > 0:
            reasons.append(f"review bot has {obs['bot_open_threads']} open threads on {head_short}")

    story_map = {s["key"]: s for s in state.get("stories", [])}
    for dep_key in story.get("deps", []):
        dep_story = story_map.get(dep_key)
        if dep_story is None:
            reasons.append(f"dependency {dep_key} is unknown")
            continue
        if dep_story.get("no_pr"):
            continue
        dep_prs = dep_story.get("prs", [])
        if not dep_prs:
            reasons.append(f"dependency {dep_key} has no PR")
            continue
        for dpr in dep_prs:
            dp_state = dpr["observed"]["pr_state"]
            if dp_state not in ("ready", "merged"):
                reasons.append(f"dependency {dep_key} has a PR that is {dp_state}")
                break

    repo = story["repo"]
    for need in state.get("needs", []):
        if need.get("resolved_at") is not None:
            continue
        lk = need.get("link") or {}
        if (
            lk.get("kind") in ("pr", "pr-comment", "pr-review-comment")
            and lk.get("repo") == repo
            and lk.get("number") == number
        ):
            reasons.append(f"need {need['id']} is open for this PR")

    return reasons


def merge_recommend_reasons_for_obs(obs: dict[str, Any], light: str) -> list[str]:
    reasons: list[str] = []

    if obs["pr_state"] != "ready":
        reasons.append(f"PR state is {obs['pr_state']}, expected ready")

    head = obs.get("head", "")
    head_short = head[:7] if head else "none"
    if obs["ci"] != "green":
        reasons.append(f"ci is {obs['ci']} on {head_short}")

    if obs["bot"] != "approved":
        reasons.append(f"review bot state is {obs['bot']}, expected approved")
    elif not head or obs.get("bot_head") != head:
        bot_short = obs["bot_head"][:7] if obs.get("bot_head") else "none"
        reasons.append(f"review bot approved {bot_short} but the head is {head_short}")

    if obs.get("bot_open_threads", 0) > 0:
        reasons.append(f"review bot has {obs['bot_open_threads']} open threads")

    if obs.get("human_open", 0) > 0:
        reasons.append(f"human feedback is open ({obs['human_open']})")

    if light != "pass":
        reasons.append(f"e2e is {light}")

    return reasons


def gate_merge_recommend(state: dict[str, Any], key: str, number: int) -> list[str]:
    story, pr = _find_story_and_pr(state, key, number)
    obs = pr["observed"]
    light = e2e_light(state, story["repo"], number)
    return merge_recommend_reasons_for_obs(obs, light)


def timed_events(
    state: dict[str, Any],
    prof: dict[str, Any],
    now: str,
    lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    now_dt = _parse_iso(now)
    if now_dt is None:
        return []

    cursors = state.setdefault("cursors", {})
    e2e_cfg = state["settings"]["e2e"]
    settle_hours = int(e2e_cfg["settle_hours"])
    auto_authors = list(e2e_cfg.get("auto_include_authors", []))
    need_age_mins = int(state["settings"]["need_age_dm_minutes"])
    watch_timeout_mins = int((prof.get("pulse") or {}).get("watch_timeout_minutes", 60))

    events: list[dict[str, Any]] = []

    # 1. heads-settled
    head_set: dict[str, str] = {}
    all_settled = True
    for story in state.get("stories", []):
        repo = story["repo"]
        for pr in story.get("prs", []):
            obs = pr["observed"]
            if obs.get("pr_state") in ("draft", "ready") and obs.get("head"):
                ckey = f"{repo}#{pr['number']}"
                head_set[ckey] = obs["head"]
                cur = cursors.get(ckey)
                head_since = cur.get("head_since") if isinstance(cur, dict) else None
                if not _is_settled(head_since, now_dt, settle_hours):
                    all_settled = False

    for row in state.get("watch", []):
        obs = row["observed"]
        w_author = obs.get("author", "")
        if (
            obs.get("pr_state") in ("draft", "ready")
            and obs.get("head")
            and any(textsafe.same_login(w_author, a) for a in auto_authors)
        ):
            ckey = f"{row['repo']}#{row['number']}"
            head_set[ckey] = obs["head"]
            cur = cursors.get(ckey)
            head_since = cur.get("head_since") if isinstance(cur, dict) else None
            if not _is_settled(head_since, now_dt, settle_hours):
                all_settled = False

    if head_set and all_settled:
        manifests = state.get("manifests", [])
        newest_heads = manifests[-1].get("heads") if manifests else None
        if newest_heads != head_set:
            canonical = json.dumps(head_set, sort_keys=True, separators=(",", ":"))
            hs_key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if cursors.get("heads-settled") != hs_key:
                cursors["heads-settled"] = hs_key
                events.append(
                    {
                        "at": now,
                        "type": "heads-settled",
                        "story": "",
                        "repo": "",
                        "number": 0,
                        "handler": "orchestrator",
                        "ref": head_set,
                    }
                )

    # 2. need-aged
    seen_needs = list(cursors.get("need-aged", []))
    seen_needs_set = set(seen_needs)
    for need in state.get("needs", []):
        if need.get("resolved_at") is not None:
            continue
        nid = need.get("id", "")
        if not nid or nid in seen_needs_set:
            continue
        since_dt = _parse_iso(need.get("since", ""))
        if since_dt is not None and (now_dt - since_dt) >= timedelta(minutes=need_age_mins):
            seen_needs_set.add(nid)
            seen_needs.append(nid)
            events.append(
                {
                    "at": now,
                    "type": "need-aged",
                    "story": need.get("story", ""),
                    "repo": "",
                    "number": 0,
                    "handler": "orchestrator",
                    "ref": {"need_id": nid},
                }
            )
    if seen_needs:
        cursors["need-aged"] = seen_needs[-500:]

    # 3. unhandled
    if lookup is not None:
        seen_unhandled = list(cursors.get("unhandled", []))
        seen_unhandled_set = set(seen_unhandled)
        for ev_id in state.get("unacked", []):
            if ev_id in seen_unhandled_set:
                continue
            orig = lookup(ev_id)
            if not orig or orig.get("handler") != "watch":
                continue
            orig_dt = _parse_iso(str(orig.get("at", "")))
            if orig_dt is not None and (now_dt - orig_dt) >= timedelta(minutes=watch_timeout_mins):
                seen_unhandled_set.add(ev_id)
                seen_unhandled.append(ev_id)
                events.append(
                    {
                        "at": now,
                        "type": "unhandled",
                        "story": orig.get("story", ""),
                        "repo": orig.get("repo", ""),
                        "number": orig.get("number", 0),
                        "handler": "orchestrator",
                        "ref": {"event": ev_id},
                    }
                )
        if seen_unhandled:
            cursors["unhandled"] = seen_unhandled[-500:]

    return events


def pulse_begin(state: dict[str, Any], now: str, pid: int, token: str | None = None) -> str:
    meta = state["meta"]
    lock = meta.get("pulse_lock")
    if isinstance(lock, dict) and lock.get("at"):
        now_dt = _parse_iso(now)
        lock_dt = _parse_iso(str(lock["at"]))
        if (
            now_dt is not None
            and lock_dt is not None
            and (now_dt - lock_dt) < timedelta(minutes=30)
        ):
            raise PulseBusy("pulse lock is held")
    tok = token if token is not None else secrets.token_hex(8)
    meta["pulse_lock"] = {"at": now, "pid": pid, "token": tok}
    return tok


def pulse_end(
    state: dict[str, Any],
    now: str,
    error: str | None = None,
    token: str | None = None,
) -> int:
    meta = state["meta"]
    lock = meta.get("pulse_lock")
    if token is None or (isinstance(lock, dict) and lock.get("token") == token):
        meta["pulse_lock"] = None
    if error is None:
        meta["last_pulse_ok_at"] = now
        meta["last_pulse_error"] = None
        meta["pulse_failures"] = 0
        return 0
    failures = int(meta.get("pulse_failures", 0)) + 1
    meta["pulse_failures"] = failures
    meta["last_pulse_error"] = textsafe.clean(textsafe.strip_tokens(error), 200)
    return failures


def doorbell(
    state: dict[str, Any],
    now: str,
    lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, str] | None:
    orch_thread = (state.get("threads") or {}).get("orchestrator") or ""
    if not orch_thread:
        raise model.Invalid("no orchestrator thread recorded")

    now_dt = _parse_iso(now)
    unacked = list(state.get("unacked", []))
    unacked_set = set(unacked)

    meta = state["meta"]
    old_rung = meta.get("rung") or {}
    rung = {k: v for k, v in old_rung.items() if k in unacked_set}
    meta["rung"] = rung

    orch_ids: list[str] = []
    if lookup is not None:
        for ev_id in unacked:
            ev = lookup(ev_id)
            if ev is not None and ev.get("handler") == "orchestrator":
                orch_ids.append(ev_id)

    disp = next_cycles(state, now)["dispatch"]

    event_ring = False
    for ev_id in orch_ids:
        if ev_id not in rung:
            event_ring = True
            break
        rung_dt = _parse_iso(str(rung[ev_id]))
        if (
            now_dt is not None
            and rung_dt is not None
            and (now_dt - rung_dt) >= timedelta(minutes=60)
        ):
            event_ring = True
            break

    last_ring_at = meta.get("last_ring_at")
    last_ring_aged = True
    if last_ring_at and now_dt is not None:
        last_dt = _parse_iso(str(last_ring_at))
        if last_dt is not None:
            last_ring_aged = (now_dt - last_dt) >= timedelta(minutes=60)

    disp_ring = bool(disp) and (disp != meta.get("last_dispatchable") or last_ring_aged)

    if not disp:
        meta["last_dispatchable"] = []

    if not (event_ring or disp_ring):
        return None

    for ev_id in orch_ids:
        rung[ev_id] = now
    meta["last_ring_at"] = now
    meta["last_dispatchable"] = disp

    events_part = " ".join(orch_ids) if orch_ids else "none"
    fkey = state["feature"]["key"]
    message = (
        f"[featctl doorbell {fkey}; automatic, not from the user] "
        f"events: {events_part}; dispatchable: {len(disp)}. "
        "Run: events list --unacked --handler orchestrator; next"
    )
    return {"thread": orch_thread, "message": message}
