"""Deterministic destructive-command and protected-state guard for tool-selection-guard.py.

Blocks unprotected bulk-wipe CLIs (Docker, Podman, Colima, OrbStack, Tart, simctl,
tmutil deletelocalsnapshots, non-literal docker rm/rmi, docker.sock mutations,
agent-invoked safe-clean/safe-scratch --apply/init-policy, and SAFE_CLEAN_* env
overrides), guards ~/.config/safe-clean and ~/.local/share/safe-clean from agent
writes across Write/Edit/NotebookEdit/Bash/Monitor, and enforces bounded ask rules
for `tmutil thinlocalsnapshots` and `safe-clean on-settle --apply`.

All failure paths (unparseable commands mentioning guarded CLIs, out-of-bounds
thinlocalsnapshots arguments, unexpected exceptions in caller) fail closed.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
from pathlib import Path

from shell_wrappers import (
    ALSO_WITH_G,
    KEYWORDS,
    PARALLEL_VALUE_OPTIONS,
    WATCH_VALUE_OPTIONS,
    WRAPPERS,
    XARGS_VALUE_OPTIONS,
)

# Bounded upper limits for `tmutil thinlocalsnapshots / <bytes> [<urgency>]`.
TMUTIL_MAX_PURGE_BYTES = 50_000_000_000  # 50 GB
TMUTIL_MAX_URGENCY = 2

ASKABLE_DESTRUCTIVE_RULES: frozenset[str] = frozenset(
    {
        "tmutil-thin-snapshots",
        "safe-clean-on-settle",
    }
)

_PROTECTED_ENV_VARS: frozenset[str] = frozenset(
    {
        "SAFE_CLEAN_STATE_DIR",
        "SAFE_CLEAN_CONFIG_DIR",
    }
)

_ENV_OVERRIDE_MSG = (
    "`SAFE_CLEAN_STATE_DIR` and `SAFE_CLEAN_CONFIG_DIR` cannot be overridden by agents. "
    "State and policy paths are fixed to prevent guard/policy tampering."
)

_TAMPER_MSG = (
    "Agent writes to `~/.config/safe-clean/` and `~/.local/share/safe-clean/` are blocked "
    "to protect policy, scratch registry, and audit logs. Run `safe-clean init-policy` "
    "directly in an interactive terminal to change policy."
)

_GUARDED_CLI_HINT_RE = re.compile(
    r"\b(?:docker|docker-compose|podman|colima|orbctl|tart|simctl|tmutil|"
    r"safe-clean|safe_clean\.py|safe-scratch|safe_scratch\.py)\b"
    r"|docker\.sock|SAFE_CLEAN_(?:STATE|CONFIG)_DIR"
    r"|(?:^|[\s'\"=/])(?:\.config|\.local/share)/safe-clean(?:/|$|[\s'\"])"
)

_STATE_PATH_HINT_RE = re.compile(r"(?:\.config|\.local/share)/safe-clean(?:/|$|[\s'\"])")

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_NONLITERAL_RE = re.compile(r"\$\(|`|\$|\*|\?")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")

_SHELL_BINS: frozenset[str] = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_SSH_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l", "-m", "-O", "-o"}
    | {"-p", "-Q", "-R", "-S", "-W", "-w"}
)
_UV_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--project",
        "--directory",
        "--config-file",
        "--cache-dir",
        "--python-preference",
        "--python-fetch",
    }
)

# Global flags taking a separate value argument before the subcommand.
_DOCKER_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-H",
        "--host",
        "--context",
        "--config",
        "-l",
        "--log-level",
        "--tlscacert",
        "--tlscert",
        "--tlskey",
        "--platform",
    }
)
_DOCKER_COMPOSE_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-f",
        "--file",
        "-p",
        "--project-name",
        "--env-file",
        "--profile",
        "--project-directory",
        "--ansi",
        "--progress",
        "--parallel",
    }
)
_PODMAN_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "--connection",
        "--url",
        "--identity",
        "--log-level",
        "--root",
        "--runroot",
        "--storage-driver",
        "--storage-opt",
        "--tmpdir",
        "--runtime",
        "--events-backend",
        "--cgroup-manager",
        "--hooks-dir",
        "--module",
    }
)
_COLIMA_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"-p", "--profile"})
_XCRUN_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--sdk", "--toolchain"})
_SIMCTL_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--set", "--profiles"})
_UV_RUN_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "--python",
        "-p",
        "--with",
        "--with-requirements",
        "--project",
        "--directory",
        "--env-file",
        "--package",
        "--group",
        "--extra",
        "--config-file",
        "--cache-dir",
        "--index-url",
        "--extra-index-url",
    }
)

_ALT_RUNTIME_DELETE_SPEC: dict[str, tuple[frozenset[str], str]] = {
    "colima": (
        _COLIMA_GLOBAL_VALUE_FLAGS,
        "`colima delete` irreversibly destroys the Colima VM and all its containers "
        "and volumes, and must be run directly by the user.",
    ),
    "orbctl": (
        frozenset(),
        "`orbctl delete` irreversibly destroys OrbStack VM/machine state and must be "
        "run directly by the user.",
    ),
    "tart": (
        frozenset(),
        "`tart delete` irreversibly destroys the Tart VM image and must be run "
        "directly by the user.",
    ),
}

_CURL_MUTATING_LONG_FLAGS: frozenset[str] = frozenset(
    {
        "--data",
        "--data-ascii",
        "--data-binary",
        "--data-raw",
        "--data-urlencode",
        "--json",
        "--form",
        "--form-string",
        "--upload-file",
    }
)
_CURL_MUTATING_SHORT_CHARS = "dFT"

_MUTATING_FS_CMDS: frozenset[str] = frozenset(
    {
        "tee",
        "rm",
        "mv",
        "cp",
        "ln",
        "chmod",
        "chown",
        "chflags",
        "install",
        "dd",
        "truncate",
        "sqlite3",
        "touch",
        "rmdir",
        "unlink",
        "shred",
    }
)

_MAX_UNWRAP_DEPTH = 6


class _UnparseableInnerError(ValueError):
    """Raised when an inner wrapped command mentioning a guarded CLI cannot be parsed."""

    def __init__(self, rule_name: str, message: str) -> None:
        super().__init__(message)
        self.rule_name = rule_name
        self.message = message


def _basename(token: str) -> str:
    return os.path.basename(token)


def _strip_g_prefix(name: str) -> str:
    if name.startswith("g") and name[1:] in ALSO_WITH_G:
        return name[1:]
    return name


def _has_nonliteral_syntax(tok: str) -> bool:
    """Linear-time check for shell expansions, subshells, or glob metacharacters."""
    if _NONLITERAL_RE.search(tok):
        return True
    open_idx = tok.find("[")
    return open_idx != -1 and tok.find("]", open_idx + 1) != -1


@functools.lru_cache(maxsize=8)
def _protected_roots_for_home(home: str) -> tuple[tuple[str, str], ...]:
    """Return cached (expanded, realpath) pairs for safe-clean state/config dirs."""
    roots = []
    for rel in (".config/safe-clean", ".local/share/safe-clean"):
        expanded = os.path.normpath(os.path.join(home, rel))
        real = os.path.realpath(expanded)
        roots.append((expanded, real))
    return tuple(roots)


def _expand_candidate_path(raw: str, *, home: str | None = None, cwd: str | None = None) -> str:
    h = home if home is not None else str(Path.home())
    expanded = raw.replace("${HOME}", h).replace("$HOME", h)
    expanded = os.path.expanduser(expanded)
    if cwd and not os.path.isabs(expanded):
        expanded = os.path.join(cwd, expanded)
    return expanded


def _is_protected_state_path(
    raw_path: str,
    *,
    cwd: str | None = None,
    home: str | None = None,
    roots: tuple[tuple[str, str], ...] | None = None,
) -> bool:
    if not raw_path or raw_path.startswith("-"):
        return False
    cleaned = raw_path
    if cleaned.startswith("file:"):
        cleaned = cleaned[5:].split("?", 1)[0]
    if not cleaned:
        return False
    h = home if home is not None else str(Path.home())
    resolved_roots = roots if roots is not None else _protected_roots_for_home(h)
    expanded = os.path.normpath(_expand_candidate_path(cleaned, home=h, cwd=cwd))
    real = os.path.realpath(expanded)
    for root_exp, root_real in resolved_roots:
        for candidate in (expanded, real):
            for root in (root_exp, root_real):
                if candidate == root or candidate.startswith(root + os.sep):
                    return True
    return False


def _skip_flags(tokens: list[str], idx: int, value_flags: frozenset[str]) -> int:
    """Advance idx past leading options, consuming separate values for value_flags."""
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            return idx + 1
        if not tok.startswith("-") or tok == "-":
            break
        if "=" in tok:
            idx += 1
            continue
        if tok in value_flags:
            idx += 2
            continue
        idx += 1
    return idx


def _has_flag(
    args: list[str],
    *,
    short_chars: str = "",
    long_flags: frozenset[str] = frozenset(),
    short_value_chars: str = "",
) -> bool:
    """Return True if any flag in args matches a short char or long flag (stopping at --).

    `short_value_chars` lists short-option characters that consume the remainder of a
    single-dash token as their argument (e.g. `perl -MList::Util`), preventing characters
    in the attached value from matching `short_chars`.
    """
    for tok in args:
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            continue
        if tok.startswith("--"):
            name, sep, val = tok.partition("=")
            if name in long_flags:
                if sep and val.lower() in ("false", "0", "no"):
                    continue
                return True
        elif short_chars:
            for ch in tok[1:]:
                if ch in short_chars:
                    return True
                if ch in short_value_chars:
                    break
    return False


def _extract_redirect_targets(command: str) -> list[str]:
    """Extract output redirection target paths from unquoted shell text."""
    targets: list[str] = []
    n = len(command)
    i = 0
    in_single = False
    in_double = False

    while i < n:
        ch = command[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue

        if ch == ">":
            # Consume >>, >|, >&, or single >
            i += 1
            if i < n and command[i] in (">", "|"):
                i += 1
            elif i < n and command[i] == "&":
                # >&fd or >&- (fd duplication) is not a file path; >&file (csh/zsh) is.
                i += 1
                j = i
                while j < n and command[j].isspace():
                    j += 1
                if j < n and (command[j] == "-" or command[j].isdigit()):
                    i = j + 1
                    continue
            while i < n and command[i].isspace():
                i += 1
            if i >= n:
                break
            # Read one shell word (single-quoted, double-quoted, or unquoted)
            buf: list[str] = []
            while i < n and not command[i].isspace() and command[i] not in ";&|<>()":
                c = command[i]
                if c == "'":
                    i += 1
                    while i < n and command[i] != "'":
                        buf.append(command[i])
                        i += 1
                    if i < n:
                        i += 1
                elif c == '"':
                    i += 1
                    while i < n and command[i] != '"':
                        if command[i] == "\\" and i + 1 < n:
                            i += 1
                        buf.append(command[i])
                        i += 1
                    if i < n:
                        i += 1
                elif c == "\\" and i + 1 < n:
                    i += 1
                    buf.append(command[i])
                    i += 1
                else:
                    buf.append(c)
                    i += 1
            if buf:
                targets.append("".join(buf))
            continue

        i += 1

    return targets


def _split_shell_clauses(text: str) -> list[str]:
    """Split a shell command string on unquoted ;, &&, ||, |, and newlines."""
    clauses: list[str] = []
    buf: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False

    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(text[i : i + 2])
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(text[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            clause = "".join(buf).strip()
            if clause:
                clauses.append(clause)
            buf = []
            i += 1
            continue
        if ch in ("|", "&"):
            if ch == "&" and i + 1 < n and text[i + 1] == "&":
                clause = "".join(buf).strip()
                if clause:
                    clauses.append(clause)
                buf = []
                i += 2
                continue
            if ch == "|":
                clause = "".join(buf).strip()
                if clause:
                    clauses.append(clause)
                buf = []
                i += 2 if (i + 1 < n and text[i + 1] == "|") else 1
                continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def _parse_inner_clauses(
    text: str,
    *,
    via_indirect: bool,
    depth: int,
    env_vars_seen: list[str],
    inner_clauses_seen: list[str] | None = None,
) -> list[tuple[list[str], bool]]:
    """Parse an inner shell string (from env -S, sh -c, eval, ssh, watch, parallel)."""
    if depth >= _MAX_UNWRAP_DEPTH:
        return []
    results: list[tuple[list[str], bool]] = []
    for clause in _split_shell_clauses(text):
        if inner_clauses_seen is not None:
            inner_clauses_seen.append(clause)
        try:
            inner_tokens = shlex.split(clause, posix=True)
        except ValueError:
            if _STATE_PATH_HINT_RE.search(clause):
                raise _UnparseableInnerError("safe-clean-state-tamper", _TAMPER_MSG) from None
            if _GUARDED_CLI_HINT_RE.search(clause):
                raise _UnparseableInnerError(
                    "destructive-command-unparseable",
                    "Could not parse wrapped command mentioning a guarded destructive CLI; "
                    "blocking fail-closed. Fix shell quoting and retry.",
                ) from None
            continue
        if not inner_tokens:
            continue
        sub_results = _unwrap_tokens_impl(
            inner_tokens,
            depth=depth + 1,
            env_vars_seen=env_vars_seen,
            inner_clauses_seen=inner_clauses_seen,
        )
        for sub_toks, sub_indirect in sub_results:
            results.append((sub_toks, via_indirect or sub_indirect))
    return results


def _extract_exec_clauses(
    tokens: list[str],
    start_idx: int,
    exec_flags: frozenset[str],
    terminators: frozenset[str],
    *,
    depth: int,
    env_vars_seen: list[str],
) -> list[tuple[list[str], bool]]:
    """Extract `-exec`/`-x` command clauses from `find` or `fd`."""
    results: list[tuple[list[str], bool]] = []
    i = start_idx
    n = len(tokens)
    while i < n:
        if tokens[i] in exec_flags:
            i += 1
            exec_toks: list[str] = []
            while i < n and tokens[i] not in terminators:
                exec_toks.append(tokens[i])
                i += 1
            if exec_toks:
                for sub_toks, _ in _unwrap_tokens_impl(
                    exec_toks, depth=depth + 1, env_vars_seen=env_vars_seen
                ):
                    results.append((sub_toks, True))
        i += 1
    return results


def _extract_shell_c_payload(tokens: list[str], start_idx: int) -> str | None:
    """Extract the command string after `-c` / `--command` for sh/bash/zsh/dash/ksh/fish."""
    i = start_idx
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            return None
        if not tok.startswith("-") or tok == "-":
            return None
        if tok in ("-c", "--command"):
            return tokens[i + 1] if i + 1 < n else None
        if tok.startswith("--command="):
            return tok.split("=", 1)[1]
        if tok in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if not tok.startswith("--") and "c" in tok[1:]:
            return tokens[i + 1] if i + 1 < n else None
        i += 1
    return None


def _peel_env_wrapper(
    tokens: list[str],
    idx: int,
    *,
    depth: int,
    env_vars_seen: list[str],
    inner_clauses_seen: list[str] | None = None,
) -> tuple[int, list[tuple[list[str], bool]] | None]:
    """Peel `env` flags/assignments; returns (next_idx, split_string_results_or_None)."""
    val_flags = WRAPPERS["env"]
    n = len(tokens)
    idx += 1
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in ("-S", "--split-string"):
            payload = tokens[idx + 1] if idx + 1 < n else ""
            if payload:
                return n, _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    inner_clauses_seen=inner_clauses_seen,
                )
            return n, []
        if tok.startswith("--split-string="):
            payload = tok.split("=", 1)[1]
            if payload:
                return n, _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    inner_clauses_seen=inner_clauses_seen,
                )
            return n, []
        if tok.startswith("-S") and len(tok) > 2:
            payload = tok[2:]
            return n, _parse_inner_clauses(
                payload,
                via_indirect=False,
                depth=depth,
                env_vars_seen=env_vars_seen,
                inner_clauses_seen=inner_clauses_seen,
            )
        if not tok.startswith("-") or tok == "-":
            break
        if "=" in tok:
            idx += 1
            continue
        if tok in val_flags:
            idx += 2
            continue
        idx += 1

    while idx < n and _ENV_ASSIGN_RE.match(tokens[idx]):
        env_vars_seen.append(tokens[idx].split("=", 1)[0])
        idx += 1
    return idx, None


def _peel_flock_wrapper(
    tokens: list[str],
    idx: int,
    *,
    depth: int,
    env_vars_seen: list[str],
    inner_clauses_seen: list[str] | None = None,
) -> tuple[int, list[tuple[list[str], bool]] | None]:
    """Peel `flock` flags; handles both `-c <cmd>` and positional `<lockfile> <cmd...>`."""
    val_flags = WRAPPERS["flock"]
    n = len(tokens)
    idx += 1
    cmd_payload: str | None = None
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in ("-c", "--command"):
            if idx + 1 < n:
                cmd_payload = tokens[idx + 1]
                idx += 2
                continue
            return n, []
        if tok.startswith("--command="):
            cmd_payload = tok.split("=", 1)[1]
            idx += 1
            continue
        if not tok.startswith("-") or tok == "-":
            break
        if "=" in tok:
            idx += 1
            continue
        if tok in val_flags:
            idx += 2
            continue
        idx += 1

    if cmd_payload is not None:
        return n, _parse_inner_clauses(
            cmd_payload,
            via_indirect=False,
            depth=depth,
            env_vars_seen=env_vars_seen,
            inner_clauses_seen=inner_clauses_seen,
        )
    # Skip positional <file|fd> before <command...>
    if idx < n and not tokens[idx].startswith("-"):
        idx += 1
    # Handle `flock <file> -c <cmd>` order as well
    if idx < n and tokens[idx] in ("-c", "--command") and idx + 1 < n:
        return n, _parse_inner_clauses(
            tokens[idx + 1],
            via_indirect=False,
            depth=depth,
            env_vars_seen=env_vars_seen,
            inner_clauses_seen=inner_clauses_seen,
        )
    return idx, None


def _unwrap_tokens_impl(
    tokens: list[str],
    *,
    depth: int,
    env_vars_seen: list[str],
    inner_clauses_seen: list[str] | None = None,
) -> list[tuple[list[str], bool]]:
    """Peel keywords, env assignments, wrappers, shells, eval, ssh, xargs, find, fd, parallel."""
    if depth >= _MAX_UNWRAP_DEPTH:
        return [(tokens, False)] if tokens else []

    idx = 0
    n = len(tokens)
    for _ in range(25):
        if idx >= n:
            return []
        tok = tokens[idx]
        if tok in KEYWORDS:
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            env_vars_seen.append(tok.split("=", 1)[0])
            idx += 1
            continue
        base = _strip_g_prefix(_basename(tok))

        # Check env-setting builtins so env overrides are captured even inside wrappers
        if base in ("export", "declare", "typeset", "local", "readonly"):
            for arg in tokens[idx + 1 :]:
                if not arg.startswith("-") and "=" in arg:
                    env_vars_seen.append(arg.split("=", 1)[0])
            return [(tokens[idx:], False)]
        if base == "set":
            rest = [a for a in tokens[idx + 1 :] if not a.startswith("-")]
            if rest:
                env_vars_seen.append(rest[0])
            return [(tokens[idx:], False)]
        if base == "launchctl" and idx + 2 < n and tokens[idx + 1] == "setenv":
            env_vars_seen.append(tokens[idx + 2])
            return [(tokens[idx:], False)]

        if base == "env":
            idx, split_res = _peel_env_wrapper(
                tokens,
                idx,
                depth=depth,
                env_vars_seen=env_vars_seen,
                inner_clauses_seen=inner_clauses_seen,
            )
            if split_res is not None:
                return split_res
            continue
        if base == "flock":
            idx, flock_res = _peel_flock_wrapper(
                tokens,
                idx,
                depth=depth,
                env_vars_seen=env_vars_seen,
                inner_clauses_seen=inner_clauses_seen,
            )
            if flock_res is not None:
                return flock_res
            continue
        if base in WRAPPERS:
            val_flags = WRAPPERS[base]
            idx += 1
            idx = _skip_flags(tokens, idx, val_flags)
            if base == "timeout" and idx < n and _DURATION_RE.match(tokens[idx]):
                idx += 1
            continue
        if base in _SHELL_BINS:
            payload = _extract_shell_c_payload(tokens, idx + 1)
            if payload is not None:
                return _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    inner_clauses_seen=inner_clauses_seen,
                )
            break
        if base == "eval":
            payload = " ".join(tokens[idx + 1 :]).strip()
            if payload:
                return _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    inner_clauses_seen=inner_clauses_seen,
                )
            return []
        if base == "ssh":
            s_idx = _skip_flags(tokens, idx + 1, _SSH_VALUE_FLAGS)
            # Skip destination host; remaining tokens form remote command
            if s_idx + 1 < n:
                payload = " ".join(tokens[s_idx + 1 :]).strip()
                if payload:
                    return _parse_inner_clauses(
                        payload,
                        via_indirect=False,
                        depth=depth,
                        env_vars_seen=env_vars_seen,
                        inner_clauses_seen=inner_clauses_seen,
                    )
            return [(tokens[idx:], False)]
        if base == "xargs":
            idx = _skip_flags(tokens, idx + 1, XARGS_VALUE_OPTIONS)
            if idx < n:
                return [
                    (sub_toks, True)
                    for sub_toks, _ in _unwrap_tokens_impl(
                        tokens[idx:], depth=depth + 1, env_vars_seen=env_vars_seen
                    )
                ]
            return []
        if base == "parallel":
            idx = _skip_flags(tokens, idx + 1, PARALLEL_VALUE_OPTIONS)
            if idx >= n:
                return []
            tail = tokens[idx:]
            if ":::" in tail:
                sep_pos = tail.index(":::")
                cmd_part = tail[:sep_pos]
                if cmd_part:
                    return [
                        (sub_toks, True)
                        for sub_toks, _ in _unwrap_tokens_impl(
                            cmd_part, depth=depth + 1, env_vars_seen=env_vars_seen
                        )
                    ]
                # `parallel ::: "cmd1" "cmd2"` executes each argument as a command
                results: list[tuple[list[str], bool]] = []
                for arg in tail[sep_pos + 1 :]:
                    if arg == ":::":
                        continue
                    results.extend(
                        _parse_inner_clauses(
                            arg, via_indirect=True, depth=depth, env_vars_seen=env_vars_seen
                        )
                    )
                return results
            return [
                (sub_toks, True)
                for sub_toks, _ in _unwrap_tokens_impl(
                    tail, depth=depth + 1, env_vars_seen=env_vars_seen
                )
            ]
        if base == "watch":
            idx = _skip_flags(tokens, idx + 1, WATCH_VALUE_OPTIONS)
            if idx >= n:
                return []
            tail = tokens[idx:]
            if len(tail) == 1:
                return _parse_inner_clauses(
                    tail[0], via_indirect=False, depth=depth, env_vars_seen=env_vars_seen
                )
            return _unwrap_tokens_impl(tail, depth=depth + 1, env_vars_seen=env_vars_seen)
        if base == "find":
            return _extract_exec_clauses(
                tokens,
                idx + 1,
                frozenset({"-exec", "-execdir", "-ok", "-okdir"}),
                frozenset({";", "+"}),
                depth=depth,
                env_vars_seen=env_vars_seen,
            )
        if base == "fd":
            return _extract_exec_clauses(
                tokens,
                idx + 1,
                frozenset({"-x", "--exec", "-X", "--exec-batch"}),
                frozenset({";"}),
                depth=depth,
                env_vars_seen=env_vars_seen,
            )
        break

    return [(tokens[idx:], False)] if idx < n else []


def _check_docker(args: list[str], *, via_indirect: bool) -> tuple[str, str, str] | None:
    """Check docker subcommands after stripping docker global flags."""
    if not args:
        return None
    sub = args[0]
    rest = args[1:]

    if sub == "system" and rest and rest[0] == "prune":
        return (
            "block",
            "docker-system-prune",
            "`docker system prune` is a bulk wipe that can destroy other sessions' or local "
            "stack containers, images, and volumes. Use `safe-clean run --kind docker --dry-run` "
            "for policy-checked cleanup.",
        )

    if sub == "volume" and rest:
        vol_idx = _skip_flags(rest, 0, frozenset())
        vol_action = rest[vol_idx] if vol_idx < len(rest) else ""
        if vol_action in ("rm", "remove", "prune"):
            return (
                "block",
                "docker-volume-destructive",
                f"`docker volume {vol_action}` permanently deletes volume data. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )

    if sub == "image" and rest:
        img_idx = _skip_flags(rest, 0, frozenset())
        img_action = rest[img_idx] if img_idx < len(rest) else ""
        img_tail = rest[img_idx + 1 :]
        if img_action == "prune" and _has_flag(
            img_tail, short_chars="a", long_flags=frozenset({"--all"})
        ):
            return (
                "block",
                "docker-bulk-prune",
                "`docker image prune -a/--all` removes all unused images across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )
        if img_action in ("rm", "remove"):
            return _check_docker_nonliteral_rm(
                f"docker image {img_action}", img_tail, via_indirect=via_indirect
            )

    if sub == "container" and rest:
        ctr_idx = _skip_flags(rest, 0, frozenset())
        ctr_action = rest[ctr_idx] if ctr_idx < len(rest) else ""
        ctr_tail = rest[ctr_idx + 1 :]
        if ctr_action == "prune":
            return (
                "block",
                "docker-bulk-prune",
                "`docker container prune` removes all stopped containers across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )
        if ctr_action in ("rm", "remove"):
            return _check_docker_nonliteral_rm(
                f"docker container {ctr_action}", ctr_tail, via_indirect=via_indirect
            )

    if sub in ("builder", "buildx") and rest:
        b_idx = _skip_flags(rest, 0, frozenset({"--builder"}))
        b_action = rest[b_idx] if b_idx < len(rest) else ""
        b_tail = rest[b_idx + 1 :]
        if b_action == "prune" and _has_flag(
            b_tail, short_chars="a", long_flags=frozenset({"--all"})
        ):
            return (
                "block",
                "docker-bulk-prune",
                f"`docker {sub} prune -a/--all` wipes all build cache across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )

    if sub == "network" and rest:
        net_idx = _skip_flags(rest, 0, frozenset())
        net_action = rest[net_idx] if net_idx < len(rest) else ""
        if net_action == "prune":
            return (
                "block",
                "docker-bulk-prune",
                "`docker network prune` removes all unused Docker networks across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )

    if sub == "compose":
        return _check_docker_compose(rest)

    if sub in ("rm", "rmi"):
        return _check_docker_nonliteral_rm(f"docker {sub}", rest, via_indirect=via_indirect)

    return None


def _check_docker_compose(args: list[str]) -> tuple[str, str, str] | None:
    idx = _skip_flags(args, 0, _DOCKER_COMPOSE_GLOBAL_VALUE_FLAGS)
    if idx >= len(args):
        return None
    action = args[idx]
    tail = args[idx + 1 :]
    if action in ("down", "rm") and _has_flag(
        tail, short_chars="v", long_flags=frozenset({"--volumes"})
    ):
        return (
            "block",
            "docker-compose-volumes",
            f"`docker compose {action} -v/--volumes` destroys named/anonymous volumes. "
            "Remove `-v`/`--volumes` to keep volumes intact, or use "
            "`safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )
    return None


def _check_docker_nonliteral_rm(
    label: str, args: list[str], *, via_indirect: bool
) -> tuple[str, str, str] | None:
    if via_indirect:
        return (
            "block",
            "docker-nonliteral-rm",
            f"Dynamic/piped `{label}` (via xargs/find/parallel) can delete unrelated objects. "
            "Pass explicit literal IDs or use `safe-clean run --kind docker --dry-run`.",
        )
    after_double_dash = False
    for tok in args:
        if not after_double_dash and tok == "--":
            after_double_dash = True
            continue
        if not after_double_dash and tok.startswith("-"):
            continue
        if _has_nonliteral_syntax(tok) or tok == "{}":
            return (
                "block",
                "docker-nonliteral-rm",
                f"`{label}` with shell expansion, subshell, or glob (`{tok}`) can delete "
                "unrelated objects. Pass explicit literal IDs or use "
                "`safe-clean run --kind docker --dry-run`.",
            )
    return None


def _check_docker_socket(base: str, args: list[str]) -> tuple[str, str, str] | None:
    if not any("docker.sock" in tok for tok in args):
        return None
    if base in ("socat", "nc", "ncat", "netcat"):
        return (
            "block",
            "docker-socket-mutate",
            f"Raw `{base}` access to `docker.sock` bypasses Docker CLI guards. "
            "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
        )
    if base != "curl":
        return None

    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            i += 1
            continue

        # Long flags: --data, --data=..., --request, --request=...
        if tok.startswith("--"):
            name, has_eq, val = tok.partition("=")
            if name in _CURL_MUTATING_LONG_FLAGS:
                return (
                    "block",
                    "docker-socket-mutate",
                    "Mutating `curl` request against `docker.sock` bypasses Docker CLI guards. "
                    "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
                )
            if name == "--request":
                method = val if has_eq else (args[i + 1] if i + 1 < n else "")
                if method.upper() not in ("GET", "HEAD"):
                    return (
                        "block",
                        "docker-socket-mutate",
                        f"Non-GET `curl --request {method or '?'}` against `docker.sock` bypasses "
                        "Docker CLI guards. Use the Docker CLI or "
                        "`safe-clean run --kind docker --dry-run` instead.",
                    )
                i += 1 if has_eq else 2
                continue
            i += 1
            continue

        # Short flags (possibly bundled or with attached values, e.g. -sX DELETE, -d{}, -XPOST)
        body = tok[1:]
        step = 1
        for pos, ch in enumerate(body):
            if ch in _CURL_MUTATING_SHORT_CHARS:
                return (
                    "block",
                    "docker-socket-mutate",
                    "Mutating `curl` request against `docker.sock` bypasses Docker CLI guards. "
                    "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
                )
            if ch == "X":
                attached = body[pos + 1 :]
                if attached:
                    method = attached
                else:
                    method = args[i + 1] if i + 1 < n else ""
                    step = 2
                if method.upper() not in ("GET", "HEAD"):
                    return (
                        "block",
                        "docker-socket-mutate",
                        f"Non-GET `curl -X {method or '?'}` against `docker.sock` bypasses "
                        "Docker CLI guards. Use the Docker CLI or "
                        "`safe-clean run --kind docker --dry-run` instead.",
                    )
                break
        i += step
    return None


def _check_podman(args: list[str]) -> tuple[str, str, str] | None:
    idx = _skip_flags(args, 0, _PODMAN_GLOBAL_VALUE_FLAGS)
    if idx >= len(args):
        return None
    sub = args[idx]
    rest = args[idx + 1 :]
    if sub == "system" and rest and rest[0] == "prune":
        return (
            "block",
            "alt-runtime-destructive",
            "`podman system prune` is an irreversible bulk wipe of container runtime state "
            "and must be run directly by the user.",
        )
    if sub == "volume" and rest:
        v_idx = _skip_flags(rest, 0, frozenset())
        v_action = rest[v_idx] if v_idx < len(rest) else ""
        if v_action in ("rm", "remove", "prune"):
            return (
                "block",
                "alt-runtime-destructive",
                f"`podman volume {v_action}` is an irreversible container-runtime deletion "
                "and must be run directly by the user.",
            )
    return None


def _check_simctl(args: list[str], label: str) -> tuple[str, str, str] | None:
    sim_idx = _skip_flags(args, 0, _SIMCTL_GLOBAL_VALUE_FLAGS)
    if sim_idx < len(args) and args[sim_idx] in ("delete", "erase"):
        return (
            "block",
            "simctl-delete",
            f"`{label} {args[sim_idx]}` irreversibly wipes simulator devices/data "
            "and must be run directly by the user.",
        )
    return None


def _check_tmutil(args: list[str]) -> tuple[str, str, str] | None:
    if not args:
        return None
    sub = args[0]
    tail = args[1:]
    if sub == "deletelocalsnapshots":
        return (
            "block",
            "tmutil-delete-snapshots",
            "`tmutil deletelocalsnapshots` deletes local Time Machine snapshots across volumes "
            "and is blocked. For bounded snapshot thinning in resource threads, use "
            "`tmutil thinlocalsnapshots / <bytes> <urgency>` "
            f"(bytes <= {TMUTIL_MAX_PURGE_BYTES}, urgency 1 or 2).",
        )
    if sub == "thinlocalsnapshots":
        if len(tail) not in (2, 3):
            return (
                "block",
                "tmutil-thin-unbounded",
                "`tmutil thinlocalsnapshots` requires exact bounded arguments: "
                "`tmutil thinlocalsnapshots / <purge_bytes> [<urgency>]` "
                f"with mount `/`, positive integer bytes <= {TMUTIL_MAX_PURGE_BYTES} (50 GB), "
                f"and optional urgency 1..{TMUTIL_MAX_URGENCY}.",
            )
        mount, raw_bytes = tail[0], tail[1]
        raw_urgency = tail[2] if len(tail) == 3 else None
        if mount != "/":
            return (
                "block",
                "tmutil-thin-unbounded",
                f"`tmutil thinlocalsnapshots` mount must be `/` (got `{mount}`). "
                f"Bounds: mount `/`, 0 < bytes <= {TMUTIL_MAX_PURGE_BYTES} (50 GB), "
                f"urgency 1..{TMUTIL_MAX_URGENCY}.",
            )
        if not _DIGITS_RE.fullmatch(raw_bytes):
            return (
                "block",
                "tmutil-thin-unbounded",
                f"`tmutil thinlocalsnapshots` purge amount must be a literal positive integer "
                f"<= {TMUTIL_MAX_PURGE_BYTES} (50 GB); got `{raw_bytes}`.",
            )
        purge_bytes = int(raw_bytes)
        if purge_bytes <= 0 or purge_bytes > TMUTIL_MAX_PURGE_BYTES:
            return (
                "block",
                "tmutil-thin-unbounded",
                f"`tmutil thinlocalsnapshots` purge amount {purge_bytes} exceeds bounds "
                f"(must be 1..{TMUTIL_MAX_PURGE_BYTES} bytes, i.e. <= 50 GB).",
            )
        if raw_urgency is not None:
            if not _DIGITS_RE.fullmatch(raw_urgency):
                return (
                    "block",
                    "tmutil-thin-unbounded",
                    f"`tmutil thinlocalsnapshots` urgency must be literal 1 or 2; "
                    f"got `{raw_urgency}`.",
                )
            urgency = int(raw_urgency)
            if urgency < 1 or urgency > TMUTIL_MAX_URGENCY:
                return (
                    "block",
                    "tmutil-thin-unbounded",
                    f"`tmutil thinlocalsnapshots` urgency {urgency} exceeds bounds "
                    f"(must be 1..{TMUTIL_MAX_URGENCY}).",
                )
        return (
            "ask",
            "tmutil-thin-snapshots",
            f"Bounded APFS snapshot thinning requested (`tmutil thinlocalsnapshots / {purge_bytes}`"
            + (f" urgency {raw_urgency}" if raw_urgency is not None else "")
            + "). Confirm or trust for resource-management threads.",
        )
    return None


def _match_safe_clean_target(tokens: list[str], idx: int) -> tuple[str, list[str]] | None:
    """Match `safe-clean`/`safe-scratch` directly or through a Python interpreter."""
    if idx >= len(tokens):
        return None
    target = _basename(tokens[idx])
    if _PYTHON_BIN_RE.fullmatch(target) and idx + 1 < len(tokens):
        p_idx = _skip_flags(tokens, idx + 1, frozenset({"-m", "-c", "-W", "-X"}))
        if p_idx < len(tokens):
            target = _basename(tokens[p_idx])
            idx = p_idx
    if target in ("safe-clean", "safe_clean.py"):
        return ("safe-clean", tokens[idx + 1 :])
    if target in ("safe-scratch", "safe_scratch.py"):
        return ("safe-scratch", tokens[idx + 1 :])
    return None


def _extract_safe_clean_or_scratch(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Detect `safe-clean`, `safe-scratch`, direct `python*`, or `uv [...] run ...`."""
    if not tokens:
        return None
    direct = _match_safe_clean_target(tokens, 0)
    if direct is not None:
        return direct
    if _basename(tokens[0]) == "uv":
        uv_idx = _skip_flags(tokens, 1, _UV_GLOBAL_VALUE_FLAGS)
        if uv_idx < len(tokens) and tokens[uv_idx] == "run":
            run_idx = _skip_flags(tokens, uv_idx + 1, _UV_RUN_VALUE_FLAGS)
            return _match_safe_clean_target(tokens, run_idx)
    return None


