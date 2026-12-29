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

import os
import re
import shlex
from pathlib import Path

from shell_wrappers import (
    _ALSO_WITH_G,
    _KEYWORDS,
    _PARALLEL_VALUE_OPTIONS,
    _WATCH_VALUE_OPTIONS,
    _WRAPPERS,
    _XARGS_VALUE_OPTIONS,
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
_NONLITERAL_RE = re.compile(r"\$\(|`|\$|\*|\?|\[[^\]]*\]")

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

_CURL_MUTATING_FLAGS: frozenset[str] = frozenset(
    {
        "-d",
        "--data",
        "--data-ascii",
        "--data-binary",
        "--data-raw",
        "--data-urlencode",
        "--json",
        "-F",
        "--form",
        "--form-string",
        "-T",
        "--upload-file",
    }
)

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

_REDIRECT_TARGET_RE = re.compile(
    r"(?:^|[\s;])(?:[0-9]+|&)?>>?\|?\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s;&|<>]+))"
)


def _basename(token: str) -> str:
    return os.path.basename(token)


def _strip_g_prefix(name: str) -> str:
    if name.startswith("g") and name[1:] in _ALSO_WITH_G:
        return name[1:]
    return name


def _protected_roots() -> tuple[tuple[str, str], ...]:
    """Return (expanded, realpath) pairs for ~/.config/safe-clean and ~/.local/share/safe-clean."""
    home = str(Path.home())
    roots = []
    for rel in (".config/safe-clean", ".local/share/safe-clean"):
        expanded = os.path.normpath(os.path.join(home, rel))
        real = os.path.realpath(expanded)
        roots.append((expanded, real))
    return tuple(roots)


def _expand_candidate_path(raw: str) -> str:
    home = str(Path.home())
    expanded = raw.replace("${HOME}", home).replace("$HOME", home)
    return os.path.expanduser(expanded)


def _is_protected_state_path(raw_path: str) -> bool:
    if not raw_path or raw_path.startswith("-"):
        return False
    cleaned = raw_path
    if cleaned.startswith("file:"):
        cleaned = cleaned[5:].split("?", 1)[0]
    if not cleaned:
        return False
    expanded = os.path.normpath(_expand_candidate_path(cleaned))
    real = os.path.realpath(expanded)
    for root_exp, root_real in _protected_roots():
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
    args: list[str], *, short_chars: str = "", long_flags: frozenset[str] = frozenset()
) -> bool:
    """Return True if any flag in args matches a short char or long flag (stopping at --)."""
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
            # Combined short flags like -af, -fv, -vf
            flags_body = tok[1:]
            if any(ch in flags_body for ch in short_chars):
                return True
    return False


