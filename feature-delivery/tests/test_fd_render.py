from __future__ import annotations

import copy
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from fd_fakes import synthetic_profile
from feature_delivery import model, render, textsafe

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "render"
NOW = "2026-12-01T12:00:00Z"

ALLOWED_CSS_VARS = {
    "--foreground",
    "--muted-foreground",
    "--border",
    "--primary",
    "--success",
    "--warning",
    "--destructive",
    "--info",
    "--warning-surface",
    "--radius",
    "--font-sans",
}


class _DocInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.style_blocks: list[str] = []
        self.anchors: list[tuple[dict[str, str | None], str]] = []
        self.tables: list[list[list[dict[str, Any]]]] = []
        self.pills_in_cells: list[list[str]] = []

        self._in_style = False
        self._style_buf: list[str] = []
        self._in_a = False
        self._a_attrs: dict[str, str | None] = {}
        self._a_text: list[str] = []
        self._in_table = False
        self._cur_table: list[list[dict[str, Any]]] = []
        self._in_tbody = False
        self._cur_row: list[dict[str, Any]] | None = None
        self._in_td = False
        self._cur_td_pills: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = dict(attrs)
        self.tags.append((tag.lower(), attr_dict))
        t = tag.lower()
        if t == "style":
            self._in_style = True
            self._style_buf = []
        elif t == "a":
            self._in_a = True
            self._a_attrs = attr_dict
            self._a_text = []
        elif t == "table":
            self._in_table = True
            self._cur_table = []
        elif t == "tbody" and self._in_table:
            self._in_tbody = True
        elif t == "tr" and self._in_tbody:
            self._cur_row = []
        elif t == "td" and self._cur_row is not None:
            self._in_td = True
            self._cur_td_pills = []
            span_raw = attr_dict.get("rowspan")
            rowspan = int(span_raw) if span_raw and span_raw.isdigit() else 1
            self._cur_row.append({"rowspan": rowspan, "pills": self._cur_td_pills})
        elif t == "span" and self._in_td:
            cls = attr_dict.get("class") or ""
            if "pill" in cls.split():
                self._capture_pill = True
            else:
                self._capture_pill = False
        else:
            self._capture_pill = False

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "style" and self._in_style:
            self._in_style = False
            self.style_blocks.append("".join(self._style_buf))
        elif t == "a" and self._in_a:
            self._in_a = False
            self.anchors.append((self._a_attrs, "".join(self._a_text)))
        elif t == "table" and self._in_table:
            self._in_table = False
            self.tables.append(self._cur_table)
        elif t == "tbody" and self._in_tbody:
            self._in_tbody = False
        elif t == "tr" and self._cur_row is not None:
            self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "td" and self._in_td:
            self._in_td = False
            self.pills_in_cells.append(self._cur_td_pills)
        elif t == "span":
            self._capture_pill = False

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_buf.append(data)
        if self._in_a:
            self._a_text.append(data)
        if getattr(self, "_capture_pill", False) and self._in_td:
            self._cur_td_pills.append(data)


def _parse(doc: str) -> _DocInspector:
    parser = _DocInspector()
    parser.feed(doc)
    parser.close()
    return parser


def _assert_table_rowspans(table_rows: list[list[dict[str, Any]]], expected_cols: int = 6) -> None:
    """Verify every row has exact visual column count and every rowspan spans exact rows."""
    active_spans: list[int] = [0] * expected_cols
    for r_idx, cells in enumerate(table_rows):
        col = 0
        for cell in cells:
            while col < expected_cols and active_spans[col] > 0:
                col += 1
            assert col < expected_cols, f"row {r_idx} overflows {expected_cols} columns"
            span = cell["rowspan"]
            assert span >= 1
            assert r_idx + span <= len(table_rows), (
                f"row {r_idx} col {col} rowspan={span} exceeds total rows {len(table_rows)}"
            )
            active_spans[col] = span
            col += 1
        while col < expected_cols and active_spans[col] > 0:
            col += 1
        assert col == expected_cols, f"row {r_idx} only filled {col}/{expected_cols} columns"
        active_spans = [max(0, s - 1) for s in active_spans]
    assert all(s == 0 for s in active_spans), f"unclosed rowspans: {active_spans}"