def _check_safe_clean_cli(kind: str, args: list[str]) -> tuple[str, str, str] | None:
    if not args:
        return None
    idx = _skip_flags(args, 0, frozenset())
    if idx >= len(args):
        return None
    sub = args[idx]
    tail = args[idx + 1 :]
    has_apply = _has_flag(tail, long_flags=frozenset({"--apply"}))

    if kind == "safe-clean":
        if sub == "init-policy":
            return (
                "block",
                "safe-clean-agent-apply",
                "`safe-clean init-policy` requires interactive human execution in a terminal "
                "and cannot be run by an agent.",
            )
        if sub in ("run", "expire-refs") and has_apply:
            return (
                "block",
                "safe-clean-agent-apply",
                f"`safe-clean {sub} --apply` requires interactive human approval in a terminal "
                "and cannot be run by an agent. Use `--dry-run` to inspect candidates.",
            )
        if sub == "on-settle" and has_apply:
            return (
                "ask",
                "safe-clean-on-settle",
                "`safe-clean on-settle --apply` performs proof-verified settle-time cleanup. "
                "Confirm or trust this rule for orchestrator threads.",
            )
    elif kind == "safe-scratch" and sub == "gc" and has_apply:
        return (
            "block",
            "safe-clean-agent-apply",
            "`safe-scratch gc --apply` requires interactive human approval in a terminal "
            "and cannot be run by an agent. Use `safe-scratch gc --dry-run` to inspect.",
        )
    return None


