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

Pure Python 3.13+ standard library — never imports `safe_clean_lib` across plugins
and never honors `SAFE_CLEAN_CONFIG_DIR` or `SAFE_CLEAN_STATE_DIR` env vars.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from scratch_guard import (
    SESSION_ID_RE,
    ScratchGuardError,
    find_shell_metacharacter,
    upsert_session_record,
)
from shell_wrappers import KEYWORDS, WRAPPERS

SESSION_LABEL_KEY = "dev-guard.session"
POLICY_FILENAME = "policy.json"
POLICY_SCHEMA_VERSION = 1
DOCKER_TIMEOUT_SEC = 5.0

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_CLAUSE_SPLIT_RE = re.compile(r"&&|\|\||<\(|>\(|\$\(|[;&|`\n\r(){}]")
_NONLITERAL_CHARS = frozenset({"$", "`", "*", "?", "[", "]"})

_BLOCKED_DOCKER_ENV_PREFIXES: tuple[str, ...] = (
    "DOCKER_HOST=",
    "DOCKER_CONTEXT=",
    "DOCKER_CONFIG=",
)
_BLOCKED_DOCKER_GLOBAL_FLAGS: frozenset[str] = frozenset({"-H", "--host", "--context", "--config"})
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


def _verify_private_fd(fd: int, path: Path, *, is_dir: bool, label: str) -> None:
    st = os.fstat(fd)
    expected = "0o700" if is_dir else "0o600"
    if is_dir and not stat.S_ISDIR(st.st_mode):
        raise DockerPolicyError(f"{label} is not a directory: {path}")
    if not is_dir and not stat.S_ISREG(st.st_mode):
        raise DockerPolicyError(f"{label} is not a regular file: {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise DockerPolicyError(f"{label} not owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise DockerPolicyError(
            f"{label} {path} has overly permissive mode "
            f"{oct(stat.S_IMODE(st.st_mode))}; expected {expected}"
        )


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
        _verify_private_fd(dir_fd, resolved_dir, is_dir=True, label="Policy directory")
        try:
            file_fd = os.open(POLICY_FILENAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            raise DockerPolicyError(
                f"Policy file missing, symlinked, or inaccessible ({policy_path}): {exc}. "
                "Run `safe-clean init-policy --human` in a terminal."
            ) from exc
        try:
            _verify_private_fd(file_fd, policy_path, is_dir=False, label="Policy file")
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
            "policy.json must define a non-empty `protected_docker_prefixes` list before "
            "Docker deletion is allowed"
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


def _basename(tok: str) -> str:
    return os.path.basename(tok.rstrip("/"))


def _skip_flags(tokens: Sequence[str], idx: int, value_flags: frozenset[str]) -> int:
    n = len(tokens)
    while idx < n and tokens[idx].startswith("-") and tokens[idx] != "-":
        tok = tokens[idx]
        if tok == "--":
            return idx + 1
        if "=" in tok:
            idx += 1
            continue
        if tok in value_flags and idx + 1 < n:
            idx += 2
            continue
        idx += 1
    return idx


def _peel_to_docker(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """Peel leading keywords/env/wrappers and return `(prefix_tokens, docker_args)` if docker."""
    idx = 0
    n = len(tokens)
    prefix: list[str] = []
    while idx < n:
        tok = tokens[idx]
        if tok in KEYWORDS or _ENV_ASSIGN_RE.fullmatch(tok):
            prefix.append(tok)
            idx += 1
            continue
        base = _basename(tok)
        if base in WRAPPERS:
            prefix.append(tok)
            val_flags = WRAPPERS[base]
            next_idx = _skip_flags(tokens, idx + 1, val_flags)
            prefix.extend(tokens[idx + 1 : next_idx])
            idx = next_idx
            continue
        break
    if idx < n and _basename(tokens[idx]) == "docker":
        return (prefix, tokens[idx + 1 :])
    return None


def _is_spoofed_label_value(val: str) -> bool:
    return val == SESSION_LABEL_KEY or val.startswith(f"{SESSION_LABEL_KEY}=")


def _check_docker_clause_spoof_or_daemon(
    prefix_tokens: list[str], docker_args: list[str]
) -> dict[str, Any] | None:
    """Block DOCKER_HOST/CONTEXT/CONFIG overrides, -H/--host/--context/--config, and label spoofing.

    Applies to create/build subcommands so bulk-wipe commands (`system prune`, `volume rm`, etc.)
    fall through to `destructive_guard.py` with their own canonical rule names.
    """
    # Locate the subcommand first so bulk-wipe commands keep their destructive_guard rules.
    idx = 0
    n = len(docker_args)
    daemon_flag: str | None = None
    while idx < n and docker_args[idx].startswith("-") and docker_args[idx] != "-":
        tok = docker_args[idx]
        if tok == "--":
            idx += 1
            break
        flag = tok.split("=", 1)[0]
        if flag in _BLOCKED_DOCKER_GLOBAL_FLAGS or (tok.startswith("-H") and len(tok) > 2):
            daemon_flag = flag
        if "=" in tok:
            idx += 1
            continue
        if tok in _ALL_DOCKER_GLOBAL_VALUE_FLAGS and idx + 1 < n:
            idx += 2
            continue
        idx += 1

    if idx >= n:
        return None

    sub = docker_args[idx]
    rest = docker_args[idx + 1 :]

    # Check whether this clause is an attributed create/build subcommand.
    is_create = False
    sub_tail: list[str] = []
    if sub in ("run", "create", "build"):
        is_create = True
        sub_tail = rest
    elif sub == "buildx":
        act_idx = _skip_flags(rest, 0, frozenset({"--builder"}))
        if act_idx < len(rest) and rest[act_idx] == "build":
            is_create = True
            sub_tail = rest[act_idx + 1 :]
    elif sub == "volume":
        act_idx = _skip_flags(rest, 0, frozenset())
        if act_idx < len(rest) and rest[act_idx] == "create":
            is_create = True
            sub_tail = rest[act_idx + 1 :]
    elif sub == "container":
        act_idx = _skip_flags(rest, 0, frozenset())
        if act_idx < len(rest) and rest[act_idx] in ("run", "create"):
            is_create = True
            sub_tail = rest[act_idx + 1 :]
    elif sub == "image":
        act_idx = _skip_flags(rest, 0, frozenset())
        if act_idx < len(rest) and rest[act_idx] == "build":
            is_create = True
            sub_tail = rest[act_idx + 1 :]

    if not is_create:
        return None

    for tok in prefix_tokens:
        if any(tok.startswith(p) for p in _BLOCKED_DOCKER_ENV_PREFIXES):
            env_name = tok.split("=", 1)[0]
            return _block(
                "docker-daemon-override",
                f"Overriding `{env_name}` on Docker commands is not allowed.",
            )

    if daemon_flag is not None:
        return _block(
            "docker-daemon-override",
            f"Docker daemon/context flag `{daemon_flag}` is not allowed under session attribution.",
        )

    j = 0
    while j < len(sub_tail):
        tok = sub_tail[j]
        if tok == "--":
            break
        if tok == "--label-file" or tok.startswith("--label-file="):
            return _block(
                "docker-session-label-spoof",
                "`--label-file` is not allowed on Docker create/build commands because it can "
                f"spoof `{SESSION_LABEL_KEY}` labels.",
            )
        if tok in ("--label", "-l"):
            if j + 1 < len(sub_tail) and _is_spoofed_label_value(sub_tail[j + 1]):
                return _block(
                    "docker-session-label-spoof",
                    f"Caller-supplied `{SESSION_LABEL_KEY}` label is not allowed; `dev-guard` "
                    "injects session attribution automatically.",
                )
            j += 2
            continue
        if tok.startswith("--label=") or tok.startswith("-l="):
            if _is_spoofed_label_value(tok.split("=", 1)[1]):
                return _block(
                    "docker-session-label-spoof",
                    f"Caller-supplied `{SESSION_LABEL_KEY}` label is not allowed; `dev-guard` "
                    "injects session attribution automatically.",
                )
        elif tok.startswith("-l") and len(tok) > 2 and _is_spoofed_label_value(tok[2:]):
            return _block(
                "docker-session-label-spoof",
                f"Caller-supplied `{SESSION_LABEL_KEY}` label is not allowed; `dev-guard` "
                "injects session attribution automatically.",
            )
        j += 1

    return None


def _scan_clauses_for_spoof(command: str) -> dict[str, Any] | None:
    """Scan all shell clauses for anti-spoofing/daemon-override violations."""
    for clause in _CLAUSE_SPLIT_RE.split(command):
        clause = clause.strip()
        if not clause:
            continue
        try:
            tokens = shlex.split(clause, comments=False, posix=True)
        except ValueError:
            continue
        peeled = _peel_to_docker(tokens)
        if peeled is None:
            continue
        prefix_tokens, docker_args = peeled
        violation = _check_docker_clause_spoof_or_daemon(prefix_tokens, docker_args)
        if violation is not None:
            return violation
    return None


def _block(rule: str, reason: str) -> dict[str, Any]:
    return {"action": "block", "rule": rule, "reason": reason}


def _classify_simple_docker(
    spans: list[tuple[str, int, int]],
) -> tuple[str, str, int, list[str]] | None:
    """Classify a direct single-command docker invocation.

    Returns:
      - ("create", subcmd_name, subcmd_end_offset, tail_tokens)
      - ("delete", object_type, subcmd_end_offset, tail_tokens)
      - None if not a direct attributed create or targeted delete.
    """
    if not spans or _basename(spans[0][0]) != "docker":
        return None
    words = [tok for tok, _, _ in spans]
    idx = _skip_flags(words, 1, _SAFE_DOCKER_GLOBAL_VALUE_FLAGS)
    if idx >= len(spans):
        return None

    sub, _, sub_end = spans[idx]
    rest_words = words[idx + 1 :]

    # Create commands
    if sub in ("run", "create", "build"):
        return ("create", sub, sub_end, rest_words)
    if sub == "buildx":
        act_rel = _skip_flags(rest_words, 0, frozenset({"--builder"}))
        act_abs = idx + 1 + act_rel
        if act_abs < len(spans) and spans[act_abs][0] == "build":
            return ("create", "buildx build", spans[act_abs][2], words[act_abs + 1 :])
        return None
    if sub == "volume":
        act_rel = _skip_flags(rest_words, 0, frozenset())
        act_abs = idx + 1 + act_rel
        if act_abs < len(spans):
            action = spans[act_abs][0]
            if action == "create":
                return ("create", "volume create", spans[act_abs][2], words[act_abs + 1 :])
            if action in ("rm", "remove"):
                return ("delete", "volume", spans[act_abs][2], words[act_abs + 1 :])
        return None
    if sub == "container":
        act_rel = _skip_flags(rest_words, 0, frozenset())
        act_abs = idx + 1 + act_rel
        if act_abs < len(spans):
            action = spans[act_abs][0]
            if action in ("run", "create"):
                return ("create", f"container {action}", spans[act_abs][2], words[act_abs + 1 :])
            if action in ("rm", "remove"):
                return ("delete", "container", spans[act_abs][2], words[act_abs + 1 :])
        return None
    if sub == "image":
        act_rel = _skip_flags(rest_words, 0, frozenset())
        act_abs = idx + 1 + act_rel
        if act_abs < len(spans):
            action = spans[act_abs][0]
            if action == "build":
                return ("create", "image build", spans[act_abs][2], words[act_abs + 1 :])
            if action in ("rm", "remove"):
                return ("delete", "image", spans[act_abs][2], words[act_abs + 1 :])
        return None

    # Direct delete aliases
    if sub == "rm":
        return ("delete", "container", sub_end, rest_words)
    if sub == "rmi":
        return ("delete", "image", sub_end, rest_words)

    return None


def _parse_delete_args(object_type: str, args: list[str]) -> tuple[list[str], bool] | str:
    """Parse flags and literal target IDs for docker rm/rmi/volume rm.

    Returns (target_ids, remove_volumes) or an error message string.
    """
    targets: list[str] = []
    remove_volumes = False
    after_dd = False

    for tok in args:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            if object_type == "container":
                if tok in ("-f", "--force", "--force=true", "--force=false", "-l", "--link"):
                    continue
                if tok in ("-v", "--volumes"):
                    remove_volumes = True
                    continue
                if tok.startswith("--volumes="):
                    val = tok.split("=", 1)[1].lower()
                    if val in ("true", "1", "yes"):
                        remove_volumes = True
                    elif val in ("false", "0", "no"):
                        remove_volumes = False
                    else:
                        return f"Unrecognized `--volumes` value: {tok!r}"
                    continue
                if tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
                    chars = set(tok[1:])
                    if chars <= {"f", "l", "v"}:
                        if "v" in chars:
                            remove_volumes = True
                        continue
                return f"Unsupported flag `{tok}` on `docker rm`"
            if object_type == "image":
                if tok in ("-f", "--force", "--no-prune"):
                    continue
                return f"Unsupported flag `{tok}` on `docker rmi`"
            if object_type == "volume":
                if tok in ("-f", "--force"):
                    continue
                return f"Unsupported flag `{tok}` on `docker volume rm`"

        if not tok or any(ch in tok for ch in _NONLITERAL_CHARS) or any(ch.isspace() for ch in tok):
            return f"Non-literal Docker target `{tok}` is not allowed"
        targets.append(tok)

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


def _inspect_docker_object(
    object_type: str, target_id: str, *, docker_bin: str = "docker"
) -> tuple[dict[str, Any] | None, str | None]:
    """Run `docker inspect --type <object_type> -- <target_id>` fail-closed."""
    try:
        proc = _run_docker_cmd(
            ["inspect", "--type", object_type, "--", target_id],
            docker_bin=docker_bin,
        )
    except subprocess.TimeoutExpired:
        return (None, f"`docker inspect` timed out after {DOCKER_TIMEOUT_SEC}s for `{target_id}`")
    except OSError as exc:
        return (None, f"Failed to execute `docker inspect` for `{target_id}`: {exc}")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0] if detail else f"exit {proc.returncode}"
        return (None, f"`docker inspect --type {object_type} {target_id}` failed ({msg})")

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return (None, f"`docker inspect` returned invalid JSON for `{target_id}`: {exc}")

    if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
        return (None, f"`docker inspect` returned no {object_type} object for `{target_id}`")
    return (parsed[0], None)


def _list_referencing_containers(
    filter_expr: str, *, docker_bin: str = "docker"
) -> tuple[list[str] | None, str | None]:
    """Return container IDs matching `docker ps -a --filter <filter_expr>`, fail-closed."""
    try:
        proc = _run_docker_cmd(
            ["ps", "-a", "--filter", filter_expr, "--format", "{{.ID}}"],
            docker_bin=docker_bin,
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
    if object_type == "container":
        cfg = obj.get("Config")
        cfg_dict = cfg if isinstance(cfg, dict) else {}
        raw_labels = cfg_dict.get("Labels")
        labels = (
            {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
        )
        names = [
            target_id,
            str(obj.get("Name") or "").lstrip("/"),
            str(obj.get("Id") or ""),
            str(cfg_dict.get("Image") or ""),
        ]
        return (names, labels)

    if object_type == "image":
        cfg = obj.get("Config")
        cfg_dict = cfg if isinstance(cfg, dict) else {}
        raw_labels = cfg_dict.get("Labels")
        labels = (
            {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
        )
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

    # volume
    raw_labels = obj.get("Labels")
    labels = {str(k): str(v) for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
    names = [target_id, str(obj.get("Name") or "")]
    return (names, labels)


def _verify_delete_targets(
    object_type: str,
    targets: list[str],
    remove_volumes: bool,
    session_id: str,
    policy: DockerPolicy,
    *,
    docker_bin: str = "docker",
) -> str | None:
    """Verify all targets are owned by `session_id`, unprotected, and unreferenced.

    Returns None when all targets pass, or an error reason string on the first failure.
    """
    # Collect resolved container IDs being deleted in this command (for rm -v Mounts check).
    inspected_objs: list[tuple[str, dict[str, Any]]] = []
    deleting_container_ids: set[str] = set()

    for target_id in targets:
        pre_prot = _matches_protected_policy([target_id], {}, policy)
        if pre_prot is not None:
            return f"Refused: {pre_prot}"

        obj, err = _inspect_docker_object(object_type, target_id, docker_bin=docker_bin)
        if err is not None or obj is None:
            return f"Refused: {err or 'inspect failed'}"

        names, labels = _extract_names_and_labels(object_type, target_id, obj)
        prot = _matches_protected_policy(names, labels, policy)
        if prot is not None:
            return f"Refused: {prot}"

        owner = labels.get(SESSION_LABEL_KEY)
        if owner is None:
            return (
                f"Refused: {object_type} `{target_id}` has no `{SESSION_LABEL_KEY}` label "
                "(only objects created by this session may be deleted directly)"
            )
        if owner != session_id:
            return (
                f"Refused: {object_type} `{target_id}` belongs to another session "
                f"(`{SESSION_LABEL_KEY}` mismatch)"
            )

        inspected_objs.append((target_id, obj))
        if object_type == "container":
            cid = str(obj.get("Id") or "")
            if cid:
                deleting_container_ids.add(cid)
                deleting_container_ids.add(cid[:12])
            deleting_container_ids.add(target_id)

    for target_id, obj in inspected_objs:
        if object_type == "container" and remove_volumes:
            mounts = obj.get("Mounts")
            if mounts is not None and not isinstance(mounts, list):
                return f"Refused: unreadable Mounts metadata on container `{target_id}`"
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
                vol_obj, vol_err = _inspect_docker_object("volume", vol_name, docker_bin=docker_bin)
                if vol_err is not None or vol_obj is None:
                    return (
                        f"Refused: attached volume `{vol_name}` on `{target_id}` "
                        f"could not be inspected ({vol_err})"
                    )
                vol_names, vol_labels = _extract_names_and_labels("volume", vol_name, vol_obj)
                vol_prot = _matches_protected_policy(vol_names, vol_labels, policy)
                if vol_prot is not None:
                    return f"Refused: attached volume on `{target_id}`: {vol_prot}"
                if vol_labels.get(SESSION_LABEL_KEY) != session_id:
                    return (
                        f"Refused: attached volume `{vol_name}` on `{target_id}` is not owned "
                        f"by this session (`{SESSION_LABEL_KEY}` missing or mismatched)"
                    )
                ref_ids, ref_err = _list_referencing_containers(
                    f"volume={vol_name}", docker_bin=docker_bin
                )
                if ref_err is not None or ref_ids is None:
                    return (
                        f"Refused: could not verify volume references for `{vol_name}`: {ref_err}"
                    )
                other_refs = [
                    rid
                    for rid in ref_ids
                    if rid not in deleting_container_ids
                    and not any(
                        cid.startswith(rid) or rid.startswith(cid) for cid in deleting_container_ids
                    )
                ]
                if other_refs:
                    return (
                        f"Refused: attached volume `{vol_name}` is still referenced by "
                        f"other container(s): {', '.join(other_refs[:3])}"
                    )

        elif object_type == "image":
            img_ref = str(obj.get("Id") or target_id)
            ref_ids, ref_err = _list_referencing_containers(
                f"ancestor={img_ref}", docker_bin=docker_bin
            )
            if ref_err is not None or ref_ids is None:
                return f"Refused: could not verify image references for `{target_id}`: {ref_err}"
            if ref_ids:
                return (
                    f"Refused: image `{target_id}` is still referenced by container(s): "
                    f"{', '.join(ref_ids[:3])}"
                )

        elif object_type == "volume":
            vol_ref = str(obj.get("Name") or target_id)
            ref_ids, ref_err = _list_referencing_containers(
                f"volume={vol_ref}", docker_bin=docker_bin
            )
            if ref_err is not None or ref_ids is None:
                return f"Refused: could not verify volume references for `{target_id}`: {ref_err}"
            if ref_ids:
                return (
                    f"Refused: volume `{target_id}` is still referenced by container(s): "
                    f"{', '.join(ref_ids[:3])}"
                )

    return None


def check_docker_attribution(
    tool_input: dict[str, Any],
    session_id: str | None,
    *,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    docker_bin: str = "docker",
) -> dict[str, Any] | None:
    """Inject session labels on direct Docker creates and verify targeted session deletes.

    Returns:
      - None to pass through (non-attributed Docker commands, compound creates without
        spoofing, or wrapped/compound deletes handled by `destructive_guard.py`).
      - {"action": "block", "rule": ..., "reason": ...} to hard-block (exit 2).
      - {"updatedInput": {...}} for creation-time label splicing (no permissionDecision).
      - {"permissionDecision": "allow", "permissionDecisionReason": ...} for verified
        session-owned targeted deletes.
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
    meta = find_shell_metacharacter(command)
    if meta is not None:
        return None

    try:
        spans = _tokenize_with_spans(command)
    except ValueError:
        return None

    classified = _classify_simple_docker(spans)
    if classified is None:
        return None

    kind, target_kind, subcmd_end, tail = classified

    if kind == "create":
        if not session_id or not SESSION_ID_RE.fullmatch(session_id):
            return None
        thread_id = os.environ.get("T3CODE_THREAD_ID") or None
        try:
            upsert_session_record(session_id, thread_id, state_dir=state_dir, create=True)
        except (ScratchGuardError, OSError, Exception) as exc:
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
    if not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return _block(
            delete_rule,
            "Missing or invalid hook `session_id`; cannot verify Docker object ownership. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    parsed = _parse_delete_args(target_kind, tail)
    if isinstance(parsed, str):
        # Non-literal targets fall through to destructive_guard's `docker-nonliteral-rm`.
        if parsed.startswith("Non-literal Docker target"):
            return None
        return _block(
            delete_rule,
            f"{parsed}. Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )
    targets, remove_volumes = parsed

    try:
        policy = load_docker_policy(config_dir=config_dir)
    except DockerPolicyError as exc:
        return _block(
            delete_rule,
            f"Docker deletion blocked fail-closed: {exc}. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    deny_reason = _verify_delete_targets(
        target_kind,
        targets,
        remove_volumes,
        session_id,
        policy,
        docker_bin=docker_bin,
    )
    if deny_reason is not None:
        return _block(
            delete_rule,
            f"{deny_reason}. "
            "Use `safe-clean run --kind docker --dry-run` for policy-checked cleanup.",
        )

    return {
        "permissionDecision": "allow",
        "permissionDecisionReason": (
            f"Verified session-owned Docker {target_kind} deletion "
            f"({SESSION_LABEL_KEY}={session_id})"
        ),
    }
