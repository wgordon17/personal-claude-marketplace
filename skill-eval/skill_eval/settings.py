"""Which Claude endpoint and model the evals use, read from environment variables.

Stdlib-only, so the CLI can reject a bad configuration before importing DeepEval.

  SKILL_EVAL_BACKEND          Required. No default, so nothing is billed by accident.
                                gateway    local gateway on a loopback address
                                anthropic  api.anthropic.com with ANTHROPIC_API_KEY
                                vertex     Vertex AI with ANTHROPIC_VERTEX_PROJECT_ID
  SKILL_EVAL_MODEL            Model for the judge and for every chain step.
                              Defaults to claude-sonnet-5-6; required for gateway.
  SKILL_EVAL_BASE_URL         gateway only. Defaults to http://127.0.0.1:8080/anthropic.
  SKILL_EVAL_STEP_BUDGET_USD  Spend cap for one chain step. Defaults to 5.
  SKILL_EVAL_WORK_DIR         Holds trial repositories and saved results.
                              Defaults to ~/.cache/skill-eval.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_MODEL = "claude-sonnet-5-6"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8080/anthropic"
ANTHROPIC_URL = "https://api.anthropic.com"
DEFAULT_STEP_BUDGET_USD = 5.0

# Context size at which a chain step compacts. swarm's instructions take about 190,000
# tokens, so a 200,000 window makes it compact on every turn until the CLI gives up.
AUTO_COMPACT_WINDOW = 400_000

# The gateway holds the provider keys. Sending it a real key would only expose the key.
GATEWAY_PLACEHOLDER_KEY = "skill-eval-local"

_BACKENDS = ("gateway", "anthropic", "vertex")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Routes that reach one direct Anthropic provider and have no fallback. Every other
# claude name is unsafe for a judge: the gateway serves bare `claude-*` from Gemini,
# and `direct-claude-*` moves on to other accounts once a spending cap is reached.
_PINNED_ROUTE_RE = re.compile(
    r"(?:direct-(?:200|40)-|anthropic-(?:200|40)/)(claude-[a-z0-9][a-z0-9.-]*)"
)


class SettingsError(ValueError):
    """The SKILL_EVAL_* environment is missing or unsafe."""


class StopRunError(RuntimeError):
    """The whole run must stop: no later call can succeed, be paid for, or be trusted."""


class WrongModelError(StopRunError):
    """A model other than the configured one answered, so no later score can be trusted."""


@dataclass(frozen=True)
class EvalSettings:
    backend: str
    model: str
    base_url: str | None = None
    step_budget_usd: float = DEFAULT_STEP_BUDGET_USD

    @property
    def base_model(self) -> str:
        """Model name without the gateway route prefix."""
        match = _PINNED_ROUTE_RE.fullmatch(self.model)
        return match.group(1) if match else self.model

    def describe(self) -> str:
        where = self.base_url or self.backend
        return f"{self.model} via {where}"

    def is_expected_model(self, served: str) -> bool:
        """True if the model named in a response is the one that was requested."""
        return served in (self.model, self.base_model) or bool(
            re.fullmatch(re.escape(self.base_model) + r"[-@]\d{8}", served)
        )

    def _route_env(self) -> dict[str, str]:
        """Endpoint and model variables for a `claude` subprocess. Holds no real credential.

        Every model alias points at the configured model. Subagents that ask for
        "opus" or "haiku" would otherwise leave the pinned route.
        """
        env = {
            f"ANTHROPIC_DEFAULT_{alias}_MODEL": self.model
            for alias in ("FABLE", "OPUS", "SONNET", "HAIKU")
        }
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = self.model
        # Overrides the user's per-model windows, which can match a route name by accident.
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(AUTO_COMPACT_WINDOW)
        # Blank the switches that would select another provider or credential.
        for name in ("BEDROCK", "FOUNDRY", "VERTEX"):
            env[f"CLAUDE_CODE_USE_{name}"] = ""
        env["ANTHROPIC_AUTH_TOKEN"] = ""
        if self.backend == "gateway":
            env["ANTHROPIC_BASE_URL"] = self.base_url or DEFAULT_GATEWAY_URL
            env["ANTHROPIC_API_KEY"] = GATEWAY_PLACEHOLDER_KEY
            env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
        elif self.backend == "anthropic":
            env["ANTHROPIC_BASE_URL"] = ANTHROPIC_URL
        else:
            env["CLAUDE_CODE_USE_VERTEX"] = "1"
        return env

    def claude_cli_env(self, environ: Mapping[str, str] | None = None) -> dict[str, str]:
        """Process environment for a `claude` subprocess, with the backend's credentials."""
        environ = os.environ if environ is None else environ
        env = self._route_env()
        forwarded: tuple[str, ...] = ()
        if self.backend == "anthropic":
            forwarded = ("ANTHROPIC_API_KEY",)
        elif self.backend == "vertex":
            env["CLOUD_ML_REGION"] = "global"
            forwarded = (
                "ANTHROPIC_VERTEX_PROJECT_ID",
                "CLOUD_ML_REGION",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_CLOUD_PROJECT",
                "CLOUDSDK_CONFIG",
            )
        env.update({key: environ[key] for key in forwarded if environ.get(key)})
        return env

    def claude_cli_settings(self) -> str:
        """JSON for `claude --settings`.

        An `env` block in the user's settings.json overrides the process environment,
        so the route is repeated here, where it takes precedence.
        """
        return json.dumps({"env": self._route_env()})