def _evaluate_command_tokens(
    tokens: list[str], *, via_indirect: bool
) -> tuple[str, str, str] | None:
    if not tokens:
        return None
    base = _basename(tokens[0])
    rest = tokens[1:]

    if base == "docker":
        idx = _skip_flags(rest, 0, _DOCKER_GLOBAL_VALUE_FLAGS)
        return _check_docker(rest[idx:], via_indirect=via_indirect)

    if base == "docker-compose":
        return _check_docker_compose(rest)

    if base in ("curl", "socat", "nc", "ncat", "netcat"):
        return _check_docker_socket(base, rest)

    if base == "podman":
        return _check_podman(rest)

    if base in _ALT_RUNTIME_DELETE_SPEC:
        val_flags, msg = _ALT_RUNTIME_DELETE_SPEC[base]
        idx = _skip_flags(rest, 0, val_flags)
        if idx < len(rest) and rest[idx] == "delete":
            return ("block", "alt-runtime-destructive", msg)

    if base == "xcrun":
        idx = _skip_flags(rest, 0, _XCRUN_GLOBAL_VALUE_FLAGS)
        if idx < len(rest) and _basename(rest[idx]) == "simctl":
            return _check_simctl(rest[idx + 1 :], "xcrun simctl")

    if base == "simctl":
        return _check_simctl(rest, "simctl")

    if base == "tmutil":
        return _check_tmutil(rest)

    sc = _extract_safe_clean_or_scratch(tokens)
    if sc is not None:
        return _check_safe_clean_cli(sc[0], sc[1])

    return None


