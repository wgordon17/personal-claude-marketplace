from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from feature_delivery import gates, textsafe


@dataclass(frozen=True)
class _RenderIndex:
    latest_manifest_by_pr: dict[str, tuple[str, str]]
    stories_by_epic: dict[str, list[dict[str, Any]]]
    needs_by_story: dict[str, list[dict[str, Any]]]
    needs_by_pr: dict[tuple[str, int], list[dict[str, Any]]]


def _build_render_index(state: dict[str, Any], open_needs: list[dict[str, Any]]) -> _RenderIndex:
    latest_manifest_by_pr: dict[str, tuple[str, str]] = {}
    for mf in reversed(state.get("manifests") or []):
        result = str(mf.get("result", "none"))
        for pr_key, head_sha in (mf.get("heads") or {}).items():
            if pr_key not in latest_manifest_by_pr:
                latest_manifest_by_pr[str(pr_key)] = (str(head_sha), result)

    stories_by_epic: dict[str, list[dict[str, Any]]] = {}
    for st in state.get("stories") or []:
        epic_key = st.get("epic")
        if isinstance(epic_key, str) and epic_key:
            stories_by_epic.setdefault(epic_key, []).append(st)

    needs_by_story: dict[str, list[dict[str, Any]]] = {}
    needs_by_pr: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for need in open_needs:
        skey = need.get("story")
        if isinstance(skey, str) and skey:
            needs_by_story.setdefault(skey, []).append(need)
        lk = need.get("link") or {}
        if lk.get("kind") in ("pr", "pr-comment", "pr-review-comment"):
            lk_repo = lk.get("repo")
            lk_num = lk.get("number")
            if (
                isinstance(lk_repo, str)
                and isinstance(lk_num, int)
                and not isinstance(lk_num, bool)
            ):
                needs_by_pr.setdefault((lk_repo, lk_num), []).append(need)

    return _RenderIndex(
        latest_manifest_by_pr=latest_manifest_by_pr,
        stories_by_epic=stories_by_epic,
        needs_by_story=needs_by_story,
        needs_by_pr=needs_by_pr,
    )


_SIZE_BUDGET_BYTES = 60_000

_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
)

_STYLE_BLOCK = """<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 12px 16px;
    color: var(--foreground);
    font-family: var(--font-sans);
    font-size: 13px;
    line-height: 1.45;
  }
  a { color: var(--primary); text-decoration: none; }
  a:hover { text-decoration: underline; }
  h2 {
    font-size: 14px;
    font-weight: 600;
    margin: 14px 0 6px;
    color: var(--foreground);
  }
  .banner {
    padding: 8px 12px;
    margin-bottom: 12px;
    border: 1px solid var(--destructive);
    border-radius: var(--radius);
    background: var(--warning-surface);
    color: var(--destructive);
    font-weight: 600;
  }
  .needs-box {
    padding: 8px 12px;
    margin-bottom: 12px;
    border: 1px solid var(--warning);
    border-radius: var(--radius);
    background: var(--warning-surface);
  }
  .needs-title { font-weight: 600; margin-bottom: 4px; }
  .need-item { margin: 2px 0; }
  table {
    width: 100%;
    border-collapse: collapse;
    margin-bottom: 12px;
  }
  th, td {
    border: 1px solid var(--border);
    padding: 6px 8px;
    text-align: left;
    vertical-align: top;
  }
  th {
    font-weight: 600;
    color: var(--muted-foreground);
  }
  .muted { color: var(--muted-foreground); }
  .line { margin-top: 2px; }
  .pill {
    display: inline-block;
    padding: 1px 6px;
    margin: 1px 2px 1px 0;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    font-size: 11px;
    font-weight: 500;
    white-space: nowrap;
  }
  .pill-neutral { color: var(--muted-foreground); border-color: var(--border); }
  .pill-muted { color: var(--muted-foreground); border-color: var(--border); }
  .pill-info { color: var(--info); border-color: var(--info); }
  .pill-primary { color: var(--primary); border-color: var(--primary); }
  .pill-success { color: var(--success); border-color: var(--success); }
  .pill-warning {
    color: var(--warning);
    border-color: var(--warning);
    background: var(--warning-surface);
  }
  .pill-destructive {
    color: var(--destructive);
    border-color: var(--destructive);
    background: var(--warning-surface);
  }
  .legend {
    margin-top: 8px;
    font-size: 12px;
    color: var(--muted-foreground);
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
  }
</style>"""