def _unwrap_tokens(tokens: list[str]) -> list[tuple[list[str], bool]]:
    """Peel shell keywords, env assignments, wrappers, xargs, and find -exec.

    Returns a list of (command_tokens, via_indirect_args) tuples to evaluate.
    `via_indirect_args` is True when invoked through xargs/find -exec/parallel
    where target arguments are supplied dynamically rather than literally.
    """
    results: list[tuple[list[str], bool]] = []
    idx = 0
    n = len(tokens)
    for _ in range(25):
        if idx >= n:
            return results
        tok = tokens[idx]
        if tok in _KEYWORDS:
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = _strip_g_prefix(_basename(tok))
        if base in _WRAPPERS:
            val_flags = _WRAPPERS[base]
            if base == "env":
                val_flags = val_flags | {"-S", "--split-string"}
            idx += 1
            idx = _skip_flags(tokens, idx, val_flags)
            if base == "env":
                while idx < n and _ENV_ASSIGN_RE.match(tokens[idx]):
                    idx += 1
            elif base == "timeout":
                if idx < n and _DURATION_RE.match(tokens[idx]):
                    idx += 1
            elif base == "flock" and idx < n and not tokens[idx].startswith("-"):
                # flock [options] <file|fd> <command...>
                idx += 1
            continue
        if base == "xargs":
            idx += 1
            idx = _skip_flags(tokens, idx, _XARGS_VALUE_OPTIONS)
            if idx < n:
                for sub_toks, _ in _unwrap_tokens(tokens[idx:]):
                    results.append((sub_toks, True))
            return results
        if base == "parallel":
            idx += 1
            idx = _skip_flags(tokens, idx, _PARALLEL_VALUE_OPTIONS)
            if idx < n:
                # Strip ::: marker if present
                cmd_part = tokens[idx:]
                if ":::" in cmd_part:
                    cmd_part = cmd_part[: cmd_part.index(":::")]
                for sub_toks, _ in _unwrap_tokens(cmd_part):
                    results.append((sub_toks, True))
            return results
        if base == "watch":
            idx += 1
            idx = _skip_flags(tokens, idx, _WATCH_VALUE_OPTIONS)
            if idx < n:
                results.extend(_unwrap_tokens(tokens[idx:]))
            return results
        if base == "find":
            i = idx + 1
            while i < n:
                if tokens[i] in ("-exec", "-execdir", "-ok", "-okdir"):
                    i += 1
                    exec_toks: list[str] = []
                    while i < n and tokens[i] not in (";", "+"):
                        exec_toks.append(tokens[i])
                        i += 1
                    if exec_toks:
                        for sub_toks, _ in _unwrap_tokens(exec_toks):
                            results.append((sub_toks, True))
                i += 1
            return results
        if base == "fd":
            i = idx + 1
            while i < n:
                if tokens[i] in ("-x", "--exec", "-X", "--exec-batch"):
                    i += 1
                    exec_toks = []
                    while i < n and tokens[i] != ";":
                        exec_toks.append(tokens[i])
                        i += 1
                    if exec_toks:
                        for sub_toks, _ in _unwrap_tokens(exec_toks):
                            results.append((sub_toks, True))
                i += 1
            return results
        break

    if idx < n:
        results.append((tokens[idx:], False))
    return results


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
        if _NONLITERAL_RE.search(tok) or tok == "{}":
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
    if base == "curl":
        i = 0
        n = len(args)
        while i < n:
            tok = args[i]
            if tok in _CURL_MUTATING_FLAGS or any(
                tok.startswith(f + "=") for f in _CURL_MUTATING_FLAGS if f.startswith("--")
            ):
                return (
                    "block",
                    "docker-socket-mutate",
                    "Mutating `curl` request against `docker.sock` bypasses Docker CLI guards. "
                    "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
                )
            if tok in ("-X", "--request"):
                method = args[i + 1] if i + 1 < n else ""
                if method.upper() not in ("GET", "HEAD"):
                    return (
                        "block",
                        "docker-socket-mutate",
                        f"Non-GET `curl -X {method or '?'}` against `docker.sock` bypasses "
                        "Docker CLI guards. Use the Docker CLI or "
                        "`safe-clean run --kind docker --dry-run` instead.",
                    )
                i += 2
                continue
            if tok.startswith("-X") and len(tok) > 2:
                method = tok[2:]
                if method.upper() not in ("GET", "HEAD"):
                    return (
                        "block",
                        "docker-socket-mutate",
                        f"Non-GET `curl {tok}` against `docker.sock` bypasses Docker CLI guards. "
                        "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
                    )
            elif tok.startswith("--request="):
                method = tok.split("=", 1)[1]
                if method.upper() not in ("GET", "HEAD"):
                    return (
                        "block",
                        "docker-socket-mutate",
                        f"Non-GET `curl {tok}` against `docker.sock` bypasses Docker CLI guards. "
                        "Use the Docker CLI or `safe-clean run --kind docker --dry-run` instead.",
                    )
            i += 1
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


