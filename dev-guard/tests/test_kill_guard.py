"""Tests for the kill command guard (hooks/kill_guard.py and its use in tool-selection-guard.py).

The hook is fed JSON and its verdict read back. No command under test is ever run.
Processes that the ownership tests need are started here, sleep, and are stopped by PID.
"""

import contextlib
import importlib
import json
import os
import signal
import subprocess
import sys
import time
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


@pytest.fixture
def kg(monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    return importlib.import_module("kill_guard")


@pytest.fixture
def verdict(tmp_path):
    """Return a function giving the hook's verdict on a command: silent, allow, ask or block."""

    def run(command: str, *, session_id: str | None = SESSION, rules: list | None = None):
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
            "tool_name": "Bash",
            "tool_input": {"command": command},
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
def orphan():
    """Start sleeping processes whose parent has exited; stop them, by PID, afterwards."""
    started: list[int] = []

    def start(session_id: str | None, *, how: str = "", args: tuple[str, ...] = ()) -> int:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
        if session_id is not None:
            env["CLAUDE_CODE_SESSION_ID"] = session_id
        launcher = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)',"
            f" *{args!r}], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
            f" stderr=subprocess.DEVNULL{how})\n"
            "print(p.pid)"
        )
        out = subprocess.run(
            [sys.executable, "-c", launcher], env=env, capture_output=True, text=True, check=True
        )
        pid = int(out.stdout)
        started.append(pid)
        time.sleep(0.2)  # let exec finish, so the start environment is the new program's
        return pid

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
        assert verdict(f"kill {orphan(SESSION, how=how)}")[0] == "silent"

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
            assert verdict(command)[0] == "silent", command

    def test_process_group_of_others_asks(self, verdict, orphan):
        pid = orphan(OTHER_SESSION, how=", process_group=0")
        assert verdict(f"kill -TERM -{pid}")[0] == "ask"

    def test_one_foreign_target_decides(self, verdict, orphan):
        ours, other = orphan(SESSION), orphan(OTHER_SESSION)
        assert verdict(f"kill {ours} {ours}")[0] == "silent"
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
            assert verdict(command)[0] in ("silent", "allow"), command

    def test_pattern_matching_only_ours_is_silent(self, verdict, orphan):
        tag = f"kg-{uuid.uuid4().hex}"
        orphan(SESSION, args=(tag,))
        for command in (f"pkill -f {tag}", f'pkill -9 -f "{tag}"', f"pkill -f '{tag}'"):
            assert verdict(command)[0] == "silent", command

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

    def session(self, kg, rows, *, infos=None, session_id=SESSION):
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
            marked[pid] = kg.StartInfo(exe, argv, (SESSION,))
        return kg.Session(session_id, table, own_pid=self.ME, read_info=marked.get)

    def test_descendant_needs_no_marker(self, kg):
        s = self.session(kg, {600: (450, 600, "/bin/sleep")}, session_id="something-else")
        assert s.owns(600)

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
            "gpg-agent",
            "dirmngr",
            "/usr/bin/ssh-agent",
            "-/opt/homebrew/bin/tmux",
            "tmux: server",
            "/opt/android/platform-tools/adb",
            "dockerd",
            "/Applications/Docker.app/Contents/MacOS/com.docker.backend",
        ],
    )
    def test_marker_never_counts_for_claude_t3_or_shared_helpers(self, kg, name):
        # Neither for the process itself, nor for anything running below it.
        s = self.session(kg, {600: (1, 600, name), 601: (600, 601, "/opt/bin/server")})
        assert not s.owns(600)
        assert not s.owns(601)

    @pytest.mark.parametrize(
        "exe, argv",
        [
            ("/opt/bin/node", ("node", "/x/node_modules/@anthropic-ai/claude-code/cli.js")),
            ("/opt/bin/node", ("node", "/opt/homebrew/bin/claude", "-p")),
            ("/opt/bin/node", ("node", "/home/u/.t3/runtime/versions/0.1/server.js")),
            ("/opt/jdk/bin/java", ("java", "-cp", "x.jar", "org.gradle.launcher.GradleDaemon")),
            # The name shown by `ps` can be changed by the process, its file can not.
            ("/opt/cask/claude", ("worker",)),
        ],
    )
    def test_disguised_claude_t3_and_gradle(self, kg, exe, argv):
        s = self.session(kg, {600: (1, 600, "worker")}, infos={600: (exe, argv)})
        assert not s.owns(600)

    def test_plain_orphan_counts(self, kg):
        s = self.session(kg, {600: (1, 600, "/x/claude-marketplace/.venv/bin/python")})
        assert s.owns(600)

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
            "bash <(echo 'kill 5')",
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
            ("pkill -xf foo -n", ("-x", "-f", "foo")),
            ("pkill -no --newest foo", ("foo",)),
            ("pkill --echo -$SIG foo", ("foo",)),
            ("pkill -f ~/bin/server", ("-f", os.path.expanduser("~/bin/server"))),
            ('APP=~/bin/x; pkill -f "$APP"', ("-f", os.path.expanduser("~/bin/x"))),
            ('pkill -f "$HOME/x"', ("-f", os.path.expanduser("~/x"))),
            ("pkill -f '~/x'", ("-f", "~/x")),
            ("gpkill foo", ("foo",)),
            ("pkill -SIGTERM -P 5", ("-P", "5")),
            ("pkill -- -x", ("--", "-x")),
            ("pkill --signal HUP --full x", ("--full", "x")),
        ],
    )
    def test_pkill_is_looked_up_with_its_own_options(self, kg, command, search):
        (call,) = kg.find_kills(command)
        assert call.searches == [search]

    def test_killall_names_are_literal_and_cut_like_process_names(self, kg):
        (call,) = kg.find_kills("killall -9 node.js 'Google Chrome Helper'")
        assert [s[-1] for s in call.searches] == [r"node\.js", "Google Chrome H"]
        # killall can hit the processes above it, which pgrep on macOS leaves out by default.
        assert all(("-a" in s) == (sys.platform == "darwin") for s in call.searches)

    def test_killall_ignoring_case(self, kg):
        for option in ("-I", "--ignore-case"):
            (call,) = kg.find_kills(f"killall {option} Node")
            assert "-i" in call.searches[0]

    def test_braces_make_several_searches(self, kg):
        for command in (
            "killall -9 {node,python3}",
            "for n in {node,python3}; do pkill $n; done",
            "for n in x{,y}; do pkill ${n}z; done",
        ):
            assert len({s[-1] for c in kg.find_kills(command) for s in c.searches}) == 2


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
            "pkill -fu nobody node",
            "pkill --euid nobody node",
            "killall -u nobody",
            "killall -u nobody node",
            "killall -9 -t ttys001",
        ],
    )
    def test_user_and_group_filters_ask(self, verdict, command):
        assert verdict(command)[0] == "ask"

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
            "pkill -f no-such-process-7c1f0a",
            "killall no-such-7c1f0a",
            "killall -l",
            "kill -9",
            "kill",
            "for i in 1 2 3; do echo $i; done; echo kill",
        ],
    )
    def test_no_question_and_no_block(self, verdict, command):
        action, message = verdict(command)
        # Rules other than the kill guard may speak up; the kill guard must not.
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

    def test_custom_rule_respects_its_exception(self, verdict):
        rules = [self.ALLOW[0] | {"exception": "-9"}]
        assert verdict(f"kill {GONE}; kill -9 999999998", rules=rules)[0] == "ask"
        assert verdict(f"kill {GONE} && kill -9 $(pgrep x)", rules=rules)[0] == "block"

    def test_trusted_kill_approves_nothing_else(self, verdict, tmp_path):
        env = os.environ | {"GUARD_DB_PATH": str(tmp_path / "guard.db")}
        subprocess.run(
            [sys.executable, str(SCRIPT), "--trust", "add", ASK_RULE, "--scope", "always"],
            env=env,
            check=True,
            capture_output=True,
        )
        for command in (
            f"find . -name x -exec rm -rf {{}} \\; -exec kill {GONE} \\;",
            f"find . -exec kill {GONE} ';' -delete",
            f"sudo kill {GONE}",
            f"kill {GONE} > notes.txt",
            f"kill {GONE} && rm -rf x",
            f"kill {GONE} | tee x",
        ):
            assert verdict(command)[0] == "silent", command

    def test_trusted_rule_allows(self, verdict, tmp_path):
        assert verdict(f"kill {GONE}")[0] == "ask"
        env = os.environ | {"GUARD_DB_PATH": str(tmp_path / "guard.db")}
        subprocess.run(
            [sys.executable, str(SCRIPT), "--trust", "add", ASK_RULE, "--scope", "always"],
            env=env,
            check=True,
            capture_output=True,
        )
        assert verdict(f"kill {GONE}")[0] == "allow"
        assert verdict("kill $p")[0] == "block"

    def test_bypass_prefix(self, verdict):
        assert verdict("GUARD_BYPASS=1 kill $p")[0] == "silent"

    def test_crash_asks(self, tmp_path):
        """If the kill guard breaks, the user decides."""
        probe = (
            "import runpy, sys, types\n"
            "broken = types.ModuleType('kill_guard')\n"
            "broken.review = lambda *a, **k: 1 / 0\n"
            "sys.modules['kill_guard'] = broken\n"
            f"sys.path.insert(0, {str(HOOKS)!r}); sys.argv = ['guard']\n"
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
        )
        env = os.environ | {
            "GUARD_DB_PATH": str(tmp_path / "g.db"),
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
    def test_hook_and_module_look_for_the_same_words(self, kg):
        assert f're.compile(r"{kg.KILL_WORD_RE.pattern}")' in SCRIPT.read_text()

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
            "kill " + '"' * 99_001,
            "kill " + "`" * 99_001,
            "kill " + "${" * 45_000,
            "kill " + "(" * 90_000,
            "".join(f"V{n}=$V{n - 1}$V{n - 1}; " for n in range(3000)) + "V0=1; kill $V2999",
            "for a in 1 2 3 4 5 6 7 8 9; do "
            + "".join(f"b{n}=$a$a$a; " for n in range(2000))
            + "kill $b1; done",
            "eval " * 15_000 + "kill 1",
            "kill <<A " * 9_000 + "\n",
            "true " + "| sh " * 24_000 + "| kill 5",
            "kill 1 " + "{a," * 30_000,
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
        ],
    )
    def test_hostile_input_is_quick_and_never_silent_by_crash(self, kg, command):
        start = time.monotonic()
        kg.find_kills(command[:100_000])
        assert time.monotonic() - start < 3
