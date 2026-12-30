"""Tests for the kill command guard (hooks/kill_guard.py and its use in tool-selection-guard.py).

The hook is fed JSON and its verdict read back. No command under test is ever run.
Processes that the ownership tests need are started here, sleep, and are stopped by PID.
"""

import contextlib
import importlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import time
import tracemalloc
import uuid
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
SCRIPT = HOOKS / "tool-selection-guard.py"
ASK_RULE = "kill-non-claude-process"
BLOCK_RULE = "kill-target-unclear"
SESSION = "1a2b3c4d-2222-3333-4444-5555aaaabbbb"
OTHER_SESSION = "99999999-8888-7777-6666-555555555555"
# Above every real PID on macOS and Linux, so the verdict never depends on the machine.
GONE = "999999999"
CANT_LIST = "Can't list the processes"
SILENT = ("silent", "")


@pytest.fixture
def kg(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    return importlib.import_module("kill_guard")


@pytest.fixture
def verdict(tmp_path):
    """Return a function giving the hook's verdict on a command: silent, allow, ask or block."""

    def run(
        command: str,
        *,
        session_id: str | None = SESSION,
        rules: list | None = None,
        retries: int = 3,
        tool_name: str = "Bash",
        tool_input: dict | None = None,
    ):
        config = tmp_path / "dev-guard.json"
        config.write_text(json.dumps({"command_rules": rules or []}))
        env = os.environ | {
            "GUARD_DB_PATH": str(tmp_path / "guard.db"),
            "DEV_GUARD_CONFIG": str(config),
            "COMMAND_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "URL_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "RTK_DISABLED": "1",
        }
        payload = {
            "tool_name": tool_name,
            "tool_input": tool_input if tool_input is not None else {"command": command},
            "permission_mode": "auto",
        }
        if session_id is not None:
            payload["session_id"] = session_id
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
        )
        if CANT_LIST in result.stdout and retries:  # a stalled machine, not a verdict
            return run(
                command,
                session_id=session_id,
                rules=rules,
                retries=retries - 1,
                tool_name=tool_name,
                tool_input=tool_input,
            )
        assert CANT_LIST not in result.stdout
        if result.returncode == 2:
            return "block", result.stderr
        assert result.returncode == 0, result.stderr
        assert "Traceback" not in result.stderr
        if not result.stdout.strip():
            return "silent", ""
        out = json.loads(result.stdout)["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    return run


@pytest.fixture
def trust(tmp_path):
    """Trust the ask rule in the database that `verdict` uses."""

    def run():
        subprocess.run(
            [sys.executable, str(SCRIPT), "--trust", "add", ASK_RULE, "--scope", "always"],
            env=os.environ | {"GUARD_DB_PATH": str(tmp_path / "guard.db")},
            check=True,
            capture_output=True,
        )

    return run


@pytest.fixture
def orphan(kg):
    """Start sleeping processes whose parent has exited; stop them, by PID, afterwards."""
    started: list[int] = []

    def start(
        session_id: str | None,
        *,
        how: str = "",
        args: tuple[str, ...] = (),
        program: str = sys.executable,
    ) -> int:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
        if session_id is not None:
            env["CLAUDE_CODE_SESSION_ID"] = session_id
        launcher = (
            "import subprocess, sys\n"
            f"p = subprocess.Popen([{program!r}, '-c', 'import time; time.sleep(120)',"
            f" *{args!r}], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
            f" stderr=subprocess.DEVNULL{how})\n"
            "print(p.pid)"
        )
        out = subprocess.run(
            [sys.executable, "-c", launcher], env=env, capture_output=True, text=True, check=True
        )
        pid = int(out.stdout)
        started.append(pid)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:  # until the new program has replaced the launcher
            info = kg.read_start_info(pid)
            if info is not None and info.argv[2:3] == ("import time; time.sleep(120)",):
                return pid
            time.sleep(0.02)
        pytest.fail(f"process {pid} did not start")

    yield start
    for pid in started:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


# ── Whose process is it ──


class TestOwnership:
    @pytest.mark.parametrize(
        "how", ["", ", process_group=0", ", start_new_session=True"], ids=["plain", "pgrp", "sid"]
    )
    def test_orphan_with_our_marker_is_silent(self, verdict, orphan, how):
        assert verdict(f"kill {orphan(SESSION, how=how)}") == SILENT

    def test_orphan_with_other_sessions_marker_asks(self, verdict, orphan):
        action, reason = verdict(f"kill {orphan(OTHER_SESSION)}")
        assert action == "ask" and ASK_RULE in reason

    def test_orphan_without_marker_asks(self, verdict, orphan):
        assert verdict(f"kill {orphan(None)}")[0] == "ask"

    @pytest.mark.parametrize(
        "marker", [SESSION + "0", SESSION[:-1], SESSION.upper(), " " + SESSION, ""]
    )
    def test_only_an_exact_marker_counts(self, verdict, orphan, marker):
        assert verdict(f"kill {orphan(marker)}")[0] == "ask"

    @pytest.mark.parametrize("session_id", [None, ""])
    def test_payload_without_session_id_asks(self, verdict, orphan, session_id):
        assert verdict(f"kill {orphan('')}", session_id=session_id)[0] == "ask"

    def test_marker_in_arguments_is_not_a_marker(self, verdict, orphan):
        pid = orphan(None, args=("", f"CLAUDE_CODE_SESSION_ID={SESSION}"))
        assert verdict(f"kill {pid}")[0] == "ask"

    def test_process_group_of_ours_is_silent(self, verdict, orphan):
        pid = orphan(SESSION, how=", process_group=0")
        for command in (f"kill -- -{pid}", f"kill -9 -{pid}", f"kill -s TERM -- -{pid}"):
            assert verdict(command) == SILENT, command

    def test_process_group_with_a_foreign_member_asks(self, verdict, orphan):
        leader = orphan(SESSION, how=", process_group=0")
        assert verdict(f"kill -- -{leader}") == SILENT
        orphan(OTHER_SESSION, how=f", process_group={leader}")
        assert verdict(f"kill -- -{leader}")[0] == "ask"

    def test_process_group_of_others_asks(self, verdict, orphan):
        pid = orphan(OTHER_SESSION, how=", process_group=0")
        assert verdict(f"kill -TERM -{pid}")[0] == "ask"

    def test_one_foreign_target_decides(self, verdict, orphan):
        ours, other = orphan(SESSION), orphan(OTHER_SESSION)
        assert verdict(f"kill {ours} {ours}") == SILENT
        action, reason = verdict(f"kill {ours} {other}")
        assert action == "ask"
        assert f"PID {other}" in reason

    def test_loops_and_variables_over_our_pids_are_silent(self, verdict, orphan):
        a, b = orphan(SESSION), orphan(SESSION)
        for command in (
            f"for p in {a} {b}; do kill $p; done",
            f"P={a}; kill $P",
            f'P="{a} {b}"\nkill $P',
            f'pids=({a}); pids+=({b}); kill "${{pids[@]}}"',
            f"for p in {a} {b}; do kill -0 $p && kill -9 $p; done; echo done",
        ):
            action, reason = verdict(command)
            assert action in ("silent", "allow"), (command, reason)

    def test_names_are_looked_up_for_real(self, verdict, orphan, tmp_path):
        name = f"kg{uuid.uuid4().hex[:10]}"
        program = tmp_path / name
        program.symlink_to(os.path.realpath(sys.executable))
        orphan(SESSION, program=str(program))
        commands = (f"killall {name}", f"pkill {name}", f"pkill -x {name}", f"killall -m '{name}'")
        for command in commands:
            if sys.platform == "darwin" or "-m" not in command:
                assert verdict(command) == SILENT, command
        orphan(OTHER_SESSION, program=str(program))
        for command in commands:
            assert verdict(command)[0] == "ask", command

    def test_pattern_matching_only_ours_is_silent(self, verdict, orphan):
        tag = f"kg-{uuid.uuid4().hex}"
        orphan(SESSION, args=(tag,))
        for command in (f"pkill -f {tag}", f'pkill -9 -f "{tag}"', f"pkill -f '{tag}'"):
            assert verdict(command) == SILENT, command

    def test_shell_shorthand_in_a_pattern_finds_foreign_processes(self, verdict, orphan):
        tag = f"kg-{uuid.uuid4().hex}"
        orphan(OTHER_SESSION, args=(os.path.expanduser(f"~/{tag}/server"),))
        for command in (
            f"pkill -f ~/{tag}/server",
            f"for n in {{no-such,{tag}}}; do pkill -f $n/server; done",
        ):
            assert verdict(command)[0] == "ask", command

    def test_pattern_matching_a_foreign_process_asks(self, verdict, orphan):
        tag = f"kg-{uuid.uuid4().hex}"
        orphan(SESSION, args=(tag,))
        orphan(OTHER_SESSION, args=(tag,))
        for command in (f"pkill -f {tag}", f'pkill -f "{tag}"', f"sudo -n pkill -TERM -f '{tag}'"):
            assert verdict(command)[0] == "ask", command


class TestOwnershipRules:
    """Rules on a made-up process list, for processes a test must not start for real."""

    ME, CLAUDE, T3 = 500, 400, 300

    def session(self, kg, rows, *, infos=None, session_id=SESSION, markers=(SESSION,)):
        base = {
            1: (0, 1, "/sbin/launchd"),
            self.T3: (1, 300, "/home/u/.t3/runtime/versions/0.1/t3"),
            self.CLAUDE: (self.T3, 400, "claude"),
            450: (self.CLAUDE, 450, "/bin/zsh"),
            self.ME: (450, 450, "python3"),
        }
        table = {pid: kg.Process(*row) for pid, row in (base | rows).items()}
        marked = {}
        for pid, row in (base | rows).items():
            exe, argv = (infos or {}).get(pid, (row[2], (row[2],)))
            marked[pid] = kg.StartInfo(exe, argv, markers)
        return kg.Session(session_id, table, own_pid=self.ME, read_info=marked.get)

    def test_descendant_needs_no_marker(self, kg):
        s = self.session(kg, {600: (450, 600, "/bin/sleep")}, session_id="something-else")
        assert s.owns(600)

    def test_review_finds_the_claude_above_the_hook(self, kg, monkeypatch):
        table = {
            self.CLAUDE: kg.Process(1, 400, "claude"),
            os.getpid(): kg.Process(self.CLAUDE, 400, "python"),
            int(GONE): kg.Process(self.CLAUDE, 600, "/bin/sleep"),
        }
        monkeypatch.setattr(kg, "list_processes", lambda: table)
        assert kg.review(f"kill {GONE}", SESSION) == []

    @pytest.mark.parametrize(
        "markers, ours",
        [
            ((SESSION,), True),
            ((SESSION, SESSION), True),
            ((SESSION, OTHER_SESSION), False),
            ((OTHER_SESSION, SESSION), False),
            ((), False),
        ],
    )
    def test_every_marker_must_match(self, kg, markers, ours):
        s = self.session(kg, {600: (1, 600, "/opt/bin/server")}, markers=markers)
        assert s.owns(600) is ours

    @pytest.mark.parametrize(
        "name, argv",
        [
            ("claude", ("claude",)),
            ("node", ("node", "/opt/lib/Claude-Code/cli.js")),
            ("bun", ("bun", "/opt/claude/cli.js")),
            ("node", ("node", "/opt/bin/claude.mjs")),
            ("node", ("node", "--", "/opt/bin/claude.mjs")),
            ("node", ("node", "--no-warnings", "/opt/bin/claude.mjs")),
            ("node", ("node", "/opt/homebrew/lib/node_modules/@anthropic-ai/claude-code/cli.js")),
            (
                "node",
                (
                    "node",
                    "-r",
                    "./preload.js",
                    "/opt/lib/node_modules/@anthropic-ai/claude-code/dist/cli.js",
                ),
            ),
            (
                "bun",
                ("bun", "--preload", "./init.ts", "/Users/u/.local/share/claude/versions/2.1.0"),
            ),
            ("/home/u/.local/share/claude/versions/2.1.0", ("x",)),
            ("/opt/homebrew/bin/claude", ("claude",)),
        ],
    )
    def test_finds_the_sessions_claude(self, kg, name, argv):
        s = self.session(
            kg, {self.CLAUDE: (self.T3, 400, name)}, infos={self.CLAUDE: ("/opt/x", argv)}
        )
        assert s.claude_pid == self.CLAUDE

    def test_without_a_claude_above_only_the_marker_counts(self, kg):
        rows = {self.CLAUDE: (self.T3, 400, "make"), 600: (1, 600, "/x/a"), 601: (450, 601, "b")}
        s = self.session(kg, rows, markers=())
        assert s.claude_pid is None
        assert not s.owns(600)
        assert not s.owns(601)
        assert self.session(kg, rows).owns(600)

    def test_an_ordinary_node_is_not_claude(self, kg):
        rows = {self.CLAUDE: (self.T3, 400, "node")}
        s = self.session(kg, rows, infos={self.CLAUDE: ("/opt/x", ("node", "/x/server.js"))})
        assert s.claude_pid is None

    @pytest.mark.parametrize(
        ("name", "argv"),
        [
            ("node", ("node", "/Users/u/personal-claude-marketplace/server.js")),
            ("node", ("node", "/Users/u/personal-claude-marketplace/cli.js")),
            ("node", ("node", "/Users/u/app/index.js", "--agent", "claude")),
            ("bun", ("bun", "/Users/u/t3/harness.js", "claude")),
            ("node", ("node", "-e", "console.log('/claude/versions/2.1.0')")),
            ("node", ("node", "--eval", "require('@anthropic-ai/claude-code/cli.js')")),
            ("node", ("node", "--")),
            ("node", ("node", "-v")),
        ],
    )
    def test_unrelated_node_or_bun_mentioning_claude_is_not_claude(self, kg, name, argv):
        rows = {self.CLAUDE: (self.T3, 400, name), 601: (self.CLAUDE, 601, "worker")}
        s = self.session(kg, rows, markers=(), infos={self.CLAUDE: (f"/opt/bin/{name}", argv)})
        assert s.claude_pid is None
        assert not s.owns(601)

    def test_list_processes_returns_empty_on_nonzero_ps(self, kg, monkeypatch):
        monkeypatch.setattr(
            kg.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                a[0], returncode=1, stdout="100 1 100 init\n", stderr="ps failed"
            ),
        )
        assert kg.list_processes() == {}

    def test_list_processes_skips_non_numeric_lines(self, kg, monkeypatch):
        monkeypatch.setattr(
            kg.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(
                a[0],
                returncode=0,
                stdout="PID PPID PGID COMM\n100 1 100 init\nbad x y foo\n",
                stderr="",
            ),
        )
        assert kg.list_processes() == {100: kg.Process(1, 100, "init")}

    def test_describes_targets(self, kg):
        s = self.session(kg, {})
        assert "calling shell's group" in s.describe(0)
        assert "not running" in s.describe(777)
        assert "claude" in s.describe(self.CLAUDE)

    def test_a_description_stays_on_one_line_and_short(self, kg):
        argv = ("python3", "-c", "import x\n\x1b[2Jx()", "y" * 200)
        s = self.session(kg, {600: (1, 600, "python3")}, infos={600: ("/opt/bin/python3", argv)})
        text = s.describe(600)
        assert text.startswith("PID 600 (python3 -c import x  [2Jx() yyy")
        assert text.endswith("y...)") and len(text) == len("PID 600 (") + 100 + len("...)")

    def test_a_description_shows_no_environment(self, kg):
        # A title that fills the place of the arguments makes the environment look like more.
        argv = ("next-server", "API_KEY=secret\nwords", "--token", "x")
        s = self.session(kg, {600: (1, 600, "node")}, infos={600: ("/opt/bin/node", argv)})
        assert s.describe(600) == "PID 600 (next-server API_KEY=... --token x)"

    def test_the_nearest_claude_is_the_session(self, kg):
        rows = {
            350: (self.T3, 350, "claude"),
            self.CLAUDE: (350, 400, "claude"),
            600: (350, 600, "/x/a"),
            601: (self.CLAUDE, 601, "/x/b"),
        }
        s = self.session(kg, rows, markers=())
        assert s.claude_pid == self.CLAUDE
        assert not s.owns(600)
        assert s.owns(601)

    def test_nested_claude_must_be_a_descendant(self, kg):
        s = self.session(kg, {600: (450, 600, "claude"), 601: (1, 601, "claude")})
        assert s.owns(600)
        assert not s.owns(601)

    def test_our_own_claude_and_pid_one_are_never_ours(self, kg):
        s = self.session(kg, {})
        assert not s.owns(self.CLAUDE)
        assert not s.owns(1)
        assert not s.owns(0)

    @pytest.mark.parametrize(
        "name",
        [
            "claude",
            "/opt/homebrew/bin/claude",
            "/home/u/.local/share/claude/versions/2.1.0",
            "/home/u/.t3/runtime/versions/0.1.15/t3",
            "t3-resource-monitor",
            "/Applications/T3 Code.app/Contents/MacOS/T3 Code",
            "T3Code Helper",
            "gpg-agent",
            "keyboxd",
            "/opt/homebrew/bin/sccache",
            "ollama",
            "OrbStack Helper",
            "buck2d[workspace]",
            "scdaemon",
            "-screen",
            "SCREEN",
            "zellij",
            "containerd-shim",
            "colima",
            "limactl",
            "watchman",
            "gvproxy",
            "bazel(workspace)",
            "PM2 v5.4: God Daemon (/home/u/.pm2)",
            "gradle",
            "/Applications/Docker.app/Contents/MacOS/vpnkit",
            "dirmngr",
            "/usr/bin/ssh-agent",
            "-/opt/homebrew/bin/tmux",
            "tmux: server",
            "/opt/android/platform-tools/adb",
            "dockerd",
            "podman",
            "vfkit",
            "com.docker.backend",
            "Docker Desktop Helper",
            "/opt/homebrew/Caskroom/sbx/1.0/Sbx.app/Contents/libexec/docker-docklet",
            "/Applications/Docker.app/Contents/MacOS/com.docker.backend",
            # `open` hands the session ID on to an app, and that to all it starts.
            "/Applications/iTerm.app/Contents/MacOS/iTerm2",
            "/home/u/Library/Application Support/iTerm2/iTermServer-3.7.10",
            "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal",
            "/home/u/Applications/Some Editor.app/Contents/MacOS/editor",
        ],
    )
    def test_marker_never_counts_for_claude_t3_or_shared_helpers(self, kg, name):
        # Neither for the process itself, nor for anything running below it.
        rows = {
            600: (1, 600, name),
            601: (600, 601, "/bin/zsh"),
            602: (601, 602, "/opt/bin/server"),
        }
        s = self.session(kg, rows)
        assert not any(map(s.owns, rows))

    @pytest.mark.parametrize(
        "exe, argv",
        [
            ("/opt/bin/node", ("node", "/x/node_modules/@anthropic-ai/claude-code/cli.js")),
            ("/opt/bin/node", ("node", "/opt/homebrew/bin/claude", "-p")),
            ("/opt/bin/node", ("node", "--no-warnings", "/x/@anthropic-ai/claude-code/cli.js")),
            ("/opt/bin/bun", ("bun", "/opt/homebrew/bin/claude")),
            ("/opt/bin/deno", ("deno", "/opt/homebrew/bin/claude")),
            ("/opt/bin/node", ("node", "/home/u/.t3/runtime/versions/0.1/server.js")),
            ("/opt/jdk/bin/java", ("java", "-cp", "x.jar", "org.gradle.launcher.GradleDaemon")),
            ("/opt/jdk/bin/java", ("java", "org.jetbrains.kotlin.daemon.KotlinCompileDaemon")),
            ("/opt/jdk/bin/java", ("java", "org.mvndaemon.mvnd.daemon.Server")),
            ("/opt/homebrew/bin/op", ("op", "daemon", "--timeout", "5m")),
            ("/opt/homebrew/bin/sbx", ("/opt/homebrew/bin/sbx", "daemon", "start")),
            ("/opt/bin/turbo", ("turbo", "--skip-infer", "daemon")),
            ("/opt/bin/node", ("npm exec @x/mcp@latest --port 8000", "")),
            ("/opt/bin/node", ("node", "/x/.bin/docs-mcp", "--transport", "http")),
            ("/opt/bin/node", ("node", "/x/.bin/docs-mcp", "--http")),
            ("/opt/bin/python", ("python", "/x/y", "start-mcp-server", "--port", "9000")),
            ("/opt/bin/python", ("python", "/x/serve.py", "/x/docs-mcp/.mcp.json")),
            ("/usr/bin/ssh", ("ssh: /home/u/.ssh/cm-host [mux]",)),
            ("/opt/bin/node", ("node", "/x/node_modules/nx/src/daemon/server/start.js")),
            ("/opt/x", ("claude",)),
            # The name shown by `ps` can be changed by the process, its file can not.
            ("/opt/cask/claude", ("worker",)),
        ],
    )
    def test_recognises_claude_t3_and_shared_helpers_by_arguments(self, kg, exe, argv):
        s = self.session(kg, {600: (1, 600, "worker")}, infos={600: (exe, argv)})
        assert not s.owns(600)

    def test_plain_orphan_counts(self, kg):
        s = self.session(kg, {600: (1, 600, "/x/claude-marketplace/.venv/bin/python")})
        assert s.owns(600)

    @pytest.mark.parametrize(
        "argv",
        [
            ("op", "run", "--", "npm", "run", "dev"),
            ("python", "/x/daemon/run.py", "--daemon"),
            ("node", "/x/src/daemon.js"),
            ("node", "/x/docs-mcp/node_modules/.bin/vite", "--port", "3000"),
            ("node", "/x/docs-mcp/build/mcp.js"),
            ("vim", "/x/docs-mcp/README.md"),
            ("/x/Python.framework/Versions/3/Resources/Python.app/Contents/MacOS/Python", "a.py"),
            ("/x/Caches/ms-playwright/Chromium.app/Contents/MacOS/Chromium", "--headless"),
            ("ssh", "-N", "-L", "3000:localhost:3000", "host"),
        ],
    )
    def test_ordinary_orphans_that_look_like_a_daemon_count(self, kg, argv):
        rows, infos = {600: (1, 600, argv[0])}, {600: (f"/opt/bin/{argv[0]}", argv)}
        assert self.session(kg, rows, infos=infos).owns(600)

    def test_a_loop_in_the_process_list_ends(self, kg):
        class Table(dict):
            lookups = 0

            def __getitem__(self, pid):
                self.lookups += 1
                assert self.lookups < 100, "went round in a circle"  # instead of filling the memory
                return super().__getitem__(pid)

        table = Table({600: kg.Process(601, 600, "a"), 601: kg.Process(600, 600, "b")})
        assert not kg.Session(SESSION, table, own_pid=1, read_info=lambda _: None).owns(600)

    def test_an_unreadable_orphan_does_not_count(self, kg):
        table = {600: kg.Process(1, 600, "/opt/bin/server")}
        assert not kg.Session(SESSION, table, own_pid=1, read_info=lambda _: None).owns(600)

    @pytest.mark.parametrize(
        "name", ["opencode", "openssl", "t3x", "claudette", "adbd2", "my-tmux"]
    )
    def test_similar_names_are_not_shared(self, kg, name):
        assert self.session(kg, {600: (1, 600, f"/opt/bin/{name}")}).owns(600)

    def test_child_of_a_vanished_parent_does_not_count(self, kg):
        assert not self.session(kg, {600: (599, 600, "/opt/bin/server")}).owns(600)

    def test_group_needs_every_member(self, kg):
        s = self.session(kg, {600: (1, 600, "/x/a"), 601: (450, 600, "/x/b")})
        assert s.owns_group(600)
        assert not s.owns_group(777)
        assert not s.owns_group(400)
        s = self.session(kg, {600: (1, 600, "/x/a"), 601: (1, 600, "ssh-agent")})
        assert not s.owns_group(600)

    def test_reads_the_start_environment_of_a_real_process(self, kg, orphan):
        info = kg.read_start_info(orphan(SESSION, args=("one", "")))
        assert info is not None
        assert info.session_ids == (SESSION,)
        assert info.argv[-2:] == ("one", "")

    @pytest.mark.parametrize(
        "arguments, argv",
        [
            (b"node\0server.js\0", ("node", "server.js")),
            # a title that the program set, with the rest of the old arguments blanked
            (b"npm run dev\0\0\0\0\0", ("npm run dev", "")),
            (b"next-server (v15.0.0)\0" + b"\0" * 40, ("next-server (v15.0.0)", "")),
        ],
    )
    def test_reads_the_marker_behind_a_title(self, kg, arguments, argv):
        environment = b"A=1\0CLAUDE_CODE_SESSION_ID=%s\0B=2\0" % SESSION.encode()
        apple = b"\0executable_path=/x\0CLAUDE_CODE_SESSION_ID=no\0"
        data = (2).to_bytes(4, sys.byteorder) + b"/opt/bin/node\0\0\0"
        info = kg._parse_procargs(data + arguments + environment + apple)
        assert info == kg.StartInfo("/opt/bin/node", argv, (SESSION,))

    @pytest.mark.parametrize("readable", [True, False])
    def test_reads_linux_processes(self, kg, monkeypatch, readable):
        files = {
            "/proc/600/cmdline": b"node\0server.js\0\0",
            "/proc/600/environ": b"A=1\0CLAUDE_CODE_SESSION_ID=%s\0" % SESSION.encode(),
        }

        def fake_open(path, mode):
            assert mode == "rb"
            if path not in files or not readable and path.endswith("environ"):
                raise PermissionError(path)
            return io.BytesIO(files[path])

        monkeypatch.setattr(kg, "open", fake_open, raising=False)
        monkeypatch.setattr(kg.os, "readlink", lambda path: "/usr/bin/node")
        monkeypatch.setattr(kg.sys, "platform", "linux")
        argv = ("node", "server.js", "")
        expected = kg.StartInfo("/usr/bin/node", argv, (SESSION,))
        assert kg.read_start_info(600) == (expected if readable else kg.StartInfo("", argv, ()))
        assert kg.read_start_info(601) is None

    def test_keeps_every_marker(self, kg):
        env = [b"CLAUDE_CODE_SESSION_ID=a", b"X=1", b"CLAUDE_CODE_SESSION_ID=b"]
        assert kg._start_info(b"", [], env).session_ids == ("a", "b")

    def test_unreadable_process_gives_nothing(self, kg):
        assert kg.read_start_info(int(GONE)) is None