def _fixture_state() -> dict[str, Any]:
    return json.loads((FIXTURES / "state.json").read_text(encoding="utf-8"))


def test_golden_fixture_matches_byte_for_byte() -> None:
    state = _fixture_state()
    expected = (FIXTURES / "expected.html").read_text(encoding="utf-8")
    actual = render.html(state, synthetic_profile(), NOW)
    assert actual == expected


def test_rowspans_across_shapes() -> None:
    prof = synthetic_profile()

    # 1. Epic with no stories
    st1 = model.new_state("DEMO-1", "Feature")
    model.add_epic(st1, "DEMO-2", "Empty Epic")
    doc1 = _parse(render.html(st1, prof, NOW))
    _assert_table_rowspans(doc1.tables[0])

    # 2. One epic with one story without a PR
    st2 = model.new_state("DEMO-1", "Feature")
    model.add_epic(st2, "DEMO-2", "Epic")
    model.add_story(st2, "DEMO-11", "DEMO-2", "Story", "example-org/example-repo")
    doc2 = _parse(render.html(st2, prof, NOW))
    _assert_table_rowspans(doc2.tables[0])

    # 3. Story with three PRs
    st3 = model.new_state("DEMO-1", "Feature")
    model.add_epic(st3, "DEMO-2", "Epic")
    model.add_story(st3, "DEMO-11", "DEMO-2", "Story", "example-org/example-repo")
    for n in (1, 2, 3):
        model.add_pr(st3, "DEMO-11", n, f"feat/b{n}")
    doc3 = _parse(render.html(st3, prof, NOW))
    _assert_table_rowspans(doc3.tables[0])
    assert doc3.tables[0][0][0]["rowspan"] == 3
    assert doc3.tables[0][0][1]["rowspan"] == 3
    assert doc3.tables[0][0][2]["rowspan"] == 3

    # 4. Two epics with several stories
    doc4 = _parse(render.html(_fixture_state(), prof, NOW))
    _assert_table_rowspans(doc4.tables[0])


def test_xss_and_control_char_sanitization() -> None:
    payloads = [
        "<script>alert(1)</script>",
        '"><img src=x onerror=alert(1)>',
        "&",
        "bad\x00null",
        "bidi‮reverse",
        "zwsp​char",
    ]
    prof = synthetic_profile()
    for payload in payloads:
        st = _fixture_state()
        st["stories"][0]["title"] = payload
        st["stories"][0]["notes"]["status"] = {"text": payload, "at": NOW, "links": []}
        st["needs"][0]["ask"] = payload
        st["watch"][0]["note"] = payload
        doc = render.html(st, prof, NOW)
        parsed = _parse(doc)
        tag_names = {t for t, _ in parsed.tags}
        assert "script" not in tag_names
        assert "img" not in tag_names
        for _, attrs in parsed.tags:
            for k in attrs:
                assert not k.lower().startswith("on")
            style_val = attrs.get("style") or ""
            assert "url(" not in style_val.lower()
        assert "<script" not in doc.lower()
        assert "http://" not in doc.lower()


def test_csp_forbidden_tags_and_theme_variables() -> None:
    prof = synthetic_profile()
    for state in (_fixture_state(), model.new_state("DEMO-1", "Empty")):
        doc = render.html(state, prof, NOW)
        parsed = _parse(doc)
        csp_metas = [
            attrs
            for tag, attrs in parsed.tags
            if tag == "meta"
            and (attrs.get("http-equiv") or "").lower() == "content-security-policy"
        ]
        assert len(csp_metas) == 1
        assert csp_metas[0].get("content") == "default-src 'none'; style-src 'unsafe-inline'"

        forbidden = {"link", "img", "iframe", "object", "embed", "video", "audio"}
        for tag, attrs in parsed.tags:
            assert tag not in forbidden
            assert "src" not in attrs
            if "style" in attrs:
                assert "url(" not in (attrs["style"] or "").lower()

        assert len(parsed.style_blocks) == 1
        css = parsed.style_blocks[0]
        assert "@import" not in css.lower()
        assert "vh" not in css.lower()
        assert not re.search(r"(?:html|body)\s*\{[^}]*background", css, re.IGNORECASE)
        vars_used = set(re.findall(r"var\((--[a-z0-9-]+)\)", css))
        assert vars_used <= ALLOWED_CSS_VARS