def _check_bash_mutation_tokens(
    tokens: list[str],
    *,
    cwd: str | None = None,
    home: str | None = None,
    roots: tuple[tuple[str, str], ...] | None = None,
) -> bool:
    if not tokens:
        return False
    base = _strip_g_prefix(_basename(tokens[0]))
    rest = tokens[1:]

    if base == "sqlite3":
        # Allow explicit read-only queries (`sqlite3 -readonly ...`)
        for tok in rest:
            if tok == "--":
                break
            if tok in ("-readonly", "--readonly"):
                return False

    if base in ("cp", "ln"):
        # Only inspect destination operand(s) — reading a protected file as source is harmless.
        target_dir: str | None = None
        positionals: list[str] = []
        i = 0
        after_dd = False
        while i < len(rest):
            tok = rest[i]
            if not after_dd and tok == "--":
                after_dd = True
                i += 1
                continue
            if not after_dd and tok.startswith("--target-directory="):
                target_dir = tok.split("=", 1)[1]
                i += 1
                continue
            if not after_dd and tok in ("-t", "--target-directory") and i + 1 < len(rest):
                target_dir = rest[i + 1]
                i += 2
                continue
            if not after_dd and tok.startswith("-"):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        if target_dir is not None:
            return _is_protected_state_path(target_dir, cwd=cwd, home=home, roots=roots)
        if positionals:
            return _is_protected_state_path(positionals[-1], cwd=cwd, home=home, roots=roots)
        return False

    if base in _MUTATING_FS_CMDS:
        for tok in rest:
            if tok == "--":
                continue
            if base == "dd" and tok.startswith("of="):
                if _is_protected_state_path(tok[3:], cwd=cwd, home=home, roots=roots):
                    return True
                continue
            if tok.startswith("--target-directory="):
                if _is_protected_state_path(tok.split("=", 1)[1], cwd=cwd, home=home, roots=roots):
                    return True
                continue
            if tok.startswith("-"):
                continue
            if _is_protected_state_path(tok, cwd=cwd, home=home, roots=roots):
                return True
        return False

    if base in ("sed", "perl"):
        value_chars = "ef" if base == "sed" else "MmIeEfC"
        if _has_flag(
            rest,
            short_chars="i",
            long_flags=frozenset({"--in-place"}),
            short_value_chars=value_chars,
        ):
            for tok in rest:
                if not tok.startswith("-") and _is_protected_state_path(
                    tok, cwd=cwd, home=home, roots=roots
                ):
                    return True

    return False


