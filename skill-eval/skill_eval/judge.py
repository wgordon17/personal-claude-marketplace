"""Claude judge adapter for DeepEval skill evaluation.

The endpoint and model come from skill_eval.settings.

Multi-trial averaging (K-trial):
  When k_samples > 1 and a schema is requested (the GEval scoring path),
  the judge runs K independent calls **concurrently** via ThreadPoolExecutor
  and averages the numeric scores. This produces continuous values from
  discrete integer outputs, matching the G-Eval paper's Monte Carlo approach
  for models without logprob access (Claude does not expose logprobs). The
  samples differ because the API samples by default; it takes no temperature.

  Skill execution calls (schema=None) always use a single call.
"""

import asyncio
import logging
import os
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic
import httpx2
from deepeval.models.base_model import DeepEvalBaseLLM
from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel

from skill_eval.limits import (
    AccountError,
    Charge,
    SpendLimitError,
    SpendTracker,
    is_account_failure,
    max_call_usd,
    token_cost_usd,
)
from skill_eval.runner import redact
from skill_eval.settings import (
    ANTHROPIC_URL,
    GATEWAY_PLACEHOLDER_KEY,
    EvalSettings,
    StopRunError,
    WrongModelError,
    load_settings,
)

logger = logging.getLogger(__name__)

MAX_TOKENS_EXECUTE = 128000  # Set high to avoid truncation; API caps at model's actual limit.
# ReasonScore JSON is small, but models that think by default spend this budget on it too.
MAX_TOKENS_SCORE = 16384
_TIMEOUT_SECONDS = 600.0
_MAX_ATTEMPTS = 3

# Default for multi-trial averaging.
DEFAULT_K_SAMPLES = 5


def _is_refusal(error: anthropic.APIStatusError) -> bool:
    return is_account_failure(error.status_code, error.api_message or "", error.error_code)


def _is_unbilled(error: Exception) -> bool:
    """True if the call cannot have produced an answer.

    A timeout on either side, a dropped connection, or an answer that breaks the schema
    may have.
    """
    if isinstance(error, anthropic.APIConnectionError):
        # Never connected to the endpoint, or to Google for an access token.
        return isinstance(error.__cause__, (httpx2.ConnectError, GoogleAuthError))
    if isinstance(error, anthropic.APIStatusError):
        return error.status_code not in (408, 504)
    return isinstance(error, GoogleAuthError)


def _is_temporary(error: Exception) -> bool:
    """True if an unbilled call is worth repeating."""
    if not isinstance(error, anthropic.APIStatusError):
        return isinstance(error, anthropic.APIConnectionError)
    if _is_refusal(error) or error.response.headers.get("x-should-retry") == "false":
        return False
    return error.status_code in (409, 429) or error.status_code >= 500


def _retry_delay(error: Exception, attempt: int) -> float:
    """Seconds to wait: what the API asks for, up to a minute, or a growing delay."""
    if isinstance(error, anthropic.APIStatusError):
        try:
            asked = float(error.response.headers.get("retry-after", ""))
        except ValueError:
            asked = 0
        if 0 < asked <= 60:
            return asked
    return 2**attempt * random.uniform(0.5, 1)


class _Ping(BaseModel):
    ok: bool


def _build_client(settings: EvalSettings) -> anthropic.Anthropic | anthropic.AnthropicVertex:
    if settings.backend == "vertex":
        return anthropic.AnthropicVertex(
            project_id=os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", ""),
            region=os.environ.get("CLOUD_ML_REGION") or "global",
            timeout=_TIMEOUT_SECONDS,
            max_retries=0,
        )
    if settings.backend == "gateway":
        return anthropic.Anthropic(
            api_key=GATEWAY_PLACEHOLDER_KEY,
            base_url=settings.base_url,
            timeout=_TIMEOUT_SECONDS,
            max_retries=0,
            # Loopback traffic must not go through an HTTP_PROXY from the environment.
            http_client=anthropic.DefaultHttpxClient(trust_env=False),
        )
    return anthropic.Anthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY"),
        base_url=ANTHROPIC_URL,
        timeout=_TIMEOUT_SECONDS,
        max_retries=0,
    )


