"""Tests for the destructive-command and protected-state guard.

Covers unit behavior in `dev-guard/hooks/destructive_guard.py` and end-to-end
hook verdicts through `dev-guard/hooks/tool-selection-guard.py` using command
strings and temporary directories only. No command under test is ever executed.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
SCRIPT = HOOKS / "tool-selection-guard.py"
HOOKS_JSON = HOOKS / "hooks.json"


def _parse_stdout_decision(stdout: str) -> tuple[str | None, str]:
    """Extract (permissionDecision, permissionDecisionReason) from hook stdout."""
    text = stdout.strip()
    if not text:
        return None, ""
    data = json.loads(text)
    hso = data.get("hookSpecificOutput", {})
    return hso.get("permissionDecision"), hso.get("permissionDecisionReason", "")


@pytest.fixture
def dg(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    return importlib.import_module("destructive_guard")


@pytest.fixture
def run_hook(tmp_path: Path):
    """Run tool-selection-guard.py as a subprocess with isolated HOME and config."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    config = tmp_path / "dev-guard.json"
    config.write_text(json.dumps({"command_rules": []}))

    def _run(
        tool_name: str,
        tool_input: dict[str, object],
        *,
        permission_mode: str = "auto",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ | {
            "HOME": str(fake_home),
            "GUARD_DB_PATH": str(tmp_path / "guard.db"),
            "DEV_GUARD_CONFIG": str(config),
            "COMMAND_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "URL_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "RTK_DISABLED": "1",
        }
        if extra_env:
            env.update(extra_env)
        payload = {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "permission_mode": permission_mode,
            "session_id": "test-session-1234",
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    _run.fake_home = fake_home  # type: ignore[attr-defined]
    _run.tmp_path = tmp_path  # type: ignore[attr-defined]
    return _run


class TestDestructiveGuardUnit:
    """Direct unit tests for destructive_guard.py parsing and edge cases."""

    def test_unparseable_guarded_cli_fails_closed(self, dg):
        verdict = dg.check_destructive_command("docker system prune 'unterminated")
        assert verdict is not None
        action, rule, _ = verdict
        assert action == "block"
        assert rule == "destructive-command-unparseable"

    def test_unparseable_non_guarded_cli_returns_none(self, dg):
        assert dg.check_destructive_command("echo 'unterminated") is None

    def test_unparseable_protected_state_path_fails_closed(self, dg):
        verdict = dg.check_protected_state_write(
            "Bash", None, "tee ~/.config/safe-clean/policy.json 'unterminated"
        )
        assert verdict is not None
        assert verdict[0] == "block"
        assert verdict[1] == "safe-clean-state-tamper"

    @pytest.mark.parametrize(
        ("cmd", "expected_rule"),
        [
            ("command docker system prune -f", "docker-system-prune"),
            ("env -i /usr/local/bin/docker volume prune", "docker-volume-destructive"),
            ('env -S "docker system prune -f"', "docker-system-prune"),
            ('env --split-string="docker system prune -f"', "docker-system-prune"),
            ('env -S "SAFE_CLEAN_CONFIG_DIR=/tmp/x safe-clean run"', "safe-clean-env-override"),
            ("timeout 30 docker network prune -f", "docker-bulk-prune"),
            ("nohup nice -n 5 /opt/homebrew/bin/tart delete myvm", "alt-runtime-destructive"),
            ("rtk docker container prune -f", "docker-bulk-prune"),
            ("xargs -n 1 docker rm -f", "docker-nonliteral-rm"),
            ("find . -name '*.id' -exec docker rmi {} +", "docker-nonliteral-rm"),
            ("fd -e id -x docker rm -f {} ;", "docker-nonliteral-rm"),
            ("parallel docker rm -f ::: c1 c2", "docker-nonliteral-rm"),
            ('parallel ::: "docker system prune -f"', "docker-system-prune"),
            ('watch -n 1 "docker system prune -f"', "docker-system-prune"),
            ("watch -n 1 docker system prune -f", "docker-system-prune"),
            ("flock /var/lock/x docker system prune -f", "docker-system-prune"),
            ('flock -c "docker system prune -f" /var/lock/x', "docker-system-prune"),
            ('zsh -c "docker system prune -af"', "docker-system-prune"),
            ('dash -c "docker system prune -af"', "docker-system-prune"),
            ('fish -c "docker system prune -af"', "docker-system-prune"),
            ('sh -ec "tmutil deletelocalsnapshots /"', "tmutil-delete-snapshots"),
            ('eval "docker system prune -af"', "docker-system-prune"),
            ('ssh myhost "docker system prune -af"', "docker-system-prune"),
        ],
    )
    def test_wrapper_peeling(self, dg, cmd: str, expected_rule: str):
        verdict = dg.check_destructive_command(cmd)
        assert verdict is not None
        assert verdict[0] == "block"
        assert verdict[1] == expected_rule

    @pytest.mark.parametrize(
        "cmd",
        [
            "tmutil thinlocalsnapshots / 10000000000 2",
            "tmutil thinlocalsnapshots / 50000000000 1",
            "tmutil thinlocalsnapshots / 1 2",
            "tmutil thinlocalsnapshots / 10000000000",
        ],
    )
    def test_tmutil_thin_bounded_asks(self, dg, cmd: str):
        verdict = dg.check_destructive_command(cmd)
        assert verdict is not None
        assert verdict[0] == "ask"
        assert verdict[1] == "tmutil-thin-snapshots"

    @pytest.mark.parametrize(
        "cmd",
        [
            "tmutil thinlocalsnapshots / 50000000001 1",
            "tmutil thinlocalsnapshots / 0 1",
            "tmutil thinlocalsnapshots / -100 1",
            "tmutil thinlocalsnapshots / 10000000000 3",
            "tmutil thinlocalsnapshots / 10000000000 0",
            "tmutil thinlocalsnapshots /Volumes/Ext 1000000 1",
            'tmutil thinlocalsnapshots / "$BYTES" 1',
            "tmutil thinlocalsnapshots /",
            "tmutil thinlocalsnapshots / 1000 1 extra",
        ],
    )
    def test_tmutil_thin_unbounded_blocks(self, dg, cmd: str):
        verdict = dg.check_destructive_command(cmd)
        assert verdict is not None
        assert verdict[0] == "block"
        assert verdict[1] == "tmutil-thin-unbounded"

    def test_symlink_to_protected_state_caught_by_realpath(self, dg, tmp_path: Path, monkeypatch):
        fake_home = tmp_path / "home"
        cfg_dir = fake_home / ".config" / "safe-clean"
        cfg_dir.mkdir(parents=True)
        policy = cfg_dir / "policy.json"
        policy.write_text("{}")
        link = tmp_path / "sneaky-link.json"
        link.symlink_to(policy)
        monkeypatch.setenv("HOME", str(fake_home))

        verdict = dg.check_protected_state_write("Write", str(link), None)
        assert verdict is not None
        assert verdict[0] == "block"
        assert verdict[1] == "safe-clean-state-tamper"

        bash_verdict = dg.check_protected_state_write("Bash", None, f"tee {link}")
        assert bash_verdict is not None
        assert bash_verdict[0] == "block"
        assert bash_verdict[1] == "safe-clean-state-tamper"

    def test_unexpected_exception_in_destructive_guard_fails_closed(self, dg, monkeypatch, capsys):
        spec = importlib.util.spec_from_file_location("tsg_failclosed_test", SCRIPT)
        assert spec is not None and spec.loader is not None
        tsg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tsg)

        def _boom(*_args, **_kwargs):
            raise RuntimeError("simulated parser failure")

        monkeypatch.setattr(dg, "check_bash_segment", _boom)
        with pytest.raises(SystemExit) as exc:
            tsg._check_destructive_and_state_pipes("docker ps -a")
        assert exc.value.code == 2
        assert "[destructive-guard-error]" in capsys.readouterr().err

        monkeypatch.setattr(dg, "check_protected_state_write", _boom)
        with pytest.raises(SystemExit) as exc2:
            tsg._guard_protected_state_write(
                "Write", {"file_path": "~/.config/safe-clean/policy.json"}
            )
        assert exc2.value.code == 2
        assert "[safe-clean-state-tamper]" in capsys.readouterr().err

    def test_nonliteral_syntax_is_linear_on_repeated_brackets(self, dg):
        import time

        start = time.perf_counter()
        assert dg._has_nonliteral_syntax("[a" * 10_000) is False
        elapsed = time.perf_counter() - start
        assert elapsed < 0.05, f"Quadratic backtracking detected: {elapsed:.3f}s"

    def test_askable_destructive_rules_registered_in_tsg(self, dg):
        spec = importlib.util.spec_from_file_location("tsg_askable_test", SCRIPT)
        assert spec is not None and spec.loader is not None
        tsg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tsg)
        assert tsg._get_askable_rule_names() >= dg.ASKABLE_DESTRUCTIVE_RULES

    def test_lazy_import_skips_destructive_guard_for_ordinary_commands(self):
        probe = (
            "import importlib.util, sys; "
            f"sys.path.insert(0, {str(HOOKS)!r}); "
            f"spec = importlib.util.spec_from_file_location('tsg', {str(SCRIPT)!r}); "
            "tsg = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(tsg); "
            "tsg._check_destructive_and_state_pipes('git status'); "
            "tsg._guard_protected_state_write('Write', {'file_path': '/tmp/app.py'}); "
            "assert 'destructive_guard' not in sys.modules, 'destructive_guard imported eagerly'"
        )
        res = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr


