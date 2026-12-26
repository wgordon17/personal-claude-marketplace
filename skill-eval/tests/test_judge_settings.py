"""Tests for endpoint selection and the judge's requests, against a local fake server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from skill_eval.settings import (
    DEFAULT_MODEL,
    GATEWAY_PLACEHOLDER_KEY,
    EvalSettings,
    SettingsError,
    load_settings,
)

GATEWAY = {"SKILL_EVAL_BACKEND": "gateway", "SKILL_EVAL_MODEL": "direct-200-claude-sonnet-4-6"}


class ReasonScore(BaseModel):
    reason: str
    score: float


class TestLoadSettings:
    def test_backend_is_required(self):
        with pytest.raises(SettingsError, match="SKILL_EVAL_BACKEND"):
            load_settings({})

    def test_unknown_backend_rejected(self):
        with pytest.raises(SettingsError, match="openai"):
            load_settings({"SKILL_EVAL_BACKEND": "openai"})

    def test_gateway_defaults(self):
        settings = load_settings(GATEWAY)
        assert settings.base_url == "http://127.0.0.1:8080/anthropic"
        assert settings.base_model == "claude-sonnet-4-6"
        assert settings.step_budget_usd == 5

    @pytest.mark.parametrize(
        "model",
        [
            "direct-200-claude-sonnet-5-5",
            "direct-40-claude-haiku-5-5",
            "anthropic-200/claude-opus-5-5",
            "anthropic-40/claude-sonnet-4-6",
        ],
    )
    def test_pinned_routes_accepted(self, model):
        assert load_settings({**GATEWAY, "SKILL_EVAL_MODEL": model}).model == model

    @pytest.mark.parametrize(
        "model",
        [
            "",
            "claude-sonnet-4-6",  # served by Gemini
            "direct-claude-sonnet-4-6",  # burns down across accounts
            "DIRECT-200-claude-sonnet-4-6",
            "enmaas-claude-sonnet-5",
            "anthropic/claude-sonnet-5",
            "direct-200-claude-",
            "direct-200-gemini-4-neon",
        ],
    )
    def test_other_gateway_routes_rejected(self, model):
        with pytest.raises(SettingsError, match="pinned route"):
            load_settings({**GATEWAY, "SKILL_EVAL_MODEL": model})

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.example.com",
            "http://127.0.0.1.example.com:8080",
            "http://someuser@127.0.0.1:8080",
            "ftp://127.0.0.1",
            "127.0.0.1:8080",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1:0",
            "http://127.0.0.1:8080/?x=1",
            "http://127.0.0.1:8080/#x",
        ],
    )
    def test_gateway_url_must_be_loopback(self, url):
        with pytest.raises(SettingsError, match="loopback") as exc:
            load_settings({**GATEWAY, "SKILL_EVAL_BASE_URL": url})
        assert "someuser" not in str(exc.value)

    def test_direct_backends_need_credentials(self):
        with pytest.raises(SettingsError, match="ANTHROPIC_API_KEY"):
            load_settings({"SKILL_EVAL_BACKEND": "anthropic"})
        with pytest.raises(SettingsError, match="ANTHROPIC_VERTEX_PROJECT_ID"):
            load_settings({"SKILL_EVAL_BACKEND": "vertex"})

    def test_direct_backend_defaults_and_limits(self):
        env = {"SKILL_EVAL_BACKEND": "anthropic", "ANTHROPIC_API_KEY": "k"}
        assert load_settings(env).model == DEFAULT_MODEL
        with pytest.raises(SettingsError, match="only applies to the gateway"):
            load_settings({**env, "SKILL_EVAL_BASE_URL": "http://127.0.0.1:8080"})
        with pytest.raises(SettingsError, match="claude-"):
            load_settings({**env, "SKILL_EVAL_MODEL": "gpt-6-luna"})

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://localhost:8080/", "http://localhost:8080"),
            ("http://127.0.0.1:8080/anthropic/", "http://127.0.0.1:8080/anthropic"),
            ("https://127.0.0.1", "https://127.0.0.1"),
            ("http://[::1]:8080", "http://[::1]:8080"),
        ],
    )
    def test_loopback_urls_accepted(self, url, expected):
        assert load_settings({**GATEWAY, "SKILL_EVAL_BASE_URL": url}).base_url == expected

    @pytest.mark.parametrize("budget", ["0", "-1", "nan", "inf", "five"])
    def test_bad_budget_rejected(self, budget):
        with pytest.raises(SettingsError, match="BUDGET"):
            load_settings({**GATEWAY, "SKILL_EVAL_STEP_BUDGET_USD": budget})


class TestWorkDir:
    def test_default_and_override(self, tmp_path):
        from skill_eval.settings import work_dir

        assert work_dir({"XDG_CACHE_HOME": str(tmp_path)}) == (tmp_path / "skill-eval").resolve()
        override = {"XDG_CACHE_HOME": "/unused", "SKILL_EVAL_WORK_DIR": str(tmp_path / "w")}
        assert work_dir(override) == (tmp_path / "w").resolve()

    def test_relative_path_rejected(self):
        from skill_eval.settings import work_dir

        with pytest.raises(SettingsError, match="absolute"):
            work_dir({"SKILL_EVAL_WORK_DIR": "hack"})

    def test_folder_below_a_claude_md_rejected(self, tmp_path):
        """claude loads CLAUDE.md from every parent folder, which would skew all trials."""
        from skill_eval.settings import work_dir

        (tmp_path / "CLAUDE.md").write_text("# rules\n")
        with pytest.raises(SettingsError, match="loaded into every trial"):
            work_dir({"SKILL_EVAL_WORK_DIR": str(tmp_path / "a" / "b")})


class TestExpectedModel:
    @pytest.mark.parametrize(
        ("served", "expected"),
        [
            ("claude-sonnet-4-6", True),
            ("direct-200-claude-sonnet-4-6", True),
            ("claude-sonnet-4-6-20260217", True),
            ("claude-sonnet-4-6@20260217", True),
            ("claude-sonnet-4-60", False),
            ("claude-sonnet-4-6-mini", False),
            ("gemini-helium", False),
        ],
    )
    def test_is_expected_model(self, served, expected):
        assert load_settings(GATEWAY).is_expected_model(served) is expected


class TestClaudeCliEnv:
    def test_gateway_never_forwards_a_real_key(self):
        env = load_settings(GATEWAY).claude_cli_env({"ANTHROPIC_API_KEY": "real-key"})
        assert env["ANTHROPIC_API_KEY"] == GATEWAY_PLACEHOLDER_KEY
        assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080/anthropic"
        assert "127.0.0.1" in env["NO_PROXY"]

    def test_every_model_alias_is_pinned(self):
        env = load_settings(GATEWAY).claude_cli_env({})
        for name in (
            "ANTHROPIC_DEFAULT_FABLE_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        ):
            assert env[name] == "direct-200-claude-sonnet-4-6"

    def test_cli_settings_repeat_the_route_without_real_credentials(self):
        gateway = json.loads(load_settings(GATEWAY).claude_cli_settings())["env"]
        assert gateway["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080/anthropic"
        assert gateway["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "direct-200-claude-sonnet-4-6"
        assert gateway["CLAUDE_CODE_USE_VERTEX"] == ""
        # Room for swarm, whose instructions alone take about 190,000 tokens.
        assert int(gateway["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) >= 400_000
        direct = json.loads(EvalSettings("anthropic", DEFAULT_MODEL).claude_cli_settings())["env"]
        assert direct["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
        assert "ANTHROPIC_API_KEY" not in direct

    def test_direct_backends_forward_only_their_own_credentials(self):
        environ = {"ANTHROPIC_API_KEY": "k", "ANTHROPIC_VERTEX_PROJECT_ID": "p"}
        direct = EvalSettings("anthropic", DEFAULT_MODEL).claude_cli_env(environ)
        vertex = EvalSettings("vertex", DEFAULT_MODEL).claude_cli_env(environ)
        assert direct["ANTHROPIC_API_KEY"] == "k"
        assert "ANTHROPIC_VERTEX_PROJECT_ID" not in direct
        assert vertex["ANTHROPIC_VERTEX_PROJECT_ID"] == "p"
        assert vertex["CLAUDE_CODE_USE_VERTEX"] == "1"
        assert vertex["CLOUD_ML_REGION"] == "global"
        assert "ANTHROPIC_API_KEY" not in vertex


@pytest.fixture
def fake_api(monkeypatch):
    """A local Messages API. Set .reply fields to change what it returns."""

    class Fake:
        requests: list[dict] = []
        status = 200
        reply = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": '{"reason": "ok", "score": 7}'}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    fake = Fake()
    fake.requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            fake.requests.append(
                {"path": self.path, "body": json.loads(body), "headers": str(self.headers)}
            )
            payload = json.dumps(fake.reply).encode()
            self.send_response(fake.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("SKILL_EVAL_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    # A proxy that would break the request if the judge honoured it.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    yield fake
    server.shutdown()
    server.server_close()


class TestJudgeRequests:
    def test_scoring_uses_structured_output(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        result = ClaudeJudge(k_samples=1).generate("prompt", schema=ReasonScore)

        assert result == ReasonScore(reason="ok", score=7)
        request = fake_api.requests[0]
        assert request["path"] == "/v1/messages"
        assert request["body"]["model"] == "direct-200-claude-sonnet-4-6"
        assert request["body"]["output_config"]["format"]["type"] == "json_schema"
        # Current models reject both of these.
        assert "temperature" not in request["body"]
        assert "tool_choice" not in request["body"]

    def test_gateway_never_receives_real_credentials(self, fake_api, monkeypatch):
        from skill_eval.judge import ClaudeJudge

        monkeypatch.setenv("ANTHROPIC_API_KEY", "real-key")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "real-token")
        ClaudeJudge(k_samples=1).generate("prompt", schema=ReasonScore)

        headers = fake_api.requests[0]["headers"]
        assert GATEWAY_PLACEHOLDER_KEY in headers
        assert "real-" not in headers

    def test_preflight_makes_one_call(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {**fake_api.reply, "content": [{"type": "text", "text": '{"ok": true}'}]}
        ClaudeJudge().preflight()
        assert len(fake_api.requests) == 1

    def test_api_error_is_reported(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        fake_api.status = 400
        fake_api.reply = {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "credit balance is too low"},
        }
        with pytest.raises(RuntimeError, match="refused.*credit balance"):
            ClaudeJudge().preflight()

    def _fail(self, fake_api, status, kind, message):
        fake_api.status = status
        fake_api.reply = {"type": "error", "error": {"type": kind, "message": message}}

    def test_account_failure_stops_all_later_calls(self, fake_api):
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import AccountError

        self._fail(fake_api, 402, "billing_error", f"billing issue {'-'.join(['sk', 'x' * 20])}")
        judge = ClaudeJudge(k_samples=3)
        with pytest.raises(AccountError, match="402") as exc:
            judge.generate("prompt", schema=ReasonScore)
        assert "x" * 20 not in str(exc.value)
        sent = len(fake_api.requests)
        assert sent <= 3
        with pytest.raises(AccountError):
            judge.generate("prompt")
        assert len(fake_api.requests) == sent
        assert judge.spend.spent_usd == 0

    def test_one_refused_sample_is_not_averaged_away(self, fake_api):
        """The other samples may still succeed, but the run cannot continue."""
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import AccountError

        judge = ClaudeJudge(k_samples=2)
        real, calls = judge._send, iter([None, AccountError("no credit")])

        def send(*args):
            if error := next(calls):
                raise error
            return real(*args)

        judge._send = send
        with pytest.raises(AccountError):
            judge.generate("prompt", schema=ReasonScore)

    def test_spend_cap_is_recognised_by_its_code(self, fake_api):
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import AccountError

        self._fail(fake_api, 429, "rate_limit_error", "reworded")
        fake_api.reply["error"]["details"] = {"error_code": "enforced_spend_limit_reached"}
        with pytest.raises(AccountError):
            ClaudeJudge(k_samples=1).generate("prompt")
        assert len(fake_api.requests) == 1

    def test_timed_out_call_is_charged_in_full(self, fake_api):
        from unittest.mock import MagicMock

        import anthropic
        import httpx2
        from google.auth.exceptions import TransportError
        from skill_eval.judge import ClaudeJudge

        request = httpx2.Request("POST", "http://127.0.0.1:1")
        refused = anthropic.APIConnectionError(request=request)
        refused.__cause__ = httpx2.ConnectError("refused")
        no_token = anthropic.APIConnectionError(request=request)
        no_token.__cause__ = TransportError("Google is unreachable")
        full = 128_000 * 15 / 1e6
        for error, usd, calls in (
            (refused, 0, 3),
            (no_token, 0, 3),
            (anthropic.APIConnectionError(request=request), full, 1),  # dropped later on
            (anthropic.APITimeoutError(request=request), full, 1),
        ):
            judge = ClaudeJudge()
            judge.client = MagicMock()
            judge.client.messages.create.side_effect = error
            with (
                patch("skill_eval.judge._retry_delay", return_value=0),
                pytest.raises(RuntimeError),
            ):
                judge.generate("prompt")
            assert judge.spend.spent_usd == pytest.approx(usd, abs=0.001)
            assert judge.client.messages.create.call_count == calls

    @pytest.mark.parametrize("status", [408, 504])
    def test_timeout_reported_by_the_server_is_charged_in_full(self, fake_api, status):
        """The gateway answers 504 when the model outlasts its own timeout."""
        from skill_eval.judge import ClaudeJudge

        self._fail(fake_api, status, "timeout_error", "timed out")
        judge = ClaudeJudge(k_samples=1)
        with pytest.raises(RuntimeError):
            judge.generate("prompt")
        assert len(fake_api.requests) == 1
        assert judge.spend.spent_usd == pytest.approx(128_000 * 15 / 1e6, abs=0.001)

    def test_first_reason_to_stop_is_the_one_reported(self, fake_api):
        """A call that waited for room must not blame the limit for a refused credential."""
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import AccountError, SpendTracker

        judge = ClaudeJudge(k_samples=1, spend=SpendTracker(1))
        refusal = AccountError("no credit")

        def refuse(*args):
            judge._refuse_later_calls(refusal)
            return 1000  # does not fit under the limit

        with (
            patch("skill_eval.judge.max_call_usd", side_effect=refuse),
            pytest.raises(AccountError, match="no credit"),
        ):
            judge.generate("prompt")

    def test_stop_ends_a_retry_wait(self, fake_api):
        """An interrupt must not sit out a long retry-after, or resend the call."""
        import threading
        import time

        from skill_eval.judge import ClaudeJudge
        from skill_eval.settings import StopRunError

        self._fail(fake_api, 429, "rate_limit_error", "slow down")
        judge = ClaudeJudge(k_samples=1)
        with patch("skill_eval.judge._retry_delay", return_value=60):
            threading.Timer(0.2, judge.stop, ["interrupted"]).start()
            started = time.monotonic()
            with pytest.raises(StopRunError, match="interrupted"):
                judge.generate("prompt")
        assert time.monotonic() - started < 10
        assert len(fake_api.requests) == 1

    def test_sdk_does_not_retry_on_its_own(self, fake_api):
        """Its retries of a timed-out call would not count towards the limit."""
        from skill_eval.judge import ClaudeJudge

        assert ClaudeJudge().client.max_retries == 0
        assert ClaudeJudge(EvalSettings("anthropic", DEFAULT_MODEL)).client.max_retries == 0

    def test_refused_connection_is_recognised(self, monkeypatch):
        """Through the real SDK: port 1 refuses, so nothing was billed."""
        from skill_eval.judge import ClaudeJudge

        judge = ClaudeJudge(k_samples=1)
        with (
            patch("skill_eval.judge._retry_delay", return_value=0) as delay,
            pytest.raises(RuntimeError),
        ):
            judge.generate("prompt")
        assert delay.call_count == 2
        assert judge.spend.spent_usd == 0

    @pytest.mark.parametrize(
        ("header", "low", "high"), [("7", 7, 7), ("3600", 1, 2), ("soon", 1, 2), (None, 1, 2)]
    )
    def test_retry_waits_as_long_as_asked(self, header, low, high):
        import anthropic
        import httpx2
        from skill_eval.judge import _retry_delay

        response = httpx2.Response(
            429,
            headers={"retry-after": header} if header else {},
            request=httpx2.Request("POST", "http://127.0.0.1:1"),
        )
        error = anthropic.RateLimitError("429", response=response, body=None)
        assert low <= _retry_delay(error, 1) <= high

    def test_answer_without_usage_counts_in_full(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {k: v for k, v in fake_api.reply.items() if k != "usage"}
        judge = ClaudeJudge(k_samples=1)
        judge.generate("prompt", schema=ReasonScore)
        assert judge.spend.spent_usd > 0.2

    def test_long_prompt_that_cannot_fit_is_not_sent(self, fake_api):
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import SpendLimitError, SpendTracker

        judge = ClaudeJudge(k_samples=1, spend=SpendTracker(1))
        with pytest.raises(SpendLimitError):
            judge.generate("x" * 1_000_000, schema=ReasonScore)
        assert fake_api.requests == []

    def test_rate_limit_is_not_an_account_failure(self, fake_api):
        from skill_eval.judge import ClaudeJudge
        from skill_eval.settings import StopRunError

        self._fail(fake_api, 429, "rate_limit_error", "slow down")
        with (
            patch("skill_eval.judge._retry_delay", return_value=0) as delay,
            pytest.raises(RuntimeError, match="Judge call failed") as exc,
        ):
            ClaudeJudge(k_samples=1).generate("prompt")
        assert not isinstance(exc.value, StopRunError)
        assert delay.call_count == 2
        assert len(fake_api.requests) == 3

    @pytest.mark.parametrize("retryable", [False, True])
    def test_refused_google_credential_is_an_account_failure(self, fake_api, retryable):
        from unittest.mock import MagicMock

        from google.auth.exceptions import RefreshError
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import AccountError

        judge = ClaudeJudge(k_samples=1)
        judge.client = MagicMock()
        judge.client.messages.create.side_effect = RefreshError("expired", retryable=retryable)
        with pytest.raises(RuntimeError) as exc:
            judge.generate("prompt")
        assert isinstance(exc.value, AccountError) is not retryable

    def test_cost_comes_from_the_reported_usage(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        usage = {
            "input_tokens": 50_000,
            "cache_creation_input_tokens": 30_000,
            "cache_read_input_tokens": 20_000,
            "output_tokens": 10_000,
        }
        fake_api.reply = {**fake_api.reply, "usage": usage}
        judge = ClaudeJudge(k_samples=2)
        judge.generate("prompt", schema=ReasonScore)
        assert judge.spend.spent_usd == pytest.approx(2 * (0.30 + 0.15))

    def test_answer_that_breaks_the_schema_is_charged(self, fake_api):
        """It was generated, so it was billed, but the SDK does not pass on its usage."""
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {**fake_api.reply, "content": [{"type": "text", "text": '{"reas'}]}
        judge = ClaudeJudge(k_samples=1)
        with pytest.raises(RuntimeError, match="Judge call failed"):
            judge.generate("prompt", schema=ReasonScore)
        assert judge.spend.spent_usd == pytest.approx(16_384 * 15 / 1e6, abs=0.001)

    def test_spend_limit_stops_all_later_calls(self, fake_api):
        from skill_eval.judge import ClaudeJudge
        from skill_eval.limits import SpendLimitError, SpendTracker

        usage = {"input_tokens": 0, "output_tokens": 10_000}  # $0.15
        fake_api.reply = {**fake_api.reply, "usage": usage}
        judge = ClaudeJudge(k_samples=5, spend=SpendTracker(0.5))
        with pytest.raises(SpendLimitError):
            for _ in range(5):
                judge.generate("prompt", schema=ReasonScore)
        assert len(fake_api.requests) == 2  # $0.30 spent; a third could cost $0.25 more
        assert judge.spend.spent_usd <= 0.5
        with pytest.raises(SpendLimitError):
            judge.generate("prompt", schema=ReasonScore)
        assert len(fake_api.requests) == 2

    def test_wrong_model_stops_all_later_calls(self, fake_api):
        """One bad answer must not be retried or averaged around at the user's expense."""
        from skill_eval.judge import ClaudeJudge, WrongModelError

        fake_api.reply = {**fake_api.reply, "model": "gemini-helium"}
        judge = ClaudeJudge(k_samples=3)
        with pytest.raises(WrongModelError):
            judge.generate("prompt", schema=ReasonScore)
        billed = len(fake_api.requests)
        assert billed <= 3

        with pytest.raises(WrongModelError):
            judge.generate("prompt", schema=ReasonScore)
        assert len(fake_api.requests) == billed

    def test_execution_returns_text(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {
            **fake_api.reply,
            "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "s"},
                {"type": "text", "text": "the answer"},
            ],
        }
        assert ClaudeJudge().generate("prompt") == "the answer"

    @pytest.mark.parametrize("schema", [None, ReasonScore])
    def test_substituted_model_rejected(self, fake_api, schema):
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {**fake_api.reply, "model": "gemini-helium"}
        with pytest.raises(RuntimeError, match="gemini-helium answered"):
            ClaudeJudge(k_samples=1).generate("prompt", schema=schema)

    def test_missing_score_is_an_error(self, fake_api):
        from skill_eval.judge import ClaudeJudge

        fake_api.reply = {**fake_api.reply, "content": [], "stop_reason": "refusal"}
        with pytest.raises(RuntimeError, match="refusal"):
            ClaudeJudge(k_samples=1).generate("prompt", schema=ReasonScore)

    def test_anthropic_client_settings(self, monkeypatch):
        from skill_eval.judge import ClaudeJudge

        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")
        client = ClaudeJudge(EvalSettings("anthropic", DEFAULT_MODEL)).client
        assert str(client.base_url).rstrip("/") == "https://api.anthropic.com"
        assert client.api_key == "fake"

    def test_vertex_client_settings(self, monkeypatch):
        from skill_eval.judge import ClaudeJudge

        monkeypatch.setenv("SKILL_EVAL_BACKEND", "vertex")
        monkeypatch.setenv("SKILL_EVAL_MODEL", "claude-sonnet-4-6")
        monkeypatch.delenv("SKILL_EVAL_BASE_URL")
        monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "test-project")
        for region, expected in ((None, "global"), ("us-central1", "us-central1")):
            if region:
                monkeypatch.setenv("CLOUD_ML_REGION", region)
            with patch("skill_eval.judge.anthropic.AnthropicVertex") as client:
                ClaudeJudge()
            client.assert_called_once_with(
                project_id="test-project", region=expected, timeout=600.0, max_retries=0
            )