def check_destructive_command(subcmd: str) -> tuple[str, str, str] | None:
    """Evaluate a single shell subcommand for deterministic destructive-command rules.

    Returns (action, rule_name, message) where action is 'block' or 'ask',
    or None if no rule matches. Fails closed if a command mentioning a guarded
    CLI cannot be parsed.
    """
    if not subcmd or not subcmd.strip():
        return None

    try:
        tokens = shlex.split(subcmd, posix=True)
    except ValueError:
        if _GUARDED_CLI_HINT_RE.search(subcmd):
            return (
                "block",
                "destructive-command-unparseable",
                "Could not parse command mentioning a guarded destructive CLI; blocking "
                "fail-closed. Fix shell quoting and retry.",
            )
        return None

    if not tokens:
        return None

    env_vars_seen: list[str] = []
    try:
        unwrapped = _unwrap_tokens_impl(tokens, depth=0, env_vars_seen=env_vars_seen)
    except _UnparseableInnerError as exc:
        return ("block", exc.rule_name, exc.message)

    if any(v in _PROTECTED_ENV_VARS for v in env_vars_seen):
        return ("block", "safe-clean-env-override", _ENV_OVERRIDE_MSG)

    for cmd_tokens, via_indirect in unwrapped:
        verdict = _evaluate_command_tokens(cmd_tokens, via_indirect=via_indirect)
        if verdict is not None:
            return verdict

    return None


