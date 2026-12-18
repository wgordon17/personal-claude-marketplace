from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fd_fakes import PLUGIN_ROOT, SCRIPTS_DIR, FakeTools, synthetic_profile, write_fake_tools


@pytest.fixture(autouse=True)
def _scripts_on_sys_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.setenv("FEATCTL_PLUGIN_ROOT", str(PLUGIN_ROOT))
    monkeypatch.setenv("FEATCTL_NOW", "2026-12-01T12:00:00Z")


@pytest.fixture
def feature_dir(tmp_path: Path) -> Path:
    from feature_delivery.cli import main

    home_dir = tmp_path / "feature-delivery"
    home_dir.mkdir(parents=True, exist_ok=True)
    prof_path = home_dir / "profile.json"
    prof_path.write_text(json.dumps(synthetic_profile(), indent=2) + "\n", encoding="utf-8")
    os.chmod(prof_path, 0o600)

    fdir = home_dir / "DEMO-1"
    rc = main(["--feature-dir", str(fdir), "init", "--title", "Demo"])
    assert rc == 0
    return fdir


@pytest.fixture
def cli(
    feature_dir: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., tuple[int, str, str]]:
    from feature_delivery.cli import main

    def _run(*args: str, with_dir: bool = True) -> tuple[int, str, str]:
        argv = list(args)
        if with_dir:
            argv = ["--feature-dir", str(feature_dir), *argv]
        try:
            rc = main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    return _run


@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeTools]:
    from feature_delivery import act, collect

    bin_dir = tmp_path / "fake-bin"
    data_dir = tmp_path / "fake-data"
    write_fake_tools(bin_dir, data_dir)
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{old_path}")
    prof_path = tmp_path / "feature-delivery" / "profile.json"
    ft = FakeTools(bin_dir, data_dir, profile_path=prof_path)
    yield ft

    prof = ft._load_prof()
    for call in ft.calls():
        is_read = collect.is_read_command(call["tool"], call["argv"], profile=prof)
        is_write = act._is_write_command([call["tool"], *call["argv"]], profile=prof)
        assert is_read or is_write, f"disallowed call logged: {call!r}"