def test_pr_pill_order_needs_you_and_review_bot_variants() -> None:
    prof = synthetic_profile()
    st = _fixture_state()
    doc = _parse(render.html(st, prof, NOW))
    # Row 0 PR #7: Ready, CR ✓, CI green, e2e pass, merge ✓
    pr7_pills = doc.tables[0][0][4]["pills"]
    assert pr7_pills == ["Ready", "CR ✓", "CI green", "e2e pass", "merge ✓"]
    assert "needs you" not in pr7_pills

    # Row 1 PR #8: Draft, CR changes, CI red, e2e none, active, needs you
    pr8_pills = doc.tables[0][1][2]["pills"]
    assert pr8_pills == ["Draft", "CR changes", "CI red", "e2e none", "active", "needs you"]

    # needs you from human_open == 1 without open need
    st_human = copy.deepcopy(st)
    st_human["needs"] = []
    st_human["stories"][1]["prs"][0]["observed"]["human_open"] = 1
    doc_h = _parse(render.html(st_human, prof, NOW))
    assert "needs you" in doc_h.tables[0][1][2]["pills"]

    # Six review bot cases (including approved with 2 open threads -> CR 2 open)
    cases = [
        ({"bot": "paused", "bot_open_threads": 0}, "CR paused"),
        ({"bot": "changes", "bot_open_threads": 0}, "CR changes"),
        ({"bot": "approved", "bot_open_threads": 2}, "CR 2 open"),
        ({"bot": "approved", "bot_open_threads": 0}, "CR ✓"),
        ({"bot": "commented", "bot_open_threads": 0}, "CR reviewed"),
        ({"bot": "none", "bot_open_threads": 0}, "CR –"),
    ]
    for obs_patch, expected_pill in cases:
        s_case = copy.deepcopy(st)
        s_case["stories"][0]["prs"][0]["observed"].update(obs_patch)
        parsed = _parse(render.html(s_case, prof, NOW))
        assert parsed.tables[0][0][4]["pills"][1] == expected_pill


def test_ages_rendering_and_needs_ids() -> None:
    st = _fixture_state()
    # Set PR #7 cycle since to 3h ago
    st["stories"][0]["prs"][0]["cycle"]["since"] = "2026-12-01T09:00:00Z"
    doc = render.html(st, synthetic_profile(), NOW)
    assert "(12m)" in doc
    assert "(3h)" in doc
    assert "(4d)" in doc
    assert "N-1" in doc
    assert "N-2" in doc

    slack_needs = render.slack(st, synthetic_profile(), "needs", NOW)
    assert "N-1" in slack_needs
    assert "N-2" in slack_needs


def test_merge_pill_notes_needs_no_pr_and_epic_root() -> None:
    prof = synthetic_profile()
    st = _fixture_state()
    doc = render.html(st, prof, NOW)
    assert "Ready for merge review" in doc
    assert "Smoke suite passed" in doc
    assert "Review UI copy" in doc
    assert "no PR needed" in doc

    # Epic root
    st_ep = model.new_state("DEMO-1", "Root Epic", kind="epic")
    model.add_story(st_ep, "DEMO-11", "DEMO-1", "S1", "example-org/example-repo")
    model.add_pr(st_ep, "DEMO-11", 7, "feat/s1")
    model.add_pr(st_ep, "DEMO-11", 8, "feat/s2")
    parsed_ep = _parse(render.html(st_ep, prof, NOW))
    _assert_table_rowspans(parsed_ep.tables[0])
    # Epic column holds a dash
    assert "<td>—</td>" in render.html(st_ep, prof, NOW)