_NEUTRAL_PILL_CLASS = "pill-neutral"

_PILL_CLASSES: dict[str, str] = {
    # PR states
    "draft": "pill-muted",
    "ready": "pill-info",
    "merged": "pill-success",
    "closed": "pill-muted",
    "none": "pill-muted",
    # Review bot states
    "CR paused": "pill-warning",
    "CR changes": "pill-destructive",
    "CR open": "pill-warning",
    "CR ✓": "pill-success",
    "CR reviewed": "pill-info",
    "CR –": "pill-muted",
    # CI states
    "ci:green": "pill-success",
    "ci:red": "pill-destructive",
    "ci:running": "pill-info",
    "ci:none": "pill-muted",
    # E2E light states
    "e2e:pass": "pill-success",
    "e2e:stale": "pill-warning",
    "e2e:fail": "pill-destructive",
    "e2e:none": "pill-muted",
    # Status/action pills
    "active": "pill-primary",
    "needs you": "pill-warning",
    "merge ✓": "pill-success",
    "question waiting": "pill-warning",
}

_PR_STATE_LABELS: dict[str, str] = {
    "draft": "Draft",
    "ready": "Ready",
    "merged": "Merged",
    "closed": "Closed",
    "none": "None",
}

_CI_LABELS: dict[str, str] = {
    "green": "CI green",
    "red": "CI red",
    "running": "CI running",
    "none": "CI –",
}

_NOTE_ORDER = ("status", "gate", "e2e", "nudge", "post")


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


