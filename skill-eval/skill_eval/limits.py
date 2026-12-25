"""What ends a run early: an account that can no longer pay, and the run's spend limit.

Stdlib-only, so the CLI can use it before importing DeepEval.
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from skill_eval.settings import StopRunError

DEFAULT_MAX_COST_USD = 25.0

# Invalid credential, billing problem, no access. Every call of a run uses the same
# credential and model, so the next one would fail the same way.
_ACCOUNT_STATUSES = frozenset({401, 402, 403})

# Spending caps that share a status and type with ordinary errors. The API names some of
# them in error.details.error_code (enforced_spend_limit_reached and similar), but a limit
# the user set has no code, exhausted credit has none, and the gateway drops every code.
# The message is all that is left for those.
_SPEND_CAP_STATUSES = frozenset({400, 429})
_SPEND_CAP_RE = re.compile(
    r"You have reached your (?:specified )?(?:workspace )?API usage limits"
    r"|credit balance is too low",
    re.I,
)

# Error categories `claude --print` reports for the same failures, some without a status.
_CLI_ACCOUNT_ERRORS = frozenset(
    {
        "account_on_hold",
        "authentication_failed",
        "billing_error",
        "cloud_credential_error",
        "oauth_org_not_allowed",
    }
)

# List prices in USD per million input and output tokens, from
# https://platform.claude.com/docs/en/about-claude/pricing (2026-12-25).
_PRICES_USD: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8, 40),
    "claude-fable-5-1": (10, 50),
    "claude-fable-5": (10, 50),
    "claude-opus-5-6": (4, 20),
    "claude-opus-5-5": (4, 20),
    "claude-opus-5": (5, 25),
    "claude-opus-4-8": (5, 25),
    "claude-opus-4-7": (5, 25),
    "claude-opus-4-6": (5, 25),
    "claude-opus-4-5": (5, 25),
    "claude-sonnet-5-6": (2, 10),
    "claude-sonnet-5-5": (2, 10),
    "claude-sonnet-5": (2, 10),
    "claude-sonnet-4-6": (3, 15),
    "claude-sonnet-4-5": (3, 15),
    # The price for prompts over 100,000 tokens. Shorter ones cost a fifth.
    "claude-haiku-5-5": (0.5, 2.5),
    "claude-haiku-4-5": (1, 5),
}
# For models missing above: the highest list price, so the limit errs towards stopping.
_UNKNOWN_PRICE_USD = (15, 75)

# Low on purpose, so that a prompt's estimated tokens err high.
_CHARS_PER_TOKEN = 2


class AccountError(StopRunError):
    """The account behind the route cannot pay for or make any more calls."""


class SpendLimitError(StopRunError):
    """The next call could take the run over its spend limit."""


def is_account_failure(
    status: int | None, message: str = "", error_code: str | None = None, cli_error: str = ""
) -> bool:
    """True if a failed call means that every later call would fail too.

    Rate limits and overloads are temporary, so they do not count.

    Args:
        status: HTTP status of the failed call, if it got a response.
        message: The error text.
        error_code: error.details.error_code from the API.
        cli_error: Error category from a `claude --print` message.
    """
    if status in _ACCOUNT_STATUSES or cli_error in _CLI_ACCOUNT_ERRORS:
        return True
    if status not in _SPEND_CAP_STATUSES:
        return False
    return (error_code or "").endswith("spend_limit_reached") or bool(_SPEND_CAP_RE.search(message))


def token_cost_usd(model: str, input_tokens: float, output_tokens: float) -> float:
    """List price of one call. `model` is the name without a gateway route prefix."""
    name = re.sub(r"[-@]\d{8}$", "", model)
    price_in, price_out = _PRICES_USD.get(name, _UNKNOWN_PRICE_USD)
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def max_call_usd(model: str, prompt_chars: int, max_tokens: int, extra_tokens: int = 0) -> float:
    """The most one call can cost. The prompt's size in tokens is estimated.

    Args:
        extra_tokens: Input tokens on top of the prompt, such as another call's output.
    """
    return token_cost_usd(model, prompt_chars / _CHARS_PER_TOKEN + extra_tokens, max_tokens)


@dataclass
class Charge:
    """What a call cost. Starts at its maximum, for calls that never report a cost."""

    usd: float


class SpendTracker:
    """Keeps a run within its limit, across threads.

    A call reserves the most it can cost before it starts and settles its real cost
    afterwards. When the maximum does not fit, the call waits for others to settle, and
    fails once nothing else is running.
    """

    def __init__(self, limit_usd: float = math.inf) -> None:
        self.limit_usd = limit_usd
        self.spent_usd = 0.0
        self._reserved: list[float] = []
        self._changed = threading.Condition()

    @contextmanager
    def reserve(self, max_usd: float) -> Generator[Charge]:
        """Hold max_usd for one call. Set the yielded charge's usd to the real cost.

        Raises:
            SpendLimitError: If the call could take the run over its limit.
        """
        with self._changed:
            while self.spent_usd + sum(self._reserved) + max_usd > self.limit_usd:
                if not self._reserved:
                    raise SpendLimitError(
                        f"The run's ${self.limit_usd:g} spend limit: about"
                        f" ${self.spent_usd:.2f} is spent and the next call could cost up to"
                        f" ${max_usd:.2f}"
                    )
                self._changed.wait()
            self._reserved.append(max_usd)
        charge = Charge(max_usd)
        try:
            yield charge
        finally:
            with self._changed:
                self._reserved.remove(max_usd)
                self.spent_usd += charge.usd
                self._changed.notify_all()