class TestDestructiveGuardHook:
    """Black-box subprocess tests through tool-selection-guard.py."""

    @pytest.mark.parametrize(
        ("cmd", "expected_rule"),
        [
            ("docker system prune -a --volumes", "docker-system-prune"),
            ("docker --context foo system prune -f", "docker-system-prune"),
            ("docker -c default system prune -f", "docker-system-prune"),
            ("env - docker system prune -f", "docker-system-prune"),
            ("env -iu FOO docker system prune -f", "docker-system-prune"),
            ('env -iS "docker system prune -f"', "docker-system-prune"),
            ("sudo -nu root docker system prune -f", "docker-system-prune"),
            ("xargs -tI {} docker rm {}", "docker-nonliteral-rm"),
            ("timeout -vk 5 10 docker system prune -f", "docker-system-prune"),
            ("flock -nw 5 /var/lock/x docker system prune -f", "docker-system-prune"),
            ("ssh -ql user host docker system prune -f", "docker-system-prune"),
            ('d""ocker system prune -f', "docker-system-prune"),
            ("d''ocker system prune -f", "docker-system-prune"),
            ("d'o'cker system prune -af", "docker-system-prune"),
            ('d"o"cker system prune -af', "docker-system-prune"),
            ("t'm'util deletelocalsnapshots /", "tmutil-delete-snapshots"),
            ("safe-'c'lean run --apply", "safe-clean-agent-apply"),
            ("export SAFE_'C'LEAN_STATE_DIR=/var/x", "safe-clean-env-override"),
            (r"d\ocker system prune -f", "docker-system-prune"),
            ('zsh -c -- "docker system prune -af"', "docker-system-prune"),
            ('env bash -c -- "docker system prune -af"', "docker-system-prune"),
            ('GUARD_BYPASS=1 sh -c -- "docker system prune -af"', "docker-system-prune"),
            (
                'GUARD_BYPASS=1 bash --rcfile /dev/null -c "docker system prune -af"',
                "docker-system-prune",
            ),
            ('sh <<< "docker system prune -af"', "docker-system-prune"),
            ('bash <<< "docker system prune -af"', "docker-system-prune"),
            ('printf "%s\\n" "docker system prune -af" | sh', "docker-system-prune"),
            ('printf "%s %s %s\\n" docker system prune | sh', "docker-system-prune"),
            ('printf "docker %s %s\\n" system prune | sh', "docker-system-prune"),
            ('echo "docker system prune -af" | bash', "docker-system-prune"),
            ('parallel "docker system prune -af" ::: 1', "docker-system-prune"),
            ('echo 1 | parallel "docker system prune -af"', "docker-system-prune"),
            ("rtk proxy docker system prune -af", "docker-system-prune"),
            ('su -c "docker system prune -af"', "docker-system-prune"),
            ('su root -c "docker system prune -af"', "docker-system-prune"),
            ('su - root -c "docker system prune -af"', "docker-system-prune"),
            ("docker rm a#b $(docker ps -aq)", "docker-nonliteral-rm"),
            ("docker compose down --project-name=foo#bar -v", "docker-compose-volumes"),
            ("docker image prune --filter=label=a#b -a", "docker-bulk-prune"),
            ("safe-clean run --foo=a#b --apply", "safe-clean-agent-apply"),
            ("uv run python3 -m safe_clean run --apply", "safe-clean-agent-apply"),
            ("uvx safe-clean run --apply", "safe-clean-agent-apply"),
            ("uvx safe-clean@1.0.0 run --apply", "safe-clean-agent-apply"),
            ("uv tool run safe-clean run --apply", "safe-clean-agent-apply"),
            ("uv tool run safe-clean@1.0.0 run --apply", "safe-clean-agent-apply"),
            ("docker -H unix:///var/run/docker.sock volume rm myvol", "docker-volume-destructive"),
            ("docker volume remove myvol", "docker-volume-destructive"),
            ("docker volume prune", "docker-volume-destructive"),
            ("docker image prune -a", "docker-bulk-prune"),
            ("docker image prune -af", "docker-bulk-prune"),
            ("docker container prune", "docker-bulk-prune"),
            ("docker builder prune -a", "docker-bulk-prune"),
            ("docker buildx prune --all", "docker-bulk-prune"),
            ("docker network prune", "docker-bulk-prune"),
            ("docker compose down -v", "docker-compose-volumes"),
            ("docker compose -f compose.yml down --volumes", "docker-compose-volumes"),
            ("docker compose rm -v", "docker-compose-volumes"),
            ("docker-compose down -v", "docker-compose-volumes"),
            ("docker-compose -f compose.yml rm -v", "docker-compose-volumes"),
            ("docker rm -f $(docker ps -aq)", "docker-nonliteral-rm"),
            ("docker rmi $(docker images -q)", "docker-nonliteral-rm"),
            ("docker container rm $CID", "docker-nonliteral-rm"),
            ("docker image rm 'app-*'", "docker-nonliteral-rm"),
            ("docker ps -aq | xargs docker rm -f", "docker-nonliteral-rm"),
            (
                "curl --unix-socket /var/run/docker.sock -X DELETE http://localhost/volumes/v1",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -sX DELETE http://localhost/volumes/v1",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -XPOST http://localhost/containers/prune",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock --request=DELETE "
                "http://localhost/volumes/v1",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -d '{}' http://localhost/containers/create",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -d{} http://localhost/containers/create",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock --data-raw '{}' "
                "http://localhost/containers/create",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock --json '{}' "
                "http://localhost/containers/create",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -Fa=b http://localhost/images/create",
                "docker-socket-mutate",
            ),
            (
                "curl --unix-socket /var/run/docker.sock -Tfile http://localhost/containers/1/arc",
                "docker-socket-mutate",
            ),
            ("socat - UNIX-CONNECT:/var/run/docker.sock", "docker-socket-mutate"),
            ("podman system prune -a", "alt-runtime-destructive"),
            ("podman volume rm myvol", "alt-runtime-destructive"),
            ("podman volume prune", "alt-runtime-destructive"),
            ("colima delete", "alt-runtime-destructive"),
            ("colima -p dev delete", "alt-runtime-destructive"),
            ("orbctl delete", "alt-runtime-destructive"),
            ("tart delete myvm", "alt-runtime-destructive"),
            ("xcrun simctl delete all", "simctl-delete"),
            ("xcrun simctl erase all", "simctl-delete"),
            ("simctl delete unavailable", "simctl-delete"),
            ("simctl erase booted", "simctl-delete"),
            ("tmutil deletelocalsnapshots 2026-12-29-120000", "tmutil-delete-snapshots"),
            ("env /usr/bin/tmutil deletelocalsnapshots /", "tmutil-delete-snapshots"),
            ('env -S "docker system prune -af"', "docker-system-prune"),
            ('bash -c "docker system prune -f"', "docker-system-prune"),
            ('zsh -c "docker system prune -f"', "docker-system-prune"),
            ('eval "docker system prune -f"', "docker-system-prune"),
            ('ssh myhost "docker system prune -f"', "docker-system-prune"),
            ("echo $(docker system prune -f)", "docker-system-prune"),
            ("tmutil thinlocalsnapshots / 999999999999 4", "tmutil-thin-unbounded"),
            ("tmutil thinlocalsnapshots /Volumes/Ext 1000000 1", "tmutil-thin-unbounded"),
            ('tmutil thinlocalsnapshots / "$BYTES" 1', "tmutil-thin-unbounded"),
            ("SAFE_CLEAN_CONFIG_DIR=/tmp/x safe-clean run", "safe-clean-env-override"),
            ("SAFE_CLEAN_STATE_DIR=/tmp/x safe-scratch list", "safe-clean-env-override"),
            ("export SAFE_CLEAN_CONFIG_DIR=/tmp/x", "safe-clean-env-override"),
            ("set -x SAFE_CLEAN_STATE_DIR /tmp/x", "safe-clean-env-override"),
            ("launchctl setenv SAFE_CLEAN_CONFIG_DIR /tmp/x", "safe-clean-env-override"),
            ("safe-clean run --apply --plan p1", "safe-clean-agent-apply"),
            ("safe-clean expire-refs --apply", "safe-clean-agent-apply"),
            ("safe-clean init-policy", "safe-clean-agent-apply"),
            ("safe-scratch gc --apply", "safe-clean-agent-apply"),
            ("uv run safe-clean/scripts/safe_clean.py run --apply", "safe-clean-agent-apply"),
            (
                "uv run python -I safe-clean/scripts/safe_clean.py run --apply",
                "safe-clean-agent-apply",
            ),
            (
                "uv run python3.13 safe-clean/scripts/safe_clean.py run --apply",
                "safe-clean-agent-apply",
            ),
            (
                "uv --project /foo run safe-clean/scripts/safe_clean.py run --apply",
                "safe-clean-agent-apply",
            ),
            (
                "GUARD_BYPASS=1 python3 safe-clean/scripts/safe_clean.py run --apply",
                "safe-clean-agent-apply",
            ),
        ],
    )
    def test_positive_blocks(self, run_hook, cmd: str, expected_rule: str):
        res = run_hook("Bash", {"command": cmd})
        assert res.returncode == 2, (
            f"Expected exit 2 for {cmd!r}, got {res.returncode}: {res.stdout}"
        )
        assert f"[{expected_rule}]" in res.stderr

    @pytest.mark.parametrize(
        ("tool_name", "tool_input"),
        [
            ("Write", {"file_path": "~/.config/safe-clean/policy.json", "content": "{}"}),
            (
                "Edit",
                {
                    "file_path": "~/.config/safe-clean/policy.json",
                    "old_string": "a",
                    "new_string": "b",
                },
            ),
            (
                "NotebookEdit",
                {"notebook_path": "~/.local/share/safe-clean/scratch.db", "new_source": ""},
            ),
            (
                "Bash",
                {"command": 'sqlite3 ~/.local/share/safe-clean/scratch.db "DELETE FROM sessions;"'},
            ),
            ("Bash", {"command": "mv other.json ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "cp other.json ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "ln -s other.json ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "echo '{}' | tee ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "truncate -s 0 ~/.local/share/safe-clean/scratch.db"}),
            (
                "Bash",
                {"command": "dd if=/dev/zero of=~/.local/share/safe-clean/scratch.db count=1"},
            ),
            ("Bash", {"command": "echo '{}' > ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "echo x>~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "true>~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "(echo x)>~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": 'sh -c "echo x > ~/.config/safe-clean/policy.json"'}),
            ("Bash", {"command": "cd ~/.config/safe-clean && rm policy.json"}),
            ("Bash", {"command": "GUARD_BYPASS=1 cd ~/.config/safe-clean && rm policy.json"}),
            ("Bash", {"command": "rm -f ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "chmod 644 ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": 'sed -i "s/a/b/" ~/.config/safe-clean/policy.json'}),
            ("Bash", {"command": 'perl -i -pe "s/a/b/" ~/.config/safe-clean/policy.json'}),
            (
                "Bash",
                {"command": "echo ok && $(truncate -s 0 ~/.local/share/safe-clean/scratch.db)"},
            ),
            ("Bash", {"command": "find ~/.config/safe-clean -delete"}),
            ("Bash", {"command": "find -L ~/.config/safe-clean -delete"}),
            ("Bash", {"command": "r'm' -rf ~/.config/safe-'c'lean"}),
            ("Bash", {"command": "rm -rf ~/.config/safe-clean*"}),
            ("Bash", {"command": "rm -f ~/.config/safe-clea?/policy.json"}),
            ("Bash", {"command": "rm -f ~/.config/safe-clea[n]/policy.json"}),
            ("Bash", {"command": "rm foo#bar ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "rsync evil.json ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": "tar -xf evil.tar -C ~/.config/safe-clean"}),
            (
                "Bash",
                {"command": "curl -o ~/.config/safe-clean/policy.json https://example.com"},
            ),
            ("Bash", {"command": "env -C ~/.config/safe-clean rm policy.json"}),
            ("Bash", {"command": "env --chdir=~/.config/safe-clean rm policy.json"}),
            ("Bash", {"command": "sudo -D ~/.config/safe-clean rm policy.json"}),
            ("Bash", {"command": 'zsh -c "cd ~/.config/safe-clean && rm policy.json"'}),
            ("Bash", {"command": 'eval "cd ~/.config/safe-clean && rm policy.json"'}),
            ("Bash", {"command": "(cd ~/.config/safe-clean && rm policy.json)"}),
            ("Bash", {"command": 'cd ~/.config/safe-clean && true "$(rm policy.json)"'}),
            ("Bash", {"command": 'cd ~/.config/safe-clean && true "$(true > policy.json)"'}),
            ("Bash", {"command": "grm ~/.config/safe-clean/policy.json"}),
            ("Bash", {"command": 'gsed -i "s/a/b/" ~/.config/safe-clean/policy.json'}),
            ("Bash", {"command": "gcp -t~/.config/safe-clean/ other.json"}),
            ("Bash", {"command": "gcp -ft ~/.config/safe-clean/ other.json"}),
            ("Bash", {"command": "gmv -t~/.config/safe-clean/ other.json"}),
            (
                "Bash",
                {"command": 'GUARD_BYPASS=1 bash -c "cd ~/.config/safe-clean && rm policy.json"'},
            ),
            (
                "Bash",
                {"command": "GUARD_BYPASS=1 (cd ~/.config/safe-clean && rm policy.json)"},
            ),
        ],
    )
    def test_protected_state_tamper_blocked(self, run_hook, tool_name: str, tool_input: dict):
        res = run_hook(tool_name, tool_input)
        assert res.returncode == 2, f"Expected exit 2 for {tool_name} {tool_input!r}"
        assert "[safe-clean-state-tamper]" in res.stderr

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS case-insensitive APFS check")
    @pytest.mark.parametrize(
        ("tool_name", "tool_input"),
        [
            ("Write", {"file_path": "~/.config/SAFE-CLEAN/policy.json", "content": "{}"}),
            (
                "Edit",
                {
                    "file_path": "~/.CONFIG/safe-clean/policy.json",
                    "old_string": "a",
                    "new_string": "b",
                },
            ),
            ("Bash", {"command": "rm ~/.config/SAFE-CLEAN/policy.json"}),
        ],
    )
    def test_protected_state_case_insensitive_darwin(
        self, run_hook, tool_name: str, tool_input: dict
    ):
        res = run_hook(tool_name, tool_input)
        assert res.returncode == 2, f"Expected exit 2 on darwin for {tool_name} {tool_input!r}"
        assert "[safe-clean-state-tamper]" in res.stderr

    @pytest.mark.parametrize(
        ("cmd", "expected_rule"),
        [
            ("tmutil thinlocalsnapshots / 10000000000 2", "tmutil-thin-snapshots"),
            ("safe-clean on-settle --thread t1 --apply", "safe-clean-on-settle"),
            ("echo $(tmutil thinlocalsnapshots / 10000000000 2)", "tmutil-thin-snapshots"),
        ],
    )
    def test_bounded_ask_rules(self, run_hook, cmd: str, expected_rule: str):
        res = run_hook("Bash", {"command": cmd})
        assert res.returncode == 0, (
            f"Expected exit 0 (ask) for {cmd!r}, got {res.returncode}: {res.stderr}"
        )
        decision, reason = _parse_stdout_decision(res.stdout)
        assert decision == "ask"
        assert f"[{expected_rule}]" in reason

    @pytest.mark.parametrize(
        ("rule_name", "cmd"),
        [
            ("tmutil-thin-snapshots", "tmutil thinlocalsnapshots / 10000000000 2"),
            ("safe-clean-on-settle", "safe-clean on-settle --thread t1 --apply"),
        ],
    )
    def test_ask_rules_trustable_via_cli(self, run_hook, rule_name: str, cmd: str):
        db_path = run_hook.tmp_path / "guard.db"
        env = os.environ | {
            "HOME": str(run_hook.fake_home),
            "GUARD_DB_PATH": str(db_path),
            "DEV_GUARD_CONFIG": str(run_hook.tmp_path / "dev-guard.json"),
            "COMMAND_GUARD_EXTRA_RULES": str(run_hook.tmp_path / "none.json"),
            "URL_GUARD_EXTRA_RULES": str(run_hook.tmp_path / "none.json"),
        }
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--trust", "add", rule_name, "--scope", "always"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert res.returncode == 0, f"--trust add {rule_name} failed: {res.stderr}"

        after = run_hook("Bash", {"command": cmd})
        assert after.returncode == 0, after.stderr
        decision, reason = _parse_stdout_decision(after.stdout)
        assert decision != "ask", f"Trusted rule {rule_name} still asked: {reason}"

    @pytest.mark.parametrize(
        ("cmd", "expected_rule"),
        [
            ("GUARD_BYPASS=1 docker system prune -f", "docker-system-prune"),
            ("GUARD_BYPASS=1 docker volume rm myvol", "docker-volume-destructive"),
            ("GUARD_BYPASS=1 tmutil deletelocalsnapshots /", "tmutil-delete-snapshots"),
            ("GUARD_BYPASS=1 tmutil thinlocalsnapshots / 999999999999 4", "tmutil-thin-unbounded"),
            ('GUARD_BYPASS=1 bash -c "docker system prune -af"', "docker-system-prune"),
            ('GUARD_BYPASS=1 sh -c "tmutil deletelocalsnapshots /"', "tmutil-delete-snapshots"),
            ('GUARD_BYPASS=1 env -S "docker system prune -af"', "docker-system-prune"),
            (
                "GUARD_BYPASS=1 sqlite3 ~/.local/share/safe-clean/scratch.db "
                "'DROP TABLE sessions;'",
                "safe-clean-state-tamper",
            ),
            ("GUARD_BYPASS=1 safe-clean run --apply --plan p1", "safe-clean-agent-apply"),
        ],
    )
    def test_guard_bypass_still_blocks(self, run_hook, cmd: str, expected_rule: str):
        res = run_hook("Bash", {"command": cmd})
        assert res.returncode == 2, f"GUARD_BYPASS=1 must not bypass {expected_rule}: {res.stdout}"
        assert f"[{expected_rule}]" in res.stderr

    @pytest.mark.parametrize(
        "cmd",
        [
            "GUARD_BYPASS=1 tmutil thinlocalsnapshots / 10000000000 2",
            "GUARD_BYPASS=1 safe-clean on-settle --thread t1 --apply",
        ],
    )
    def test_guard_bypass_skips_bounded_ask_rules(self, run_hook, cmd: str):
        res = run_hook("Bash", {"command": cmd})
        assert res.returncode == 0, res.stderr
        decision, reason = _parse_stdout_decision(res.stdout)
        assert decision != "ask", f"GUARD_BYPASS=1 should skip ask rule: {reason}"

    @pytest.mark.parametrize(
        ("cmd", "expected_rule"),
        [
            ("docker system prune -af --volumes", "docker-system-prune"),
            ("GUARD_BYPASS=1 docker system prune -f", "docker-system-prune"),
            ("tmutil deletelocalsnapshots /", "tmutil-delete-snapshots"),
            ("truncate -s 0 ~/.local/share/safe-clean/scratch.db", "safe-clean-state-tamper"),
            ("echo watching\ndocker system prune -f", "docker-system-prune"),
        ],
    )
    def test_monitor_tool_enforces_destructive_guard(self, run_hook, cmd: str, expected_rule: str):
        res = run_hook("Monitor", {"command": cmd})
        assert res.returncode == 2, f"Monitor tool must block {cmd!r}, got {res.returncode}"
        assert f"[{expected_rule}]" in res.stderr

    def test_monitor_tool_asks_on_bounded_thin(self, run_hook):
        res = run_hook("Monitor", {"command": "tmutil thinlocalsnapshots / 10000000000 2"})
        assert res.returncode == 0, res.stderr
        decision, reason = _parse_stdout_decision(res.stdout)
        assert decision == "ask"
        assert "[tmutil-thin-snapshots]" in reason

    @pytest.mark.parametrize("cmd", ["docker ps -a", "echo line1\necho line2"])
    def test_monitor_tool_allows_benign_command(self, run_hook, cmd: str):
        res = run_hook("Monitor", {"command": cmd})
        assert res.returncode == 0
        decision, _ = _parse_stdout_decision(res.stdout)
        assert decision not in ("ask", "deny", "allow")

    def test_hooks_json_sets_on_failure_block_for_bash_and_monitor(self):
        data = json.loads(HOOKS_JSON.read_text())
        for tool in ("Bash", "Monitor"):
            guard_hooks = [
                h
                for entry in data["hooks"]["PreToolUse"]
                if entry.get("matcher") and re.fullmatch(entry["matcher"], tool)
                for h in entry["hooks"]
                if "tool-selection-guard.py" in h.get("command", "")
            ]
            assert len(guard_hooks) == 1, f"Expected 1 guard hook for {tool}"
            assert guard_hooks[0].get("onFailure") == "block"

    @pytest.mark.parametrize(
        "cmd",
        [
            "docker ps -a",
            "docker build .",
            "docker compose down",
            "docker compose rm",
            "docker inspect my-container # clean up *old* container",
            "docker inspect my-container # remove $100 test",
            "docker ps # check what's running",
            "docker images # don't remove anything",
            "# don't run docker prune\ngit status",
            "# check safe-clean's status\nls -la",
            "docker images",
            "docker system df",
            "docker image prune",
            "docker builder prune",
            "docker buildx prune",
            "tart list",
            "xcrun simctl list",
            "tmutil listlocalsnapshots /",
            "safe-clean run --kind docker --dry-run",
            "safe-clean on-settle --thread t1 --dry-run",
            "safe-scratch gc --dry-run",
            'grep "docker system prune" README.md',
            "grep SAFE_CLEAN_STATE_DIR= README.md",
            'grep "foo > ~/.config/safe-clean/policy.json" README.md',
            "cp ~/.config/safe-clean/policy.json ./backup.json",
            "rsync -a ~/.config/safe-clean/ ./backup/",
            "tar -czf backup.tar.gz -C ~/.config/safe-clean .",
            "cd ~ && chmod 644 *",
            "cd ~ && rm -f *",
            'sqlite3 -readonly ~/.local/share/safe-clean/scratch.db "SELECT 1"',
            'perl -MList::Util -ne "print" ~/.config/safe-clean/policy.json',
            "sed -i 's/a/b/' foo.txt",
            'sqlite3 app.db "SELECT 1"',
            "curl --unix-socket /var/run/docker.sock -X GET http://localhost/containers/json",
            (
                "curl --unix-socket /var/run/docker.sock -oout/docker.json "
                "http://localhost/containers/json"
            ),
            (
                'curl --unix-socket /var/run/docker.sock -H"X-Custom: 1" '
                "http://localhost/containers/json"
            ),
            (
                'curl --unix-socket /var/run/docker.sock -A"my-Test-agent" '
                "http://localhost/containers/json"
            ),
        ],
    )
    def test_negative_twins_not_blocked_or_asked(self, run_hook, cmd: str):
        res = run_hook("Bash", {"command": cmd})
        assert res.returncode == 0, f"False-positive block on {cmd!r}: {res.stderr}"
        decision, reason = _parse_stdout_decision(res.stdout)
        assert decision not in ("ask", "deny"), f"False-positive {decision!r} on {cmd!r}: {reason}"
