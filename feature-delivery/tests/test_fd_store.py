from __future__ import annotations

import copy
import fcntl
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fd_fakes import FEATCTL_SCRIPT, PLUGIN_ROOT, run_cli_subprocess, synthetic_profile
from feature_delivery import model, profile, store
from feature_delivery.cli import main


def _add_epic_and_story(cli, story_key: str = "DEMO-11", epic_key: str = "DEMO-2") -> None:
    rc, _, err = cli("epic", "add", epic_key, "--title", "Epic")
    assert rc == 0, err
    rc, _, err = cli(
        "story",
        "add",
        story_key,
        "--epic",
        epic_key,
        "--title",
        "Story",
        "--repo",
        "example-org/example-repo",
    )
    assert rc == 0, err


def test_help_in_process_and_uv_script(cli) -> None:
    rc, out, _ = cli("--help", with_dir=False)
    assert rc == 0
    for word in ("init", "story", "need", "watch"):
        assert word in out

    proc = subprocess.run(
        ["uv", "run", "--script", str(FEATCTL_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for word in ("init", "story", "need", "watch"):
        assert word in proc.stdout


def test_fresh_feature_round_trip_and_validates(cli) -> None:
    rc, out, err = cli("show", "--json")
    assert rc == 0, err
    state = json.loads(out)
    assert state["feature"]["key"] == "DEMO-1"
    assert state["rev"] == 0
    assert model.validate(state) == []


def test_init_existing_invalid_name_and_no_key_flag(cli, feature_dir: Path, tmp_path: Path) -> None:
    state_path = feature_dir / "state.json"
    before = state_path.read_bytes()

    rc, _, _ = cli("init", "--title", "Again")
    assert rc == 1
    assert state_path.read_bytes() == before

    bad_dir = tmp_path / "demo"
    rc, _, _ = cli("--feature-dir", str(bad_dir), "init", "--title", "Bad", with_dir=False)
    assert rc == 1

    good_dir = tmp_path / "DEMO-99"
    # init takes no --key of its own (key comes from directory base name)
    rc, _, _ = cli(
        "--feature-dir",
        str(good_dir),
        "init",
        "--title",
        "Good",
        "--key",
        "DEMO-99",
        with_dir=False,
    )
    assert rc == 1
    rc2, _, _ = cli(
        "--feature-dir",
        str(good_dir),
        "init",
        "--title",
        "Good",
        with_dir=False,
    )
    assert rc2 == 0


def test_need_add_link_forms_and_malformed(cli) -> None:
    _add_epic_and_story(cli)
    cases = [
        ("jira:DEMO-3", {"kind": "jira", "key": "DEMO-3"}),
        (
            "pr:example-org/example-repo#7",
            {"kind": "pr", "repo": "example-org/example-repo", "number": 7},
        ),
        (
            "pr-comment:example-org/example-repo#7:123",
            {
                "kind": "pr-comment",
                "repo": "example-org/example-repo",
                "number": 7,
                "comment_id": 123,
            },
        ),
        (
            "pr-review-comment:example-org/example-repo#7:123",
            {
                "kind": "pr-review-comment",
                "repo": "example-org/example-repo",
                "number": 7,
                "comment_id": 123,
            },
        ),
        ("thread:t-1", {"kind": "thread", "id": "t-1"}),
        (
            "slack:C1:1700000000.000100",
            {"kind": "slack", "channel": "C1", "ts": "1700000000.000100"},
        ),
    ]
    for raw_link, _expected in cases:
        rc, out, err = cli("need", "add", "--ask", "Check", "--link", raw_link)
        assert rc == 0, err
        assert out.strip().startswith("N-")

    rc, out, _ = cli("show", "--json")
    assert rc == 0
    needs = json.loads(out)["needs"]
    assert [n["link"] for n in needs] == [exp for _, exp in cases]

    for bad in ("badlink", "pr:nope", "jira:bad", "slack:C1", "pr-comment:a/b#0:1"):
        rc, _, _ = cli("need", "add", "--ask", "Bad", "--link", bad)
        assert rc == 1


def test_story_base_plan_pr_handler_and_watch_remove(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    sha = "a1b2c3d"
    rc, _, err = cli(
        "story",
        "add",
        "DEMO-12",
        "--epic",
        "DEMO-2",
        "--title",
        "Child",
        "--repo",
        "example-org/example-repo",
        "--base",
        f"story:DEMO-11@{sha}",
    )
    assert rc == 0, err
    rc, _, err = cli("story", "plan", "DEMO-12", "--file", "/abs/plan.md")
    assert rc == 0, err
    rc, _, err = cli("pr", "add", "DEMO-12", "--number", "7", "--branch", "DEMO-12-slug")
    assert rc == 0, err
    rc, _, err = cli("pr", "handler", "DEMO-12", "7", "watch")
    assert rc == 0, err
    rc, _, err = cli("watch", "add", "--repo", "example-org/example-repo", "--number", "9")
    assert rc == 0, err

    rc, out, _ = cli("show", "--json")
    st = json.loads(out)
    s12 = next(s for s in st["stories"] if s["key"] == "DEMO-12")
    assert s12["base"] == {"kind": "story", "key": "DEMO-11", "at": sha}
    assert s12["plan_file"] == "/abs/plan.md"
    assert s12["prs"][0]["handler"] == "watch"
    assert len(st["watch"]) == 1

    rc, _, err = cli("story", "base", "DEMO-12", "--base", "main")
    assert rc == 0, err
    rc, _, err = cli("watch", "remove", "--repo", "example-org/example-repo", "--number", "9")
    assert rc == 0, err

    rc, out, _ = cli("show", "--json")
    st = json.loads(out)
    s12 = next(s for s in st["stories"] if s["key"] == "DEMO-12")
    assert s12["base"] == {"kind": "main"}
    assert st["watch"] == []


def test_show_text_output_stories_prs_and_open_needs(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "DEMO-11-b")[0] == 0
    rc, n1, _ = cli(
        "need", "add", "--ask", "Open ask", "--story", "DEMO-11", "--link", "jira:DEMO-11"
    )
    assert rc == 0
    rc, n2, _ = cli("need", "add", "--ask", "Closed ask", "--link", "thread:t-1")
    assert rc == 0
    assert cli("need", "resolve", n2.strip())[0] == 0

    rc, out, err = cli("show")
    assert rc == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert "DEMO-11" in lines[0]
    assert "plan" in lines[0] and "queued" in lines[0]
    assert "PR#7" in lines[0]
    assert "draft" in lines[0]
    assert "ci=none" in lines[0]
    assert "bot=none" in lines[0]
    assert "bot_open=0" in lines[0]
    assert "human_open=0" in lines[0]
    assert n1.strip() in lines[1]
    assert "Open ask" in lines[1]
    assert "Closed ask" not in out


def test_reject_self_dep_duplicate_key_and_unknown_story_refs(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert (
        cli(
            "story",
            "add",
            "DEMO-12",
            "--epic",
            "DEMO-2",
            "--title",
            "S",
            "--repo",
            "example-org/example-repo",
            "--dep",
            "DEMO-12",
        )[0]
        == 1
    )
    assert cli("epic", "add", "DEMO-11", "--title", "Dup")[0] == 1
    assert cli("need", "add", "--ask", "A", "--story", "DEMO-999", "--link", "thread:t")[0] == 1
    assert (
        cli(
            "watch",
            "add",
            "--repo",
            "example-org/example-repo",
            "--number",
            "9",
            "--overlaps",
            "DEMO-999",
        )[0]
        == 1
    )


def test_store_append_events_sequential_ids(feature_dir: Path) -> None:
    st = store.Store(feature_dir)
    ids1: list[str] = []
    ids2: list[str] = []

    def _fn1(_state: dict) -> None:
        ids1.extend(st.append_events([{"type": "head-moved"}, {"type": "ci-green"}]))

    def _fn2(_state: dict) -> None:
        ids2.extend(st.append_events([{"type": "merged"}]))

    st.mutate(_fn1)
    st.mutate(_fn2)
    assert ids1 == ["E-1", "E-2"]
    assert ids2 == ["E-3"]
    lines = (feature_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["E-1", "E-2", "E-3"]


def test_store_last_event_num_multichunk_and_corrupt_jsonl(feature_dir: Path) -> None:
    st = store.Store(feature_dir)
    ev_path = feature_dir / "events.jsonl"
    # Case 1: trailing blank lines exceed the 4096-byte backward chunk size
    ev_path.write_text(
        json.dumps({"id": "E-12", "type": "head-moved"}) + "\n" + ("\n" * 4500),
        encoding="utf-8",
    )
    assert ev_path.stat().st_size > 4096
    ids_blank: list[str] = []
    st.mutate(lambda _s: ids_blank.extend(st.append_events([{"type": "merged"}])))
    assert ids_blank == ["E-13"]

    # Case 2: final event line itself spans multiple 4096-byte chunks
    ev_path.write_text(
        json.dumps({"id": "E-43", "type": "head-moved"})
        + "\n"
        + json.dumps({"id": "E-44", "type": "head-moved", "pad": "x" * 5000})
        + "\n",
        encoding="utf-8",
    )
    assert ev_path.stat().st_size > 5000
    next_ids: list[str] = []
    st.mutate(lambda _s: next_ids.extend(st.append_events([{"type": "merged"}])))
    assert next_ids == ["E-45"]

    # Corrupt trailing JSON line raises store.Corrupt
    ev_path.write_text('{"id": "E-1", "type": "head-moved"}\n{not valid json\n', encoding="utf-8")
    with pytest.raises(store.Corrupt, match="invalid JSON line"):
        st.append_events([{"type": "merged"}])

    # Non-object trailing JSON line raises store.Corrupt (not AttributeError)
    ev_path.write_text('{"id": "E-1", "type": "head-moved"}\n[]\n', encoding="utf-8")
    with pytest.raises(store.Corrupt, match="must be a JSON object"):
        st.append_events([{"type": "merged"}])


def test_clock_format_age_explicit_none_and_naive_datetime() -> None:
    from datetime import datetime

    from feature_delivery import clock

    assert clock.format_age("2020-01-01T00:00:00Z", None) == "0m"
    assert clock.format_age("2026-12-01T10:00:00Z", datetime(2026, 12, 1, 12, 0, 0)) == "2h"


def test_cycle_kind_and_thread_remove_validation(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "b")[0] == 0
    assert cli("story", "cycle", "DEMO-11", "--kind", "restack", "--status", "running")[0] == 1
    assert cli("pr", "cycle", "DEMO-11", "7", "--kind", "build", "--status", "running")[0] == 1
    assert cli("thread", "remove", "tracker", "X")[0] == 1


def test_story_deps_replace_cycle_and_clear(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert (
        cli(
            "story",
            "add",
            "DEMO-12",
            "--epic",
            "DEMO-2",
            "--title",
            "S12",
            "--repo",
            "example-org/example-repo",
            "--dep",
            "DEMO-11",
        )[0]
        == 0
    )
    assert (
        cli(
            "story",
            "add",
            "DEMO-13",
            "--epic",
            "DEMO-2",
            "--title",
            "S13",
            "--repo",
            "example-org/example-repo",
        )[0]
        == 0
    )
    assert cli("story", "deps", "DEMO-13", "--dep", "DEMO-11")[0] == 0
    assert cli("story", "deps", "DEMO-13", "--dep", "DEMO-13")[0] == 1
    assert cli("story", "deps", "DEMO-13", "--dep", "DEMO-999")[0] == 1
    # Cycle: DEMO-12 depends on DEMO-11; making DEMO-11 depend on DEMO-12 creates cycle
    assert cli("story", "deps", "DEMO-11", "--dep", "DEMO-12")[0] == 1
    assert cli("story", "deps", "DEMO-13")[0] == 0
    _, out, _ = cli("show", "--story", "DEMO-13", "--json")
    assert json.loads(out)["deps"] == []


def test_story_drop_guards_and_cleanup(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert (
        cli(
            "story",
            "add",
            "DEMO-12",
            "--epic",
            "DEMO-2",
            "--title",
            "S12",
            "--repo",
            "example-org/example-repo",
            "--dep",
            "DEMO-11",
        )[0]
        == 0
    )
    assert (
        cli(
            "story",
            "add",
            "DEMO-13",
            "--epic",
            "DEMO-2",
            "--title",
            "S13",
            "--repo",
            "example-org/example-repo",
            "--base",
            "story:DEMO-11@1234567",
        )[0]
        == 0
    )
    assert (
        cli(
            "story",
            "add",
            "DEMO-14",
            "--epic",
            "DEMO-2",
            "--title",
            "S14",
            "--repo",
            "example-org/example-repo",
        )[0]
        == 0
    )
    assert cli("pr", "add", "DEMO-14", "--number", "7", "--branch", "b14")[0] == 0
    assert cli("story", "drop", "DEMO-14")[0] == 1  # has PR
    assert cli("story", "drop", "DEMO-11")[0] == 1  # dep & base

    assert cli("story", "deps", "DEMO-12")[0] == 0
    assert cli("story", "base", "DEMO-13", "--base", "main")[0] == 0

    rc, nid, _ = cli("need", "add", "--ask", "Wait", "--story", "DEMO-11", "--link", "thread:t1")
    assert rc == 0
    assert cli("story", "drop", "DEMO-11")[0] == 1  # open need
    assert cli("need", "resolve", nid.strip())[0] == 0
    assert (
        cli(
            "watch",
            "add",
            "--repo",
            "example-org/example-repo",
            "--number",
            "20",
            "--overlaps",
            "DEMO-11",
        )[0]
        == 0
    )

    assert cli("story", "drop", "DEMO-11")[0] == 0
    _, out, _ = cli("show", "--json")
    st = json.loads(out)
    assert [s["key"] for s in st["stories"]] == ["DEMO-12", "DEMO-13", "DEMO-14"]
    assert st["watch"][0]["overlaps"] == []
    assert st["needs"][0]["story"] == ""
    assert model.validate(st) == []


def test_story_worktree(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("story", "worktree", "DEMO-11", "/abs/wt")[0] == 0
    assert cli("story", "worktree", "DEMO-11", "rel/wt")[0] == 1
    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    assert json.loads(out)["build_worktree"] == "/abs/wt"


def test_need_until_values_and_show(cli) -> None:
    rc, _, _ = cli("need", "add", "--ask", "Default", "--link", "thread:t1")
    assert rc == 0
    rc, _, _ = cli("need", "add", "--ask", "Reply", "--until", "reply", "--link", "thread:t2")
    assert rc == 0
    rc, _, _ = cli("need", "add", "--ask", "Bad", "--until", "whenever", "--link", "thread:t3")
    assert rc == 1

    rc, out, _ = cli("show")
    assert rc == 0
    assert "[manual]" in out
    assert "[reply]" in out


def test_story_note_preserves_at_when_unchanged(cli, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:00:00Z")
    assert cli("story", "note", "DEMO-11", "--source", "gate", "--text", "Waiting")[0] == 0
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T13:00:00Z")
    assert cli("story", "note", "DEMO-11", "--source", "gate", "--text", "Waiting")[0] == 0

    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    assert json.loads(out)["notes"]["gate"]["at"] == "2026-12-01T12:00:00Z"

    assert cli("story", "note", "DEMO-11", "--source", "gate", "--text", "Changed")[0] == 0
    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    assert json.loads(out)["notes"]["gate"]["at"] == "2026-12-01T13:00:00Z"


def test_pr_cycle_stamps_fix_head(cli, feature_dir: Path) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "b1")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "8", "--branch", "b2")[0] == 0
    assert cli("pr", "add", "DEMO-11", "--number", "9", "--branch", "b3")[0] == 0

    st = store.Store(feature_dir)

    def _seed(state: dict) -> None:
        prs = state["stories"][0]["prs"]
        prs[0]["observed"].update({"head": "aaaa111", "ci": "red"})
        prs[1]["observed"].update(
            {"head": "bbbb222", "ci": "green", "bot_head": "bbbb222", "bot_open_threads": 1}
        )
        prs[2]["observed"].update(
            {"head": "cccc333", "ci": "green", "bot_head": "cccc333", "bot_open_threads": 0}
        )

    st.mutate(_seed)

    assert cli("pr", "cycle", "DEMO-11", "7", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "8", "--kind", "pr-review", "--status", "running")[0] == 0
    assert cli("pr", "cycle", "DEMO-11", "9", "--kind", "pr-review", "--status", "running")[0] == 0

    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    prs = json.loads(out)["prs"]
    assert prs[0]["fix_head"] == {"ci": "aaaa111", "bot": ""}
    assert prs[1]["fix_head"] == {"ci": "", "bot": "bbbb222"}
    assert prs[2]["fix_head"] == {"ci": "", "bot": ""}


def test_story_note_sources_and_clear(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("story", "note", "DEMO-11", "--source", "gate", "--text", "G")[0] == 0
    assert cli("story", "note", "DEMO-11", "--source", "e2e", "--text", "E")[0] == 0
    assert cli("story", "note", "DEMO-11", "--text", "Default")[0] == 0
    assert cli("story", "note", "DEMO-11", "--source", "other", "--text", "X")[0] == 1
    assert cli("story", "note", "DEMO-11", "--source", "gate", "--text", "")[0] == 0

    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    notes = json.loads(out)["notes"]
    assert set(notes.keys()) == {"e2e", "status"}


def test_story_cycle_no_pr(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "done", "--no-pr")[0] == 1
    assert (
        cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "running", "--no-pr")[0]
        == 1
    )
    assert (
        cli("story", "cycle", "DEMO-11", "--kind", "build", "--status", "done", "--no-pr")[0] == 0
    )
    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    assert json.loads(out)["no_pr"] is True


def test_epic_kind_root_vs_feature_kind_root(cli, tmp_path: Path) -> None:
    epic_dir = tmp_path / "DEMO-10"
    assert (
        cli(
            "--feature-dir",
            str(epic_dir),
            "init",
            "--title",
            "EpicRoot",
            "--kind",
            "epic",
            with_dir=False,
        )[0]
        == 0
    )
    assert (
        cli(
            "--feature-dir",
            str(epic_dir),
            "story",
            "add",
            "DEMO-11",
            "--epic",
            "DEMO-10",
            "--title",
            "S",
            "--repo",
            "example-org/example-repo",
            with_dir=False,
        )[0]
        == 0
    )
    assert (
        cli(
            "--feature-dir", str(epic_dir), "epic", "add", "DEMO-12", "--title", "E", with_dir=False
        )[0]
        == 1
    )

    # Default feature root rejects story --epic pointing at root
    assert (
        cli(
            "story",
            "add",
            "DEMO-11",
            "--epic",
            "DEMO-1",
            "--title",
            "S",
            "--repo",
            "example-org/example-repo",
        )[0]
        == 1
    )


def test_watch_note_and_thread(cli) -> None:
    assert cli("watch", "add", "--repo", "example-org/example-repo", "--number", "9")[0] == 0
    assert (
        cli("watch", "note", "--repo", "example-org/example-repo", "--number", "9", "--text", "Hi")[
            0
        ]
        == 0
    )
    assert (
        cli(
            "watch",
            "thread",
            "--repo",
            "example-org/example-repo",
            "--number",
            "9",
            "--thread",
            "th-1",
        )[0]
        == 0
    )
    assert (
        cli(
            "watch", "note", "--repo", "example-org/example-repo", "--number", "99", "--text", "No"
        )[0]
        == 1
    )
    assert (
        cli(
            "watch",
            "thread",
            "--repo",
            "example-org/example-repo",
            "--number",
            "99",
            "--thread",
            "th-1",
        )[0]
        == 1
    )
    _, out, _ = cli("show", "--json")
    row = json.loads(out)["watch"][0]
    assert row["overlaps"] == []
    assert row["note"] == "Hi"
    assert row["thread"] == "th-1"

    assert (
        cli(
            "watch",
            "thread",
            "--repo",
            "example-org/example-repo",
            "--number",
            "9",
            "--thread",
            "",
        )[0]
        == 0
    )
    _, out, _ = cli("show", "--json")
    assert json.loads(out)["watch"][0]["thread"] == ""


def test_home_pointer_and_key_resolution(
    cli, feature_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ptr = tmp_path / "cfg" / "home"
    monkeypatch.setenv("FEATCTL_HOME_POINTER", str(ptr))

    assert cli("--key", "DEMO-1", "show", with_dir=False)[0] == 1
    _, _, err = cli("--key", "DEMO-1", "show", with_dir=False)
    assert "run setup first" in err
    assert cli("show", with_dir=False)[0] == 1

    assert cli("home", "set", "relative/path", with_dir=False)[0] == 1
    assert cli("home", "set", str(tmp_path / "missing"), with_dir=False)[0] == 1

    home_dir = feature_dir.parent
    assert cli("home", "set", str(home_dir), with_dir=False)[0] == 0
    rc, out, _ = cli("home", "show", with_dir=False)
    assert rc == 0
    assert out.strip() == str(home_dir)

    rc1, out1, _ = cli("--key", "DEMO-1", "show", "--json", with_dir=False)
    rc2, out2, _ = cli("show", "--json")
    assert rc1 == 0 and rc2 == 0 and out1 == out2

    rc, _, err = cli("profile", "check", with_dir=False)
    assert rc == 0, err


def test_8_subprocesses_add_different_stories_concurrently(tmp_path: Path) -> None:
    fdir = tmp_path / "DEMO-1"
    assert main(["--feature-dir", str(fdir), "init", "--title", "Conc", "--kind", "epic"]) == 0

    def _add(i: int) -> subprocess.CompletedProcess[str]:
        return run_cli_subprocess(
            fdir,
            "story",
            "add",
            f"DEMO-{10 + i}",
            "--epic",
            "DEMO-1",
            "--title",
            f"Story {i}",
            "--repo",
            "example-org/example-repo",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_add, range(8)))

    for res in results:
        assert res.returncode == 0, res.stderr

    state = store.Store(fdir).read()
    assert len(state["stories"]) == 8
    assert state["rev"] == 8
    assert model.validate(state) == []


def test_8_subprocesses_set_same_note_concurrently(feature_dir: Path) -> None:
    assert main(["--feature-dir", str(feature_dir), "epic", "add", "DEMO-2", "--title", "E"]) == 0
    assert (
        main(
            [
                "--feature-dir",
                str(feature_dir),
                "story",
                "add",
                "DEMO-11",
                "--epic",
                "DEMO-2",
                "--title",
                "S",
                "--repo",
                "example-org/example-repo",
            ]
        )
        == 0
    )

    def _note(i: int) -> subprocess.CompletedProcess[str]:
        return run_cli_subprocess(feature_dir, "story", "note", "DEMO-11", "--text", f"note-{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_note, range(8)))

    for res in results:
        assert res.returncode == 0, res.stderr

    state = store.Store(feature_dir).read()
    assert state["stories"][0]["notes"]["status"]["text"] in {f"note-{i}" for i in range(8)}


def test_lock_busy_exit_3_while_show_exits_0(
    cli, feature_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FEATCTL_LOCK_TIMEOUT", "0.5")
    lock_file = feature_dir / "state.json.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc, _, _ = cli("epic", "add", "DEMO-2", "--title", "Blocked")
        assert rc == 3
        rc_show, _, _ = cli("show")
        assert rc_show == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_argparse_errors_exit_1_not_2(cli) -> None:
    rc1, _, _ = cli("show", "--unknown-flag")
    assert rc1 == 1
    rc2, _, _ = cli("init")
    assert rc2 == 1


def test_show_story_json_and_unknown_story(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _add_epic_and_story(cli, "DEMO-12", "DEMO-3")
    rc, out, _ = cli("show", "--story", "DEMO-12", "--json")
    assert rc == 0
    assert json.loads(out)["key"] == "DEMO-12"
    assert cli("show", "--story", "DEMO-999", "--json")[0] == 1


def test_story_pr_defaults_worktree_and_duplicates(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    s11 = json.loads(out)
    assert s11["cycle"]["kind"] == "plan"
    assert s11["cycle"]["status"] == "queued"

    assert (
        cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "b", "--worktree", "rel/path")[0]
        == 1
    )
    assert (
        cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "b", "--worktree", "/abs/wt1")[0]
        == 0
    )
    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    pr = json.loads(out)["prs"][0]
    assert pr["handler"] == "orchestrator"
    assert pr["observed"]["pr_state"] == "draft"
    assert pr["cycle"]["kind"] == "pr-review"
    assert pr["cycle"]["status"] == "queued"
    assert pr["worktree"] == "/abs/wt1"

    assert cli("pr", "worktree", "DEMO-11", "7", "/abs/wt2")[0] == 0
    assert cli("pr", "worktree", "DEMO-11", "7", "rel/wt")[0] == 1
    assert cli("pr", "worktree", "DEMO-11", "99", "/abs/wt2")[0] == 1

    assert cli("pr", "add", "DEMO-11", "--number", "7", "--branch", "b2")[0] == 1
    assert cli("watch", "add", "--repo", "example-org/example-repo", "--number", "7")[0] == 1
    assert cli("watch", "add", "--repo", "example-org/example-repo", "--number", "9")[0] == 0
    assert cli("watch", "add", "--repo", "example-org/example-repo", "--number", "9")[0] == 1


def test_thread_set_and_remove(cli) -> None:
    assert cli("thread", "set", "e2e", "t-1")[0] == 0
    assert cli("thread", "set", "e2e", "t-2")[0] == 0
    _, out, _ = cli("show", "--json")
    assert json.loads(out)["threads"]["e2e"] == ["t-1", "t-2"]

    assert cli("thread", "remove", "e2e", "t-1")[0] == 0
    _, out, _ = cli("show", "--json")
    assert json.loads(out)["threads"]["e2e"] == ["t-2"]

    assert cli("thread", "set", "reviewer", "t-3")[0] == 1


def test_settings_set_valid_and_invalid(cli) -> None:
    assert cli("settings", "set", "e2e.rebuild", "cold")[0] == 0
    assert cli("settings", "set", "caps.build", "3")[0] == 0
    assert cli("settings", "set", "e2e.auto_include_authors", '["reviewer-a"]')[0] == 0

    _, out, _ = cli("show", "--json")
    settings = json.loads(out)["settings"]
    assert settings["e2e"]["rebuild"] == "cold"
    assert settings["caps"]["build"] == 3
    assert settings["e2e"]["auto_include_authors"] == ["reviewer-a"]

    assert cli("settings", "set", "e2e.rebuild", "tepid")[0] == 1
    assert cli("settings", "set", "caps.build", "0")[0] == 1
    assert cli("settings", "set", "unknown.path", "1")[0] == 1


def test_failed_validation_leaves_state_identical_and_releases_lock(cli, feature_dir: Path) -> None:
    state_path = feature_dir / "state.json"
    before = state_path.read_bytes()
    st = store.Store(feature_dir)

    with pytest.raises(model.Invalid):
        st.mutate(lambda s: s.__setitem__("extra_bad_key", 1))

    assert state_path.read_bytes() == before
    assert cli("epic", "add", "DEMO-2", "--title", "After")[0] == 0


def test_os_replace_failure_leaves_state_intact_and_next_mutation_cleans_temp(
    cli, feature_dir: Path
) -> None:
    state_path = feature_dir / "state.json"
    before = state_path.read_bytes()
    st = store.Store(feature_dir)

    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        st.mutate(lambda s: model.add_epic(s, "DEMO-2", "Epic"))

    assert state_path.read_bytes() == before
    assert list(feature_dir.glob("state.json.tmp.*")) == []

    assert cli("epic", "add", "DEMO-2", "--title", "Epic")[0] == 0
    assert list(feature_dir.glob("state.json.tmp.*")) == []


def test_corrupt_state_json_exits_1_naming_file(cli, feature_dir: Path) -> None:
    state_path = feature_dir / "state.json"
    state_path.write_text("not json", encoding="utf-8")
    for args in (("show",), ("epic", "add", "DEMO-2", "--title", "E")):
        rc, _, err = cli(*args)
        assert rc == 1
        assert str(state_path) in err
    assert state_path.read_text(encoding="utf-8") == "not json"


def test_validate_rejects_malformed_shapes() -> None:
    base = model.new_state("DEMO-1", "Demo")
    model.add_epic(base, "DEMO-2", "Epic")
    model.add_story(base, "DEMO-11", "DEMO-2", "S11", "example-org/example-repo")
    model.add_story(base, "DEMO-12", "DEMO-2", "S12", "example-org/example-repo")
    model.add_pr(base, "DEMO-11", 7, "DEMO-11-b")
    assert model.validate(base) == []

    def _mut(fn):
        s = copy.deepcopy(base)
        fn(s)
        assert model.validate(s) != []

    _mut(lambda s: s.__setitem__("bogus", 1))
    _mut(lambda s: s["stories"][0]["prs"][0]["observed"].__setitem__("pr_state", "open"))
    _mut(lambda s: s["stories"][0].__setitem__("epic", "DEMO-999"))
    _mut(lambda s: s["stories"].append(copy.deepcopy(s["stories"][0])))
    _mut(lambda s: s["stories"][0]["deps"].append("DEMO-999"))
    _mut(
        lambda s: s["stories"][0].__setitem__(
            "base", {"kind": "story", "key": "DEMO-999", "at": "abcdef1"}
        )
    )
    _mut(
        lambda s: (
            s["stories"][0]["deps"].append("DEMO-12"),
            s["stories"][1]["deps"].append("DEMO-11"),
        )
    )
    _mut(
        lambda s: s["stories"][0]["notes"].__setitem__(
            "status", {"text": "x" * 201, "links": [], "at": ""}
        )
    )
    _mut(
        lambda s: s["needs"].append(
            {
                "id": "N-1",
                "since": "",
                "ask": "a",
                "story": "",
                "link": {"kind": "url"},
                "until": "manual",
                "resolved_at": None,
                "dm_at": None,
            }
        )
    )
    _mut(
        lambda s: s["needs"].append(
            {
                "id": "N-1",
                "since": "",
                "ask": "a",
                "story": "",
                "link": {"kind": "pr", "repo": "r", "number": "7"},
                "until": "manual",
                "resolved_at": None,
                "dm_at": None,
            }
        )
    )
    _mut(
        lambda s: s["manifests"].extend(
            [
                {
                    "id": f"M-{i}",
                    "at": "",
                    "heads": {},
                    "result": "pass",
                    "criteria": {"passed": 0, "total": 0},
                }
                for i in range(6)
            ]
        )
    )


def test_newer_schema_version_exits_1_and_writes_nothing(
    cli, fake_tools, feature_dir: Path
) -> None:
    dec_path = feature_dir / "decisions.md"
    dec_path.write_text(
        "# Decisions\n\n### D-1 (2026-12-01T12:00:00Z) [pending-review]\n", encoding="utf-8"
    )
    dec_before = dec_path.read_bytes()

    state_path = feature_dir / "state.json"
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data["schema_version"] = 2
    state_path.write_text(json.dumps(data), encoding="utf-8")
    before = state_path.read_bytes()

    fake_tools.set_routes(
        [
            {
                "tool": "gh",
                "match": ["repos/example-org/example-repo/pulls/7"],
                "stdout": json.dumps(
                    {
                        "number": 7,
                        "user": {"login": "operator"},
                        "head": {"sha": "a" * 40},
                    }
                ),
            }
        ]
    )

    for args in (
        ("show",),
        ("epic", "add", "DEMO-2", "--title", "E"),
        ("events", "list"),
        (
            "decide",
            "add",
            "--class",
            "impl",
            "--question",
            "Q",
            "--answer",
            "A",
            "--story",
            "DEMO-11",
        ),
        (
            "decide",
            "add",
            "--class",
            "impl",
            "--question",
            "Q",
            "--answer",
            "A",
        ),
        ("decide", "list"),
        ("decide", "ack", "D-1"),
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
    ):
        rc, _, err = cli(*args)
        assert rc == 1, f"expected rc=1 for {args}, got {rc}: {err}"
        assert "newer featctl" in err
        assert state_path.read_bytes() == before
        assert dec_path.read_bytes() == dec_before


def test_cycle_since_and_cycles_done_idempotent(cli, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:00:00Z")
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "done")[0] == 0
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T13:00:00Z")
    assert cli("story", "cycle", "DEMO-11", "--kind", "plan", "--status", "done")[0] == 0

    _, out, _ = cli("show", "--story", "DEMO-11", "--json")
    s = json.loads(out)
    assert s["cycle"]["since"] == "2026-12-01T12:00:00Z"
    assert s["cycles_done"] == ["plan"]


def test_need_ids_and_resolve(cli) -> None:
    rc1, out1, _ = cli("need", "add", "--ask", "First", "--link", "thread:t1")
    rc2, out2, _ = cli("need", "add", "--ask", "Second", "--link", "thread:t2")
    assert rc1 == 0 and out1.strip() == "N-1"
    assert rc2 == 0 and out2.strip() == "N-2"
    assert cli("need", "resolve", "N-1")[0] == 0
    _, out, _ = cli("show", "--json")
    needs = json.loads(out)["needs"]
    assert needs[0]["resolved_at"] == "2026-12-01T12:00:00Z"
    assert needs[1]["resolved_at"] is None


def test_file_modes(feature_dir: Path) -> None:
    assert stat.S_IMODE(feature_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((feature_dir / "state.json").stat().st_mode) == 0o600


def test_profile_check_validation(cli, feature_dir: Path, tmp_path: Path) -> None:
    assert cli("profile", "check")[0] == 0

    prof_path = feature_dir.parent / "profile.json"
    base_prof = synthetic_profile()

    def _check_bad(mut_fn, expected_substr: str, mode: int = 0o600) -> None:
        p = copy.deepcopy(base_prof)
        mut_fn(p)
        prof_path.write_text(json.dumps(p), encoding="utf-8")
        os.chmod(prof_path, mode)
        rc, _, err = cli("profile", "check")
        assert rc == 1
        assert expected_substr in err

    _check_bad(lambda p: p.pop("pulse"), "pulse")
    _check_bad(lambda p: p["operator"].__setitem__("display_name", "  "), "display_name")
    _check_bad(lambda p: p["operator"].__setitem__("github_login", ""), "github_login")
    _check_bad(lambda p: p["t3"].__setitem__("base_url", "http://t3.example.com"), "https")
    _check_bad(lambda p: p["jira"].__setitem__("access", "maybe"), "jira.access")
    _check_bad(lambda p: p["slack"].__setitem__("dm_command", ["slackdm"]), "{file}")
    _check_bad(
        lambda p: p["repos"]["example-org/example-repo"].__setitem__("path", "rel/path"),
        "absolute path",
    )
    _check_bad(
        lambda p: p.__setitem__("private_denylist_path", str(tmp_path / "missing-deny.txt")),
        "private_denylist_path",
    )
    _check_bad(lambda _p: None, "0600", mode=0o644)


def test_key_traversal_rejected(cli) -> None:
    rc, _, _ = cli("--key", "../other", "show", with_dir=False)
    assert rc == 1


def test_branch_and_sha_validation(cli) -> None:
    _add_epic_and_story(cli, "DEMO-11")
    for bad_branch in ("-flag", "feat..bar", "feat;rm", "feat.lock"):
        assert not model.is_valid_branch(bad_branch)
        assert cli("pr", "add", "DEMO-11", "--number", "7", "--branch", bad_branch)[0] == 1

    for bad_sha in ("abc123", "zzzzzzz", "12345"):
        assert not model.is_valid_sha(bad_sha)
        assert (
            cli(
                "story",
                "add",
                "DEMO-12",
                "--epic",
                "DEMO-2",
                "--title",
                "S12",
                "--repo",
                "example-org/example-repo",
                "--base",
                f"story:DEMO-11@{bad_sha}",
            )[0]
            == 1
        )


def test_store_lock_context_manager(feature_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st = store.Store(feature_dir)
    before = (feature_dir / "state.json").read_bytes()
    with st.lock():
        assert (feature_dir / "state.json").read_bytes() == before

        # Another caller cannot acquire while held
        monkeypatch.setenv("FEATCTL_LOCK_TIMEOUT", "0.2")
        proc = run_cli_subprocess(feature_dir, "epic", "add", "DEMO-2", "--title", "Blocked")
        assert proc.returncode == 3

        # Direct second Store.lock() in-process also raises Busy
        st2 = store.Store(feature_dir)
        with pytest.raises(store.Busy), st2.lock():
            pass

    assert json.loads((feature_dir / "state.json").read_text(encoding="utf-8"))["rev"] == 0


def test_profile_git_product_repo_check(tmp_path: Path) -> None:
    def _write_prof(directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        p = directory / "profile.json"
        p.write_text(json.dumps(synthetic_profile()), encoding="utf-8")
        os.chmod(p, 0o600)
        return p

    # 1. Inside product repo -> rejected
    prod = tmp_path / "prod-repo"
    prod.mkdir()
    subprocess.run(["git", "-C", str(prod), "init"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(prod),
            "remote",
            "add",
            "origin",
            "git@github.com:example-org/example-repo.git",
        ],
        check=True,
        capture_output=True,
    )
    prof_prod = _write_prof(prod)
    probs = profile.check(profile.load(prof_prod), prof_prod)
    assert any("profile must not live inside a product repository" in m for m in probs)

    # 2. Inside unrelated git repo -> passes
    other = tmp_path / "other-repo"
    other.mkdir()
    subprocess.run(["git", "-C", str(other), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(other), "remote", "add", "origin", "git@github.com:unrelated/notes.git"],
        check=True,
        capture_output=True,
    )
    prof_other = _write_prof(other)
    assert profile.check(profile.load(prof_other), prof_other) == []

    # 3. Not a git repo -> passes
    plain = tmp_path / "plain"
    prof_plain = _write_prof(plain)
    assert profile.check(profile.load(prof_plain), prof_plain) == []


def test_launcher_resolution_and_symlinks(feature_dir: Path, tmp_path: Path) -> None:
    launcher_path = feature_dir / "bin" / "featctl.py"
    assert stat.S_IMODE(launcher_path.stat().st_mode) == 0o700

    direct = run_cli_subprocess(feature_dir, "show", "--json")
    assert direct.returncode == 0, direct.stderr

    # 1. With FEATCTL_PLUGIN_ROOT
    env_root = os.environ.copy()
    env_root["FEATCTL_PLUGIN_ROOT"] = str(PLUGIN_ROOT)
    via_env = subprocess.run(
        [sys.executable, str(launcher_path), "show", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env_root,
    )
    assert via_env.returncode == 0, via_env.stderr
    assert via_env.stdout == direct.stdout

    # 2. With HOME/.claude/plugins/installed_plugins.json and no FEATCTL_PLUGIN_ROOT
    fake_home = tmp_path / "fake-home"
    plugins_dir = fake_home / ".claude" / "plugins"
    plugins_dir.mkdir(parents=True)
    (plugins_dir / "installed_plugins.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "feature-delivery@personal-claude-marketplace": [
                        {"installPath": str(PLUGIN_ROOT)}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    env_home = os.environ.copy()
    env_home.pop("FEATCTL_PLUGIN_ROOT", None)
    env_home["HOME"] = str(fake_home)
    via_home = subprocess.run(
        [sys.executable, str(launcher_path), "show", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env_home,
    )
    assert via_home.returncode == 0, via_home.stderr
    assert via_home.stdout == direct.stdout

    # 3. With neither -> exits 1 with install hint
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    env_none = os.environ.copy()
    env_none.pop("FEATCTL_PLUGIN_ROOT", None)
    env_none["HOME"] = str(empty_home)
    via_none = subprocess.run(
        [sys.executable, str(launcher_path), "show", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env_none,
    )
    assert via_none.returncode == 1
    assert "claude plugin install feature-delivery@personal-claude-marketplace" in via_none.stderr

    # 4. Symlinked workspace path preserved (abspath, not realpath)
    symlink_parent = tmp_path / "symlink-ws"
    symlink_parent.symlink_to(feature_dir.parent)
    sym_launcher = symlink_parent / "DEMO-1" / "bin" / "featctl.py"
    via_sym = subprocess.run(
        [sys.executable, str(sym_launcher), "show", "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=env_root,
    )
    assert via_sym.returncode == 0, via_sym.stderr
    assert via_sym.stdout == direct.stdout


def test_profile_check_non_utf8_denylist_and_launcher_malformed_installed_plugins(
    cli, feature_dir: Path, tmp_path: Path
) -> None:
    prof_path = feature_dir.parent / "profile.json"
    deny_path = tmp_path / "denylist.txt"
    deny_path.write_bytes(b"\xff\xfe\x00\x01")
    prof = synthetic_profile()
    prof["private_denylist_path"] = str(deny_path)
    prof_path.write_text(json.dumps(prof), encoding="utf-8")
    os.chmod(prof_path, 0o600)
    rc, _, err = cli("profile", "check")
    assert rc == 1
    assert "not readable" in err

    # Launcher handles non-dict JSON and non-dict plugins in installed_plugins.json
    launcher_path = feature_dir / "bin" / "featctl.py"
    fake_home = tmp_path / "malformed-home"
    plugins_dir = fake_home / ".claude" / "plugins"
    plugins_dir.mkdir(parents=True)
    installed = plugins_dir / "installed_plugins.json"
    env_bad = os.environ.copy()
    env_bad.pop("FEATCTL_PLUGIN_ROOT", None)
    env_bad["HOME"] = str(fake_home)

    for payload in ("[]", '{"plugins": []}'):
        installed.write_text(payload, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(launcher_path), "show", "--json"],
            capture_output=True,
            text=True,
            check=False,
            env=env_bad,
        )
        assert proc.returncode == 1
        assert "not installed" in proc.stderr