# ── Commands that kill ──


class TestReadingCommands:
    """find_kills on shell syntax that is easy to get wrong."""

    @pytest.mark.parametrize(
        "command, pids",
        [
            ('SUDO=""; $SUDO kill 5', [5]),
            ("case $x in a) cat <<E ;;\nkill 1\nE\nb) kill 7;; esac", [7]),
            ("foo (bar)); kill 5", [5]),
            ("$(foo (bar)); kill 5", [5]),
            ("time { kill 5; }", [5]),
            ("/usr/bin/time -l kill 5", [5]),
            ("cat < <(pgrep x); kill 5", [5]),
            ("kill -VTALRM 5", [5]),
            ("for x (5 6) kill $x", [5, 6]),
            ("select p in 5 6; do kill $p; done", [5, 6]),
            ("declare -a a=(5 6); kill ${a[@]}", [5, 6]),
            ("if [[ -n $x && $y > 3 ]]; then kill 5; fi", [5]),
            ("kill 5&", [5]),
            ('echo "${x:-$(kill 5)}"', [5]),
            ("x=5 y=6; kill $x$y", [56]),
            ("P=5; P=6 true; kill $P", [5]),
            ("P=5; { P=6; }; kill $P", [5, 6]),
            ("sudo -u root -- env X=1 nohup kill 5", [5]),
            ("find . -exec kill 5 + -exec kill 6 \\;", [5, 6]),
            ("function f { kill 5; }", [5]),
            ("f() (kill 5)", [5]),
            ("{ kill 5 ; } 2>/dev/null &", [5]),
            ("ls &>/dev/null; kill 5", [5]),
            ("kill $(jobs -p) 5", [5]),
            ("kill $'5' $\"6\"", [5, 6]),
            ("bash -euo pipefail -c 'kill 5'", [5]),
            ('env -S "kill 5"', [5]),
            ("kill() { :; }; kill 5", [5]),
            ("NAME=${N//'\"'/}; kill 5", [5]),
            ('y="${x//\'"\'/}"; kill 5', [5]),
            ("y=${x%'}'}; kill 5", [5]),
            ('y="${x:-it\'s}"; kill 5', [5]),
            ('y="${x:-it\'s}"; z="${x#\'}\'}"; kill 5', [5]),
            ("if [[ -d x ]] then\n true\nfi\nkill 5", [5]),
            ("if [[ -d x ]] { kill 5 }", [5]),
            ("if [[ $x == (#i)a(b|c) ]]; then kill 5; fi", [5]),
            ("[[ $x =~ ^(a|b)$ ]] && kill 5 # kill 6", [5]),
            ("(# kill 6\nkill 5)", [5]),
            ("sudo -nu postgres kill 5", [5]),
            ("sudo -iu postgres kill 5", [5]),
            ("sudo --user root --group=wheel kill 5", [5]),
            ("sudo -uroot kill 5", [5]),
            ("sudo X=1 kill 5", [5]),
            ("env | grep x; kill 5", [5]),
            ("cat f | head -5\nkill 5", [5]),
            ("fish -c 'echo (x); kill 5; f ()'", [5]),
            ('cat <<E"O"F\n$(kill 7)\nEOF\nkill 5', [5]),
            ("srv |\n  tee log &\nkill 5", [5]),
            ("srv | P=5; kill 6", [6]),
            ("f() { :; }\ng ( ) { kill 5; }", [5]),
            ("timeout $((60*5)) kill 5; env $(cat .env | xargs) kill 6", [5, 6]),
            ("cd x && \\\n  for p in 5 6; do kill $p; done", [5, 6]),
            ("sudo $OPTS kill -9 5; nice $N -n 5 A=1 kill 6", [5, 6]),
            ("echo | sudo -S -p '' kill 5; sudo -p \"\" kill 6", [5, 6]),
            ("bash - <<E\nkill 5\nE", [5]),
            ("sh /dev/stdin <<< 'kill 5'", [5]),
            ("${RUNNER:-sudo -n} kill 5", [5]),
            ("su bob --command 'kill 5'", [5]),
            ("cat <<E\r\nx\r\nE\r\nkill 5", [5]),
            ('cmd=(kill); cmd+=(-9 5); "${cmd[@]}"', [5]),
            # programs that the command looks up, or takes from a variable with a default
            ("$(which kill) 5; `command -v kill` 6", [5, 6]),
            ('K=$(which kill 2>/dev/null)\n"$K" -9 5', [5]),
            ('K=$(which kill); eval "cd /x; $K 5"; eval "$K 6"', [5, 6]),
            ("SH=$(command -v bash); $SH -c 'kill 5'", [5]),
            ("S=${S:-sudo -n}; $S kill 5", [5]),
            (f"timeout 9 bash -c '{'make x; ' * 900}kill 5'", [5]),
            ("kill -0 -9 1234", [1234]),
            ("kill -- 1234; kill -9 -- 1235 1236", [1234, 1235, 1236]),
            ("kill -- -0 1234", [0, 1234]),
            ("kill -9 -0 1234", [0, 1234]),
            ("kill -s 0 -s 9 1234; kill -00 1235", [1234, 1235]),
            ('MSG="kill it"; MSG="$MSG now"; git commit -m "$MSG"; kill 5', [5]),
            ('P=5; P="$P 6"; P+=" 7"; kill -9 $P', [5, 6, 7]),
            ("A=5; B=$A; C=$B; D=$C; E=$D; F=$E; G=$F; H=$G; kill $H", [5]),
            ("cat <<-EOF\n\tkill 7\n\tEOF\nkill 5", [5]),
            ("sudo -s <<EOF\nkill 5\nEOF", [5]),
            ("sudo su - bob <<EOF\nkill 5\nEOF", [5]),
            ('kill_cmd="kill 5"; eval $kill_cmd', [5]),
            ('A=5; B="kill $A"; C="$B"; eval "$C"', [5]),
            ("for i in 1 2; do P+=\"$i \"; done; P+='7 '; kill $P", [1, 2, 7]),
            ("runuser -u bob -- kill 5; chronic kill 6", [5, 6]),
            ("env - kill 5", [5]),
            ("bash -noprofile -norc -c 'kill 5'", [5]),
            ("foreach p (5 6) kill $p; end", [5, 6]),
            ("for x\ndo\n kill 5\ndone", [5]),
            ("p=(5 # one\n 6); kill ${p[@]}", [5, 6]),
            ("x=$(cat <<E\nkill 7\nE)\nkill 5", [5]),
            ("cat <<E\n\\$(kill 7) `kill 5`\nE", [5]),
            ("ki\\\nll 5; echo a\\\nb; kill 6", [5, 6]),
            ('echo "\\x `kill 5`"', [5]),
            ('p=(5 6); kill "${p[@]:-}"; kill "${p[@]+"${p[@]}"}"', [5, 5, 6, 6]),
            ('declare -A p=([web]=5 [api]=6); kill "${p[@]}"', [5, 6]),
            ('p=([$i]=5 ["$s"]=6); kill ${p[@]}', [5, 6]),
            ("i=0; p[$i]=5; kill ${p[$i]}", [5]),
            ('p["$s"]=5; p[${s}]=6; p[$((n+1))]=7; kill "${p[a]}"', [5, 6, 7]),
            ("p[${#p[@]}]=5; kill ${p[@]}", [5]),
            ("a=(5 6); kill $a[1]", [5, 6]),
            ('kill "5"; echo "\\\\"; kill 6', [5, 6]),
            ("function f() { kill 5; }", [5]),
            ('x=${y:-`true`}; x=${y:-\\}}; x=${y:-"}"}; kill 5', [5]),
            ("echo $(( (1 + 2) * 3 )); kill 5", [5]),
            ("kill 12345>/dev/null", [12345]),
            ("kill -9 12345 12346>/dev/null 2>&1 || true", [12345, 12346]),
            ("kill 12345>>log; kill 12346>&2; kill 12347<&-", [12345, 12346, 12347]),
            ("kill 12345 2>/dev/null; kill 12346 1>&2", [12345, 12346]),
            ("fish -c 'test -f x; and kill 5; or kill 6'", [5, 6]),
            ("fish -c 'not kill 5'", [5]),
            ("fish -c 'set p 5; kill $p'", [5]),
            ("fish -c 'set -gx p 5 6; set --append p 7; kill -9 $p'", [5, 6, 7]),
            ("set -euo pipefail; set -- a b; set -x; P=5; kill $P", [5]),
            ("fish -c 'for p in 5 6; kill $p; end'", [5, 6]),
            ("case $x in a) true;; b) kill 5\nesac; kill 6", [5, 6]),
            ("bash --rcfile x -c 'kill 5'", [5]),
            ('pids=(5 6); for i in 0 1; do kill "${pids[$i]}"; done', [5, 6]),
            ("jobs -p | xargs kill 5", [5]),
            ("$SUDO kill 5", [5]),
            ("SUDO=$(command -v sudo); ${SUDO} -n kill 5", [5]),
            ("su -c 'kill 5'", [5]),
            ("su - bob -c 'kill 5'", [5]),
            ("watch -n 1 'kill 5'", [5]),
            ("flock -w 3 /x kill 5", [5]),
            ("flock /x -c 'kill 5'", [5]),
            ("rtk kill 5; rtk proxy kill 6", [5, 6]),
            ("genv kill 5; gnohup gkill 6; gtimeout 1 kill 7", [5, 6, 7]),
            ("fish --command 'kill 5'", [5]),
            ("source /dev/stdin <<< 'kill 5'", [5]),
            ("repeat 3 kill 5", [5]),
            ("coproc W { kill 5; }", [5]),
            ("parallel ::: 'kill 5' 'kill 6'", [5, 6]),
            ("P=5; P=6 bash -c 'kill $P'", [5, 6]),
            ("env P=6 bash -c 'kill $P'", [6]),
            ("P=5; kill ${P:-}; kill ${P:?no pid}", [5, 5]),
            ('a=(5 6); for p in "${a[@]}"; do kill $p; done', [5, 6]),
            ('a=(5); a=("${a[@]}" 6); kill "${a[@]}"', [5, 6]),
            ('a=(kill 5); sh -c "${a[*]}"', [5]),
            ('a=(); kill "${a[@]}"', []),
            (". ./x.env; P=5; kill $P", [5]),
            ("kill {5,6}", [5, 6]),
            ("echo a\\;kill 5", []),
            ("echo '`kill 5`'", []),
            ("awk '/kill/ {print}' f | sort", []),
            ("grep kill f | bash x.sh", []),
        ],
    )
    def test_finds_exactly_these_pids(self, kg, command, pids):
        calls = kg.find_kills(command)
        assert sorted(p for c in calls for p in c.pids) == pids
        assert not any(c.unclear or c.groups or c.searches for c in calls)

    @pytest.mark.parametrize(
        "command",
        [
            'eval "$(pgrep x | sed s/^/kill /)"',
            "cat <<EOF | sh\nkill 5\nEOF",
            "for ((i=1;i<5;i++)); do kill $i; done",
            "printf -v P 5; kill $P",
            "unset P; kill $P",
            "kill <(echo 5)",
            "kill ٥",
            "kill 5*",
            "pkill -Zf foo",
            "env $(cat .env) kill $p",
            "flock $OPTS $LOCK kill $p",
            'sh -c "kill \\$p"',
            "timeout $T kill $(cat pid)",
            'pkill -f "job-$$"',
            # a kill command or its options, put together in a variable
            'CMD="kill -9"; for p in $(pgrep x); do CMD="$CMD $p"; done; $CMD',
            'CMD="kill -9"; for p in $(pgrep x); do CMD+=" $p"; done; $CMD',
            'CMD="sudo kill"; CMD="$CMD $(cat pid)"; eval "$CMD"',
            'ARGS="-f"; ARGS="$ARGS vite"; pkill $ARGS',
            'ARGS="-9"; ARGS+=" -f vite"; pkill $ARGS',
            "killall -k foo",
            "P=5; echo ${P:=6}; Q=${R:=7}; kill $R",
            'kill "\\$P"',
            "source <(echo kill 5)",
            "$(which -a kill | head -1) 5",
            "PK=$(type -a pkill | cut -c10-); $PK -f vite",
            "X=$(command -v gxargs || echo xargs); pgrep x | $X -r kill",
            "P=${P:-5}; kill $P",
            'c="sudo "; c+="kill 5"; $c',
            "K=$(dirname $(which kill)); $K/$TOOL 5",
            'printf -v c "kill %s" 5; $c',
            "pgrep x | xargs $OPTS kill",
            "pgrep x | xargs -r $SUDO kill -9",
            "cat <<-EOF\n\tbody\n\tEOF\nkill $p",
            "cat <<-'EOF'\n\tbody\n\tEOF\nkill $p",
            'bash <<EOF\npkill -f "\\$(cat name)"\nEOF',
            "bash <<EOF\nkillall \\$X\nEOF",
            "fd -e pid -x sh -c 'kill $(cat {})'",
            "fd -e pid -X pkill -F {}",
            'P=12; P+="5 "; kill $P',
            'A=x; NAME=web; eval "$A $(cat f)"; eval "$(cat .env)"; pkill $NAME',
            "xargs -- kill < pids; sh -- script",
            "bash < <(echo 'kill 5')",
            "bash <(echo 'kill 5')",
            "echo 'kill 5' | parallel",
            "echo 'kill 5' | xargs -I{} sh -c '{}'",
            'NAME=web; export "NAME=$X"; pkill "$NAME"',
            'for f in scripts/*.sh; do pkill -f "$f"; done',
            'a=(scripts/*.sh); for f in "${a[@]}"; do pkill -f "$f"; done',
            'for f in x/worke?.sh; do pkill -f "$f"; done',
            "pkill -f scripts/*.sh",
            "killall [a-c]*",
            f"for a in {' '.join(map(str, range(10, 50)))}; do kill $a$a; done",
            "a=(1); kill $a[$(echo 1)]",
            'NAME=web; . ./.env; pkill -f "$NAME"',
            "NAME=web; source .env && pkill $NAME",
            "NAME=web; export $(cat .env); pkill $NAME",
            'NAME=web; eval "$(cat .env)"; pkill $NAME',
            "pkill -f ~bob/server",
            "pkill -f {a,b{c,d}}",
            "pkill -f x{1..3}",
            'pkill -f {a,"$b"}',
            "pgrep x | parallel kill",
            "parallel -j 4 kill ::: 5 6",
            "ps aux | awk '{print \"kill \" $2}' |\n  sh",
            "cat <<E |\nkill 5\nE\nsh",
            "{ ps aux | awk '{print \"kill \" $2}'; } | sh",
            "for p in 1 2; do printf 'kill %s\\n' $p; done | sh",
            "while read p; do echo kill $p; done < f | bash",
            "if true; then echo kill 5; fi | sh",
            "case $x in a) echo kill 5;; esac | sh",
            'CMDS=$(ps aux | awk \'{print "kill " $2}\'); eval "$CMDS"',
            'CMDS=$(echo kill 5); sh <<< "$CMDS"',
            'CMDS=$(echo kill 5); bash -c "cd /; $CMDS"',
            'CMDS=$(echo kill 5); MORE="$CMDS"; echo "$MORE" | sh',
            "CMDS='kill 5'; echo \"$CMDS\" | sh",
            "ps aux | awk '/foo/{cmd=\"kill \" $2; system(cmd)}'",
            "ps aux | awk '{c=\"kill \" $2; c | getline}'",
            'cmd=(kill $(pgrep x)); "${cmd[@]}"',
            'args=(-f web); . ./env; pkill "${args[@]}"',
            "pkill --bogus foo",
            "pgrep x | xargs -0n1 kill",
            "pgrep x | xargs -0I{} sh -c 'kill {}'",
        ],
    )
    def test_unclear(self, kg, command):
        assert any(c.unclear for c in kg.find_kills(command))

    @pytest.mark.parametrize(
        "command, search",
        [
            ("pkill node", ("node",)),
            ("pkill -9 -f 'a b'", ("-f", "a b")),
            ("pkill -xfn foo", ("-x", "-f", "foo")),
            ("pkill -no --newest foo", ("foo",)),
            ("pkill --echo -$SIG foo", ("foo",)),
            ("pkill -f ~/bin/server", ("-f", os.path.expanduser("~/bin/server"))),
            ('APP=~/bin/x; pkill -f "$APP"', ("-f", os.path.expanduser("~/bin/x"))),
            ('pkill -f "$HOME/x"', ("-f", os.path.expanduser("~/x"))),
            ("pkill -f '~/x'", ("-f", "~/x")),
            ("pkill -f 'a.*b[0-9]?'", ("-f", "a.*b[0-9]?")),
            ('NAME=x; export "NAME=x"; pkill $NAME', ("x",)),
            ("gpkill foo", ("foo",)),
            ("pkill -i foo", ("-i", "foo")),
            ("pkill -v foo", ("-v", "foo")),
            ("pkill -ni foo", ("-i", "foo")),
            ('bash <<EOF\nNAME=node\npkill -x "\\$NAME"\nEOF', ("-x", "node")),
            ("sudo bash <<EOF\nfor n in node; do pkill -x \\$n; done\nEOF", ("-x", "node")),
            ("pkill -RTMIN+8 waybar", ("waybar",)),
            ("pkill --signal=HUP --older 5 foo", ("foo",)),
            ("pkill -SIGTERM -P 5", ("-P", "5")),
            ("pkill -- -x", ("--", "-x")),
            ("pkill -f a,b", ("-f", "a,b")),
            ('pkill -f "a \\(10\\*5"', ("-f", "a \\(10\\*5")),
            ("sudo $OPTS pkill -f vite", ("-f", "vite")),
            ('pkill -f ""', ("-f", "")),
            ('args=(-f); args+=("vite --port 1"); pkill "${args[@]}"', ("-f", "vite --port 1")),
            ('args=(-f); args=("${args[@]}" vite); pkill "${args[@]}"', ("-f", "vite")),
            ("pkill --older=60 -f vite", ("-f", "vite")),
            ('"$(command -v pkill)" -f foo', ("-f", "foo")),
            ("PK=$(command -v pkill || true); $PK -f vite", ("-f", "vite")),
            ("pkill --signal HUP --full x", ("--full", "x")),
        ],
    )
    def test_pkill_is_looked_up_with_its_own_options(self, kg, command, search):
        (call,) = kg.find_kills(command)
        assert call.searches == [search]

    def test_the_advised_lookup_shows_no_environment(self, kg):
        # On macOS `pgrep -l` prints variables of programs that set their own title.
        (decision,) = kg.review("kill $p", SESSION)
        assert "pgrep" not in decision.message and "ps -axo pid,args" in decision.message

    @pytest.mark.parametrize("options", ["-0", "--signal 0", "--signal=0", "-0 -f"])
    def test_pkill_with_signal_0_looks_nothing_up(self, kg, options):
        (call,) = kg.find_kills(f"pkill {options} node")
        assert not call.searches and not call.unclear

    def test_glob_advice(self, kg):
        (decision,) = kg.review("pkill -f scripts/*.sh", SESSION)
        assert "in quotes" in decision.message
        (decision,) = kg.review("kill $p", SESSION)
        assert "in quotes" not in decision.message

    @pytest.mark.parametrize("failure", [OSError, subprocess.TimeoutExpired("x", 1), 2, -6])
    @pytest.mark.parametrize(
        "command, program",
        [
            ("pkill -f foo", "ps"),
            ("pkill -f foo", "pgrep"),
            ("killall foo", "pgrep"),
            ("kill 5", "ps"),
            ("kill -- -5", "ps"),
        ],
    )
    def test_failing_lookups_ask(self, kg, monkeypatch, failure, command, program):
        def run(args, **_):
            if args[0] != program:
                return subprocess.CompletedProcess(args, 0, "1 0 1 init\n", "")
            if isinstance(failure, int):
                return subprocess.CompletedProcess(args, failure, "", "")
            raise failure

        monkeypatch.setattr(kg.subprocess, "run", run)
        (decision,) = kg.review(command, SESSION)
        assert decision.action == "ask"
        assert CANT_LIST in decision.message

    def test_the_question_says_how_many_it_leaves_out(self, kg, monkeypatch):
        first = int(GONE)
        pids = [str(first - n) for n in range(8)]
        table = {int(pid): kg.Process(1, first, "x") for pid in pids}
        monkeypatch.setattr(kg, "list_processes", lambda: table)
        for command in (f"kill {' '.join(pids)}", f"kill -- -{first}"):
            (decision,) = kg.review(command, SESSION)
            assert pids[4] in decision.message and pids[5] not in decision.message
            assert "and 3 more" in decision.message, command
        (decision,) = kg.review(f"kill {' '.join(pids[:5])}", SESSION)
        assert "more" not in decision.message

    def test_the_question_shows_both_kinds_of_targets(self, kg, monkeypatch):
        ours, other = int(GONE), int(GONE) - 1
        table = {
            400: kg.Process(1, 400, "claude"),
            os.getpid(): kg.Process(400, 400, "python"),
            ours: kg.Process(400, 600, "/x/ours"),
            other: kg.Process(1, 700, "/x/other"),
        }
        monkeypatch.setattr(kg, "list_processes", lambda: table)
        found = subprocess.CompletedProcess([], 0, f"{ours}\n{other}\n", "")
        monkeypatch.setattr(kg.subprocess, "run", lambda *_, **__: found)
        (decision,) = kg.review("pkill -f server", SESSION)
        assert f"  This session's: PID {ours} (/x/ours)" in decision.message
        assert f"  Not this session's: PID {other} (/x/other)" in decision.message
        assert "ALL matching" in decision.message
        assert "ALL matching" not in kg.review(f"kill {other}", SESSION)[0].message
        assert "no running process" in kg.review("kill -- -12345", SESSION)[0].message

    def test_twenty_searches_are_still_looked_up(self, kg, monkeypatch):
        monkeypatch.setattr(kg, "list_processes", lambda: {1: kg.Process(0, 1, "init")})
        monkeypatch.setattr(kg, "_pgrep", lambda args: [])
        assert kg.review("; ".join(f"pkill x{n}" for n in range(20)), SESSION) == []

    def test_every_kill_asks_for_itself_when_nothing_can_be_looked_up(self, kg, monkeypatch):
        # Trust that covers one of them must not cover the others.
        monkeypatch.setattr(kg, "list_processes", dict)
        kills = ["pkill -f vite", "kill 1", "kill -1"]
        assert [d.text for d in kg.review("; ".join(kills), SESSION)] == kills
        many = [f"pkill x{n}" for n in range(21)] + ["kill 1", "kill -1"]
        decisions = kg.review("; ".join(many), SESSION)
        assert [d.text for d in decisions] == many
        assert "every process" in decisions[-1].message

    def test_reads_process_names_with_spaces(self, kg, monkeypatch):
        name = "/Applications/Some App.app/Contents/MacOS/Some App"
        listed = subprocess.CompletedProcess([], 0, f"600 1 600 {name}\n", "")
        monkeypatch.setattr(kg.subprocess, "run", lambda *_, **__: listed)
        assert kg.list_processes() == {600: kg.Process(1, 600, name)}

    def test_waits_for_a_stuck_lookup_only_once(self, kg, monkeypatch):
        searched = []
        monkeypatch.setattr(kg, "list_processes", lambda: {1: kg.Process(0, 1, "init")})
        monkeypatch.setattr(kg, "_pgrep", lambda args: searched.append(args))
        decisions = kg.review("pkill a; pkill b; pkill c", SESSION)
        assert [d.action for d in decisions] == ["ask"] * 3
        assert searched == [("a",)]

    def test_searches_are_shared_and_limited(self, kg, monkeypatch):
        searched = []
        monkeypatch.setattr(kg, "list_processes", lambda: {1: kg.Process(0, 1, "init")})
        monkeypatch.setattr(kg, "_pgrep", lambda args: searched.append(args) or [])
        assert kg.review("pkill a; pkill a; pkill b", SESSION) == []
        assert searched == [("a",), ("b",)]
        many = "; ".join(f"pkill x{n}" for n in range(21))
        assert [d.action for d in kg.review(many, SESSION)] == ["ask"] * 21
        assert len(searched) == 2

    def test_killall_names_are_literal_and_cut_like_process_names(self, kg, monkeypatch):
        (call,) = kg.find_kills("killall -9 node.js 'Google Chrome Helper'")
        assert [s[-1] for s in call.searches] == [r"node\.js", "Google Chrome H"]
        # killall can hit the processes above it, which pgrep on macOS leaves out by default.
        for platform, options in (("darwin", ("-a", "--")), ("linux", ("--",))):
            monkeypatch.setattr(kg.sys, "platform", platform)
            (call,) = kg.find_kills("killall foo")
            assert call.searches == [(*options[:-1], "-x", "--", "foo")]
            (long,) = kg.find_kills("killall a-very-long-name")
            assert long.searches == [(*options, "a-very-long-nam")]
            (regex,) = kg.find_kills("killall -m 'foo.*'")
            assert regex.searches == [(*options, "foo.*")]

    @pytest.mark.parametrize(
        "command",
        [
            "pkill -f foo -9",
            "pkill -f 'foo bar' -KILL",
            "pkill -f foo -0",
            "pkill -f foo --signal 9",
            "pkill foo -n",
            "pkill foo -u me",
        ],
    )
    def test_pkill_options_after_the_name(self, kg, monkeypatch, command):
        monkeypatch.setattr(kg.sys, "platform", "darwin")
        (decision,) = kg.review(command, SESSION)
        assert decision.action == "block"
        assert "Put the options first" in decision.message
        monkeypatch.setattr(kg.sys, "platform", "linux")
        assert not any(c.unclear for c in kg.find_kills(command))

    def test_options_that_differ_per_platform(self, kg, monkeypatch):
        for platform, command, searches in (
            ("darwin", "pkill -a foo", [("-a", "foo")]),
            ("linux", "pkill -a foo", [("foo",)]),
            ("darwin", "pkill -q foo", [("foo",)]),
            ("linux", "pkill -q 1 foo", [("foo",)]),
            ("darwin", "killall -s foo", [("-a", "-x", "--", "foo")]),
            ("linux", "killall -s TERM foo", [("-x", "--", "foo")]),
        ):
            monkeypatch.setattr(kg.sys, "platform", platform)
            (call,) = kg.find_kills(command)
            assert call.searches == searches, (platform, command)

    def test_lookup_only_when_needed(self, kg, monkeypatch):
        def fail():
            raise AssertionError("listed the processes")

        monkeypatch.setattr(kg, "list_processes", fail)
        for command in ("kill -9 -1", "pkill -u me"):
            assert [d.action for d in kg.review(command, SESSION)] == ["ask"]

    def test_killall_options_after_the_name(self, kg, monkeypatch):
        monkeypatch.setattr(kg.sys, "platform", "darwin")
        (call,) = kg.find_kills("killall foo -0")
        assert [s[-1] for s in call.searches] == ["foo", "-0"]
        monkeypatch.setattr(kg.sys, "platform", "linux")
        (call,) = kg.find_kills("killall foo -0")
        assert call.searches == []

    def test_background_pkill_can_hit_its_ancestors(self, kg, monkeypatch):
        searched = []
        monkeypatch.setattr(kg, "list_processes", lambda: {1: kg.Process(0, 1, "init")})
        monkeypatch.setattr(kg, "_pgrep", lambda args: searched.append(args) or [])
        monkeypatch.setattr(kg.sys, "platform", "darwin")
        kg.review("(sleep 2; pkill -x t3) &", SESSION)
        kg.review("sleep 2; pkill -x t3", SESSION)
        assert searched == [("-a", "-x", "t3"), ("-x", "t3")]

    @pytest.mark.parametrize(
        "wrapper, value_options",
        {
            "arch": "-e -d",
            "builtin": "",
            "caffeinate": "-t -w",
            "chronic": "",
            "command": "",
            "doas": "-C -u",
            "env": "-u -C -P --unset --chdir",
            "exec": "-a",
            "flock": "-w -E --timeout --wait --conflict-exit-code",
            "ionice": "-c -n --class --classdata",
            "nice": "-n --adjustment",
            "nocorrect": "",
            "noglob": "",
            "nohup": "",
            "rtk": "",
            "runuser": "-u -g -G --user --group",
            "setsid": "",
            "stdbuf": "-i -o -e --input --output --error",
            "sudo": "-u -g -C -D -h -p -R -r -T -t -U --user --group --close-from --chdir --host"
            " --prompt --chroot --role --command-timeout --type --other-user",
            "time": "-f -o --format --output",
            "timeout": "-s -k --signal --kill-after",
            "watch": "-n --interval -q --equexit",
        }.items(),
    )
    def test_wrappers_and_their_options(self, kg, wrapper, value_options):
        before = {"timeout": "5 ", "flock": "/x "}.get(wrapper, "")
        for option in ("", *(f"{o} 7 " for o in value_options.split())):
            (call,) = kg.find_kills(f"{wrapper} {option}{before}kill 5")
            assert call.pids == [5] and not call.unclear, option

    @pytest.mark.parametrize("shell", ["bash", "dash", "fish", "ksh", "sh", "zsh"])
    def test_shells(self, kg, shell):
        for command in (f"{shell} -c 'kill 5'", f"{shell} -s x <<'E'\nkill 5\nE"):
            (call,) = kg.find_kills(command)
            assert call.pids == [5], command
        (call,) = kg.find_kills(f"cat <<'E' | {shell} -s -- x\nkill 5\nE")
        assert call.unclear

    @pytest.mark.parametrize(
        "command",
        [
            "if x; then true; else kill 5; fi",
            "if x; then true; elif kill 5; then true; fi",
            "if kill 5; then true; fi",
            "while kill 5; do true; done",
            "until kill 5; do true; done",
            "{ kill 5; }",
            "! kill 5",
            "trap -- 'kill 5' EXIT",
            "S=$(command -v sudo || true); $S kill 5",
            "TO=$(command -v gtimeout || command -v timeout); $TO 9 kill 5",
            "${SUDO:+sudo} kill 5",
            "${DRY_RUN:+echo} kill 5",
            "find . -okdir kill 5 ';'",
            "gfind . -exec kill 5 ';'",
            "gstdbuf -oL kill 5",
            "gtime -p kill 5",
            "until x; do kill 5; done",
            "bash --init-file x -c 'kill 5'",
            "bash +x -c 'kill 5'",
            "doas -s <<E\nkill 5\nE",
            "command export P=5; kill $P",
            "builtin declare P=5; kill $P",
            'P="\\$x \\\\"; kill 5',
            "su - bob -lc 'kill 5'",
            "gnice -n 5 kill 5",
            "bash -O extglob -c 'kill 5'",
            "env -S'kill 5'",
            "env --split-string='kill 5'",
            "fish --command='kill 5'",
            "sudo P=5 bash -c 'kill $P'",
            "doas P=5 bash -c 'kill $P'",
        ],
    )
    def test_places_where_a_command_can_start(self, kg, command):
        calls = kg.find_kills(command)
        assert {p for c in calls for p in c.pids} == {5}
        assert not any(c.unclear for c in calls)

    @pytest.mark.parametrize(
        "sets",
        [
            "read -r P < f",
            "vared P",
            "getopts ab P",
            "printf -v P '%s' $x",
            "let P=x+1",
            "wait -n -p P",
            ": ${P:=$(cat f)}",
            "mapfile -t P < <(pgrep x)",
            "readarray -t P < <(pgrep x)",
            "export P=$(cat f)",
            "declare P=$(cat f)",
            "typeset P=$(cat f)",
            "local P=$(cat f)",
            "readonly P=$(cat f)",
            "integer P=$(cat f)",
            "for P in $(pgrep x); do true; done",
            "((P = x))",
        ],
    )
    def test_everything_that_sets_a_variable(self, kg, sets):
        (call,) = kg.find_kills(f'P=5; {sets}; kill "${{P[@]}}"')
        assert call.unclear

    @pytest.mark.parametrize("declares", ["export", "declare", "typeset", "local", "readonly"])
    def test_declared_variables_keep_their_value(self, kg, declares):
        (call,) = kg.find_kills(f"f() {{ sleep 5 & {declares} p=$!; kill $p; }}; f")
        assert not call.unclear and not call.pids

    @pytest.mark.parametrize("awk", ["awk", "gawk", "mawk", "nawk"])
    def test_awks(self, kg, awk):
        (call,) = kg.find_kills(f"ps ax | {awk} '{{system(\"kill \" $1)}}'")
        assert call.unclear

    def test_input_that_the_command_does_not_show(self, kg):
        for command in (
            "pgrep x | gxargs kill",
            "fd -e pid --exec kill {}",
            "fd -e pid --exec-batch kill",
        ):
            (call,) = kg.find_kills(command)
            assert call.unclear, command

    def test_pkill_options_that_do_not_matter(self, kg, monkeypatch):
        monkeypatch.setattr(kg.sys, "platform", "darwin")
        for letter in "IceqlLnoHA":
            (call,) = kg.find_kills(f"pkill -{letter}f vite")
            assert call.searches == [("-f", "vite")], letter
        (call,) = kg.find_kills("pkill -P5")
        assert call.searches == [("-P", "5")]

    def test_parallel_options(self, kg):
        short = "-a -C -I -j -L -n -N -P -S --arg-file --colsep --delay --jobs --joblog"
        more = "--max-args --max-procs --retries --sshlogin --timeout"
        for option in f"{short} {more}".split():
            (call,) = kg.find_kills(f"cat f | parallel {option} 7 kill")
            assert call.unclear, option

    def test_long_pkill_options_are_kept(self, kg):
        for option in ("--full", "--exact", "--inverse", "--ignore-case"):
            (call,) = kg.find_kills(f"pkill {option} foo")
            assert call.searches == [(option, "foo")]
        (call,) = kg.find_kills("pkill --oldest")
        assert call.filtered

    def test_xargs_options(self, kg):
        options = "-a -d -E -L -n -P -R -S -s --arg-file --delimiter --max-args --max-procs"
        for option in (*options.split(), "--max-chars", "--process-slot-var"):
            (call,) = kg.find_kills(f"cat f | xargs {option} 7 kill")
            assert call.unclear, option

    @pytest.mark.parametrize(
        "command, patterns",
        [
            ('declare -A p=([a]=x [b]=y); for s in a b; do pkill -f "${p[$s]}"; done', "xy"),
            ('names=([0]=x); killall "${names[0]}"', "x"),
            ('for s in a; do p[$s]=x; done; pkill -f "${p[a]}"', "x"),
            ('names=(x y); pkill -f "$names[1]"', "xy"),
            ("F=/opt/bin/x; pkill -f $F:t", "x"),
        ],
    )
    def test_keys_and_subscripts_are_not_part_of_the_pattern(self, kg, command, patterns):
        found = {s[-1] for c in kg.find_kills(command) for s in c.searches}
        assert set(patterns) <= found

    def test_killall_options(self, kg, monkeypatch):
        monkeypatch.setattr(kg.sys, "platform", "linux")
        for command in (
            "killall -- foo",
            "killall --signal=TERM foo",
            "killall -o 5m foo",
            "killall -y 5m foo",
            "killall --older-than 5m foo",
            "killall --younger-than 5m foo",
            "killall /usr/local/bin/foo",
        ):
            (call,) = kg.find_kills(command)
            assert call.searches == [("-x", "--", "foo")], command
        (call,) = kg.find_kills("killall -c foo")
        assert call.searches == [("-x", "--", "foo")]
        for option in ("-r", "--regexp", "-qr"):
            (call,) = kg.find_kills(f"killall {option} 'fo.*'")
            assert call.searches == [("--", "fo.*")], option

    @pytest.mark.parametrize(
        "command, searches",
        [
            ("pkill node vite", [("node", "vite")]),
            ("pkill -9 -f -- vite next", [("-f", "--", "vite", "next")]),
            ("killall -- node vite", [("-a", "-x", "--", "node"), ("-a", "-x", "--", "vite")]),
            ("killall a b c", [("-a", "-x", "--", name) for name in "abc"]),
        ],
    )
    def test_every_name_is_looked_up(self, kg, monkeypatch, command, searches):
        monkeypatch.setattr(kg.sys, "platform", "darwin")
        (call,) = kg.find_kills(command)
        assert call.searches == searches

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    @pytest.mark.parametrize("name", ["KILL", "TERM", "HUP", "INT", "USR1", "SIGKILL", "9", "15"])
    @pytest.mark.parametrize("tool", ["pkill", "killall", "kill"])
    def test_signals(self, kg, monkeypatch, platform, name, tool):
        monkeypatch.setattr(kg.sys, "platform", platform)
        target = "5" if tool == "kill" else "node"
        for option in (f"-{name}", f"-s {name}" if tool == "kill" else f"--signal={name}"):
            (call,) = kg.find_kills(f"{tool} {option} {target}")
            assert not call.unclear and not call.groups, option
            assert call.pids == [5] if tool == "kill" else call.searches[0][-1] == "node", option

    def test_options_that_do_not_change_what_killall_hits(self, kg, monkeypatch):
        monkeypatch.setattr(kg.sys, "platform", "linux")
        flags = ("-v", "-w", "-e", "-q", "-i", "-d", "-z")
        for option in (*flags, "--quiet", "--verbose", "--wait", "--exact", "--signal TERM"):
            (call,) = kg.find_kills(f"killall {option} foo")
            assert not call.unclear and call.searches == [("-x", "--", "foo")], option

    def test_options_that_narrow_pkill_down(self, kg, monkeypatch):
        monkeypatch.setattr(kg.sys, "platform", "linux")
        for option in (
            *("-O 60", "-r S", "--older 60", "--runstates S", "--cgroup x", "--env X", "--queue 1"),
            *("--newest", "--oldest", "--echo", "--count", "--ignore-ancestors"),
            "--require-handler",
        ):
            (call,) = kg.find_kills(f"pkill {option} -f node")
            assert not call.unclear and call.searches == [("-f", "node")], option
        (call,) = kg.find_kills("pkill -P 5 node")
        assert call.searches == [("-P", "5", "node")]

    def test_killall_ignoring_case(self, kg):
        for option in ("-I", "-qI", "--ignore-case"):
            (call,) = kg.find_kills(f"killall {option} Node")
            assert "-i" in call.searches[0]

    def test_braces_make_several_searches(self, kg):
        for command in (
            "killall -9 {node,python3}",
            "for n in {node,python3}; do pkill $n; done",
            "for n in x{,y}; do pkill ${n}z; done",
        ):
            assert len({s[-1] for c in kg.find_kills(command) for s in c.searches}) == 2

    @pytest.mark.parametrize(
        "command",
        [
            "pkill -v -P $$",
            "pkill -P $$ -v",
            "pkill --inverse -P $$",
            "pkill -vP $$",
            "pkill -P$$ -v",
            "pkill -v -P $$ -P 1",
            "pkill -P 1 -v -P $$",
        ],
    )
    def test_pkill_own_parent_with_inverse_is_unclear(self, kg, verdict, command):
        (call,) = kg.find_kills(command)
        assert call.unclear
        assert verdict(command)[0] == "block"

    @pytest.mark.parametrize("command", ["pkill -P $$ -P 1", "pkill -P 1 -P $$"])
    def test_pkill_own_parent_with_other_parent_keeps_other_parent(self, kg, command):
        (call,) = kg.find_kills(command)
        assert call.searches == [("-P", "1")]

    @pytest.mark.parametrize("command", ["pkill -P $$ -u root", "pkill -u root -P $$"])
    def test_pkill_own_parent_with_filter_flags_is_filtered(self, kg, verdict, command):
        (call,) = kg.find_kills(command)
        assert call.filtered
        assert not call.unclear
        assert verdict(command)[0] == "ask"

    @pytest.mark.parametrize(
        "command",
        [
            "pkill -P $$",
            "pkill -9 -P $$",
            "pkill -P $$ -f vite",
            "pkill -0 -v -P $$",
        ],
    )
    def test_pkill_own_parent_normal_forms_stay_silent(self, verdict, command):
        assert verdict(command) == SILENT

    @pytest.mark.parametrize(
        "command",
        [
            'env -i -S "kill 12345"',
            'env -v -S "kill 12345"',
            'env -u FOO -S "kill 12345"',
            'env -a foo -S "kill 12345"',
            'env --argv0 foo -S "kill 12345"',
            'env --unset FOO -S "kill 12345"',
            'env --un FOO -S "kill 12345"',
            'env --u FOO -S "kill 12345"',
            'env --c /tmp -S "kill 12345"',
            'env --a foo -S "kill 12345"',
            "env --u FOO kill 12345",
            "env --c /tmp kill 12345",
            "env --a foo kill 12345",
            "timeout --s 9 5 kill 12345",
            'su --g -c -c "kill 12345"',
            'env -iS "kill 12345"',
            'env -S "-i kill 12345"',
            'env -S "-u FOO kill 12345"',
            'env --split-string="-i kill 12345"',
            'env --unset=FOO --split-string="kill 12345"',
            'env --split-string "kill 12345"',
            'genv --split="kill 12345"',
            'env - -S "kill 12345"',
            'su --command="kill 12345"',
            'su --comm="kill 12345"',
            'su --session-command="kill 12345"',
            'su --session-command "kill 12345"',
            'su --se="kill 12345"',
            'su -c"kill 12345"',
            'su -c"kill -s 9 12345"',
            'su -lc"kill 12345"',
            'su -Pc "kill 12345"',
            'su -s "-c" -c "kill 12345"',
            'su ops -c "kill 12345"',
            'su pg -c "kill 12345"',
            'su eric -c "kill 12345"',
            'su -- eric -c "kill 12345"',
            'su - root -c"kill 12345"',
            'su -- root -c "kill 12345"',
            'su -l -- root -c "kill 12345"',
            'su -c"echo ok\nkill 12345"',
            'flock -c "kill 12345" lockfile',
            'flock -c"kill -TERM 12345" lockfile',
            'flock -n -c "kill 12345" lockfile',
            'flock -nc "kill 12345" lockfile',
            'flock --timeout=5 -c "kill 12345" lockfile',
            "flock --time 5 lockfile kill 12345",
            "flock --t 5 lockfile kill 12345",
            "flock --wa 5 lockfile kill 12345",
            "flock --w 5 lockfile kill 12345",
            'flock --command="kill 12345" lockfile',
            'flock lockfile --command="kill 12345"',
            'flock lockfile --comm="kill 12345"',
            'flock lockfile --command "kill 12345"',
            'flock lockfile -n -c "kill 12345"',
            'flock lockfile -w 5 -c "kill 12345"',
            'flock lockfile -c "echo ok" -c "kill 12345"',
            'flock lockfile -c "echo \'unclosed" -c "kill 12345"',
            'flock lockfile -c "cat <<EOF" -c "kill 12345"',
            'flock lockfile -c "echo \\\\" -c "kill 12345"',
            'flock -c "echo ok" lockfile -c "kill 12345"',
            'flock --command="echo ok" --command="kill 12345" lockfile',
            'flock lockfile -c"kill -TERM 12345"',
            'flock lockfile -c"echo ok\nkill 12345"',
            'flock -c"kill 12345" lockfile',
            "flock -- lockfile kill 12345",
        ],
    )
    def test_wrapper_split_and_command_flag_forms(self, kg, command):
        (call,) = kg.find_kills(command)
        assert call.pids == [12345], command

    def test_su_multiple_command_flags_all_checked(self, kg):
        calls = kg.find_kills('su -c "kill 12345" -c "kill 67890"')
        assert [pid for c in calls for pid in c.pids] == [12345, 67890]

    @pytest.mark.parametrize(
        "command",
        [
            'env -i echo -S "kill 12345"',
            'env -- -S "kill 12345"',
            'env -uS "kill 12345"',
            'su - root -c"echo hi"',
            'flock -c "echo hi" lockfile',
            "flock -n -c",
        ],
    )
    def test_wrapper_non_kill_forms_stay_silent(self, kg, command):
        assert kg.find_kills(command) == []

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            (f"k\\ill -9 {GONE}", "ask"),
            (f"k\\\nill -9 {GONE}", "ask"),
            (f"k$''ill -9 {GONE}", "ask"),
            (f'k$""ill -9 {GONE}', "ask"),
            (f"k$\\\n'ill' -9 {GONE}", "ask"),
            (f"echo k$\\\n'ill' {GONE} | sh", "block"),
            ("pk\\\nill -u nobody", "ask"),
            (f'"k"ill -9 {GONE}', "ask"),
            (f"'k'ill -9 {GONE}", "ask"),
            (f'ki""ll -9 {GONE}', "ask"),
            (f"\\kill -9 {GONE}", "ask"),
            ("pk''ill -u nobody", "ask"),
            (f"echo 'k\\ill {GONE}' | sh", "block"),
            (f"printf 'x\\nk\"i\"ll {GONE}' | sh", "block"),
            (f"printf ';\\tkill {GONE}' | sh", "block"),
            (f"printf ';\\rkill {GONE}' | sh", "block"),
        ],
    )
    def test_quoted_or_escaped_kill_names_are_checked(self, verdict, command, expected):
        assert verdict(command)[0] == expected, command

    @pytest.mark.parametrize(
        "command",
        [
            "echo \"ski'll's\"",
            "git commit -m \"fix 'k'ill bug\"",
            "sleep 5 & kill $!",
            "kill %1",
            "pkill -P $$",
        ],
    )
    def test_ordinary_commands_and_quoted_non_kills_stay_silent(self, verdict, command):
        assert verdict(command) == SILENT

    def test_monitor_tool_runs_kill_guard(self, verdict):
        assert verdict(f"kill {GONE}", tool_name="Monitor")[0] == "ask"
        assert verdict("kill $p", tool_name="Monitor")[0] == "block"
        assert verdict("pkill -P $$", tool_name="Monitor") == SILENT
        assert (
            verdict(
                "",
                tool_name="Monitor",
                tool_input={
                    "ws": {"url": "wss://events.example.com/stream"},
                    "description": "ws watch",
                    "timeout_ms": 60000,
                },
            )
            == SILENT
        )