def test_watch_repo_link_and_unrelated_repo_plain_text() -> None:
    prof = synthetic_profile()
    st = _fixture_state()
    st["stories"][0]["notes"]["post"] = {
        "text": "Unrelated",
        "at": NOW,
        "links": [{"kind": "pr", "repo": "example-org/unrelated", "number": 99}],
    }
    doc = render.html(st, prof, NOW)
    parsed = _parse(doc)
    hrefs = [attrs.get("href") for attrs, _ in parsed.anchors]
    assert "https://github.com/example-org/other-repo/pull/42" in hrefs
    assert "https://github.com/example-org/unrelated/pull/99" not in hrefs
    assert "#99" in doc
    assert any(text == "peer-review" for _, text in parsed.anchors)


def test_link_for_validation_and_anchors() -> None:
    prof = synthetic_profile()
    assert textsafe.link_for({"kind": "jira", "key": "x' onclick='"}, prof) is None
    assert (
        textsafe.link_for({"kind": "pr", "repo": "example-org/not-in-prof", "number": 1}, prof)
        is None
    )
    assert (
        textsafe.link_for({"kind": "pr", "repo": "example-org/example-repo", "number": "7"}, prof)
        is None
    )
    assert textsafe.link_for({"kind": "slack", "channel": "c1/../x", "ts": "1.2"}, prof) is None

    prof_userinfo = copy.deepcopy(prof)
    prof_userinfo["t3"]["base_url"] = "https://user:pass@t3.example.com"
    assert textsafe.link_for({"kind": "thread", "id": "t1"}, prof_userinfo) is None

    prof_js = copy.deepcopy(prof)
    prof_js["jira"]["base_url"] = "javascript:alert(1)"
    assert textsafe.link_for({"kind": "jira", "key": "DEMO-1"}, prof_js) is None

    # Thread id with / or : is percent-encoded and has 3 path segments
    turl = textsafe.link_for({"kind": "thread", "id": "mcp:abc/def"}, prof)
    assert turl == "https://t3.example.com/threads/env-demo/mcp%3Aabc%2Fdef"
    from urllib.parse import urlsplit

    assert len([s for s in urlsplit(turl).path.split("/") if s]) == 3

    # pr-comment and pr-review-comment
    assert (
        textsafe.link_for(
            {
                "kind": "pr-comment",
                "repo": "example-org/example-repo",
                "number": 7,
                "comment_id": 123,
            },
            prof,
        )
        == "https://github.com/example-org/example-repo/pull/7#issuecomment-123"
    )
    assert (
        textsafe.link_for(
            {
                "kind": "pr-review-comment",
                "repo": "example-org/example-repo",
                "number": 7,
                "comment_id": 123,
            },
            prof,
        )
        == "https://github.com/example-org/example-repo/pull/7#discussion_r123"
    )

    doc = render.html(_fixture_state(), prof, NOW)
    parsed = _parse(doc)
    for attrs, _ in parsed.anchors:
        assert (attrs.get("href") or "").startswith("https://")
        assert attrs.get("target") == "_blank"
        assert attrs.get("rel") == "noopener noreferrer"


def test_unknown_pr_state_uses_neutral_pill_without_class_injection() -> None:
    st = _fixture_state()
    st["stories"][0]["prs"][0]["observed"]["pr_state"] = "weird_custom_state"
    doc = render.html(st, synthetic_profile(), NOW)
    parsed = _parse(doc)
    assert "weird_custom_state" in doc
    for _, attrs in parsed.tags:
        assert "weird_custom_state" not in (attrs.get("class") or "")


