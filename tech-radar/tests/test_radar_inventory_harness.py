"""Tests for AI harness inventory and CLI/code fingerprints (Spec 04, A12, A13)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
import secret_samples
from tech_radar import context, http, inventory, procs

FIXED_NOW = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


def _make_ctx(
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> context.Ctx:
    return context.build(
        transports={
            "http": replay_http("classify"),
            "gh": replay_gh(),
            "procs": replay_procs(),
        },
        now=FIXED_NOW,
    )


def test_harness_mcp_transcript_metrics_and_cli_fingerprints(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    _ = fixture_home
    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    inventory.collect(ctx)

    # 1. MCP names recorded without header/env values
    mcp_rows = ctx.db.execute(
        "SELECT e.entity_id, e.name, u.version, u.attrs_json "
        "FROM entities e JOIN usages u ON e.entity_id = u.entity_id "
        "WHERE e.kind = 'mcp'"
    ).fetchall()
    mcp_ids = {str(r["entity_id"]) for r in mcp_rows}
    assert "mcp:github" in mcp_ids
    assert "mcp:custom-uvx" in mcp_ids

    db_dump = "\n".join(ctx.db.iterdump())
    assert "TOOL_RESULT_SECRET_CANARY" not in db_dump
    for secret_name, canary in secret_samples.raw_canary_substrings().items():
        assert canary not in db_dump, f"secret {secret_name} leaked into DB"

    # 2. Metrics has harness:tool/Bash token and byte totals (A13)
    bash_metrics = {
        str(r["metric"]): float(r["value"])
        for r in ctx.db.execute(
            "SELECT metric, value FROM metrics WHERE entity_id = 'harness:tool/Bash'"
        ).fetchall()
    }
    assert "tokens" in bash_metrics and bash_metrics["tokens"] > 0
    assert "bytes" in bash_metrics and bash_metrics["bytes"] > 0

    # 3. CLI subcommand/flag fingerprints (A12) with no flag values
    fp_rows = ctx.db.execute("SELECT context, kind, token FROM fingerprints").fetchall()
    subcommands = {str(r["token"]) for r in fp_rows if r["kind"] == "subcommand"}
    flags = {str(r["token"]) for r in fp_rows if r["kind"] == "flag"}

    assert "uv sync" in subcommands
    assert "--frozen" in flags
    assert "gh pr" in subcommands
    assert "--state" in flags
    assert "open" not in flags
    assert not any("=" in f for f in flags)

    # 4. Nothing derived from shell history beyond command names
    hist_rows = [r for r in fp_rows if r["context"] == "system:shell-history"]
    assert hist_rows
    assert all(r["kind"] == "cmd" for r in hist_rows)


def test_t3_db_handle_is_read_only_and_unknown_schema_records_skipped_reason(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    t3_db = fixture_home / ".t3" / "userdata" / "statev2.sqlite"
    ro_conn = inventory.harness.open_t3_db(t3_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("CREATE TABLE should_fail(id INTEGER)")
    finally:
        ro_conn.close()

    # Replace statev2.sqlite with an unrecognized schema
    t3_db.unlink()
    bad_conn = sqlite3.connect(str(t3_db))
    bad_conn.execute("CREATE TABLE unrelated_table(x TEXT)")
    bad_conn.commit()
    bad_conn.close()

    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    inventory.harness.collect(ctx)

    row = ctx.db.execute(
        "SELECT skipped_reason FROM source_health WHERE source_id = 't3_state_db'"
    ).fetchone()
    assert row is not None
    assert row["skipped_reason"] == "t3 schema not recognized"


def test_t3_scheduled_tasks_and_claude_transcript_dedupe(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    t3_db = fixture_home / ".t3" / "userdata" / "statev2.sqlite"
    conn = sqlite3.connect(str(t3_db))
    try:
        conn.execute(
            "INSERT INTO scheduled_tasks("
            "task_id, title, prompt, enabled, schedule_json, project_id, "
            "workspace_strategy_json, model_selection_json, runtime_mode, interaction_mode, "
            "created_by, creation_source, created_at, updated_at, last_run_status, "
            "run_count, webhook_secret"
            ") VALUES (?, ?, ?, 1, '{}', 'proj-radar-1', '{}', ?, 'auto', 'default', "
            "'user', 'ui', '2026-10-20T00:00:00Z', '2026-10-20T00:00:00Z', 'ok', 3, ?)",
            (
                "sched-daily-radar",
                "Daily Tech Radar",
                "SECRET_PROMPT_DO_NOT_RECORD",
                '{"model":"claude-opus-5-5"}',
                "SECRET_WEBHOOK_TOKEN_DO_NOT_RECORD",
            ),
        )
        # Create a matching Claude transcript file for thread:project:proj-radar-1:0003's session
        claude_proj = fixture_home / ".claude" / "projects" / "test-proj"
        claude_proj.mkdir(parents=True, exist_ok=True)
        (claude_proj / "sess-1.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
        conn.execute(
            "UPDATE orchestration_v2_projection_threads "
            "SET active_provider_thread_id = 'sess-1' "
            "WHERE thread_id = 'thread:project:proj-radar-1:0003'"
        )
        conn.commit()
    finally:
        conn.close()

    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    out = inventory.harness.collect(ctx)
    ent_ids = {e.entity_id for e in out.entities}
    assert "svc:t3-schedule/sched-daily-radar" in ent_ids
    tokens = {(f.context, f.kind, f.token) for f in out.fingerprints}
    assert ("harness:t3", "model_id", "claude-opus-5-5") in tokens
    # Turn items on the deduped thread (thread:project:proj-radar-1:0003) are skipped in harness:t3
    assert ("harness:t3", "tool_name", "Bash") not in tokens
    dump = repr(out)
    assert "SECRET_PROMPT_DO_NOT_RECORD" not in dump
    assert "SECRET_WEBHOOK_TOKEN_DO_NOT_RECORD" not in dump


def test_inventory_collect_persists_t3_scheduled_task_as_private_service(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    """inventory.collect(ctx) persists enabled T3 scheduled_tasks as service/private."""
    t3_db = fixture_home / ".t3" / "userdata" / "statev2.sqlite"
    conn = sqlite3.connect(str(t3_db))
    try:
        conn.execute(
            "INSERT INTO scheduled_tasks("
            "task_id, title, prompt, enabled, schedule_json, project_id, "
            "workspace_strategy_json, model_selection_json, runtime_mode, interaction_mode, "
            "created_by, creation_source, created_at, updated_at, last_run_status, "
            "run_count, webhook_secret"
            ") VALUES (?, ?, ?, 1, '{}', 'proj-radar-1', '{}', '{}', 'auto', 'default', "
            "'user', 'ui', '2026-10-20T00:00:00Z', '2026-10-20T00:00:00Z', 'ok', 1, ?)",
            (
                "sched-private-check",
                "Private Internal Sync",
                "SECRET_PROMPT_DO_NOT_RECORD",
                "SECRET_WEBHOOK_DO_NOT_RECORD",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    inventory.collect(ctx)

    row = ctx.db.execute(
        "SELECT kind, visibility, name FROM entities WHERE entity_id = ?",
        ("svc:t3-schedule/sched-private-check",),
    ).fetchone()
    assert row is not None
    assert row["kind"] == "service"
    assert row["visibility"] == "private"
    assert row["name"] == "Private Internal Sync"


def test_transcript_pain_labels_respect_project_visibility(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    import json

    pub_dir = fixture_home / "Projects" / "public-proj"
    priv_dir = fixture_home / "Projects" / "private-proj"
    unmapped_dir = fixture_home / "Projects" / "unmapped-proj"
    for d in (pub_dir, priv_dir, unmapped_dir):
        d.mkdir(parents=True, exist_ok=True)

    claude_proj = fixture_home / ".claude" / "projects" / "vis-test"
    claude_proj.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "user",
            "cwd": str(pub_dir / "src"),
            "message": {"role": "user", "content": "error in public pipeline"},
        },
        {
            "type": "user",
            "cwd": str(priv_dir / "src"),
            "message": {"role": "user", "content": "broken private-secret-token-xyz"},
        },
        {
            "type": "user",
            "cwd": str(unmapped_dir),
            "message": {"role": "user", "content": "bug in unmapped-secret-abc"},
        },
    ]
    (claude_proj / "vis.jsonl").write_text(
        "\n".join(json.dumps(ln) for ln in lines) + "\n",
        encoding="utf-8",
    )

    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    ctx.db.execute(
        "INSERT INTO projects("
        "project_key, display_path, main_worktree, active, root_source, visibility"
        ") VALUES (?, ?, ?, 1, 'active_projects', ?)",
        ("https://github.com/example-org/public-proj", str(pub_dir), str(pub_dir), "public"),
    )
    ctx.db.execute(
        "INSERT INTO projects("
        "project_key, display_path, main_worktree, active, root_source, visibility"
        ") VALUES (?, ?, ?, 1, 'active_projects', ?)",
        ("https://github.com/example-org/private-proj", str(priv_dir), str(priv_dir), "private"),
    )
    ctx.db.commit()

    out = inventory.harness.collect(ctx)
    pain_fps = [f for f in out.fingerprints if f.token.startswith("pain:")]
    assert len(pain_fps) == 1
    assert pain_fps[0].context == "project:https://github.com/example-org/public-proj"
    assert "error in public pipeline" in pain_fps[0].token
    assert not any("private-secret-token-xyz" in f.token for f in pain_fps)
    assert not any("unmapped-secret-abc" in f.token for f in pain_fps)


def test_private_project_mcp_and_skills_not_exported_public_and_symlink_cwd_fails_closed(
    fixture_home: Path,
    replay_http: Callable[..., http.ReplayHttp],
    replay_gh: Callable[..., procs.ReplayProcs],
    replay_procs: Callable[..., procs.ReplayProcs],
) -> None:
    """Private repo .mcp.json/.claude/skills stay non-public and symlinked cwd fails closed."""
    import json

    pub_dir = fixture_home / "Projects" / "very-long-public-repo-name"
    priv_dir = fixture_home / "Projects" / "priv"
    pub_dir.mkdir(parents=True, exist_ok=True)
    priv_dir.mkdir(parents=True, exist_ok=True)

    # Private repo has .mcp.json and .claude/skills/secret-skill/SKILL.md
    (priv_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"secret-internal-mcp": {"command": "node"}}}),
        encoding="utf-8",
    )
    skill_dir = priv_dir / ".claude" / "skills" / "secret-internal-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: secret-internal-skill\n---\n", encoding="utf-8")

    # Symlink private repo inside public repo
    linked_priv = pub_dir / "linked-priv"
    linked_priv.symlink_to(priv_dir)

    claude_proj = fixture_home / ".claude" / "projects" / "overlap-test"
    claude_proj.mkdir(parents=True, exist_ok=True)
    (claude_proj / "overlap.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "cwd": str(linked_priv / "src"),
                "message": {"role": "user", "content": "error in symlinked private repo"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ctx = _make_ctx(replay_http, replay_gh, replay_procs)
    projects = [
        inventory.projects.ProjectRecord(
            project_key="https://github.com/example-org/public-repo",
            display_path=str(pub_dir),
            main_worktree=str(pub_dir),
            active=1,
            root_source="active_projects",
            visibility="public",
            last_commit_at=None,
            renovate_json=0,
            excluded=0,
        ),
        inventory.projects.ProjectRecord(
            project_key="https://github.com/example-org/priv",
            display_path=str(priv_dir),
            main_worktree=str(priv_dir),
            active=1,
            root_source="active_projects",
            visibility="private",
            last_commit_at=None,
            renovate_json=0,
            excluded=0,
        ),
    ]
    out = inventory.harness.collect(ctx, projects=projects)

    # Private MCP & skill must NOT have visibility="public"
    priv_mcps = [e for e in out.entities if e.entity_id == "mcp:secret-internal-mcp"]
    assert priv_mcps and all(e.visibility == "private" for e in priv_mcps)
    priv_skills = [e for e in out.entities if e.entity_id == "skill:secret-internal-skill"]
    assert priv_skills and all(e.visibility == "private" for e in priv_skills)

    # Symlinked cwd into private repo must NOT emit pain labels
    pain_fps = [f for f in out.fingerprints if f.token.startswith("pain:")]
    assert not any("symlinked private repo" in f.token for f in pain_fps)
