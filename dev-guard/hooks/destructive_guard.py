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

import fnmatch
import functools
import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from shell_wrappers import (
    ALSO_WITH_G,
    KEYWORDS,
    PARALLEL_VALUE_OPTIONS,
    WATCH_VALUE_OPTIONS,
    WRAPPERS,
    XARGS_VALUE_OPTIONS,
)

_CASE_INSENSITIVE_FS = sys.platform == "darwin"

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

_UNPARSEABLE_MSG = (
    "Could not parse command mentioning a guarded destructive CLI; blocking "
    "fail-closed. Fix shell quoting and retry."
)

_GUARDED_CLI_HINT_RE = re.compile(
    r"\b(?:docker|docker-compose|podman|colima|orbctl|tart|simctl|tmutil|"
    r"safe-clean|safe_clean(?:\.py)?|safe-scratch|safe_scratch(?:\.py)?)\b"
    r"|docker\.sock|SAFE_CLEAN_(?:STATE|CONFIG)_DIR"
    r"|(?:^|[\s'\"=/])(?i:(?:\.config|\.local/share)/safe-clean)(?:/|$|[\s'\"])"
)

_STATE_PATH_HINT_RE = re.compile(
    r"(?:\.config|\.local/share)/safe-clean(?:/|$|[\s'\"])", re.IGNORECASE
)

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
        "-c",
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
    if name.startswith("g") and (
        name[1:] in ALSO_WITH_G or name[1:] in _MUTATING_FS_CMDS or name[1:] == "sed"
    ):
        return name[1:]
    return name


def _resolve_dir(raw_dir: str, current_cwd: str | None, *, home: str) -> str:
    expanded = os.path.expanduser(raw_dir.replace("${HOME}", home).replace("$HOME", home))
    if not os.path.isabs(expanded):
        base = current_cwd if current_cwd is not None else os.getcwd()
        expanded = os.path.join(base, expanded)
    return os.path.normpath(expanded)


def _update_cwd_from_tokens(tokens: list[str], current_cwd: str | None, *, home: str) -> str | None:
    """Update tracked cwd when tokens represent a `cd` or `pushd` command."""
    if not tokens:
        return current_cwd
    cmd = tokens[0].lstrip("(")
    if cmd not in ("cd", "pushd"):
        return current_cwd
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "-":
        if tokens[idx] == "--":
            idx += 1
            break
        idx += 1
    if idx >= len(tokens):
        return home
    target = tokens[idx].rstrip(")")
    if target == "-":
        return None
    return _resolve_dir(target, current_cwd, home=home)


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
    has_glob = any(ch in cleaned for ch in "*?[")
    for root_exp, root_real in resolved_roots:
        for candidate in (expanded, real):
            cand_cmp = candidate.lower() if _CASE_INSENSITIVE_FS else candidate
            for root in (root_exp, root_real):
                root_cmp = root.lower() if _CASE_INSENSITIVE_FS else root
                if cand_cmp == root_cmp or cand_cmp.startswith(root_cmp + os.sep):
                    return True
                if has_glob and _glob_matches_protected_root(cand_cmp, root_cmp):
                    return True
    return False


def _glob_matches_protected_root(cand: str, root: str) -> bool:
    """Return True if POSIX shell glob `cand` can match `root` or a path inside `root`."""
    root_parts = root.split(os.sep)
    cand_parts = cand.split(os.sep)
    if len(cand_parts) < len(root_parts):
        return False
    for rp, cp in zip(root_parts, cand_parts[: len(root_parts)], strict=True):
        # POSIX shell globs do not match leading dotfiles unless the pattern starts with '.'
        if rp.startswith(".") and not cp.startswith("."):
            return False
        if not fnmatch.fnmatchcase(rp, cp):
            return False
    return True