def test_pulse_banner_and_legend() -> None:
    prof = synthetic_profile()
    # Stale pulse (> 40m)
    st_stale = _fixture_state()
    st_stale["meta"]["last_pulse_ok_at"] = "2026-12-01T10:00:00Z"
    assert "Pulse stale since" in render.html(st_stale, prof, NOW)

    # Pulse error
    st_err = _fixture_state()
    st_err["meta"]["last_pulse_error"] = "rate limit"
    assert "Pulse failed: rate limit" in render.html(st_err, prof, NOW)

    # Fresh pulse -> no banner
    st_ok = _fixture_state()
    assert "Pulse stale" not in render.html(st_ok, prof, NOW)
    assert "Pulse failed" not in render.html(st_ok, prof, NOW)

    # Null pulse -> legend text
    st_null = _fixture_state()
    st_null["meta"]["last_pulse_ok_at"] = None
    assert "pulse has not run yet" in render.html(st_null, prof, NOW)

    # Legend links present when set, absent when empty
    doc_with = _parse(render.html(st_ok, prof, NOW))
    texts_with = [t for _, t in doc_with.anchors]
    assert "orchestrator" in texts_with
    assert "e2e" in texts_with

    st_no_thr = _fixture_state()
    st_no_thr["threads"] = {"orchestrator": "", "tracker": "", "e2e": []}
    doc_without = _parse(render.html(st_no_thr, prof, NOW))
    texts_without = [t for _, t in doc_without.anchors]
    assert "orchestrator" not in texts_without
    assert "e2e" not in texts_without


def test_needs_ordering_resolved_omitted_and_question_waiting() -> None:
    st = _fixture_state()
    st["needs"].append(
        {
            "id": "N-3",
            "since": "2026-12-01T07:00:00Z",
            "ask": "Already resolved",
            "story": "DEMO-11",
            "link": {"kind": "jira", "key": "DEMO-11"},
            "until": "manual",
            "resolved_at": "2026-12-01T07:30:00Z",
            "dm_at": None,
        }
    )
    doc = render.html(st, synthetic_profile(), NOW)
    assert "Already resolved" not in doc
    assert doc.index("N-1") < doc.index("N-2")
    assert "question waiting" in doc


def test_e2e_pill_four_states() -> None:
    prof = synthetic_profile()
    st = _fixture_state()
    # pass
    assert "e2e pass" in render.html(st, prof, NOW)
    # stale
    st_stale = copy.deepcopy(st)
    st_stale["manifests"][0]["heads"]["example-org/example-repo#7"] = "1111111"
    assert "e2e stale" in render.html(st_stale, prof, NOW)
    # fail
    st_fail = copy.deepcopy(st)
    st_fail["manifests"][0]["result"] = "fail"
    assert "e2e fail" in render.html(st_fail, prof, NOW)
    # none
    st_none = copy.deepcopy(st)
    st_none["manifests"] = []
    assert "e2e none" in render.html(st_none, prof, NOW)


def test_collapse_budget_400_merged_stories() -> None:
    prof = synthetic_profile()
    st = model.new_state("DEMO-1", "Large Feature")
    model.add_epic(st, "DEMO-2", "Big Epic")
    for idx in range(1, 401):
        skey = f"DEMO-{100 + idx}"
        model.add_story(st, skey, "DEMO-2", f"Story {idx}", "example-org/example-repo")
        model.add_pr(st, skey, idx, f"feat/s{idx}")
        st["stories"][-1]["prs"][0]["observed"]["pr_state"] = "merged"
    model.add_story(st, "DEMO-999", "DEMO-2", "Active Story", "example-org/example-repo")
    model.add_pr(st, "DEMO-999", 999, "feat/active")

    doc = render.html(st, prof, NOW)
    assert len(doc.encode("utf-8")) <= 60_000
    assert "400 merged stories" in doc
    assert "DEMO-999" in doc
    parsed = _parse(doc)
    _assert_table_rowspans(parsed.tables[0])


def test_empty_feature_renders_no_epics() -> None:
    st = model.new_state("DEMO-1", "Empty Feature")
    doc = render.html(st, synthetic_profile(), NOW)
    assert "no epics" in doc
    parsed = _parse(doc)
    _assert_table_rowspans(parsed.tables[0])


