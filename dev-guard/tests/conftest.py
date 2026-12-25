"""Shared test fixtures for dev-guard tests."""

import os

import pytest


@pytest.fixture(autouse=True)
def _isolate_guard_db(tmp_path, monkeypatch):
    """Redirect GUARD_DB_PATH and DEV_GUARD_CONFIG for tests that inherit os.environ."""
    monkeypatch.setenv("GUARD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("DEV_GUARD_CONFIG", str(tmp_path / "nonexistent-config.json"))


@pytest.fixture
def clean_git_env(monkeypatch):
    """Drop GIT_* variables that a git hook exports, so test repos never touch the real one."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