class TestKnownTargetsAsk:
    """The PID is in the command and isn't this session's."""

    @pytest.mark.parametrize(
        "command",
        [
            # quotes
            f'kill "{GONE}"',
            f"kill '{GONE}'",
            f'kill -9 "{GONE}"',
            f'"kill" {GONE}',
            f"k'il'l {GONE} # kill",
            # variables and loops over literal PIDs
            f"for p in {GONE} 999999998; do kill $p; done",
            f"for p in {GONE}\ndo\n  kill -9 $p\ndone",
            f"P={GONE}; kill $P",
            f"P={GONE} && kill -9 ${{P}}",
            f"export P={GONE}; kill $P",
            f"if true; then P={GONE}; else P=$$; fi; kill $P",
            f"A={GONE}; B=$A; C=$B; kill $C",
            f"K=kill; $K {GONE}",
            f'CMD="kill {GONE}"; $CMD',
            f"trap 'kill $P' EXIT; P={GONE}",
            f"stop() {{ kill $P; }}; P={GONE}; stop",
            f'P=""; P="$P {GONE}"; kill $P',
            # process groups
            f"kill -9 -{GONE}",
            f"kill -TERM -{GONE}",
            f"kill -- -{GONE}",
            f"kill -{GONE}",
            f"kill {GONE} -{GONE}",
            # every process of the user
            "kill -9 -1",
            "kill -- -1",
            "kill -TERM -1",
            "kill -s KILL -1",
            "kill 0",
            "kill -9 0",
            # wrappers
            f"/bin/kill {GONE}",
            f"/usr/bin/env kill {GONE}",
            f"command kill {GONE}",
            f"env kill {GONE}",
            f"env -i A=1 kill {GONE}",
            f"\\kill {GONE}",
            f"builtin kill {GONE}",
            f"nohup kill {GONE}",
            f"time kill {GONE}",
            f"time -p kill {GONE}",
            f"timeout 5 kill {GONE}",
            f"timeout -k 1 5s kill -9 {GONE}",
            f"nice -n 5 kill {GONE}",
            f"sudo -u root kill {GONE}",
            f"exec kill {GONE}",
            f'eval "kill {GONE}"',
            f"eval kill {GONE}",
            f"P={GONE}; eval 'kill $P'",
            f"trap 'kill {GONE}' EXIT",
            f'trap "kill {GONE}" INT TERM',
            f"find . -maxdepth 0 -exec kill {GONE} \\;",
            f"find . -maxdepth 0 -exec sh -c 'kill {GONE}' \\;",
            f"(kill {GONE})",
            f"( cd / && kill {GONE} )",
            f"{{ kill {GONE}; }}",
            f"! kill {GONE}",
            f"zsh -fc 'kill {GONE}'",
            f"/bin/bash -c 'kill {GONE}'",
            f"bash <<'EOF'\nkill {GONE}\nEOF",
            f"bash <<'EOF' && true\nkill {GONE}\nEOF",
            f"bash <<< 'kill {GONE}'",
            # position in the command
            f"true | kill {GONE}",
            f"kill {GONE} | cat",
            # lists
            f'cmd=(kill -9 {GONE}); "${{cmd[@]}}"',
            f"cmd=(kill -9 {GONE}); $cmd",
            'args=(-9 -1); kill "${args[@]}"',
            f'args=(-9); args+=(-{GONE}); kill "${{args[@]}}"',
            # signal 0 together with something else
            f"kill -0 -0 {GONE}",
            f"kill -0 --signal=9 {GONE}",
            f"kill -0 --signal 9 {GONE}",
            f"kill -0 --unknown-flag {GONE}",
            f"kill -s 0 -n 9 {GONE}",
            # other forms
            "kill -9 -01",
            "kill -1",
            "kill -65",
            f"find . -maxdepth 0 -execdir kill {GONE} \\;",
            f"find . -maxdepth 0 -ok kill {GONE} \\;",
            f'name="${{name%\'}}"; kill -9 {GONE}',
            f"${{SUDO:-}} kill {GONE}",
            f"timeout $OPTS 5 kill {GONE}",
            f"nice $N kill {GONE}",
            f"{{ true; }} always {{ kill {GONE} }}",
            f"false || kill {GONE}",
            f"sleep 1 & kill {GONE}",
            f"if kill {GONE}; then true; fi",
            f"case x in x) kill {GONE};; esac",
            f'echo "$(kill {GONE})"',
            f"echo `kill {GONE}`",
            f"X=$(kill {GONE})",
            f"kill {GONE} 2>/dev/null || true",
            f"kill >/dev/null 2>&1 {GONE}",
            f"kill \\\n  {GONE}",
            f"f() {{ kill {GONE}; }}",
            f"echo $(( 1 + 2 )); kill {GONE}",
            f"cat <<EOF\n$(kill {GONE})\nEOF",
            f"echo 'it'\\''s'; kill {GONE}",
            f"# don't\nkill {GONE}",
        ],
    )
    def test_asks(self, verdict, command):
        action, reason = verdict(command)
        assert action == "ask", (command, action, reason)
        assert ASK_RULE in reason

    @pytest.mark.parametrize(
        "command",
        [
            "pkill -u nobody",
            "pkill -u nobody node",
            "pkill -U 501 node",
            "pkill -9 -g 1 node",
            "pkill -G staff node",
            "pkill -s 5 node",
            "pkill -t ttys001 node",
            "pkill -fu nobody node",
            "pkill --euid nobody node",
            "pkill --uid=501 node",
            "pkill --pgroup 5 node",
            "pkill --group 5 node",
            "pkill --session 5 node",
            "pkill --terminal=t1 node",
            "pkill -n",
            "pkill -9 -o",
            "pkill --newest",
            "killall -u nobody",
            "killall -u nobody node",
            "killall -9 -t ttys001",
            "killall -g node",
            "killall --user bob",
        ],
    )
    def test_user_and_group_filters_ask(self, verdict, command):
        assert verdict(command)[0] == "ask"

    def test_target_limit(self, kg):
        everything = type("Mine", (), {"owns": lambda _, pid: True})()
        for count, groups, asks in ((50, 0, False), (51, 0, True), (49, 2, True)):
            call = kg.KillCall("kill", list(range(2, 2 + count)), list(range(2, 2 + groups)))
            reason = kg._ask_reason(call, everything, lambda _: [])
            assert (reason is not None and "too many" in reason) is asks

    def test_many_targets_ask(self, verdict):
        pids = " ".join(str(900_000_000 + n) for n in range(60))
        assert verdict(f"kill {pids}")[0] == "ask"
        assert verdict(f"for p in {pids}; do kill $p; done")[0] == "ask"