def test_cli_render_html_coalescing_and_metadata(
    cli: Any, feature_dir: Path, monkeypatch: Any
) -> None:
    rc, out, _ = cli("thread", "set", "tracker", "thr-track-1")
    assert rc == 0

    rc1, out1, _ = cli("render", "html")
    assert rc1 == 0
    d1 = json.loads(out1)
    assert set(d1.keys()) == {"changed", "deferred", "hash", "bytes", "height", "path", "tracker"}
    assert d1["changed"] is True
    assert d1["deferred"] is False
    assert d1["tracker"] == "thr-track-1"
    tracker_path = Path(d1["path"])
    assert tracker_path == feature_dir / "tracker.html"
    assert d1["bytes"] == tracker_path.stat().st_size

    # Second call with no state change -> changed false, deferred false, state.json untouched
    state_path = feature_dir / "state.json"
    state_before_noop = state_path.read_bytes()
    rc2, out2, _ = cli("render", "html")
    assert rc2 == 0
    d2 = json.loads(out2)
    assert d2["changed"] is False
    assert d2["deferred"] is False
    assert state_path.read_bytes() == state_before_noop

    # Advance clock by 2 minutes only (no state change) -> unchanged hash, state.json untouched
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:02:00Z")
    rc_age, out_age, _ = cli("render", "html")
    assert rc_age == 0
    assert json.loads(out_age)["changed"] is False
    assert state_path.read_bytes() == state_before_noop

    # State change within 10 minutes -> deferred true, changed false, file and state.json untouched
    before_bytes = tracker_path.read_bytes()
    cli("epic", "add", "DEMO-2", "--title", "New Epic")
    state_before_deferred = state_path.read_bytes()
    rc3, out3, _ = cli("render", "html")
    assert rc3 == 0
    d3 = json.loads(out3)
    assert d3["changed"] is False
    assert d3["deferred"] is True
    assert tracker_path.read_bytes() == before_bytes
    assert state_path.read_bytes() == state_before_deferred

    # After 10 minutes -> changed true, new content on disk
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:11:00Z")
    rc4, out4, _ = cli("render", "html")
    assert rc4 == 0
    d4 = json.loads(out4)
    assert d4["changed"] is True
    assert d4["deferred"] is False
    assert "New Epic" in tracker_path.read_text(encoding="utf-8")

    # Missing tracker.html with unchanged hash -> recreates file without mutating state.json
    state_before_backfill = state_path.read_bytes()
    tracker_path.unlink()
    rc5, out5, _ = cli("render", "html")
    assert rc5 == 0
    d5 = json.loads(out5)
    assert d5["changed"] is False
    assert d5["deferred"] is False
    assert tracker_path.exists()
    assert state_path.read_bytes() == state_before_backfill

    # Concurrent rev bump between read_validated() and mutate() triggers locked re-evaluation
    from feature_delivery import store as fd_store

    cli("epic", "add", "DEMO-3", "--title", "Concurrent Epic")
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:30:00Z")
    orig_read_validated = fd_store.Store.read_validated
    bumped = False

    def _racy_read_validated(self: fd_store.Store) -> dict[str, Any]:
        nonlocal bumped
        snap = orig_read_validated(self)
        if not bumped:
            bumped = True
            self.mutate(lambda s: model.add_epic(s, "DEMO-4", "Raced Epic"))
        return snap

    monkeypatch.setattr(fd_store.Store, "read_validated", _racy_read_validated)
    rc6, out6, _ = cli("render", "html")
    assert rc6 == 0
    d6 = json.loads(out6)
    assert d6["changed"] is True
    assert "Raced Epic" in tracker_path.read_text(encoding="utf-8")

    # Lost race: concurrent render already updated render_hash -> mutate_if does not bump rev
    cli("epic", "add", "DEMO-5", "--title", "Lost Race Epic")
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T13:00:00Z")
    lost_race_done = False
    state_after_inner: list[bytes] = []

    def _lost_race_read(self: fd_store.Store) -> dict[str, Any]:
        nonlocal lost_race_done
        snap = orig_read_validated(self)
        if not lost_race_done:
            lost_race_done = True
            monkeypatch.setattr(fd_store.Store, "read_validated", orig_read_validated)
            assert cli("render", "html")[0] == 0
            state_after_inner.append(state_path.read_bytes())
        return snap

    monkeypatch.setattr(fd_store.Store, "read_validated", _lost_race_read)
    rc7, out7, _ = cli("render", "html")
    assert rc7 == 0
    d7 = json.loads(out7)
    assert d7["changed"] is False
    assert d7["deferred"] is False
    assert state_after_inner and state_path.read_bytes() == state_after_inner[0]