def _format_age(since: str, now_dt: datetime | None) -> str:
    start = _parse_iso(since)
    if start is None or now_dt is None:
        return "0m"
    minutes = max(0, int((now_dt - start).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def _pill(label: str, key: str | None = None) -> str:
    cls = _PILL_CLASSES.get(key if key is not None else label, _NEUTRAL_PILL_CLASS)
    return f'<span class="pill {cls}">{textsafe.esc(label)}</span>'


def _ref_label(ref: Any) -> str:
    if not isinstance(ref, dict):
        return ""
    kind = ref.get("kind")
    if kind == "jira":
        return str(ref.get("key") or "")
    if kind == "pr":
        return f"#{ref.get('number', '')}"
    if kind in ("pr-comment", "pr-review-comment"):
        return "comment"
    if kind == "thread":
        return "thread"
    if kind == "slack":
        return "Slack"
    return str(kind or "")


def _render_ref(
    ref: Any,
    profile: dict[str, Any],
    allowed_repos: set[str],
    label: str | None = None,
) -> str:
    text = label if label is not None else _ref_label(ref)
    url = textsafe.link_for(ref, profile, allowed_repos=allowed_repos)
    if url is not None:
        return textsafe.anchor(url, text)
    return textsafe.esc(text)


def _open_needs_sorted(state: dict[str, Any]) -> list[dict[str, Any]]:
    open_needs = [n for n in state.get("needs", []) if n.get("resolved_at") is None]
    epoch_max = datetime.max.replace(tzinfo=UTC)
    return sorted(
        open_needs,
        key=lambda n: (_parse_iso(str(n.get("since", ""))) or epoch_max, str(n.get("id", ""))),
    )


def _pulse_banner_lines(
    state: dict[str, Any], profile: dict[str, Any], now_dt: datetime | None
) -> list[str]:
    meta = state.get("meta") or {}
    lines: list[str] = []
    err = meta.get("last_pulse_error")
    if err:
        lines.append(f"Pulse failed: {textsafe.esc(str(err))}")
    ok_at = meta.get("last_pulse_ok_at")
    if ok_at and now_dt is not None:
        ok_dt = _parse_iso(str(ok_at))
        every = int((profile.get("pulse") or {}).get("every_minutes", 20))
        if ok_dt is not None and (now_dt - ok_dt) > timedelta(minutes=2 * every):
            lines.append(f"Pulse stale since {textsafe.esc(str(ok_at))}")
    return lines


def _review_bot_pill(obs: dict[str, Any]) -> str:
    bot = str(obs.get("bot", "none"))
    open_threads = int(obs.get("bot_open_threads", 0))
    if bot == "paused":
        return _pill("CR paused")
    if bot == "changes":
        return _pill("CR changes")
    if open_threads > 0:
        return _pill(f"CR {open_threads} open", key="CR open")
    if bot == "approved":
        return _pill("CR ✓")
    if bot == "commented":
        return _pill("CR reviewed")
    return _pill("CR –")


def _render_cycle_html(
    cycle: dict[str, Any],
    profile: dict[str, Any],
    allowed_repos: set[str],
    thread_obs: dict[str, Any],
    now_dt: datetime | None,
    for_hash: bool,
) -> str:
    kind = str(cycle.get("kind", ""))
    status = str(cycle.get("status", ""))
    tid = str(cycle.get("thread", ""))
    if tid:
        kind_html = _render_ref({"kind": "thread", "id": tid}, profile, allowed_repos, label=kind)
    else:
        kind_html = textsafe.esc(kind)
    age_part = "" if for_hash else f" ({_format_age(str(cycle.get('since', '')), now_dt)})"
    parts = [f"{kind_html} {textsafe.esc(status)}{age_part}"]
    if tid and int((thread_obs.get(tid) or {}).get("pending", 0)) > 0:
        parts.append(_pill("question waiting"))
    return " ".join(parts)


def _render_story_cell(
    story: dict[str, Any],
    profile: dict[str, Any],
    allowed_repos: set[str],
    thread_obs: dict[str, Any],
    now_dt: datetime | None,
    for_hash: bool,
) -> str:
    key = str(story.get("key", ""))
    title = str(story.get("title", ""))
    jstatus = str(story.get("jira_status", ""))
    key_html = _render_ref({"kind": "jira", "key": key}, profile, allowed_repos, label=key)
    lines = [f"{key_html} {textsafe.esc(title)}"]
    if jstatus:
        lines[0] += f" {_pill(jstatus, key='')}"
    scyc = story.get("cycle") or {}
    if scyc.get("thread"):
        cyc_html = _render_cycle_html(scyc, profile, allowed_repos, thread_obs, now_dt, for_hash)
        lines.append(f'<div class="line muted">{cyc_html}</div>')
    return "".join(lines)


def _render_pr_cell(
    story: dict[str, Any],
    pr: dict[str, Any],
    profile: dict[str, Any],
    allowed_repos: set[str],
    index: _RenderIndex,
) -> str:
    repo = str(story.get("repo", ""))
    number = int(pr["number"])
    obs = pr.get("observed") or {}
    pr_link = _render_ref(
        {"kind": "pr", "repo": repo, "number": number},
        profile,
        allowed_repos,
        label=f"#{number}",
    )

    pr_state = str(obs.get("pr_state", "none"))
    state_label = _PR_STATE_LABELS.get(pr_state, pr_state)
    pills = [_pill(state_label, key=pr_state)]

    pills.append(_review_bot_pill(obs))

    ci = str(obs.get("ci", "none"))
    ci_label = _CI_LABELS.get(ci, ci)
    pills.append(_pill(ci_label, key=f"ci:{ci}"))

    pr_key = f"{repo}#{number}"
    mf_entry = index.latest_manifest_by_pr.get(pr_key)
    if mf_entry is None:
        light = "none"
    elif mf_entry[0] != (obs.get("head") or ""):
        light = "stale"
    else:
        light = mf_entry[1]
    pills.append(_pill(f"e2e {light}", key=f"e2e:{light}"))

    if (pr.get("cycle") or {}).get("status") == "running":
        pills.append(_pill("active"))

    if (repo, number) in index.needs_by_pr or int(obs.get("human_open", 0)) > 0:
        pills.append(_pill("needs you"))

    if not gates.merge_recommend_reasons_for_obs(obs, light):
        pills.append(_pill("merge ✓"))

    return f"{pr_link} " + " ".join(pills)


def _render_notes_cell(
    story: dict[str, Any],
    pr: dict[str, Any] | None,
    is_first_story_row: bool,
    index: _RenderIndex,
    profile: dict[str, Any],
    allowed_repos: set[str],
) -> str:
    lines: list[str] = []
    if is_first_story_row:
        notes = story.get("notes") or {}
        for src in _NOTE_ORDER:
            entry = notes.get(src)
            if not isinstance(entry, dict) or not entry.get("text"):
                continue
            text_html = textsafe.esc(str(entry["text"]))
            links_html = " ".join(
                _render_ref(lk, profile, allowed_repos) for lk in (entry.get("links") or [])
            )
            line = f"{text_html} {links_html}".strip()
            lines.append(f'<div class="line">{line}</div>')

        story_key = str(story.get("key", ""))
        story_repo = str(story.get("repo", ""))
        story_pr_nums = {int(p["number"]) for p in story.get("prs", [])}
        for need in index.needs_by_story.get(story_key, ()):
            lk = need.get("link") or {}
            linked_to_story_pr = (
                lk.get("kind") in ("pr", "pr-comment", "pr-review-comment")
                and lk.get("repo") == story_repo
                and lk.get("number") in story_pr_nums
            )
            if not linked_to_story_pr:
                ask_html = textsafe.esc(str(need.get("ask", "")))
                link_html = _render_ref(need.get("link"), profile, allowed_repos)
                lines.append(f'<div class="line">{ask_html} {link_html}</div>')

    if pr is not None:
        repo = str(story.get("repo", ""))
        num = int(pr["number"])
        for need in index.needs_by_pr.get((repo, num), ()):
            ask_html = textsafe.esc(str(need.get("ask", "")))
            link_html = _render_ref(need.get("link"), profile, allowed_repos)
            lines.append(f'<div class="line">{ask_html} {link_html}</div>')
        if (pr.get("observed") or {}).get("restack_needed"):
            lines.append('<div class="line">restack needed</div>')

    return "".join(lines) if lines else '<span class="muted">—</span>'


def _is_collapsible_story(story: dict[str, Any]) -> bool:
    prs = story.get("prs") or []
    return bool(prs) and all((pr.get("observed") or {}).get("pr_state") == "merged" for pr in prs)


def _story_row_count(story: dict[str, Any]) -> int:
    return max(1, len(story.get("prs") or []))


def _build_story_rows(
    story: dict[str, Any],
    epic_cell_html: str | None,
    feature_cell_html: str | None,
    epic_is_dash: bool,
    profile: dict[str, Any],
    allowed_repos: set[str],
    index: _RenderIndex,
    thread_obs: dict[str, Any],
    now_dt: datetime | None,
    for_hash: bool,
) -> list[str]:
    prs = story.get("prs") or []
    s_span = max(1, len(prs))
    story_td = (
        f'<td rowspan="{s_span}">'
        f"{_render_story_cell(story, profile, allowed_repos, thread_obs, now_dt, for_hash)}"
        "</td>"
    )
    rows: list[str] = []

    if not prs:
        cells: list[str] = []
        if feature_cell_html is not None:
            cells.append(feature_cell_html)
        if epic_is_dash:
            cells.append("<td>—</td>")
        elif epic_cell_html is not None:
            cells.append(epic_cell_html)
        cells.append(story_td)
        thread_html = _render_cycle_html(
            story.get("cycle") or {}, profile, allowed_repos, thread_obs, now_dt, for_hash
        )
        cells.append(f"<td>{thread_html}</td>")
        pr_label = "no PR needed" if story.get("no_pr") else "no PR yet"
        cells.append(f'<td class="muted">{pr_label}</td>')
        notes_html = _render_notes_cell(story, None, True, index, profile, allowed_repos)
        cells.append(f"<td>{notes_html}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
        return rows

    for idx, pr in enumerate(prs):
        cells = []
        if idx == 0:
            if feature_cell_html is not None:
                cells.append(feature_cell_html)
            if epic_is_dash:
                cells.append("<td>—</td>")
            elif epic_cell_html is not None:
                cells.append(epic_cell_html)
            cells.append(story_td)
        elif epic_is_dash:
            cells.append("<td>—</td>")

        thread_html = _render_cycle_html(
            pr.get("cycle") or {}, profile, allowed_repos, thread_obs, now_dt, for_hash
        )
        cells.append(f"<td>{thread_html}</td>")
        pr_html = _render_pr_cell(story, pr, profile, allowed_repos, index)
        cells.append(f"<td>{pr_html}</td>")
        notes_html = _render_notes_cell(story, pr, idx == 0, index, profile, allowed_repos)
        cells.append(f"<td>{notes_html}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return rows


def _render_main_table(
    state: dict[str, Any],
    profile: dict[str, Any],
    allowed_repos: set[str],
    open_needs: list[dict[str, Any]],
    now_dt: datetime | None,
    for_hash: bool,
    collapse: bool,
) -> str:
    index = _build_render_index(state, open_needs)
    feature = state.get("feature") or {}
    fkey = str(feature.get("key", ""))
    ftitle = str(feature.get("title", ""))
    fjstatus = str(feature.get("jira_status", ""))
    feature_inner = (
        f"{_render_ref({'kind': 'jira', 'key': fkey}, profile, allowed_repos, label=fkey)} "
        f"{textsafe.esc(ftitle)}"
    )
    if fjstatus:
        feature_inner += f" {_pill(fjstatus, key='')}"

    feature_kind = feature.get("kind", "feature")
    stories = list(state.get("stories") or [])
    epics = list(state.get("epics") or [])
    thread_obs = state.get("thread_obs") or {}

    header = (
        "<thead><tr>"
        "<th>Feature</th><th>Epic</th><th>Story / Task</th>"
        "<th>Thread</th><th>PR</th><th>Notes</th>"
        "</tr></thead>"
    )
    body_rows: list[str] = []

    if feature_kind == "epic":
        kept_stories: list[dict[str, Any]] = []
        collapsed_count = 0
        for st in stories:
            if collapse and _is_collapsible_story(st):
                collapsed_count += 1
            else:
                kept_stories.append(st)

        total_rows = sum(_story_row_count(st) for st in kept_stories) + (
            1 if collapsed_count > 0 else 0
        )
        if total_rows == 0:
            body_rows.append(
                f'<tr><td rowspan="1">{feature_inner}</td><td>—</td>'
                '<td class="muted">no stories</td><td>—</td><td>—</td><td>—</td></tr>'
            )
        else:
            feature_emitted = False
            for st in kept_stories:
                f_td = (
                    f'<td rowspan="{total_rows}">{feature_inner}</td>'
                    if not feature_emitted
                    else None
                )
                feature_emitted = True
                body_rows.extend(
                    _build_story_rows(
                        st,
                        None,
                        f_td,
                        True,
                        profile,
                        allowed_repos,
                        index,
                        thread_obs,
                        now_dt,
                        for_hash,
                    )
                )
            if collapsed_count > 0:
                f_td = (
                    f'<td rowspan="{total_rows}">{feature_inner}</td>'
                    if not feature_emitted
                    else ""
                )
                body_rows.append(
                    f"<tr>{f_td}<td>—</td>"
                    f'<td class="muted">{collapsed_count} merged stories</td>'
                    "<td>—</td><td>—</td><td>—</td></tr>"
                )
    else:
        if not epics:
            body_rows.append(
                f'<tr><td rowspan="1">{feature_inner}</td><td>—</td>'
                '<td class="muted">no epics</td><td>—</td><td>—</td><td>—</td></tr>'
            )
        else:
            epic_plans: list[tuple[dict[str, Any], list[dict[str, Any]], int, int]] = []
            total_feature_rows = 0
            for ep in epics:
                ep_stories = index.stories_by_epic.get(str(ep.get("key", "")), [])
                kept: list[dict[str, Any]] = []
                collapsed = 0
                for st in ep_stories:
                    if collapse and _is_collapsible_story(st):
                        collapsed += 1
                    else:
                        kept.append(st)
                ep_rows = sum(_story_row_count(st) for st in kept) + (1 if collapsed > 0 else 0)
                ep_span = max(1, ep_rows)
                total_feature_rows += ep_span
                epic_plans.append((ep, kept, collapsed, ep_span))

            feature_emitted = False
            for ep, kept, collapsed, ep_span in epic_plans:
                ekey = str(ep.get("key", ""))
                etitle = str(ep.get("title", ""))
                ejstatus = str(ep.get("jira_status", ""))
                ep_link = _render_ref(
                    {"kind": "jira", "key": ekey}, profile, allowed_repos, label=ekey
                )
                ep_inner = f"{ep_link} {textsafe.esc(etitle)}"
                if ejstatus:
                    ep_inner += f" {_pill(ejstatus, key='')}"
                ep_td = f'<td rowspan="{ep_span}">{ep_inner}</td>'

                if not kept and collapsed == 0:
                    f_td = (
                        f'<td rowspan="{total_feature_rows}">{feature_inner}</td>'
                        if not feature_emitted
                        else ""
                    )
                    feature_emitted = True
                    body_rows.append(
                        f"<tr>{f_td}{ep_td}"
                        '<td class="muted">no stories</td><td>—</td><td>—</td><td>—</td></tr>'
                    )
                    continue

                ep_emitted = False
                for st in kept:
                    f_td = (
                        f'<td rowspan="{total_feature_rows}">{feature_inner}</td>'
                        if not feature_emitted
                        else None
                    )
                    e_td = ep_td if not ep_emitted else None
                    feature_emitted = True
                    ep_emitted = True
                    body_rows.extend(
                        _build_story_rows(
                            st,
                            e_td,
                            f_td,
                            False,
                            profile,
                            allowed_repos,
                            index,
                            thread_obs,
                            now_dt,
                            for_hash,
                        )
                    )
                if collapsed > 0:
                    f_td = (
                        f'<td rowspan="{total_feature_rows}">{feature_inner}</td>'
                        if not feature_emitted
                        else ""
                    )
                    e_td = ep_td if not ep_emitted else ""
                    feature_emitted = True
                    body_rows.append(
                        f"<tr>{f_td}{e_td}"
                        f'<td class="muted">{collapsed} merged stories</td>'
                        "<td>—</td><td>—</td><td>—</td></tr>"
                    )

    return f"<table>{header}<tbody>{''.join(body_rows)}</tbody></table>"


def _render_watch_table(
    state: dict[str, Any], profile: dict[str, Any], allowed_repos: set[str]
) -> str:
    watch = state.get("watch") or []
    if not watch:
        return ""
    rows: list[str] = []
    for row in watch:
        repo = str(row.get("repo", ""))
        num = int(row["number"])
        obs = row.get("observed") or {}
        pr_html = _render_ref(
            {"kind": "pr", "repo": repo, "number": num},
            profile,
            allowed_repos,
            label=f"{repo}#{num}",
        )
        author_html = textsafe.esc(str(obs.get("author", "")))
        pr_state = str(obs.get("pr_state", "none"))
        state_html = _pill(_PR_STATE_LABELS.get(pr_state, pr_state), key=pr_state)
        overlaps_html = textsafe.esc(", ".join(row.get("overlaps") or [])) or "—"
        note_parts: list[str] = []
        if row.get("note"):
            note_parts.append(textsafe.esc(str(row["note"])))
        if row.get("thread"):
            note_parts.append(
                _render_ref(
                    {"kind": "thread", "id": str(row["thread"])},
                    profile,
                    allowed_repos,
                    label="peer-review",
                )
            )
        note_html = " ".join(note_parts) if note_parts else '<span class="muted">—</span>'
        rows.append(
            f"<tr><td>{pr_html}</td><td>{author_html}</td>"
            f"<td>{state_html}</td><td>{overlaps_html}</td><td>{note_html}</td></tr>"
        )
    return (
        "<h2>Other people's PRs</h2>"
        "<table><thead><tr>"
        "<th>PR</th><th>Author</th><th>State</th><th>Overlaps</th><th>Note</th>"
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _render_legend(
    state: dict[str, Any],
    profile: dict[str, Any],
    allowed_repos: set[str],
    now: str,
    for_hash: bool,
) -> str:
    items: list[str] = []
    if not for_hash:
        items.append(f"<span>Updated {textsafe.esc(now)}</span>")

    threads = state.get("threads") or {}
    orch_id = str(threads.get("orchestrator") or "")
    if orch_id:
        items.append(
            _render_ref(
                {"kind": "thread", "id": orch_id},
                profile,
                allowed_repos,
                label="orchestrator",
            )
        )
    for e2e_id in threads.get("e2e") or []:
        if e2e_id:
            items.append(
                _render_ref(
                    {"kind": "thread", "id": str(e2e_id)},
                    profile,
                    allowed_repos,
                    label="e2e",
                )
            )

    manifests = state.get("manifests") or []
    if manifests:
        mf = manifests[-1]
        crit = mf.get("criteria") or {}
        res = textsafe.esc(str(mf.get("result", "none")))
        passed_n = int(crit.get("passed", 0))
        total_n = int(crit.get("total", 0))
        items.append(f"<span>e2e: {res} {passed_n}/{total_n}</span>")
    else:
        items.append("<span>e2e: no run yet</span>")

    if (profile.get("slack") or {}).get("search_command") is not None:
        items.append("<span>Slack: monitored</span>")
    else:
        items.append("<span>Slack: not monitored</span>")

    meta = state.get("meta") or {}
    if meta.get("last_pulse_ok_at") is None:
        items.append("<span>pulse has not run yet</span>")

    return f'<div class="legend">{"".join(items)}</div>'


def _build_html_doc(
    state: dict[str, Any],
    profile: dict[str, Any],
    now: str,
    now_dt: datetime | None,
    for_hash: bool,
    collapse: bool,
) -> str:
    watch_repos = {str(r["repo"]) for r in (state.get("watch") or []) if r.get("repo")}
    open_needs = _open_needs_sorted(state)

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        _CSP_META,
        _STYLE_BLOCK,
        "</head>",
        "<body>",
    ]

    banner_lines = _pulse_banner_lines(state, profile, now_dt)
    if banner_lines:
        parts.append('<div class="banner">' + "<br>".join(banner_lines) + "</div>")

    if open_needs:
        need_items: list[str] = []
        for need in open_needs:
            nid = textsafe.esc(str(need.get("id", "")))
            age_part = "" if for_hash else f" ({_format_age(str(need.get('since', '')), now_dt)})"
            story_key = str(need.get("story") or "")
            story_part = f" [{textsafe.esc(story_key)}]" if story_key else ""
            ask_html = textsafe.esc(str(need.get("ask", "")))
            link_html = _render_ref(need.get("link"), profile, watch_repos)
            need_items.append(
                f'<div class="need-item">{nid}{age_part}{story_part} {ask_html} {link_html}</div>'
            )
        parts.append(
            '<div class="needs-box">'
            f'<div class="needs-title">Needs you ({len(open_needs)})</div>'
            f"{''.join(need_items)}</div>"
        )

    parts.append(
        _render_main_table(state, profile, watch_repos, open_needs, now_dt, for_hash, collapse)
    )
    watch_html = _render_watch_table(state, profile, watch_repos)
    if watch_html:
        parts.append(watch_html)
    parts.append(_render_legend(state, profile, watch_repos, now, for_hash))
    parts.extend(["</body>", "</html>"])
    return "\n".join(parts) + "\n"


def html(
    state: dict[str, Any],
    profile: dict[str, Any],
    now: str,
    for_hash: bool = False,
) -> str:
    now_dt = _parse_iso(now)
    doc = _build_html_doc(state, profile, now, now_dt, for_hash, collapse=False)
    if len(doc.encode("utf-8")) > _SIZE_BUDGET_BYTES:
        doc = _build_html_doc(state, profile, now, now_dt, for_hash, collapse=True)
    return doc


def estimate_height(state: dict[str, Any]) -> int:
    open_needs = sum(1 for n in (state.get("needs") or []) if n.get("resolved_at") is None)
    stories = state.get("stories") or []
    watch = state.get("watch") or []
    if not stories and open_needs == 0 and not watch:
        return 80
    main_rows = sum(max(1, len(s.get("prs") or [])) for s in stories)
    raw = 120 + 34 * open_needs + 58 * main_rows + 44 * len(watch)
    return max(80, min(2000, raw))


def slack(state: dict[str, Any], profile: dict[str, Any], kind: str, now: str) -> str:
    now_dt = _parse_iso(now)
    fkey = textsafe.slack_text(str((state.get("feature") or {}).get("key", "")))
    watch_repos = {str(r["repo"]) for r in (state.get("watch") or []) if r.get("repo")}
    open_needs = _open_needs_sorted(state)

    tracker_id = str((state.get("threads") or {}).get("tracker") or "")
    tracker_url = (
        textsafe.link_for({"kind": "thread", "id": tracker_id}, profile) if tracker_id else None
    )

    if kind == "needs":
        if not open_needs:
            return ""
        lines = [f":bell: {fkey} needs you ({len(open_needs)})"]
        for need in open_needs:
            nid = textsafe.slack_text(str(need.get("id", "")))
            link = need.get("link")
            url = textsafe.link_for(link, profile, allowed_repos=watch_repos)
            if url is not None:
                link_part = textsafe.slack_link(url, _ref_label(link))
            elif need.get("story"):
                link_part = textsafe.slack_text(str(need["story"]))
            else:
                link_part = textsafe.slack_text(_ref_label(link))
            ask_part = textsafe.slack_text(str(need.get("ask", "")))
            age = _format_age(str(need.get("since", "")), now_dt)
            lines.append(f"{nid} {link_part} {ask_part} ({age})")
        if tracker_url is not None:
            lines.append(textsafe.slack_link(tracker_url, "Tracker"))
        return "\n".join(lines)

    if kind == "digest":
        lines = [f":sunrise: {fkey} digest"]
        if not open_needs:
            lines.append("Nothing needs you.")
        else:
            oldest_age = _format_age(str(open_needs[0].get("since", "")), now_dt)
            lines.append(f"{len(open_needs)} waiting on you, oldest {oldest_age}")

        merged = 0
        ready = 0
        draft = 0
        for st in state.get("stories") or []:
            for pr in st.get("prs") or []:
                ps = (pr.get("observed") or {}).get("pr_state")
                if ps == "merged":
                    merged += 1
                elif ps == "ready":
                    ready += 1
                elif ps == "draft":
                    draft += 1
        lines.append(f"PRs: {merged} merged, {ready} ready, {draft} draft")

        meta = state.get("meta") or {}
        if meta.get("last_pulse_error"):
            lines.append("Pulse failed")
        elif not meta.get("last_pulse_ok_at"):
            lines.append("Pulse has not run yet")
        else:
            ok_at = str(meta["last_pulse_ok_at"])
            ok_dt = _parse_iso(ok_at)
            every = int((profile.get("pulse") or {}).get("every_minutes", 20))
            if (
                ok_dt is not None
                and now_dt is not None
                and (now_dt - ok_dt) > timedelta(minutes=2 * every)
            ):
                lines.append(f"Pulse stale since {textsafe.slack_text(ok_at)}")
            else:
                lines.append(f"Pulse OK {_format_age(ok_at, now_dt)} ago")

        if tracker_url is not None:
            lines.append(textsafe.slack_link(tracker_url, "Tracker"))
        return "\n".join(lines[:5])

    raise ValueError(f"unknown slack render kind: {kind!r}")
