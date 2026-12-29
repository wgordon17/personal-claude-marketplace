"""Label-based Docker session attribution for direct creates and targeted deletes.

Creation-time: for clean single-command `docker run`, `docker create`, `docker build`,
`docker buildx build`, `docker volume create`, `docker container run|create`, and
`docker image build`, splices `--label dev-guard.session=<session_id>` immediately
after the subcommand token (preserving original quoting and `$VAR` expansions) and
records `(session_id, thread_id)` in `scratch.db` `sessions`.

Deletion-time: sole allowlist gate for verified session-owned single-command
`docker rm [-v]`, `docker container rm|remove`, `docker rmi`, `docker image rm|remove`,
and `docker volume rm|remove`. Fails closed on missing/invalid `policy.json`,
protected prefixes/labels, missing/mismatched `dev-guard.session` label, referenced
images/volumes, unowned/protected `Mounts` on `rm -v`, or inspect timeouts/errors.
Rewrites container deletion targets to their verified immutable `Id` in `updatedInput`
to close container-name swap TOCTOU.

Pure Python 3.13+ standard library — never imports `safe_clean_lib` across plugins
and never honors `SAFE_CLEAN_CONFIG_DIR` or `SAFE_CLEAN_STATE_DIR` env vars.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from destructive_guard import find_docker_label_spoof
from scratch_guard import (
    CLAUSE_SPLIT_RE,
    ENV_ASSIGN_RE,
    SESSION_ID_RE,
    AttributionResult,
    basename,
    block_result,
    find_shell_metacharacter,
    skip_flags,
    upsert_session_record,
    verify_private_fd,
)
from shell_wrappers import KEYWORDS, WRAPPERS

SESSION_LABEL_KEY = "dev-guard.session"
POLICY_FILENAME = "policy.json"
POLICY_SCHEMA_VERSION = 1
DOCKER_TIMEOUT_SEC = 5.0
DOCKER_TOTAL_TIMEOUT_SEC = 10.0

_NONLITERAL_CHARS = frozenset({"$", "`", "*", "?", "[", "]"})

_BLOCKED_DOCKER_ENV_PREFIXES: tuple[str, ...] = (
    "DOCKER_HOST=",
    "DOCKER_CONTEXT=",
    "DOCKER_CONFIG=",
)
_BLOCKED_DOCKER_GLOBAL_FLAGS: frozenset[str] = frozenset(
    {"-H", "--host", "-c", "--context", "--config"}
)
_SAFE_DOCKER_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-l", "--log-level", "--tlscacert", "--tlscert", "--tlskey"}
)
_ALL_DOCKER_GLOBAL_VALUE_FLAGS: frozenset[str] = (
    _BLOCKED_DOCKER_GLOBAL_FLAGS | _SAFE_DOCKER_GLOBAL_VALUE_FLAGS
)


class DockerPolicyError(RuntimeError):
    """Raised when policy.json is missing, malformed, insecure, or incomplete."""


@dataclass(frozen=True)
class DockerPolicy:
    protected_docker_prefixes: tuple[str, ...]
    protected_docker_labels: tuple[str, ...]


def default_config_dir() -> Path:
    """Return the fixed user-local config directory (never reads env vars)."""
    return Path.home() / ".config" / "safe-clean"


def _reject_non_finite_json(token: str) -> NoReturn:
    raise DockerPolicyError(f"Non-finite JSON constant {token!r} is not allowed in policy.json")


def load_docker_policy(config_dir: Path | None = None) -> DockerPolicy:
    """Load and validate ~/.config/safe-clean/policy.json fail-closed (dir_fd-pinned)."""
    resolved_dir = default_config_dir() if config_dir is None else Path(config_dir)
    policy_path = resolved_dir / POLICY_FILENAME

    try:
        dir_fd = os.open(os.fspath(resolved_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise DockerPolicyError(
            f"Policy directory missing, symlinked, or inaccessible ({resolved_dir}): {exc}. "
            "Run `safe-clean init-policy --human` in a terminal."
        ) from exc

    try:
        verify_private_fd(
            dir_fd, resolved_dir, is_dir=True, label="Policy directory", error_cls=DockerPolicyError
        )
        try:
            file_fd = os.open(POLICY_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            raise DockerPolicyError(
                f"Policy file missing, symlinked, or inaccessible ({policy_path}): {exc}. "
                "Run `safe-clean init-policy --human` in a terminal."
            ) from exc
        try:
            verify_private_fd(
                file_fd,
                policy_path,
                is_dir=False,
                label="Policy file",
                error_cls=DockerPolicyError,
            )
            with os.fdopen(file_fd, "r", encoding="utf-8") as fh:
                file_fd = -1
                raw_text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise DockerPolicyError(f"Failed to read policy file {policy_path}: {exc}") from exc
        finally:
            if file_fd >= 0:
                os.close(file_fd)
    finally:
        os.close(dir_fd)

    try:
        data = json.loads(raw_text, parse_constant=_reject_non_finite_json)
    except json.JSONDecodeError as exc:
        raise DockerPolicyError(f"Malformed JSON in {policy_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise DockerPolicyError(f"Policy file {policy_path} must contain a JSON object")

    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != POLICY_SCHEMA_VERSION:
        raise DockerPolicyError(
            f"Unsupported policy schema_version={schema_version!r}; "
            f"expected {POLICY_SCHEMA_VERSION}"
        )

    raw_prefixes = data.get("protected_docker_prefixes")
    if (
        not isinstance(raw_prefixes, list)
        or not raw_prefixes
        or not all(isinstance(p, str) and p.strip() for p in raw_prefixes)
    ):
        raise DockerPolicyError(
            f"{policy_path} must define a non-empty `protected_docker_prefixes` list before "
            "Docker deletion is allowed (`safe-clean init-policy --human` initializes it to `[]`; "
            f"edit {policy_path} to add your protected prefixes)"
        )

    raw_labels = data.get("protected_docker_labels", ["keep=true"])
    if not isinstance(raw_labels, list) or not all(
        isinstance(lbl, str) and lbl.strip() for lbl in raw_labels
    ):
        raise DockerPolicyError("policy.json `protected_docker_labels` must be a list of strings")

    return DockerPolicy(
        protected_docker_prefixes=tuple(raw_prefixes),
        protected_docker_labels=tuple(raw_labels),
    )


def _tokenize_with_spans(command: str) -> list[tuple[str, int, int]]:
    """Tokenize a shell command into `(value, start, end)` spans without altering source text."""
    tokens: list[tuple[str, int, int]] = []
    n = len(command)
    i = 0
    while i < n:
        while i < n and command[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        buf: list[str] = []
        while i < n and not command[i].isspace():
            ch = command[i]
            if ch == "'":
                i += 1
                while i < n and command[i] != "'":
                    buf.append(command[i])
                    i += 1
                if i >= n:
                    raise ValueError("Unclosed single quote")
                i += 1
            elif ch == '"':
                i += 1
                while i < n and command[i] != '"':
                    if command[i] == "\\" and i + 1 < n and command[i + 1] in ('"', "\\", "$", "`"):
                        buf.append(command[i + 1])
                        i += 2
                    else:
                        buf.append(command[i])
                        i += 1
                if i >= n:
                    raise ValueError("Unclosed double quote")
                i += 1
            elif ch == "\\":
                if i + 1 >= n:
                    raise ValueError("Trailing backslash")
                buf.append(command[i + 1])
                i += 2
            else:
                buf.append(ch)
                i += 1
        tokens.append(("".join(buf), start, i))
    return tokens


def _match_blocked_global_flag(tok: str) -> str | None:
    """Return the blocked global flag name if `tok` overrides Docker host/context/config."""
    flag = tok.split("=", 1)[0]
    if flag in _BLOCKED_DOCKER_GLOBAL_FLAGS:
        return flag
    if tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
        # Combined short global flags such as `-DH`, `-Dc`, or attached values `-H...`/`-c...`.
        short_body = tok[1:].split("=", 1)[0]
        for ch in short_body:
            if ch in ("H", "c"):
                return f"-{ch}"
    return None


def _scan_docker_global_flags(words: Sequence[str], start: int) -> tuple[int, str | None]:
    """Advance past docker global flags, returning `(subcmd_idx, blocked_flag_or_None)`."""
    idx = start
    n = len(words)
    blocked_flag: str | None = None
    while idx < n and words[idx].startswith("-") and words[idx] != "-":
        tok = words[idx]
        if tok == "--":
            return (idx + 1, blocked_flag)
        hit = _match_blocked_global_flag(tok)
        if hit is not None:
            blocked_flag = hit
        if "=" in tok:
            idx += 1
            continue
        if tok in _ALL_DOCKER_GLOBAL_VALUE_FLAGS and idx + 1 < n:
            idx += 2
            continue
        # Combined short flags ending in value-taking `-H`/`-c`/`-l` (e.g. `-Dc prod`, `-Dl debug`).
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
    return (idx, blocked_flag)


def _resolve_docker_subcommand(words: Sequence[str], sub_idx: int) -> tuple[str, str, int] | None:
    """Resolve an attributed Docker create or targeted delete subcommand.

    Returns `(kind, target_kind, action_token_idx)` or `None`.
    """
    if sub_idx >= len(words):
        return None
    sub = words[sub_idx]
    if sub in ("run", "create", "build"):
        return ("create", sub, sub_idx)
    if sub == "rm":
        return ("delete", "container", sub_idx)
    if sub == "rmi":
        return ("delete", "image", sub_idx)

    if sub in ("buildx", "builder"):
        act_idx = skip_flags(words, sub_idx + 1, frozenset({"--builder"}))
        if act_idx < len(words) and words[act_idx] in ("build", "b"):
            return ("create", f"{sub} {words[act_idx]}", act_idx)
        return None
    if sub == "volume":
        act_idx = skip_flags(words, sub_idx + 1, frozenset())
        if act_idx < len(words):
            if words[act_idx] == "create":
                return ("create", "volume create", act_idx)
            if words[act_idx] in ("rm", "remove"):
                return ("delete", "volume", act_idx)
        return None
    if sub == "container":
        act_idx = skip_flags(words, sub_idx + 1, frozenset())
        if act_idx < len(words):
            if words[act_idx] in ("run", "create"):
                return ("create", f"container {words[act_idx]}", act_idx)
            if words[act_idx] in ("rm", "remove"):
                return ("delete", "container", act_idx)
        return None
    if sub == "image":
        act_idx = skip_flags(words, sub_idx + 1, frozenset())
        if act_idx < len(words):
            if words[act_idx] == "build":
                return ("create", "image build", act_idx)
            if words[act_idx] in ("rm", "remove", "rmi"):
                return ("delete", "image", act_idx)
        return None
    return None


def _peel_to_docker(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """Peel leading keywords/env/wrappers and return `(prefix_tokens, docker_args)` if docker."""
    idx = 0
    n = len(tokens)
    prefix: list[str] = []
    while idx < n:
        tok = tokens[idx]
        if tok in KEYWORDS or ENV_ASSIGN_RE.fullmatch(tok):
            prefix.append(tok)
            idx += 1
            continue
        base = basename(tok)
        if base in WRAPPERS:
            prefix.append(tok)
            val_flags = WRAPPERS[base]
            next_idx = skip_flags(tokens, idx + 1, val_flags)
            prefix.extend(tokens[idx + 1 : next_idx])
            idx = next_idx
            continue
        break
    if idx < n and basename(tokens[idx]) == "docker":
        return (prefix, tokens[idx + 1 :])
    return None


def _check_docker_clause_spoof_or_daemon(
    prefix_tokens: list[str], docker_args: list[str]
) -> AttributionResult | None:
    """Block DOCKER_HOST/CONTEXT/CONFIG overrides, -H/-c/--host/--context/--config, and spoofing.

    Applies to attributed create and delete subcommands so bulk-wipe commands
    (`system prune`, `volume prune`, etc.) keep their canonical `destructive_guard.py` rule names.
    """
    sub_idx, daemon_flag = _scan_docker_global_flags(docker_args, 0)
    resolved = _resolve_docker_subcommand(docker_args, sub_idx)
    if resolved is None:
        return None

    kind, target_kind, action_idx = resolved
    override_rule = (
        "docker-daemon-override"
        if kind == "create"
        else (
            "docker-volume-destructive" if target_kind == "volume" else "docker-object-destructive"
        )
    )

    for tok in prefix_tokens:
        if any(tok.startswith(p) for p in _BLOCKED_DOCKER_ENV_PREFIXES):
            env_name = tok.split("=", 1)[0]
            return block_result(
                override_rule,
                f"Overriding `{env_name}` on Docker commands is not allowed.",
            )

    if daemon_flag is not None:
        return block_result(
            override_rule,
            f"Docker daemon/context flag `{daemon_flag}` is not allowed under session attribution.",
        )

    if kind != "create":
        return None

    spoof_kind = find_docker_label_spoof(
        docker_args[action_idx + 1 :], session_label_key=SESSION_LABEL_KEY
    )
    if spoof_kind == "label-file":
        return block_result(
            "docker-session-label-spoof",
            "`--label-file` is not allowed on Docker create/build commands because it can "
            f"spoof `{SESSION_LABEL_KEY}` labels.",
        )
    if spoof_kind == "session-label":
        return block_result(
            "docker-session-label-spoof",
            f"Caller-supplied `{SESSION_LABEL_KEY}` label is not allowed; `dev-guard` "
            "injects session attribution automatically.",
        )
    return None


def _split_shell_clauses_quote_aware(command: str) -> list[str]:
    """Split a shell command on unquoted clause delimiters while keeping quoted args intact.

    Also extracts inner `$(...)` / `` `...` `` command-substitution bodies as additional
    clauses so spoofed Docker commands inside subshells are still scanned.
    """
    clauses: list[str] = []
    extra: list[str] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    i = 0
    n = len(command)

    def _flush() -> None:
        seg = "".join(buf).strip()
        buf.clear()
        if seg:
            clauses.append(seg)

    while i < n:
        ch = command[i]
        if in_sq:
            buf.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == '"':
            in_dq = not in_dq
            buf.append(ch)
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        # Extract $(...) bodies (both unquoted and inside double quotes) as extra clauses.
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            buf.append("$(")
            depth = 1
            j = i + 2
            inner_sq = False
            inner_dq = False
            while j < n and depth > 0:
                c = command[j]
                if inner_sq:
                    if c == "'":
                        inner_sq = False
                elif c == "\\" and j + 1 < n:
                    j += 2
                    continue
                elif c == '"':
                    inner_dq = not inner_dq
                elif c == "'" and not inner_dq:
                    inner_sq = True
                elif not inner_dq:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            inner = command[i + 2 : j - 1] if depth == 0 else command[i + 2 :]
            if inner.strip():
                extra.extend(_split_shell_clauses_quote_aware(inner))
            buf.append(command[i + 2 : j])
            i = j
            continue
        if ch == "`":
            j = i + 1
            while j < n and command[j] != "`":
                if command[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            inner = command[i + 1 : j]
            if inner.strip():
                extra.extend(_split_shell_clauses_quote_aware(inner))
            buf.append(command[i : min(j + 1, n)])
            i = min(j + 1, n)
            continue
        if not in_dq:
            if command.startswith(("&&", "||"), i):
                _flush()
                i += 2
                continue
            if ch in (";", "|", "&", "\n", "\r"):
                _flush()
                i += 1
                continue
        buf.append(ch)
        i += 1

    _flush()
    clauses.extend(extra)
    return clauses


def _scan_clauses_for_spoof(command: str) -> AttributionResult | None:
    """Scan all shell clauses (quote-aware) for anti-spoofing/daemon-override violations."""
    clauses = _split_shell_clauses_quote_aware(command)
    # Also scan coarse CLAUSE_SPLIT_RE fragments only if quote-aware split yielded none.
    if not clauses:
        clauses = [c.strip() for c in CLAUSE_SPLIT_RE.split(command) if c.strip()]
    for clause in clauses:
        if "docker" not in clause:
            if not any(ch in clause for ch in ('"', "'", "\\")):
                continue
            if "docker" not in clause.replace('"', "").replace("'", "").replace("\\", ""):
                continue
        try:
            tokens = shlex.split(clause, comments=False, posix=True)
        except ValueError:
            # Fail closed if an unparseable docker clause carries daemon/label spoof indicators.
            if any(
                ind in clause
                for ind in (
                    *_BLOCKED_DOCKER_ENV_PREFIXES,
                    "--host",
                    "--context",
                    "--config",
                    "--label-file",
                    SESSION_LABEL_KEY,
                )
            ):
                return block_result(
                    "docker-daemon-override",
                    "Unparseable Docker command containing daemon override or session label "
                    "arguments; blocking fail-closed.",
                )
            continue
        peeled = _peel_to_docker(tokens)
        if peeled is None:
            continue
        prefix_tokens, docker_args = peeled
        violation = _check_docker_clause_spoof_or_daemon(prefix_tokens, docker_args)
        if violation is not None:
            return violation
    return None


def _classify_simple_docker(
    spans: list[tuple[str, int, int]],
) -> tuple[str, str, int, list[tuple[str, int, int]]] | None:
    """Classify a direct single-command docker invocation.

    Returns:
      - ("create", subcmd_name, subcmd_end_offset, tail_spans)
      - ("delete", object_type, subcmd_end_offset, tail_spans)
      - None if not a direct attributed create or targeted delete (or uses blocked global flags).
    """
    if not spans or basename(spans[0][0]) != "docker":
        return None
    words = [tok for tok, _, _ in spans]
    sub_idx, blocked_flag = _scan_docker_global_flags(words, 1)
    if blocked_flag is not None:
        return None
    resolved = _resolve_docker_subcommand(words, sub_idx)
    if resolved is None:
        return None
    kind, target_kind, action_idx = resolved
    return (kind, target_kind, spans[action_idx][2], spans[action_idx + 1 :])


def _parse_container_delete_flag(tok: str) -> tuple[bool | None, str | None]:
    """Parse one container-delete flag. Returns `(remove_volumes_update, error)`."""
    if tok in ("-f", "--force", "--force=true", "--force=false", "-l", "--link"):
        return (None, None)
    if tok in ("-v", "--volumes"):
        return (True, None)
    if tok.startswith("--volumes="):
        val = tok.split("=", 1)[1].lower()
        if val in ("true", "1", "yes"):
            return (True, None)
        if val in ("false", "0", "no"):
            return (False, None)
        return (None, f"Unrecognized `--volumes` value: {tok!r}")
    if tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
        chars = set(tok[1:])
        if chars <= {"f", "l", "v"}:
            return (True if "v" in chars else None, None)
    return (None, f"Unsupported flag `{tok}` on `docker rm`")


def _parse_delete_args(
    object_type: str, tail_spans: list[tuple[str, int, int]]
) -> tuple[list[tuple[str, int, int]], bool] | str:
    """Parse flags and literal target `(id, start, end)` spans for docker rm/rmi/volume rm."""
    targets: list[tuple[str, int, int]] = []
    remove_volumes = False
    after_dd = False

    for tok, start, end in tail_spans:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            if object_type == "container":
                vol_flag, err = _parse_container_delete_flag(tok)
                if err is not None:
                    return err
                if vol_flag is not None:
                    remove_volumes = vol_flag
                continue
            if object_type == "image" and tok in ("-f", "--force", "--no-prune"):
                continue
            if object_type == "volume" and tok in ("-f", "--force"):
                continue
            cli = "docker rmi" if object_type == "image" else "docker volume rm"
            return f"Unsupported flag `{tok}` on `{cli}`"

        if not tok or any(ch in tok for ch in _NONLITERAL_CHARS) or any(ch.isspace() for ch in tok):
            return f"Non-literal Docker target `{tok}` is not allowed"
        targets.append((tok, start, end))

    if not targets:
        return f"`docker {object_type} rm` requires at least one explicit literal target ID"
    return (targets, remove_volumes)


def _matches_protected_policy(
    names: Sequence[str], labels: dict[str, str], policy: DockerPolicy
) -> str | None:
    """Return a reason string if any name/label matches policy protection, else None."""
    lowered_prefixes = tuple(p.lower() for p in policy.protected_docker_prefixes)
    for raw_name in names:
        clean = raw_name.lstrip("/")
        if not clean:
            continue
        clean_low = clean.lower()
        for orig_prefix, low_prefix in zip(
            policy.protected_docker_prefixes, lowered_prefixes, strict=True
        ):
            if clean_low.startswith(low_prefix):
                return f"target `{clean}` matches protected prefix `{orig_prefix}`"

    for entry in policy.protected_docker_labels:
        if "=" in entry:
            k, v = entry.split("=", 1)
            if labels.get(k) == v:
                return f"target carries protected label `{entry}`"
        elif entry in labels:
            return f"target carries protected label `{entry}`"
    return None


def _remaining_timeout(deadline: float) -> float | None:
    rem = deadline - time.monotonic()
    if rem <= 0.05:
        return None
    return min(DOCKER_TIMEOUT_SEC, rem)


def _run_docker_cmd(
    args: Sequence[str], *, docker_bin: str = "docker", timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    effective_timeout = DOCKER_TIMEOUT_SEC if timeout is None else timeout
    return subprocess.run(
        [docker_bin, *args],
        capture_output=True,
        text=True,
        timeout=effective_timeout,
    )


def _inspect_docker_objects(
    object_type: str,
    target_ids: Sequence[str],
    *,
    docker_bin: str = "docker",
    deadline: float,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Run `docker inspect --type <object_type> -- <ids...>` fail-closed within `deadline`."""
    timeout = _remaining_timeout(deadline)
    if timeout is None:
        return (
            None,
            f"`docker inspect` exceeded total verification budget ({DOCKER_TOTAL_TIMEOUT_SEC}s)",
        )
    label = target_ids[0] if len(target_ids) == 1 else ", ".join(target_ids[:3])
    try:
        proc = _run_docker_cmd(
            ["inspect", "--type", object_type, "--", *target_ids],
            docker_bin=docker_bin,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return (None, f"`docker inspect` timed out for `{label}`")
    except OSError as exc:
        return (None, f"Failed to execute `docker inspect` for `{label}`: {exc}")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0] if detail else f"exit {proc.returncode}"
        return (None, f"`docker inspect --type {object_type} {label}` failed ({msg})")

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return (None, f"`docker inspect` returned invalid JSON for `{label}`: {exc}")

    if (
        not isinstance(parsed, list)
        or len(parsed) != len(target_ids)
        or not all(isinstance(item, dict) for item in parsed)
    ):
        return (None, f"`docker inspect` returned unexpected {object_type} count for `{label}`")
    return (parsed, None)


