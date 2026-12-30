"""Shared shell wrapper and keyword tables for dev-guard hook parsers.

Imported by both `kill_guard.py` and `destructive_guard.py` so wrapper option
tables stay single-sourced without forcing `kill_guard.py` to load on commands
that do not invoke kill.
"""

from __future__ import annotations

# Homebrew installs the GNU versions of these with a "g" in front.
ALSO_WITH_G: frozenset[str] = frozenset(
    {"kill", "pkill", "env", "find", "nice", "nohup", "stdbuf", "time", "timeout", "xargs"}
)

# Programs that run the command after them, with their options that take an argument.
WRAPPERS: dict[str, frozenset[str]] = {
    "arch": frozenset({"-e", "-d"}),
    "builtin": frozenset(),
    "caffeinate": frozenset({"-t", "-w"}),
    "chronic": frozenset(),
    "command": frozenset(),
    "doas": frozenset({"-C", "-u"}),
    "env": frozenset({"-a", "-u", "-C", "-P", "--argv0", "--unset", "--chdir"}),
    "exec": frozenset({"-a"}),
    "flock": frozenset({"-w", "-E", "--timeout", "--wait", "--conflict-exit-code"}),
    "ionice": frozenset({"-c", "-n", "--class", "--classdata"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "nocorrect": frozenset(),
    "noglob": frozenset(),
    "nohup": frozenset(),
    "rtk": frozenset(),
    "runuser": frozenset({"-u", "-g", "-G", "--user", "--group"}),
    "setsid": frozenset(),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "sudo": frozenset(
        {"-u", "-g", "-C", "-D", "-h", "-p", "-R", "-r", "-T", "-t", "-U"}
        | {"--user", "--group", "--close-from", "--chdir", "--host", "--prompt", "--chroot"}
        | {"--role", "--command-timeout", "--type", "--other-user"}
    ),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
}

PARALLEL_VALUE_OPTIONS: frozenset[str] = frozenset(
    {"-a", "-C", "-I", "-j", "-L", "-n", "-N", "-P", "-S", "--arg-file", "--colsep", "--delay"}
    | {"--jobs", "--joblog", "--max-args", "--max-procs", "--retries", "--sshlogin", "--timeout"}
)

WATCH_VALUE_OPTIONS: frozenset[str] = frozenset({"-n", "--interval", "-q", "--equexit"})

XARGS_VALUE_OPTIONS: frozenset[str] = frozenset(
    {"-a", "-d", "-E", "-I", "-J", "-L", "-n", "-P", "-R", "-S", "-s"}
    | {"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars"}
    | {"--process-slot-var"}
)

KEYWORDS: frozenset[str] = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "{", "}", "!"}
    | {"and", "or", "not"}  # fish
)