def test_cli_render_slack_digest_and_needs(cli: Any, feature_dir: Path) -> None:
    rc_d, out_d, _ = cli("render", "slack", "--kind", "digest")
    assert rc_d == 0
    dd = json.loads(out_d)
    p = Path(dd["path"])
    assert p.parent == feature_dir / "outbox"
    assert p.name.startswith("digest-") and p.name.endswith(".txt")
    assert dd["lines"] == len(p.read_text(encoding="utf-8").splitlines())

    # needs with no open need writes no file
    rc_n, out_n, _ = cli("render", "slack", "--kind", "needs")
    assert rc_n == 0
    dn = json.loads(out_n)
    assert dn == {"path": None, "lines": 0}


def test_anchor_rejects_invalid_and_userinfo_urls() -> None:
    assert textsafe.anchor("javascript:alert(1)", "bad <x>") == "bad &lt;x&gt;"
    assert textsafe.anchor("http://example.com/a", "http") == "http"
    assert textsafe.anchor("https://" + "/path", "nohost") == "nohost"
    assert textsafe.anchor("https://user:pass@example.com/a", "cred") == "cred"
    assert textsafe.anchor("https://user@example.com/a", "at") == "at"
    ok = textsafe.anchor("https://example.com/path?a=1", "ok")
    assert (
        ok
        == '<a href="https://example.com/path?a=1" target="_blank" rel="noopener noreferrer">ok</a>'
    )


def test_estimate_height_bounds_and_formula() -> None:
    assert render.estimate_height(model.new_state("DEMO-1", "Empty")) == 80

    big = model.new_state("DEMO-1", "Big")
    model.add_epic(big, "DEMO-2", "E")
    for idx in range(1, 50):
        skey = f"DEMO-{10 + idx}"
        model.add_story(big, skey, "DEMO-2", f"S{idx}", "example-org/example-repo")
    assert render.estimate_height(big) == 2000

    fix = _fixture_state()
    # 2 open needs, 3 story/PR rows, 1 watch row -> 120 + 68 + 174 + 44 = 406
    assert render.estimate_height(fix) == 406


def test_slack_escaping_and_positive_formats() -> None:
    prof = synthetic_profile()
    st = _fixture_state()
    st["needs"][1]["ask"] = "<!channel> <@U123> <http://evil.example|PR 7> a|b"
    # Also test label with '|'
    link_with_pipe = textsafe.slack_link("https://example.com", "a|b")
    assert link_with_pipe == "<https://example.com|a/b>"

    needs_txt = render.slack(st, prof, "needs", NOW)
    assert "<!channel>" not in needs_txt
    assert "<@U123>" not in needs_txt
    assert "<http://evil.example" not in needs_txt
    for line in needs_txt.splitlines():
        assert not line.startswith(("•", "-", "*"))

    # Positive format with tracker recorded
    st_pos = _fixture_state()
    needs_pos = render.slack(st_pos, prof, "needs", NOW)
    lines_pos = needs_pos.splitlines()
    assert lines_pos[0] == ":bell: DEMO-1 needs you (2)"
    assert "<https://github.com/example-org/example-repo/pull/8|#8>" in lines_pos[1]
    assert "(4h)" in lines_pos[1]
    assert lines_pos[-1] == "<https://t3.example.com/threads/env-demo/thr-track|Tracker>"

    digest_pos = render.slack(st_pos, prof, "digest", NOW)
    dlines = digest_pos.splitlines()
    assert len(dlines) <= 5
    assert dlines[0] == ":sunrise: DEMO-1 digest"
    assert dlines[-1] == "<https://t3.example.com/threads/env-demo/thr-track|Tracker>"
    for line in dlines:
        assert not line.startswith(("•", "-", "*"))

    # Without tracker recorded
    st_pos["threads"]["tracker"] = ""
    needs_no_tr = render.slack(st_pos, prof, "needs", NOW)
    assert "|Tracker>" not in needs_no_tr
    digest_no_tr = render.slack(st_pos, prof, "digest", NOW)
    assert "|Tracker>" not in digest_no_tr
    assert len(digest_no_tr.splitlines()) <= 4