class TestUnclearTargetsBlock:
    @pytest.mark.parametrize(
        "command",
        [
            "kill $p",
            'kill "$PID"',
            "kill -9 ${PID}",
            "kill $1",
            "kill $PPID",
            "kill -9 -$PGID",
            "kill -$PGID",
            "while read p; do kill $p; done",
            "ps ax | while read -r p rest; do kill $p; done",
            "kill $(pgrep x)",
            'kill "$(cat server.pid)"',
            "kill $(lsof -ti :9999)",
            "kill `pgrep x`",
            "kill $(echo 1) 2>/dev/null",
            "P=$(pgrep x); kill $P",
            "for p in $(pgrep x); do kill $p; done",
            "for p in $(pgrep x); do echo $p; kill -9 $p || true; done",
            f"P={GONE}; P=$(pgrep x); kill $P",
            f"P={GONE}; read P; kill $P",
            f"P={GONE} kill $P",
            f"P={GONE}; P+=1; kill $P",
            'P=1; P="${P}5"; kill $P',
            f"P={GONE}; ((P++)); kill $P",
            f"P={GONE}; unset P; mapfile -t P; kill $P",
            "kill $((1 + 1))",
            "kill ${P:-1}",
            "kill {100..200}",
            "kill $!",
            "pgrep x | xargs kill",
            "pgrep x | xargs -i kill {}",
            "pgrep x | xargs --replace=% kill %",
            "fish -c 'kill (pgrep -f vite)'",
            "fish -c 'kill -9 (lsof -ti :3000)'",
            "fish -c 'pkill (basename x)'",
            "fish -c 'set -l p (pgrep x); kill $p'",
            "fish -c 'set -l p 5; set p $argv; kill $p'",
            "printf 'cd x\\nkill 5\\n' | sh",
            "jobs -l | xargs kill",
            "kill $(jobs -p; lsof -ti :3000)",
            "srv > out 2>&1 & sleep 1; kill $(cat pid)",
            "srv & kill $1",
            "pgrep x | xargs -i sh -c 'kill {}'",
            "pgrep x | xargs --replace=% sh -c 'kill %'",
            "pgrep -f vite | xargs -J % kill -9 %",
            "pgrep x | xargs -J % sh -c 'kill %'",
            "echo kill 5 |& sh",
            "echo 'kill 5' | bash -",
            "echo 'kill 5' | bash /dev/stdin",
            "ps ax | awk --assign=c=kill '{system(c \" \" $1)}'",
            "pkill -P $PID",
            "pkill -TERM -P $(cat server.pid)",
            'cmds=("kill 123"); printf "%s\\n" "${cmds[@]}" | sh',
            "ps ax | awk -v c='kill -9' '/x/ {system(c \" \" $1)}'",
            "ps ax | awk -vc=pkill '/x/ {print c, $1 | \"sh\"}'",
            "ps ax | awk '/x/ {system(c \" \" $1)}' c=kill -",
            'ps ax | awk \'$5 == "kill" {system("kill " $1)}\'',
            "jobs -p | cat - pids | xargs kill",
            "pgrep x | xargs -r kill -9",
            "pgrep x | xargs -n 1 -P4 kill -TERM",
            "pgrep x | xargs -I{} kill {}",
            "pgrep x | xargs -I{} sh -c 'kill {}'",
            "pgrep x | xargs env kill",
            "find . -name '*.pid' -exec kill {} \\;",
            "find . -name '*.pid' -exec sh -c 'kill $(cat $1)' _ {} \\;",
            "pkill $NAME",
            'pkill -f "$PATTERN"',
            "pkill -F server.pid",
            "killall $NAME",
            'eval "kill $x"',
            "trap 'kill $x' EXIT",
            "stop() { kill $1; }; stop 5",
            "echo 'kill 5' | sh",
            "ps ax | awk '/x/ {print \"kill \" $1}' | bash",
            "ps ax | awk '/x/ {system(\"kill \" $1)}'",
            "ps ax | awk '/x/ {print $1 | \"xargs kill -9\"}'",
            'ps ax | awk \'/x/ {print "kill -9 " $1 | "bash"}\'',
            'ps ax | awk \'/x/ {print "kill " $1 |& "/bin/zsh -s"}\'',
            'ps ax | awk \'/x/ {sh="sh"; print "kill " $1 | sh}\'',
            "ps ax | awk '/x/ {print $1 | \"xargs -n1 /bin/kill\"}'",
            # one target that can't be told decides for the whole command
            f"kill {GONE} $p",
            f"kill $p {GONE}",
            f"kill {GONE}; kill $p",
            f"kill {GONE} && pgrep x | xargs kill",
        ],
    )
    def test_blocks_with_advice(self, verdict, command):
        action, message = verdict(command)
        assert action == "block", (command, action, message)
        assert BLOCK_RULE in message
        assert "kill <number>" in message