def check_protected_state_write(
    tool_name: str,
    file_path: str | None,
    command: str | None,
    *,
    cwd: str | None = None,
) -> tuple[str, str, str] | None:
    """Block Write/Edit/NotebookEdit/Bash/Monitor mutations targeting safe-clean state/config."""
    home = str(Path.home())
    roots = _protected_roots_for_home(home)

    if tool_name in ("Write", "Edit", "NotebookEdit"):
        if file_path and _is_protected_state_path(file_path, cwd=cwd, home=home, roots=roots):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        return None

    if tool_name in ("Bash", "Monitor") and command:
        for target in _extract_redirect_targets(command):
            if _is_protected_state_path(target, cwd=cwd, home=home, roots=roots):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            if _STATE_PATH_HINT_RE.search(command):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
            return None

        inner_clauses_seen: list[str] = []
        try:
            unwrapped = _unwrap_tokens_impl(
                tokens, depth=0, env_vars_seen=[], inner_clauses_seen=inner_clauses_seen
            )
        except _UnparseableInnerError as exc:
            if exc.rule_name == "safe-clean-state-tamper":
                return ("block", exc.rule_name, exc.message)
            return None

        for inner_clause in inner_clauses_seen:
            for target in _extract_redirect_targets(inner_clause):
                if _is_protected_state_path(target, cwd=cwd, home=home, roots=roots):
                    return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

        for cmd_tokens, _ in unwrapped:
            if _check_bash_mutation_tokens(cmd_tokens, cwd=cwd, home=home, roots=roots):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    return None


