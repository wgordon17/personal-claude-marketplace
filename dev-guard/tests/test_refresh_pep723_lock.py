"""Unit and CLI tests for .github/scripts/refresh_pep723_lock.py."""

from __future__ import annotations

import datetime
import importlib.util
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "refresh_pep723_lock.py"

SAMPLE_PEP723_SCRIPT = """# /// script
# requires-python = ">=3.13"
# dependencies = ["pyyaml==6.0.3"]
# [tool.uv]
# exclude-newer = "2026-01-01T00:00:00Z"
# ///
\"\"\"Sample PEP 723 script.\"\"\"

EXAMPLE = 'exclude-newer = "1999-01-01T00:00:00Z"'
"""


def _load_refresh_module() -> Any:
    spec = importlib.util.spec_from_file_location("refresh_pep723_lock", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["refresh_pep723_lock"] = module
    spec.loader.exec_module(module)
    return module


REFRESH_MOD = _load_refresh_module()


def _write_script(repo: Path, rel: str, content: str = SAMPLE_PEP723_SCRIPT) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestRefreshPep723LockHappyPath:
    """Happy-path timestamp update and uv lock invocation."""

    def test_updates_exclude_newer_and_runs_uv_lock(self, tmp_path: Path) -> None:
        script = _write_script(tmp_path, "scripts/demo.py")
        script.chmod(0o755)
        fixed_now = datetime.datetime(2026, 12, 20, 15, 30, 45, tzinfo=datetime.UTC)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
            refreshed = REFRESH_MOD.refresh_pep723_lock(
                "scripts/demo.py",
                repo_root=tmp_path,
                now=fixed_now,
            )

        assert refreshed is True
        updated = script.read_text(encoding="utf-8")
        assert '# exclude-newer = "2026-12-20T15:30:45Z"' in updated
        # Only the header entry is replaced; body literal remains untouched (count=1 + block scope)
        assert "EXAMPLE = 'exclude-newer = \"1999-01-01T00:00:00Z\"'" in updated
        # Executable mode preserved
        assert stat.S_IMODE(script.stat().st_mode) == 0o755

        mock_run.assert_called_once_with(
            ["uv", "lock", "--script", str(script.resolve())],
            cwd=tmp_path.resolve(),
            shell=False,
            check=True,
        )

    def test_preserves_crlf_line_endings(self, tmp_path: Path) -> None:
        crlf_content = SAMPLE_PEP723_SCRIPT.replace("\n", "\r\n")
        script = tmp_path / "scripts" / "crlf.py"
        script.parent.mkdir(parents=True)
        script.write_bytes(crlf_content.encode("utf-8"))
        fixed_now = datetime.datetime(2026, 12, 20, 10, 0, 0, tzinfo=datetime.UTC)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
            REFRESH_MOD.refresh_pep723_lock(
                "scripts/crlf.py",
                repo_root=tmp_path,
                now=fixed_now,
            )

        raw = script.read_bytes().decode("utf-8")
        assert '# exclude-newer = "2026-12-20T10:00:00Z"\r\n' in raw
        assert "\r\n" in raw

    def test_cli_python_isolated_mode_compatible(self, tmp_path: Path) -> None:
        """Script must execute cleanly under `uv run --no-project python -I`."""
        _write_script(tmp_path, "scripts/demo.py")
        (tmp_path / ".khepri-supply-chain-blocked").write_text("blocked\n", encoding="utf-8")

        proc = subprocess.run(
            ["uv", "run", "--no-project", "python", "-I", str(SCRIPT_PATH), "scripts/demo.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}"
        assert ".khepri-supply-chain-blocked" in proc.stderr


class TestSupplyChainBlockedSkip:
    """Skip cleanly when .khepri-supply-chain-blocked is present."""

    def test_skips_modification_and_locking_when_marker_present(self, tmp_path: Path) -> None:
        script = _write_script(tmp_path, "scripts/demo.py")
        (tmp_path / ".khepri-supply-chain-blocked").write_text("blocked\n", encoding="utf-8")

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/demo.py"], repo_root=tmp_path)

        assert rc == 0
        assert script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()

    def test_skips_when_marker_is_broken_symlink(self, tmp_path: Path) -> None:
        script = _write_script(tmp_path, "scripts/demo.py")
        (tmp_path / ".khepri-supply-chain-blocked").symlink_to(tmp_path / "nonexistent")

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/demo.py"], repo_root=tmp_path)

        assert rc == 0
        assert script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()


class TestPathHardening:
    """Reject absolute paths, traversal, symlinks, and outside-repo targets."""

    def test_rejects_absolute_path(self, tmp_path: Path) -> None:
        script = _write_script(tmp_path, "scripts/demo.py")
        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main([str(script.resolve())], repo_root=tmp_path)
        assert rc == 1
        assert script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()

    @pytest.mark.parametrize(
        "bad_path",
        [
            "../outside.py",
            "scripts/../../outside.py",
            "scripts/../scripts/demo.py",
            "",
            "scripts/demo.py\x00.txt",
        ],
    )
    def test_rejects_traversal_and_malformed_paths(self, tmp_path: Path, bad_path: str) -> None:
        _write_script(tmp_path, "scripts/demo.py")
        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main([bad_path], repo_root=tmp_path)
        assert rc == 1
        mock_run.assert_not_called()

    def test_rejects_symlink_target(self, tmp_path: Path) -> None:
        real_script = _write_script(tmp_path, "scripts/real.py")
        link_script = tmp_path / "scripts" / "link.py"
        link_script.symlink_to(real_script)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/link.py"], repo_root=tmp_path)
        assert rc == 1
        assert real_script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()

    def test_rejects_symlink_parent_directory(self, tmp_path: Path) -> None:
        outside_dir = tmp_path / "outside"
        outside_script = _write_script(outside_dir, "demo.py")
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "linked_dir").symlink_to(outside_dir)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["linked_dir/demo.py"], repo_root=repo)
        assert rc == 1
        assert outside_script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()

    def test_rejects_symlink_escaping_repo_root(self, tmp_path: Path) -> None:
        outside_script = _write_script(tmp_path, "outside.py")
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "escape.py").symlink_to(outside_script)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/escape.py"], repo_root=repo)
        assert rc == 1
        assert outside_script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
        mock_run.assert_not_called()

    def test_rejects_missing_file_and_directory(self, tmp_path: Path) -> None:
        (tmp_path / "scripts").mkdir()
        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            assert REFRESH_MOD.main(["scripts/missing.py"], repo_root=tmp_path) == 1
            assert REFRESH_MOD.main(["scripts"], repo_root=tmp_path) == 1
        mock_run.assert_not_called()