class TestMustNotTouch:
    """Commands that kill nothing, or only what they started themselves."""

    @pytest.mark.parametrize(
        "command",
        [
            'git commit -m "fix: kill 1 stops the kill $p loop"',
            "git commit -m 'kill -9 -1'",
            "git commit -m \"$(cat <<'EOF'\nfix: guards kill\n\nkill 1; kill $p; don't\nEOF\n)\"",
            'gh pr create --title x --body "runs\nkill 1\nxargs kill"',
            "grep kill file.txt",
            "grep -rn 'kill $p' src | grep -v pkill",
            "rg 'kill 1|pkill' .",
            "ls kill kill_guard.py ./kill/1",
            "find . -name kill -print",
            "find . -name '*kill*' -exec grep kill {} \\;",
            "ls | xargs grep kill",
            "echo $x | xargs -n1 grep kill",
            "wc -l kill 1",
            "man kill",
            "which kill pkill",
            "command -v kill",
            "command -V pkill",
            "type kill",
            "test kill = kill",
            "[ $x = kill ] && true",
            "[[ $x == kill || kill == $x ]] && true",
            "alias k='kill 1'",
            "docker kill web",
            "docker exec web kill 1",
            "kubectl exec pod -- kill 1",
            "ssh host 'kill 1'",
            "tmux kill-session -t x",
            "true # kill 1",
            "true # don't; kill 1",
            "case $x in kill) true;; pkill|killall) true;; esac",
            "uv run pytest -k kill",
            "for f in kill 1; do true $f; done",
            "tee notes.md <<'EOF'\nkill 1\nkill $(pgrep x)\nEOF",
            "tee notes.md <<EOF\nkill 1 'don't\npgrep x | xargs kill\nEOF",
            "tee a <<-'A' b <<'B'\nkill 1\n\tA\nkill 2\nB",
            "kill -l",
            "kill -L",
            "kill -l 9",
            "kill -l $?",
            "kill -0 1",
            "kill -0 $p",
            "kill -0 $(cat x.pid)",
            "kill -s 0 $p",
            "kill -n 0 -- $p",
            'while kill -0 "$p" 2>/dev/null; do sleep 1; done',
            "until ! kill -0 $p; do sleep 1; done",
            "pgrep x | xargs kill -0",
            "kill -0 -- -$p",
            "kill %1",
            "kill -9 %1 %2",
            "kill %%",
            "kill $(jobs -p)",
            "P=''\ntrap '[ -n \"$P\" ] && kill -- \"-$P\"' EXIT\nsetsid sleep 5 &\nP=$!",
            'P=""\nsleep 5 &\nP=$!\nkill -TERM -$P',
            'P=""; end() { pkill -P "$P"; kill "$P"; }; trap end EXIT; sleep 5 & P=$!',
            '"$DIR/kill.sh" now; $(which node) kill',
            "bash <<EOF\nsleep 5 & pid=\\$!\nkill \\$pid\nEOF",
            'sleep 5 & P=$!\nCMD="true x"\neval "$CMD"\nkill $P',
            'sleep 5 & P=$!; for c in "true a" "true b"; do eval "$c"; done; kill $P',
            'for i in 1 2; do sleep 5 & P+="$! "; done; for p in $P; do kill $p; done',
            'for i in 1 2; do sleep 5 & P="$P$! "; done; kill $P',
            "fd kill -x true",
            "bash -s <<'E' &\nsleep 1\nE\np=$!; kill $p",
            'srv >/dev/null 2>&1 &\n  P=$!\n  trap "kill $P" EXIT',
            "fish -c '\nset -l out (mktemp)\nsrv > $out &\nkill $last_pid'",
            'printf -v PY "%s/bin/python" "$V"; $PY -m pytest -k kill',
            "pkill -hup NO_SUCH",
            "fish -c 'sleep 5 &; set -l p $last_pid; kill $p'",
            "fish -c 'sleep 5 &; set -g P $last_pid; kill -TERM -- \"-$P\"; wait $P'",
            "sleep 5 & kill $(jobs -p 2>/dev/null)",
            "sleep 5 & jobs -p 2>/dev/null | xargs kill",
            "P=(); sleep 5 & P+=($!); trap 'kill \"${P[@]:-}\"' EXIT",
            "for f in *.txt; do true $f; done; kill %?vite",
            'a & pids+=($!); b & pids+=($!); for i in "${!pids[@]}"; do kill "${pids[$i]}"; done',
            'declare -A P; a & P[web]=$!; for k in "${!P[@]}"; do kill "${P[$k]}"; done',
            "for s in api web; do sleep 5 & pids[$s]=$!; done; trap 'kill \"${pids[@]}\"' EXIT",
            'i=0; sleep 5 & pids[$i]=$!; kill "${pids[@]}"',
            "sleep 5 & a=($!); kill $a[1]; kill ${!}; kill ${$}",
            "killall --help; pkill --version",
            "fish -c 'sleep 5 &; kill $last_pid; kill $fish_pid'",
            "kill $(jobs -rp)",
            "kill $(jobs -r -p)",
            "sleep 5 & jobs -p | xargs kill",
            "trap 'jobs -pr | xargs -r kill -9' EXIT; sleep 5 &",
            "sleep 5 & jobs -p | xargs -I{} kill {}",
            "trap 'kill $(jobs -p)' EXIT",
            "trap - EXIT; trap '' INT; true kill",
            "sleep 5 & kill $!",
            "sleep 5 & P=$!; sleep 1; kill $P",
            'sleep 5 &\nP=$!\nkill "$P" 2>/dev/null\nwait $P',
            "trap 'kill $P' EXIT; sleep 5 & P=$!; wait",
            'sleep 5 & trap "kill $!" EXIT; wait',
            'pids=(); for i in 1 2; do sleep 5 & pids+=($!); done; kill "${pids[@]}"',
            'for i in 1 2; do sleep 5 & PIDS="$PIDS $!"; done; kill $PIDS',
            "setsid sleep 5 & kill -- -$!",
            "kill $$",
            "sleep 60 & PID=$!; sleep 1; kill $PID; unset PID",
            'sleep 60 & P=$!; kill "${P:-}"',
            "coproc sleep 5; kill $COPROC_PID",
            "bash -n <<'EOF'\nkill 1\nEOF",
            "sudo docker exec web kill 1",
            "echo {kill,1}",
            "ls ~/kill {a,b}",
            "pkill -P $$",
            "pkill -0 node",
            "pkill -f NO_SUCH",
            "killall NO_SUCH",
            "pkill -n NO_SUCH",
            "pkill -9",
            "killall -9",
            "killall -0 node",
            "killall -s 0 node",
            "kill -64",
            "tee notes.md <<'EOF'\n$(kill $p)\nEOF",
            "{ true; } | sh",
            "kill -0 $$; curl -s x | sh",
            "command -v pkill killall",
            # other variables that grow without an end
            'sleep 5 & P=$!; d=$PWD; while [ ! -f "$d/x" ]; do up="$d/.."; d="$up"; done; kill $P',
            'sleep 5 & P=$!; while read -r l; do new="$a $l"; a="$new"; done < f; kill $P',
            # here-documents without expansions, in every way of writing them
            'git commit -m "$(cat <<"EOF"\nfix: x\n\nStop it with `kill $PID`.\nEOF\n)"',
            "tee notes.md <<\\EOF\nStop it with `kill $PID`.\nEOF",
            'source "$LIB" --kill',
            "sleep 9 & \\\nP=$!; kill $P",
            "git commit -F - <<'E'\nfix kill guard\nE\nprintf 'ls' | sh",
            # an unknown word after a wrapper, and then another program
            "env $(cat .env | xargs) uv run pytest -k kill tests/",
            "env $(grep -v '^#' .env | xargs) docker compose kill web",
            "timeout $((60*5)) rg kill src",
            'timeout "${T:-30}" rg kill src; timeout "$1" docker kill "$2"',
            'sudo "$DOCKER" kill web; exec "$DOCKER" kill "$ID"',
            "nohup $BIN serve --mode kill now &",
            'bash "$SCRIPT" --kill',
            "DOCKER=$(command -v docker); $DOCKER kill web",
            "KUBECTL=$(which kubectl); $KUBECTL exec pod -- kill 1",
            # programs with a known name in a folder that isn't known
            '"$(pwd)/tests/kill-test.sh"',
            "$(git rev-parse --show-toplevel)/scripts/kill-port.sh 3000",
            'WT=$PWD/worktrees/fix-kill-guard; "$WT/.venv/bin/pytest" -q',
            "D=$(mktemp -d)/kill-demo; $D/run && timeout 60 $D/run",
            'D=$(mktemp -d)/kill-test; trap "$D/cleanup.sh" EXIT',
            'D=$(mktemp -d)/kill-test; eval "$D/run now"; eval "cd /x; $D/run"',
            "pkill --signal 0 node",
            "pkill --signal=0 node",
            "awk '{if (a || b) print \"kill \" $1}' f",
            "awk '/kill/ {n++} END {system(\"date\")}' f",
            "awk '/kill/ {print $1 | \"sort -u\"}' f",
            "awk '{if ($1 || $2) print \"kill\"}' f",
            'awk \'$3 == "pkill" {n++} END {print n | "cat 1>&2"}\' f',
            "awk -F'|' '$2 ~ \"kill\" {print $1 | \"sort -u\"}' f",
            "awk -v pat=kill '$0 ~ pat {print | \"sort\"}' f",
            "ps ax | awk '/vite|next/ {print \"kill \" $1}'",
            "awk '{print \"to kill: \" $1}' f | sort | tee out",
            'NODE=$(which node); $NODE kill.js; LOG=$(grep kill f); echo "$LOG"',
            'printf -v NOTE "kill %s" 5; echo "$NOTE"',
            "ls | xargs $OPTS echo kill",
            'sleep 5 & P="-$!"; sleep 5 & P="$P -$!"; kill -- $P',
            "MSG='kill the bug'; git commit -m \"$MSG\"",
            'eval "$(ssh-agent)"; kill -0 $p',
            "sudo -u $USER docker kill web",
            "killall -l",
            "kill -9",
            "kill",
            "for i in 1 2 3; do echo $i; done; echo kill",
        ],
    )
    def test_no_question_and_no_block(self, verdict, command):
        # A new name in every run, so that two runs at once don't find each other's lookups.
        command = command.replace("NO_SUCH", f"no-{uuid.uuid4().hex[:12]}")
        action, message = verdict(command)
        # Rules other than the kill guard may speak up; the kill guard must not.
        assert "kill guard failed" not in message
        assert ASK_RULE not in message and BLOCK_RULE not in message, (command, message)
        if action == "block":
            pytest.fail(f"{command!r} blocked: {message}")