def load_settings(environ: Mapping[str, str] | None = None) -> EvalSettings:
    """Build EvalSettings from the environment.

    Raises:
        SettingsError: If a variable is missing, malformed, or names an unsafe route.
    """
    environ = os.environ if environ is None else environ

    def get(name: str) -> str:
        return environ.get(name, "").strip()

    backend = get("SKILL_EVAL_BACKEND")
    if backend not in _BACKENDS:
        raise SettingsError(
            f"Set SKILL_EVAL_BACKEND to one of {', '.join(_BACKENDS)} (got {backend!r})."
            " See skill-eval/README.md."
        )

    model = get("SKILL_EVAL_MODEL")
    base_url = get("SKILL_EVAL_BASE_URL")
    budget = _parse_budget(get("SKILL_EVAL_STEP_BUDGET_USD"))

    if backend == "gateway":
        if not _PINNED_ROUTE_RE.fullmatch(model):
            raise SettingsError(
                f"The gateway backend needs a pinned route in SKILL_EVAL_MODEL, such as"
                f" direct-200-{DEFAULT_MODEL} (got {model!r}). Other names can be served"
                " by a different model or billed to a different account."
            )
        return EvalSettings(
            backend, model, _parse_gateway_url(base_url or DEFAULT_GATEWAY_URL), budget
        )

    if base_url:
        raise SettingsError("SKILL_EVAL_BASE_URL only applies to the gateway backend.")
    model = model or DEFAULT_MODEL
    if not model.startswith("claude-"):
        raise SettingsError(f"SKILL_EVAL_MODEL must be a claude-* model (got {model!r}).")
    required = "ANTHROPIC_API_KEY" if backend == "anthropic" else "ANTHROPIC_VERTEX_PROJECT_ID"
    if not get(required):
        raise SettingsError(f"The {backend} backend needs {required}.")
    return EvalSettings(backend, model, None, budget)


def work_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Folder for trial repositories and saved results.

    Raises:
        SettingsError: If the path is relative, or claude would load a CLAUDE.md from
            it or a folder above it into every trial.
    """
    environ = os.environ if environ is None else environ
    raw = environ.get("SKILL_EVAL_WORK_DIR", "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise SettingsError(f"SKILL_EVAL_WORK_DIR must be an absolute path (got {raw!r}).")
    else:
        path = Path(environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "skill-eval"
    path = path.resolve()
    for folder in (path, *path.parents):
        if (folder / "CLAUDE.md").exists():
            raise SettingsError(
                f"{folder}/CLAUDE.md would be loaded into every trial. Set"
                " SKILL_EVAL_WORK_DIR to a folder without one in it or above it."
            )
    return path


def _parse_gateway_url(raw: str) -> str:
    try:
        parts = urlsplit(raw)
        valid = (
            parts.scheme in ("http", "https")
            and parts.hostname in _LOOPBACK_HOSTS
            and parts.port != 0
            and not (parts.username or parts.password or parts.query or parts.fragment)
        )
    except ValueError:
        valid = False
    if not valid:
        # The value is left out of the message because it could hold credentials.
        raise SettingsError(
            "SKILL_EVAL_BASE_URL must be a plain http(s) URL on a loopback host,"
            f" such as {DEFAULT_GATEWAY_URL}."
        )
    return raw.rstrip("/")


def _parse_budget(raw: str) -> float:
    if not raw:
        return DEFAULT_STEP_BUDGET_USD
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise SettingsError(f"SKILL_EVAL_STEP_BUDGET_USD must be a positive number (got {raw!r}).")
    return value
