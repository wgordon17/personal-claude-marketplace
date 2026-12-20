"""Unit and integration tests for review_rules.classify and /rules-refresh."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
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


class TestSchemaContract:
    def test_schema_contract_transform_and_forbidden_params(self) -> None:
        assert anthropic.transform_schema(classify.STAGE_A_SCHEMA) == classify.STAGE_A_SCHEMA
        assert anthropic.transform_schema(classify.STAGE_B_SCHEMA) == classify.STAGE_B_SCHEMA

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