class ClaudeJudge(DeepEvalBaseLLM):
    """DeepEval-compatible LLM judge backed by a Claude model.

    Args:
        settings: Endpoint and model. Read from the environment when omitted.
        k_samples: Number of independent scoring calls to average per evaluation.
            Only applies when schema is provided (GEval scoring path). Default 5.
            Set to 1 to disable multi-trial averaging.
        spend: Tracks what the calls cost. Without one, nothing limits them.
    """

    def __init__(
        self,
        settings: EvalSettings | None = None,
        k_samples: int = DEFAULT_K_SAMPLES,
        spend: SpendTracker | None = None,
    ) -> None:
        self.settings = settings or load_settings()
        self.k_samples = k_samples
        self.spend = spend or SpendTracker()
        self._stopped: StopRunError | None = None
        self._stop_event = threading.Event()
        try:
            self.client = _build_client(self.settings)
        except Exception as e:
            raise RuntimeError(
                f"Judge init failed for the {self.settings.backend} backend ({type(e).__name__})"
            ) from None
        # Call super().__init__() after self.client is set so load_model() can return self.
        super().__init__()

    def load_model(self) -> "ClaudeJudge":
        return self

    def _check_served_model(self, served: str) -> None:
        """Reject an answer from another model, and refuse every later call."""
        if not self.settings.is_expected_model(served):
            raise self._refuse_later_calls(
                WrongModelError(
                    f"Requested {self.settings.model} but {served} answered; its scores"
                    " would not be comparable"
                )
            )

    def _call_error(self, error: Exception) -> RuntimeError:
        """Describe a failed call. An account failure also refuses every later call."""
        detail = redact(str(error))
        if isinstance(error, anthropic.APIStatusError):
            stop = _is_refusal(error)
        else:
            # The SDK reports a failed connection to Google as its own APIConnectionError,
            # so what is left here is a refused or missing credential.
            stop = isinstance(error, GoogleAuthError) and not error.retryable
        if stop:
            return self._refuse_later_calls(AccountError(f"A judge call was refused: {detail}"))
        return RuntimeError(f"Judge call failed ({type(error).__name__}): {detail}")

    def _refuse_later_calls(self, error: StopRunError) -> StopRunError:
        """Stop the judge. Returns the first reason it was stopped for, to report that one."""
        self._stopped = self._stopped or error
        self._stop_event.set()
        return self._stopped

    def stop(self, reason: str) -> None:
        """Refuse every later call, including the retries of those under way."""
        self._refuse_later_calls(StopRunError(reason))

    def preflight(self) -> None:
        """Make one tiny call, so a bad endpoint fails before any expensive work.

        Raises:
            RuntimeError: If the endpoint, credential, credit or model is not usable.
        """
        self._single_generate("Reply with ok set to true.", schema=_Ping)

    def _single_generate(
        self,
        prompt: str,
        schema: type[BaseModel] | None = None,
    ) -> str | BaseModel:
        """Single LLM call — the building block for both direct and multi-trial modes."""
        if self._stopped is not None:
            raise self._stopped
        model = self.settings.base_model
        max_tokens = MAX_TOKENS_EXECUTE if schema is None else MAX_TOKENS_SCORE
        try:
            with self.spend.reserve(max_call_usd(model, len(prompt), max_tokens)) as charge:
                message = self._send(prompt, schema, max_tokens, charge)
                if usage := message.usage:
                    input_tokens = (
                        usage.input_tokens
                        + (usage.cache_creation_input_tokens or 0)
                        + (usage.cache_read_input_tokens or 0)
                    )
                    charge.usd = token_cost_usd(model, input_tokens, usage.output_tokens)
        except SpendLimitError as e:
            raise self._refuse_later_calls(e) from None

        self._check_served_model(message.model)

        if schema is not None:
            if message.parsed_output is None:
                raise RuntimeError(f"Judge returned no score (stop_reason={message.stop_reason})")
            return message.parsed_output

        if message.stop_reason == "max_tokens":
            logger.warning(
                "TRUNCATED: skill execution hit %d token limit"
                " — output is incomplete, scores will be unreliable."
                " Increase MAX_TOKENS_EXECUTE in judge.py",
                MAX_TOKENS_EXECUTE,
            )
        return next((block.text for block in message.content if block.type == "text"), "")

    def _send(self, prompt: str, schema: type[BaseModel] | None, max_tokens: int, charge: Charge):
        """Make the request, retrying temporary failures.

        Only a failure that cannot have been billed is retried, and only one clears the
        charge. The SDK's own retries would repeat a timed-out call without counting it.
        """
        request = {
            "model": self.settings.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            # Another thread's call may have ended the run during a wait.
            if self._stopped is not None:
                charge.usd = 0
                raise self._stopped
            try:
                if schema is None:
                    return self.client.messages.create(**request)
                return self.client.messages.parse(**request, output_format=schema)
            except Exception as e:
                if _is_unbilled(e):
                    if attempt < _MAX_ATTEMPTS and _is_temporary(e):
                        self._stop_event.wait(_retry_delay(e, attempt))
                        continue
                    charge.usd = 0
                raise self._call_error(e) from None

    def generate(self, prompt: str, schema: type[BaseModel] | None = None) -> str | BaseModel:
        """Generate a response, optionally structured against a Pydantic schema.

        When schema is provided and k_samples > 1, runs K independent calls
        and returns a schema instance with the averaged score and the reason
        from the highest-scoring trial.

        Args:
            prompt: The evaluation prompt to send to the judge.
            schema: When provided, returns a validated BaseModel instance via
                structured output. When None, returns raw string response.

        Returns:
            str when schema is None; BaseModel instance when schema is provided.
        """
        # Skill execution (no schema) and single-trial scoring use one call.
        if schema is None or self.k_samples <= 1:
            return self._single_generate(prompt, schema=schema)

        # Multi-trial averaging: run K times concurrently.
        scores: list[float] = []
        best_reason = ""
        best_score = -1.0
        errors: list[Exception] = []

        def _run_trial(trial_idx: int) -> BaseModel | None:
            try:
                return self._single_generate(prompt, schema=schema)
            except StopRunError:
                raise
            except Exception as e:
                logger.warning(
                    "Multi-trial sample %d/%d failed — skipping: %s",
                    trial_idx + 1,
                    self.k_samples,
                    e,
                )
                errors.append(e)
                return None

        with ThreadPoolExecutor(max_workers=self.k_samples) as pool:
            futures = [pool.submit(_run_trial, i) for i in range(self.k_samples)]
            for future in as_completed(futures):
                result = future.result()
                if result is not None and hasattr(result, "score"):
                    score = float(result.score)
                    scores.append(score)
                    if score > best_score:
                        best_score = score
                        best_reason = getattr(result, "reason", "")

        if not scores:
            # Each sample has had its own retries, so another call would only cost more.
            raise errors[-1] if errors else RuntimeError("The judge returned no scores")

        avg_score = sum(scores) / len(scores)
        logger.debug(
            "Multi-trial scores (%d/%d succeeded): %s → avg=%.3f",
            len(scores),
            self.k_samples,
            [f"{s:.1f}" for s in scores],
            avg_score,
        )

        # Return schema instance with averaged score and best reason.
        return schema(score=avg_score, reason=best_reason)

    async def a_generate(
        self, prompt: str, schema: type[BaseModel] | None = None
    ) -> str | BaseModel:
        """Async counterpart to generate(); delegates via run_in_executor."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.generate, prompt, schema)

    def get_model_name(self) -> str:
        return f"claude-judge ({self.settings.describe()})"