class TestRulesAndTrust:
    ALLOW = [{"name": "my-kill", "pattern": r"^\s*kill\s", "action": "allow", "message": "ok"}]

    def test_custom_allow_rule_goes_first(self, verdict):
        assert verdict(f"kill {GONE}", rules=self.ALLOW)[0] == "allow"
        assert verdict("kill $p", rules=self.ALLOW)[0] == "allow"

    def test_custom_allow_rule_covers_only_what_it_matches(self, verdict):
        assert verdict(f"kill {GONE}; pkill -u nobody", rules=self.ALLOW)[0] == "ask"
        assert verdict("echo $p | xargs kill", rules=self.ALLOW)[0] == "block"

    def test_rule_that_did_not_fire_changes_nothing(self, verdict):
        rules = [{"name": "ssh-kill", "pattern": "^ssh .*kill|kill 9{9}", "action": "allow"}]
        rules[0] |= {"message": "ok", "exception": "."}
        assert verdict(f"kill {GONE}", rules=rules)[0] == "ask"
        # These rules match the text of the kill, but not the commands that it is part of.
        starts_with_kill = [self.ALLOW[0] | {"pattern": "^kill"}]
        assert verdict(f"(kill {GONE})", rules=starts_with_kill)[0] == "ask"
        assert verdict(f"eval 'kill {GONE}'", rules=starts_with_kill)[0] == "ask"
        not_in_eval = [self.ALLOW[0] | {"exception": "^eval"}]
        assert verdict(f"eval 'kill {GONE}'", rules=not_in_eval)[0] == "ask"

    def test_custom_rule_respects_its_exception(self, verdict):
        rules = [self.ALLOW[0] | {"exception": "-9"}]
        assert verdict(f"kill {GONE}; kill -9 999999998", rules=rules)[0] == "ask"
        assert verdict(f"kill {GONE} && kill -9 $(pgrep x)", rules=rules)[0] == "block"

    def test_trusted_kill_approves_nothing_else(self, verdict, trust):
        trust()
        for command in (
            f"find . -name x -exec rm -rf {{}} \\; -exec kill {GONE} \\;",
            f"find . -exec kill {GONE} ';' -delete",
            f"sudo kill {GONE}",
            f"kill {GONE} > notes.txt",
            f"kill {GONE} 2>/dev/null > notes.txt",
            f"kill {GONE} 2>/dev/null-notes.txt",
            f"kill {GONE} && rm -rf x",
            f"kill {GONE} | tee x",
            f'X="$(rm -rf build)" kill {GONE}',
            f"X=`touch${{IFS}}a` kill {GONE}",
        ):
            assert verdict(command)[0] == "silent", command

    @pytest.mark.parametrize("pattern", [r"\bpgrep\b", r"\blsof\s"])
    def test_rule_for_a_substitution_does_not_cover_the_kill(self, verdict, pattern):
        rules = [{"name": "look-up", "pattern": pattern, "action": "allow", "message": "ok"}]
        for command in ("kill $(pgrep -f x)", "kill $(lsof -ti :3000)", "kill 1 `pgrep x`"):
            assert verdict(command, rules=rules)[0] == "block", command

    def test_trust_with_a_match(self, verdict, tmp_path):
        subprocess.run(
            [sys.executable, str(SCRIPT), "--trust", "add", ASK_RULE, "--match", GONE]
            + ["--scope", "session", "--session-id", SESSION],
            env=os.environ | {"GUARD_DB_PATH": str(tmp_path / "guard.db")},
            check=True,
            capture_output=True,
        )
        assert verdict(f"kill {GONE}")[0] == "allow"
        assert verdict("kill 999999998")[0] == "ask"
        assert verdict(f"kill {GONE}; kill 999999998")[0] == "ask"
        assert verdict(f"kill {GONE}", session_id=OTHER_SESSION)[0] == "ask"

    def test_trusted_rule_allows(self, verdict, trust):
        assert verdict(f"kill {GONE}")[0] == "ask"
        trust()
        for harmless in ("", " 2>/dev/null", " >/dev/null 2>&1", " &>/dev/null"):
            assert verdict(f"kill {GONE}{harmless}")[0] == "allow", harmless
        assert verdict("kill $p")[0] == "block"

    def test_hook_and_module_agree(self, kg):
        """The hook repeats what it needs before it imports the module."""
        assert f'_KILL_ASK_RULE = "{kg.ASK_RULE}"' in SCRIPT.read_text()
        assert (kg.ASK_RULE, kg.BLOCK_RULE) == (ASK_RULE, BLOCK_RULE)
        assert f're.compile(r"{kg.KILL_WORD_RE.pattern}")' in SCRIPT.read_text()
        spec = importlib.util.spec_from_file_location("tsg_parity_probe", SCRIPT)
        assert spec and spec.loader
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)
        for sample in (
            "ls -la",
            "kill 1",
            "k\\ill 1",
            "k\\\nill 1",
            "k$''ill 1",
            'k$""ill 1',
            '"k"ill 1',
            "pk''ill foo",
            "printf ';\\tkill 1'",
            "printf ';\\rkill 1'",
            "printf 'x\\nkill 1'",
            "echo \"ski'll's\"",
        ):
            assert hook_mod._has_kill_word(sample) == kg.has_kill_word(sample), sample

    def test_bypass_prefix(self, verdict):
        assert verdict("GUARD_BYPASS=1 kill $p")[0] == "silent"

    def test_crash_asks(self, tmp_path, trust):
        """If the kill guard breaks, the user decides, also when its question is trusted."""
        trust()
        probe = (
            "import runpy, sys, types\n"
            "broken = types.ModuleType('kill_guard')\n"
            "broken.review = lambda *a, **k: 1 / 0\n"
            "sys.modules['kill_guard'] = broken\n"
            f"sys.path.insert(0, {str(HOOKS)!r}); sys.argv = ['guard']\n"
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
        )
        env = os.environ | {
            "GUARD_DB_PATH": str(tmp_path / "guard.db"),
            "DEV_GUARD_CONFIG": str(tmp_path / "none.json"),
        }
        out = subprocess.run(
            [sys.executable, "-c", probe],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "kill 1"}}),
            capture_output=True,
            text=True,
            env=env,
        )
        assert json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"] == "ask"