def _list_referencing_containers(
    filter_expr: str, *, docker_bin: str = "docker", deadline: float
) -> tuple[list[str] | None, str | None]:
    """Return container IDs matching `docker ps -a --filter <filter_expr>`, fail-closed."""
    timeout = _remaining_timeout(deadline)
    if timeout is None:
        return (
            None,
            f"`docker ps -a` exceeded total verification budget ({DOCKER_TOTAL_TIMEOUT_SEC}s)",
        )
    try:
        proc = _run_docker_cmd(
            ["ps", "-a", "--filter", filter_expr, "--format", "{{.ID}}"],
            docker_bin=docker_bin,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return (None, f"`docker ps -a --filter {filter_expr}` timed out")
    except OSError as exc:
        return (None, f"Failed to execute `docker ps -a`: {exc}")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0] if detail else f"exit {proc.returncode}"
        return (None, f"`docker ps -a --filter {filter_expr}` failed ({msg})")

    ids = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return (ids, None)


def _extract_names_and_labels(
    object_type: str, target_id: str, obj: dict[str, Any]
) -> tuple[list[str], dict[str, str]]:
    if object_type == "volume":
        raw_labels = obj.get("Labels")
        labels = (
            {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
        )
        return ([target_id, str(obj.get("Name") or "")], labels)

    cfg = obj.get("Config")
    cfg_dict = cfg if isinstance(cfg, dict) else {}
    raw_labels = cfg_dict.get("Labels")
    labels = {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}

    if object_type == "container":
        names = [
            target_id,
            str(obj.get("Name") or "").lstrip("/"),
            str(obj.get("Id") or ""),
            str(cfg_dict.get("Image") or ""),
        ]
        return (names, labels)

    raw_repo_tags = obj.get("RepoTags")
    repo_tags: list[Any] = raw_repo_tags if isinstance(raw_repo_tags, list) else []
    raw_repo_digests = obj.get("RepoDigests")
    repo_digests: list[Any] = raw_repo_digests if isinstance(raw_repo_digests, list) else []
    names = [
        target_id,
        str(obj.get("Id") or ""),
        *(str(t) for t in repo_tags),
        *(str(d) for d in repo_digests),
    ]
    return (names, labels)


def _ensure_unreferenced(
    object_type: str,
    target_id: str,
    filter_expr: str,
    *,
    docker_bin: str,
    deadline: float,
) -> str | None:
    ref_ids, ref_err = _list_referencing_containers(
        filter_expr, docker_bin=docker_bin, deadline=deadline
    )
    if ref_err is not None or ref_ids is None:
        return f"Refused: could not verify {object_type} references for `{target_id}`: {ref_err}"
    if ref_ids:
        return (
            f"Refused: {object_type} `{target_id}` is still referenced by container(s): "
            f"{', '.join(ref_ids[:3])}"
        )
    return None


def _verify_attached_volumes(
    target_id: str,
    obj: dict[str, Any],
    deleting_container_ids: set[str],
    session_id: str,
    policy: DockerPolicy,
    *,
    docker_bin: str,
    deadline: float,
    vol_cache: dict[str, dict[str, Any]],
    vol_ref_cache: dict[str, list[str]],
) -> str | None:
    """Verify every volume mount on a container deleted with `rm -v`."""
    mounts = obj.get("Mounts")
    if mounts is not None and not isinstance(mounts, list):
        return f"Refused: unreadable Mounts metadata on container `{target_id}`"
    vol_names_to_check: list[str] = []
    for mount in mounts or []:
        if not isinstance(mount, dict):
            return f"Refused: malformed Mounts entry on container `{target_id}`"
        if mount.get("Type") != "volume":
            continue
        vol_name = mount.get("Name")
        if not isinstance(vol_name, str) or not vol_name.strip():
            return (
                f"Refused: container `{target_id}` has an unnamed volume mount "
                "whose ownership cannot be verified"
            )
        vol_names_to_check.append(vol_name)

    uncached = list(dict.fromkeys(v for v in vol_names_to_check if v not in vol_cache))
    if uncached:
        vols, vol_err = _inspect_docker_objects(
            "volume", uncached, docker_bin=docker_bin, deadline=deadline
        )
        if vol_err is not None or not vols:
            return (
                f"Refused: attached volume(s) on `{target_id}` could not be inspected ({vol_err})"
            )
        for vname, vobj in zip(uncached, vols, strict=True):
            vol_cache[vname] = vobj

    for vol_name in vol_names_to_check:
        vol_obj = vol_cache[vol_name]
        vol_names, vol_labels = _extract_names_and_labels("volume", vol_name, vol_obj)
        vol_prot = _matches_protected_policy(vol_names, vol_labels, policy)
        if vol_prot is not None:
            return f"Refused: attached volume on `{target_id}`: {vol_prot}"
        if vol_labels.get(SESSION_LABEL_KEY) != session_id:
            return (
                f"Refused: attached volume `{vol_name}` on `{target_id}` is not owned "
                f"by this session (`{SESSION_LABEL_KEY}` missing or mismatched)"
            )
        ref_ids = vol_ref_cache.get(vol_name)
        if ref_ids is None:
            ref_ids, ref_err = _list_referencing_containers(
                f"volume={vol_name}", docker_bin=docker_bin, deadline=deadline
            )
            if ref_err is not None or ref_ids is None:
                return f"Refused: could not verify volume references for `{vol_name}`: {ref_err}"
            vol_ref_cache[vol_name] = ref_ids
        other_refs = [
            rid
            for rid in ref_ids
            if not any(cid == rid or cid.startswith(rid) for cid in deleting_container_ids)
        ]
        if other_refs:
            return (
                f"Refused: attached volume `{vol_name}` is still referenced by "
                f"other container(s): {', '.join(other_refs[:3])}"
            )
    return None


def _verify_delete_targets(
    object_type: str,
    target_ids: list[str],
    remove_volumes: bool,
    session_id: str,
    policy: DockerPolicy,
    *,
    docker_bin: str = "docker",
) -> tuple[list[str] | None, str | None]:
    """Verify all targets are owned by `session_id`, unprotected, and unreferenced.

    Returns `(resolved_immutable_ids, error_reason)`.
    """
    deadline = time.monotonic() + DOCKER_TOTAL_TIMEOUT_SEC
    for target_id in target_ids:
        pre_prot = _matches_protected_policy([target_id], {}, policy)
        if pre_prot is not None:
            return (None, f"Refused: {pre_prot}")

    objects, inspect_err = _inspect_docker_objects(
        object_type, target_ids, docker_bin=docker_bin, deadline=deadline
    )
    if inspect_err is not None or objects is None:
        return (None, f"Refused: {inspect_err or 'inspect failed'}")

    inspected_objs: list[tuple[str, dict[str, Any]]] = []
    deleting_container_ids: set[str] = set()
    resolved_ids: list[str] = []

    for target_id, obj in zip(target_ids, objects, strict=True):
        names, labels = _extract_names_and_labels(object_type, target_id, obj)
        prot = _matches_protected_policy(names, labels, policy)
        if prot is not None:
            return (None, f"Refused: {prot}")

        owner = labels.get(SESSION_LABEL_KEY)
        if owner is None:
            return (
                None,
                f"Refused: {object_type} `{target_id}` has no `{SESSION_LABEL_KEY}` label "
                "(only objects created by this session may be deleted directly)",
            )
        if owner != session_id:
            return (
                None,
                f"Refused: {object_type} `{target_id}` belongs to another session "
                f"(`{SESSION_LABEL_KEY}` mismatch)",
            )

        inspected_objs.append((target_id, obj))
        if object_type == "container":
            cid = str(obj.get("Id") or "").strip()
            if not cid or any(ch.isspace() for ch in cid):
                return (
                    None,
                    f"Refused: container `{target_id}` inspect output lacked a valid immutable Id",
                )
            deleting_container_ids.add(cid)
            resolved_ids.append(cid)
        else:
            resolved_ids.append(target_id)

    vol_cache: dict[str, dict[str, Any]] = {}
    vol_ref_cache: dict[str, list[str]] = {}
    for target_id, obj in inspected_objs:
        if object_type == "container" and remove_volumes:
            err = _verify_attached_volumes(
                target_id,
                obj,
                deleting_container_ids,
                session_id,
                policy,
                docker_bin=docker_bin,
                deadline=deadline,
                vol_cache=vol_cache,
                vol_ref_cache=vol_ref_cache,
            )
            if err is not None:
                return (None, err)
        elif object_type == "image":
            img_ref = str(obj.get("Id") or target_id)
            err = _ensure_unreferenced(
                "image", target_id, f"ancestor={img_ref}", docker_bin=docker_bin, deadline=deadline
            )
            if err is not None:
                return (None, err)
        elif object_type == "volume":
            vol_ref = str(obj.get("Name") or target_id)
            err = _ensure_unreferenced(
                "volume", target_id, f"volume={vol_ref}", docker_bin=docker_bin, deadline=deadline
            )
            if err is not None:
                return (None, err)

    return (resolved_ids, None)


def _rewrite_target_spans(
    command: str, target_spans: list[tuple[str, int, int]], resolved_ids: list[str]
) -> str:
    """Replace container target spans with their verified immutable IDs (right-to-left)."""
    rewritten = command
    for (_, start, end), cid in reversed(list(zip(target_spans, resolved_ids, strict=True))):
        rewritten = f"{rewritten[:start]}{cid}{rewritten[end:]}"
    return rewritten


def check_docker_attribution(
    tool_input: dict[str, Any],
    session_id: str | None,
    *,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    docker_bin: str = "docker",
) -> AttributionResult | None:
    """Inject session labels on direct Docker creates and verify targeted session deletes.

    Returns:
      - None to pass through (non-attributed Docker commands, compound creates without
        spoofing, or wrapped/compound deletes handled by `destructive_guard.py`).
      - {"action": "block", "rule": ..., "reason": ...} to hard-block (exit 2).
      - {"updatedInput": {...}} for creation-time label splicing (no permissionDecision).
      - {"permissionDecision": "allow", "permissionDecisionReason": ..., ["updatedInput": ...]}
        for verified session-owned targeted deletes.
    """
    raw_command = str(tool_input.get("command", ""))
    command = raw_command.strip(" \t")
    if not command:
        return None

    # Anti-spoofing and daemon-override checks run even on compound/piped commands.
    violation = _scan_clauses_for_spoof(command)
    if violation is not None:
        return violation

    # Metacharacter check: compound/piped creates pass through without label injection;
    # compound/smuggled deletes fall through to destructive_guard (which hard-blocks them
    # with docker-nonliteral-rm / docker-object-destructive / docker-volume-destructive).
    if find_shell_metacharacter(command) is not None:
        return None

    try:
        spans = _tokenize_with_spans(command)
    except ValueError:
        return None

    classified = _classify_simple_docker(spans)
    if classified is None:
        return None

    kind, target_kind, subcmd_end, tail_spans = classified
    valid_session = bool(session_id and SESSION_ID_RE.fullmatch(session_id))

    if kind == "create":
        if not valid_session or session_id is None:
            return None
        thread_id = os.environ.get("T3CODE_THREAD_ID") or None
        try:
            upsert_session_record(session_id, thread_id, state_dir=state_dir, create=True)
        except Exception as exc:
            # Never block ordinary docker run/build if scratch.db is temporarily unwritable.
            print(
                f"dev-guard warning: failed to record Docker session in scratch.db: {exc}",
                file=sys.stderr,
            )
        spliced = (
            f"{command[:subcmd_end]} --label {SESSION_LABEL_KEY}={session_id}{command[subcmd_end:]}"
        )
        return {"updatedInput": {**tool_input, "command": spliced}}

    # kind == "delete"
    delete_rule = (
        "docker-volume-destructive" if target_kind == "volume" else "docker-object-destructive"
    )
    if not valid_session or session_id is None:
        return block_result(
            delete_rule,
            "Missing or invalid hook `session_id`; cannot verify Docker object ownership. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    parsed = _parse_delete_args(target_kind, tail_spans)
    if isinstance(parsed, str):
        # Non-literal targets fall through to destructive_guard's `docker-nonliteral-rm`.
        if parsed.startswith("Non-literal Docker target"):
            return None
        return block_result(
            delete_rule,
            f"{parsed}. Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )
    target_spans, remove_volumes = parsed
    target_ids = [tok for tok, _, _ in target_spans]

    try:
        policy = load_docker_policy(config_dir=config_dir)
    except DockerPolicyError as exc:
        return block_result(
            delete_rule,
            f"Docker deletion blocked fail-closed: {exc}. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    resolved_ids, deny_reason = _verify_delete_targets(
        target_kind,
        target_ids,
        remove_volumes,
        session_id,
        policy,
        docker_bin=docker_bin,
    )
    if deny_reason is not None or resolved_ids is None:
        return block_result(
            delete_rule,
            f"{deny_reason or 'Verification failed'}. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    result: AttributionResult = {
        "permissionDecision": "allow",
        "permissionDecisionReason": (
            f"Verified session-owned Docker {target_kind} deletion "
            f"({SESSION_LABEL_KEY}={session_id})"
        ),
    }
    # Rewrite container names/short IDs to verified immutable full IDs to close name-swap TOCTOU.
    # Image tags (`repo:tag`) are intentionally preserved so multi-tag untagging still works.
    if target_kind == "container":
        rewritten_cmd = _rewrite_target_spans(command, target_spans, resolved_ids)
        if rewritten_cmd != command:
            result["updatedInput"] = {**tool_input, "command": rewritten_cmd}
    return result
