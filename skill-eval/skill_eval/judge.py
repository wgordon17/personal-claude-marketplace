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
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic
from deepeval.models.base_model import DeepEvalBaseLLM
from pydantic import BaseModel

from skill_eval.settings import (
    ANTHROPIC_URL,
    GATEWAY_PLACEHOLDER_KEY,
    EvalSettings,
    load_settings,
)

logger = logging.getLogger(__name__)

_MAX_TOKENS_EXECUTE = 128000  # Set high to avoid truncation; API caps at model's actual limit.
# ReasonScore JSON is small, but models that think by default spend this budget on it too.
_MAX_TOKENS_SCORE = 16384
_TIMEOUT_SECONDS = 600.0

# Default for multi-trial averaging.
_DEFAULT_K_SAMPLES = 5


class WrongModelError(RuntimeError):
    """A model other than the configured one answered."""


class _Ping(BaseModel):
    ok: bool


def _build_client(settings: EvalSettings) -> anthropic.Anthropic | anthropic.AnthropicVertex:
    if settings.backend == "vertex":
        return anthropic.AnthropicVertex(
            project_id=os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", ""),
            region=os.environ.get("CLOUD_ML_REGION") or "global",
            timeout=_TIMEOUT_SECONDS,
        )
    if settings.backend == "gateway":
        return anthropic.Anthropic(
            api_key=GATEWAY_PLACEHOLDER_KEY,
            base_url=settings.base_url,
            timeout=_TIMEOUT_SECONDS,
            # Loopback traffic must not go through an HTTP_PROXY from the environment.
            http_client=anthropic.DefaultHttpxClient(trust_env=False),
        )
    return anthropic.Anthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY"),
        base_url=ANTHROPIC_URL,
        timeout=_TIMEOUT_SECONDS,
    )


class ClaudeJudge(DeepEvalBaseLLM):
    """DeepEval-compatible LLM judge backed by a Claude model.

    Args:
        settings: Endpoint and model. Read from the environment when omitted.
        k_samples: Number of independent scoring calls to average per evaluation.
            Only applies when schema is provided (GEval scoring path). Default 5.
            Set to 1 to disable multi-trial averaging.
    """

    def __init__(
        self,
        settings: EvalSettings | None = None,
        k_samples: int = _DEFAULT_K_SAMPLES,
    ) -> None:
        self.settings = settings or load_settings()
        self.k_samples = k_samples
        self._wrong_model: WrongModelError | None = None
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
            self._wrong_model = WrongModelError(
                f"Requested {self.settings.model} but {served} answered; its scores"
                " would not be comparable"
            )
            raise self._wrong_model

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
        if self._wrong_model is not None:
            raise self._wrong_model
        messages = [{"role": "user", "content": prompt}]
        try:
            if schema is None:
                # Skill execution — needs room for full structured output.
                message = self.client.messages.create(
                    model=self.settings.model,
                    max_tokens=_MAX_TOKENS_EXECUTE,
                    messages=messages,
                )
            else:
                message = self.client.messages.parse(
                    model=self.settings.model,
                    max_tokens=_MAX_TOKENS_SCORE,
                    messages=messages,
                    output_format=schema,
                )
        except Exception as e:
            raise RuntimeError(f"Judge call failed ({type(e).__name__}): {e}") from None

        self._check_served_model(message.model)

        if schema is not None:
            if message.parsed_output is None:
                raise RuntimeError(f"Judge returned no score (stop_reason={message.stop_reason})")
            return message.parsed_output

        if message.stop_reason == "max_tokens":
            logger.warning(
                "TRUNCATED: skill execution hit %d token limit"
                " — output is incomplete, scores will be unreliable."
                " Increase _MAX_TOKENS_EXECUTE in judge.py",
                _MAX_TOKENS_EXECUTE,
            )
        return next((block.text for block in message.content if block.type == "text"), "")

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

        def _run_trial(trial_idx: int) -> BaseModel | None:
            try:
                return self._single_generate(prompt, schema=schema)
            except WrongModelError:
                raise
            except Exception as e:
                logger.warning(
                    "Multi-trial sample %d/%d failed — skipping: %s",
                    trial_idx + 1,
                    self.k_samples,
                    e,
                )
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
            # All trials failed — fall back to a single call.
            logger.warning(
                "All %d multi-trial samples failed — falling back to single call",
                self.k_samples,
            )
            return self._single_generate(prompt, schema=schema)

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