def _strip_posix_comments(text: str) -> str:
    """Strip unquoted POSIX shell comments (`#` at word start only, never mid-word)."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";&|()"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _shlex_split_posix(text: str) -> list[str]:
    """Split shell text respecting POSIX comments (word-start `#` only)."""
    return shlex.split(_strip_posix_comments(text), comments=False, posix=True)


def _takes_next_arg(tok: str, value_flags: frozenset[str]) -> bool:
    """Return True if `tok` is a value-taking option (exact or bundled short flag)."""
    if tok in value_flags:
        return True
    if tok.startswith("--") or not tok.startswith("-") or len(tok) <= 2:
        return False
    short_vals = {f[1] for f in value_flags if len(f) == 2 and f.startswith("-")}
    if not short_vals:
        return False
    body = tok[1:]
    for pos, ch in enumerate(body):
        if ch in short_vals:
            return pos == len(body) - 1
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
        if _takes_next_arg(tok, value_flags):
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
    cwd: str | None = None,
    home: str | None = None,
    inner_clauses_seen: list[tuple[str, str | None]] | None = None,
) -> list[tuple[list[str], bool, str | None]]:
    """Parse an inner shell string (from env -S, sh -c, eval, ssh, watch, parallel)."""
    if depth >= _MAX_UNWRAP_DEPTH:
        return []
    h = home if home is not None else str(Path.home())
    clause_cwd = cwd
    results: list[tuple[list[str], bool, str | None]] = []
    for clause in _split_shell_clauses(text):
        if inner_clauses_seen is not None:
            inner_clauses_seen.append((clause, clause_cwd))
        try:
            inner_tokens = _shlex_split_posix(clause)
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
            cwd=clause_cwd,
            home=h,
            inner_clauses_seen=inner_clauses_seen,
        )
        for sub_toks, sub_indirect, sub_cwd in sub_results:
            results.append((sub_toks, via_indirect or sub_indirect, sub_cwd))
        clause_cwd = _update_cwd_from_tokens(inner_tokens, clause_cwd, home=h)
    return results


def _extract_exec_clauses(
    tokens: list[str],
    start_idx: int,
    exec_flags: frozenset[str],
    terminators: frozenset[str],
    *,
    depth: int,
    env_vars_seen: list[str],
    cwd: str | None = None,
    home: str | None = None,
) -> list[tuple[list[str], bool, str | None]]:
    """Extract `-exec`/`-x` command clauses from `find` or `fd`."""
    results: list[tuple[list[str], bool, str | None]] = []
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
                for sub_toks, _, sub_cwd in _unwrap_tokens_impl(
                    exec_toks, depth=depth + 1, env_vars_seen=env_vars_seen, cwd=cwd, home=home
                ):
                    results.append((sub_toks, True, sub_cwd))
        i += 1
    return results


_SHELL_OPT_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
)
_SU_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-s", "--shell", "-g", "--group", "-G", "--supp-group", "-w", "--whitelist-environment"}
)


def _extract_shell_c_payload(
    tokens: list[str], start_idx: int, *, allow_leading_user: bool = False
) -> str | None:
    """Extract the command string for `-c` / `--command` on sh/bash/zsh/dash/ksh/fish/su.

    In POSIX shells `-c` is a boolean flag and the command string is the first positional
    operand after all options (including `--` or subsequent flags like `-e`).
    For `su`, a positional username may precede `-c` (e.g. `su root -c "..."`).
    """
    i = start_idx
    n = len(tokens)
    saw_c = False
    skipped_user = False
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok == "-":
            # `su -` login flag; skip
            i += 1
            continue
        if not tok.startswith("-") and not tok.startswith("+"):
            if allow_leading_user and not saw_c and not skipped_user:
                skipped_user = True
                i += 1
                continue
            break
        if tok.startswith("--command="):
            return tok.split("=", 1)[1]
        if tok in ("-c", "--command"):
            saw_c = True
            i += 1
            continue
        if "=" in tok:
            i += 1
            continue
        if tok in _SHELL_OPT_VALUE_FLAGS or tok in _SU_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            saw_c = True
            i += 1
            continue
        i += 1
    if saw_c and i < n:
        return tokens[i]
    return None


def _extract_herestring_payloads(command: str) -> list[str]:
    """Extract unquoted `<<< <word>` here-string payloads from a shell command."""
    payloads: list[str] = []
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
        if command.startswith("<<<", i):
            i += 3
            while i < n and command[i].isspace():
                i += 1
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
                payloads.append("".join(buf))
            continue
        i += 1
    return payloads


def _extract_short_bundle_value(
    tok: str,
    tokens: list[str],
    idx: int,
    target_char: str,
    other_val_chars: str,
) -> tuple[str | None, int]:
    """Extract value for `target_char` from a short flag bundle (e.g. `-iS`, `-nc`, `-iC`).

    Returns `(value_or_None, next_idx)`.
    """
    if tok.startswith("--") or not tok.startswith("-") or len(tok) < 2:
        return None, idx
    body = tok[1:]
    for pos, ch in enumerate(body):
        if ch == target_char:
            attached = body[pos + 1 :]
            if attached:
                return attached, idx + 1
            if idx + 1 < len(tokens):
                return tokens[idx + 1], idx + 2
            return "", idx + 1
        if ch in other_val_chars:
            return None, idx
    return None, idx


def _peel_env_wrapper(
    tokens: list[str],
    idx: int,
    *,
    depth: int,
    env_vars_seen: list[str],
    cwd: str | None = None,
    home: str | None = None,
    inner_clauses_seen: list[tuple[str, str | None]] | None = None,
) -> tuple[int, str | None, list[tuple[list[str], bool, str | None]] | None]:
    """Peel `env` flags/assignments; returns (next_idx, updated_cwd, split_string_results)."""
    val_flags = WRAPPERS["env"]
    h = home if home is not None else str(Path.home())
    cur_cwd = cwd
    n = len(tokens)
    idx += 1
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok == "-":
            # POSIX `env -` is synonymous with `env -i`
            idx += 1
            continue
        payload: str | None = None
        if tok == "--split-string":
            payload = tokens[idx + 1] if idx + 1 < n else ""
        elif tok.startswith("--split-string="):
            payload = tok.split("=", 1)[1]
        else:
            payload, _ = _extract_short_bundle_value(tok, tokens, idx, "S", "uCP")
        if payload is not None:
            if not payload:
                return n, cur_cwd, []
            return (
                n,
                cur_cwd,
                _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    cwd=cur_cwd,
                    home=h,
                    inner_clauses_seen=inner_clauses_seen,
                ),
            )
        # Track `-C` / `--chdir` directory changes
        if tok == "--chdir" and idx + 1 < n:
            cur_cwd = _resolve_dir(tokens[idx + 1], cur_cwd, home=h)
            idx += 2
            continue
        if tok.startswith("--chdir="):
            cur_cwd = _resolve_dir(tok.split("=", 1)[1], cur_cwd, home=h)
            idx += 1
            continue
        chdir_val, next_after_c = _extract_short_bundle_value(tok, tokens, idx, "C", "uPS")
        if chdir_val is not None:
            if chdir_val:
                cur_cwd = _resolve_dir(chdir_val, cur_cwd, home=h)
            idx = next_after_c
            continue
        if not tok.startswith("-"):
            break
        if "=" in tok:
            idx += 1
            continue
        if _takes_next_arg(tok, val_flags):
            idx += 2
            continue
        idx += 1

    while idx < n and _ENV_ASSIGN_RE.match(tokens[idx]):
        env_vars_seen.append(tokens[idx].split("=", 1)[0])
        idx += 1
    return idx, cur_cwd, None


def _peel_flock_wrapper(
    tokens: list[str],
    idx: int,
    *,
    depth: int,
    env_vars_seen: list[str],
    cwd: str | None = None,
    home: str | None = None,
    inner_clauses_seen: list[tuple[str, str | None]] | None = None,
) -> tuple[int, list[tuple[list[str], bool, str | None]] | None]:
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
        if tok == "--command":
            if idx + 1 < n:
                cmd_payload = tokens[idx + 1]
                idx += 2
                continue
            return n, []
        if tok.startswith("--command="):
            cmd_payload = tok.split("=", 1)[1]
            idx += 1
            continue
        c_val, next_after_c = _extract_short_bundle_value(tok, tokens, idx, "c", "wE")
        if c_val is not None:
            cmd_payload = c_val
            idx = next_after_c
            continue
        if not tok.startswith("-") or tok == "-":
            break
        if "=" in tok:
            idx += 1
            continue
        if _takes_next_arg(tok, val_flags):
            idx += 2
            continue
        idx += 1

    if cmd_payload is not None:
        return n, _parse_inner_clauses(
            cmd_payload,
            via_indirect=False,
            depth=depth,
            env_vars_seen=env_vars_seen,
            cwd=cwd,
            home=home,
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
            cwd=cwd,
            home=home,
            inner_clauses_seen=inner_clauses_seen,
        )
    return idx, None


def _peel_sudo_chdir(
    tokens: list[str], start_idx: int, end_idx: int, current_cwd: str | None, *, home: str
) -> str | None:
    """Extract `-D <dir>` / `--chdir=<dir>` from sudo flags in `tokens[start_idx:end_idx]`."""
    cur_cwd = current_cwd
    i = start_idx
    while i < end_idx:
        tok = tokens[i]
        if tok == "--chdir" and i + 1 < end_idx:
            cur_cwd = _resolve_dir(tokens[i + 1], cur_cwd, home=home)
            i += 2
            continue
        if tok.startswith("--chdir="):
            cur_cwd = _resolve_dir(tok.split("=", 1)[1], cur_cwd, home=home)
            i += 1
            continue
        d_val, next_i = _extract_short_bundle_value(tok, tokens, i, "D", "ugChpRrTtU")
        if d_val is not None:
            if d_val:
                cur_cwd = _resolve_dir(d_val, cur_cwd, home=home)
            i = next_i
            continue
        i += 1
    return cur_cwd


def _unwrap_tokens_impl(
    tokens: list[str],
    *,
    depth: int,
    env_vars_seen: list[str],
    cwd: str | None = None,
    home: str | None = None,
    inner_clauses_seen: list[tuple[str, str | None]] | None = None,
) -> list[tuple[list[str], bool, str | None]]:
    """Peel keywords, env assignments, wrappers, shells, eval, ssh, xargs, find, fd, parallel."""
    if depth >= _MAX_UNWRAP_DEPTH:
        return [(tokens, False, cwd)] if tokens else []

    h = home if home is not None else str(Path.home())
    cur_cwd = cwd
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
            return [(tokens[idx:], False, cur_cwd)]
        if base == "set":
            rest = [a for a in tokens[idx + 1 :] if not a.startswith("-")]
            if rest:
                env_vars_seen.append(rest[0])
            return [(tokens[idx:], False, cur_cwd)]
        if base == "launchctl" and idx + 2 < n and tokens[idx + 1] == "setenv":
            env_vars_seen.append(tokens[idx + 2])
            return [(tokens[idx:], False, cur_cwd)]

        if base == "env":
            idx, cur_cwd, split_res = _peel_env_wrapper(
                tokens,
                idx,
                depth=depth,
                env_vars_seen=env_vars_seen,
                cwd=cur_cwd,
                home=h,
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
                cwd=cur_cwd,
                home=h,
                inner_clauses_seen=inner_clauses_seen,
            )
            if flock_res is not None:
                return flock_res
            continue
        if base in WRAPPERS:
            val_flags = WRAPPERS[base]
            flag_start = idx + 1
            idx = _skip_flags(tokens, flag_start, val_flags)
            if base == "rtk" and idx < n and tokens[idx] == "proxy":
                idx += 1
            if base == "sudo":
                cur_cwd = _peel_sudo_chdir(tokens, flag_start, idx, cur_cwd, home=h)
            if base == "timeout" and idx < n and _DURATION_RE.match(tokens[idx]):
                idx += 1
            continue
        if base in _SHELL_BINS or base == "su":
            payload = _extract_shell_c_payload(tokens, idx + 1, allow_leading_user=(base == "su"))
            if payload is not None:
                return _parse_inner_clauses(
                    payload,
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    cwd=cur_cwd,
                    home=h,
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
                    cwd=cur_cwd,
                    home=h,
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
                        cwd=cur_cwd,
                        home=h,
                        inner_clauses_seen=inner_clauses_seen,
                    )
            return [(tokens[idx:], False, cur_cwd)]
        if base == "xargs":
            idx = _skip_flags(tokens, idx + 1, XARGS_VALUE_OPTIONS)
            if idx < n:
                return [
                    (sub_toks, True, sub_cwd)
                    for sub_toks, _, sub_cwd in _unwrap_tokens_impl(
                        tokens[idx:],
                        depth=depth + 1,
                        env_vars_seen=env_vars_seen,
                        cwd=cur_cwd,
                        home=h,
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
                    if len(cmd_part) == 1:
                        return _parse_inner_clauses(
                            cmd_part[0],
                            via_indirect=True,
                            depth=depth,
                            env_vars_seen=env_vars_seen,
                            cwd=cur_cwd,
                            home=h,
                            inner_clauses_seen=inner_clauses_seen,
                        )
                    return [
                        (sub_toks, True, sub_cwd)
                        for sub_toks, _, sub_cwd in _unwrap_tokens_impl(
                            cmd_part,
                            depth=depth + 1,
                            env_vars_seen=env_vars_seen,
                            cwd=cur_cwd,
                            home=h,
                        )
                    ]
                # `parallel ::: "cmd1" "cmd2"` executes each argument as a command
                results: list[tuple[list[str], bool, str | None]] = []
                for arg in tail[sep_pos + 1 :]:
                    if arg == ":::":
                        continue
                    results.extend(
                        _parse_inner_clauses(
                            arg,
                            via_indirect=True,
                            depth=depth,
                            env_vars_seen=env_vars_seen,
                            cwd=cur_cwd,
                            home=h,
                            inner_clauses_seen=inner_clauses_seen,
                        )
                    )
                return results
            if len(tail) == 1:
                return _parse_inner_clauses(
                    tail[0],
                    via_indirect=True,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    cwd=cur_cwd,
                    home=h,
                    inner_clauses_seen=inner_clauses_seen,
                )
            return [
                (sub_toks, True, sub_cwd)
                for sub_toks, _, sub_cwd in _unwrap_tokens_impl(
                    tail,
                    depth=depth + 1,
                    env_vars_seen=env_vars_seen,
                    cwd=cur_cwd,
                    home=h,
                )
            ]
        if base == "watch":
            idx = _skip_flags(tokens, idx + 1, WATCH_VALUE_OPTIONS)
            if idx >= n:
                return []
            tail = tokens[idx:]
            if len(tail) == 1:
                return _parse_inner_clauses(
                    tail[0],
                    via_indirect=False,
                    depth=depth,
                    env_vars_seen=env_vars_seen,
                    cwd=cur_cwd,
                    home=h,
                    inner_clauses_seen=inner_clauses_seen,
                )
            return _unwrap_tokens_impl(
                tail, depth=depth + 1, env_vars_seen=env_vars_seen, cwd=cur_cwd, home=h
            )
        if base == "find":
            found = _extract_exec_clauses(
                tokens,
                idx + 1,
                frozenset({"-exec", "-execdir", "-ok", "-okdir"}),
                frozenset({";", "+"}),
                depth=depth,
                env_vars_seen=env_vars_seen,
                cwd=cur_cwd,
                home=h,
            )
            if "-delete" in tokens[idx + 1 :]:
                found.append((tokens[idx:], False, cur_cwd))
            return found
        if base == "fd":
            return _extract_exec_clauses(
                tokens,
                idx + 1,
                frozenset({"-x", "--exec", "-X", "--exec-batch"}),
                frozenset({";"}),
                depth=depth,
                env_vars_seen=env_vars_seen,
                cwd=cur_cwd,
                home=h,
            )
        break

    return [(tokens[idx:], False, cur_cwd)] if idx < n else []


def find_docker_label_spoof(
    args: Sequence[str], *, session_label_key: str = "dev-guard.session"
) -> str | None:
    """Return `'label-file'` or `'session-label'` if `args` attempts to spoof session labels."""
    prefix = f"{session_label_key}="
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok == "--label-file" or tok.startswith("--label-file="):
            return "label-file"
        val: str | None = None
        if tok == "--label":
            if i + 1 < len(args):
                val = args[i + 1]
            i += 2
        elif tok.startswith("--label="):
            val = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) >= 2 and "l" in tok[1:]:
            l_pos = tok.index("l", 1)
            rest = tok[l_pos + 1 :]
            if rest:
                val = rest[1:] if rest.startswith("=") else rest
                i += 1
            else:
                if i + 1 < len(args):
                    val = args[i + 1]
                # Only consume the next token for bare `-l`; attached values like
                # `-ea=l` or `-tmyimgl` end in `l` too, so advancing by 1 ensures a
                # following `--label` or `--label-file` is never swallowed.
                i += 2 if tok == "-l" else 1
        else:
            i += 1
            continue
        if val is not None and (val == session_label_key or val.startswith(prefix)):
            return "session-label"
    return None


def _check_docker_label_spoof(label: str, args: list[str]) -> tuple[str, str, str] | None:
    """Block caller-supplied `dev-guard.session` labels or `--label-file` on creates."""
    kind = find_docker_label_spoof(args)
    if kind == "label-file":
        return (
            "block",
            "docker-session-label-spoof",
            f"`{label} --label-file` is not allowed because it can spoof "
            "`dev-guard.session` labels.",
        )
    if kind == "session-label":
        return (
            "block",
            "docker-session-label-spoof",
            f"Caller-supplied `dev-guard.session` label on `{label}` is not allowed; "
            "`dev-guard` injects session attribution automatically.",
        )
    return None


def _check_docker_object_delete(
    label: str, args: list[str], *, via_indirect: bool
) -> tuple[str, str, str]:
    """Block all docker rm/rmi/container rm/image rm commands (nonliteral or unverified)."""
    nonliteral = _check_docker_nonliteral_rm(label, args, via_indirect=via_indirect)
    if nonliteral is not None:
        return nonliteral
    return (
        "block",
        "docker-object-destructive",
        f"`{label}` requires verified session ownership. Only single-command targeted "
        "deletes of objects created by this session (`dev-guard.session` label) are allowed "
        "directly; use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
    )


_DOCKER_DAEMON_ENV_VARS: frozenset[str] = frozenset(
    {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
)
_DOCKER_DAEMON_GLOBAL_FLAGS: frozenset[str] = frozenset(
    {"-H", "--host", "-c", "--context", "--config"}
)


def _scan_docker_global_flags_dg(rest: list[str]) -> tuple[int, str | None]:
    """Advance past Docker global flags, also detecting daemon/context overrides."""
    idx = 0
    n = len(rest)
    daemon_flag: str | None = None
    while idx < n and rest[idx].startswith("-") and rest[idx] != "-":
        tok = rest[idx]
        if tok == "--":
            return (idx + 1, daemon_flag)
        flag = tok.split("=", 1)[0]
        if flag in _DOCKER_DAEMON_GLOBAL_FLAGS:
            daemon_flag = flag
        elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
            for ch in tok[1:].split("=", 1)[0]:
                if ch in ("H", "c"):
                    daemon_flag = f"-{ch}"
                    break
        if "=" in tok:
            idx += 1
            continue
        if tok in _DOCKER_GLOBAL_VALUE_FLAGS and idx + 1 < n:
            idx += 2
            continue
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and len(tok) > 2
            and tok[-1] in ("H", "c", "l")
            and idx + 1 < n
        ):
            idx += 2
            continue
        idx += 1
    return (idx, daemon_flag)


def _check_docker_create_guards(
    label: str, args: list[str], *, daemon_override: str | None = None
) -> tuple[str, str, str] | None:
    if daemon_override is not None:
        return (
            "block",
            "docker-daemon-override",
            f"Docker daemon/context override `{daemon_override}` on `{label}` is not allowed "
            "under session attribution.",
        )
    return _check_docker_label_spoof(label, args)


def _check_docker_resource(
    sub: str,
    rest: list[str],
    *,
    via_indirect: bool,
    daemon_override: str | None = None,
) -> tuple[str, str, str] | None:
    """Check `docker <volume|image|container|builder|buildx|network> <action>` subcommands."""
    val_flags = frozenset({"--builder"}) if sub in ("builder", "buildx") else frozenset()
    action_idx = _skip_flags(rest, 0, val_flags)
    action = rest[action_idx] if action_idx < len(rest) else ""
    tail = rest[action_idx + 1 :]

    if sub == "volume":
        if action == "create":
            return _check_docker_create_guards(
                "docker volume create", tail, daemon_override=daemon_override
            )
        if action in ("rm", "remove", "prune"):
            return (
                "block",
                "docker-volume-destructive",
                f"`docker volume {action}` permanently deletes volume data. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )
        return None

    if (sub == "image" and action in ("rm", "remove", "rmi")) or (
        sub == "container" and action in ("rm", "remove")
    ):
        return _check_docker_object_delete(
            f"docker {sub} {action}", tail, via_indirect=via_indirect
        )

    if sub == "image":
        if action == "build":
            return _check_docker_create_guards(
                "docker image build", tail, daemon_override=daemon_override
            )
        if action == "prune" and _has_flag(tail, short_chars="a", long_flags=frozenset({"--all"})):
            return (
                "block",
                "docker-bulk-prune",
                "`docker image prune -a/--all` removes all unused images across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )
        return None

    if sub == "container":
        if action in ("run", "create"):
            return _check_docker_create_guards(
                f"docker container {action}", tail, daemon_override=daemon_override
            )
        if action == "prune":
            return (
                "block",
                "docker-bulk-prune",
                "`docker container prune` removes all stopped containers across projects. "
                "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
            )
        return None

    if sub in ("buildx", "builder") and action in ("build", "b"):
        return _check_docker_create_guards(
            f"docker {sub} {action}", tail, daemon_override=daemon_override
        )

    if (
        sub in ("builder", "buildx")
        and action == "prune"
        and _has_flag(tail, short_chars="a", long_flags=frozenset({"--all"}))
    ):
        return (
            "block",
            "docker-bulk-prune",
            f"`docker {sub} prune -a/--all` wipes all build cache across projects. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    if sub == "network" and action == "prune":
        return (
            "block",
            "docker-bulk-prune",
            "`docker network prune` removes all unused Docker networks across projects. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )
    return None


def _check_docker(
    args: list[str],
    *,
    via_indirect: bool,
    daemon_override: str | None = None,
) -> tuple[str, str, str] | None:
    """Check docker subcommands after stripping docker global flags."""
    if not args:
        return None
    sub = args[0]
    rest = args[1:]

    if sub in ("run", "create", "build"):
        return _check_docker_create_guards(f"docker {sub}", rest, daemon_override=daemon_override)

    if sub == "system" and rest and rest[0] == "prune":
        return (
            "block",
            "docker-system-prune",
            "`docker system prune` is a bulk wipe that can destroy other sessions' or local "
            "stack containers, images, and volumes. Use `safe-clean run --kind docker --dry-run` "
            "for policy-checked cleanup.",
        )

    if rest and sub in ("volume", "image", "container", "builder", "buildx", "network"):
        return _check_docker_resource(
            sub, rest, via_indirect=via_indirect, daemon_override=daemon_override
        )

    if sub == "compose":
        return _check_docker_compose(rest)

    if sub in ("rm", "rmi"):
        return _check_docker_object_delete(f"docker {sub}", rest, via_indirect=via_indirect)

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
            if ch in "oHAuebcDEKUmrwxzCyY":
                if pos == len(body) - 1:
                    step = 2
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
        p_idx = idx + 1
        n = len(tokens)
        while p_idx < n and tokens[p_idx].startswith("-") and tokens[p_idx] != "-":
            ptok = tokens[p_idx]
            if ptok == "--":
                p_idx += 1
                break
            if (
                ptok.startswith("-")
                and not ptok.startswith("--")
                and len(ptok) >= 2
                and "m" in ptok[1:]
            ):
                m_pos = ptok.index("m", 1)
                rest = ptok[m_pos + 1 :]
                if rest:
                    mod = rest.rsplit(".", 1)[-1]
                    tail_idx = p_idx + 1
                elif p_idx + 1 < n:
                    mod = tokens[p_idx + 1].rsplit(".", 1)[-1]
                    tail_idx = p_idx + 2
                else:
                    return None
                if mod == "safe_clean":
                    return ("safe-clean", tokens[tail_idx:])
                if mod == "safe_scratch":
                    return ("safe-scratch", tokens[tail_idx:])
                return None
            if ptok in ("-c", "-W", "-X"):
                p_idx += 2
                continue
            p_idx += 1
        if p_idx < n:
            target = _basename(tokens[p_idx])
            idx = p_idx
    base_target = target.split("@", 1)[0]
    if base_target in ("safe-clean", "safe_clean.py"):
        return ("safe-clean", tokens[idx + 1 :])
    if base_target in ("safe-scratch", "safe_scratch.py"):
        return ("safe-scratch", tokens[idx + 1 :])
    return None


def _extract_safe_clean_or_scratch(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Detect `safe-clean`, `safe-scratch`, direct `python*`, `uvx`, or `uv [...] run ...`."""
    if not tokens:
        return None
    direct = _match_safe_clean_target(tokens, 0)
    if direct is not None:
        return direct
    head = _basename(tokens[0])
    if head == "uvx":
        run_idx = _skip_flags(tokens, 1, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
        return _match_safe_clean_target(tokens, run_idx)
    if head == "uv":
        uv_idx = _skip_flags(tokens, 1, _UV_GLOBAL_VALUE_FLAGS)
        if uv_idx < len(tokens) and tokens[uv_idx] == "run":
            run_idx = _skip_flags(tokens, uv_idx + 1, _UV_RUN_VALUE_FLAGS)
            return _match_safe_clean_target(tokens, run_idx)
        if uv_idx + 1 < len(tokens) and tokens[uv_idx] == "tool" and tokens[uv_idx + 1] == "run":
            run_idx = _skip_flags(tokens, uv_idx + 2, _UV_RUN_VALUE_FLAGS | frozenset({"--from"}))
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
    elif kind == "safe-scratch":
        if sub == "gc" and has_apply:
            return (
                "block",
                "safe-clean-agent-apply",
                "`safe-scratch gc --apply` requires interactive human approval in a terminal "
                "and cannot be run by an agent. Use `safe-scratch gc --dry-run` to inspect.",
            )
        for tok in args:
            flag = tok.split("=", 1)[0]
            if flag in ("--cap-token", "--session-id", "--thread-id", "--human"):
                return (
                    "block",
                    "safe-scratch-spoof",
                    f"Caller-supplied `{flag}` on `safe-scratch` is not allowed; "
                    "`dev-guard` injects session ownership and capability tokens automatically.",
                )
    return None


def _evaluate_command_tokens(
    tokens: list[str],
    *,
    via_indirect: bool,
    docker_daemon_env: str | None = None,
) -> tuple[str, str, str] | None:
    if not tokens:
        return None
    base = _basename(tokens[0])
    rest = tokens[1:]

    if base == "docker":
        idx, daemon_flag = _scan_docker_global_flags_dg(rest)
        return _check_docker(
            rest[idx:],
            via_indirect=via_indirect,
            daemon_override=daemon_flag or docker_daemon_env,
        )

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

    if base == "find" and "-delete" in rest:
        # Skip leading BSD/POSIX find options (-H/-L/-P/-E/-s/-X/-x/-d/-f <path>) before roots
        roots_found = False
        f_idx = 0
        while f_idx < len(rest):
            ftok = rest[f_idx]
            if ftok == "-f" and f_idx + 1 < len(rest):
                roots_found = True
                if _is_protected_state_path(rest[f_idx + 1], cwd=cwd, home=home, roots=roots):
                    return True
                f_idx += 2
                continue
            if ftok in ("-H", "-L", "-P", "-E", "-s", "-X", "-x", "-d"):
                f_idx += 1
                continue
            break
        for tok in rest[f_idx:]:
            if tok.startswith("-") or tok in ("!", "(", ")"):
                break
            roots_found = True
            if _is_protected_state_path(tok, cwd=cwd, home=home, roots=roots):
                return True
        return bool(
            not roots_found
            and cwd
            and _is_protected_state_path(cwd, cwd=None, home=home, roots=roots)
        )

    if base == "tar":
        is_extract = _has_flag(
            rest,
            short_chars="x",
            long_flags=frozenset({"--extract", "--get"}),
            short_value_chars="fCT",
        ) or (bool(rest) and not rest[0].startswith("-") and "x" in rest[0])
        if not is_extract:
            return False
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok in ("-C", "--directory") and i + 1 < len(rest):
                if _is_protected_state_path(rest[i + 1], cwd=cwd, home=home, roots=roots):
                    return True
                i += 2
                continue
            if tok.startswith("--directory=") and _is_protected_state_path(
                tok.split("=", 1)[1], cwd=cwd, home=home, roots=roots
            ):
                return True
            i += 1
        return False

    if base == "curl":
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok in ("-o", "--output") and i + 1 < len(rest):
                if _is_protected_state_path(rest[i + 1], cwd=cwd, home=home, roots=roots):
                    return True
                i += 2
                continue
            if tok.startswith("--output=") and _is_protected_state_path(
                tok.split("=", 1)[1], cwd=cwd, home=home, roots=roots
            ):
                return True
            if (
                tok.startswith("-o")
                and len(tok) > 2
                and _is_protected_state_path(tok[2:], cwd=cwd, home=home, roots=roots)
            ):
                return True
            i += 1
        return False

    if base == "sqlite3":
        # Allow explicit read-only queries (`sqlite3 -readonly ...`)
        for tok in rest:
            if tok == "--":
                break
            if tok in ("-readonly", "--readonly"):
                return False

    if base in ("cp", "ln", "rsync"):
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
            if not after_dd and tok == "--target-directory" and i + 1 < len(rest):
                target_dir = rest[i + 1]
                i += 2
                continue
            if not after_dd:
                t_val, next_i = _extract_short_bundle_value(tok, rest, i, "t", "S")
                if t_val is not None:
                    target_dir = t_val
                    i = next_i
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
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                i += 1
                continue
            if base == "dd" and tok.startswith("of="):
                if _is_protected_state_path(tok[3:], cwd=cwd, home=home, roots=roots):
                    return True
                i += 1
                continue
            if tok.startswith("--target-directory="):
                if _is_protected_state_path(tok.split("=", 1)[1], cwd=cwd, home=home, roots=roots):
                    return True
                i += 1
                continue
            if base in ("mv", "install"):
                t_val, next_i = _extract_short_bundle_value(tok, rest, i, "t", "Smo")
                if t_val is not None:
                    if _is_protected_state_path(t_val, cwd=cwd, home=home, roots=roots):
                        return True
                    i = next_i
                    continue
            if tok.startswith("-"):
                i += 1
                continue
            if _is_protected_state_path(tok, cwd=cwd, home=home, roots=roots):
                return True
            i += 1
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


def _has_protected_redirect(
    text: str,
    *,
    cwd: str | None,
    home: str,
    roots: tuple[tuple[str, str], ...],
) -> bool:
    return any(
        _is_protected_state_path(target, cwd=cwd, home=home, roots=roots)
        for target in _extract_redirect_targets(text)
    )


def check_destructive_command(subcmd: str) -> tuple[str, str, str] | None:
    """Evaluate a single shell subcommand for deterministic destructive-command rules.

    Returns (action, rule_name, message) where action is 'block' or 'ask',
    or None if no rule matches. Fails closed if a command mentioning a guarded
    CLI cannot be parsed.
    """
    if not subcmd or not subcmd.strip():
        return None

    try:
        tokens = _shlex_split_posix(subcmd)
    except ValueError:
        if _GUARDED_CLI_HINT_RE.search(subcmd):
            return ("block", "destructive-command-unparseable", _UNPARSEABLE_MSG)
        return None

    if not tokens:
        return None

    env_vars_seen: list[str] = []
    try:
        unwrapped = _unwrap_tokens_impl(tokens, depth=0, env_vars_seen=env_vars_seen)
        if "<<<" in subcmd and any(
            cmd_toks and _basename(cmd_toks[0]) in _SHELL_BINS for cmd_toks, _, _ in unwrapped
        ):
            for payload in _extract_herestring_payloads(subcmd):
                unwrapped.extend(
                    _parse_inner_clauses(
                        payload, via_indirect=False, depth=1, env_vars_seen=env_vars_seen
                    )
                )
    except _UnparseableInnerError as exc:
        return ("block", exc.rule_name, exc.message)

    if any(v in _PROTECTED_ENV_VARS for v in env_vars_seen):
        return ("block", "safe-clean-env-override", _ENV_OVERRIDE_MSG)

    docker_daemon_env = next((v for v in env_vars_seen if v in _DOCKER_DAEMON_ENV_VARS), None)
    for cmd_tokens, via_indirect, _ in unwrapped:
        verdict = _evaluate_command_tokens(
            cmd_tokens, via_indirect=via_indirect, docker_daemon_env=docker_daemon_env
        )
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
        if _has_protected_redirect(command, cwd=cwd, home=home, roots=roots):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

        try:
            tokens = _shlex_split_posix(command)
        except ValueError:
            if _STATE_PATH_HINT_RE.search(command):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
            return None

        inner_clauses_seen: list[tuple[str, str | None]] = []
        try:
            unwrapped = _unwrap_tokens_impl(
                tokens,
                depth=0,
                env_vars_seen=[],
                cwd=cwd,
                home=home,
                inner_clauses_seen=inner_clauses_seen,
            )
            if "<<<" in command and any(
                cmd_toks and _basename(cmd_toks[0]) in _SHELL_BINS for cmd_toks, _, _ in unwrapped
            ):
                for payload in _extract_herestring_payloads(command):
                    unwrapped.extend(
                        _parse_inner_clauses(
                            payload,
                            via_indirect=False,
                            depth=1,
                            env_vars_seen=[],
                            cwd=cwd,
                            home=home,
                            inner_clauses_seen=inner_clauses_seen,
                        )
                    )
        except _UnparseableInnerError as exc:
            if exc.rule_name == "safe-clean-state-tamper":
                return ("block", exc.rule_name, exc.message)
            return None

        if any(
            _has_protected_redirect(c, cwd=c_cwd, home=home, roots=roots)
            for c, c_cwd in inner_clauses_seen
        ):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

        for cmd_tokens, _, cmd_cwd in unwrapped:
            if _check_bash_mutation_tokens(cmd_tokens, cwd=cmd_cwd, home=home, roots=roots):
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
    check_state = tool_name in ("Bash", "Monitor")

    if check_state and _has_protected_redirect(subcmd, cwd=cwd, home=home, roots=roots):
        return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    try:
        tokens = _shlex_split_posix(subcmd)
    except ValueError:
        if _STATE_PATH_HINT_RE.search(subcmd):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        if _GUARDED_CLI_HINT_RE.search(subcmd):
            return ("block", "destructive-command-unparseable", _UNPARSEABLE_MSG)
        return None

    if not tokens:
        return None

    env_vars_seen: list[str] = []
    inner_clauses_seen: list[tuple[str, str | None]] = []
    try:
        unwrapped = _unwrap_tokens_impl(
            tokens,
            depth=0,
            env_vars_seen=env_vars_seen,
            cwd=cwd,
            home=home,
            inner_clauses_seen=inner_clauses_seen,
        )
        if "<<<" in subcmd and any(
            cmd_toks and _basename(cmd_toks[0]) in _SHELL_BINS for cmd_toks, _, _ in unwrapped
        ):
            for payload in _extract_herestring_payloads(subcmd):
                unwrapped.extend(
                    _parse_inner_clauses(
                        payload,
                        via_indirect=False,
                        depth=1,
                        env_vars_seen=env_vars_seen,
                        cwd=cwd,
                        home=home,
                        inner_clauses_seen=inner_clauses_seen,
                    )
                )
    except _UnparseableInnerError as exc:
        return ("block", exc.rule_name, exc.message)

    if check_state and any(
        _has_protected_redirect(c, cwd=c_cwd, home=home, roots=roots)
        for c, c_cwd in inner_clauses_seen
    ):
        return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    if any(v in _PROTECTED_ENV_VARS for v in env_vars_seen):
        return ("block", "safe-clean-env-override", _ENV_OVERRIDE_MSG)

    docker_daemon_env = next((v for v in env_vars_seen if v in _DOCKER_DAEMON_ENV_VARS), None)
    deferred_ask: tuple[str, str, str] | None = None
    for cmd_tokens, via_indirect, cmd_cwd in unwrapped:
        if check_state and _check_bash_mutation_tokens(
            cmd_tokens, cwd=cmd_cwd, home=home, roots=roots
        ):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        verdict = _evaluate_command_tokens(
            cmd_tokens, via_indirect=via_indirect, docker_daemon_env=docker_daemon_env
        )
        if verdict is not None:
            if verdict[0] == "block":
                return verdict
            if not block_only and deferred_ask is None:
                deferred_ask = verdict

    return deferred_ask


def _expand_printf_payloads(fmt: str, fmt_args: list[str]) -> list[str]:
    """Assemble shell-printf `%s`/`%b` format output plus individual args for inspection."""
    payloads: list[str] = [fmt, *fmt_args]
    if fmt_args:
        arg_iter = iter(fmt_args)
        rendered = re.sub(
            r"%(?:[-+#0 ]*\d*(?:\.\d+)?)[sb]",
            lambda _m: next(arg_iter, ""),
            fmt.replace("\\n", "\n"),
        )
        remaining = list(arg_iter)
        if remaining:
            rendered = f"{rendered} {' '.join(remaining)}"
        payloads.insert(0, rendered)
        payloads.append(" ".join(fmt_args))
    return payloads


def check_piped_shell_input(
    producer_seg: str,
    consumer_seg: str,
    *,
    tool_name: str = "Bash",
    cwd: str | None = None,
    block_only: bool = False,
) -> tuple[str, str, str] | None:
    """Inspect `echo`/`printf` string payloads piped directly into a shell (`| sh`/`| bash`)."""
    try:
        consumer_toks = _shlex_split_posix(consumer_seg)
    except ValueError:
        return None
    if not consumer_toks:
        return None
    unwrapped_consumer = _unwrap_tokens_impl(consumer_toks, depth=0, env_vars_seen=[])
    if not any(toks and _basename(toks[0]) in _SHELL_BINS for toks, _, _ in unwrapped_consumer):
        return None

    try:
        prod_toks = _shlex_split_posix(producer_seg)
    except ValueError:
        if _STATE_PATH_HINT_RE.search(producer_seg):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        if _GUARDED_CLI_HINT_RE.search(producer_seg):
            return ("block", "destructive-command-unparseable", _UNPARSEABLE_MSG)
        return None
    if not prod_toks:
        return None
    prod_base = _basename(prod_toks[0])
    if prod_base not in ("echo", "printf"):
        return None

    args = prod_toks[1:]
    if prod_base == "echo":
        args = [a for a in args if not re.fullmatch(r"-[neE]+", a)]
        payloads = [" ".join(args)] if args else []
    else:
        idx = 0
        while idx < len(args) and args[idx].startswith("-") and args[idx] != "--":
            idx += 2 if args[idx] == "-v" else 1
        if idx < len(args) and args[idx] == "--":
            idx += 1
        rem = args[idx:]
        payloads = _expand_printf_payloads(rem[0], rem[1:]) if rem else []

    for payload in payloads:
        for clause in _split_shell_clauses(payload):
            verdict = check_bash_segment(
                clause, tool_name=tool_name, cwd=cwd, block_only=block_only
            )
            if verdict is not None:
                return verdict
    return None