def check_bash_segment(
    subcmd: str,
    *,
    tool_name: str = "Bash",
    cwd: str | None = None,
    block_only: bool = False,
) -> tuple[str, str, str] | None:
    """Single-pass check combining protected-state mutation and destructive-command rules.

    Parses `shlex.split` and unwraps wrappers once per pipe segment.
    """
    if not subcmd or not subcmd.strip():
        return None

    home = str(Path.home())
    roots = _protected_roots_for_home(home)

    if tool_name in ("Bash", "Monitor"):
        for target in _extract_redirect_targets(subcmd):
            if _is_protected_state_path(target, cwd=cwd, home=home, roots=roots):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    try:
        tokens = shlex.split(subcmd, posix=True)
    except ValueError:
        if _STATE_PATH_HINT_RE.search(subcmd):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        if _GUARDED_CLI_HINT_RE.search(subcmd):
            return (
                "block",
                "destructive-command-unparseable",
                "Could not parse command mentioning a guarded destructive CLI; blocking "
                "fail-closed. Fix shell quoting and retry.",
            )
        return None

    if not tokens:
        return None

    env_vars_seen: list[str] = []
    inner_clauses_seen: list[str] = []
    try:
        unwrapped = _unwrap_tokens_impl(
            tokens, depth=0, env_vars_seen=env_vars_seen, inner_clauses_seen=inner_clauses_seen
        )
    except _UnparseableInnerError as exc:
        return ("block", exc.rule_name, exc.message)

    if tool_name in ("Bash", "Monitor"):
        for inner_clause in inner_clauses_seen:
            for target in _extract_redirect_targets(inner_clause):
                if _is_protected_state_path(target, cwd=cwd, home=home, roots=roots):
                    return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    if any(v in _PROTECTED_ENV_VARS for v in env_vars_seen):
        return ("block", "safe-clean-env-override", _ENV_OVERRIDE_MSG)

    deferred_ask: tuple[str, str, str] | None = None
    for cmd_tokens, via_indirect in unwrapped:
        if tool_name in ("Bash", "Monitor") and _check_bash_mutation_tokens(
            cmd_tokens, cwd=cwd, home=home, roots=roots
        ):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        verdict = _evaluate_command_tokens(cmd_tokens, via_indirect=via_indirect)
        if verdict is not None:
            if verdict[0] == "block":
                return verdict
            if not block_only and deferred_ask is None:
                deferred_ask = verdict

    return deferred_ask
