"""Shared fixtures. No test may reach a real model or use the developer's credentials."""

from __future__ import annotations

import os

import pytest

FAKE_ENV = {
    "SKILL_EVAL_BACKEND": "gateway",
    "SKILL_EVAL_MODEL": "direct-200-claude-sonnet-4-6",
    # Port 1 refuses connections, so a missing mock fails instead of reaching a gateway.
    "SKILL_EVAL_BASE_URL": "http://127.0.0.1:1",
}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Drop real endpoint settings, point the backend at a dead port, isolate git and cache."""
    for name in list(os.environ):
        if name.startswith(("SKILL_EVAL_", "ANTHROPIC_", "GOOGLE_", "CLAUDE_CODE_USE_")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("CLOUD_ML_REGION", raising=False)
    for name, value in FAKE_ENV.items():
        monkeypatch.setenv(name, value)

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