class TestCost:
    def test_waiting_assignments_copy_no_text(self, kg):
        tracemalloc.start()
        kg.find_kills("cat <<E; " + "a=1;" * 6_000 + "\nE\nkill 5")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert peak < 50_000_000

    def test_no_process_and_no_import_without_kill(self, tmp_path):
        """A command without a kill word starts nothing and doesn't load the parser."""
        probe = (
            "import json, runpy, subprocess, sys\n"
            "started = []\n"
            "real = subprocess.Popen.__init__\n"
            "def init(self, args, *a, **k):\n"
            "    started.append(args); real(self, args, *a, **k)\n"
            "subprocess.Popen.__init__ = init\n"
            f"sys.path.insert(0, {str(HOOKS)!r}); sys.argv = ['guard']\n"
            "try:\n"
            f"    runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "print(json.dumps([len(started), 'kill_guard' in sys.modules]))\n"
        )
        env = os.environ | {
            "GUARD_DB_PATH": str(tmp_path / "g.db"),
            "DEV_GUARD_CONFIG": str(tmp_path / "none.json"),
            "COMMAND_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "URL_GUARD_EXTRA_RULES": str(tmp_path / "none.json"),
            "RTK_DISABLED": "1",
        }

        def run(command):
            out = subprocess.run(
                [sys.executable, "-c", probe],
                input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                capture_output=True,
                text=True,
                env=env,
                cwd=tmp_path,
            )
            return json.loads(out.stdout.splitlines()[-1])

        assert run("ls skills | sort") == [0, False]
        # Mentioning the word costs a parse, not a process.
        assert run("grep kill notes.txt") == [0, True]
        assert run(f"kill {GONE}")[0] >= 1

    @pytest.mark.parametrize(
        "command",
        [
            "kill 1; " * 11_000,
            "kill " + "$(" * 45_000,
            "kill " + "$((" * 30_000,
            "kill 5 " + '"' * 90_001,
            "kill " + "`" * 99_001,
            "kill " + "${" * 45_000,
            "kill " + "(" * 90_000,
            "".join(f"V{n}=$V{n - 1}$V{n - 1}; " for n in range(3000)) + "V0=1; kill $V2999",
            "for a in 1 2 3 4 5 6 7 8 9; do "
            + "".join(f"b{n}=$a$a$a; " for n in range(2000))
            + "kill $b1; done",
            "eval " * 15_000 + "kill 1",
            "kill <<A " * 9_000 + "\n",
            "true " + "| sh " * 18_000 + "| kill 5",
            "kill 1 " + "{a," * 30_000,
            "kill {" + "a," * 49_000,
            "kill 1; echo ${a[" + "$aaaaaaaa " * 9_000,
            "kill 1; echo ${m[" + "$host_name-" * 8_000 + "$(date)]}",
            "kill 1; $" + "sudo" * 24_000 + "!",
            "find . " + "-exec find . " * 40 + "-exec kill {} ;",
            "sudo " * 19_000 + "kill 1",
            f"L={'x' * 3900}; for x in {' '.join(map(str, range(900)))}; do v=$L$x; done; "
            + "v=y; " * 200
            + "kill 5",
            "awk 'system(~\"" + '\\"' * 45_000 + "'; kill 1",
            "awk 'system(" + '~"' * 45_000 + "'; kill 1",
            "kill " + "$a[" * 33_000,
            "pkill " + "a " * 49_000,
            "".join(f"v{n}=1; " for n in range(5000)) + "eval $x; " * 4_400 + "kill $v1",
            "a=(1); " * 7_000 + "a+=(2); " * 6_000 + 'kill "${a[@]}"',
            "".join(f"V{n}=$V{n + 1}; " for n in range(5000)) + "V5000=kill; $V0 5",
            "".join(f"a+=(word{n} other{n}); b+=($a $a); " for n in range(2000)) + "kill $b",
            "C=kill; sh <<E\n" + "\n" * 98_000 + "$C 1\nE\n",
        ],
        ids=[
            "many-kills",
            "nested-substitution",
            "nested-arithmetic",
            "quotes",
            "backticks",
            "nested-braces",
            "nested-parens",
            "doubling-variables",
            "product",
            "eval-chain",
            "heredocs",
            "long-pipeline",
            "open-braces",
            "commas",
            "variables-in-an-open-key",
            "variables-in-a-key",
            "sudo-variable",
            "nested-find",
            "many-wrappers",
            "many-long-values",
            "awk-open-string",
            "awk-strings",
            "nested-indexes",
            "many-names",
            "many-evals",
            "many-lists",
            "backward-chain",
            "lists-of-lists",
            "blank-lines",
        ],
    )
    def test_hostile_input_is_quick_and_never_silent_by_crash(self, kg, command):
        assert len(command) <= 100_000
        start = time.monotonic()
        calls = kg.find_kills(command)
        assert time.monotonic() - start < 8
        assert any(c.unclear or c.pids or c.searches for c in calls)
