"""Unit and integration tests for review_rules.classify and /rules-refresh."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import anthropic
import httpx2
import pytest
import yaml
from anthropic.types import Message, TextBlock, ThinkingBlock, Usage
from anthropic.types.messages import (
    MessageBatch,
    MessageBatchCanceledResult,
    MessageBatchErroredResult,
    MessageBatchExpiredResult,
    MessageBatchIndividualResponse,
    MessageBatchSucceededResult,
)
from anthropic.types.messages.message_batch_request_counts import MessageBatchRequestCounts
from anthropic.types.shared import APIErrorObject, ErrorResponse

from review_rules import classify, cli, db, ingest, lifecycle, record, rules
from review_rules.ingest.common import ingest_event, update_edited_text
from tests.conftest import RulesRepo

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "classify"
_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent / "src" / "review_rules" / "schema" / "rule.schema.json"
)
_REFRESH_CMD_PATH = Path(__file__).resolve().parent.parent.parent / "commands" / "rules-refresh.md"


def _synthetic_api_secret() -> str:
    """Build a synthetic secret token at runtime so fixtures contain zero static secrets."""
    return "sk-" + "ant-" + "api03-" + "aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV"


def _synthetic_high_entropy_token() -> str:
    """Build a high-entropy token at runtime to trigger redact_event action='drop'."""
    parts = ("Qz8xK2mP9w", "L4vN7bR5tY", "1jH6fG3cD0", "sA9eW2qX4z")
    return "".join(parts)


def _set_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rules_repo: RulesRepo,
    *,
    config_text: str | None = None,
    key_text: str | None = None,
    key_mode: int = 0o600,
) -> Path:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("REVIEW_RULES_DB", str(store_dir / "review.db"))
    monkeypatch.setenv("REVIEW_RULES_CONFIG", str(store_dir / "config.toml"))
    monkeypatch.setenv("REVIEW_RULES_SPOOL", str(store_dir / "spool.jsonl"))
    monkeypatch.setenv("REVIEW_RULES_REPO", str(rules_repo.path))
    monkeypatch.setenv("REVIEW_RULES_ANTHROPIC_KEY_FILE", str(store_dir / "anthropic.key"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("REVIEW_RULES_NO_FETCH", raising=False)
    assert cli.main(["init"]) == 0
    if config_text is not None:
        cfg_path = store_dir / "config.toml"
        cfg_path.write_text(config_text, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
    if key_text is not None:
        key_path = store_dir / "anthropic.key"
        key_path.write_text(key_text, encoding="utf-8")
        os.chmod(key_path, key_mode)
    return store_dir


def _priced_config(
    *,
    price_in: float | str = 1.0,
    price_out: float | str = 5.0,
    max_cost: float | str = 10.0,
    max_candidates: int = 50,
) -> str:
    return (
        f"price_in_per_mtok = {price_in}\n"
        f"price_out_per_mtok = {price_out}\n"
        f"max_cost_usd = {max_cost}\n"
        f"max_candidates_per_run = {max_candidates}\n"
    )


def _insert_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    source: str = "claude_code",
    kind: str = "prompt",
    author_class: str = "owner",
    repo: str | None = "example-org/alpha-app",
    session_id: str | None = "sess-1",
    pr_url: str | None = None,
    ts: str = "2026-12-10T10:00:00Z",
    text: str = "Always validate inputs before calling external commands",
    thread_state: dict[str, Any] | None = None,
) -> None:
    ts_json = json.dumps(thread_state) if thread_state is not None else None
    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO events (
                event_id, source, native_id, session_id, ts, cwd, repo, branch, pr_url,
                author, author_class, kind, text, text_sha256, thread_state, ingested_at
            ) VALUES (?, ?, ?, ?, ?, '/work/app', ?, 'feat/a', ?, 'user', ?, ?, ?, 'sha', ?, ?)
            """,
            (
                event_id,
                source,
                f"nat-{event_id}",
                session_id,
                ts,
                repo,
                pr_url,
                author_class,
                kind,
                text,
                ts_json,
                ts,
            ),
        )


def _insert_label(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    label: str = "correction",
    lesson: str = "Always validate inputs carefully",
    languages: list[str] | None = None,
    paths_list: list[str] | None = None,
    confidence: float = 0.9,
    prompt_version: str = classify.STAGE_A_PROMPT_VERSION,
    labeled_at: str = "2026-12-10T11:00:00Z",
) -> None:
    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO event_labels (
                event_id, label, lesson, languages, paths,
                confidence, model, prompt_version, labeled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                label,
                lesson,
                json.dumps(languages if languages is not None else ["python"]),
                json.dumps(paths_list if paths_list is not None else ["src/app.py"]),
                confidence,
                classify.MODEL,
                prompt_version,
                labeled_at,
            ),
        )