def _extract_safe_clean_or_scratch(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Detect `safe-clean`, `safe-scratch`, or `uv run .../safe_clean.py|safe_scratch.py`."""
    if not tokens:
        return None
    base = _basename(tokens[0])
    if base in ("safe-clean", "safe_clean.py"):
        return ("safe-clean", tokens[1:])
    if base in ("safe-scratch", "safe_scratch.py"):
        return ("safe-scratch", tokens[1:])
    if base == "uv" and len(tokens) >= 3 and tokens[1] == "run":
        idx = _skip_flags(tokens, 2, _UV_RUN_VALUE_FLAGS)
        if idx < len(tokens):
            target = _basename(tokens[idx])
            if target in ("python", "python3") and idx + 1 < len(tokens):
                # Skip python flags like -I, -u
                p_idx = _skip_flags(tokens, idx + 1, frozenset({"-m", "-c", "-W", "-X"}))
                if p_idx < len(tokens):
                    target = _basename(tokens[p_idx])
                    idx = p_idx
            if target in ("safe-clean", "safe_clean.py"):
                return ("safe-clean", tokens[idx + 1 :])
            if target in ("safe-scratch", "safe_scratch.py"):
                return ("safe-scratch", tokens[idx + 1 :])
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

    if base == "colima":
        idx = _skip_flags(rest, 0, _COLIMA_GLOBAL_VALUE_FLAGS)
        if idx < len(rest) and rest[idx] == "delete":
            return (
                "block",
                "alt-runtime-destructive",
                "`colima delete` irreversibly destroys the Colima VM and all its containers "
                "and volumes, and must be run directly by the user.",
            )

    if base == "orbctl":
        idx = _skip_flags(rest, 0, frozenset())
        if idx < len(rest) and rest[idx] == "delete":
            return (
                "block",
                "alt-runtime-destructive",
                "`orbctl delete` irreversibly destroys OrbStack VM/machine state and must be "
                "run directly by the user.",
            )

    if base == "tart":
        idx = _skip_flags(rest, 0, frozenset())
        if idx < len(rest) and rest[idx] == "delete":
            return (
                "block",
                "alt-runtime-destructive",
                "`tart delete` irreversibly destroys the Tart VM image and must be run "
                "directly by the user.",
            )

    if base == "xcrun":
        idx = _skip_flags(rest, 0, _XCRUN_GLOBAL_VALUE_FLAGS)
        if idx < len(rest) and _basename(rest[idx]) == "simctl":
            sim_idx = _skip_flags(rest, idx + 1, _SIMCTL_GLOBAL_VALUE_FLAGS)
            if sim_idx < len(rest) and rest[sim_idx] in ("delete", "erase"):
                return (
                    "block",
                    "simctl-delete",
                    f"`xcrun simctl {rest[sim_idx]}` irreversibly wipes simulator devices/data "
                    "and must be run directly by the user.",
                )

    if base == "simctl":
        sim_idx = _skip_flags(rest, 0, _SIMCTL_GLOBAL_VALUE_FLAGS)
        if sim_idx < len(rest) and rest[sim_idx] in ("delete", "erase"):
            return (
                "block",
                "simctl-delete",
                f"`simctl {rest[sim_idx]}` irreversibly wipes simulator devices/data "
                "and must be run directly by the user.",
            )

    if base == "tmutil":
        return _check_tmutil(rest)

    sc = _extract_safe_clean_or_scratch(tokens)
    if sc is not None:
        return _check_safe_clean_cli(sc[0], sc[1])

    return None


def _has_protected_env_override(tokens: list[str]) -> bool:
    """Return True if tokens set SAFE_CLEAN_STATE_DIR or SAFE_CLEAN_CONFIG_DIR."""
    idx = 0
    n = len(tokens)
    for _ in range(25):
        if idx >= n:
            return False
        tok = tokens[idx]
        if tok in _KEYWORDS:
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            if tok.split("=", 1)[0] in _PROTECTED_ENV_VARS:
                return True
            idx += 1
            continue
        base = _strip_g_prefix(_basename(tok))
        if base in ("export", "declare", "typeset", "local", "readonly"):
            for arg in tokens[idx + 1 :]:
                if arg.startswith("-"):
                    continue
                if arg.split("=", 1)[0] in _PROTECTED_ENV_VARS and "=" in arg:
                    return True
            return False
        if base == "set":
            # fish: set -x SAFE_CLEAN_STATE_DIR /path
            rest = [a for a in tokens[idx + 1 :] if not a.startswith("-")]
            return bool(rest and rest[0] in _PROTECTED_ENV_VARS)
        if base == "launchctl" and idx + 2 < n and tokens[idx + 1] == "setenv":
            return tokens[idx + 2] in _PROTECTED_ENV_VARS
        if base in _WRAPPERS:
            val_flags = _WRAPPERS[base]
            if base == "env":
                val_flags = val_flags | {"-S", "--split-string"}
            idx += 1
            idx = _skip_flags(tokens, idx, val_flags)
            if base == "env":
                while idx < n and _ENV_ASSIGN_RE.match(tokens[idx]):
                    if tokens[idx].split("=", 1)[0] in _PROTECTED_ENV_VARS:
                        return True
                    idx += 1
            elif base == "timeout":
                if idx < n and _DURATION_RE.match(tokens[idx]):
                    idx += 1
            elif base == "flock" and idx < n and not tokens[idx].startswith("-"):
                idx += 1
            continue
        break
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

    if _has_protected_env_override(tokens):
        return ("block", "safe-clean-env-override", _ENV_OVERRIDE_MSG)

    for cmd_tokens, via_indirect in _unwrap_tokens(tokens):
        verdict = _evaluate_command_tokens(cmd_tokens, via_indirect=via_indirect)
        if verdict is not None:
            return verdict

    return None


_TAMPER_MSG = (
    "Agent writes to `~/.config/safe-clean/` and `~/.local/share/safe-clean/` are blocked "
    "to protect policy, scratch registry, and audit logs. Run `safe-clean init-policy` "
    "directly in an interactive terminal to change policy."
)


def _check_bash_mutation_tokens(tokens: list[str]) -> bool:
    if not tokens:
        return False
    base = _strip_g_prefix(_basename(tokens[0]))
    rest = tokens[1:]

    if base in _MUTATING_FS_CMDS:
        for tok in rest:
            if tok == "--":
                continue
            if base == "dd" and tok.startswith("of="):
                if _is_protected_state_path(tok[3:]):
                    return True
                continue
            if tok.startswith("--target-directory="):
                if _is_protected_state_path(tok.split("=", 1)[1]):
                    return True
                continue
            if tok.startswith("-"):
                continue
            if _is_protected_state_path(tok):
                return True
        return False

    if base in ("sed", "perl") and _has_flag(
        rest, short_chars="i", long_flags=frozenset({"--in-place"})
    ):
        for tok in rest:
            if not tok.startswith("-") and _is_protected_state_path(tok):
                return True

    return False


def check_protected_state_write(
    tool_name: str, file_path: str | None, command: str | None
) -> tuple[str, str, str] | None:
    """Block Write/Edit/NotebookEdit/Bash/Monitor mutations targeting safe-clean state/config."""
    if tool_name in ("Write", "Edit", "NotebookEdit"):
        if file_path and _is_protected_state_path(file_path):
            return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
        return None

    if tool_name in ("Bash", "Monitor") and command:
        # 1. Check shell output redirections (> / >> / >| / &>)
        for m in _REDIRECT_TARGET_RE.finditer(command):
            target = m.group(1) or m.group(2) or m.group(3) or ""
            if _is_protected_state_path(target):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

        # 2. Parse tokens and check mutating filesystem/database commands
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            if _STATE_PATH_HINT_RE.search(command):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)
            return None

        for cmd_tokens, _ in _unwrap_tokens(tokens):
            if _check_bash_mutation_tokens(cmd_tokens):
                return ("block", "safe-clean-state-tamper", _TAMPER_MSG)

    return None