class TestMissingExcludeNewer:
    """Fail closed when PEP 723 block or exclude-newer marker is absent."""

    def test_fails_closed_when_pep723_block_missing(self, tmp_path: Path) -> None:
        content = 'exclude-newer = "2026-01-01T00:00:00Z"\nprint("hi")\n'
        script = _write_script(tmp_path, "scripts/no_block.py", content=content)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/no_block.py"], repo_root=tmp_path)
        assert rc == 1
        assert script.read_text(encoding="utf-8") == content
        mock_run.assert_not_called()

    def test_fails_closed_when_exclude_newer_missing_from_block(self, tmp_path: Path) -> None:
        content = (
            "# /// script\n"
            '# requires-python = ">=3.13"\n'
            '# dependencies = ["pyyaml==6.0.3"]\n'
            "# ///\n"
            "EXAMPLE = 'exclude-newer = \"2026-01-01T00:00:00Z\"'\n"
        )
        script = _write_script(tmp_path, "scripts/no_excl.py", content=content)

        with patch.object(REFRESH_MOD.subprocess, "run") as mock_run:
            rc = REFRESH_MOD.main(["scripts/no_excl.py"], repo_root=tmp_path)
        assert rc == 1
        assert script.read_text(encoding="utf-8") == content
        mock_run.assert_not_called()


class TestUvLockFailurePropagation:
    """Propagate uv lock failures and restore original file content."""

    def test_propagates_nonzero_exit_code_and_restores_script(self, tmp_path: Path) -> None:
        script = _write_script(tmp_path, "scripts/demo.py")

        with patch.object(
            REFRESH_MOD.subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(returncode=2, cmd=["uv", "lock"]),
        ):
            rc = REFRESH_MOD.main(["scripts/demo.py"], repo_root=tmp_path)

        assert rc == 2
        assert script.read_text(encoding="utf-8") == SAMPLE_PEP723_SCRIPT