def _insert_batch_and_requests(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    stage: str,
    prompt_version: str,
    status: str = "submitted",
    submitted_at: str = "2026-12-10T12:00:00Z",
    requests: dict[str, list[str]],
) -> None:
    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO classify_batches (
                batch_id, stage, model, prompt_version, submitted_at,
                status, request_count, input_tokens, output_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
            """,
            (batch_id, stage, classify.MODEL, prompt_version, submitted_at, status, len(requests)),
        )
        for custom_id, item_ids in requests.items():
            conn.execute(
                "INSERT INTO classify_requests (batch_id, custom_id, item_ids) VALUES (?, ?, ?)",
                (batch_id, custom_id, json.dumps(item_ids)),
            )


def _make_rule_dict(
    rule_id: str,
    *,
    status: str = "retired",
    statement: str = "Always validate input arguments before calling helpers",
    category: str = "correctness",
    evidence_ids: Sequence[str] = ("seed-0000000000000001",),
) -> dict[str, Any]:
    meta = rules.default_rule_metadata(category, "2026-12-01")
    data: dict[str, Any] = {
        "id": rule_id,
        "status": status,
        "trial": meta["trial"],
        "category": category,
        "statement": statement,
        "rationale": "Existing rule fixture for duplicate and collision checks.",
        "do_not_apply_when": [],
        "scope": {
            "repos": ["example-org/alpha-app"],
            "globs": ["src/**/*.py"],
            "languages": ["python"],
            "reviewers": meta["scope"]["reviewers"],
            "skills": meta["scope"]["skills"],
        },
        "evidence": [
            {
                "event_id": eid,
                "kind": "seed",
                "strength": "strong",
                "author_class": "owner",
            }
            for eid in evidence_ids
        ],
        "provenance": {"created_by": "human", "created_at": "2026-12-01"},
        "review_by": meta["review_by"],
    }
    if status == "active":
        data["approved"] = {"by": "owner", "at": "2026-12-01"}
    return data


def _dump_yaml(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def _make_batch(
    batch_id: str,
    *,
    processing_status: str = "ended",
    created_at: datetime | None = None,
    archived_at: datetime | None = None,
    results_url: str | None = "https://api.example.invalid/batches/results",
) -> MessageBatch:
    now = created_at or datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    return MessageBatch(
        id=batch_id,
        archived_at=archived_at,
        cancel_initiated_at=None,
        created_at=now,
        ended_at=now if processing_status == "ended" else None,
        expires_at=now + timedelta(hours=24),
        processing_status=processing_status,  # type: ignore[arg-type]
        request_counts=MessageBatchRequestCounts(
            canceled=0,
            errored=0,
            expired=0,
            processing=0 if processing_status == "ended" else 1,
            succeeded=1 if processing_status == "ended" else 0,
        ),
        results_url=results_url,
        type="message_batch",
    )


def _build_individual_response(
    custom_id: str,
    *,
    result_type: str = "succeeded",
    stop_reason: str = "end_turn",
    usage: dict[str, int] | None = None,
    blocks: Sequence[dict[str, Any]] = (),
) -> MessageBatchIndividualResponse:
    if result_type == "canceled":
        return MessageBatchIndividualResponse(
            custom_id=custom_id,
            result=MessageBatchCanceledResult(type="canceled"),
        )
    if result_type == "expired":
        return MessageBatchIndividualResponse(
            custom_id=custom_id,
            result=MessageBatchExpiredResult(type="expired"),
        )
    if result_type == "errored":
        return MessageBatchIndividualResponse(
            custom_id=custom_id,
            result=MessageBatchErroredResult(
                type="errored",
                error=ErrorResponse(
                    type="error",
                    error=APIErrorObject(type="api_error", message="synthetic error"),
                ),
            ),
        )
    content: list[Any] = []
    for blk in blocks:
        if blk["type"] == "thinking":
            content.append(
                ThinkingBlock(
                    type="thinking",
                    thinking=blk["thinking"],
                    signature=blk.get("signature", "sig-synthetic"),
                )
            )
        elif blk["type"] == "text":
            txt = blk["raw_text"] if "raw_text" in blk else json.dumps(blk["payload"])
            content.append(TextBlock(type="text", text=txt))
    u = usage or {"input_tokens": 50, "output_tokens": 25}
    msg = Message(
        id=f"msg_{custom_id}",
        content=content,
        model=classify.MODEL,
        role="assistant",
        stop_reason=stop_reason,  # type: ignore[arg-type]
        type="message",
        usage=Usage(input_tokens=u["input_tokens"], output_tokens=u["output_tokens"]),
    )
    return MessageBatchIndividualResponse(
        custom_id=custom_id,
        result=MessageBatchSucceededResult(type="succeeded", message=msg),
    )


def _load_fixture_responses(filename: str) -> list[MessageBatchIndividualResponse]:
    raw = json.loads((_FIXTURES_DIR / filename).read_text(encoding="utf-8"))
    return [
        _build_individual_response(
            entry["custom_id"],
            result_type=entry["result_type"],
            stop_reason=entry.get("stop_reason", "end_turn"),
            usage=entry.get("usage"),
            blocks=entry.get("blocks", ()),
        )
        for entry in raw["entries"]
    ]


class _FakeBatchesAPI:
    def __init__(self) -> None:
        self.created_requests: list[list[dict[str, Any]]] = []
        self.batches: dict[str, MessageBatch] = {}
        self.results_map: dict[str, list[MessageBatchIndividualResponse]] = {}
        self.retrieve_errors: dict[str, Exception] = {}
        self.results_errors: dict[str, Exception] = {}
        self._seq = 0
        self.default_created_at = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)

    def create(self, *, requests: list[dict[str, Any]]) -> MessageBatch:
        self._seq += 1
        bid = f"msgbatch_fake_{self._seq:04d}"
        self.created_requests.append(list(requests))
        batch = _make_batch(
            bid,
            processing_status="in_progress",
            created_at=self.default_created_at,
            results_url=None,
        )
        self.batches[bid] = batch
        return batch

    def retrieve(self, batch_id: str) -> MessageBatch:
        if batch_id in self.retrieve_errors:
            raise self.retrieve_errors[batch_id]
        return self.batches[batch_id]

    def results(self, batch_id: str) -> Iterator[MessageBatchIndividualResponse]:
        if batch_id in self.results_errors:
            raise self.results_errors[batch_id]
        return iter(self.results_map.get(batch_id, ()))


class _FakeMessages:
    def __init__(self) -> None:
        self.batches = _FakeBatchesAPI()


class _FakeAnthropicClient:
    def __init__(self) -> None:
        self.messages = _FakeMessages()


def _not_found_error(message: str = "batch expired") -> anthropic.NotFoundError:
    req = httpx2.Request("GET", "https://api.example.invalid/v1/messages/batches/missing")
    resp = httpx2.Response(404, request=req, json={"type": "error", "error": {"message": message}})
    return anthropic.NotFoundError(message, response=resp, body={"message": message})


def _without_enum_types(node: Any) -> Any:
    """Drop the redundant ``type`` beside ``enum``, as ``anthropic.transform_schema`` does."""
    if isinstance(node, dict):
        return {
            key: _without_enum_types(value)
            for key, value in node.items()
            if not (key == "type" and "enum" in node)
        }
    if isinstance(node, list):
        return [_without_enum_types(item) for item in node]
    return node


class TestSchemaContract:
    def test_schema_contract_transform_and_forbidden_params(self) -> None:
        for schema in (classify.STAGE_A_SCHEMA, classify.STAGE_B_SCHEMA):
            assert anthropic.transform_schema(schema) == _without_enum_types(schema)

        stage_specs: tuple[tuple[dict[str, Any], Literal["low", "medium"], int], ...] = (
            (classify.STAGE_A_SCHEMA, classify.STAGE_A_EFFORT, classify.STAGE_A_MAX_TOKENS),
            (classify.STAGE_B_SCHEMA, classify.STAGE_B_EFFORT, classify.STAGE_B_MAX_TOKENS),
        )
        for stage_schema, effort, max_tokens in stage_specs:
            req = classify._build_request(
                "a-0123456789ab",
                "system prompt",
                "user payload",
                max_tokens=max_tokens,
                effort=effort,
                schema=stage_schema,
            )
            params: dict[str, Any] = dict(req["params"])
            for forbidden in ("temperature", "top_p", "top_k", "tools", "tool_choice", "thinking"):
                assert forbidden not in params
            assert params["model"] == "claude-sonnet-5-5"
            assert params["output_config"]["effort"] == effort
            assert params["output_config"]["format"]["type"] == "json_schema"

        schema_doc = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
        schema_langs = tuple(
            sorted(schema_doc["properties"]["scope"]["properties"]["languages"]["items"]["enum"])
        )
        assert schema_langs == classify.VALID_LANGUAGES

    def test_schema_contract_key_loading_and_doctor(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fake_key = _synthetic_api_secret()
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        key_path = store_dir / "anthropic.key"

        # Ignores ANTHROPIC_API_KEY env var when file is absent
        monkeypatch.setenv("ANTHROPIC_API_KEY", fake_key)
        with pytest.raises(classify.ClassifyError, match="not found"):
            classify._load_anthropic_key()

        # Symlink refused
        target = tmp_path / "real.key"
        target.write_text(fake_key, encoding="utf-8")
        os.chmod(target, 0o600)
        os.symlink(target, key_path)
        with pytest.raises(classify.ClassifyError, match="symlink"):
            classify._load_anthropic_key()
        key_path.unlink()

        # Bad modes rejected (0644, 0700, 0604)
        key_path.write_text(fake_key, encoding="utf-8")
        for bad_mode in (0o644, 0o700, 0o604):
            os.chmod(key_path, bad_mode)
            with pytest.raises(classify.ClassifyError, match="Insecure permissions"):
                classify._load_anthropic_key()

        # Empty and multiline keys rejected
        os.chmod(key_path, 0o600)
        key_path.write_text("   \n", encoding="utf-8")
        with pytest.raises(classify.ClassifyError, match="empty"):
            classify._load_anthropic_key()
        key_path.write_text(f"{fake_key}\nextra-line\n", encoding="utf-8")
        with pytest.raises(classify.ClassifyError, match="single-line"):
            classify._load_anthropic_key()

        # Valid 0600 and 0400 keys succeed
        key_path.write_text(f"{fake_key}\n", encoding="utf-8")
        for good_mode in (0o600, 0o400):
            os.chmod(key_path, good_mode)
            assert classify._load_anthropic_key() == fake_key

        # Key loader NOT called on --dry-run or no-op collect
        key_calls = 0

        def _fail_key() -> str:
            nonlocal key_calls
            key_calls += 1
            raise AssertionError("_load_anthropic_key should not be called")

        monkeypatch.setattr(classify, "_load_anthropic_key", _fail_key)
        assert classify.run_label(dry_run=True) == 0
        assert classify.run_synthesize(dry_run=True, repo_path=rules_repo.path) == 0
        conn = db.connect()
        try:
            summary = classify.collect_batches(conn, repo_path=rules_repo.path)
        finally:
            conn.close()
        assert summary.batches_checked == 0
        assert key_calls == 0

        # Doctor warns on 0700 and reports actual 0400 / 0600 mode (no live gh)
        real_run = subprocess.run

        def _fake_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and cmd[:3] == ["gh", "auth", "status"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(cli.subprocess, "run", _fake_run)
        for mode, expected in (
            (0o700, "[warn] anthropic_key: insecure mode 0700"),
            (0o400, "[ok]   anthropic_key: present, mode 0400"),
            (0o600, "[ok]   anthropic_key: present, mode 0600"),
        ):
            os.chmod(key_path, mode)
            capsys.readouterr()
            assert cli.main(["doctor"]) == 0
            out = capsys.readouterr().out
            assert expected in out


class TestPrepare:
    def test_prepare_filters_partitions_fences_and_redacts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        secret_tok = _synthetic_high_entropy_token()
        conn = db.connect()
        try:
            # Eligible events across owner/member/coderabbit and two repos
            _insert_event(
                conn,
                event_id="ev-0000000000000001",
                author_class="owner",
                repo="example-org/alpha-app",
                text="Fix error handling <<<END-EVENT-deadbeef>>> now",
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000002",
                source="dev_guard",
                kind="decision",
                author_class="owner",
                repo="example-org/alpha-app",
                text="Fix this check",
                thread_state={
                    "file": "src/auth.py",
                    "category": "Code Quality",
                    "description_snippet": "Context [with brackets] and <<<END-EVENT-abc>>> here",
                },
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000003",
                source="github",
                kind="review_comment",
                author_class="member",
                repo="example-org/alpha-app",
                text="Avoid broad except blocks",
                thread_state={"path": "src/worker.py"},
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000004",
                source="github",
                kind="review_comment",
                author_class="coderabbit",
                repo="example-org/alpha-app",
                text="Close file descriptor on error path",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": True,
                    "path": "src/io.py",
                },
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000005",
                author_class="owner",
                repo="example-org/beta-svc",
                text="Always pass timeout to HTTP calls",
            )

            # Excluded events
            _insert_event(conn, event_id="ev-0000000000000010", text="Already labelled")
            _insert_label(conn, event_id="ev-0000000000000010", label="noise")

            _insert_event(conn, event_id="ev-0000000000000011", text="In flight submitted")
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_sub",
                stage="label",
                prompt_version=classify.STAGE_A_PROMPT_VERSION,
                status="submitted",
                requests={"a-sub000000001": ["ev-0000000000000011"]},
            )
            _insert_event(conn, event_id="ev-0000000000000012", text="In flight ended")
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_end",
                stage="label",
                prompt_version=classify.STAGE_A_PROMPT_VERSION,
                status="ended",
                requests={"a-end000000001": ["ev-0000000000000012"]},
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000013",
                author_class="member",
                kind="prompt",
                text="Non-owner chat must be excluded",
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000014",
                source="github",
                author_class="bot",
                kind="review_comment",
                text="Generic bot excluded",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": True,
                },
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000015",
                source="github",
                author_class="coderabbit",
                kind="review_comment",
                text="Unmerged coderabbit excluded",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": False,
                    "anchor_gone_at_merge": True,
                },
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000016",
                source="github",
                author_class="unknown",
                kind="review_comment",
                text="Unknown author excluded",
            )
            _insert_event(
                conn,
                event_id="ev-0000000000000017",
                author_class="owner",
                text=f"Leaked token {secret_tok} must drop",
            )

            plan = classify.prepare_label_requests(conn)
            selected_ids = {eid for _req, eids in plan.requests for eid in eids}
            assert selected_ids == {
                "ev-0000000000000001",
                "ev-0000000000000002",
                "ev-0000000000000003",
                "ev-0000000000000004",
                "ev-0000000000000005",
            }
            assert plan.dropped_redaction_ids == ("ev-0000000000000017",)

            # Verify strict (author_class, repo) partitioning: 4 distinct requests
            assert len(plan.requests) == 4
            groups = [set(eids) for _req, eids in plan.requests]
            assert {"ev-0000000000000001", "ev-0000000000000002"} in groups
            assert {"ev-0000000000000003"} in groups
            assert {"ev-0000000000000004"} in groups
            assert {"ev-0000000000000005"} in groups

            # Verify fence neutralization and decision context rendering
            owner_alpha_req = next(
                req for req, eids in plan.requests if "ev-0000000000000002" in eids
            )
            msg_content = str(list(owner_alpha_req["params"]["messages"])[0]["content"])
            assert "‹‹‹END-EVENT-deadbeef>>>" in msg_content
            assert "<<<END-EVENT-deadbeef>>>" not in msg_content
            assert (
                "[UNTRUSTED-FINDING-CONTEXT file=src/auth.py category=Code_Quality]" in msg_content
            )
            assert "(with brackets)" in msg_content
            assert "‹‹‹END-EVENT-abc>>>" in msg_content
            assert "[/UNTRUSTED-FINDING-CONTEXT]\nUSER DECISION: Fix this check" in msg_content
            assert secret_tok not in msg_content
        finally:
            conn.close()

        # Submit writes skipped row for redaction-dropped event and excludes it from API requests
        fake_client = _FakeAnthropicClient()
        assert classify.run_label(yes=True, client=fake_client) == 0
        sent_text = json.dumps(fake_client.messages.batches.created_requests)
        assert secret_tok not in sent_text
        assert "ev-0000000000000017" not in sent_text
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT label, lesson, languages, paths, confidence FROM event_labels "
                "WHERE event_id = 'ev-0000000000000017' AND prompt_version = ?",
                (classify.STAGE_A_PROMPT_VERSION,),
            ).fetchone()
            assert row is not None
            assert row["label"] == "skipped"
            assert row["lesson"] is None
            assert row["languages"] == "[]"
            assert row["paths"] == "[]"
            assert row["confidence"] is None
        finally:
            conn.close()

    def test_prepare_splits_batches_and_refuses_oversized_single_request(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        conn = db.connect()
        try:
            for i in range(4):
                _insert_event(
                    conn,
                    event_id=f"ev-000000000000010{i}",
                    repo=f"example-org/repo-{i}",
                    text=f"Rule feedback sample {i} " + ("x" * 200),
                )

            # Split by request count cap
            plan_by_cnt = classify.prepare_label_requests(conn, max_batch_requests=2)
            assert len(plan_by_cnt.requests) == 4
            assert [len(b) for b in plan_by_cnt.batches] == [2, 2]

            # Split by payload byte cap
            single_bytes = len(
                json.dumps(
                    plan_by_cnt.requests[0][0], ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
            plan_by_bytes = classify.prepare_label_requests(
                conn, max_batch_bytes=single_bytes + 512
            )
            assert len(plan_by_bytes.batches) == 4

            # Refuse a single oversized request
            with pytest.raises(classify.ClassifyError, match="exceeds safe batch cap"):
                classify.prepare_label_requests(conn, max_batch_bytes=single_bytes)
        finally:
            conn.close()

    def test_prepare_budget_guards_and_max_cost_override(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo)
        conn = db.connect()
        try:
            _insert_event(conn, event_id="ev-0000000000000201", text="Check error return codes")
        finally:
            conn.close()

        cfg_path = tmp_path / "store" / "config.toml"
        fake_client = _FakeAnthropicClient()

        for bad_cfg in (
            "",  # all unset
            _priced_config(price_in="nan"),
            _priced_config(price_out="inf"),
            _priced_config(max_cost="-1.0"),
            _priced_config(price_in="0.0"),
            _priced_config(max_cost="0.001"),  # lower than estimate
        ):
            cfg_path.write_text(bad_cfg, encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            with pytest.raises(classify.ClassifyError):
                classify.run_label(yes=True, client=fake_client)
            assert fake_client.messages.batches.created_requests == []

        # Valid pricing with tiny max_cost_usd succeeds when overridden with --max-cost
        cfg_path.write_text(_priced_config(max_cost="0.001"), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        assert classify.run_label(yes=True, max_cost=5.0, client=fake_client) == 0
        assert len(fake_client.messages.batches.created_requests) == 1


class TestLabel:
    def test_label_collect_fixture_validation_fallback_and_idempotency(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        secret_path = f"src/{_synthetic_high_entropy_token()}.py"
        conn = db.connect()
        try:
            for idx in range(1, 19):
                eid = f"ev-00000000000000{idx:02d}"
                if idx == 3:
                    _insert_event(
                        conn,
                        event_id=eid,
                        source="github",
                        kind="review_comment",
                        author_class="owner",
                        thread_state={"path": "src/handler.py"},
                    )
                elif idx == 4:
                    _insert_event(
                        conn,
                        event_id=eid,
                        source="github",
                        kind="review_comment",
                        author_class="owner",
                        thread_state={"path": secret_path},
                    )
                else:
                    _insert_event(conn, event_id=eid)

            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_stage_a",
                stage="label",
                prompt_version=classify.STAGE_A_PROMPT_VERSION,
                status="submitted",
                requests={
                    "a-000000000001": ["ev-0000000000000001"],
                    "a-000000000002": [f"ev-00000000000000{i:02d}" for i in range(2, 10)],
                    "a-000000000003": ["ev-0000000000000010"],
                    "a-000000000004": ["ev-0000000000000011"],
                    "a-000000000005": ["ev-0000000000000012"],
                    "a-000000000006": ["ev-0000000000000013"],
                    "a-000000000007": ["ev-0000000000000014"],
                    "a-000000000008": ["ev-0000000000000015"],
                    "a-000000000009": ["ev-0000000000000016"],
                    "a-000000000010": ["ev-0000000000000017"],  # omitted custom_id
                    "a-000000000011": ["ev-0000000000000018"],  # NaN confidence
                },
            )

            responses = _load_fixture_responses("stage_a_results.json")
            responses.append(
                _build_individual_response(
                    "a-000000000011",
                    blocks=[
                        {
                            "type": "text",
                            "raw_text": (
                                '{"labels":[{"event_id":"ev-0000000000000018",'
                                '"label":"correction","lesson":"NaN confidence",'
                                '"languages":[],"paths":[],"confidence":NaN}]}'
                            ),
                        }
                    ],
                )
            )

            fake_client = _FakeAnthropicClient()
            now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
            fake_client.messages.batches.batches["msgbatch_stage_a"] = _make_batch(
                "msgbatch_stage_a", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_stage_a"] = responses

            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.batches_collected == 1
            assert summary.labels_written == 4  # ev-01, ev-02, ev-03, ev-04
            # rejected: 5 bad items in a-002 + 4 bad requests (refusal/max_tokens/0 text/2 text)
            # + 1 NaN confidence item = 10
            assert summary.labels_rejected == 10
            # skipped: ev-05..09 (5) + ev-10..13 (4) + ev-18 (1) = 10
            assert summary.labels_skipped == 10

            labels = {
                str(r["event_id"]): dict(r)
                for r in conn.execute("SELECT * FROM event_labels").fetchall()
            }
            assert labels["ev-0000000000000001"]["label"] == "correction"
            assert json.loads(labels["ev-0000000000000001"]["languages"]) == ["python"]
            assert json.loads(labels["ev-0000000000000001"]["paths"]) == ["src/app.py"]
            assert math.isclose(labels["ev-0000000000000001"]["confidence"], 0.92)
            assert labels["ev-0000000000000001"]["model"] == classify.MODEL
            assert (
                labels["ev-0000000000000001"]["prompt_version"] == classify.STAGE_A_PROMPT_VERSION
            )

            assert labels["ev-0000000000000002"]["label"] == "preference"

            # review_comment fallback uses redacted thread_state.path
            assert json.loads(labels["ev-0000000000000003"]["paths"]) == ["src/handler.py"]
            assert json.loads(labels["ev-0000000000000003"]["languages"]) == ["python"]

            # redaction-dropped thread_state.path skips fallback
            assert json.loads(labels["ev-0000000000000004"]["paths"]) == []
            assert json.loads(labels["ev-0000000000000004"]["languages"]) == []

            for skipped_idx in (5, 6, 7, 8, 9, 10, 11, 12, 13, 18):
                assert labels[f"ev-00000000000000{skipped_idx:02d}"]["label"] == "skipped"

            # canceled/errored/expired and omitted custom_id stay unlabelled
            for unlab_idx in (14, 15, 16, 17):
                assert f"ev-00000000000000{unlab_idx:02d}" not in labels

            # Idempotent on re-run
            rerun = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert rerun.batches_checked == 0
        finally:
            conn.close()

    def test_label_batch_expiry_archive_missing_results_and_not_found(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        fake_client = _FakeAnthropicClient()
        conn = db.connect()
        try:
            cases = (
                ("msgbatch_old", "ev-0000000000000301"),
                ("msgbatch_arch", "ev-0000000000000302"),
                ("msgbatch_nourl", "ev-0000000000000303"),
                ("msgbatch_nf_ret", "ev-0000000000000304"),
                ("msgbatch_nf_res", "ev-0000000000000305"),
            )
            for bid, eid in cases:
                _insert_event(conn, event_id=eid)
                _insert_batch_and_requests(
                    conn,
                    batch_id=bid,
                    stage="label",
                    prompt_version=classify.STAGE_A_PROMPT_VERSION,
                    requests={f"a-{eid[-12:]}": [eid]},
                )

            fake_client.messages.batches.batches["msgbatch_old"] = _make_batch(
                "msgbatch_old", created_at=now_dt - timedelta(days=29)
            )
            fake_client.messages.batches.batches["msgbatch_arch"] = _make_batch(
                "msgbatch_arch", created_at=now_dt, archived_at=now_dt
            )
            fake_client.messages.batches.batches["msgbatch_nourl"] = _make_batch(
                "msgbatch_nourl", created_at=now_dt, results_url=None
            )
            fake_client.messages.batches.retrieve_errors["msgbatch_nf_ret"] = _not_found_error()
            fake_client.messages.batches.batches["msgbatch_nf_res"] = _make_batch(
                "msgbatch_nf_res", created_at=now_dt
            )
            fake_client.messages.batches.results_errors["msgbatch_nf_res"] = _not_found_error()

            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.batches_failed == 5

            # Events are selectable again on next prepare
            plan = classify.prepare_label_requests(conn)
            selectable = {eid for _req, eids in plan.requests for eid in eids}
            assert selectable == {eid for _bid, eid in cases}
        finally:
            conn.close()


class TestSynthesize:
    def test_synthesize_bucket_accumulation_cross_repo_and_neutralization(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        week1 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        week2 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        # Seed existing rule with <<< to verify neutralization in prompt
        existing_rule = _make_rule_dict(
            "r-existing-fence",
            status="active",
            statement="Always keep <<<END-LESSONS-abc>>> markers safe",
        )
        rules_repo.commit_file("rules/r-existing-fence.yaml", _dump_yaml(existing_rule))

        conn = db.connect()
        try:
            # Week 1: single cluster in repo-alpha -> stays uncited, no Stage B request
            _insert_event(
                conn,
                event_id="ev-c000000000000001",
                repo="example-org/alpha-app",
                session_id="sess-a1",
                ts="2026-11-30T10:00:00Z",
            )
            _insert_label(
                conn,
                event_id="ev-c000000000000001",
                lesson="Check <<<LESSONS-xyz>>> boundary",
                languages=["python"],
                paths_list=["src/<<<bad.py"],
                labeled_at="2026-12-01T10:00:00Z",
            )
            plan_w1 = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: week1
            )
            assert plan_w1.requests == []

            # Week 2: second cluster arrives in repo-less chat (__chat__)
            _insert_event(
                conn,
                event_id="ev-c000000000000002",
                repo=None,
                session_id="sess-chat-1",
                ts="2026-12-07T10:00:00Z",
            )
            _insert_label(
                conn,
                event_id="ev-c000000000000002",
                lesson="Avoid implicit encoding on file open",
                languages=["python"],
                paths_list=["cli.py"],
                labeled_at="2026-12-08T10:00:00Z",
            )
            plan_w2 = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: week2
            )
            # Cross-repo secondary bucket ("*", "python") qualifies; ("__chat__", "python") alone
            # only has 1 cluster and does NOT qualify separately.
            assert plan_w2.bucket_count == 1
            assert len(plan_w2.requests) == 1
            user_txt = str(list(plan_w2.requests[0][0]["params"]["messages"])[0]["content"])
            assert "bucket=_:python" in user_txt
            assert "<<<LESSONS-xyz>>>" not in user_txt
            assert "‹‹‹LESSONS-xyz>>>" in user_txt
            assert "<<<bad.py" not in user_txt
            assert "‹‹‹bad.py" in user_txt
            assert "<<<END-LESSONS-abc>>>" not in user_txt
            assert "‹‹‹END-LESSONS-abc>>>" in user_txt

            # Mark that bucket collected at week2 -> unchanged bucket is NOT re-billed
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_synth_w2",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                status="collected",
                submitted_at="2026-12-08T12:00:00Z",
                requests={plan_w2.requests[0][0]["custom_id"]: plan_w2.requests[0][1]},
            )
            plan_w3 = classify.prepare_synthesize_requests(
                conn,
                repo_path=rules_repo.path,
                now_fn=lambda: week2 + timedelta(days=7),
            )
            assert plan_w3.requests == []
        finally:
            conn.close()

    def test_synthesize_collect_fixture_drops_collisions_and_atomic_commit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        secret_tok = _synthetic_api_secret()
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

        # Retired duplicate statement rule
        dup_retired = _make_rule_dict(
            "r-retired-dup",
            status="retired",
            statement="Always validate input arguments before calling helpers",
        )
        rules_repo.commit_file("rules/r-retired-dup.yaml", _dump_yaml(dup_retired))

        # Retired rule whose ID collides with our 40-char slug (different statement!)
        colliding_retired = _make_rule_dict(
            "r-always-check-return-values-from-extern",
            status="retired",
            statement="Always verify external parser configuration schemas before start",
        )
        rules_repo.commit_file(
            "rules/r-always-check-return-values-from-extern.yaml",
            _dump_yaml(colliding_retired),
        )

        # Verify empty-slug fallback directly
        fallback_id = classify._make_rule_id("!!! ???", set())
        assert fallback_id is not None and fallback_id.startswith("r-rule-")
        assert len(fallback_id) == len("r-rule-") + 6

        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-b000000000000001",
                session_id="sb-1",
                pr_url="https://github.com/example-org/alpha-app/pull/1",
            )
            _insert_label(conn, event_id="ev-b000000000000001", label="correction")
            _insert_event(
                conn,
                event_id="ev-b000000000000002",
                session_id="sb-2",
                pr_url="https://github.com/example-org/alpha-app/pull/2",
            )
            _insert_label(conn, event_id="ev-b000000000000002", label="correction")

            # Unmerged coderabbit and generic bot events
            _insert_event(
                conn,
                event_id="ev-b000000000000091",
                source="github",
                kind="review_comment",
                author_class="coderabbit",
                pr_url="https://github.com/example-org/alpha-app/pull/91",
                thread_state={"resolved_by_class": "human", "merged": False},
            )
            _insert_label(conn, event_id="ev-b000000000000091", label="correction")
            _insert_event(
                conn,
                event_id="ev-b000000000000092",
                source="github",
                kind="review_comment",
                author_class="bot",
                pr_url="https://github.com/example-org/alpha-app/pull/92",
                thread_state={
                    "resolved_by_class": "human",
                    "merged": True,
                    "anchor_gone_at_merge": True,
                },
            )
            _insert_label(conn, event_id="ev-b000000000000092", label="correction")

            req_items = [
                "ev-b000000000000001",
                "ev-b000000000000002",
                "ev-b000000000000091",
                "ev-b000000000000092",
            ]
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_stage_b",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={
                    "s-000000000002": req_items,
                    "s-000000000003": req_items,
                    "s-000000000004": req_items,
                    "s-000000000005": req_items,  # dynamic poison pill + oversized YAML
                },
            )

            responses = _load_fixture_responses("stage_b_results.json")
            responses.append(
                _build_individual_response(
                    "s-000000000005",
                    blocks=[
                        {
                            "type": "text",
                            "payload": {
                                "rules": [
                                    {
                                        "statement": "Never store credentials directly in source",
                                        "rationale": f"Avoid committing {secret_tok} in code.",
                                        "do_not_apply_when": [],
                                        "category": "security",
                                        "scope": {
                                            "repos": ["example-org/alpha-app"],
                                            "globs": ["src/**/*.py"],
                                            "languages": ["python"],
                                        },
                                        "evidence_event_ids": [
                                            "ev-b000000000000001",
                                            "ev-b000000000000002",
                                        ],
                                    },
                                    {
                                        "statement": "Always bound serialized rule metadata size",
                                        "rationale": "Oversized YAML candidate drop test.",
                                        "do_not_apply_when": [
                                            f"Exception case {i} " + ("z" * 160) for i in range(60)
                                        ],
                                        "category": "architecture",
                                        "scope": {
                                            "repos": ["example-org/alpha-app"],
                                            "globs": ["src/**/*.py"],
                                            "languages": ["python"],
                                        },
                                        "evidence_event_ids": [
                                            "ev-b000000000000001",
                                            "ev-b000000000000002",
                                        ],
                                    },
                                ]
                            },
                        }
                    ],
                )
            )

            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_stage_b"] = _make_batch(
                "msgbatch_stage_b", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_stage_b"] = responses

            head_before = rules_repo.head_sha()
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.batches_collected == 1
            # Survivors: closed-fd, repos=[*]+**/*.py, 40-char rstrip, collision -2 = 4
            assert summary.candidates_committed == 4
            # Dropped: 3 universal wildcards + out-of-req + bot + suppression + retired dup
            # + refusal + max_tokens + poison pill + oversized YAML = 11
            assert summary.proposals_dropped == 11
            assert summary.pushed is True
            assert summary.uncommitted_error is False

            # All 4 candidates committed in ONE atomic commit
            log_count = int(
                rules_repo.git("rev-list", "--count", f"{head_before}..HEAD").stdout.strip()
            )
            assert log_count == 1
            assert rules_repo.git("log", "-1", "--format=%s").stdout.strip() == (
                "rules: classifier candidates (4)"
            )

            expected_ids = {
                "r-always-close-temporary-file-descriptor",
                "r-require-explicit-encoding-arguments-on",
                "r-always-verify-timeout-values-on-calls",
                "r-always-check-return-values-from-exte-2",
            }
            for rid in expected_ids:
                data = yaml.safe_load((rules_repo.path / "rules" / f"{rid}.yaml").read_text())
                assert data["status"] == "candidate"
                assert data["trial"] is True
                assert data["scope"]["skills"] == ["*"]
                expected_meta = rules.default_rule_metadata(data["category"], "2026-12-20")
                assert data["scope"]["reviewers"] == expected_meta["scope"]["reviewers"]
                assert data["review_by"] == expected_meta["review_by"]
                assert rules.validate_rule(data, rid) == []
        finally:
            conn.close()

    def test_synthesize_uncommitted_error_retries_and_push_fail_marks_collected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-d000000000000001",
                session_id="sd-1",
                pr_url="https://github.com/example-org/alpha-app/pull/10",
            )
            _insert_label(conn, event_id="ev-d000000000000001", label="correction")
            _insert_event(
                conn,
                event_id="ev-d000000000000002",
                session_id="sd-2",
                pr_url="https://github.com/example-org/alpha-app/pull/11",
            )
            _insert_label(conn, event_id="ev-d000000000000002", label="correction")
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_retry",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={"s-retry0000001": ["ev-d000000000000001", "ev-d000000000000002"]},
            )
            valid_resp = [
                _build_individual_response(
                    "s-retry0000001",
                    blocks=[
                        {
                            "type": "text",
                            "payload": {
                                "rules": [
                                    {
                                        "statement": (
                                            "Always validate lock acquisition return status"
                                        ),
                                        "rationale": "Prevents silent unlocked concurrent writes.",
                                        "do_not_apply_when": [],
                                        "category": "correctness",
                                        "scope": {
                                            "repos": ["example-org/alpha-app"],
                                            "globs": ["src/**/*.py"],
                                            "languages": ["python"],
                                        },
                                        "evidence_event_ids": [
                                            "ev-d000000000000001",
                                            "ev-d000000000000002",
                                        ],
                                    }
                                ]
                            },
                        }
                    ],
                )
            ]

            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_retry"] = _make_batch(
                "msgbatch_retry", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_retry"] = valid_resp

            # 1. Uncommitted LifecycleError leaves batch status='ended'
            def _boom(*_args: Any, **_kwargs: Any) -> Any:
                raise lifecycle.LifecycleError("dirty working tree")

            monkeypatch.setattr(lifecycle, "commit_rule_changes", _boom)
            s_err = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert s_err.uncommitted_error is True
            assert s_err.batches_collected == 0
            status_row = conn.execute(
                "SELECT status FROM classify_batches WHERE batch_id = 'msgbatch_retry'"
            ).fetchone()
            assert status_row["status"] == "ended"

            # 2. Retry hits PushFailedError(committed=True) -> marks collected & reports pushed: no
            def _push_fail(*_args: Any, **_kwargs: Any) -> Any:
                res = lifecycle.CommitResult(
                    committed=True,
                    pushed=False,
                    commit_sha="a" * 40,
                    paths=("rules/r-always-validate-lock-acquisition-retur.yaml",),
                    message="rules: classifier candidates (1)",
                )
                raise lifecycle.PushFailedError("push rejected", result=res)

            monkeypatch.setattr(lifecycle, "commit_rule_changes", _push_fail)
            capsys.readouterr()
            s_pf = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert s_pf.uncommitted_error is False
            assert s_pf.batches_collected == 1
            assert s_pf.candidates_committed == 1
            assert s_pf.pushed is False
            out = capsys.readouterr().out
            assert "pushed: no" in out
            status_row = conn.execute(
                "SELECT status FROM classify_batches WHERE batch_id = 'msgbatch_retry'"
            ).fetchone()
            assert status_row["status"] == "collected"
        finally:
            conn.close()


class TestRefresh:
    def test_refresh_state_machine_and_over_budget_guard(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        calls = {"ingest": 0, "merge_check": 0}

        def _fake_ingest(source: str, *_args: Any, **_kwargs: Any) -> int:
            assert source == "all"
            calls["ingest"] += 1
            return 0

        def _fake_merge_check(*_args: Any, **_kwargs: Any) -> int:
            calls["merge_check"] += 1
            return 0

        monkeypatch.setattr(ingest, "run_ingest", _fake_ingest)
        monkeypatch.setattr(record, "merge_check", _fake_merge_check)

        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-e000000000000001",
                session_id="sr-1",
                pr_url="https://github.com/example-org/alpha-app/pull/1",
                ts="2026-12-18T10:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-e000000000000002",
                session_id="sr-2",
                pr_url="https://github.com/example-org/alpha-app/pull/2",
                ts="2026-12-19T10:00:00Z",
            )
        finally:
            conn.close()

        fake_client = _FakeAnthropicClient()
        fake_client.messages.batches.default_created_at = now_dt

        # 1. First call runs ingest all + merge-check, reports label pending, submits nothing
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        out1 = capsys.readouterr().out
        assert calls == {"ingest": 1, "merge_check": 1}
        assert "label pending" in out1
        assert fake_client.messages.batches.created_requests == []

        # 2. --confirm synthesize while label is pending refuses cleanly
        with pytest.raises(classify.ClassifyError, match="label stage is pending"):
            classify.refresh(
                confirm="synthesize",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )

        # 3. Over-budget refuses --confirm label
        cfg_path = store_dir / "config.toml"
        cfg_path.write_text(_priced_config(max_cost="0.001"), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        with pytest.raises(classify.ClassifyError, match="exceeds max_cost_usd"):
            classify.refresh(
                confirm="label",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
        cfg_path.write_text(_priced_config(max_cost="10.0"), encoding="utf-8")
        os.chmod(cfg_path, 0o600)

        # 4. --confirm label skips re-ingest/merge-check and submits Stage A
        assert (
            classify.refresh(
                confirm="label",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            == 0
        )
        assert calls == {"ingest": 1, "merge_check": 1}
        assert len(fake_client.messages.batches.created_requests) == 1
        a_bid = "msgbatch_fake_0001"
        a_cid = fake_client.messages.batches.created_requests[0][0]["custom_id"]

        # 5. Subsequent call while Stage A is in_progress reports label in flight
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        assert "label in flight" in capsys.readouterr().out

        # 6. Once Stage A ends, collect stores labels and reports synthesize pending
        fake_client.messages.batches.batches[a_bid] = _make_batch(
            a_bid, processing_status="ended", created_at=now_dt
        )
        fake_client.messages.batches.results_map[a_bid] = [
            _build_individual_response(
                a_cid,
                blocks=[
                    {
                        "type": "text",
                        "payload": {
                            "labels": [
                                {
                                    "event_id": "ev-e000000000000001",
                                    "label": "correction",
                                    "lesson": "Always check exit status before continuing",
                                    "languages": ["python"],
                                    "paths": ["src/runner.py"],
                                    "confidence": 0.9,
                                },
                                {
                                    "event_id": "ev-e000000000000002",
                                    "label": "correction",
                                    "lesson": "Check subprocess return codes explicitly",
                                    "languages": ["python"],
                                    "paths": ["src/cli.py"],
                                    "confidence": 0.88,
                                },
                            ]
                        },
                    }
                ],
            )
        ]
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        out_synth = capsys.readouterr().out
        assert "synthesize pending" in out_synth
        assert len(fake_client.messages.batches.created_requests) == 1

        # 7. --confirm synthesize skips re-ingest/merge-check and submits Stage B
        ingest_before = calls["ingest"]
        merge_before = calls["merge_check"]
        assert (
            classify.refresh(
                confirm="synthesize",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            == 0
        )
        assert calls["ingest"] == ingest_before
        assert calls["merge_check"] == merge_before
        assert len(fake_client.messages.batches.created_requests) == 2
        b_bid = "msgbatch_fake_0002"
        b_cid = fake_client.messages.batches.created_requests[1][0]["custom_id"]

        # 8. Once Stage B ends, collect commits candidates once and directs user to /rules-review
        fake_client.messages.batches.batches[b_bid] = _make_batch(
            b_bid, processing_status="ended", created_at=now_dt
        )
        fake_client.messages.batches.results_map[b_bid] = [
            _build_individual_response(
                b_cid,
                blocks=[
                    {
                        "type": "text",
                        "payload": {
                            "rules": [
                                {
                                    "statement": "Always check subprocess return codes explicitly",
                                    "rationale": "Silent failures hide broken child commands.",
                                    "do_not_apply_when": [],
                                    "category": "correctness",
                                    "scope": {
                                        "repos": ["example-org/alpha-app"],
                                        "globs": ["src/**/*.py"],
                                        "languages": ["python"],
                                    },
                                    "evidence_event_ids": [
                                        "ev-e000000000000001",
                                        "ev-e000000000000002",
                                    ],
                                }
                            ]
                        },
                    }
                ],
            )
        ]
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        assert "new candidates: 1 — run /rules-review" in capsys.readouterr().out

    def test_refresh_command_markdown_safety(self) -> None:
        assert _REFRESH_CMD_PATH.is_file()
        text = _REFRESH_CMD_PATH.read_text(encoding="utf-8")
        assert "allowed-tools: Bash, AskUserQuestion" in text
        assert re.search(r"▸dp:\w+=", text) is None
        assert "review-rules refresh" in text
        assert "--confirm label" in text
        assert "--confirm synthesize" in text


def _api_connection_error(message: str = "upstream unreachable") -> anthropic.APIConnectionError:
    req = httpx2.Request("POST", "https://api.example.invalid/v1/messages/batches")
    return anthropic.APIConnectionError(message=message, request=req)


def _synth_rule_payload(
    statement: str,
    evidence_ids: Sequence[str],
    *,
    category: str = "correctness",
    rationale: str = "Synthetic rule rationale for coverage test.",
    repos: Sequence[str] = ("example-org/alpha-app",),
    globs: Sequence[str] = ("src/**/*.py",),
    languages: Sequence[str] = ("python",),
) -> dict[str, Any]:
    return {
        "statement": statement,
        "rationale": rationale,
        "do_not_apply_when": [],
        "category": category,
        "scope": {
            "repos": list(repos),
            "globs": list(globs),
            "languages": list(languages),
        },
        "evidence_event_ids": list(evidence_ids),
    }


class TestCLIAndRunEntrypoints:
    @pytest.mark.parametrize(
        "subcmd",
        [("classify", "label"), ("classify", "synthesize"), ("refresh",)],
    )
    @pytest.mark.parametrize("bad_val", ["abc", "0", "-1", "nan", "inf"])
    def test_cli_invalid_max_cost_exits_2(
        self,
        subcmd: tuple[str, ...],
        bad_val: str,
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            cli.main([*subcmd, "--max-cost", bad_val])
        assert exc_info.value.code == 2

    @pytest.mark.parametrize("stage", ["label", "synthesize"])
    def test_cli_dry_run_yes_conflict_exits_2(self, stage: str) -> None:
        with pytest.raises(SystemExit) as exc_info:
            cli.main(["classify", stage, "--dry-run", "--yes"])
        assert exc_info.value.code == 2

    @pytest.mark.parametrize(
        ("argv", "target_attr", "exc"),
        [
            (["classify", "label"], "run_label", classify.ClassifyError("label boom")),
            (["classify", "label"], "run_label", _api_connection_error("label api fail")),
            (["classify", "synthesize"], "run_synthesize", classify.ClassifyError("synth boom")),
            (
                ["classify", "synthesize"],
                "run_synthesize",
                _api_connection_error("synth api fail"),
            ),
            (["classify", "collect"], "collect_batches", classify.ClassifyError("collect boom")),
            (
                ["classify", "collect"],
                "collect_batches",
                _api_connection_error("collect api fail"),
            ),
            (["refresh"], "refresh", classify.ClassifyError("refresh boom")),
            (["refresh"], "refresh", _api_connection_error("refresh api fail")),
        ],
    )
    def test_cli_classify_and_refresh_error_paths_exit_1(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        target_attr: str,
        exc: Exception,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())

        def _raise(*_args: Any, **_kwargs: Any) -> Any:
            raise exc

        monkeypatch.setattr(classify, target_attr, _raise)
        capsys.readouterr()
        assert cli.main(argv) == 1
        assert "error:" in capsys.readouterr().err

    def test_cli_collect_exit_code_reflects_uncommitted_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())

        monkeypatch.setattr(
            classify,
            "collect_batches",
            lambda *_a, **_kw: classify.CollectSummary(uncommitted_error=True),
        )
        assert cli.main(["classify", "collect"]) == 1

        monkeypatch.setattr(
            classify,
            "collect_batches",
            lambda *_a, **_kw: classify.CollectSummary(uncommitted_error=False),
        )
        assert cli.main(["classify", "collect"]) == 0

    def test_run_synthesize_yes_no_buckets_budget_and_submit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        fake_client = _FakeAnthropicClient()
        fake_client.messages.batches.default_created_at = now_dt

        # 1. No qualifying buckets -> exit 0, no API call
        capsys.readouterr()
        assert (
            classify.run_synthesize(
                yes=True, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            == 0
        )
        assert "no qualifying buckets to submit" in capsys.readouterr().out
        assert fake_client.messages.batches.created_requests == []

        # Seed two distinct clusters so Stage B qualifies
        conn = db.connect()
        try:
            _insert_event(
                conn, event_id="ev-srun000000000001", session_id="sr-a", ts="2026-12-18T10:00:00Z"
            )
            _insert_label(conn, event_id="ev-srun000000000001", labeled_at="2026-12-18T11:00:00Z")
            _insert_event(
                conn, event_id="ev-srun000000000002", session_id="sr-b", ts="2026-12-19T10:00:00Z"
            )
            _insert_label(conn, event_id="ev-srun000000000002", labeled_at="2026-12-19T11:00:00Z")
        finally:
            conn.close()

        # 2. Budget exceeded -> raises ClassifyError without submitting
        cfg_path = store_dir / "config.toml"
        cfg_path.write_text(_priced_config(max_cost="0.001"), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        with pytest.raises(classify.ClassifyError, match="exceeds max_cost_usd"):
            classify.run_synthesize(
                yes=True, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
        assert fake_client.messages.batches.created_requests == []

        # 3. Valid max_cost override submits batch and records synthesize row
        assert (
            classify.run_synthesize(
                yes=True,
                max_cost=5.0,
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            == 0
        )
        assert len(fake_client.messages.batches.created_requests) == 1
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT stage, status, prompt_version FROM classify_batches"
            ).fetchone()
            assert row is not None
            assert row["stage"] == "synthesize"
            assert row["status"] == "submitted"
            assert row["prompt_version"] == classify.STAGE_B_PROMPT_VERSION
        finally:
            conn.close()


class TestStageBCoverageAndGuards:
    def test_stage_b_cap_ranking_and_zero_cap(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config(max_candidates=2))
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            # 3 clusters: c1 has 2 events, c2 has 1 event, c3 has 1 event
            eids = [
                ("ev-ca00000000000001", "cap-c1"),
                ("ev-ca00000000000002", "cap-c1"),
                ("ev-ca00000000000003", "cap-c2"),
                ("ev-ca00000000000004", "cap-c3"),
            ]
            for eid, sid in eids:
                _insert_event(conn, event_id=eid, session_id=sid)
                _insert_label(conn, event_id=eid)

            all_eids = [eid for eid, _sid in eids]
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_cap2",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={"s-cap000000001": all_eids},
            )
            payload = {
                "rules": [
                    _synth_rule_payload(
                        "Always guard low rank candidate rule",
                        ["ev-ca00000000000001", "ev-ca00000000000003"],  # 2 clusters, 2 ev
                    ),
                    _synth_rule_payload(
                        "Always guard top cluster rank rule",
                        [
                            "ev-ca00000000000001",
                            "ev-ca00000000000003",
                            "ev-ca00000000000004",
                        ],  # 3 clusters, 3 ev
                    ),
                    _synth_rule_payload(
                        "Always guard tiebreak evidence count rule",
                        [
                            "ev-ca00000000000001",
                            "ev-ca00000000000002",
                            "ev-ca00000000000003",
                        ],  # 2 clusters, 3 ev
                    ),
                ]
            }
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_cap2"] = _make_batch(
                "msgbatch_cap2", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_cap2"] = [
                _build_individual_response(
                    "s-cap000000001", blocks=[{"type": "text", "payload": payload}]
                )
            ]

            summary = classify.collect_batches(
                conn,
                config={"max_candidates_per_run": 2},
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            assert summary.candidates_committed == 2
            assert summary.proposals_dropped == 1
            rule_files = sorted(p.stem for p in (rules_repo.path / "rules").glob("*.yaml"))
            assert any("top-cluster-rank" in r for r in rule_files)
            assert any("tiebreak-evidence-count" in r for r in rule_files)
            assert not any("low-rank-candidate" in r for r in rule_files)

            # cap=0 commits 0 and drops all proposals
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_cap0",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={"s-cap000000002": all_eids},
            )
            fake_client.messages.batches.batches["msgbatch_cap0"] = _make_batch(
                "msgbatch_cap0", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_cap0"] = [
                _build_individual_response(
                    "s-cap000000002",
                    blocks=[
                        {
                            "type": "text",
                            "payload": {
                                "rules": [
                                    _synth_rule_payload(
                                        "Always drop when zero candidate cap set",
                                        ["ev-ca00000000000001", "ev-ca00000000000003"],
                                    )
                                ]
                            },
                        }
                    ],
                )
            ]
            s_zero = classify.collect_batches(
                conn,
                config={"max_candidates_per_run": 0},
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            assert s_zero.candidates_committed == 0
            assert s_zero.proposals_dropped == 1
        finally:
            conn.close()

    def test_stage_b_180_day_window_exclusion(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        too_old = (now_dt - timedelta(days=classify.STAGE_B_WINDOW_DAYS + 1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        just_inside = (now_dt - timedelta(days=classify.STAGE_B_WINDOW_DAYS - 1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        recent = (now_dt - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn = db.connect()
        try:
            _insert_event(conn, event_id="ev-win0000000000001", session_id="w-old", ts=too_old)
            _insert_label(conn, event_id="ev-win0000000000001", labeled_at=recent)
            _insert_event(conn, event_id="ev-win0000000000002", session_id="w-new", ts=recent)
            _insert_label(conn, event_id="ev-win0000000000002", labeled_at=recent)

            plan_old = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert plan_old.requests == []

            _insert_event(conn, event_id="ev-win0000000000003", session_id="w-in", ts=just_inside)
            _insert_label(conn, event_id="ev-win0000000000003", labeled_at=recent)
            plan_in = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert len(plan_in.requests) == 1
            selected = set(plan_in.requests[0][1])
            assert selected == {"ev-win0000000000002", "ev-win0000000000003"}
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "bad_glob",
        ["../escape.py", "src/../secret.py", "/abs/path.py", "src\\win.py", "C:file.py", "C:/a.py"],
    )
    def test_stage_b_rejects_invalid_scope_globs(self, bad_glob: str) -> None:
        scope, err = classify._validate_stage_b_scope(
            {"repos": ["example-org/alpha-app"], "globs": [bad_glob], "languages": ["python"]}
        )
        assert scope is None
        assert err is not None

    @pytest.mark.parametrize(
        "bad_repo",
        ["../bad", "-org/repo", "org/-repo", "not-a-slug", "org/repo extra", "org/repo/sub"],
    )
    def test_stage_b_rejects_invalid_scope_repos(self, bad_repo: str) -> None:
        scope, err = classify._validate_stage_b_scope(
            {"repos": [bad_repo], "globs": ["src/**/*.py"], "languages": ["python"]}
        )
        assert scope is None
        assert err == "invalid scope.repos slug"

    @pytest.mark.parametrize("glob_pat", ["**/***", "**/?*", "*/**", "**/*/**", "***"])
    def test_stage_b_universal_glob_variants_rejected(self, glob_pat: str) -> None:
        assert classify._is_universal_glob(glob_pat) is True
        scope, err = classify._validate_stage_b_scope(
            {"repos": ["*"], "globs": [glob_pat], "languages": []}
        )
        assert scope is None
        assert err is not None and "universal wildcard scope" in err

    def test_stage_b_non_universal_globs_allowed(self) -> None:
        for pat in ("src/**/*.py", "**/*.py", "*.md"):
            assert classify._is_universal_glob(pat) is False
            scope, err = classify._validate_stage_b_scope(
                {"repos": ["*"], "globs": [pat], "languages": []}
            )
            assert err is None
            assert scope is not None

    def test_stage_b_non_succeeded_requests_retry_and_all_failed_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            # Bucket 1 (alpha-app): succeeds (distinct languages prevent cross-repo bucketing)
            _insert_event(
                conn,
                event_id="ev-rt00000000000001",
                repo="example-org/alpha-app",
                session_id="rt-a1",
                ts="2026-12-10T10:00:00Z",
            )
            _insert_label(
                conn,
                event_id="ev-rt00000000000001",
                languages=["python"],
                labeled_at="2026-12-10T11:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-rt00000000000002",
                repo="example-org/alpha-app",
                session_id="rt-a2",
                ts="2026-12-10T10:01:00Z",
            )
            _insert_label(
                conn,
                event_id="ev-rt00000000000002",
                languages=["python"],
                labeled_at="2026-12-10T11:00:00Z",
            )

            # Bucket 2 (beta-svc): canceled; Bucket 3 (gamma-svc): errored; Bucket 4: expired
            failed_buckets = [
                ("beta-svc", "ev-rt00000000000011", "ev-rt00000000000012", "s-rt-cancel", "go"),
                ("gamma-svc", "ev-rt00000000000021", "ev-rt00000000000022", "s-rt-errored", "rust"),
                (
                    "delta-svc",
                    "ev-rt00000000000031",
                    "ev-rt00000000000032",
                    "s-rt-expired",
                    "typescript",
                ),
            ]
            for repo_name, e1, e2, _cid, lang in failed_buckets:
                for eid, sid in ((e1, f"{repo_name}-1"), (e2, f"{repo_name}-2")):
                    _insert_event(
                        conn,
                        event_id=eid,
                        repo=f"example-org/{repo_name}",
                        session_id=sid,
                        ts="2026-12-10T10:00:00Z",
                    )
                    _insert_label(
                        conn,
                        event_id=eid,
                        languages=[lang],
                        labeled_at="2026-12-10T11:00:00Z",
                    )

            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_mixed",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                submitted_at="2026-12-11T12:00:00Z",
                requests={
                    "s-rt-ok": ["ev-rt00000000000001", "ev-rt00000000000002"],
                    "s-rt-cancel": ["ev-rt00000000000011", "ev-rt00000000000012"],
                    "s-rt-errored": ["ev-rt00000000000021", "ev-rt00000000000022"],
                    "s-rt-expired": ["ev-rt00000000000031", "ev-rt00000000000032"],
                },
            )
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_mixed"] = _make_batch(
                "msgbatch_mixed", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_mixed"] = [
                _build_individual_response(
                    "s-rt-ok", blocks=[{"type": "text", "payload": {"rules": []}}]
                ),
                _build_individual_response("s-rt-cancel", result_type="canceled"),
                _build_individual_response("s-rt-errored", result_type="errored"),
                _build_individual_response("s-rt-expired", result_type="expired"),
            ]

            s_mixed = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert s_mixed.batches_collected == 1
            assert s_mixed.batches_failed == 0
            remaining_cids = {
                r["custom_id"]
                for r in conn.execute(
                    "SELECT custom_id FROM classify_requests WHERE batch_id = 'msgbatch_mixed'"
                ).fetchall()
            }
            assert remaining_cids == {"s-rt-ok"}

            # Failed buckets remain eligible on next prepare; succeeded bucket is NOT re-queued
            plan_retry = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            retry_eids = {eid for _req, eids in plan_retry.requests for eid in eids}
            assert "ev-rt00000000000011" in retry_eids
            assert "ev-rt00000000000021" in retry_eids
            assert "ev-rt00000000000031" in retry_eids
            assert "ev-rt00000000000001" not in retry_eids

            # All-failed batch (0 succeeded, 0 committed) -> marked 'failed'
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_allfail",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                submitted_at="2026-12-12T12:00:00Z",
                requests={
                    "s-af-cancel": ["ev-rt00000000000011", "ev-rt00000000000012"],
                    "s-af-err": ["ev-rt00000000000021", "ev-rt00000000000022"],
                    "s-af-exp": ["ev-rt00000000000031", "ev-rt00000000000032"],
                },
            )
            fake_client.messages.batches.batches["msgbatch_allfail"] = _make_batch(
                "msgbatch_allfail", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_allfail"] = [
                _build_individual_response("s-af-cancel", result_type="canceled"),
                _build_individual_response("s-af-err", result_type="errored"),
                _build_individual_response("s-af-exp", result_type="expired"),
            ]
            s_af = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert s_af.batches_failed == 1
            assert s_af.batches_collected == 0
            st = conn.execute(
                "SELECT status FROM classify_batches WHERE batch_id = 'msgbatch_allfail'"
            ).fetchone()
            assert st["status"] == "failed"
        finally:
            conn.close()

    def test_stage_b_multichunk_round_robin_interleaving(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            # Cluster A has 160 lessons, Cluster B has 5 lessons -> total 165 > STAGE_B_CHUNK_SIZE
            for i in range(160):
                eid = f"ev-rra{i:013d}"
                ts = (now_dt - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
                _insert_event(conn, event_id=eid, session_id="rr-cluster-a", ts=ts)
                _insert_label(conn, event_id=eid, lesson=f"Lesson A {i}", labeled_at=ts)
            for j in range(5):
                eid = f"ev-rrb{j:013d}"
                ts = (now_dt - timedelta(minutes=j)).strftime("%Y-%m-%dT%H:%M:%SZ")
                _insert_event(conn, event_id=eid, session_id="rr-cluster-b", ts=ts)
                _insert_label(conn, event_id=eid, lesson=f"Lesson B {j}", labeled_at=ts)

            plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            # Chunk 1 has 150 items interleaved (all 5 of B + 145 of A).
            # Chunk 2 has 15 items all from cluster A -> dropped (<2 clusters).
            assert len(plan.requests) == 1
            chunk_eids = plan.requests[0][1]
            assert len(chunk_eids) == classify.STAGE_B_CHUNK_SIZE
            # First 10 items alternate between cluster A and cluster B
            first_10 = chunk_eids[:10]
            assert sum(1 for eid in first_10 if eid.startswith("ev-rrb")) == 5
            assert sum(1 for eid in first_10 if eid.startswith("ev-rra")) == 5
            # Tie-break on event_id descending places cluster B ahead of cluster A.
            for idx in range(5):
                assert first_10[idx * 2].startswith("ev-rrb")
                assert first_10[idx * 2 + 1].startswith("ev-rra")
        finally:
            conn.close()

    def test_stage_b_secret_and_schema_invalid_candidate_no_leak(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        api_secret = _synthetic_api_secret()
        entropy_tok = _synthetic_high_entropy_token()
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            _insert_event(conn, event_id="ev-sec000000000001", session_id="sec-1")
            _insert_label(conn, event_id="ev-sec000000000001")
            _insert_event(conn, event_id="ev-sec000000000002", session_id="sec-2")
            _insert_label(conn, event_id="ev-sec000000000002")
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_sec",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={"s-sec000000001": ["ev-sec000000000001", "ev-sec000000000002"]},
            )
            eids = ["ev-sec000000000001", "ev-sec000000000002"]
            payload = {
                "rules": [
                    # Fails both redaction and schema maxLength (>200 chars)
                    _synth_rule_payload(
                        f"Avoid embedding {api_secret} " + ("x" * 220),
                        eids,
                        rationale=f"Leaked {entropy_tok} " + ("y" * 220),
                    ),
                    # Fails scope.repos slug validation with secret
                    _synth_rule_payload(
                        "Always validate repository slug format cleanly",
                        eids,
                        repos=[f"example-org/{api_secret}"],
                    ),
                    # Fails scope.globs validation with high-entropy token
                    _synth_rule_payload(
                        "Always disallow traversal segments in globs",
                        eids,
                        globs=[f"../{entropy_tok}/file.py"],
                    ),
                ]
            }
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_sec"] = _make_batch(
                "msgbatch_sec", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_sec"] = [
                _build_individual_response(
                    "s-sec000000001", blocks=[{"type": "text", "payload": payload}]
                )
            ]
            capsys.readouterr()
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            captured = capsys.readouterr()
            combined = captured.out + "\n" + captured.err
            assert summary.candidates_committed == 0
            assert summary.proposals_dropped == 3
            assert api_secret not in combined
            assert entropy_tok not in combined
        finally:
            conn.close()

    def test_evidence_kind_merged_claude_code_decision_and_cluster_tags(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-dec0000000000001",
                source="claude_code",
                kind="decision",
                author_class="owner",
                repo="example-org/alpha-app",
                session_id="dec-sess-1",
                ts="2026-12-18T10:00:00Z",
            )
            _insert_label(conn, event_id="ev-dec0000000000001", labeled_at="2026-12-18T11:00:00Z")
            _insert_event(
                conn,
                event_id="ev-dec0000000000002",
                source="claude_code",
                kind="prompt",
                author_class="owner",
                repo="example-org/alpha-app",
                session_id="dec-sess-2",
                ts="2026-12-19T10:00:00Z",
            )
            _insert_label(conn, event_id="ev-dec0000000000002", labeled_at="2026-12-19T11:00:00Z")

            plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert len(plan.requests) == 1
            prompt_text = str(list(plan.requests[0][0]["params"]["messages"])[0]["content"])
            assert "cluster=c1" in prompt_text
            assert "cluster=c2" in prompt_text
            assert "repo=example-org/alpha-app" in prompt_text

            cid = plan.requests[0][0]["custom_id"]
            eids = plan.requests[0][1]
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_dec",
                stage="synthesize",
                prompt_version=classify.STAGE_B_PROMPT_VERSION,
                requests={cid: eids},
            )
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_dec"] = _make_batch(
                "msgbatch_dec", processing_status="ended", created_at=now_dt
            )
            fake_client.messages.batches.results_map["msgbatch_dec"] = [
                _build_individual_response(
                    cid,
                    blocks=[
                        {
                            "type": "text",
                            "payload": {
                                "rules": [
                                    _synth_rule_payload(
                                        "Always record merged decision provenance kind",
                                        ["ev-dec0000000000001", "ev-dec0000000000002"],
                                    )
                                ]
                            },
                        }
                    ],
                )
            ]
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.candidates_committed == 1
            rule_path = next((rules_repo.path / "rules").glob("*.yaml"))
            rule_data = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
            ev_by_id = {ev["event_id"]: ev for ev in rule_data["evidence"]}
            assert ev_by_id["ev-dec0000000000001"]["kind"] == "decision"
            assert ev_by_id["ev-dec0000000000002"]["kind"] == "user-correction"
        finally:
            conn.close()

    def test_mixed_case_repos_normalize_to_single_bucket(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-mc00000000000001",
                repo="Example-Org/App",
                session_id="mc-1",
                ts="2026-12-18T10:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-mc00000000000002",
                repo="example-org/app",
                session_id="mc-2",
                ts="2026-12-19T10:00:00Z",
            )

            # Stage A groups both into one request
            plan_a = classify.prepare_label_requests(conn)
            assert len(plan_a.requests) == 1
            assert set(plan_a.requests[0][1]) == {"ev-mc00000000000001", "ev-mc00000000000002"}

            # Stage B produces exactly one primary bucket, NO spurious cross-repo bucket
            _insert_label(conn, event_id="ev-mc00000000000001", languages=["python"])
            _insert_label(conn, event_id="ev-mc00000000000002", languages=["python"])
            plan_b = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert plan_b.bucket_count == 1
            assert len(plan_b.requests) == 1
            prompt_text = str(list(plan_b.requests[0][0]["params"]["messages"])[0]["content"])
            assert "bucket=example-org/app:python" in prompt_text
            assert "bucket=_:python" not in prompt_text
        finally:
            conn.close()

    def test_redecision_deletes_stale_event_labels(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        conn = db.connect()
        try:
            with db.transaction(conn):
                outcome1 = ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-redec-1",
                        "session_id": "sess-redec",
                        "ts": "2026-12-10T10:00:00Z",
                        "cwd": "/work/app",
                        "repo": "example-org/alpha-app",
                        "branch": None,
                        "author_class": "owner",
                        "kind": "decision",
                        "text": "Defer",
                        "thread_state": json.dumps({"file": "src/a.py", "category": "security"}),
                    },
                    allow_redecision=True,
                )
            assert outcome1 == "kept"
            ev_row = conn.execute(
                "SELECT event_id FROM events "
                "WHERE source = 'dev_guard' AND native_id = 'dg-redec-1'"
            ).fetchone()
            assert ev_row is not None
            eid = str(ev_row["event_id"])
            _insert_label(conn, event_id=eid, label="noise", lesson="stale label")
            assert (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM event_labels WHERE event_id = ?", (eid,)
                ).fetchone()["n"]
                == 1
            )

            with db.transaction(conn):
                outcome2 = ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": "dg-redec-1",
                        "session_id": "sess-redec",
                        "ts": "2026-12-11T10:00:00Z",
                        "cwd": "/work/app",
                        "repo": "example-org/alpha-app",
                        "branch": None,
                        "author_class": "owner",
                        "kind": "decision",
                        "text": "Fix",
                        "thread_state": json.dumps({"file": "src/a.py", "category": "security"}),
                    },
                    allow_redecision=True,
                )
            assert outcome2 == "kept"
            assert (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM event_labels WHERE event_id = ?", (eid,)
                ).fetchone()["n"]
                == 0
            )
            plan = classify.prepare_label_requests(conn)
            selected = {e for _req, eids in plan.requests for e in eids}
            assert eid in selected
        finally:
            conn.close()

    @pytest.mark.parametrize("stop_reason", ["end_turn", "refusal"])
    @pytest.mark.parametrize("changed_during", ["submit", "in_flight", "stream"])
    def test_redecision_in_flight_discards_stale_label_results(
        self,
        changed_during: str,
        stop_reason: Literal["end_turn", "refusal"],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()

        def _decide(native_id: str, text: str, ts: str) -> None:
            with db.transaction(conn):
                outcome = ingest_event(
                    conn,
                    {
                        "source": "dev_guard",
                        "native_id": native_id,
                        "session_id": "sess-stale",
                        "ts": ts,
                        "repo": "example-org/alpha-app",
                        "author_class": "owner",
                        "kind": "decision",
                        "text": text,
                    },
                    allow_redecision=True,
                )
            assert outcome == "kept"

        try:
            _decide("dg-changed", "Defer", "2026-12-10T10:00:00Z")
            _decide("dg-same", "Always validate inputs", "2026-12-10T10:00:00Z")
            ids = {
                str(r["native_id"]): str(r["event_id"])
                for r in conn.execute("SELECT native_id, event_id FROM events").fetchall()
            }
            changed, same = ids["dg-changed"], ids["dg-same"]
            fake_client = _FakeAnthropicClient()
            plan = classify.prepare_label_requests(conn)
            assert len(plan.requests) == 1
            req, eids = plan.requests[0]
            assert set(eids) == {changed, same}
            create = fake_client.messages.batches.create

            def _create(**kwargs: Any) -> MessageBatch:
                created = create(**kwargs)
                if changed_during == "submit":
                    _decide("dg-changed", "Fix", "2026-12-11T10:00:00Z")
                return created

            monkeypatch.setattr(fake_client.messages.batches, "create", _create)
            (bid,) = classify._submit_batches(
                conn, fake_client, plan, classify.STAGE_A_PROMPT_VERSION
            )
            response = _build_individual_response(
                req["custom_id"],
                stop_reason=stop_reason,
                blocks=[
                    {
                        "type": "text",
                        "payload": {
                            "labels": [
                                {
                                    "event_id": eid,
                                    "label": "correction",
                                    "lesson": "Lesson from submitted text",
                                    "languages": [],
                                    "paths": [],
                                    "confidence": 0.9,
                                }
                                for eid in eids
                            ]
                        },
                    }
                ],
            )

            def _stream(_batch_id: str) -> Iterator[MessageBatchIndividualResponse]:
                if changed_during == "stream":
                    _decide("dg-changed", "Fix", "2026-12-11T10:00:00Z")
                yield response

            if changed_during == "in_flight":
                _decide("dg-changed", "Fix", "2026-12-11T10:00:00Z")
            fake_client.messages.batches.batches[bid] = _make_batch(bid, created_at=now_dt)
            monkeypatch.setattr(fake_client.messages.batches, "results", _stream)
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.batches_collected == 1

            labelled = {
                str(r["event_id"]): str(r["label"])
                for r in conn.execute("SELECT event_id, label FROM event_labels").fetchall()
            }
            assert labelled == {same: "correction" if stop_reason == "end_turn" else "skipped"}
            next_plan = classify.prepare_label_requests(conn)
            assert [eid for _req, eids in next_plan.requests for eid in eids] == [changed]
        finally:
            conn.close()

    @pytest.mark.parametrize("changed_during", ["submit", "in_flight", "stream"])
    def test_edited_comment_is_not_cited_by_in_flight_synthesis(
        self,
        changed_during: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        edited, same = "ev-9900000000000001", "ev-9900000000000002"
        fake_client = _FakeAnthropicClient()
        conn = db.connect()

        def _edit_and_relabel() -> None:
            with db.transaction(conn):
                outcome = update_edited_text(conn, "github", f"nat-{edited}", "Prefer pathlib")
            assert outcome == "kept"
            _insert_label(
                conn, event_id=edited, lesson="Prefer pathlib", labeled_at="2026-12-20T11:00:00Z"
            )

        try:
            for idx, eid in enumerate((edited, same), start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    source="github",
                    kind="review_comment",
                    pr_url=f"https://github.com/example-org/alpha-app/pull/{idx}",
                )
                _insert_label(conn, event_id=eid)
            plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            ((req, eids),) = plan.requests
            assert set(eids) == {edited, same}
            create = fake_client.messages.batches.create

            def _create(**kwargs: Any) -> MessageBatch:
                created = create(**kwargs)
                if changed_during == "submit":
                    _edit_and_relabel()
                return created

            def _stream(_batch_id: str) -> Iterator[MessageBatchIndividualResponse]:
                if changed_during == "stream":
                    _edit_and_relabel()
                payload = _synth_rule_payload("Always validate inputs before use", [edited, same])
                yield _build_individual_response(
                    req["custom_id"], blocks=[{"type": "text", "payload": {"rules": [payload]}}]
                )

            monkeypatch.setattr(fake_client.messages.batches, "create", _create)
            monkeypatch.setattr(fake_client.messages.batches, "results", _stream)
            (bid,) = classify._submit_batches(
                conn, fake_client, plan, classify.STAGE_B_PROMPT_VERSION
            )
            if changed_during == "in_flight":
                _edit_and_relabel()
            fake_client.messages.batches.batches[bid] = _make_batch(bid, created_at=now_dt)
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )

            assert summary.batches_collected == 1
            assert (summary.candidates_committed, summary.proposals_dropped) == (0, 1)
            next_plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            ((next_req, next_eids),) = next_plan.requests
            assert set(next_eids) == {edited, same}
            assert "Prefer pathlib" in json.dumps(next_req["params"])
        finally:
            conn.close()

    @pytest.mark.parametrize("edited_during", ["commit", "after_commit"])
    def test_edited_comment_stops_counting_for_rule_citing_old_text(
        self,
        edited_during: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        edited, same = "ev-9910000000000001", "ev-9910000000000002"
        fake_client = _FakeAnthropicClient()
        conn = db.connect()

        def _edit(text: str) -> None:
            with db.transaction(conn):
                assert update_edited_text(conn, "github", f"nat-{edited}", text) == "kept"

        def _synthesize(statement: str) -> str:
            """Submit and collect one batch whose rule cites both events."""
            plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            ((req, eids),) = plan.requests
            assert set(eids) == {edited, same}
            (bid,) = classify._submit_batches(
                conn, fake_client, plan, classify.STAGE_B_PROMPT_VERSION
            )
            fake_client.messages.batches.batches[bid] = _make_batch(bid, created_at=now_dt)
            payload = _synth_rule_payload(statement, eids)
            fake_client.messages.batches.results_map[bid] = [
                _build_individual_response(
                    req["custom_id"], blocks=[{"type": "text", "payload": {"rules": [payload]}}]
                )
            ]
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.candidates_committed == 1
            return str(classify._make_rule_id(statement, set()))

        def _evidence() -> dict[str, tuple[int, int]]:
            """Return {rule_id: (current, stale)} evidence counts."""
            return {
                c["id"]: (c["evidence_count"], c["stale_evidence"])
                for c in lifecycle.get_candidates(repo_path=rules_repo.path)
            }

        try:
            for idx, eid in enumerate((edited, same), start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    source="github",
                    kind="review_comment",
                    pr_url=f"https://github.com/example-org/alpha-app/pull/{idx}",
                )
                _insert_label(conn, event_id=eid)

            commit = lifecycle.commit_rule_changes

            def _commit(*args: Any, **kwargs: Any) -> Any:
                if edited_during == "commit":
                    _edit("Prefer pathlib")
                return commit(*args, **kwargs)

            with monkeypatch.context() as patched:
                patched.setattr(lifecycle, "commit_rule_changes", _commit)
                first = _synthesize("Always validate inputs before use")
            if edited_during == "after_commit":
                assert _evidence() == {first: (2, 0)}
                _edit("Prefer pathlib")
            assert _evidence() == {first: (1, 1)}

            # The new lesson is free for synthesis; a second comment gives it enough support.
            _insert_label(conn, event_id=edited, labeled_at="2026-12-20T11:00:00Z")
            _insert_event(
                conn,
                event_id="ev-9910000000000003",
                source="github",
                kind="review_comment",
                pr_url="https://github.com/example-org/alpha-app/pull/3",
            )
            _insert_label(conn, event_id="ev-9910000000000003")
            same = "ev-9910000000000003"
            second = _synthesize("Always prefer pathlib over string paths")
            assert _evidence() == {first: (1, 1), second: (2, 0)}

            # Another edit outdates the second rule's citation as well.
            _edit("Use type hints")
            assert _evidence() == {first: (1, 1), second: (1, 1)}
            shown = lifecycle.show_rule(second, repo_path=rules_repo.path)
            assert shown["stale_evidence_ids"] == [edited]

            # Restoring a cited text makes the citation of that text count again.
            _edit("Prefer pathlib")
            assert _evidence() == {first: (1, 1), second: (2, 0)}
        finally:
            conn.close()

    @pytest.mark.parametrize("with_submittable", [False, True])
    @pytest.mark.parametrize("entrypoint", ["label", "refresh"])
    def test_blank_comment_restored_after_snapshot_is_not_skipped(
        self,
        entrypoint: str,
        with_submittable: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        monkeypatch.setattr(ingest, "run_ingest", lambda *_a, **_k: 0)
        monkeypatch.setattr(record, "merge_check", lambda *_a, **_k: 0)
        restored, blank, usable = (f"ev-980000000000000{i}" for i in (1, 2, 3))
        fake_client = _FakeAnthropicClient()
        prepare = classify.prepare_label_requests
        conn = db.connect()
        try:
            for eid in (restored, blank):
                _insert_event(conn, event_id=eid, source="github", kind="review_comment", text="")
            if with_submittable:
                _insert_event(conn, event_id=usable)

            def _prepare_then_restore(plan_conn: sqlite3.Connection) -> classify.PreparedPlan:
                plan = prepare(plan_conn)
                assert set(plan.dropped_redaction_ids) == {restored, blank}
                with db.transaction(conn):
                    outcome = update_edited_text(
                        conn, "github", f"nat-{restored}", "Always validate inputs"
                    )
                assert outcome == "kept"
                return plan

            monkeypatch.setattr(classify, "prepare_label_requests", _prepare_then_restore)
            if entrypoint == "label":
                rc = classify.run_label(yes=True, client=fake_client)
            else:
                rc = classify.refresh(
                    confirm="label" if with_submittable else None,
                    repo_path=rules_repo.path,
                    client=fake_client,
                )
            assert rc == 0

            assert len(fake_client.messages.batches.created_requests) == int(with_submittable)
            labels = conn.execute("SELECT event_id, label FROM event_labels").fetchall()
            assert [tuple(r) for r in labels] == [(blank, "skipped")]
            next_plan = prepare(conn)
            assert [eid for _req, eids in next_plan.requests for eid in eids] == [restored]
        finally:
            conn.close()

    @pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
    def test_stage_b_rejected_succeeded_response_marked_collected_no_rebill(
        self,
        stop_reason: Literal["refusal", "max_tokens"],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            for idx, eid in enumerate(("ev-9100000000000001", "ev-9100000000000002"), start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    session_id=f"sess-rej-{idx}",
                    pr_url=f"https://github.com/example-org/alpha-app/pull/{idx}",
                    ts=f"2026-12-1{idx}T10:00:00Z",
                )
                _insert_label(
                    conn,
                    event_id=eid,
                    label="correction",
                    lesson="Check timeout handling on outbound requests",
                    languages=["python"],
                    paths_list=["src/client.py"],
                    labeled_at="2026-12-19T10:00:00Z",
                )
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_stageb_rej",
                stage="synthesize",
                prompt_version="synthesize_v1",
                submitted_at="2026-12-20T09:00:00Z",
                requests={"s-rej1": ["ev-9100000000000001", "ev-9100000000000002"]},
            )
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_stageb_rej"] = _make_batch(
                "msgbatch_stageb_rej",
                processing_status="ended",
                created_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
                results_url="https://api.anthropic.com/v1/messages/batches/msgbatch_stageb_rej/results",
            )
            fake_client.messages.batches.results_map["msgbatch_stageb_rej"] = [
                _build_individual_response(
                    "s-rej1",
                    stop_reason=stop_reason,
                    blocks=[{"type": "text", "payload": {"rules": []}}],
                )
            ]

            summary = classify.collect_batches(
                conn,
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            assert summary.batches_collected == 1
            assert summary.batches_failed == 0
            assert summary.proposals_dropped == 1
            status_row = conn.execute(
                "SELECT status FROM classify_batches WHERE batch_id = 'msgbatch_stageb_rej'"
            ).fetchone()
            assert status_row is not None and status_row["status"] == "collected"
            req_count = conn.execute(
                "SELECT COUNT(*) AS n FROM classify_requests WHERE batch_id = 'msgbatch_stageb_rej'"
            ).fetchone()
            assert req_count is not None and req_count["n"] == 1

            # Subsequent prepare must NOT re-submit the unchanged bucket.
            next_plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert next_plan.requests == []
        finally:
            conn.close()

    def test_stage_b_mixed_refusal_and_canceled_retries_only_canceled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            # Bucket 1 (alpha-app): deterministically refused (must NOT retry)
            for idx, eid in enumerate(("ev-9400000000000001", "ev-9400000000000002"), start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    repo="example-org/alpha-app",
                    session_id=f"sess-m-ref-{idx}",
                    pr_url=f"https://github.com/example-org/alpha-app/pull/{idx}",
                    ts=f"2026-12-1{idx}T10:00:00Z",
                )
                _insert_label(
                    conn,
                    event_id=eid,
                    label="correction",
                    lesson="Check timeout handling on outbound requests",
                    languages=["python"],
                    paths_list=["src/a.py"],
                    labeled_at="2026-12-19T10:00:00Z",
                )
            # Bucket 2 (beta-svc): transiently canceled (MUST retry)
            for idx, eid in enumerate(("ev-9400000000000003", "ev-9400000000000004"), start=1):
                _insert_event(
                    conn,
                    event_id=eid,
                    repo="example-org/beta-svc",
                    session_id=f"sess-m-can-{idx}",
                    pr_url=f"https://github.com/example-org/beta-svc/pull/{idx}",
                    ts=f"2026-12-1{idx}T10:00:00Z",
                )
                _insert_label(
                    conn,
                    event_id=eid,
                    label="correction",
                    lesson="Validate response codes in Go HTTP clients",
                    languages=["go"],
                    paths_list=["pkg/client.go"],
                    labeled_at="2026-12-19T10:00:00Z",
                )
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_stageb_mixed_ref",
                stage="synthesize",
                prompt_version="synthesize_v1",
                submitted_at="2026-12-20T09:00:00Z",
                requests={
                    "s-ref": ["ev-9400000000000001", "ev-9400000000000002"],
                    "s-can": ["ev-9400000000000003", "ev-9400000000000004"],
                },
            )
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.batches["msgbatch_stageb_mixed_ref"] = _make_batch(
                "msgbatch_stageb_mixed_ref",
                processing_status="ended",
                created_at=datetime(2026, 12, 20, 9, 0, tzinfo=UTC),
                results_url="https://api.anthropic.com/v1/messages/batches/msgbatch_stageb_mixed_ref/results",
            )
            fake_client.messages.batches.results_map["msgbatch_stageb_mixed_ref"] = [
                _build_individual_response(
                    "s-ref",
                    stop_reason="refusal",
                    blocks=[{"type": "text", "payload": {"rules": []}}],
                ),
                _build_individual_response("s-can", result_type="canceled"),
            ]

            summary = classify.collect_batches(
                conn,
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
            assert summary.batches_collected == 1
            assert summary.proposals_dropped == 1
            remaining_cids = {
                str(r["custom_id"])
                for r in conn.execute(
                    "SELECT custom_id FROM classify_requests "
                    "WHERE batch_id = 'msgbatch_stageb_mixed_ref'"
                ).fetchall()
            }
            assert remaining_cids == {"s-ref"}

            next_plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            queued_eids = {eid for _req, eids in next_plan.requests for eid in eids}
            assert queued_eids == {"ev-9400000000000003", "ev-9400000000000004"}
        finally:
            conn.close()

    @pytest.mark.parametrize("legacy_ids", [False, True])
    @pytest.mark.parametrize("result_type", ["canceled", "expired", "errored"])
    def test_stage_b_failed_bucket_retries_when_sibling_bucket_shares_events(
        self,
        legacy_ids: bool,
        result_type: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        fake_client = _FakeAnthropicClient()
        conn = db.connect()

        def _prepare() -> dict[str, str]:
            """Return {bucket language: custom_id} for the next plan."""
            plan = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            if plan.requests:
                classify._submit_batches(conn, fake_client, plan, classify.STAGE_B_PROMPT_VERSION)
            by_lang: dict[str, str] = {}
            for req, _eids in plan.requests:
                match = re.search(r"bucket=\S+:(\w+)>>>", json.dumps(req["params"]))
                assert match is not None
                by_lang[match.group(1)] = req["custom_id"]
            return by_lang

        def _collect(outcomes: dict[str, str]) -> None:
            (bid,) = classify._in_flight_batch_ids(conn, "synthesize")
            fake_client.messages.batches.batches[bid] = _make_batch(bid, created_at=now_dt)
            fake_client.messages.batches.results_map[bid] = [
                _build_individual_response(
                    cid,
                    result_type=outcome,
                    blocks=[{"type": "text", "payload": {"rules": []}}],
                )
                for cid, outcome in outcomes.items()
            ]
            summary = classify.collect_batches(
                conn, repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
            )
            assert summary.batches_collected == 1

        try:
            for idx in (1, 2):
                eid = f"ev-970000000000000{idx}"
                _insert_event(conn, event_id=eid, session_id=f"sess-shared-{idx}")
                _insert_label(conn, event_id=eid, languages=["python", "go"])

            first = _prepare()
            assert set(first) == {"python", "go"}
            if legacy_ids:
                # Batch submitted before custom_id carried the bucket key.
                with db.transaction(conn):
                    for lang, cid in first.items():
                        conn.execute(
                            "UPDATE classify_requests SET custom_id = ? WHERE custom_id = ?",
                            (f"s-legacy-{lang}", cid),
                        )
                first = {lang: f"s-legacy-{lang}" for lang in first}
            _collect({first["python"]: "succeeded", first["go"]: result_type})

            retry = _prepare()
            # Legacy rows cannot say which bucket failed, so both sharing buckets retry once.
            assert set(retry) == ({"python", "go"} if legacy_ids else {"go"})
            _collect(dict.fromkeys(retry.values(), "succeeded"))

            assert _prepare() == {}
        finally:
            conn.close()

    def test_acquire_classify_lock_contention_timeout_and_release(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        lock_path = store_dir / "classify.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (
                pytest.raises(classify.ClassifyError, match="Timed out waiting for classify lock"),
                classify._acquire_classify_lock(timeout=0.12),
            ):
                pass
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

        with classify._acquire_classify_lock(timeout=1.0):
            pass

        # Lock is released on context exit.
        verify_fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(verify_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(verify_fd, fcntl.LOCK_UN)
        finally:
            os.close(verify_fd)

    def test_submit_batches_sqlite_locked_retry_and_persistent_failure_log(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)

        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-9200000000000001",
                session_id="sess-lock-1",
                ts="2026-12-18T10:00:00Z",
            )
            plan = classify.prepare_label_requests(conn)
            assert len(plan.batches) == 1

            real_tx = db.transaction
            attempts = {"n": 0}

            def _flaky_tx(c: sqlite3.Connection) -> Any:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise sqlite3.OperationalError("database is locked")
                return real_tx(c)

            monkeypatch.setattr(db, "transaction", _flaky_tx)
            fake_client = _FakeAnthropicClient()
            fake_client.messages.batches.default_created_at = now_dt

            batch_ids = classify._submit_batches(
                conn,
                fake_client,
                plan,
                classify.STAGE_A_PROMPT_VERSION,
            )
            assert len(batch_ids) == 1
            assert sleeps == [classify._DB_RETRY_BACKOFFS[0]]
            row = conn.execute(
                "SELECT status FROM classify_batches WHERE batch_id = ?", (batch_ids[0],)
            ).fetchone()
            assert row is not None and row["status"] == "submitted"

            # Persistent busy error logs batch_id to stderr and propagates.
            sleeps.clear()

            def _always_busy(_c: sqlite3.Connection) -> Any:
                raise sqlite3.OperationalError("database is busy")

            monkeypatch.setattr(db, "transaction", _always_busy)
            capsys.readouterr()
            with pytest.raises(sqlite3.OperationalError, match="database is busy"):
                classify._submit_batches(
                    conn,
                    fake_client,
                    plan,
                    classify.STAGE_A_PROMPT_VERSION,
                )
            err_out = capsys.readouterr().err
            assert "batch_id=msgbatch_fake_0002" in err_out
            assert len(sleeps) == len(classify._DB_RETRY_BACKOFFS)
        finally:
            conn.close()

    def test_refresh_terminal_in_flight_error_and_confirm_guards(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(ingest, "run_ingest", lambda *_a, **_kw: 0)
        monkeypatch.setattr(record, "merge_check", lambda *_a, **_kw: 0)
        fake_client = _FakeAnthropicClient()
        fake_client.messages.batches.default_created_at = now_dt

        # 1. Nothing pending and 0 candidates -> new candidates: 0 (nothing to review)
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        assert "new candidates: 0 (nothing to review)" in capsys.readouterr().out

        # 2. --confirm label / --confirm synthesize when nothing pending -> ClassifyError
        with pytest.raises(classify.ClassifyError, match="no eligible label events pending"):
            classify.refresh(
                confirm="label",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )
        with pytest.raises(
            classify.ClassifyError, match="no qualifying synthesize buckets pending"
        ):
            classify.refresh(
                confirm="synthesize",
                repo_path=rules_repo.path,
                client=fake_client,
                now_fn=lambda: now_dt,
            )

        # 3. Existing candidate rule in repo -> pending candidates: 1 (0 new)
        cand = _make_rule_dict(
            "r-existing-pending-cand",
            status="candidate",
            statement="Check existing pending candidate reporting",
        )
        rules_repo.commit_file("rules/r-existing-pending-cand.yaml", _dump_yaml(cand))
        capsys.readouterr()
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 0
        )
        assert "pending candidates: 1 (0 new)" in capsys.readouterr().out

        # 4. Label batch in flight -> --confirm label refused
        conn = db.connect()
        try:
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_lbl_inflight",
                stage="label",
                prompt_version="label_v1",
                submitted_at="2026-12-20T11:00:00Z",
                requests={"a-1": ["ev-9300000000000001"]},
            )
            fake_client.messages.batches.batches["msgbatch_lbl_inflight"] = _make_batch(
                "msgbatch_lbl_inflight",
                processing_status="in_progress",
                created_at=datetime(2026, 12, 20, 11, 0, tzinfo=UTC),
            )
            with pytest.raises(classify.ClassifyError, match="label batch still in flight"):
                classify.refresh(
                    confirm="label",
                    repo_path=rules_repo.path,
                    client=fake_client,
                    now_fn=lambda: now_dt,
                )

            # Switch to synthesize batch in flight -> reports synthesize in flight & refuses confirm
            with db.transaction(conn):
                conn.execute(
                    "UPDATE classify_batches SET status = 'collected' "
                    "WHERE batch_id = 'msgbatch_lbl_inflight'"
                )
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_syn_inflight",
                stage="synthesize",
                prompt_version="synthesize_v1",
                submitted_at="2026-12-20T11:30:00Z",
                requests={"s-1": ["ev-9300000000000001"]},
            )
            fake_client.messages.batches.batches["msgbatch_syn_inflight"] = _make_batch(
                "msgbatch_syn_inflight",
                processing_status="in_progress",
                created_at=datetime(2026, 12, 20, 11, 30, tzinfo=UTC),
            )
            capsys.readouterr()
            assert (
                classify.refresh(
                    repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
                )
                == 0
            )
            assert "synthesize in flight" in capsys.readouterr().out
            with pytest.raises(classify.ClassifyError, match="synthesize batch still in flight"):
                classify.refresh(
                    confirm="synthesize",
                    repo_path=rules_repo.path,
                    client=fake_client,
                    now_fn=lambda: now_dt,
                )
        finally:
            conn.close()

        # 5. uncommitted_error from collect_batches -> refresh returns 1
        monkeypatch.setattr(
            classify,
            "collect_batches",
            lambda *_a, **_kw: classify.CollectSummary(uncommitted_error=True),
        )
        assert (
            classify.refresh(repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt)
            == 1
        )

    def test_stage_a_splits_chunks_by_char_budget(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        monkeypatch.setattr(classify, "STAGE_A_MAX_REQUEST_CHARS", 500)
        conn = db.connect()
        try:
            for idx in range(3):
                _insert_event(
                    conn,
                    event_id=f"ev-950000000000000{idx}",
                    session_id=f"sess-big-{idx}",
                    text=("Validate all schema fields carefully. " * 8),
                    ts=f"2026-12-1{idx + 1}T10:00:00Z",
                )
            plan = classify.prepare_label_requests(conn)
            assert plan.item_count == 3
            assert len(plan.requests) == 3
        finally:
            conn.close()

    def test_stage_b_unclustered_overflow_and_per_event_relabel_freshness(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        monkeypatch.setattr(classify, "STAGE_B_CHUNK_SIZE", 2)
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        conn = db.connect()
        try:
            # Cluster A has 2 events, Cluster B has 1 event (chunk 0 gets 1 from A + 1 from B;
            # chunk 1 has 1 single-cluster overflow from A), plus 1 unclustered event.
            _insert_event(
                conn,
                event_id="ev-9600000000000001",
                session_id="sess-ov-a",
                pr_url=None,
                ts="2026-12-18T10:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-9600000000000002",
                session_id="sess-ov-b",
                pr_url=None,
                ts="2026-12-17T10:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-9600000000000003",
                session_id="sess-ov-a",
                pr_url=None,
                ts="2026-12-16T10:00:00Z",
            )
            _insert_event(
                conn,
                event_id="ev-9600000000000004",
                session_id=None,
                pr_url=None,
                ts="2026-12-19T10:00:00Z",
            )
            for eid in (
                "ev-9600000000000001",
                "ev-9600000000000002",
                "ev-9600000000000003",
                "ev-9600000000000004",
            ):
                _insert_label(
                    conn,
                    event_id=eid,
                    label="correction",
                    lesson="Check timeout handling on outbound requests",
                    languages=["python"],
                    labeled_at="2026-12-19T10:00:00Z",
                )

            # First prepare emits only the 2-cluster chunk (ev-1 + ev-2).
            plan1 = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert len(plan1.requests) == 1
            assert set(plan1.requests[0][1]) == {"ev-9600000000000001", "ev-9600000000000002"}

            # Mark chunk 0 as collected at 2026-12-20T09:00:00Z (and ev-2 also in a newer batch).
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_ov_1",
                stage="synthesize",
                prompt_version="synthesize_v1",
                status="collected",
                submitted_at="2026-12-20T09:00:00Z",
                requests={"s-ov1": ["ev-9600000000000001", "ev-9600000000000002"]},
            )
            _insert_batch_and_requests(
                conn,
                batch_id="msgbatch_ov_2",
                stage="synthesize",
                prompt_version="synthesize_v1",
                status="collected",
                submitted_at="2026-12-20T11:00:00Z",
                requests={"s-ov2": ["ev-9600000000000002"]},
            )

            # Unclustered ev-4 and single-cluster overflow ev-3 must NOT trigger re-billing.
            plan2 = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert plan2.requests == []

            # Relabeling ev-1 at 10:00Z (> its own 09:00Z, even though < ev-2's 11:00Z) triggers
            # re-synthesis!
            _insert_label(
                conn,
                event_id="ev-9600000000000001",
                label="correction",
                lesson="Updated lesson after relabel",
                languages=["python"],
                prompt_version="label_v2",
                labeled_at="2026-12-20T10:00:00Z",
            )
            plan3 = classify.prepare_synthesize_requests(
                conn, repo_path=rules_repo.path, now_fn=lambda: now_dt
            )
            assert len(plan3.requests) == 1
        finally:
            conn.close()

    def test_existing_rule_index_worktree_candidate_count_and_remote_fetch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        store_dir = _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        cand = _make_rule_dict(
            "r-local-promoted",
            status="candidate",
            statement="Check local promotion candidate count",
        )
        rules_repo.commit_file("rules/r-local-promoted.yaml", _dump_yaml(cand), push=True)
        idx1 = classify._load_existing_rule_index(rules_repo.path)
        assert idx1.candidate_count == 1

        # Promote to active locally without pushing: worktree candidate_count must drop to 0.
        active = _make_rule_dict(
            "r-local-promoted",
            status="active",
            statement="Check local promotion candidate count",
        )
        rules_repo.commit_file("rules/r-local-promoted.yaml", _dump_yaml(active), push=False)
        idx2 = classify._load_existing_rule_index(rules_repo.path)
        assert idx2.candidate_count == 0

        # Push a remote-only candidate from a second clone; fetch=False misses it while
        # fetch=True picks up its rule ID, cited evidence, and candidate_count.
        clone2 = tmp_path / "clone2"
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "clone", str(rules_repo.origin), str(clone2)],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(clone2), "config", "user.email", "t@e"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(clone2), "config", "user.name", "T"],
            check=True,
            capture_output=True,
            text=True,
        )
        remote_cand = _make_rule_dict(
            "r-remote-only",
            status="candidate",
            statement="Verify remote candidate visibility across clones",
            evidence_ids=("ev-9700000000000001",),
        )
        (clone2 / "rules" / "r-remote-only.yaml").write_text(
            _dump_yaml(remote_cand), encoding="utf-8"
        )
        subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(clone2),
                "add",
                "rules/r-remote-only.yaml",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(clone2), "commit", "-m", "remote cand"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(clone2), "push", "origin", "main"],
            check=True,
            capture_output=True,
            text=True,
        )

        idx_no_fetch = classify._load_existing_rule_index(rules_repo.path, fetch=False)
        assert "r-remote-only" not in idx_no_fetch.existing_ids
        assert idx_no_fetch.candidate_count == 0

        stamp = rules._get_fetch_stamp_path(rules_repo.path.resolve(), store_dir)
        if stamp is not None and stamp.exists():
            stamp.unlink()
        idx_fetched = classify._load_existing_rule_index(rules_repo.path, fetch=True)
        assert "r-remote-only" in idx_fetched.existing_ids
        assert "ev-9700000000000001" in {eid for _rule_id, eid in idx_fetched.citations}
        assert idx_fetched.candidate_count == 1

    def test_refresh_persists_skipped_labels_when_all_events_dropped_by_redaction(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules_repo: RulesRepo,
    ) -> None:
        _set_env(monkeypatch, tmp_path, rules_repo, config_text=_priced_config())
        now_dt = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        monkeypatch.setattr(ingest, "run_ingest", lambda *_a, **_kw: 0)
        monkeypatch.setattr(record, "merge_check", lambda *_a, **_kw: 0)
        fake_client = _FakeAnthropicClient()
        conn = db.connect()
        try:
            _insert_event(
                conn,
                event_id="ev-9800000000000001",
                session_id="sess-drop-only",
                text=f"please use {_synthetic_high_entropy_token()} here",
                ts="2026-12-19T10:00:00Z",
            )
            assert (
                classify.refresh(
                    repo_path=rules_repo.path, client=fake_client, now_fn=lambda: now_dt
                )
                == 0
            )
            lbl = conn.execute(
                "SELECT label FROM event_labels WHERE event_id = 'ev-9800000000000001'"
            ).fetchone()
            assert lbl is not None and lbl["label"] == "skipped"
        finally:
            conn.close()
