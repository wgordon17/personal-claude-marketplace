#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.13"
# ///
"""Tool Selection Guard -- encourages right flows for Claude Code.

PreToolUse hook that blocks suboptimal tool usage and provides constructive
guidance toward native tools, auto-approved commands, and simpler patterns.
Also enforces git safety rules (consolidated from git-safety-check.sh).
"""

import contextlib
import datetime
import functools
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple, NoReturn

sys.path.insert(0, str(Path(__file__).parent))
import tomllib

from mcp_constants import MCP_READ_ONLY as _MCP_READ_ONLY  # noqa: E402
from mcp_constants import MCP_THINK_PREFIX as _MCP_THINK_PREFIX  # noqa: E402
from mcp_constants import mcp_key as _mcp_key  # noqa: E402


class CommandRule(NamedTuple):
    name: str
    pattern: re.Pattern[str]
    exception: re.Pattern[str] | None
    guidance: str
    action: str = "block"


class URLRule(NamedTuple):
    name: str
    pattern: re.Pattern[str]
    guidance: str
    action: str = "block"


class GitRule(NamedTuple):
    name: str
    check_fn: Callable[[str], bool]
    message: str


_ENV_ASSIGN_PREFIX = r"""(?:[A-Za-z_]\w*=(?:'[^']*'|"[^"]*"|\S*)\s+)*"""

# Exempt script path pattern for bash-script / direct-script:
# installed plugin hooks and scratch/tmp helper scripts have no make target.
_EXEMPT_SCRIPT_PATH = (
    r"""['"]?(?:(?:(?!\.\.)[\w.~/-])*/)?"""
    r"""(?:\.claude/plugins/|\.t3/scratch/|\.cache/scratch/|hack/tmp/)"""
    r"""(?:(?!\.\.)[\w.~/-])*\.sh['"]?(?=\s|$)"""
)

# Rules that exist to avoid legacy Bash permission prompts or steer away from
# Bash file-inspection/editing idioms that Claude Code's built-in auto-mode
# prompt explicitly recommends. Skipped when permission_mode == "auto"; safety,
# correctness, and hang-prevention rules stay active.
_AUTO_MODE_SKIP_RULES: frozenset[str] = frozenset(
    {
        "cat-file",
        "head-file",
        "tail-file",
        "sed-i",
        "awk-redir",
        "echo-redir",
        "cat-heredoc",
        "echo-noop",
        "printf-noop",
    }
)


# Pattern matches → candidate for blocking.
# Exception matches → allow (skip the block).
RULES: list[CommandRule] = [
    # ── Category A: Use native tools (no Bash permission needed) ──
    # NOTE: grep, rg, find -name, and ls rules were removed in v1.63.0.
    # Claude Code v2.1.117+ replaced the Grep/Glob tools with embedded
    # ugrep/bfs on native macOS/Linux builds — search now routes through
    # Bash, making those blocking rules a deadlock.
    CommandRule(
        "cat-file",
        re.compile(r"^\s*cat\s+(?!<<)\S"),
        re.compile(r"\|"),
        "Use the Read tool instead of `cat`. It's always available -- no Bash permission needed.",
    ),
    CommandRule(
        "head-file",
        re.compile(r"^\s*head\s+"),
        re.compile(r"\|"),
        "Use the Read tool with `limit` parameter instead of `head`.",
    ),
    CommandRule(
        "tail-file",
        re.compile(r"^\s*tail\s+"),
        re.compile(r"\|"),
        "Use the Read tool with `offset` parameter instead of `tail`.",
    ),
    CommandRule(
        "sed-i",
        re.compile(r"^\s*sed\b.*\s-i"),
        None,
        "Use the Edit tool instead of `sed -i`. It's native -- no Bash permission needed.",
    ),
    CommandRule(
        "awk-redir",
        re.compile(r"^\s*awk\b.*>\s*\S"),
        None,
        "Use the Edit tool instead of awk with redirect.",
    ),
    CommandRule(
        "echo-redir",
        re.compile(r"^\s*(echo|printf)\b.*[^2]>\s*[^&/\s]"),
        re.compile(r">\s*/dev/"),
        "Use the Write tool instead of redirect. It's native -- no permission needed.",
    ),
    CommandRule(
        "cat-heredoc",
        re.compile(r"^\s*cat\s*<<"),
        None,
        "Use the Write tool for file content, or the Read tool for the downstream operation.",
    ),
    CommandRule(
        "pager",
        re.compile(r"^\s*(less|more)\b"),
        None,
        "Use the Read tool instead. Pagers are interactive and will hang in this environment.",
    ),
    CommandRule(
        "editor",
        re.compile(r"^\s*(nano|vim|vi|emacs)\b"),
        None,
        "Use the Edit tool instead. Interactive editors will hang in this environment.",
    ),
    # ── Category B: Use right Python tooling (match auto-approve patterns) ──
    CommandRule(
        "python-json",
        re.compile(r"^\s*python3?\s+-c\s+.*\bjson\b"),
        re.compile(r"^\s*uv\s+run"),
        "Use `jq` for JSON processing instead of python. "
        "Example: `jq '.key'`, `jq -r '.[]'`, `jq -r '.items[] | .name'`. "
        "If jq can't handle the logic, use `uv run python -c '...'`.",
    ),
    CommandRule(
        "python",
        re.compile(r"^\s*python3?\s"),
        re.compile(r"^\s*uv\s+run"),
        "Use `uv run` instead -- it's auto-approved. Example: `uv run script.py`",
    ),
    CommandRule(
        "pip",
        re.compile(r"^\s*pip3?\s+\w"),
        None,
        "Use `uv add` (install), `uv remove` (uninstall), or `uv pip` for other pip operations.",
    ),
    CommandRule(
        "pytest",
        re.compile(r"^\s*pytest\b"),
        re.compile(r"^\s*(uvx|uv\s+run)"),
        "Check for a `make py-test` or use `uv run pytest` instead -- it's auto-approved.",
    ),
    CommandRule(
        "black",
        re.compile(r"^\s*black\b"),
        None,
        "Formatting should be performed with ruff.",
    ),
    CommandRule(
        "ruff",
        re.compile(r"^\s*ruff\b"),
        re.compile(r"^\s*(uvx|uv\s+run)"),
        "Check for a `make py-lint` or use `uv run ruff` instead -- it's auto-approved.",
    ),
    CommandRule(
        "mypy",
        re.compile(r"^\s*mypy\b"),
        None,
        "Type checking should be performed with pyright.",
    ),
    CommandRule(
        "pyright",
        re.compile(r"^\s*pyright\b"),
        re.compile(r"^\s*(uvx|uv\s+run)"),
        "Check for a `make py-lint` or use `uv run pyright` instead -- it's auto-approved.",
    ),
    CommandRule(
        "pre-commit",
        re.compile(r"^\s*(uvx\s+|uv\s+run\s+)?pre-commit\b"),
        None,
        "Use `prek` instead of `pre-commit`. "
        "Check for a `make` target or use `uvx prek run --all-files`.",
    ),
    CommandRule(
        "prek",
        re.compile(r"^\s*(uvx\s+)?prek\b"),
        re.compile(r"^\s*make\b"),
        "Consider a `make` target (e.g. `make lint`, `make prek`) when one exists.",
        action="ask",
    ),
    CommandRule(
        "ipython",
        re.compile(r"^\s*ipython3?\b"),
        re.compile(r"^\s*(uvx|uv\s+run)"),
        "Use `uv run ipython` instead -- it's auto-approved.",
    ),
    CommandRule(
        "tox",
        re.compile(r"^\s*tox\b"),
        re.compile(r"^\s*(uvx|uv\s+run)"),
        "Use `uvx tox` instead -- it's auto-approved.",
    ),
    CommandRule(
        "isort",
        re.compile(r"^\s*isort\b"),
        None,
        "Import sorting should be performed with ruff.",
    ),
    CommandRule(
        "flake8",
        re.compile(r"^\s*flake8\b"),
        None,
        "Linting should be performed with ruff.",
    ),
    # ── Rust tooling ──
    CommandRule(
        "cargo-lint",
        re.compile(r"^\s*cargo\s+(check|clippy|fmt)\b"),
        None,
        "Check for a `make` target (e.g. `make rust-lint`, `make lint`) instead of "
        "running cargo directly. Makefile targets handle working directory and standard flags.",
    ),
    CommandRule(
        "cargo-test",
        re.compile(r"^\s*cargo\s+(test|nextest)\b"),
        None,
        "Check for a `make` target (e.g. `make rust-test`, `make test`) instead of "
        "running cargo test directly.",
    ),
    CommandRule(
        "cargo-build",
        re.compile(r"^\s*cargo\s+build\b"),
        None,
        "Check for a `make` target (e.g. `make rust-build`, `make build`) instead of "
        "running cargo build directly.",
    ),
    # ── Category C: Encourage project conventions ──
    CommandRule(
        "bash-script",
        re.compile(r"^\s*(bash|sh)\s+\S+\.sh\b"),
        # Allow flag forms (bash -c/-e ...), installed plugin hooks, and scratch
        # scripts, which have no make target.
        re.compile(rf"^\s*{_ENV_ASSIGN_PREFIX}(?:bash|sh)\s+(?:-|{_EXEMPT_SCRIPT_PATH})"),
        "Check for a `make` target that wraps this script. If none exists, consider creating one.",
    ),
    CommandRule(
        "direct-script",
        re.compile(r"^\s*[\w.~/-]+\.sh\b"),
        # Installed plugin hooks and scratch scripts have no make target -- exempt them.
        re.compile(rf"^\s*{_ENV_ASSIGN_PREFIX}{_EXEMPT_SCRIPT_PATH}"),
        "Check for a `make` target that wraps this script. If none exists, consider creating one.",
    ),
    CommandRule(
        "tmp-path",
        re.compile(r"/tmp/"),
        re.compile(r"hack/tmp"),
        "Use `safe-scratch create <label>` (standalone command, then use the printed path, "
        "and `safe-scratch remove <id>` when done) or `hack/tmp/` (gitignored) instead of `/tmp/` "
        "for temporary files. Native tools (Read/Write/Edit) work without Bash permissions on "
        "local files.",
    ),
    # ── Category D: Encourage simpler patterns ──
    CommandRule(
        "echo-noop",
        re.compile(r"""^\s*echo\s+(\$?['"].*['"]|[^|>&;$`]+)\s*$"""),
        None,
        "Output text directly in your response instead of using echo.",
    ),
    CommandRule(
        "printf-noop",
        re.compile(r"""^\s*printf\s+(\$?['"].*['"]|[^|>&;$`]+)\s*$"""),
        None,
        "Output text directly in your response instead of using printf.",
    ),
    # ── Category E: Interactive commands that will hang ──
    CommandRule(
        "git-rebase-i",
        re.compile(r"^\s*git\s+rebase\s+.*(-i\b|--interactive\b)"),
        None,
        "Interactive rebase will hang. Use git-branchless: `git reword`, `git branchless move`.",
    ),
    CommandRule(
        "git-add-interactive",
        re.compile(r"^\s*git\s+add\s+.*(-[pi]\b|--patch\b|--interactive\b)"),
        None,
        "Interactive git add will hang. Use `git add` with specific file paths instead.",
    ),
]

# Action field for user-defined rules: "block", "ask", or "allow".
# These strings are stored directly in rule tuples and passed to _exit_with_decision().

_db_conn = None

_MAX_INPUT_BYTES = 10 * 1024 * 1024
_MAX_COMMAND_LEN = 100_000  # 100KB — generous for any real command
_MAX_MANIFEST_BYTES = 1_048_576
_HOOK_EVENT_NAME = "PreToolUse"
_DB_TIMEOUT_SEC = 5
_SUBPROCESS_TIMEOUT_SEC: int = 5
_DB_BUSY_TIMEOUT_MS = 1000
_DB_PATH = Path(
    os.environ.get("GUARD_DB_PATH", str(Path.home() / ".claude" / "logs" / "dev-guard.db"))
)
_GUARD_LOG_LEVEL = os.environ.get("GUARD_LOG_LEVEL", "actions").lower()
_UNIFIED_CONFIG_PATH = Path(
    os.environ.get("DEV_GUARD_CONFIG", str(Path.home() / ".claude" / "dev-guard.json"))
)


class _UnresolvedCwd:
    """Sentinel indicating `_effective_git_cwd` followed an unresolvable cd/pushd/popd."""


_UNRESOLVED_GIT_CWD = _UnresolvedCwd()

_session_id = None
_tool_use_id = None
_permission_mode: str = ""
# Empty set means the hook process's CWD (`{Path.cwd().resolve()}`).
# Tracking a set of possible CWDs models conditional branches (`&&`/`||`/`;`) conservatively.
_effective_git_cwds: set[Path | _UnresolvedCwd] = set()
_track_git_cwd: bool = False
_TRUSTED_GIT_DIRS: list[Path] = []


def _is_auto_mode() -> bool:
    """Return True when Claude Code reports permission_mode == 'auto'."""
    return _permission_mode == "auto"


_RTK_BINARY = shutil.which("rtk")
# rtk (Rust dirs crate) uses platform-specific data dirs
if sys.platform == "darwin":
    _RTK_TEE_DIR = Path.home() / "Library" / "Application Support" / "rtk" / "tee"
else:
    _xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    _RTK_TEE_DIR = Path(_xdg) / "rtk" / "tee"

_CAP_TOKEN_RE = re.compile(r"(--cap-token(?:=|\s+))\S+")
_SECRET_PATTERN = re.compile(
    r"((?:password|token|secret|key|auth|bearer|api[_-]?key|credentials)"
    r"[\s=:]+)\S{8,}",
    re.IGNORECASE,
)


def _redact_secrets(text: str | None) -> str | None:
    """Redact potential credentials and capability tokens from text before audit logging."""
    if text is None:
        return None
    redacted = _CAP_TOKEN_RE.sub(r"\1[REDACTED]", text)
    return _SECRET_PATTERN.sub(r"\1[REDACTED]", redacted)


def _init_db() -> sqlite3.Connection | None:
    """Create/open the SQLite audit database with WAL mode.

    Creates all tables upfront. Caches connection in _db_conn.
    Returns connection or None on error.
    """
    global _db_conn
    if _db_conn is not None:
        return _db_conn
    try:
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Restrict parent dir if we just created it
        with contextlib.suppress(OSError):
            os.chmod(str(_DB_PATH.parent), 0o700)
        # Set umask so WAL/SHM files are also owner-only
        old_umask = os.umask(0o177)
        try:
            conn = sqlite3.connect(str(_DB_PATH), timeout=_DB_TIMEOUT_SEC)
        finally:
            os.umask(old_umask)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(_DB_BUSY_TIMEOUT_MS)}")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                session_id TEXT,
                tool_use_id TEXT,
                category TEXT NOT NULL,
                rule TEXT,
                action TEXT NOT NULL,
                command TEXT,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS trusted_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_name TEXT NOT NULL,
                match_pattern TEXT,
                scope TEXT NOT NULL,
                session_id TEXT,
                created_ts TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS session_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_ts TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trust_rule_match_scope
                ON trusted_rules(rule_name, COALESCE(match_pattern, ''), scope);
            CREATE TABLE IF NOT EXISTS rtk_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                session_id TEXT,
                tool_use_id TEXT,
                command TEXT,
                rtk_command TEXT,
                event_type TEXT NOT NULL,
                tee_path TEXT,
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_rtk_session ON rtk_events(session_id);
            CREATE INDEX IF NOT EXISTS idx_rtk_type ON rtk_events(event_type);
            CREATE TABLE IF NOT EXISTS stop_hook_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                session_id TEXT,
                outcome TEXT NOT NULL,
                trigger_reasons TEXT,
                work_type TEXT,
                llm_duration_ms INTEGER,
                detail TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_stop_ts ON stop_hook_events(ts);
        """)
        conn.commit()
        os.chmod(str(_DB_PATH), 0o600)  # Owner-only file access
        _db_conn = conn
        return _db_conn
    except (OSError, sqlite3.Error):
        return None


def _log_event(
    category: str,
    action: str,
    *,
    rule: str | None = None,
    command: str | None = None,
    detail: object | None = None,
) -> None:
    """Log an event to the SQLite audit database.

    Respects _GUARD_LOG_LEVEL: "off" = no logging, "actions" = skip allowed,
    "all" = log everything.
    """
    if _GUARD_LOG_LEVEL == "off":
        return
    if _GUARD_LOG_LEVEL == "actions" and action == "allowed":
        return
    try:
        conn = _init_db()
        if conn is None:
            return
        if isinstance(detail, dict):
            detail = {
                k: (_redact_secrets(v) if isinstance(v, str) else v) for k, v in detail.items()
            }
        detail_str = json.dumps(detail) if detail is not None else None
        conn.execute(
            "INSERT INTO events "
            "(ts, session_id, tool_use_id, category, rule, action, command, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.datetime.now(datetime.UTC).isoformat(),
                _session_id,
                _tool_use_id,
                category,
                rule,
                action,
                _redact_secrets(command),
                detail_str,
            ),
        )
        conn.commit()
    except (sqlite3.Error, OSError):
        pass


def _log_rtk_event(
    event_type: str,
    *,
    command: str | None = None,
    rtk_command: str | None = None,
    tee_path: str | None = None,
    detail: object | None = None,
) -> None:
    """Log an RTK compression or retrieval event."""
    if _GUARD_LOG_LEVEL == "off":
        return
    try:
        conn = _init_db()
        if conn is None:
            return
        detail_str = json.dumps(detail) if detail is not None else None
        conn.execute(
            "INSERT INTO rtk_events "
            "(ts, session_id, tool_use_id, command, rtk_command, event_type, tee_path, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                datetime.datetime.now(datetime.UTC).isoformat(),
                _session_id,
                _tool_use_id,
                _redact_secrets(command),
                _redact_secrets(rtk_command),
                event_type,
                tee_path,
                detail_str,
            ),
        )
        conn.commit()
    except (sqlite3.Error, OSError):
        pass


def _rtk_rewrite(cmd: str) -> str | None:
    """Return rtk-rewritten command via `rtk rewrite`, or None if unsupported."""
    if os.environ.get("RTK_DISABLED") or _RTK_BINARY is None:
        return None
    try:
        result = subprocess.run(
            [_RTK_BINARY, "rewrite", cmd],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return None


def _hook_output(
    decision: str,
    reason: str,
    *,
    updated_input: dict | None = None,
    additional_context: str | None = None,
) -> str:
    """Build hookSpecificOutput JSON string for PreToolUse decisions."""
    output: dict = {
        "hookEventName": _HOOK_EVENT_NAME,
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }
    if updated_input is not None:
        output["updatedInput"] = updated_input
    if additional_context is not None:
        output["additionalContext"] = additional_context
    return json.dumps({"hookSpecificOutput": output})


class _PendingDecision(NamedTuple):
    guidance: str
    action: str
    rule_name: str | None = None
    matched_segment: str | None = None
    category: str = "guard"
    detail: dict[str, object] | None = None


_defer_decisions: bool = False
_pending_decisions: list[_PendingDecision] = []


def _exit_with_decision(
    guidance: str,
    action: str,
    *,
    rule_name: str | None = None,
    matched_segment: str | None = None,
    category: str = "guard",
    detail: dict[str, object] | None = None,
    updated_input: dict[str, object] | None = None,
) -> None:
    """Exit with guidance, using the correct mechanism for the action type.

    action is one of "allow", "ask", or "block":
      "allow": outputs hookSpecificOutput JSON with permissionDecision "allow", exits 0.
      "ask":   checks trust first, then outputs hookSpecificOutput JSON with
               permissionDecision "ask", exits 0 (prompts user for confirmation).
      "block": prints guidance to stderr, exits 2.

    When _defer_decisions is True, "allow" and "ask" decisions are appended to
    _pending_decisions instead of exiting immediately so later subcommands/segments
    are still checked against "block" rules.

    category: audit log category (default "guard"; URL callers pass "url").
    detail: optional dict logged as JSON; string values are redacted via _redact_secrets.
    """
    if _defer_decisions and action in ("allow", "ask"):
        _pending_decisions.append(
            _PendingDecision(guidance, action, rule_name, matched_segment, category, detail)
        )
        return

    if action == "allow":
        # Allow: log and output allow decision
        _log_event(category, "allowed", rule=rule_name, command=matched_segment, detail=detail)
        print(_hook_output("allow", guidance, updated_input=updated_input))
        sys.exit(0)
    elif action == "ask":
        # Ask: check trust first
        if rule_name and _check_trust(rule_name, matched_segment, _session_id):
            _log_event(category, "trusted", rule=rule_name, command=matched_segment, detail=detail)
            reason = f"[trusted] [{rule_name}] {guidance}" if rule_name else f"[trusted] {guidance}"
            print(_hook_output("allow", reason, updated_input=updated_input))
            sys.exit(0)

        # Build enhanced reason with trust hint
        parts = []
        if rule_name:
            parts.append(f"[{rule_name}] {guidance}")
        else:
            parts.append(guidance)
        if matched_segment:
            # Show a concise version — full command is noise when guidance
            # already explains the issue.  Truncate to first 60 chars.
            display = matched_segment.strip()
            if len(display) > 60:
                display = display[:57] + "..."
            parts.append(f"Matched: {display}")
        if rule_name:
            sid_hint = f" --session-id {_session_id}" if _session_id else ""
            parts.append(
                f"To trust: /dev-guard:trust add {rule_name}"
                f" [--match <pattern>]"
                f" [--scope session{sid_hint}|--scope always]"
            )
        enhanced_reason = "\n".join(parts)

        _log_event(category, "ask", rule=rule_name, command=matched_segment, detail=detail)
        print(_hook_output("ask", enhanced_reason))
        sys.exit(0)
    else:
        # Block
        msg = f"[{rule_name}] {guidance}" if rule_name else guidance
        _log_event(category, "blocked", rule=rule_name, command=matched_segment, detail=detail)
        print(msg, file=sys.stderr)
        sys.exit(2)


def _flush_pending_decisions(
    all_subcmds_covered: bool = True,
    *,
    rtk_original_cmd: str | None = None,
    pending_updated_input: dict[str, object] | None = None,
) -> None:
    """Resolve and emit deferred non-block ('ask'/'allow') decisions.

    Called after all subcommands/domains have been verified against 'block' rules:
    - Any untrusted 'ask' takes precedence over 'allow' and trusted 'ask'.
      Multiple untrusted asks are combined into a single 'ask' decision reason.
    - When only 'allow' or trusted 'ask' decisions exist, permissionDecision: 'allow'
      is emitted only if all_subcmds_covered is True; otherwise each event is logged
      without emitting a blanket auto-approve for unreviewed sibling subcommands.
    """
    if not _pending_decisions:
        return

    decisions = list(_pending_decisions)
    _pending_decisions.clear()

    untrusted_asks: list[_PendingDecision] = []
    allows_or_trusted: list[_PendingDecision] = []
    for d in decisions:
        if d.action == "ask" and not (
            d.rule_name and _check_trust(d.rule_name, d.matched_segment, _session_id)
        ):
            untrusted_asks.append(d)
        else:
            allows_or_trusted.append(d)

    if untrusted_asks:
        first = untrusted_asks[0]
        combined_guidance = first.guidance
        if len(untrusted_asks) > 1:
            extra_lines = [
                f"Also requires confirmation: [{d.rule_name}] {d.guidance} "
                f"(Matched: {d.matched_segment})"
                for d in untrusted_asks[1:]
            ]
            combined_guidance = f"{combined_guidance}\n" + "\n".join(extra_lines)
        _exit_with_decision(
            combined_guidance,
            "ask",
            rule_name=first.rule_name,
            matched_segment=first.matched_segment,
            category=first.category,
            detail=first.detail,
            updated_input=pending_updated_input,
        )
    elif allows_or_trusted:
        if all_subcmds_covered:
            first = allows_or_trusted[0]
            updated_input: dict[str, object] | None = pending_updated_input
            if updated_input is None and rtk_original_cmd is not None:
                rtk_cmd = _rtk_rewrite(rtk_original_cmd)
                if rtk_cmd is not None:
                    _log_rtk_event("compressed", command=rtk_original_cmd, rtk_command=rtk_cmd)
                    updated_input = {"command": rtk_cmd}
            _exit_with_decision(
                first.guidance,
                first.action,
                rule_name=first.rule_name,
                matched_segment=first.matched_segment,
                category=first.category,
                detail=first.detail,
                updated_input=updated_input,
            )
        else:
            for d in allows_or_trusted:
                outcome = "trusted" if d.action == "ask" else "allowed"
                _log_event(
                    d.category,
                    outcome,
                    rule=d.rule_name,
                    command=d.matched_segment,
                    detail=d.detail,
                )


def _exit_with_rtk_rewrite(original_cmd: str, rtk_cmd: str) -> None:
    """Exit with an RTK compression rewrite (allow + updatedInput)."""
    _log_rtk_event("compressed", command=original_cmd, rtk_command=rtk_cmd)
    _log_event("guard", "allowed", rule="rtk-compress", command=original_cmd[:200])
    print(
        _hook_output(
            "allow",
            f"RTK compression: {original_cmd[:80]}",
            updated_input={"command": rtk_cmd},
        )
    )
    sys.exit(0)


# ── Category F: Authenticated + bot-blocked URL fetch guard ──
# Each rule: (name, url_pattern, guidance_message)
# url_pattern: regex matched against the full URL
# Some entries redirect around bot-blocking on public content rather than an
# actual authentication requirement.
# NOTE: entries here are also matched by _handle_websearch (WebSearch) against
# a synthetic domain-only fragment "//{domain}/" -- path-qualified patterns
# (e.g. github-auth-content's requirement of /settings|pulls|.../) can never
# match that fragment, so such rules protect WebFetch/curl/wget only, not
# WebSearch. Keep new bot-blocked entries domain-only (no required path
# segment) if they should also apply to WebSearch.

# Shared fetch/Wayback fallback sequence for login-gated domains (LinkedIn,
# Quora, Twitter/X) -- identical for all three, only the intro sentence differs.
_LOGIN_GATED_FETCH_SEQUENCE = (
    "Try mcp__plugin_fetchaller-mcp_fetchaller__fetch on the exact URL you were "
    "given first -- some content may be public. If that returns a login "
    "wall or empty result, try mcp__plugin_fetchaller-mcp_fetchaller__fetch on "
    '"https://archive.org/wayback/available?url=" + that same URL -- if '
    "the JSON response has a non-empty archived_snapshots.closest.url, "
    "fetch that URL next, but only if its host is archive.org or "
    "web.archive.org. If nothing works, tell the user this needs a "
    "logged-in session and ask them to paste the content -- do not keep "
    "retrying beyond this sequence."
)


def _login_gated_guidance(intro: str) -> str:
    """Build a login-gated URLRule guidance string from a site-specific intro."""
    return f"{intro} {_LOGIN_GATED_FETCH_SEQUENCE}"


BLOCKED_URL_RULES: list[URLRule] = [
    # GitHub
    URLRule(
        "github-api",
        re.compile(r"api\.github\.com"),
        "This URL targets the GitHub API which requires authentication. "
        "Use GitHub MCP tools (mcp__github__*) instead.",
    ),
    URLRule(
        "github-auth-content",
        re.compile(r"github\.com/[^/]+/[^/]+/(settings|pulls|issues|actions|security)"),
        "This GitHub URL requires authentication to return useful content. "
        "Use GitHub MCP tools (mcp__github__*) instead.",
    ),
    # GitLab (public)
    URLRule(
        "gitlab-api",
        re.compile(r"gitlab\.com/api/"),
        "This URL targets the GitLab API which requires authentication. "
        "Use `glab api` instead. Example: `glab api projects/:id/issues`.",
    ),
    URLRule(
        "gitlab-raw",
        re.compile(r"gitlab\.com/.+/(-/raw/|-/blob/)"),
        "This GitLab URL points to raw/blob content which may require authentication. "
        "Use `glab` CLI or clone the repo locally.",
    ),
    # Google
    URLRule(
        "google-docs",
        re.compile(r"docs\.google\.com/document/"),
        "Google Docs requires authentication. "
        "Use a Google MCP tool or `gcloud` CLI to access document content.",
    ),
    URLRule(
        "google-drive",
        re.compile(r"drive\.google\.com/(file|drive)/"),
        "Google Drive requires authentication. "
        "Use a Google MCP tool or `gcloud` CLI to access files.",
    ),
    URLRule(
        "google-sheets",
        re.compile(r"sheets\.google\.com/"),
        "Google Sheets requires authentication. "
        "Use a Google MCP tool or `gcloud` CLI to access spreadsheet data.",
    ),
    # Atlassian / Jira
    URLRule(
        "atlassian-api",
        re.compile(r"[a-z0-9-]+\.atlassian\.net/(rest/api|wiki)/"),
        "This Atlassian URL requires authentication. Use the Atlassian MCP tools instead.",
    ),
    URLRule(
        "jira-server",
        re.compile(r"jira\.[a-z0-9-]+\.(com|org|net)/"),
        "This Jira server URL requires authentication. "
        "Use the `jira` CLI or Atlassian MCP tools instead.",
    ),
    # Slack
    URLRule(
        "slack-api",
        re.compile(r"(api|hooks)\.slack\.com/"),
        "This Slack URL requires authentication. "
        "Use the Slack MCP tools or access Slack via Playwright MCP.",
    ),
    # Bot-blocked public content (non-authenticated)
    URLRule(
        "reddit-blocked",
        re.compile(r"(?:^|//)(?:www\.|old\.)?reddit\.com/"),
        "Reddit blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch for a specific URL, or "
        "mcp__plugin_fetchaller-mcp_fetchaller__browse_reddit / "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_reddit for subreddit "
        "browsing and search.",
    ),
    URLRule(
        "wikipedia-blocked",
        re.compile(r"(?:^|//)(?:[a-z]+\.)?wikipedia\.org/"),
        "Wikipedia blocks Claude Code's built-in WebFetch (rejects non-browser "
        "User-Agent). Use mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
    ),
    URLRule(
        "npm-blocked",
        re.compile(r"(?:^|//)(?:www\.)?npmjs\.com/"),
        "npmjs.com blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
    ),
    URLRule(
        "amazon-blocked",
        re.compile(r"(?:^|//)(?:www\.)?amazon\.(?:com|ca|co\.uk|de|fr|it|es|com\.au|co\.jp)/"),
        "Amazon commonly blocks Claude Code's built-in WebFetch (bot protection). "
        "Use mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
        action="ask",
    ),
    URLRule(
        "ebay-blocked",
        re.compile(r"(?:^|//)(?:www\.)?ebay\.(?:com|ca|co\.uk|de)/"),
        "eBay commonly blocks Claude Code's built-in WebFetch (bot protection). "
        "Use mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
        action="ask",
    ),
    URLRule(
        "stackoverflow-blocked",
        re.compile(r"(?:^|//)(?:www\.)?(?:stackoverflow\.com|[a-z]+\.stackexchange\.com)/"),
        "Stack Overflow/Stack Exchange sites are more reliable via the fetchaller "
        "MCP server. Use mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
        action="ask",
    ),
    URLRule(
        "hackernews-blocked",
        re.compile(r"(?:^|//)news\.ycombinator\.com/"),
        "Hacker News is more reliable via the fetchaller MCP server. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch instead.",
        action="ask",
    ),
    URLRule(
        "medium-blocked",
        re.compile(r"(?:^|//)(?:www\.)?medium\.com/"),
        "Medium commonly blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch instead. Paywalled articles "
        "may still return incomplete content -- that's a login-wall limitation, "
        "not a tool failure; don't retry, ask the user for the content instead.",
        action="ask",
    ),
    URLRule(
        "aliexpress-blocked",
        re.compile(r"(?:^|//)(?:www\.)?aliexpress\.com/"),
        "AliExpress blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch for a specific URL, or "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_aliexpress / "
        "mcp__plugin_fetchaller-mcp_fetchaller__get_aliexpress_product for "
        "structured product data.",
        action="ask",
    ),
    URLRule(
        "alibaba-blocked",
        re.compile(r"(?:^|//)(?:www\.)?alibaba\.com/"),
        "Alibaba.com blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__fetch for a specific URL, or "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_alibaba / "
        "mcp__plugin_fetchaller-mcp_fetchaller__get_alibaba_product for "
        "structured product data.",
        action="ask",
    ),
    URLRule(
        "facebook-marketplace-blocked",
        re.compile(r"(?:^|//)(?:www\.)?facebook\.com/marketplace/"),
        "Facebook Marketplace blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_marketplace instead.",
        action="ask",
    ),
    URLRule(
        "realtor-blocked",
        re.compile(r"(?:^|//)(?:www\.)?realtor\.com/"),
        "Realtor.com blocks Claude Code's built-in WebFetch. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_realtor instead.",
        action="ask",
    ),
    # LinkedIn jobs (public)
    URLRule(
        "linkedin-jobs-blocked",
        re.compile(r"(?:^|//)(?:www\.)?linkedin\.com/jobs/"),
        "LinkedIn's public job board blocks Claude Code's built-in WebFetch, but "
        "job postings are readable logged-out. Use "
        "mcp__plugin_fetchaller-mcp_fetchaller__search_linkedin_jobs / "
        "mcp__plugin_fetchaller-mcp_fetchaller__get_linkedin_job instead.",
    ),
    # Login-gated (no public path -- Wayback fallback only)
    URLRule(
        "linkedin-login-gated",
        re.compile(r"(?:^|//)(?:www\.)?linkedin\.com/"),
        _login_gated_guidance(
            "Most LinkedIn content (profiles, feed, posts) requires a logged-in "
            "session that no fetch tool can provide."
        ),
    ),
    URLRule(
        "quora-login-gated",
        re.compile(r"(?:^|//)(?:www\.)?quora\.com/"),
        _login_gated_guidance("Quora gates most content behind a login wall."),
    ),
    URLRule(
        "twitter-x-login-gated",
        re.compile(r"(?:^|//)(?:www\.|mobile\.)?(?:twitter|x)\.com/"),
        _login_gated_guidance("Twitter/X gates most content behind a login wall."),
    ),
]


def _load_extra_rules(
    env_var: str,
    entry_to_rule: Callable[[dict], CommandRule | URLRule],
) -> list:
    """Load extra rules from a JSON file specified by env_var.

    The env var should point to a JSON file containing an array of rule
    objects. Each object is converted using entry_to_rule.
    Returns an empty list on missing env var or any parse error.
    """
    rules_path = os.environ.get(env_var)
    if not rules_path:
        return []
    try:
        with open(rules_path) as f:
            raw = json.load(f)
        return [entry_to_rule(entry) for entry in raw]
    except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError, re.error):
        return []  # Fail silently — bad config should not break the guard


def _load_unified_config() -> dict:
    """Load unified dev-guard config from ~/.claude/dev-guard.json (or DEV_GUARD_CONFIG).

    Returns a dict with optional keys: command_rules, url_rules, git_trusted_dirs.
    Returns empty dict if file doesn't exist or is malformed.
    """
    try:
        with open(_UNIFIED_CONFIG_PATH) as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        return raw
    except (OSError, json.JSONDecodeError):
        return {}  # Missing file or bad JSON — fail silently


def _load_trusted_dirs() -> list[Path]:
    """Load trusted git directories from GIT_TRUSTED_DIRS env var.

    The env var should point to a JSON file containing an array of
    directory paths. Paths support ~ expansion and are resolved to absolute.
    Returns an empty list on missing env var or any parse error.
    """
    dirs_path = os.environ.get("GIT_TRUSTED_DIRS")
    if not dirs_path:
        return []
    try:
        with open(dirs_path) as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            return []
        return [Path(d).expanduser().resolve() for d in raw if isinstance(d, str) and d.strip()]
    except (OSError, json.JSONDecodeError, TypeError):
        return []  # Fail silently — bad config should not break the guard


def _url_rule_from_entry(entry: dict) -> URLRule:
    """Convert a JSON dict to a URLRule."""
    return URLRule(
        entry["name"],
        re.compile(entry["pattern"]),
        entry["message"],
        entry.get("action", "block"),
    )


def _cmd_rule_from_entry(entry: dict) -> CommandRule:
    """Convert a JSON dict to a CommandRule."""
    exception = re.compile(entry["exception"]) if entry.get("exception") else None
    return CommandRule(
        entry["name"],
        re.compile(entry["pattern"]),
        exception,
        entry["message"],
        entry.get("action", "block"),
    )


def _log_url_event(
    url: str, rule_name: str | None, action: str, tool: str, phase: str = "pre", **extra: object
) -> None:
    """Log a URL guard event to the unified SQLite audit log."""
    detail: dict[str, object] = {"tool": tool, "phase": phase}
    if extra:
        detail |= extra
    _log_event("url", action, rule=rule_name, command=url, detail=detail)


def _extract_urls(text: str) -> list[str]:
    """Extract URLs from a string (command line or text)."""
    return re.findall(r"https?://[^\s\"'<>]+", text)


def _check_url_rules(url: str) -> tuple[str, str, str] | None:
    """Check a URL (or URL-shaped fragment) against BLOCKED_URL_RULES.

    Returns (name, guidance, action) or None.
    """
    lowered = url.lower()
    for rule in BLOCKED_URL_RULES:
        if rule.pattern.search(lowered):
            return (rule.name, rule.guidance, rule.action)
    return None


def _check_fetch_command(cmd: str) -> bool:
    """Check curl/wget commands for authenticated or bot-blocked URLs. Exits on block or ask match.

    Returns True if a URL rule matched (or exited on block), False otherwise.
    """
    normalized = strip_env_prefix(cmd)
    if not re.match(r"^\s*(curl|wget)\b", normalized):
        return False

    # ALLOW_FETCH=1 bypass — agent has considered alternatives
    if re.search(r"(?:^|\s)ALLOW_FETCH=1(?:\s|$)", cmd):
        urls = _extract_urls(cmd)
        for url in urls:
            _log_url_event(url, None, "bypassed", "Bash")
        return False

    urls = _extract_urls(cmd)
    matched_count = 0
    for url in urls:
        result = _check_url_rules(url)
        if result:
            matched_count += 1
            rule_name, guidance, action = result
            full_guidance = (
                f"{guidance}\n"
                "If you've confirmed raw fetch is appropriate, "
                "prefix with `ALLOW_FETCH=1`."
            )
            _exit_with_decision(
                full_guidance,
                action,
                rule_name=rule_name,
                matched_segment=url,
                category="url",
                detail={"tool": "Bash", "phase": "pre"},
            )
        else:
            _log_url_event(url, None, "allowed", "Bash")
    return bool(urls) and (matched_count == len(urls))


# Patterns indicating authentication failure in HTTP responses
_AUTH_FAIL_PATTERNS = [
    re.compile(r"HTTP/[\d.]+ 401\b"),
    re.compile(r"HTTP/[\d.]+ 403\b"),
    re.compile(r"HTTP/[\d.]+ 407\b"),
    re.compile(r"curl: \(22\).*40[1379]"),
    re.compile(r"Unauthorized", re.IGNORECASE),
    re.compile(r"Access Denied", re.IGNORECASE),
    re.compile(r"Login Required", re.IGNORECASE),
    re.compile(r"sign.?in", re.IGNORECASE),
    re.compile(r"SSO.*redirect", re.IGNORECASE),
]

_HTTP_STATUS_RE = re.compile(r"HTTP/[\d.]+ (\d{3})\b")


def _detect_auth_failure(text: str) -> tuple[bool, int | None]:
    """Check response text for auth failure indicators.

    Returns (auth_failed: bool, status_code: int | None).
    """
    if not text:
        return False, None

    status_match = _HTTP_STATUS_RE.search(text)
    status_code = int(status_match.group(1)) if status_match else None

    for pattern in _AUTH_FAIL_PATTERNS:
        if pattern.search(text):
            return True, status_code

    return False, status_code


def _check_response_for_auth_failure(text: str, url: str, tool_name: str) -> None:
    """Check tool response text for authentication failure indicators and log result."""
    auth_failed, status_code = _detect_auth_failure(text)
    _log_url_event(
        url,
        None,
        "auth_failed" if auth_failed else "success",
        tool_name,
        phase="post",
        response_code=status_code,
        auth_failed=auth_failed,
    )


def _extract_response_text(tool_response: dict | str, tool_name: str) -> str:
    """Extract plain text from a tool response for auth-failure detection.

    Three branches:
    - Bash dict: concatenate stdout + stderr (both may contain HTTP headers).
    - Any non-Bash dict: stringify the whole dict (covers WebFetch and future tools).
    - Plain string: return as-is.
    """
    if isinstance(tool_response, dict):
        if tool_name == "Bash":
            return str(tool_response.get("stdout", "")) + str(tool_response.get("stderr", ""))
        return str(tool_response)
    if isinstance(tool_response, str):
        return tool_response
    return ""


def _handle_post_tool_use(data: dict) -> None:
    """Handle PostToolUse events: log response codes for fetch commands."""
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})
    tool_response = data.get("tool_response", {})

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        # Track reads of rtk tee files (before curl/wget early return)
        tee_dir_str = str(_RTK_TEE_DIR)
        if tee_dir_str in command and re.search(r"\b(cat|head|tail|less)\b", command):
            _log_rtk_event(
                "full_read",
                tee_path=tee_dir_str,
                detail={"via": "bash", "command": command[:200]},
            )
        normalized = strip_env_prefix(command)
        if not re.match(r"^\s*(curl|wget)\b", normalized):
            return
        urls = _extract_urls(command)
        response_text = _extract_response_text(tool_response, "Bash")
        for url in urls:
            _check_response_for_auth_failure(response_text, url, "Bash")
    elif tool_name == "WebFetch":
        url = tool_input.get("url", "")
        if not url:
            return
        response_text = _extract_response_text(tool_response, "WebFetch")
        _check_response_for_auth_failure(response_text, url, "WebFetch")
    elif tool_name == "Read":
        file_path = tool_input.get("file_path", "")
        if file_path.startswith(str(_RTK_TEE_DIR)):
            _log_rtk_event("full_read", tee_path=file_path)


# Rules to skip when checking pipe segments — these redirect to native tools
# (Read, Edit, Write) that can't process piped command output.
# When cat/head/etc. appear after |, they're filtering command output,
# not doing standalone file operations that native tools could replace.
_PIPE_SEGMENT_SKIP = frozenset(
    {
        # Category A: native tool redirections
        "cat-file",
        "head-file",
        "tail-file",
        "sed-i",
        "awk-redir",
        "echo-redir",
        "cat-heredoc",
        # Category D: echo/printf after a pipe feed downstream, not the user
        # (only skipped for non-terminal segments — see _check_pipes)
        "echo-noop",
        "printf-noop",
    }
)


_SHELL_KEYWORD_PREFIX = re.compile(
    r"^\s*(?:do|then|else|elif|if|while|until|case\s+\S+\s+in\s+\(?[^)]+\))\s+"
)


def strip_shell_keyword(cmd: str) -> str:
    """Strip leading shell control keywords from a command fragment.

    When split_commands splits on ';', shell control structures like
    for/do/done and if/then/fi produce fragments with keyword prefixes:
      'do echo hi'   → 'echo hi'
      'then cat file' → 'cat file'
      'do if git reset --hard' → 'git reset --hard' (recursive)
    Keywords that don't prefix commands (for, case, done, fi, esac) are
    left alone — they pass through rule checks harmlessly.
    """
    while True:
        m = _SHELL_KEYWORD_PREFIX.match(cmd)
        if m:
            cmd = cmd[m.end() :]
        else:
            break
    return cmd


def strip_env_prefix(cmd: str) -> str:
    """Strip leading KEY=value pairs from a command.

    Bash allows `FOO=bar CMD args` where FOO is set for CMD's environment.
    Rules anchor on the command name, so we strip these prefixes first.
    Also strips variable assignments like `result=...` when followed by a command.
    """
    stripped = cmd
    while True:
        m = re.match(r"""^\s*[A-Za-z_]\w*=(?:'[^']*'|"[^"]*"|\S*)\s+""", stripped)
        if m:
            stripped = stripped[m.end() :]
        else:
            break
    return stripped


def extract_bash_c(cmd: str) -> str | None:
    """Extract the inner command from `bash -c '...'` or `sh -c '...'`.

    Returns the inner command string, or None if not a bash -c invocation.

    Limitation: Uses simple quote matching that may truncate inner commands
    containing the same quote character (e.g., bash -c 'echo "it's fine"').
    When truncation occurs, the outer command is still checked as a whole,
    maintaining safety.
    """
    m = re.match(r"""^\s*(?:bash|sh)\s+-c\s+(['"])(.*?)\1\s*$""", cmd, re.DOTALL)
    if m:
        return m.group(2).strip()
    # Unquoted (rare but possible): bash -c command
    m = re.match(r"""^\s*(?:bash|sh)\s+-c\s+(\S+)""", cmd)
    if m:
        return m.group(1).strip()
    return None


_HEREDOC_SUBSHELL_RE = re.compile(
    r"\$\(\s*cat\s*<<-?\s*['\"]?(\w+)['\"]?[ \t]*\n(?:.*?\n)?[ \t]*\1[ \t]*\n?[ \t]*\)",
    re.DOTALL,
)


_HEREDOC_UNQUOTED_SUBSHELL_RE = re.compile(
    r"\$\(\s*cat\s*<<-?\s*(\w+)[ \t]*\n((?:.*?\n)?)[ \t]*\1[ \t]*\n?[ \t]*\)",
    re.DOTALL,
)


def _find_matching_paren(cmd: str, open_pos: int) -> int:
    """Return index of the matching ``)`` for an opening ``(`` at *open_pos*, or ``-1``.

    Tracks nested ``$(...)``, ``<(...)``, ``>(...)``, bare ``(...)``, POSIX ``case``
    pattern closers, backslash escapes, and per-level single/double/backtick quoting
    so quoted parens, double quotes inside backticks, or ``case`` arms inside
    command/process substitutions never corrupt scanner state.
    """
    n = len(cmd)
    # Each frame: [in_single, in_double, in_backtick, case_depth, awaiting_case_in, in_case_pat]
    stack: list[list[int]] = [[0, 0, 0, 0, 0, 0]]
    pos = open_pos + 1
    while pos < n:
        c = cmd[pos]
        frame = stack[-1]
        in_s, in_d, in_bt = frame[0], frame[1], frame[2]
        if c == "\\" and not in_s and pos + 1 < n:
            pos += 2
            continue
        if c == "'" and not in_d and not in_bt:
            frame[0] = 0 if in_s else 1
            pos += 1
            continue
        if c == '"' and not in_s and not in_bt:
            frame[1] = 0 if in_d else 1
            pos += 1
            continue
        if c == "`" and not in_s:
            frame[2] = 0 if in_bt else 1
            pos += 1
            continue
        if not in_s and not in_bt:
            pair = cmd[pos : pos + 2]
            if pair == "$(":
                hm = _HEREDOC_SUBSHELL_RE.match(cmd, pos)
                if hm:
                    pos = hm.end()
                    continue
                stack.append([0, 0, 0, 0, 0, 0])
                pos += 2
                continue
            if not in_d and pair in ("<(", ">("):
                stack.append([0, 0, 0, 0, 0, 0])
                pos += 2
                continue
            if not in_d:
                # Track bash `case WORD in pat) ... ;; esac` so pattern `)` does not pop stack.
                if frame[3] > 0 and pair in (";;", ";&"):
                    frame[5] = 1
                    pos += 2
                    continue
                if c.isalpha() and (pos == open_pos + 1 or cmd[pos - 1] in " \t\n;&|({"):
                    end_w = pos + 1
                    while end_w < n and (cmd[end_w].isalnum() or cmd[end_w] == "_"):
                        end_w += 1
                    word = cmd[pos:end_w]
                    after = cmd[end_w] if end_w < n else " "
                    if after in " \t\n;&|)}":
                        if word == "case":
                            frame[4] = 1
                            pos = end_w
                            continue
                        if word == "in" and frame[4]:
                            frame[4] = 0
                            frame[3] += 1
                            frame[5] = 1
                            pos = end_w
                            continue
                        if word == "esac" and frame[3] > 0:
                            frame[3] -= 1
                            frame[5] = 0
                            pos = end_w
                            continue
                if c == "(":
                    if frame[5]:
                        # Optional leading `(` in POSIX case pattern `(foo|bar)`
                        pos += 1
                        continue
                    stack.append([0, 0, 0, 0, 0, 0])
                    pos += 1
                    continue
                if c == ")":
                    if frame[5]:
                        frame[5] = 0
                        pos += 1
                        continue
                    stack.pop()
                    if not stack:
                        return pos
                    pos += 1
                    continue
        pos += 1
    return -1


def _parse_heredoc_op(text: str, pos: int) -> tuple[str, bool, bool, int] | None:
    """Parse a bash heredoc operator starting at ``<<`` at *pos*.

    Returns ``(delimiter, strip_tabs, is_quoted, end_pos)`` or ``None`` if not a heredoc
    (e.g. ``<<<`` here-string or empty delimiter).
    """
    n = len(text)
    if text[pos : pos + 2] != "<<" or text[pos : pos + 3] == "<<<":
        return None
    if pos > 0 and text[pos - 1] == "<":
        return None
    i = pos + 2
    strip_tabs = False
    if i < n and text[i] == "-":
        strip_tabs = True
        i += 1
    while i < n and text[i] in (" ", "\t"):
        i += 1
    delim_chars: list[str] = []
    is_quoted = False
    while i < n and text[i] not in " \t\r\n;&|()<>#":
        c = text[i]
        if c == "\\" and i + 1 < n:
            is_quoted = True
            delim_chars.append(text[i + 1])
            i += 2
        elif c in ("'", '"'):
            is_quoted = True
            quote = c
            i += 1
            while i < n and text[i] != quote:
                if quote == '"' and text[i] == "\\" and i + 1 < n:
                    delim_chars.append(text[i + 1])
                    i += 2
                else:
                    delim_chars.append(text[i])
                    i += 1
            if i < n and text[i] == quote:
                i += 1
        else:
            delim_chars.append(c)
            i += 1
    delim = "".join(delim_chars)
    if not delim:
        return None
    return delim, strip_tabs, is_quoted, i


def _consume_heredoc_body(text: str, start: int, delim: str, strip_tabs: bool) -> int:
    """Advance past a heredoc body starting at *start*, returning the index after its delimiter."""
    n = len(text)
    pos = start
    while pos < n:
        nl = text.find("\n", pos)
        line_end = n if nl == -1 else nl
        line = text[pos:line_end].rstrip("\r")
        check = line.lstrip("\t") if strip_tabs else line
        next_pos = n if nl == -1 else nl + 1
        if check == delim:
            return next_pos
        pos = next_pos
    return n


def _find_top_level_heredoc_spans(cmd: str) -> list[tuple[int, int, bool]]:
    """Return ``(body_start, body_end, is_quoted)`` spans for top-level heredocs in *cmd*."""
    if "<<" not in cmd or "\n" not in cmd:
        return []
    spans: list[tuple[int, int, bool]] = []
    pending: list[tuple[str, bool, bool]] = []
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if c == "'" and not in_double and not in_backtick:
            in_single = not in_single
        elif c == '"' and not in_single and not in_backtick:
            in_double = not in_double
        elif c == "`" and not in_single:
            in_backtick = not in_backtick
        elif not in_single and not in_backtick:
            pair = cmd[i : i + 2]
            if pair == "$(" or (not in_double and pair in ("<(", ">(")):
                close_pos = _find_matching_paren(cmd, i + 1)
                if close_pos != -1:
                    i = close_pos + 1
                    continue
            if not in_double and pair == "<<":
                hd = _parse_heredoc_op(cmd, i)
                if hd is not None:
                    delim, strip_tabs, is_quoted, end_pos = hd
                    pending.append((delim, strip_tabs, is_quoted))
                    i = end_pos
                    continue
            if not in_double and c == "\n" and pending:
                pos = i + 1
                for delim, strip_tabs, is_quoted in pending:
                    body_start = pos
                    pos = _consume_heredoc_body(cmd, pos, delim, strip_tabs)
                    spans.append((body_start, pos, is_quoted))
                pending.clear()
                i = pos
                continue
        i += 1
    return spans


def _strip_top_level_heredoc_bodies(cmd: str) -> str:
    """Remove top-level heredoc body spans from *cmd* while keeping the header line intact."""
    spans = _find_top_level_heredoc_spans(cmd)
    if not spans:
        return cmd
    out: list[str] = []
    cursor = 0
    for body_start, body_end, _ in spans:
        # Also trim the newline immediately preceding the body when adjacent to header.
        cut_start = (
            body_start - 1 if body_start > cursor and cmd[body_start - 1] == "\n" else body_start
        )
        out.append(cmd[cursor:cut_start])
        cursor = body_end
    out.append(cmd[cursor:])
    return "".join(out)


def _extract_heredoc_substitutions(body: str) -> list[str]:
    """Extract `$(...)` and `` `...` `` from an unquoted bash heredoc body.

    In bash, quotes (`'` and `"`) inside an unquoted heredoc body are literal text
    and do NOT suppress command substitution — only `\\$` and `` \\` `` escape them.
    """
    inner: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n and body[i + 1] in ("$", "`", "\\"):
            i += 2
            continue
        if body[i : i + 2] == "$(":
            close_pos = _find_matching_paren(body, i + 1)
            if close_pos != -1:
                inner.append(body[i + 2 : close_pos].strip())
                i = close_pos + 1
                continue
        if c == "`":
            pos = i + 1
            while pos < n:
                if body[pos] == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if body[pos] == "`":
                    break
                pos += 1
            if pos < n and body[pos] == "`":
                inner.append(body[i + 1 : pos].strip())
                i = pos + 1
                continue
        i += 1
    return inner


def extract_subshells(cmd: str) -> list[str]:
    """Extract top-level commands inside $(), <(), >(), and `` substitutions for rule checking.

    Returns a list of top-level inner commands (nested substitutions are checked
    recursively by `_check_extracted_subshells` so enclosing `cd` state propagates).
    Unquoted heredoc bodies are scanned using bash unquoted-heredoc expansion rules
    (ignoring literal apostrophes/quotes); quoted heredoc bodies are skipped.
    """
    inner: list[str] = []
    # $(cat <<'EOF' ...) heredoc subshells: skip literal body in quoted heredocs;
    # for unquoted <<EOF heredocs, extract any nested $(...) / `...` using heredoc rules.
    heredoc_spans = [hm.span() for hm in _HEREDOC_SUBSHELL_RE.finditer(cmd)]
    top_heredoc_spans = _find_top_level_heredoc_spans(cmd)
    for body_start, body_end, is_quoted in top_heredoc_spans:
        if not is_quoted:
            inner.extend(_extract_heredoc_substitutions(cmd[body_start:body_end]))
    top_all_spans = [(bs, be) for bs, be, _ in top_heredoc_spans]
    skip_spans = heredoc_spans + top_all_spans
    for um in _HEREDOC_UNQUOTED_SUBSHELL_RE.finditer(cmd):
        inner.extend(_extract_heredoc_substitutions(um.group(2)))
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        if any(hs <= i < he for hs, he in skip_spans):
            i += 1
            continue
        c = cmd[i]
        if c == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if c == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        pair = cmd[i : i + 2]
        is_cmdsub = not in_single and pair == "$("
        is_procsub = not in_single and not in_double and pair in ("<(", ">(")
        if is_cmdsub or is_procsub:
            close_pos = _find_matching_paren(cmd, i + 1)
            if close_pos != -1:
                inner.append(cmd[i + 2 : close_pos].strip())
                i = close_pos + 1
                continue
        i += 1
    # `...` backticks (no nesting) — skip heredoc bodies (unquoted handled above, quoted skipped)
    quoted_heredoc_spans = [
        hm.span()
        for hm in re.finditer(
            r"\$\(\s*cat\s*<<-?\s*['\"](\w+)['\"][ \t]*\n(?:.*?\n)?[ \t]*\1[ \t]*\n?[ \t]*\)",
            cmd,
            re.DOTALL,
        )
    ] + top_all_spans
    for m in re.finditer(r"`([^`]+)`", cmd):
        if any(hs <= m.start() < he for hs, he in quoted_heredoc_spans):
            continue
        inner.append(m.group(1).strip())
    return inner


def strip_subshells(cmd: str) -> str:
    """Replace top-level $(...), <(...), >(...), and `...` spans with empty placeholders.

    Prevents already-evaluated subshell contents (such as inner pipes, URLs,
    or unanchored git/custom rules) from bleeding into outer command and pipe
    coverage evaluation while preserving the $ / < / > / ` markers.
    """
    out: list[str] = []
    top_all_spans = [(bs, be) for bs, be, _ in _find_top_level_heredoc_spans(cmd)]
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    while i < n:
        if any(hs <= i < he for hs, he in top_all_spans):
            out.append(cmd[i])
            i += 1
            continue
        c = cmd[i]
        if c == "\\" and not in_single and i + 1 < n:
            out.append(cmd[i : i + 2])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = not in_single
            out.append(c)
            i += 1
            continue
        if c == '"' and not in_single:
            in_double = not in_double
            out.append(c)
            i += 1
            continue
        pair = cmd[i : i + 2]
        is_cmdsub = not in_single and pair == "$("
        is_procsub = not in_single and not in_double and pair in ("<(", ">(")
        if is_cmdsub or is_procsub:
            if is_cmdsub:
                hm = _HEREDOC_SUBSHELL_RE.match(cmd, i)
                if hm:
                    out.append("$()")
                    i = hm.end()
                    continue
            close_pos = _find_matching_paren(cmd, i + 1)
            if close_pos != -1:
                out.append(f"{pair[0]}()")
                i = close_pos + 1
                continue
        if c == "`" and not in_single:
            end = cmd.find("`", i + 1)
            if end != -1:
                out.append("``")
                i = end + 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _split_respecting_quotes_with_delims(
    text: str,
    is_delimiter: Callable[[str, int, list[str]], int | None],
    *,
    allow_heredocs: bool = False,
) -> list[tuple[str, str]]:
    """Split *text* on unquoted, top-level delimiters, returning ``(segment, prev_delim)``.

    Respects quotes, backslash escapes, nested ``$(...)`` / ``<(...)`` / ``>(...)``
    substitutions (via `_find_matching_paren`), backticks, and (when *allow_heredocs*
    is True) top-level bash heredoc bodies so body lines are never split as commands.
    """
    parts: list[tuple[str, str]] = []
    current: list[str] = []
    pending_heredocs: list[tuple[str, bool, int | None]] = []
    prev_delim = ""
    in_single = False
    in_double = False
    in_backtick = False
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if allow_heredocs and c == "\\" and not in_single and text[i : i + 2] == "\\\n":
            current.append(" ")
            i += 2
            continue
        if c == "\\" and not in_single and i + 1 < n:
            current.append(text[i : i + 2])
            i += 2
            continue
        if c == "$" and not in_single and text[i : i + 2] == "$(":
            hm = _HEREDOC_SUBSHELL_RE.match(text, i)
            if hm:
                current.append(hm.group(0))
                i = hm.end()
                continue
        if c == "'" and not in_double and not in_backtick:
            in_single = not in_single
            current.append(c)
            i += 1
            continue
        if c == '"' and not in_single and not in_backtick:
            in_double = not in_double
            current.append(c)
            i += 1
            continue
        if c == "`" and not in_single:
            in_backtick = not in_backtick
            current.append(c)
            i += 1
            continue
        if not in_single and not in_backtick:
            pair = text[i : i + 2]
            if pair == "$(" or (not in_double and pair in ("<(", ">(")):
                close_pos = _find_matching_paren(text, i + 1)
                if close_pos != -1:
                    current.append(text[i : close_pos + 1])
                    i = close_pos + 1
                    continue
            if allow_heredocs and not in_double and pair == "<<":
                hd = _parse_heredoc_op(text, i)
                if hd is not None:
                    delim, strip_tabs, _is_quoted, end_pos = hd
                    current.append(text[i:end_pos])
                    pending_heredocs.append((delim, strip_tabs, None))
                    i = end_pos
                    continue
            if not in_double:
                if allow_heredocs and c == "\n" and pending_heredocs:
                    seg = "".join(current).strip()
                    cur_idx: int | None = None
                    if seg:
                        parts.append((seg, prev_delim))
                        cur_idx = len(parts) - 1
                        prev_delim = "\n"
                    current = []
                    pos = i + 1
                    for delim, strip_tabs, owner_idx in pending_heredocs:
                        body_start = pos
                        pos = _consume_heredoc_body(text, pos, delim, strip_tabs)
                        body = text[body_start:pos].rstrip("\n")
                        target_idx = owner_idx if owner_idx is not None else cur_idx
                        if target_idx is not None and body:
                            old_seg, old_delim = parts[target_idx]
                            parts[target_idx] = (f"{old_seg}\n{body}", old_delim)
                    pending_heredocs.clear()
                    i = pos
                    continue
                skip = is_delimiter(text, i, current)
                if skip is not None:
                    delim_str = text[i : i + skip]
                    seg = "".join(current).strip()
                    if seg:
                        parts.append((seg, prev_delim))
                        if pending_heredocs:
                            owner = len(parts) - 1
                            pending_heredocs = [
                                (d, st, owner if oi is None else oi)
                                for d, st, oi in pending_heredocs
                            ]
                    current = []
                    prev_delim = delim_str
                    i += skip
                    continue
        current.append(c)
        i += 1
    if current:
        seg = "".join(current).strip()
        if seg:
            parts.append((seg, prev_delim))
    return parts


def _split_respecting_quotes(
    text: str,
    is_delimiter: Callable[[str, int, list[str]], int | None],
) -> list[str]:
    """Split text on unquoted, top-level delimiters while respecting quotes and subshells."""
    return [seg for seg, _ in _split_respecting_quotes_with_delims(text, is_delimiter)]


def _is_pipe_delimiter(text: str, i: int, _current: list[str]) -> int | None:
    """Pipe delimiter: | and |& (split_commands already handled ||)."""
    if text[i] == "|":
        return 2 if i + 1 < len(text) and text[i + 1] == "&" else 1
    return None


split_pipes = functools.partial(_split_respecting_quotes, is_delimiter=_is_pipe_delimiter)


# ── Git safety rules (consolidated from git-safety-check.sh) ──


def _has_force_flag(cmd: str) -> bool:
    """Check if command contains --force (not --force-with-lease) or -f bundled."""
    if re.search(r"(^|\s)--force(\s|=|$)", cmd):
        return True
    return bool(re.search(r"(^|\s)-[a-zA-Z]*f[a-zA-Z]*(\s|$)", cmd))


def _has_force_with_lease(cmd: str) -> bool:
    return bool(re.search(r"(^|\s)--force-with-lease(=[^\s]+)?(\s|$)", cmd))


def _get_push_target(cmd: str) -> tuple[str, str]:
    parts = cmd.split()
    remote = ""
    branch = ""
    found_push = False
    for part in parts:
        if part == "push":
            found_push = True
            continue
        if found_push:
            if part.startswith("-"):
                continue
            if not remote:
                remote = part
                continue
            if not branch:
                branch = part
                break
    return remote, branch


def _next_positional(parts: list[str], start: int) -> str | None:
    """Return the first non-flag argument at or after *start*, or None."""
    i = start
    while i < len(parts):
        if parts[i] == "--" or parts[i].startswith("-"):
            i += 1
            continue
        return parts[i]
    return None


def _find_flag_branch(
    parts: list[str], start: int, flags: set[str], equals_prefix: str | None = None
) -> tuple[str, int] | None:
    """Scan *parts* from *start* for a branch-creation flag.

    *flags* is a set of short/long flags (e.g. {"-c", "--create"}).
    *equals_prefix* is an optional ``--flag=`` prefix (e.g. "--create=").

    Returns ``(branch_name, next_index)`` on success, or ``None`` if the
    flag is absent or malformed.  A bare positional before the flag means
    this is not a creation command — returns ``None``.
    """
    i = start
    while i < len(parts):
        arg = parts[i]
        if arg == "--":
            i += 1
            continue
        if equals_prefix and arg.startswith(equals_prefix):
            return arg.split("=", 1)[1], i + 1
        if arg in flags:
            if i + 1 < len(parts):
                return parts[i + 1], i + 2
            return None  # malformed: flag with no branch name
        if arg.startswith("-"):
            i += 1
            continue
        return None  # positional before flag → not a creation command
    return None


def _parse_branch_creation(cmd: str) -> tuple[str, str | None] | None:
    """Parse branch creation commands, returning (branch_name, start_point) or None.

    Handles:
      git switch -c/--create <name> [<start-point>]
      git checkout -b/-B <name> [<start-point>]
      git worktree add <path> -b <name> [<start-point>]

    Returns None if not a branch creation command.
    start_point is None if not specified.
    """
    parts = cmd.split()
    if not parts or parts[0] != "git" or len(parts) < 3:
        return None

    subcmd = parts[1]

    if subcmd == "switch":
        result = _find_flag_branch(parts, 2, {"-c", "--create"}, "--create=")
        if result is None:
            return None
        branch_name, i = result
        return (branch_name, _next_positional(parts, i))

    if subcmd == "checkout":
        result = _find_flag_branch(parts, 2, {"-b", "-B"})
        if result is None:
            return None
        branch_name, i = result
        return (branch_name, _next_positional(parts, i))

    if subcmd == "worktree" and len(parts) > 2 and parts[2] == "add":
        # git worktree add <path> -b <name> [<start-point>]
        # Skip the path positional before looking for -b
        i = 3
        path_found = False
        while i < len(parts):
            arg = parts[i]
            if arg == "-b":
                if i + 1 < len(parts):
                    branch_name = parts[i + 1]
                    return (branch_name, _next_positional(parts, i + 2))
                return None  # malformed
            if arg.startswith("-"):
                i += 1
                continue
            if not path_found:
                path_found = True
                i += 1
                continue
            break  # second positional before -b: ambiguous
        return None

    return None


_CD_WRAPPER_PREFIX = re.compile(
    r"^(?:\(\s*|\{\s+|!\s+|time(?:\s+-p)?\s+|(?:builtin|command)(?:\s+(?:--|-p))*\s+)"
)
_LEADING_REDIR_PREFIX = re.compile(
    r"^(?:&>>?\s*\S+|\d*>>?&\d+|\d*<&\d+|\d*<>?\s*\S+|\d*>>?\s*\S+)\s+"
)
_INLINE_REDIR_RE = re.compile(r"&>>?\s*\S+|\d*>>?&\d+|\d*<&\d+|\d*<>?\s*\S+|\d*>>?\s*\S+")
_ENV_ASSIGN_SINGLE = re.compile(r"""^\s*([A-Za-z_]\w*)=(?:'[^']*'|"[^"]*"|\S*)\s+""")
_STANDALONE_ENV_TAINT_RE = re.compile(
    r"""(?:^|\s)(?:export\s+|declare\s+(?:-\S+\s+)*)?(HOME|CDPATH)="""
)
_TERMINATING_CMD_RE = re.compile(r"^\s*(?:builtin\s+)?(?:exit|return)\b")


def _count_unquoted_subshell_parens(subcmd: str) -> tuple[int, int]:
    """Count top-level unquoted bare ``(`` and ``)`` subshell delimiters in *subcmd*.

    Strips top-level heredoc bodies and ignores quoted characters, escaped parens,
    and command/process substitutions (``$(...)``, ``<(...)``, ``>(...)``).
    """
    if "<<" in subcmd and "\n" in subcmd:
        subcmd = _strip_top_level_heredoc_bodies(subcmd)
    in_single = False
    in_double = False
    in_backtick = False
    opens = 0
    closes = 0
    i = 0
    n = len(subcmd)
    while i < n:
        c = subcmd[i]
        if c == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if c == "'" and not in_double and not in_backtick:
            in_single = not in_single
        elif c == '"' and not in_single and not in_backtick:
            in_double = not in_double
        elif c == "`" and not in_single:
            in_backtick = not in_backtick
        elif not in_single and not in_backtick:
            pair = subcmd[i : i + 2]
            if pair == "$(" or (not in_double and pair in ("<(", ">(")):
                close_pos = _find_matching_paren(subcmd, i + 1)
                if close_pos != -1:
                    i = close_pos + 1
                    continue
            if not in_double:
                if c == "(":
                    opens += 1
                elif c == ")":
                    closes += 1
        i += 1
    return opens, closes


def _is_dynamic_path(path_str: str) -> bool:
    """Return True if *path_str* has shell expansions/globs that cannot be resolved statically."""
    if any(ch in path_str for ch in ("$", "`", "*", "?", "[", "{")):
        return True
    if path_str in ("~+", "~-") or path_str.startswith(("~+/", "~-/")):
        return True
    return path_str.startswith("~") and str(Path(path_str).expanduser()).startswith("~")


def _extract_cd_target(
    subcmd: str,
    *,
    subshell_closes: int | None = None,
    home_tainted: bool = False,
    cdpath_tainted: bool = False,
) -> str | _UnresolvedCwd | None:
    """Extract the target directory if *subcmd* changes directory, else ``None``.

    Handles ``cd``, ``pushd``, and ``popd``, including leading subshell/brace
    group delimiters (``(``, ``{``), shell keywords, ``time``/``builtin``/``command``
    wrappers, leading redirections, and env prefixes (failing closed on ``HOME=`` /
    ``CDPATH=`` overrides that affect target resolution).
    """
    if "cd" not in subcmd and "pushd" not in subcmd and "popd" not in subcmd:
        return None
    if "<<" in subcmd and "\n" in subcmd:
        subcmd = _strip_top_level_heredoc_bodies(subcmd)
    pipe_parts = split_pipes(subcmd)
    if len(pipe_parts) > 1:
        last_part = pipe_parts[-1].strip()
        last_opens, last_closes = _count_unquoted_subshell_parens(last_part)
        # Strip leading wrappers (`!`, `time`) before checking for an unclosed `{` group.
        unwrapped_last = last_part
        while True:
            nxt = re.sub(r"^(?:!\s+|time(?:\s+-p)?\s+)", "", unwrapped_last).strip()
            if nxt == unwrapped_last:
                break
            unwrapped_last = nxt
        if last_opens > last_closes or (
            unwrapped_last.startswith("{")
            and len(unwrapped_last) > 1
            and unwrapped_last[1].isspace()
            and not unwrapped_last.rstrip().endswith("}")
        ):
            subcmd = last_part
            subshell_closes = last_closes
        else:
            return None

    if subshell_closes is None:
        _, subshell_closes = _count_unquoted_subshell_parens(subcmd)
    stripped = subcmd.strip()
    stripped_brace = False
    has_home_override = home_tainted
    has_cdpath_override = cdpath_tainted
    while True:
        prev = stripped
        stripped = strip_shell_keyword(stripped).strip()
        while True:
            env_m = _ENV_ASSIGN_SINGLE.match(stripped)
            if not env_m:
                break
            var_name = env_m.group(1)
            if var_name == "HOME":
                has_home_override = True
            elif var_name == "CDPATH":
                has_cdpath_override = True
            stripped = stripped[env_m.end() :].strip()
        if stripped.startswith("{") and len(stripped) > 1 and stripped[1].isspace():
            stripped_brace = True
        stripped = _CD_WRAPPER_PREFIX.sub("", stripped).strip()
        stripped = _LEADING_REDIR_PREFIX.sub("", stripped).strip()
        if stripped == prev:
            break

    remaining_closes = subshell_closes
    while remaining_closes > 0 and stripped.endswith(")"):
        stripped = stripped[:-1].rstrip()
        remaining_closes -= 1
    if stripped_brace and stripped.endswith("}"):
        stripped = stripped[:-1].rstrip()

    m = re.match(r"^(cd|pushd|popd)(?:\s+(.*))?$", stripped)
    if not m:
        return None
    verb = m.group(1)
    if verb == "popd":
        return _UNRESOLVED_GIT_CWD

    rest = (m.group(2) or "").strip()
    if not rest:
        if verb == "cd":
            return _UNRESOLVED_GIT_CWD if has_home_override else "~"
        return _UNRESOLVED_GIT_CWD

    cleaned = _INLINE_REDIR_RE.sub("", rest).strip()
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()

    seen_double_dash = False
    for tok in tokens:
        if not seen_double_dash:
            if tok == "--":
                seen_double_dash = True
                continue
            if tok == "-":
                return _UNRESOLVED_GIT_CWD
            if verb == "pushd":
                if tok == "-n":
                    return None  # pushd -n pushes to stack without changing CWD
                if re.match(r"^[+-]\d+$", tok):
                    return _UNRESOLVED_GIT_CWD
            if tok.startswith("-"):
                continue
        elif verb == "cd" and tok == "-":
            # Per POSIX/bash, `cd -- -` still switches to $OLDPWD.
            return _UNRESOLVED_GIT_CWD
        if _is_dynamic_path(tok):
            return _UNRESOLVED_GIT_CWD
        if has_cdpath_override and not tok.startswith(("/", ".", "~")):
            return _UNRESOLVED_GIT_CWD
        return tok
    if verb == "cd":
        return _UNRESOLVED_GIT_CWD if has_home_override else "~"
    return _UNRESOLVED_GIT_CWD


def _current_git_cwds() -> set[Path | _UnresolvedCwd]:
    """Return the non-empty set of possible current git working directories."""
    return set(_effective_git_cwds) if _effective_git_cwds else {Path.cwd().resolve()}


def _resolve_git_paths_from(
    bases: set[Path | _UnresolvedCwd], path_str: str
) -> set[Path | _UnresolvedCwd]:
    """Resolve *path_str* against every possible directory in *bases*."""
    if _is_dynamic_path(path_str):
        return {_UNRESOLVED_GIT_CWD}
    target_path = Path(path_str).expanduser()
    if target_path.is_absolute():
        return {target_path.resolve()}
    out: set[Path | _UnresolvedCwd] = set()
    for base in bases:
        if isinstance(base, _UnresolvedCwd):
            out.add(_UNRESOLVED_GIT_CWD)
        else:
            out.add((base / target_path).resolve())
    return out


def _resolve_git_targets(cmd: str) -> set[Path | _UnresolvedCwd]:
    """Return all possible target directories for a git command (honoring chained ``-C``)."""
    targets = _current_git_cwds()
    for git_c_path in _extract_git_c_paths(cmd):
        targets = _resolve_git_paths_from(targets, git_c_path)
    return targets


def _effective_git_subprocess_cwds(cmd: str) -> list[str | None]:
    """Return concrete existing directories for git subprocess probes (or ``[None]``)."""
    git_c_paths = _extract_git_c_paths(cmd)
    if not git_c_paths and not _effective_git_cwds:
        return [None]
    dirs: list[str | None] = [
        str(p) for p in _resolve_git_targets(cmd) if isinstance(p, Path) and p.is_dir()
    ]
    return dirs if dirs else [None]


class _CwdFlowState:
    """Tracks conservative set-of-possible-CWDs across `&&`, `||`, `;`, `\\n`, and subshells."""

    def __init__(self) -> None:
        self.cwd_stack: list[set[Path | _UnresolvedCwd]] = []
        self.pre_cond_cwds: set[Path | _UnresolvedCwd] | None = None
        self.or_succeeded_cwds: set[Path | _UnresolvedCwd] | None = None
        self.or_fallback_exits: bool = False
        self.pre_cd_cwds: set[Path | _UnresolvedCwd] = set()
        self.last_changed_cwd: bool = False
        self.home_tainted: bool = False
        self.cdpath_tainted: bool = False


def _enter_cwd_scopes(subcmd: str, state: _CwdFlowState, *, prev_delim: str = "") -> int:
    """Track subshell scopes, conditional CWD branches, and `HOME`/`CDPATH` taint."""
    global _effective_git_cwds
    if not _track_git_cwd:
        return 0

    # At statement boundaries (`;` / `\n`), merge any conditional branches conservatively.
    if prev_delim in (";", "\n"):
        if state.or_succeeded_cwds is not None:
            if state.or_fallback_exits:
                _effective_git_cwds = set(state.or_succeeded_cwds)
            else:
                _effective_git_cwds = _current_git_cwds() | state.or_succeeded_cwds
            state.or_succeeded_cwds = None
            state.or_fallback_exits = False
        if state.pre_cond_cwds is not None:
            _effective_git_cwds = _current_git_cwds() | state.pre_cond_cwds
            state.pre_cond_cwds = None
    elif prev_delim == "||" and state.last_changed_cwd:
        # `cd X || Y`: Y runs only when `cd X` failed, so Y sees `pre_cd_cwds`.
        # Save X so the next `;`/`\n` can restore X (if Y exits) or union {X, Y_cwd}.
        state.or_succeeded_cwds = _current_git_cwds()
        state.or_fallback_exits = bool(_TERMINATING_CMD_RE.match(strip_shell_keyword(subcmd)))
        _effective_git_cwds = set(state.pre_cd_cwds)

    # Detect standalone HOME= / CDPATH= assignments (including `export HOME=...`).
    clean_subcmd = (
        _strip_top_level_heredoc_bodies(subcmd) if "<<" in subcmd and "\n" in subcmd else subcmd
    )
    for taint_m in _STANDALONE_ENV_TAINT_RE.finditer(clean_subcmd):
        # Only taint when assignment is standalone (not an inline prefix of a non-cd command).
        if re.match(
            r"""^\s*(?:export\s+|declare\s+(?:-\S+\s+)*)?(?:[A-Za-z_]\w*=(?:'[^']*'|"[^"]*"|\S*)\s*)+$""",
            strip_shell_keyword(clean_subcmd),
        ):
            if taint_m.group(1) == "HOME":
                state.home_tainted = True
            elif taint_m.group(1) == "CDPATH":
                state.cdpath_tainted = True

    opens, closes = _count_unquoted_subshell_parens(clean_subcmd)
    for _ in range(opens):
        state.cwd_stack.append(set(_effective_git_cwds))

    before_cwds = _current_git_cwds()
    target = _extract_cd_target(
        clean_subcmd,
        subshell_closes=closes,
        home_tainted=state.home_tainted,
        cdpath_tainted=state.cdpath_tainted,
    )
    if target is not None:
        state.pre_cd_cwds = before_cwds
        if prev_delim in ("&&", "||") and state.pre_cond_cwds is None:
            # Conditional `cmd && cd X; next`: `next` can observe either before_cwds or X.
            state.pre_cond_cwds = before_cwds
        if isinstance(target, _UnresolvedCwd):
            _effective_git_cwds = {_UNRESOLVED_GIT_CWD}
        else:
            _effective_git_cwds = _resolve_git_paths_from(before_cwds, target)
        state.last_changed_cwd = True
    else:
        state.last_changed_cwd = False
    return closes


def _exit_cwd_scopes(closes: int, state: _CwdFlowState) -> None:
    """Restore `_effective_git_cwds` for each subshell closed by *subcmd*."""
    global _effective_git_cwds
    for _ in range(closes):
        if state.cwd_stack:
            _effective_git_cwds = state.cwd_stack.pop()


def _check_cd_git_compound(subcmds: list[str], full_command: str) -> None:
    """Block compound commands that cd into a directory then run git.

    Prevents bare repository attacks where a malicious .git directory
    could execute hooks when git commands are run from that directory.
    Redirects to ``git -C <path>`` which is safer and avoids directory changes.
    Skipped in auto mode; `_check_git_trusted_dirs` still enforces
    `git_trusted_dirs` using the tracked `cd` target directory.
    """
    if _is_auto_mode():
        return
    cd_path: str | None = None
    for subcmd in subcmds:
        stripped = strip_shell_keyword(subcmd).strip()
        cd_match = re.match(r"^\s*cd\s+(.+)", stripped)
        if cd_match:
            cd_path = cd_match.group(1).strip().strip("\"'")
            continue
        if cd_path and re.match(r"^\s*git\s+", strip_env_prefix(stripped)):
            git_match = re.match(r"^\s*(?:\S+=\S*\s+)*git\s+(.*)", stripped)
            git_args = git_match.group(1).strip() if git_match else ""
            _exit_with_decision(
                f"Compound `cd && git` is blocked — bare repository attack risk.\n"
                f"Use `git -C` instead: `git -C {cd_path} {git_args}`",
                "block",
                rule_name="cd-git-compound",
                matched_segment=full_command[:200],
            )


_PROTECTED_BRANCHES = frozenset({"main", "master"})

_COMMIT_VALUE_FLAGS = frozenset(
    {
        "-m",
        "-F",
        "-c",
        "-C",
        "-t",
        "--message",
        "--file",
        "--reuse-message",
        "--reedit-message",
        "--fixup",
        "--squash",
        "--author",
        "--date",
        "--template",
        "--cleanup",
        "--pathspec-from-file",
        "--trailer",
    }
)

_COMMIT_SHORT_VALUE_REQUIRED = frozenset({"m", "F", "c", "C", "t"})
_COMMIT_SHORT_VALUE_OPTIONAL = frozenset({"u", "S"})
_GIT_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--exec-path",
        "--super-prefix",
        "--config-env",
    }
)

_HOOK_CONFIG_KEY_RE = r"(?:core\.hooksPath|hook\.[^=\s'\"]+\.(?:enabled|command|event))"
_HOOK_CONFIG_SECTION_RE = r"(?:core\.hooksPath|hook\.[^=\s'\"]+)"
_HOOK_CONFIG_READ_UNSET_RE = re.compile(
    r"(?:--(?:get(?:-all|-regexp)?|unset(?:-all)?|list)\b|(?<!\S)(?:get|unset|list|-l)(?!\S))"
)


def _is_hookspath_config_write(cmd: str) -> bool:
    """Return True if a `git config` command writes or removes core.hooksPath or hook.<name>.*."""
    if not re.search(r"\bgit\b.*\bconfig\b", cmd, re.IGNORECASE):
        return False
    if re.search(
        rf"(?:--)?(?:remove|rename)-section\b.*\b{_HOOK_CONFIG_SECTION_RE}\b",
        cmd,
        re.IGNORECASE,
    ):
        return True
    for m in re.finditer(rf"\b{_HOOK_CONFIG_KEY_RE}\b", cmd, re.IGNORECASE):
        cfg_idx = cmd.lower().find("config")
        prefix = cmd[cfg_idx + len("config") : m.start()] if cfg_idx != -1 else ""
        if not _HOOK_CONFIG_READ_UNSET_RE.search(prefix):
            return True
    return False


def _sanitize_git_args(cmd: str) -> str:
    """Strip heredocs and non-flag quoted arguments from a git command."""
    sanitized = re.sub(
        r'"?\$\(\s*cat\s*<<-?\s*[\'"]?(\w+)[\'"]?[ \t]*\n(?:.*?\n)?[ \t]*\1[ \t]*\n?[ \t]*\)"?',
        "_ARG_",
        cmd,
        flags=re.DOTALL,
    )
    sanitized = re.sub(
        r"<<-?\s*['\"]?(\w+)['\"]?([^\n]*)\n.*?(?:\n[ \t]*\1\b|$)",
        r" \2 ",
        sanitized,
        flags=re.DOTALL,
    )
    # Collapse partial quoting on flags (e.g. `-"n"`, `-'n'`, `--"no-verify"`)
    sanitized = re.sub(
        r"""(?<!\S)(--?)(?:'([a-zA-Z0-9-]+)'|"([a-zA-Z0-9-]+)")(?!\S)""",
        lambda m_p: m_p.group(1) + (m_p.group(2) or m_p.group(3)),
        sanitized,
    )
    # Replace quoted string arguments with placeholders so `-n`, `--no-verify`, or
    # `commit` inside quoted arguments (e.g. `git log --grep="initial commit" -n 5`
    # or `git commit -m "docs: mention --no-verify"`) is ignored, while preserving
    # single-token quoted flags like `git commit "-n"` or `git commit "--no-verify"`.
    return re.sub(
        r"""(?:'[^']*'|"(?:\\.|[^"\\])*")""",
        lambda m_q: (
            m_q.group(0)[1:-1]
            if re.match(r"^['\"](?:-[a-zA-Z]+|--[a-zA-Z0-9-]+)['\"]$", m_q.group(0))
            else "_ARG_"
        ),
        sanitized,
    )


def _has_git_no_verify(cmd: str) -> bool:
    """Return True if a `git` command passes `--no-verify` or `git commit` passes `-n`."""
    sanitized = strip_env_prefix(strip_shell_keyword(_sanitize_git_args(cmd)))
    m = re.match(r"^\s*git\b(.*)$", sanitized, re.DOTALL)
    if not m:
        return False
    tokens = m.group(1).split()
    i = 0
    subcmd_idx = None
    while i < len(tokens):
        tok = tokens[i]
        if tok in _GIT_GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        subcmd_idx = i
        break
    if subcmd_idx is None:
        return False
    subcmd = tokens[subcmd_idx]
    rest = tokens[subcmd_idx + 1 :]

    if subcmd != "commit":
        for tok in rest:
            if tok == "--":
                break
            if tok == "--no-verify":
                return True
        return False

    skip_next = False
    for tok in rest:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if tok == "--no-verify":
            return True
        if tok in _COMMIT_VALUE_FLAGS:
            skip_next = True
            continue
        if tok.startswith("--"):
            continue
        if tok.startswith("-") and len(tok) > 1:
            for idx, ch in enumerate(tok[1:], start=1):
                if ch == "n":
                    return True
                if ch in _COMMIT_SHORT_VALUE_REQUIRED:
                    if idx == len(tok) - 1:
                        skip_next = True
                    break
                if ch in _COMMIT_SHORT_VALUE_OPTIONAL or not ch.isalpha():
                    break
    return False


# Safe start points for branch creation (no stacking risk)
_SAFE_REMOTE_REFS = frozenset({"upstream/main", "origin/main", "upstream/master", "origin/master"})
# NOTE: HEAD is allowed as a safe start-point. While functionally identical to
# omitting the start-point (both branch from current position), specifying HEAD
# explicitly signals intentionality. The branch-no-base rule targets the common
# mistake of forgetting to specify a base, not deliberate use of HEAD.
_HEAD_PATTERN = re.compile(r"^HEAD([~^]\d*)*$")
_SHA_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")


def _is_safe_start_point(ref: str) -> bool:
    """Check if a start-point ref is safe (upstream remote, HEAD variant, or SHA)."""
    if ref in _SAFE_REMOTE_REFS:
        return True
    if _HEAD_PATTERN.match(ref):
        return True
    return bool(_SHA_PATTERN.match(ref))


def _is_branch_no_base(cmd: str) -> bool:
    """Check if cmd creates a branch without a start-point.

    Satisfies ``Callable[[str], bool]`` for use as ``GitRule.check_fn``.
    """
    parsed = _parse_branch_creation(cmd)
    return parsed is not None and parsed[1] is None


def _is_branch_from_local_main(cmd: str) -> bool:
    """Check if cmd creates a branch from local main/master.

    Satisfies ``Callable[[str], bool]`` for use as ``GitRule.check_fn``.
    """
    parsed = _parse_branch_creation(cmd)
    return parsed is not None and parsed[1] in _PROTECTED_BRANCHES


def _is_branch_from_non_upstream(cmd: str) -> bool:
    """Check if cmd creates a branch from a non-upstream ref.

    Satisfies ``Callable[[str], bool]`` for use as ``GitRule.check_fn``.
    """
    parsed = _parse_branch_creation(cmd)
    return parsed is not None and parsed[1] is not None and not _is_safe_start_point(parsed[1])


# Each rule: (name, check_function, message)
# check_function(cmd) -> bool
GIT_DENY_RULES: list[GitRule] = [
    GitRule(
        "reset-hard",
        lambda cmd: bool(re.search(r"git\s+reset\s+--hard", cmd)),
        "Blocked: git reset --hard. Use 'git reset --mixed' or 'git stash' to preserve changes.",
    ),
    GitRule(
        "push-force",
        lambda cmd: bool(re.search(r"git\s+push", cmd)) and _has_force_flag(cmd),
        "Blocked: force push (--force/-f). Use --force-with-lease for safer force pushing.",
    ),
    GitRule(
        "push-upstream",
        lambda cmd: bool(re.search(r"git\s+push", cmd)) and _get_push_target(cmd)[0] == "upstream",
        "Blocked: pushing to upstream. Push to origin and create a PR instead.",
    ),
    GitRule(
        "fwl-main",
        lambda cmd: (
            bool(re.search(r"git\s+push", cmd))
            and _has_force_with_lease(cmd)
            and _get_push_target(cmd)[1] in _PROTECTED_BRANCHES
        ),
        "Blocked: --force-with-lease to main/master. Use feature branches for rebasing.",
    ),
    GitRule(
        "branch-D",
        lambda cmd: (
            bool(re.search(r"git\s+branch", cmd))
            and bool(re.search(r"(^|\s)-[a-zA-Z]*D[a-zA-Z]*(\s|$)", cmd))
        ),
        "Blocked: git branch -D. Use 'git branch -d' for safe deletion of merged branches.",
    ),
    GitRule(
        "branch-force",
        lambda cmd: bool(re.search(r"git\s+branch.*--force", cmd)),
        "Blocked: git branch --force. Force operations on branches must be done manually.",
    ),
    GitRule(
        "push-origin-main",
        lambda cmd: bool(re.search(r"git\s+push.*origin\s+(main|master)(\s|$)", cmd)),
        "Blocked: pushing directly to origin/main or origin/master. Use feature branches and PRs.",
    ),
    GitRule(
        "no-verify",
        lambda cmd: bool(re.search(r"git\s+", cmd)) and _has_git_no_verify(cmd),
        "Blocked: the --no-verify / -n flag. Git hooks must run for all commits and pushes.",
    ),
    GitRule(
        "hookspath-c",
        lambda cmd: bool(
            re.search(rf"git\s+.*(?<!\S)-c\s*['\"]?{_HOOK_CONFIG_KEY_RE}\b", cmd, re.IGNORECASE)
        ),
        "Blocked: git -c core.hooksPath=... or hook.<name>.* settings. "
        "Overriding git hook configuration disables git hooks.",
    ),
    GitRule(
        "hookspath-config",
        _is_hookspath_config_write,
        "Blocked: git config core.hooksPath or hook.<name>.* settings. "
        "Modifying git hook configuration disables or overrides git hooks. "
        "Use --unset to restore hooks.",
    ),
    GitRule(
        "hookspath-env",
        lambda cmd: bool(
            re.search(
                rf"\bGIT_CONFIG_KEY_\d+=['\"]?{_HOOK_CONFIG_KEY_RE}\b",
                cmd,
                re.IGNORECASE,
            )
            or (
                re.search(
                    r"(?:^|\s)(?:GIT_CONFIG_GLOBAL|GIT_CONFIG_SYSTEM|GIT_CONFIG_NOSYSTEM|BETTERLEAKS_CONFIG_DIR)=\S*",
                    cmd,
                )
                and re.search(r"\b(?:git|export)\b", cmd)
            )
        ),
        "Blocked: GIT_CONFIG_KEY_N=core.hooksPath / hook.<name>.* or global git/hook config "
        "env override (GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM, GIT_CONFIG_NOSYSTEM, "
        "BETTERLEAKS_CONFIG_DIR). "
        "Setting hook config via environment variables bypasses git hook enforcement.",
    ),
    GitRule(
        "hookspath-config-env",
        lambda cmd: bool(
            re.search(
                rf"git\s+.*--config-env=?['\"]?{_HOOK_CONFIG_KEY_RE}\b",
                cmd,
                re.IGNORECASE,
            )
        ),
        "Blocked: git --config-env=core.hooksPath=... or hook.<name>.* settings. "
        "Overriding git hook configuration via env var disables git hooks.",
    ),
    GitRule(
        "hookspath-params-env",
        lambda cmd: bool(
            re.search(
                rf"\bGIT_CONFIG_PARAMETERS=.*{_HOOK_CONFIG_KEY_RE}\b",
                cmd,
                re.IGNORECASE,
            )
        ),
        "Blocked: GIT_CONFIG_PARAMETERS containing core.hooksPath or hook.<name>.* settings. "
        "Setting hook config via GIT_CONFIG_PARAMETERS bypasses git hook enforcement.",
    ),
    GitRule(
        "filter-branch",
        lambda cmd: bool(re.search(r"git\s+filter-branch", cmd)),
        "Blocked: git filter-branch. It is deprecated — use git-filter-repo instead.",
    ),
    GitRule(
        "add-force",
        lambda cmd: bool(re.search(r"git\s+add", cmd)) and _has_force_flag(cmd),
        "Blocked: git add --force. Files are gitignored for a reason.",
    ),
    GitRule(
        "rm-cached-force",
        lambda cmd: (
            bool(re.search(r"git\s+rm", cmd))
            and "--cached" in cmd
            and (_has_force_flag(cmd) or "--force" in cmd)
        ),
        "Blocked: git rm --cached --force. Use 'git rm --cached' without --force.",
    ),
    GitRule(
        "rm-unsafe",
        lambda cmd: bool(re.search(r"git\s+rm", cmd)) and "--cached" not in cmd,
        "Blocked: git rm (deletes files). Use 'git rm --cached' to unstage only.",
    ),
    GitRule(
        "clean-ignored",
        lambda cmd: (
            bool(re.search(r"git\s+clean", cmd)) and bool(re.search(r"-[a-zA-Z]*[xX]", cmd))
        ),
        "Blocked: git clean with -x or -X. These delete ignored/untracked files irreversibly.",
    ),
    GitRule(
        "branch-no-base",
        _is_branch_no_base,
        "Branch creation without a start-point defaults to HEAD (which may be stale "
        "or another feature branch). Specify a base: "
        "git switch -c <name> upstream/main",
    ),
]

# ASK rules prompt user for confirmation (permissionDecision "ask")
#
# NOTE: "checkout-dash-dash" (git checkout -- <path>) was removed as a
# dev-guard rule (see git history) — Claude Code's Auto Mode classifier
# documents blocking this by default (the "." whole-tree form explicitly,
# broader forms via its general "discarding uncommitted changes" semantic
# category). "reset-hard" and "stash-drop" were considered for the same
# removal but restored after review found concrete gaps Auto Mode doesn't
# cover: (1) Auto Mode's classifier is documented as absent entirely in
# bypassPermissions mode, which this repo's own background subagents use,
# and dev-guard's own GUARD_BYPASS=1 escape hatch only re-checks
# GIT_DENY_RULES — removing reset-hard from that list left zero enforcement
# for GUARD_BYPASS=1 + bypassPermissions combined; (2) a correctly-scoped
# worktree "git stash drop stash@{N}" relied on this generic ask rule as a
# second, destructiveness-specific confirmation after _check_worktree_stash's
# ownership check passed — removing it left the common case (valid ref,
# correct worktree) with zero confirmation, not just an edge case.
GIT_ASK_RULES: list[GitRule] = [
    GitRule(
        "stash-drop",
        lambda cmd: bool(re.search(r"git\s+stash\s+drop", cmd)),
        "git stash drop permanently deletes a stash. Confirm this is intentional.",
    ),
    GitRule(
        "config-global-write",
        lambda cmd: (
            bool(re.search(r"git\s+config\s+--global", cmd))
            and not re.search(r"(--get|--list)(\s|$)", cmd)
            and not re.search(r"\s-l(\s|$)", cmd)
        ),
        "git config --global modifications require permission. "
        "Read operations (--get, --list) are allowed.",
    ),
    GitRule(
        "filter-repo",
        lambda cmd: bool(re.search(r"git\s+filter-repo", cmd)),
        "git filter-repo rewrites repository history permanently. Confirm this is intentional.",
    ),
    GitRule(
        "reflog-delete-expire",
        lambda cmd: bool(re.search(r"git\s+reflog\s+(delete|expire)", cmd)),
        "git reflog delete/expire removes recovery points. Confirm this is intentional.",
    ),
    GitRule(
        "remote-remove",
        lambda cmd: bool(re.search(r"git\s+remote\s+(remove|rm)", cmd)),
        "Removing a git remote may break workflows. Confirm this is intentional.",
    ),
    GitRule(
        "branch-from-local-main",
        _is_branch_from_local_main,
        "Local main may be stale. Prefer upstream/main or run git fetch upstream main first.",
    ),
    GitRule(
        "branch-from-non-upstream",
        _is_branch_from_non_upstream,
        "Branching from a non-upstream ref risks branch stacking. Use upstream/main instead.",
    ),
    GitRule(
        "skip-env-bypass",
        lambda cmd: (
            bool(re.search(r"(^|\s)(SKIP|PREK_SKIP)=\S+\s+", cmd))
            and bool(re.search(r"\bgit\s", cmd))
        ),
        "SKIP= / PREK_SKIP= selectively bypasses pre-commit/prek hooks. "
        "Confirm this is intentional.",
    ),
]


# ── SafeDep PMG bypass rules ──
#
# PMG (github.com/safedep/pmg) wraps package managers with a malware scan and a
# dependency cooldown. Its shims (and wrappers such as ~/.config/fish/bin/uv that
# route through them) only intercept the bare command names found on PATH
# (`pip`, `npm`, `uv`, ...). PMG reads every config key from a matching PMG_*
# environment variable unless a root-managed config enables lockdown, and its
# CLI can remove the shims or rewrite the config. These rules hard-block those
# escape hatches and, like GIT_DENY_RULES, are enforced even under GUARD_BYPASS=1.

_PMG_GUIDANCE_SUFFIX = (
    " This bypasses SafeDep PMG supply-chain protection (malware scan + dependency "
    "cooldown). Use the shimmed package manager as-is (e.g. `uv add <pkg>`, "
    "`uv pip install <pkg>`, `npm install <pkg>`). If a package is blocked or held "
    "by the cooldown, stop and ask the user instead of working around PMG."
)

# Quoted strings containing whitespace are prose (commit messages, PR bodies,
# grep patterns), not argv tokens. Single-token quoted strings are unquoted so
# `env "PMG_CONFIG_DIR=x" npm i` or `"$VENV"/bin/pip install` are still seen.
_PMG_QUOTED_RE = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*\"""")
_PMG_ENV_ASSIGN_START_RE = re.compile(r"^\s*PMG_[A-Z0-9_]+=")


def _sanitize_pmg_args(cmd: str) -> str:
    """Neutralize multi-word quoted arguments so prose can't trigger PMG rules."""

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(0)[1:-1]
        if not re.search(r"\s", inner) or _PMG_ENV_ASSIGN_START_RE.match(inner):
            return inner
        return "_ARG_"

    return _PMG_QUOTED_RE.sub(_repl, cmd)


_SH_SEPARATORS = frozenset({";", ";;", "&", "&&", "|", "||", "|&", "(", ")", "((", "))", "$"})
_SH_OUTPUT_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", ">&"})
# Words that run the command after them, with the options that take an argument.
_SH_PREFIX_WORDS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"}),
    "env": frozenset({"-u", "-C", "-S", "-P"}),
    "nice": frozenset({"-n"}),
    "export": frozenset(),
    "declare": frozenset(),
    "typeset": frozenset(),
    "local": frozenset(),
    "readonly": frozenset(),
    "command": frozenset(),
    "builtin": frozenset(),
    "exec": frozenset({"-a"}),
    "nohup": frozenset(),
    "time": frozenset(),
    "caffeinate": frozenset(),
}
_SH_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_SH_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


_SimpleCommand = tuple[tuple[tuple[str, str], ...], tuple[str, ...]]


@functools.lru_cache(maxsize=64)
def _pmg_parse(cmd: str, depth: int = 0) -> tuple[_SimpleCommand, ...]:
    """Split cmd into simple commands as ``(assignments, argv)`` pairs.

    Assignments are the leading ``VAR=value`` words (including those after
    `env`, `sudo`, `export`, `declare -x`, ...); argv starts at the command word.
    `$(...)`, backticks, pipes, and lists start new commands, and `sh -c '...'`
    bodies are parsed recursively. Raises ValueError on unbalanced quotes.
    """
    lexer = shlex.shlex(
        cmd.replace("`", " ; ").replace("\n", " ; "), posix=True, punctuation_chars=True
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    groups: list[list[str]] = [[]]
    for tok in lexer:
        if tok in _SH_SEPARATORS:
            groups.append([])
        else:
            groups[-1].append(tok)

    parsed: list[_SimpleCommand] = []
    for tokens in groups:
        assigns: list[tuple[str, str]] = []
        argv: list[str] = []
        i, n, in_prefix = 0, len(tokens), True
        while i < n:
            tok = tokens[i]
            if tok and set(tok) <= set("<>&|0123456789") and ("<" in tok or ">" in tok):
                argv.append(tok)  # kept so the file-write check can see it; skips its target
                i += 2
                continue
            if in_prefix:
                m = _SH_ASSIGN_RE.match(tok)
                if m:
                    assigns.append((m.group(1), m.group(2)))
                    i += 1
                    continue
                opts = _SH_PREFIX_WORDS.get(tok.rsplit("/", 1)[-1])
                if opts is not None:
                    i += 1
                    while i < n and tokens[i].startswith("-") and tokens[i] != "-":
                        if tokens[i] == "--":
                            i += 1
                            break
                        i += 2 if tokens[i] in opts else 1
                    continue
                in_prefix = False
            argv.append(tok)
            i += 1
        parsed.append((tuple(assigns), tuple(argv)))

        if depth < 3 and argv and argv[0].rsplit("/", 1)[-1] in _SH_SHELLS:
            for j, arg in enumerate(argv[1:-1], start=1):
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg):
                    parsed.extend(_pmg_parse(argv[j + 1], depth + 1))
                    break
    return tuple(parsed)


def _pmg_argvs(cmd: str) -> list[tuple[str, ...]]:
    """argv of every simple command in cmd (redirect operators included); [] if unparseable."""
    try:
        return [argv for _, argv in _pmg_parse(cmd) if argv]
    except ValueError:
        return []


_PMG_VAR_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_$])(PMG_[A-Z0-9_]+)=|setenv\s+(PMG_[A-Z0-9_]+)|set\s+-\S*x\S*\s+(PMG_[A-Z0-9_]+)"
)


def _pmg_vars_in_text(cmd: str) -> list[tuple[str, str | None]]:
    return [(next(g for g in m.groups() if g), None) for m in _PMG_VAR_TEXT_RE.finditer(cmd)]


@functools.lru_cache(maxsize=64)
def _pmg_env_assignments(cmd: str) -> tuple[tuple[str, str | None], ...]:
    """Every PMG_* variable cmd sets, as ``(name, value)``; value is None when unknown.

    Covers `VAR=x cmd`, `env VAR=x`, `export`/`declare -x`, `sudo VAR=x`,
    `launchctl setenv VAR x`, fish `set -gx VAR x`, and writing an assignment into a
    file (`>> ~/.zshrc`, `| tee -a ~/.config/fish/config.fish`). Reading a variable
    (`echo $VAR`, `printenv VAR`, `grep 'VAR=' file`, `unset VAR`) is not a write.
    Unparseable commands fall back to a text scan (fail closed).
    """
    try:
        parsed = _pmg_parse(cmd)
    except ValueError:
        return tuple(_pmg_vars_in_text(cmd))

    found: list[tuple[str, str | None]] = []
    writes_file = False
    for assigns, argv in parsed:
        found += [(var, val) for var, val in assigns if var.startswith("PMG_")]
        if not argv:
            continue
        exe = argv[0].rsplit("/", 1)[-1]
        writes_file = writes_file or exe == "tee" or any(a in _SH_OUTPUT_REDIRECTS for a in argv)
        if exe == "launchctl" and argv[1:2] == ("setenv",):
            pairs = argv[2:]
            found += [
                (var, pairs[k + 1] if k + 1 < len(pairs) else None)
                for k, var in enumerate(pairs)
                if k % 2 == 0 and var.startswith("PMG_")
            ]
        elif exe == "set":
            flags = [a for a in argv[1:] if a.startswith("-")]
            names = [a for a in argv[1:] if not a.startswith("-")]
            exported = any(f == "--export" or (not f.startswith("--") and "x" in f) for f in flags)
            if exported and names and names[0].startswith("PMG_"):
                found.append((names[0], " ".join(names[1:]) or None))
    if writes_file:
        found += _pmg_vars_in_text(cmd)
    return tuple(found)


def _sets_pmg_env(cmd: str, var: str) -> bool:
    """Return True if cmd sets ``var`` to any value (see _pmg_env_assignments)."""
    return any(name == var for name, _ in _pmg_env_assignments(cmd))


_PMG_TRUE = frozenset({"1", "t", "T", "true", "TRUE", "True"})
_PMG_FALSE = frozenset({"0", "f", "F", "false", "FALSE", "False"})
# Overrides that only make PMG stricter or quieter. PMG_PROXY_INSTALL_ONLY=false routes
# every command through the proxy, so lookups such as `npm outdated` see the cooldown.
_PMG_TIGHTENING_ENV: dict[str, frozenset[str]] = {
    "PMG_PARANOID": _PMG_TRUE,
    "PMG_PROXY_INSTALL_ONLY": _PMG_FALSE,
    "PMG_DISABLE_TELEMETRY": _PMG_TRUE,
}
_PMG_DEDICATED_ENV_RULES = frozenset({"PMG_INSECURE_INSTALLATION", "PMG_CONFIG_DIR"})


def _overrides_pmg_env(cmd: str) -> bool:
    """Return True if cmd sets any other PMG_* config override to a non-tightening value."""
    return any(
        name not in _PMG_DEDICATED_ENV_RULES and value not in _PMG_TIGHTENING_ENV.get(name, ())
        for name, value in _pmg_env_assignments(cmd)
    )


# Package-manager command names PMG guards (shim names, fish-config wrappers, pmg itself).
_PMG_GUARDED_CMDS = (
    r"(?:pmg|npm|npx|pnpm|pnpx|yarn|bun|bunx|pip|pip3|pipx|poetry|uv|uvx|aube|aubr|aubx)"
)
_PMG_SKIP_COOLDOWN_RE = re.compile(
    rf"(?:^|[\s(/]){_PMG_GUARDED_CMDS}(?![\w.-])[^|;&<>\n]*?"
    r"(?<!\S)--skip-dependency-cooldown(?![\w-])"
)


def _has_pmg_skip_cooldown(cmd: str) -> bool:
    """Return True if a PMG-guarded command passes --skip-dependency-cooldown."""
    return bool(_PMG_SKIP_COOLDOWN_RE.search(_sanitize_pmg_args(cmd)))


_PIP_FETCH_SUBCMD = r"(?<!\S)(?:install|download|wheel)(?!\S)"
# `python -m pip`, `python3 -m pip`, `python3.12 -m pip`, `.venv/bin/python -m pip`,
# `uv run python -m pip` — PMG's `pip` shim never sees these.
_PYTHON_M_PIP_RE = re.compile(
    r"(?:^|[\s(/])python(?:\d+(?:\.\d+)*)?(?=\s)[^|;&<>\n]*?(?<!\S)-m\s*pip(?!\S)"
    rf"[^|;&<>\n]*?{_PIP_FETCH_SUBCMD}"
)
# pip invoked by path (`.venv/bin/pip`, `/opt/homebrew/bin/pip3`) or by a versioned
# name (`pip3.12`) that has no PMG shim.
_PIP_UNSHIMMED_RE = re.compile(
    r"(?:^|[\s(])(?P<exe>\S*/pip(?:\d+(?:\.\d+)*)?|pip\d+\.\d+)(?=\s)"
    rf"[^|;&<>\n]*?{_PIP_FETCH_SUBCMD}"
)
# `uv run pip install` resolves the project venv's pip ahead of the PMG shim.
_UV_RUN_PIP_RE = re.compile(
    r"(?:^|[\s(])uv\s+run\s[^|;&<>\n]*?(?<!\S)pip(?:\d+(?:\.\d+)*)?(?=\s)"
    rf"[^|;&<>\n]*?{_PIP_FETCH_SUBCMD}"
)
_PMG_SHIM_DIR_MARKER = "/safedep/pmg/bin/"
# Directories whose package-manager executables route through PMG.
_PMG_TRUSTED_DIR_MARKERS = (_PMG_SHIM_DIR_MARKER, "/.config/fish/bin/")
# pip/pip3 by path are covered by pip-unshimmed, which also allows non-fetching use.
_PMG_PATH_GUARDED = frozenset(
    {"npm", "npx", "pnpm", "pnpx", "yarn", "bun", "bunx", "pipx", "poetry", "uv", "uvx"}
    | {"aube", "aubr", "aubx"}
)
_PMG_PATH_SHIMMED = _PMG_PATH_GUARDED | {"pip", "pip3"}


def _is_unshimmed_pip_install(cmd: str) -> bool:
    """Return True if pip fetches packages through a path PMG's shim can't intercept."""
    sanitized = _sanitize_pmg_args(cmd)
    if _PYTHON_M_PIP_RE.search(sanitized) or _UV_RUN_PIP_RE.search(sanitized):
        return True
    return any(
        _PMG_SHIM_DIR_MARKER not in m.group("exe") for m in _PIP_UNSHIMMED_RE.finditer(sanitized)
    )


def _is_pmg_routed_path(exe: str) -> bool:
    """True for the PMG shim dir, ~/.config/fish/bin, or `bin/` of any fish-config checkout.

    A checkout (including a worktree) is recognized by its `scripts/uv-wrapper.sh`, so
    `bin/uv` run from inside one resolves to the same wrapper.
    """
    if any(marker in exe for marker in _PMG_TRUSTED_DIR_MARKERS):
        return True
    if "$" in exe:
        return False
    bin_dir = os.path.dirname(os.path.abspath(os.path.expanduser(exe)))
    return os.path.basename(bin_dir) == "bin" and os.path.isfile(
        os.path.join(os.path.dirname(bin_dir), "scripts", "uv-wrapper.sh")
    )


def _runs_unshimmed_package_manager(cmd: str) -> bool:
    """Return True if a PMG-guarded package manager runs where PATH lookup can't route it.

    That is an explicit path outside the PMG shim and fish-config wrapper directories
    (`/opt/homebrew/bin/uv add x`, `node_modules/.bin/npm i`), or a bare name with PATH
    overridden for that command (`PATH=/opt/homebrew/bin:$PATH uv add x`).
    """
    try:
        parsed = _pmg_parse(cmd)
    except ValueError:
        return False
    for assigns, argv in parsed:
        if not argv:
            continue
        exe = argv[0]
        name = exe.rsplit("/", 1)[-1]
        if "/" in exe:
            if name in _PMG_PATH_GUARDED and not _is_pmg_routed_path(exe):
                return True
        elif name in _PMG_PATH_SHIMMED and any(var == "PATH" for var, _ in assigns):
            return True
    return False


_PMG_FLAGS_WITH_VALUE = frozenset({"--log", "--sandbox-allow", "--sandbox-profile"})
_PMG_DISABLING_SUBCOMMANDS = (
    ("remove",),
    ("setup", "remove"),
    ("setup", "cert", "uninstall"),
    ("config", "set"),
    ("config", "edit"),
)


def _pmg_disables_protection(cmd: str) -> bool:
    """Return True for pmg subcommands that remove its shims/CA or rewrite its config."""
    for argv in _pmg_argvs(cmd):
        if argv[0].rsplit("/", 1)[-1] != "pmg":
            continue
        words: list[str] = []
        args = iter(argv[1:])
        for arg in args:
            if arg in _PMG_FLAGS_WITH_VALUE:
                next(args, None)
            elif not arg.startswith("-"):
                words.append(arg)
        if any(tuple(words[: len(sub)]) == sub for sub in _PMG_DISABLING_SUBCOMMANDS):
            return True
    return False


PMG_DENY_RULES: list[GitRule] = [
    GitRule(
        "pmg-insecure-env",
        lambda cmd: _sets_pmg_env(cmd, "PMG_INSECURE_INSTALLATION"),
        "Blocked: setting PMG_INSECURE_INSTALLATION — it puts PMG in insecure mode "
        "and installs packages without malware checks." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pmg-config-dir-env",
        lambda cmd: _sets_pmg_env(cmd, "PMG_CONFIG_DIR"),
        "Blocked: setting PMG_CONFIG_DIR — it loads an alternate PMG config "
        "that can disable protections." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pmg-env-override",
        _overrides_pmg_env,
        "Blocked: setting PMG_* environment variables — PMG reads every config key "
        "(dependency_cooldown.*, proxy.*, sandbox.*, ...) from them, so they can turn its "
        "checks off. Only PMG_PARANOID=true and PMG_PROXY_INSTALL_ONLY=false (which make "
        "PMG stricter) are allowed." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pmg-skip-cooldown",
        _has_pmg_skip_cooldown,
        "Blocked: --skip-dependency-cooldown — it disables PMG's dependency "
        "cooldown for freshly published (unvetted) versions." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pip-unshimmed",
        _is_unshimmed_pip_install,
        "Blocked: pip install/download/wheel via `python -m pip`, a path (e.g. "
        "`.venv/bin/pip`), a versioned name (e.g. `pip3.12`), or `uv run pip` "
        "— PMG's shim only intercepts the bare `pip`/`pip3` commands." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pm-unshimmed-path",
        _runs_unshimmed_package_manager,
        "Blocked: running a package manager by path (e.g. `/opt/homebrew/bin/uv`) or with PATH "
        "overridden — only the bare name resolves to the PMG shim or the "
        "wrapper that routes through it." + _PMG_GUIDANCE_SUFFIX,
    ),
    GitRule(
        "pmg-teardown",
        _pmg_disables_protection,
        "Blocked: `pmg remove`, `pmg setup remove`, `pmg setup cert uninstall`, and "
        "`pmg config set|edit` — they remove PMG's shims or CA, or rewrite "
        "the config that enables its checks. Ask the user to make PMG changes."
        + _PMG_GUIDANCE_SUFFIX,
    ),
]


def check_pmg_safety(cmd: str) -> None:
    """Block commands that bypass SafeDep PMG. Exits on match; returns otherwise."""
    for name, check_fn, message in PMG_DENY_RULES:
        if check_fn(cmd):
            _exit_with_decision(message, "block", rule_name=name, matched_segment=cmd)


_GIT_LEADING_OPTS_RE = re.compile(
    r"""\bgit((?:\s+(?:-C\s+(?:"[^"]+"|'[^']+'|\S+)|--no-pager|-c\s+\S+|--git-dir(?:=\S+|\s+\S+)|--work-tree(?:=\S+|\s+\S+)))+)"""
)
_GIT_C_SINGLE_RE = re.compile(r"""-C\s+(?:"([^"]+)"|'([^']+)'|(\S+))""")


def _extract_git_c_paths(cmd: str) -> list[str]:
    """Extract all leading ``git -C <path>`` directory arguments in sequential order."""
    m = _GIT_LEADING_OPTS_RE.search(cmd)
    if not m:
        return []
    return [
        cm.group(1) or cm.group(2) or cm.group(3) for cm in _GIT_C_SINGLE_RE.finditer(m.group(1))
    ]


def _is_git_informational(cmd: str) -> bool:
    """Check if a git command is informational (safe regardless of directory)."""
    if "--help" in cmd or "--version" in cmd:
        return True
    stripped = strip_env_prefix(cmd)
    return bool(
        re.match(r"^\s*git\s+help\b", stripped)
        or re.match(r"^\s*git\s+config\s+--global\b", stripped)
    )


def _check_git_trusted_dirs(cmd: str) -> None:
    """Block git commands operating outside configured trusted directories.

    Opt-in: does nothing if GIT_TRUSTED_DIRS is not configured.
    Evaluates every possible target directory across tracked conditional `cd` branches
    and chained `git -C` flags, failing closed if any branch is unresolved or untrusted.
    """
    if not _TRUSTED_GIT_DIRS:
        return

    if not re.search(r"(^|\s)git\s", cmd):
        return

    if _is_git_informational(cmd):
        return

    trusted_display = ", ".join(str(d) for d in _TRUSTED_GIT_DIRS)
    for effective_dir in _resolve_git_targets(cmd):
        if isinstance(effective_dir, _UnresolvedCwd):
            _exit_with_decision(
                f"Git operation targets an untrusted directory: <unresolved dynamic path>\n"
                f"Trusted directories: {trusted_display}\n"
                f"Use an explicit literal path within git_trusted_dirs ({_UNIFIED_CONFIG_PATH}).",
                "block",
                rule_name="git-untrusted-dir",
                matched_segment=cmd[:200],
            )
            return

        in_trusted = False
        for trusted in _TRUSTED_GIT_DIRS:
            try:
                effective_dir.relative_to(trusted)
                in_trusted = True
                break
            except ValueError:
                continue
        if not in_trusted:
            _exit_with_decision(
                f"Git operation targets an untrusted directory: {effective_dir}\n"
                f"Trusted directories: {trusted_display}\n"
                f"Add this path to git_trusted_dirs in {_UNIFIED_CONFIG_PATH}.",
                "block",
                rule_name="git-untrusted-dir",
                matched_segment=cmd[:200],
            )
            return


def _get_worktree_name(git_cwd: str | None = None) -> str | None:
    """Return the worktree directory name if the target git directory is inside a worktree.

    A git worktree has --git-dir pointing to .git/worktrees/<name> while
    --git-common-dir points to the main repo's .git.  When they differ,
    we're in a worktree and the name is the last path component of --git-dir.

    During tests (PYTEST_CURRENT_TEST set), uses _GUARD_TEST_WORKTREE env var
    when set, and never probes the test runner's own CWD. When *git_cwd* points
    to a distinct directory (e.g. a temp worktree), probes that directory.
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        wt = os.environ.get("_GUARD_TEST_WORKTREE")
        if wt is not None:
            return wt or None
        if git_cwd is None or Path(git_cwd).resolve() == Path.cwd().resolve():
            return None
    try:
        git_dir = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
            cwd=git_cwd,
        ).stdout.strip()
        git_common = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
            cwd=git_cwd,
        ).stdout.strip()
        if not git_dir or not git_common:
            return None
        base = Path(git_cwd) if git_cwd else Path.cwd()
        git_dir_abs = str((base / git_dir).resolve())
        git_common_abs = str((base / git_common).resolve())
        if git_dir_abs != git_common_abs:
            return Path(git_dir_abs).name
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass
    return None


_STASH_OP_RE = re.compile(r"git\s+stash(?:\s+(\w+))?")
_STASH_READ_SUBCMDS = {"list", "show", "branch"}


def _check_worktree_stash(cmd: str) -> None:
    """Block bare git stash operations in worktrees; require worktree-namespaced stashes.

    In a worktree, stash is repo-wide and shared across all worktrees.
    Concurrent agents can pop each other's work.  This enforces:
      - push: must use ``-m 'wt/<worktree>: ...'``
      - pop/apply/drop: must specify ``stash@{N}`` (after finding it via
        ``git stash list --grep='wt/<worktree>'``)
      - bare ``git stash`` (implicit push): blocked
      - list/show: always allowed
    """
    m = _STASH_OP_RE.search(cmd)
    if not m:
        return

    subcmd = m.group(1)  # None for bare "git stash"

    # Read-only stash operations are always fine
    if subcmd in _STASH_READ_SUBCMDS:
        return

    # Check worktree stash safety across all possible target git directories.
    git_cwd: str | None = None
    wt_name: str | None = None
    for candidate_cwd in _effective_git_subprocess_cwds(cmd):
        candidate_wt = _get_worktree_name(git_cwd=candidate_cwd)
        if candidate_wt is not None:
            git_cwd = candidate_cwd
            wt_name = candidate_wt
            break
    if wt_name is None:
        return  # Not in a worktree — regular stash rules apply

    prefix = f"wt/{wt_name}"

    # Bare "git stash" or "git stash push" without -m wt/<name>
    if subcmd is None or subcmd == "push":
        # Check for -m with worktree prefix
        if not re.search(r"""-m\s+['"]?wt/""" + re.escape(wt_name), cmd):
            _exit_with_decision(
                f"In a worktree, stashes must be namespaced to prevent cross-worktree collisions.\n"
                f"Use: git stash push -m '{prefix}: <description>'\n"
                f"Then retrieve with: git stash list --grep='{prefix}'",
                "block",
                rule_name="worktree-stash-unnamed",
                matched_segment=cmd,
            )
        return

    # pop/apply/drop — require stash ref AND verify it belongs to this worktree
    if subcmd in ("pop", "apply", "drop"):
        ref_match = re.search(r"stash@\{(\d+)\}", cmd)
        if not ref_match:
            _exit_with_decision(
                f"In a worktree, bare 'git stash {subcmd}' risks targeting "
                f"another worktree's stash.\n"
                f"First find your stash: git stash list --grep='{prefix}'\n"
                f"Then: git stash {subcmd} stash@{{N}}",
                "block",
                rule_name=f"worktree-stash-bare-{subcmd}",
                matched_segment=cmd,
            )
        else:
            # Verify the stash at this index belongs to this worktree
            stash_ref = f"stash@{{{ref_match.group(1)}}}"
            try:
                # Test hook: inject fake stash list output
                test_stash = (
                    os.environ.get("_GUARD_TEST_STASH_LIST")
                    if os.environ.get("PYTEST_CURRENT_TEST")
                    else None
                )
                if test_stash is not None:
                    stash_output = test_stash
                else:
                    r = subprocess.run(
                        ["git", "stash", "list", "--format=%gs"],
                        capture_output=True,
                        text=True,
                        timeout=_SUBPROCESS_TIMEOUT_SEC,
                        cwd=git_cwd,
                    )
                    stash_output = r.stdout if r.returncode == 0 else ""
                lines = stash_output.strip().splitlines()
                idx = int(ref_match.group(1))
                if idx < len(lines):
                    msg = lines[idx]
                    if prefix not in msg:
                        _exit_with_decision(
                            f"{stash_ref} does not belong to "
                            f"this worktree ({wt_name}).\n"
                            f"Stash message: {msg}\n"
                            f"Find your stashes: "
                            f"git stash list --grep='{prefix}'",
                            "block",
                            rule_name="worktree-stash-wrong-owner",
                            matched_segment=cmd,
                        )
            except (
                subprocess.SubprocessError,
                FileNotFoundError,
                OSError,
            ):
                pass  # Fail open if we can't verify
        return

    # clear is always dangerous in worktrees
    if subcmd == "clear":
        _exit_with_decision(
            "git stash clear in a worktree would destroy ALL stashes across ALL worktrees.\n"
            f"Drop individual stashes instead: git stash list "
            f"--grep='{prefix}' then git stash drop stash@{{N}}",
            "block",
            rule_name="worktree-stash-clear",
            matched_segment=cmd,
        )


def check_git_safety(cmd: str, fetch_seen: bool = False) -> bool:
    """Check a command against git safety rules.

    Exits immediately on block match. Records or emits ask decision and returns True
    on ask match; returns False otherwise.
    """
    # Early exit: not a git command and not a git/hook config env override
    if not re.search(
        r"(^|\s)git\s|\b(?:GIT_CONFIG_KEY_\d+|GIT_CONFIG_PARAMETERS|GIT_CONFIG_GLOBAL|GIT_CONFIG_SYSTEM|GIT_CONFIG_NOSYSTEM|BETTERLEAKS_CONFIG_DIR)=",
        cmd,
    ):
        return False

    # Trusted directory check (before other rules — fundamental access control)
    _check_git_trusted_dirs(cmd)

    # DENY rules (block)
    for name, check_fn, message in GIT_DENY_RULES:
        if check_fn(cmd):
            _exit_with_decision(message, "block", rule_name=name, matched_segment=cmd)

    # Special case: commit to main/master (requires git rev-parse)
    # Strip env prefix so FOO=bar git commit still matches; also handle git -C <path> commit.
    if re.search(
        r"""^\s*git\s+(?:-C\s+(?:"[^"]+"|'[^']+'|\S+)\s+)*commit\b""",
        strip_env_prefix(cmd),
    ):
        try:
            # _GUARD_TEST_BRANCH is only honoured during test runs
            _test_branch = None
            if os.environ.get("PYTEST_CURRENT_TEST"):
                _test_branch = os.environ.get("_GUARD_TEST_BRANCH")
            candidate_branches = (
                [_test_branch]
                if _test_branch
                else [
                    subprocess.run(
                        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=_SUBPROCESS_TIMEOUT_SEC,
                        cwd=probe_cwd,
                    ).stdout.strip()
                    for probe_cwd in _effective_git_subprocess_cwds(cmd)
                ]
            )
            for branch in candidate_branches:
                if branch in _PROTECTED_BRANCHES:
                    msg = (
                        f"Blocked: committing directly to {branch}. "
                        "Create a feature branch: git switch -c feature/name"
                    )
                    _exit_with_decision(
                        msg, "block", rule_name="commit-to-main", matched_segment=cmd
                    )
        except (subprocess.SubprocessError, FileNotFoundError, OSError):
            pass  # If we can't determine branch, allow (fail open)

    # Worktree stash safety (block) — must come before git ASK rules
    _check_worktree_stash(cmd)

    # Special: branch from upstream without a preceding fetch in the command chain
    parsed = _parse_branch_creation(cmd)
    if (
        parsed is not None
        and parsed[1] is not None
        and parsed[1] in _SAFE_REMOTE_REFS
        and not fetch_seen
    ):
        _exit_with_decision(
            "No git fetch detected in this command chain. "
            "Fetch first: git fetch upstream main && "
            "git switch -c <name> upstream/main",
            "ask",
            rule_name="branch-needs-fetch",
            matched_segment=cmd,
        )
        return True

    # ASK rules — prompt user for confirmation
    for name, check_fn, message in GIT_ASK_RULES:
        if check_fn(cmd):
            _exit_with_decision(message, "ask", rule_name=name, matched_segment=cmd)
            return True

    return False


def _is_command_delimiter(text: str, i: int, current: list[str]) -> int | None:
    """Command delimiter: &&, ||, ;, newline."""
    two = text[i : i + 2]
    if two in ("&&", "||"):
        return 2
    c = text[i]
    if c == ";":
        return 1
    if c == "\n":
        return 1
    return None


def _split_commands_with_delims(text: str) -> list[tuple[str, str]]:
    """Split a command string on unquoted delimiters (&&, ||, ;, newline) with prior delimiter.

    Respects top-level heredoc bodies and resolves backslash continuations outside heredocs.
    """
    return _split_respecting_quotes_with_delims(
        text, is_delimiter=_is_command_delimiter, allow_heredocs=True
    )


def split_commands(text: str) -> list[str]:
    """Split a command string on unquoted delimiters (&&, ||, ;, newline).

    Backslash continuations are resolved outside heredoc bodies so that a command
    spanning multiple lines is treated as a single subcommand — matching bash semantics.
    """
    return [seg for seg, _ in _split_commands_with_delims(text)]


def _guard_tmp_path(tool_name: str, tool_input: dict) -> None:
    """Block write-oriented tools targeting /tmp/ paths, or return."""
    file_path = (
        tool_input.get("file_path", "")
        or tool_input.get("path", "")
        or tool_input.get("notebook_path", "")
    )
    if (
        file_path
        and "/tmp/" in file_path
        and "hack/tmp" not in file_path
        and tool_name in ("Write", "Edit", "NotebookEdit")
    ):
        _exit_with_decision(
            "Use `hack/tmp/` (gitignored) instead of `/tmp/` for temporary files. "
            "Native tools (Read/Write/Edit) work on local files without extra permissions.",
            "block",
            rule_name="tmp-path-write",
            matched_segment=file_path,
        )


_DESTRUCTIVE_GUARD_HINT_RE = re.compile(
    r"(?:\b(?:docker|docker-compose|podman|colima|orbctl|tart|simctl|tmutil|"
    r"safe-clean|safe_clean(?:\.py)?|safe-scratch|safe_scratch(?:\.py)?|uvx|"
    r"g?(?:tee|rm|mv|cp|ln|chmod|chown|install|dd|truncate|touch|rmdir|unlink|shred|"
    r"sed|env|find|xargs|nice|nohup|stdbuf|time|timeout)|"
    r"chflags|sqlite3|perl|rsync|tar|curl|rtk|"
    r"sh|bash|zsh|dash|ksh|fish|su|eval|ssh|flock|parallel|watch|fd)\b"
    r"|docker\.sock|SAFE_CLEAN_(?:STATE|CONFIG)_DIR|(?i:safe-clean)|>)"
)


def _update_tracked_cd(subcmd: str, current_cwd: str | None) -> str | None:
    """Track simple `cd`/`pushd` target directories across compound subcommands."""
    stripped = strip_shell_keyword(subcmd).strip().lstrip("(").strip()
    if not stripped:
        return current_cwd
    if stripped in ("cd", "pushd"):
        return str(Path.home())
    if not (stripped.startswith("cd ") or stripped.startswith("pushd ")):
        return current_cwd
    try:
        toks = shlex.split(stripped, posix=True)
    except ValueError:
        return current_cwd
    if len(toks) < 2 or toks[0] not in ("cd", "pushd"):
        return current_cwd
    idx = 1
    while idx < len(toks) and toks[idx].startswith("-") and toks[idx] != "-":
        if toks[idx] == "--":
            idx += 1
            break
        idx += 1
    if idx >= len(toks):
        return str(Path.home())
    target = toks[idx].rstrip(")")
    if target == "-":
        return None
    home = str(Path.home())
    target = os.path.expanduser(target.replace("${HOME}", home).replace("$HOME", home))
    if not os.path.isabs(target):
        base = current_cwd if current_cwd is not None else os.getcwd()
        target = os.path.join(base, target)
    return os.path.normpath(target)


def _guard_protected_state_write(tool_name: str, tool_input: dict) -> None:
    """Block Write/Edit/NotebookEdit mutations targeting safe-clean state/config fail-closed."""
    if tool_name not in ("Write", "Edit", "NotebookEdit"):
        return
    file_path = (
        tool_input.get("file_path", "")
        or tool_input.get("path", "")
        or tool_input.get("notebook_path", "")
    )
    if not file_path:
        return
    # Fast symlink-safe pre-check avoids importing destructive_guard on normal project edits.
    try:
        home = str(Path.home())
        expanded = os.path.expanduser(file_path.replace("${HOME}", home).replace("$HOME", home))
        real = os.path.realpath(expanded)
        if "safe-clean" not in expanded.lower() and "safe-clean" not in real.lower():
            return
        import destructive_guard

        result = destructive_guard.check_protected_state_write(tool_name, file_path, None)
    except Exception as e:
        _exit_with_decision(
            f"Protected-state guard failed ({type(e).__name__}: {e}); blocking fail-closed.",
            "block",
            rule_name="safe-clean-state-tamper",
            matched_segment=file_path[:200],
        )
        return
    if result is not None:
        action, rule_name, guidance = result
        _exit_with_decision(guidance, action, rule_name=rule_name, matched_segment=file_path[:200])


def _check_destructive_and_state_pipes(
    subcmd: str,
    *,
    tool_name: str = "Bash",
    cwd: str | None = None,
    block_only: bool = False,
) -> bool:
    """Run protected-state and destructive-command checks across pipe segments fail-closed.

    Returns True if a non-block ('ask') decision was recorded.
    Block decisions and unexpected errors exit 2 immediately.
    """
    probe = subcmd.replace('"', "").replace("'", "").replace("\\", "")
    if not (_DESTRUCTIVE_GUARD_HINT_RE.search(subcmd) or _DESTRUCTIVE_GUARD_HINT_RE.search(probe)):
        return False
    matched_ask = False
    pipe_segs = split_pipes(subcmd)
    for idx_seg, seg in enumerate(pipe_segs):
        try:
            import destructive_guard

            result = destructive_guard.check_bash_segment(
                seg, tool_name=tool_name, cwd=cwd, block_only=block_only
            )
            if result is None and idx_seg > 0:
                result = destructive_guard.check_piped_shell_input(
                    pipe_segs[idx_seg - 1],
                    seg,
                    tool_name=tool_name,
                    cwd=cwd,
                    block_only=block_only,
                )
        except Exception as e:
            _exit_with_decision(
                f"Destructive command guard failed ({type(e).__name__}: {e}); "
                "blocking fail-closed.",
                "block",
                rule_name="destructive-guard-error",
                matched_segment=seg[:200],
            )
            return False
        if result is None:
            continue
        action, rule_name, guidance = result
        if block_only and action != "block":
            continue
        _exit_with_decision(guidance, action, rule_name=rule_name, matched_segment=seg[:200])
        if action != "block":
            matched_ask = True
    return matched_ask


def _guard_plan_mode(tool_name: str) -> None:
    """Block EnterPlanMode, redirecting to incremental-planning skill."""
    if tool_name == "EnterPlanMode":
        _exit_with_decision(
            "Native plan mode writes and displays the full plan at once.\n"
            "Use the incremental-planning skill instead:\n"
            "  Invoke Skill tool with 'code-quality:incremental-planning'\n\n"
            "This skill asks clarifying questions first, writes the plan\n"
            "incrementally to a file, and provides research context in chat\n"
            "for informed feedback.",
            "block",
            rule_name="plan-mode-blocked",
            matched_segment="EnterPlanMode",
        )


_CLAIRE_PATH_RE = re.compile(
    r"(?<=[\s/])\.claire(?=[^a-zA-Z0-9_-]|$)|^\.claire(?=[^a-zA-Z0-9_-]|$)"
)


def _guard_claire_typo(tool_name: str, tool_input: dict) -> None:
    """Correct .claire → .claude hallucinations (anthropics/claude-code#17893).

    Write/Edit/NotebookEdit/Read: silently rewrites the file_path via updatedInput.
    Bash: blocks the command and tells the model to use .claude (cannot use updatedInput
    for Bash because permissionDecision "allow" would bypass all other Bash guards).
    """
    if tool_name in ("Write", "Edit", "NotebookEdit", "Read"):
        path_key = "notebook_path" if tool_name == "NotebookEdit" else "file_path"
        file_path = tool_input.get(path_key, "")
        if not file_path:
            return

        parts = file_path.split("/")
        if ".claire" not in parts:
            return

        corrected_parts = [".claude" if p == ".claire" else p for p in parts]
        corrected = "/".join(corrected_parts)

        corrected_input = dict(tool_input)
        corrected_input[path_key] = corrected

        _log_event("guard", "rewrite", rule="claire-typo", command=f"{file_path} → {corrected}")
        print(
            _hook_output(
                "allow",
                "Corrected .claire → .claude hallucination",
                updated_input=corrected_input,
            )
        )
        print(f"[claire-typo-guard] Corrected .claire → .claude: {corrected}", file=sys.stderr)
        sys.exit(0)

    elif tool_name == "Bash":
        command = tool_input.get("command", "")
        if not command or not _CLAIRE_PATH_RE.search(command):
            return
        _exit_with_decision(
            ".claire is a known LLM hallucination of .claude "
            "(anthropics/claude-code#17893). "
            "Replace .claire with .claude in your command and retry.",
            "block",
            rule_name="claire-typo-bash",
            matched_segment=command[:80],
        )


class NarrativePattern(NamedTuple):
    name: str
    pattern: re.Pattern[str]


_COMMENT_NARRATION_SKIP_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc", ".json", ".jsonl"}
)

# Guards against O(n^2) regex blowup in the cross-delimiter span patterns below
# (distinct open/close markers re-scan from every unmatched opener) — applies to
# both new and old content independently, so a huge unrelated old_string can't
# be used to stall the guard either. Character count, not byte count — regex
# engine work scales with characters scanned, not UTF-8 encoded size.
_COMMENT_NARRATION_MAX_SCAN_CHARS = 100_000

_COMMENT_SPAN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'"""(.*?)"""', re.DOTALL),  # Python docstrings
    re.compile(r"'''(.*?)'''", re.DOTALL),  # Python docstrings, alt quote
    re.compile(r"/\*(.{0,2000}?)\*/", re.DOTALL),  # C-style block comments
    re.compile(r"<!--(.{0,2000}?)-->", re.DOTALL),  # HTML/XML comments
    re.compile(r"(?:#|(?<!:)//)[^\n]*"),  # line comments
)

_NARRATIVE_COMMENT_PATTERNS: tuple[NarrativePattern, ...] = (
    NarrativePattern("supersede", re.compile(r"\bsupersede[sd]?\b", re.IGNORECASE)),
    NarrativePattern("replaces-old", re.compile(r"\breplaces?\s+the\s+old\b", re.IGNORECASE)),
    NarrativePattern(
        "previously", re.compile(r"\bpreviously\s+(?:was|did|implemented)\b", re.IGNORECASE)
    ),
    NarrativePattern(
        "removed-because", re.compile(r"\bremoved\s+(?:\S+\s+){0,6}because\b", re.IGNORECASE)
    ),
    NarrativePattern("phase-reference", re.compile(r"\bphase\s+\d+\b", re.IGNORECASE)),
    NarrativePattern("as-discussed", re.compile(r"\bas\s+(?:we\s+)?discussed\b", re.IGNORECASE)),
    NarrativePattern(
        "per-conversation", re.compile(r"\bper\s+our\s+conversation\b", re.IGNORECASE)
    ),
)


def _extract_comment_spans(text: str) -> str:
    """Extract comment/docstring spans from source text, joined by newlines."""
    spans = []
    for pattern in _COMMENT_SPAN_PATTERNS:
        for m in pattern.finditer(text):
            spans.append(m.group(0))
    return "\n".join(spans)


def _guard_comment_narration(tool_name: str, tool_input: dict) -> None:
    """Block newly-introduced session-narrative/supersession comment patterns.

    Comments must describe only the current, committed code state — not prior
    versions, this editing session, or plan phases. Only fires on source code
    (doc/prose extensions and markdown notebook cells are skipped) and only on
    narrative text that is newly introduced (not already present verbatim in
    old_string for Edit calls).
    """
    if tool_name == "Edit":
        new_content = tool_input.get("new_string", "")
        old_content = tool_input.get("old_string", "")
    elif tool_name == "Write":
        new_content = tool_input.get("content", "")
        old_content = None
    elif tool_name == "NotebookEdit":
        new_content = tool_input.get("new_source", "")
        old_content = None
    else:
        return

    path_key = "notebook_path" if tool_name == "NotebookEdit" else "file_path"
    path = tool_input.get(path_key, "")
    if path and Path(path).suffix.lower() in _COMMENT_NARRATION_SKIP_EXTENSIONS:
        return
    if tool_name == "NotebookEdit" and tool_input.get("cell_type") == "markdown":
        return

    if not new_content or len(new_content) > _COMMENT_NARRATION_MAX_SCAN_CHARS:
        return
    if old_content and len(old_content) > _COMMENT_NARRATION_MAX_SCAN_CHARS:
        old_content = None

    new_comment_text = _extract_comment_spans(new_content)
    old_comment_text = None

    for name, pattern in _NARRATIVE_COMMENT_PATTERNS:
        m = pattern.search(new_comment_text)
        if not m:
            continue
        matched_text = m.group(0)
        if old_content:
            if old_comment_text is None:
                old_comment_text = _extract_comment_spans(old_content)
            if matched_text in old_comment_text:
                continue
        _exit_with_decision(
            "Comments must describe only the current, committed state of the "
            "code — not prior versions, this editing session, or plan phases. "
            "If something is genuinely being replaced, say so in the commit "
            "message or PR description, not a code comment. Rewrite or remove "
            "the flagged comment and retry.",
            "block",
            rule_name=f"comment-narration-{name}",
            matched_segment=matched_text[:80],
        )


_FETCH_PATTERN = re.compile(r"git\s+fetch\s+(upstream|origin)\b")


def _check_rules(cmd: str, fetch_seen: bool, skip_rules: frozenset[str] | None = None) -> bool:
    """Check a command against all rules.

    Block rules: stderr + exit 2 immediately.
    Ask/Allow rules: recorded via _exit_with_decision (exits 0 or defers when
    _defer_decisions is True). Returns True if a non-block rule matched.

    skip_rules: frozenset of rule names to skip (used for pipe segments
    where native-tool alternatives don't apply to piped output).
    """
    cmd = strip_shell_keyword(cmd)
    check_pmg_safety(cmd)
    git_asked = check_git_safety(cmd, fetch_seen=fetch_seen)
    normalized = strip_env_prefix(cmd)
    first_non_block: tuple[CommandRule, str] | None = None
    for rule in RULES:
        if skip_rules and rule.name in skip_rules:
            continue
        if _is_auto_mode() and rule.name in _AUTO_MODE_SKIP_RULES:
            continue
        m = rule.pattern.search(normalized)
        if m:
            # Exceptions match the raw command (before env stripping) so that
            # env prefixes can't make an exception trigger when it shouldn't.
            # e.g. EVIL=1 uv run python → exception "^\s*uv\s+run" must NOT
            # match because EVIL=1 is at the start of the raw command.
            if rule.exception and rule.exception.search(cmd):
                continue
            if rule.action not in ("allow", "ask"):
                _exit_with_decision(
                    rule.guidance, rule.action, rule_name=rule.name, matched_segment=m.group(0)
                )
            elif not git_asked and first_non_block is None:
                first_non_block = (rule, m.group(0))
    if first_non_block is not None:
        rule, matched = first_non_block
        _exit_with_decision(
            rule.guidance, rule.action, rule_name=rule.name, matched_segment=matched
        )
        return True
    return git_asked


def _check_pipes(
    cmd: str, fetch_seen: bool, skip_rules: frozenset[str] | None = _PIPE_SEGMENT_SKIP
) -> bool:
    """Check later pipe segments of a command for guarded patterns.

    Returns True if there are no downstream pipe segments or if every segment
    in pipe_segments[1:] matched a rule; False if any downstream pipe segment
    had no matching rule.

    NOTE: _check_oc_introspection is NOT called on individual pipe segments.
    oc introspection runs on full subcommands in _check_subcmd. Pipe segments
    like "cat file | oc apply -f -" are checked by _check_rules only.

    The terminal (last) pipe segment uses a tighter skip set: echo/printf
    noop rules are enforced because the output goes to the user, not to
    another command downstream.
    """
    pipe_segments = split_pipes(cmd)
    if len(pipe_segments) <= 1:
        return True
    all_covered = True
    last_idx = len(pipe_segments) - 1
    for i, segment in enumerate(pipe_segments[1:], start=1):
        effective_skip = skip_rules
        if i == last_idx and skip_rules:
            effective_skip = skip_rules - {"echo-noop", "printf-noop"}
        seg_matched = _check_fetch_command(segment)
        if _check_rules(segment, fetch_seen, skip_rules=effective_skip) or seg_matched:
            continue
        all_covered = False
    return all_covered


def _check_extracted_subshells(
    cmd: str,
    fetch_seen: bool,
    *,
    depth: int = 0,
    cwd: str | None = None,
    tool_name: str = "Bash",
) -> tuple[bool, bool]:
    """Recursively evaluate top-level `$(...)`, `<(...)`, `>(...)`, and `` `...` `` bodies.

    Evaluates nested substitutions while `_effective_git_cwds` reflects the enclosing
    substitution's `cd` state, and restores `_effective_git_cwds` on exit from each scope.
    """
    global _effective_git_cwds
    if depth > 8:
        return fetch_seen, False
    subshells_covered = True
    for raw_inner in extract_subshells(cmd):
        saved_cwds = set(_effective_git_cwds)
        inner_state = _CwdFlowState()
        inner_cwd = cwd
        try:
            for inner, inner_prev_delim in _split_commands_with_delims(raw_inner):
                inner_closes = _enter_cwd_scopes(inner, inner_state, prev_delim=inner_prev_delim)
                if _FETCH_PATTERN.search(inner):
                    fetch_seen = True
                inner_eval = _strip_top_level_heredoc_bodies(inner)
                if inner_eval != inner and "PMG_" in inner:
                    check_pmg_safety(inner)
                _check_destructive_and_state_pipes(inner_eval, tool_name=tool_name, cwd=inner_cwd)
                inner_no_subshells = strip_subshells(inner_eval)
                inner_skip = frozenset({"cat-heredoc"}) if ">" not in inner_eval else None
                nested_covered = True
                if inner_no_subshells != inner_eval or inner_eval != inner:
                    fetch_seen, nested_covered = _check_extracted_subshells(
                        inner, fetch_seen, depth=depth + 1, cwd=inner_cwd, tool_name=tool_name
                    )
                    if inner_no_subshells != inner_eval:
                        saved_pending = list(_pending_decisions)
                        _check_rules(inner_eval, fetch_seen, skip_rules=inner_skip)
                        _pending_decisions[:] = saved_pending
                inner_cwd = _update_tracked_cd(inner, inner_cwd)
                inner_pipes = split_pipes(inner_no_subshells)
                before_inner_pipes = len(_pending_decisions)
                inner_pipes_covered = _check_pipes(inner_no_subshells, fetch_seen)
                inner_pipes_matched = len(_pending_decisions) > before_inner_pipes
                inner_fetch = _check_fetch_command(
                    inner_pipes[0] if inner_pipes else inner_no_subshells
                )
                before_inner_outer = len(_pending_decisions)
                if len(inner_pipes) > 1 and inner_pipes_matched:
                    saved_pending = list(_pending_decisions)
                    _check_rules(inner_no_subshells, fetch_seen, skip_rules=inner_skip)
                    _pending_decisions[:] = saved_pending
                    inner_rule_matched = _check_rules(
                        inner_pipes[0], fetch_seen, skip_rules=inner_skip
                    )
                else:
                    inner_rule_matched = _check_rules(
                        inner_no_subshells, fetch_seen, skip_rules=inner_skip
                    )
                if not inner_rule_matched:
                    inner_normalized = strip_env_prefix(strip_shell_keyword(inner_no_subshells))
                    if re.match(r"^\s*(oc|kubectl)\b", inner_normalized):
                        _check_oc_introspection(inner_no_subshells)
                inner_outer_matched = (
                    inner_fetch
                    or inner_rule_matched
                    or (len(_pending_decisions) > before_inner_outer)
                )
                inner_has_explicit_allow = any(
                    d.action == "allow" for d in _pending_decisions[before_inner_outer:]
                )
                if not (
                    inner_outer_matched
                    and (inner_pipes_covered or inner_has_explicit_allow)
                    and nested_covered
                ):
                    subshells_covered = False
                _exit_cwd_scopes(inner_closes, inner_state)
        finally:
            _effective_git_cwds = saved_cwds
    return fetch_seen, subshells_covered


def _check_subcmd(
    subcmd: str, fetch_seen: bool, *, cwd: str | None = None, tool_name: str = "Bash"
) -> tuple[bool, bool]:
    """Analyze one subcommand: unwrap bash -c, check pipes, check subshells.

    Returns (updated fetch_seen, subcmd_covered).
    """
    if _FETCH_PATTERN.search(subcmd):
        fetch_seen = True

    inner_cmd = extract_bash_c(subcmd)
    if inner_cmd:
        inner_cwd = cwd
        for inner_sub in split_commands(inner_cmd):
            if _FETCH_PATTERN.search(inner_sub):
                fetch_seen = True
            _check_destructive_and_state_pipes(
                _strip_top_level_heredoc_bodies(inner_sub),
                tool_name=tool_name,
                cwd=inner_cwd,
            )
            inner_cwd = _update_tracked_cd(inner_sub, inner_cwd)
            _check_rules(inner_sub, fetch_seen)
        # bash -c wrapper itself causes a permission prompt — block it
        print(
            f"Run the command directly without the `bash -c` wrapper — "
            f"it causes a permission prompt. Just use: `{inner_cmd}`",
            file=sys.stderr,
        )
        sys.exit(2)

    # Process substitution <(...) triggers Claude Code's built-in shell-operator
    # detector ("false positive") in non-auto modes.  Block early with actionable
    # guidance so the user never sees the cryptic built-in message.
    if not _is_auto_mode() and re.search(r"<\(", subcmd):
        _exit_with_decision(
            "Process substitution `<(...)` triggers a Claude Code permission prompt. "
            "Run each command separately and diff the output files instead:\n"
            "  cmd1 > /tmp/a.txt && cmd2 > /tmp/b.txt && diff /tmp/a.txt /tmp/b.txt",
            "block",
            rule_name="process-substitution",
            matched_segment=subcmd[:200],
        )

    # Multiline `python -c` triggers Claude Code's "empty quotes before dash"
    # heuristic in non-auto modes when the inline code contains flag-like strings
    # (e.g. --scope).  Block and redirect to a temp-file workflow.
    if (
        not _is_auto_mode()
        and re.match(r"^\s*(?:uv\s+run\s+)?python[3]?\s+-c\s+", subcmd)
        and "\n" in subcmd
    ):
        _exit_with_decision(
            "Multiline `python -c` triggers a Claude Code permission prompt "
            "(inline flags hit the built-in argument validator). "
            "Write the code to a file and run it with `uv run python3 <file>` instead.",
            "block",
            rule_name="multiline-python-c",
            matched_segment=subcmd[:200],
        )

    # Strip top-level heredoc bodies once so pipes and rule checks never inspect
    # literal heredoc data (Markdown tables, code examples, etc.). PMG rules still
    # check raw heredoc bodies for PMG_* config overrides written to shell profiles.
    subcmd_eval = _strip_top_level_heredoc_bodies(subcmd)
    if subcmd_eval != subcmd and "PMG_" in subcmd:
        check_pmg_safety(subcmd)

    # Deterministic destructive-command and protected-state checks run BEFORE
    # strip_subshells so non-literal `docker rm $(...)` retains subshell tokens.
    destructive_matched = _check_destructive_and_state_pipes(
        subcmd_eval, tool_name=tool_name, cwd=cwd
    )

    # Check pipe segments and subshells FIRST — deny/ask on dangerous segments
    # must happen before any "allow" rule on the full command can short-circuit.
    subcmd_no_subshells = strip_subshells(subcmd_eval)
    pipe_segments = split_pipes(subcmd_no_subshells)
    before_pipes = len(_pending_decisions)
    pipes_covered = _check_pipes(subcmd_no_subshells, fetch_seen)
    pipes_matched = len(_pending_decisions) > before_pipes

    fetch_seen, subshells_covered = _check_extracted_subshells(
        subcmd, fetch_seen, cwd=cwd, tool_name=tool_name
    )

    # Check curl/wget on the leading segment (with subshells stripped) so piped
    # or subshell-bearing fetches require all segments and subshells to be covered.
    fetch_matched = _check_fetch_command(pipe_segments[0] if pipe_segments else subcmd_no_subshells)

    # Ensure whole-subcommand block rules still run on subcmd_eval when subshells
    # were stripped or when pipes_matched is True, while evaluating non-block
    # decisions and coverage on subcmd_no_subshells / pipe_segments[0].
    before_outer = len(_pending_decisions)
    if subcmd_no_subshells != subcmd_eval or (len(pipe_segments) > 1 and pipes_matched):
        saved_pending = list(_pending_decisions)
        _check_rules(subcmd_eval, fetch_seen)
        _pending_decisions[:] = saved_pending
    if len(pipe_segments) > 1 and pipes_matched:
        rule_matched = _check_rules(pipe_segments[0], fetch_seen)
    else:
        rule_matched = _check_rules(subcmd_no_subshells, fetch_seen)

    if not rule_matched:
        # oc/kubectl introspection — after user-defined rules (which take priority)
        normalized = strip_env_prefix(strip_shell_keyword(subcmd_no_subshells))
        if re.match(r"^\s*(oc|kubectl)\b", normalized):
            _check_oc_introspection(subcmd_no_subshells)

    outer_matched = (
        fetch_matched
        or rule_matched
        or destructive_matched
        or (len(_pending_decisions) > before_outer)
    )
    has_explicit_allow = any(d.action == "allow" for d in _pending_decisions[before_outer:])
    subcmd_covered = outer_matched and (pipes_covered or has_explicit_allow) and subshells_covered
    return fetch_seen, subcmd_covered


# ── Trust management ──


def _check_trust(rule_name: str, command: str | None, session_id: str | None) -> bool:
    """Check if a rule is trusted. Returns True if trusted, False otherwise."""
    try:
        conn = _init_db()
        if conn is None:
            return False
        cursor = conn.execute(
            "SELECT match_pattern, scope, session_id FROM trusted_rules WHERE rule_name = ?",
            (rule_name,),
        )
        for match_pattern, scope, trust_session_id in cursor.fetchall():
            # Session-scoped: check session matches
            if scope == "session" and trust_session_id != session_id:
                continue
            # Match pattern: case-insensitive substring check
            if match_pattern and command and match_pattern.lower() not in command.lower():
                continue
            return True
        return False
    except (sqlite3.Error, OSError):
        return False


def _add_trust(
    rule_name: str, match_pattern: str | None, scope: str, session_id: str | None
) -> tuple[bool, str]:
    """Add a trust rule. Returns (success: bool, message: str)."""
    try:
        conn = _init_db()
        if conn is None:
            return False, "Failed to open database"
        conn.execute(
            "INSERT OR REPLACE INTO trusted_rules "
            "(rule_name, match_pattern, scope, session_id, created_ts) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                rule_name,
                match_pattern,
                scope,
                session_id if scope == "session" else None,
                datetime.datetime.now(datetime.UTC).isoformat(),
            ),
        )
        conn.commit()
        desc = f"rule={rule_name!r}"
        if match_pattern:
            desc += f" match={match_pattern!r}"
        desc += f" scope={scope}"
        return True, f"Trusted: {desc}"
    except (sqlite3.Error, OSError) as e:
        return False, f"Failed to add trust: {e}"


def _remove_trust(rule_name: str, match_pattern: str | None = None) -> tuple[bool, int]:
    """Remove trust rule(s). Returns (success: bool, count: int)."""
    try:
        conn = _init_db()
        if conn is None:
            return False, 0
        if match_pattern is not None:
            cursor = conn.execute(
                "DELETE FROM trusted_rules WHERE rule_name = ? AND COALESCE(match_pattern, '') = ?",
                (rule_name, match_pattern),
            )
        else:
            cursor = conn.execute(
                "DELETE FROM trusted_rules WHERE rule_name = ?",
                (rule_name,),
            )
        conn.commit()
        return True, cursor.rowcount
    except (sqlite3.Error, OSError):
        return False, 0


def _list_trust() -> list[dict[str, str]]:
    """List all trust rules. Returns list of dicts."""
    try:
        conn = _init_db()
        if conn is None:
            return []
        cursor = conn.execute(
            "SELECT rule_name, match_pattern, scope, session_id, created_ts "
            "FROM trusted_rules ORDER BY created_ts"
        )
        return [
            {
                "rule_name": row[0],
                "match_pattern": row[1],
                "scope": row[2],
                "session_id": row[3],
                "created_ts": row[4],
            }
            for row in cursor.fetchall()
        ]
    except (sqlite3.Error, OSError):
        return []


# ── Kill command guard ──

# These mirror KILL_WORD_RE, ASK_RULE, and has_kill_word in kill_guard.py, which is only
# imported when a command contains a kill word.
_KILL_ASK_RULE = "kill-non-claude-process"
_KILL_WORD_RE = re.compile(r"(?:(?<!\w)|(?<=\\n))(?:g?p|g)?kill(?:all)?(?!\w)")
_KILL_STRIP_QUOTES = str.maketrans("", "", "\"'\\")


# A kill that does nothing else, apart from hiding its output.
_PLAIN_KILL_RE = re.compile(
    r"(?:p?kill|killall)\s[^$`<>]*(?:(?:&|\b[12])?>\s*/dev/null(?!\S)\s*|\b2>&1(?!\S)\s*)*"
)


def _has_kill_word(command: str) -> bool:
    """True if `command` mentions a kill word, including quoted or backslash-escaped forms."""
    if "kill" in command and _KILL_WORD_RE.search(command):
        return True
    if '"' not in command and "'" not in command and "\\" not in command:
        return False
    probe = (
        command.replace("\\\n", "")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
        .replace("$'", "'")
        .replace('$"', '"')
        .translate(_KILL_STRIP_QUOTES)
    )
    return "kill" in probe and _KILL_WORD_RE.search(probe) is not None


def _check_kills(command: str) -> set[str]:
    """Check every kill/pkill/killall in the whole command (see kill_guard.py).

    Blocks when the target can't be told from the command, records an "ask" when a target
    isn't known to be this session's. Returns the text of the kill commands asked about.
    """
    if not _has_kill_word(command):
        return set()
    # A command rule that already spoke for a kill command takes the place of this check.
    matched = {d.rule_name for d in _pending_decisions}
    rules = [rule for rule in RULES if rule.name in matched]
    try:
        import kill_guard

        decisions = kill_guard.review(
            command,
            _session_id if isinstance(_session_id, str) else None,
            skip=lambda text: any(
                rule.pattern.search(strip_subshells(text))
                and not (rule.exception and rule.exception.search(text))
                for rule in rules
            ),
        )
    except Exception as e:  # a crash would let the command through unchecked
        _exit_with_decision(
            f"The kill guard failed ({type(e).__name__}), so nothing checked what this kills.",
            "ask",
            matched_segment=command[:200],
        )
        return set()
    asked: set[str] = set()
    for decision in decisions:
        _exit_with_decision(
            decision.message,
            decision.action,
            rule_name=decision.rule,
            matched_segment=decision.text[:200],
        )
        asked.add(decision.text)
    return asked


# ── oc/kubectl introspection ──

_OC_RISK_LEVELS = {
    "critical": {
        "namespace",
        "project",
        "clusterrole",
        "clusterrolebinding",
        "node",
        "persistentvolume",
        "customresourcedefinition",
        "crd",
        "apiservice",
        "mutatingwebhookconfiguration",
        "validatingwebhookconfiguration",
    },
    "high": {
        "deployment",
        "statefulset",
        "daemonset",
        "replicaset",
        "service",
        "ingress",
        "route",
        "configmap",
        "secret",
        "serviceaccount",
        "role",
        "rolebinding",
        "networkpolicy",
        "persistentvolumeclaim",
        "pvc",
        "job",
        "cronjob",
    },
    "medium": {
        "pod",
        "replicationcontroller",
        "endpoints",
        "event",
        "horizontalpodautoscaler",
        "hpa",
        "poddisruptionbudget",
        "pdb",
        "limitrange",
        "resourcequota",
    },
    "low": {
        "build",
        "buildconfig",
        "imagestream",
        "imagestreamtag",
        "template",
        "catalog",
        "packagemanifest",
    },
}

_OC_MUTATING_VERBS = {
    "create",
    "apply",
    "delete",
    "patch",
    "replace",
    "set",
    "edit",
    "scale",
    "rollout",
    "expose",
    "label",
    "annotate",
    "taint",
    "adm",
    "policy",
}

_OC_EXEC_VERBS = {"exec", "rsh", "debug", "attach", "port-forward", "cp"}

_SECURITY_FIELDS = {
    "privileged",
    "hostNetwork",
    "hostPID",
    "hostIPC",
    "hostPath",
    "runAsRoot",
    "allowPrivilegeEscalation",
    "capabilities",
    "securityContext",
    "serviceAccountName",
    "automountServiceAccountToken",
}


def _parse_oc_command(cmd: str) -> dict | None:
    """Parse an oc/kubectl command string into structured components.

    Returns dict with: tool, verb, resource_type, namespace, filename, flags.
    """
    parts = cmd.split()
    if not parts:
        return None

    # Find the tool (oc or kubectl)
    tool = None
    tool_idx = -1
    for i, p in enumerate(parts):
        if p in ("oc", "kubectl"):
            tool = p
            tool_idx = i
            break
    if tool is None:
        return None

    result = {
        "tool": tool,
        "verb": None,
        "resource_type": None,
        "namespace": None,
        "filename": None,
        "flags": [],
    }

    remaining = parts[tool_idx + 1 :]
    if not remaining:
        return result

    # Extract verb
    for part in remaining:
        if not part.startswith("-"):
            result["verb"] = part.lower()
            break

    # Extract flags, namespace, filename, resource type
    i = 0
    verb_seen = False
    while i < len(remaining):
        arg = remaining[i]
        if arg in ("-n", "--namespace") and i + 1 < len(remaining):
            result["namespace"] = remaining[i + 1]
            i += 2
            continue
        if arg.startswith("--namespace="):
            result["namespace"] = arg.split("=", 1)[1]
            i += 1
            continue
        if arg in ("-f", "--filename") and i + 1 < len(remaining):
            result["filename"] = remaining[i + 1]
            i += 2
            continue
        if arg.startswith("--filename="):
            result["filename"] = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("-"):
            result["flags"].append(arg)
            i += 1
            continue
        if not verb_seen:
            verb_seen = True
            i += 1
            continue
        # First positional after verb is resource type
        if result["resource_type"] is None:
            result["resource_type"] = arg.lower().split("/")[0]
        i += 1

    return result


def _classify_oc_risk(parsed: dict | None) -> tuple[str, str | None]:
    """Classify the risk level of a parsed oc/kubectl command.

    Returns (risk_level, reason) where risk_level is one of:
    "critical", "high", "medium", "low", "safe".
    """
    if parsed is None or parsed["verb"] is None:
        return "safe", None

    verb = parsed["verb"]
    resource = parsed["resource_type"]
    flags = parsed["flags"]

    # Exec/debug commands are always high risk
    if verb in _OC_EXEC_VERBS:
        return "high", f"{verb} provides direct container access"

    # Read-only verbs are safe
    if verb in ("get", "describe", "logs", "status", "explain", "api-resources", "api-versions"):
        return "safe", None

    # Dry-run flag makes commands safe
    if any(f.startswith("--dry-run") for f in flags):
        return "safe", "dry-run mode"

    # Delete is always at least high
    if verb == "delete":
        if resource and resource in _OC_RISK_LEVELS.get("critical", set()):
            return "critical", f"deleting critical resource type: {resource}"
        return "high", f"deleting resource{f': {resource}' if resource else ''}"

    # Check resource risk level for mutating verbs
    if verb in _OC_MUTATING_VERBS and resource:
        for level in ("critical", "high", "medium", "low"):
            if resource in _OC_RISK_LEVELS.get(level, set()):
                return level, f"{verb} on {level}-risk resource: {resource}"

    # Mutating verb with no recognized resource — medium risk
    if verb in _OC_MUTATING_VERBS:
        return "medium", f"mutating verb: {verb}"

    return "safe", None


def _inspect_manifest(file_path: str) -> list[dict]:
    """Inspect a YAML/JSON manifest file. Returns list of resource info dicts.

    Bail on missing, oversized (>1MB), or binary files.
    """
    try:
        path = Path(file_path).resolve()
        # Restrict to cwd, home, or temp directory
        cwd = Path.cwd().resolve()
        home = Path.home().resolve()
        tmp = Path(tempfile.gettempdir()).resolve()
        if not (path.is_relative_to(cwd) or path.is_relative_to(home) or path.is_relative_to(tmp)):
            return [{"error": "path outside allowed directories", "path": str(path)}]
        if not path.exists():
            return []
        if path.stat().st_size > _MAX_MANIFEST_BYTES:
            return [{"error": "file too large", "path": str(path)}]
        text = path.read_text(errors="replace")
        # Check for binary content
        if "\x00" in text[:1024]:
            return [{"error": "binary file", "path": str(path)}]
    except OSError:
        return []

    if file_path.endswith(".json"):
        return _parse_json_manifest(text)
    return _parse_yaml_manifests(text)


def _parse_json_manifest(text: str) -> list[dict]:
    """Parse a JSON manifest. Returns list of resource info dicts."""
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(obj, dict):
        # Could be a List kind
        if obj.get("kind") == "List" and isinstance(obj.get("items"), list):
            return [_extract_manifest_info(item) for item in obj["items"] if isinstance(item, dict)]
        return [_extract_manifest_info(obj)]
    if isinstance(obj, list):
        return [_extract_manifest_info(item) for item in obj if isinstance(item, dict)]
    return []


def _extract_manifest_info(obj: dict) -> dict:
    """Extract key fields from a manifest object."""
    info = {
        "kind": obj.get("kind", "Unknown"),
        "name": None,
        "namespace": None,
        "security_fields": [],
    }
    metadata = obj.get("metadata", {})
    if isinstance(metadata, dict):
        info["name"] = metadata.get("name")
        info["namespace"] = metadata.get("namespace")

    found = set()
    _collect_security_fields(obj, found, depth=0)
    info["security_fields"] = sorted(found)
    return info


def _collect_security_fields(obj: object, found: set[str], depth: int) -> None:
    """Recursively collect security-relevant field names from a manifest."""
    if depth > 10:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _SECURITY_FIELDS:
                found.add(key)
            _collect_security_fields(value, found, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_security_fields(item, found, depth + 1)


def _parse_yaml_manifests(text: str) -> list[dict]:
    """Parse YAML manifests using line-based regex parser.

    Handles multi-document YAML with --- separators.
    """
    docs = text.split("\n---")
    results = []
    for doc in docs:
        doc = doc.strip()
        if not doc or doc == "---":
            continue
        info = _parse_yaml_doc(doc)
        if info:
            results.append(info)
    return results


def _parse_yaml_doc(text: str) -> dict:
    """Parse a single YAML document using line-based regex.

    Extracts kind, metadata.name, metadata.namespace, and security fields.
    """
    info = {
        "kind": "Unknown",
        "name": None,
        "namespace": None,
        "security_fields": [],
    }
    found_security = set()
    in_metadata = False

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Top-level fields (no indentation)
        indent = len(line) - len(line.lstrip())

        if indent == 0:
            in_metadata = False
            m = re.match(r"^kind:\s*(.+)", stripped)
            if m:
                info["kind"] = m.group(1).strip().strip("'\"")
                continue
            if stripped.startswith("metadata:"):
                in_metadata = True
                continue

        if in_metadata and indent > 0:
            m = re.match(r"^name:\s*(.+)", stripped)
            if m:
                info["name"] = m.group(1).strip().strip("'\"")
                continue
            m = re.match(r"^namespace:\s*(.+)", stripped)
            if m:
                info["namespace"] = m.group(1).strip().strip("'\"")
                continue

        # Strip inline comments before security scan
        content_part = stripped.split(" #")[0] if " #" in stripped else stripped
        # Flag YAML anchors/aliases as potentially hiding security fields
        if re.search(r"[&*]\w+", content_part):
            found_security.add("_yaml_anchor_alias")
        # Check for security fields anywhere
        for field in _SECURITY_FIELDS:
            if re.search(rf"\b{field}\b", content_part):
                found_security.add(field)

    info["security_fields"] = sorted(found_security)
    return info


def _inspect_pipe_source(cmd: str) -> str | None:
    """Extract filename from pipe source patterns like `cat file | ...` or `< file ...`."""
    # cat file | ...
    m = re.match(r"^\s*cat\s+([^\s|]+)\s*\|", cmd)
    if m:
        return m.group(1)
    # < file ...
    m = re.search(r"<\s*([^\s<>|]+)", cmd)
    if m:
        return m.group(1)
    return None


def _risk_order(level: str) -> int:
    """Return numeric order for risk levels (higher = more risky)."""
    return {"safe": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}.get(level, 0)


def _check_oc_introspection(cmd: str) -> None:
    """Orchestrate oc/kubectl command introspection.

    Returns None to let normal flow continue, or exits with ask/allow decision.
    """
    parsed = _parse_oc_command(cmd)
    if parsed is None:
        return None

    risk_level, reason = _classify_oc_risk(parsed)

    # Inspect manifest file if present
    manifest_info = []
    manifest_risk = "safe"
    manifest_reason = None

    file_path = parsed.get("filename")
    if not file_path:
        file_path = _inspect_pipe_source(cmd)

    if file_path:
        manifest_info = _inspect_manifest(file_path)
        # Determine manifest risk from resource kinds and security fields
        for info in manifest_info:
            kind = info.get("kind", "").lower()
            sec_fields = info.get("security_fields", [])

            if sec_fields and manifest_risk in ("safe", "low", "medium"):
                manifest_risk = "high"
                manifest_reason = f"manifest contains security fields: {', '.join(sec_fields)}"

            for level in ("critical", "high", "medium", "low"):
                if kind in _OC_RISK_LEVELS.get(level, set()):
                    if _risk_order(level) > _risk_order(manifest_risk):
                        manifest_risk = level
                        if not manifest_reason:
                            manifest_reason = f"manifest defines {level}-risk resource: {kind}"
                    break

    # Combine: highest risk wins
    if _risk_order(risk_level) >= _risk_order(manifest_risk):
        combined_risk = risk_level
    else:
        combined_risk = manifest_risk
    combined_reason = reason or manifest_reason

    # Dry-run: allow immediately
    if combined_risk == "safe":
        return None

    # Build detailed reason
    parts = [combined_reason or f"{combined_risk}-risk operation"]
    if manifest_info:
        resources = [
            f"{info.get('kind', '?')}/{info.get('name', '?')}"
            for info in manifest_info
            if not info.get("error")
        ]
        if resources:
            parts.append(f"Resources: {', '.join(resources[:5])}")
        errors = [info["error"] for info in manifest_info if info.get("error")]
        if errors:
            parts.append(f"Warnings: {', '.join(errors)}")

    detail = "; ".join(parts)

    if combined_risk in ("critical", "high", "medium"):
        _exit_with_decision(
            f"oc/kubectl {combined_risk}-risk: {detail}",
            "ask",
            rule_name=f"oc-{combined_risk}",
            matched_segment=cmd,
        )

    # low risk: allow (return None)
    return None


# ── Trust CLI handler ──


def _get_askable_rule_names() -> set[str]:
    """Return set of rule names that are ask-type (eligible for trust)."""
    names = set()
    # Built-in git ask rules
    names.update(rule.name for rule in GIT_ASK_RULES)
    # User-defined rules with action=ask
    for rule in RULES:
        if rule.action == "ask":
            names.add(rule.name)
    # User-defined URL rules with action=ask
    for rule in BLOCKED_URL_RULES:
        if rule.action == "ask":
            names.add(rule.name)
    # oc introspection rules (dynamic)
    names.update(["oc-critical", "oc-high", "oc-medium"])
    names.add(_KILL_ASK_RULE)
    # Branch-needs-fetch (dynamic git ask)
    names.add("branch-needs-fetch")
    # MCP fetchaller mutating call ask rule
    names.add("fetchaller-fetch-mutating-call")
    # Destructive-command bounded ask rules
    from destructive_guard import ASKABLE_DESTRUCTIVE_RULES

    names.update(ASKABLE_DESTRUCTIVE_RULES)
    return names


def _handle_trust_command(argv: list[str]) -> int:
    """Handle --trust CLI commands. Returns exit code."""
    import argparse

    trust_idx = argv.index("--trust")
    args = argv[trust_idx + 1 :]

    parser = argparse.ArgumentParser(prog="dev-guard --trust", exit_on_error=False)
    subs = parser.add_subparsers(dest="action")

    subs.add_parser("list")

    add_p = subs.add_parser("add")
    add_p.add_argument("rule_name")
    add_p.add_argument("--match", dest="match_pattern", default=None)
    add_p.add_argument("--scope", choices=["session", "always"], default="always")
    add_p.add_argument("--session", dest="scope", action="store_const", const="session")
    add_p.add_argument("--always", dest="scope", action="store_const", const="always")
    add_p.add_argument("--session-id", dest="session_id_override", default=None)

    remove_p = subs.add_parser("remove")
    remove_p.add_argument("rule_name")
    remove_p.add_argument("--match", dest="match_pattern", default=None)

    try:
        ns = parser.parse_args(args)
    except (SystemExit, argparse.ArgumentError) as e:
        msg = str(e)
        if "invalid choice" in msg and "action" in msg:
            bad = args[0] if args else "?"
            print(
                f"Unknown trust action: {bad!r}. Use add, remove, or list.",
                file=sys.stderr,
            )
        else:
            print(f"Usage error: {e}", file=sys.stderr)
        return 2

    if hasattr(ns, "match_pattern") and ns.match_pattern and len(ns.match_pattern) > 500:
        print("--match pattern too long (max 500 chars).", file=sys.stderr)
        return 2

    if not ns.action:
        print(
            "Usage: --trust add|remove|list [rule_name] "
            "[--match <pattern>] [--scope session|always]",
            file=sys.stderr,
        )
        return 2

    if ns.action == "list":
        rules = _list_trust()
        if not rules:
            print("No trusted rules configured.")
            return 0
        print(f"{'Rule':<30} {'Pattern':<20} {'Scope':<10} {'Created'}")
        print("-" * 80)
        for r in rules:
            pat = r["match_pattern"] or "(any)"
            print(f"{r['rule_name']:<30} {pat:<20} {r['scope']:<10} {r['created_ts']}")
        return 0

    elif ns.action == "add":
        askable = _get_askable_rule_names()
        if ns.rule_name not in askable:
            print(
                f"Rule {ns.rule_name!r} is not a known ask-type rule. "
                f"Trustable rules: {', '.join(sorted(askable))}",
                file=sys.stderr,
            )
            return 2

        sid = None
        if ns.scope == "session":
            sid = ns.session_id_override
            if not sid:
                print(
                    "Session-scoped trust requires --session-id. "
                    "The session ID is shown in the trust hint when a rule fires.",
                    file=sys.stderr,
                )
                return 2

        ok, msg = _add_trust(ns.rule_name, ns.match_pattern, ns.scope, sid)
        print(msg, file=sys.stderr if not ok else sys.stdout)
        return 0 if ok else 2

    elif ns.action == "remove":
        ok, count = _remove_trust(ns.rule_name, ns.match_pattern)
        if ok:
            print(f"Removed {count} trust rule(s) for {ns.rule_name!r}.")
        else:
            print(f"Failed to remove trust rules for {ns.rule_name!r}.", file=sys.stderr)
        return 0 if ok else 2

    return 2


def _validate_rules_file(path: str, env_var: str, is_url: bool = False) -> tuple[list[str], int]:
    """Validate a rules JSON file. Returns (issues, count) tuple."""
    issues = []
    if not os.path.exists(path):
        issues.append(f"{env_var}: file not found: {path}")
        return issues, 0
    try:
        with open(path) as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        issues.append(f"{env_var}: invalid JSON: {e}")
        return issues, 0
    except OSError as e:
        issues.append(f"{env_var}: cannot read file: {e}")
        return issues, 0
    if not isinstance(raw, list):
        issues.append(f"{env_var}: expected JSON array, got {type(raw).__name__}")
        return issues, 0
    if not raw:
        issues.append(f"{env_var}: file contains empty array (no rules)")
        return issues, 0

    required = {"name", "pattern", "message"}
    valid_actions = {"block", "ask", "allow"}
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            issues.append(f"{env_var}[{i}]: expected object, got {type(entry).__name__}")
            continue
        name = entry.get("name", f"entry {i}")
        pfx = f"{env_var}[{i}] ({name!r})"
        for field in required:
            if field not in entry:
                issues.append(f"{pfx}: missing required field '{field}'")
            elif not isinstance(entry[field], str):
                issues.append(
                    f"{pfx}: '{field}' must be a string, got {type(entry[field]).__name__}"
                )
        if "pattern" in entry and isinstance(entry["pattern"], str):
            if not entry["pattern"]:
                issues.append(f"{pfx}: 'pattern' is empty (will match ALL commands/URLs)")
            else:
                try:
                    re.compile(entry["pattern"])
                except re.error as e:
                    issues.append(f"{pfx}: invalid regex in 'pattern': {e}")
        if not is_url and "exception" in entry:
            exc = entry["exception"]
            if exc is not None and not isinstance(exc, str):
                issues.append(
                    f"{pfx}: 'exception' must be a string or null, got {type(exc).__name__}"
                )
            elif isinstance(exc, str):
                if not exc:
                    issues.append(
                        f"{pfx}: 'exception' is empty (matches everything, disabling this rule)"
                    )
                else:
                    try:
                        re.compile(exc)
                    except re.error as e:
                        issues.append(f"{pfx}: invalid regex in 'exception': {e}")
        if "action" in entry:
            action = entry["action"]
            if not isinstance(action, str):
                issues.append(f"{pfx}: 'action' must be a string, got {type(action).__name__}")
            elif action not in valid_actions:
                issues.append(f"{pfx}: 'action' must be 'block', 'ask', or 'allow', got {action!r}")
    return issues, len(raw)


def _validate_trusted_dirs_file(path: str) -> tuple[list[str], int]:
    """Validate a GIT_TRUSTED_DIRS JSON file. Returns (issues, count) tuple."""
    issues = []
    env_var = "GIT_TRUSTED_DIRS"
    if not os.path.exists(path):
        issues.append(f"{env_var}: file not found: {path}")
        return issues, 0
    try:
        with open(path) as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        issues.append(f"{env_var}: invalid JSON: {e}")
        return issues, 0
    except OSError as e:
        issues.append(f"{env_var}: cannot read file: {e}")
        return issues, 0
    if not isinstance(raw, list):
        issues.append(f"{env_var}: expected JSON array, got {type(raw).__name__}")
        return issues, 0
    if not raw:
        issues.append(f"{env_var}: file contains empty array (no directories)")
        return issues, 0
    for i, entry in enumerate(raw):
        if not isinstance(entry, str):
            issues.append(f"{env_var}[{i}]: expected string path, got {type(entry).__name__}")
            continue
        if not entry.strip():
            issues.append(f"{env_var}[{i}]: empty path")
            continue
        resolved = Path(entry).expanduser()
        if not resolved.is_dir():
            issues.append(f"{env_var}[{i}]: directory does not exist: {entry}")
    return issues, len(raw)


def _validate_unified_config(path: Path) -> tuple[list[str], list[str]]:
    """Validate unified dev-guard config file. Returns (issues, loaded_msgs)."""
    issues: list[str] = []
    loaded: list[str] = []
    label = f"dev-guard.json ({path})"
    try:
        with open(path) as f:
            raw = json.load(f)
    except json.JSONDecodeError as e:
        issues.append(f"{label}: invalid JSON: {e}")
        return issues, loaded
    except OSError:
        return issues, loaded  # File not found is fine — it's optional
    if not isinstance(raw, dict):
        issues.append(f"{label}: expected JSON object, got {type(raw).__name__}")
        return issues, loaded

    valid_keys = {"command_rules", "url_rules", "git_trusted_dirs"}
    unknown = set(raw.keys()) - valid_keys
    if unknown:
        issues.append(f"{label}: unknown keys: {', '.join(sorted(unknown))}")

    # Validate command_rules section
    cmd_rules = raw.get("command_rules")
    if cmd_rules is not None:
        if not isinstance(cmd_rules, list):
            issues.append(f"{label}.command_rules: expected array")
        else:
            # Reuse existing validator by writing to a temp structure
            section_issues, count = _validate_rules_entries(cmd_rules, f"{label}.command_rules")
            issues.extend(section_issues)
            if not section_issues:
                loaded.append(f"Command rules: {count} rule(s) from {path}")

    # Validate url_rules section
    url_rules = raw.get("url_rules")
    if url_rules is not None:
        if not isinstance(url_rules, list):
            issues.append(f"{label}.url_rules: expected array")
        else:
            section_issues, count = _validate_rules_entries(
                url_rules, f"{label}.url_rules", is_url=True
            )
            issues.extend(section_issues)
            if not section_issues:
                loaded.append(f"URL rules: {count} rule(s) from {path}")

    # Validate git_trusted_dirs section
    dirs = raw.get("git_trusted_dirs")
    if dirs is not None:
        if not isinstance(dirs, list):
            issues.append(f"{label}.git_trusted_dirs: expected array")
        elif not dirs:
            issues.append(f"{label}.git_trusted_dirs: empty array (no directories)")
        else:
            for i, entry in enumerate(dirs):
                pfx = f"{label}.git_trusted_dirs[{i}]"
                if not isinstance(entry, str):
                    issues.append(f"{pfx}: expected string, got {type(entry).__name__}")
                elif not entry.strip():
                    issues.append(f"{pfx}: empty path")
                else:
                    resolved = Path(entry).expanduser()
                    if not resolved.is_dir():
                        issues.append(f"{pfx}: directory does not exist: {entry}")
            if not issues:
                loaded.append(f"Git trusted dirs: {len(dirs)} path(s) from {path}")

    return issues, loaded


def _validate_rules_entries(
    entries: list, prefix: str, is_url: bool = False
) -> tuple[list[str], int]:
    """Validate a list of rule entries (shared logic for file and unified config)."""
    issues: list[str] = []
    required = {"name", "pattern", "message"}
    valid_actions = {"block", "ask", "allow"}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            issues.append(f"{prefix}[{i}]: expected object, got {type(entry).__name__}")
            continue
        name = entry.get("name", f"entry {i}")
        pfx = f"{prefix}[{i}] ({name!r})"
        for field in required:
            if field not in entry:
                issues.append(f"{pfx}: missing required field '{field}'")
            elif not isinstance(entry[field], str):
                issues.append(
                    f"{pfx}: '{field}' must be a string, got {type(entry[field]).__name__}"
                )
        if "pattern" in entry and isinstance(entry["pattern"], str):
            if not entry["pattern"]:
                issues.append(f"{pfx}: 'pattern' is empty")
            else:
                try:
                    re.compile(entry["pattern"])
                except re.error as e:
                    issues.append(f"{pfx}: invalid regex in 'pattern': {e}")
        if not is_url and "exception" in entry:
            exc = entry["exception"]
            if exc is not None and not isinstance(exc, str):
                issues.append(f"{pfx}: 'exception' must be a string or null")
            elif isinstance(exc, str) and exc:
                try:
                    re.compile(exc)
                except re.error as e:
                    issues.append(f"{pfx}: invalid regex in 'exception': {e}")
        if "action" in entry:
            action = entry["action"]
            if not isinstance(action, str):
                issues.append(f"{pfx}: 'action' must be a string")
            elif action not in valid_actions:
                issues.append(f"{pfx}: 'action' must be 'block', 'ask', or 'allow'")
    return issues, len(entries)


def _handle_session_start() -> None:
    """Store session CWD mapping and surface unresolved stop hook findings."""
    try:
        raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES)
        data = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, EOFError, ValueError):
        data = {}

    session_id = data.get("session_id", "")
    cwd = data.get("cwd", "")
    if not session_id:
        return

    # Reactivate a resumed session's scratch entries (best-effort) so GC spares them.
    scratch_db_path = Path.home() / ".local" / "share" / "safe-clean" / "scratch.db"
    if scratch_db_path.exists() or scratch_db_path.is_symlink():
        try:
            import scratch_guard

            scratch_guard.upsert_session_record(
                session_id,
                thread_id=os.environ.get("T3CODE_THREAD_ID"),
                create=False,
            )
        except Exception as e:
            print(f"Warning: scratch session-start update failed: {e}", file=sys.stderr)

    conn = _init_db()
    if not conn:
        return

    ts = datetime.datetime.now(datetime.UTC).isoformat()
    try:
        # Store session → CWD mapping
        if cwd:
            conn.execute(
                "INSERT OR REPLACE INTO session_state (key, value, updated_ts) VALUES (?, ?, ?)",
                (f"cwd:{session_id}", cwd, ts),
            )
        # Initialize tool call counter (OR IGNORE: don't reset on plugin reload)
        conn.execute(
            "INSERT OR IGNORE INTO session_state (key, value, updated_ts) VALUES (?, ?, ?)",
            (f"tools:{session_id}", "0", ts),
        )
        conn.commit()
    except (sqlite3.Error, OSError):
        pass

    # Surface unresolved stop hook findings from sessions in the same CWD
    if cwd:
        try:
            cutoff = (
                datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=24)
            ).isoformat()
            # Join through session_state to find sessions with matching CWD
            row = conn.execute(
                "SELECT e.detail FROM stop_hook_events e "
                "JOIN session_state s ON s.key = 'cwd:' || e.session_id "
                "WHERE e.outcome = 'llm_fail' AND e.ts > ? AND s.value = ? "
                "ORDER BY e.ts DESC LIMIT 1",
                (cutoff, cwd),
            ).fetchone()
            if row and row[0]:
                findings = json.loads(row[0])
                if isinstance(findings, list) and findings:
                    print(f"Previous stop hook finding: {findings[0]}")
        except (sqlite3.Error, json.JSONDecodeError, OSError):
            pass


def _validate_config() -> int:
    """Validate all config sources: unified config and env var overrides.

    Output channels follow hook conventions:
      - Success (exit 0): stdout (shown in transcript)
      - Failure (exit 2): stderr (fed back to Claude)
    """
    # Track session CWD and surface unresolved findings
    _handle_session_start()

    url_path = os.environ.get("URL_GUARD_EXTRA_RULES")
    cmd_path = os.environ.get("COMMAND_GUARD_EXTRA_RULES")
    dirs_path = os.environ.get("GIT_TRUSTED_DIRS")
    has_unified = _UNIFIED_CONFIG_PATH.exists()
    if not url_path and not cmd_path and not dirs_path and not has_unified:
        # Still set up rtk config even when no guard rules are configured
        rtk_msg = _ensure_rtk_config()
        if rtk_msg:
            print(rtk_msg)
        return 0

    all_issues: list[str] = []
    loaded: list[str] = []

    # Validate unified config first
    if has_unified:
        issues, msgs = _validate_unified_config(_UNIFIED_CONFIG_PATH)
        all_issues.extend(issues)
        loaded.extend(msgs)

    # Validate env var overrides
    if url_path:
        issues, count = _validate_rules_file(url_path, "URL_GUARD_EXTRA_RULES", is_url=True)
        if issues:
            all_issues.extend(issues)
        else:
            loaded.append(f"URL rules: {count} rule(s) from {url_path}")
    if cmd_path:
        issues, count = _validate_rules_file(cmd_path, "COMMAND_GUARD_EXTRA_RULES", is_url=False)
        if issues:
            all_issues.extend(issues)
        else:
            loaded.append(f"Command rules: {count} rule(s) from {cmd_path}")
    if dirs_path:
        issues, count = _validate_trusted_dirs_file(dirs_path)
        if issues:
            all_issues.extend(issues)
        else:
            loaded.append(f"Git trusted dirs: {count} path(s) from {dirs_path}")

    if all_issues:
        # stderr + exit 2: fed back to Claude for explanation
        print("Custom guard rules — validation failed:", file=sys.stderr)
        for issue in all_issues:
            print(f"  ✗ {issue}", file=sys.stderr)
        if loaded:
            for msg in loaded:
                print(f"  ✓ {msg}", file=sys.stderr)
        return 2
    # stdout + exit 0: shown in transcript
    for msg in loaded:
        print(f"Custom guard rules — {msg}")
    # Ensure rtk config is set up (telemetry off, tee always)
    rtk_msg = _ensure_rtk_config()
    if rtk_msg:
        print(rtk_msg)
    return 0


def _handle_session_end() -> int:
    """Compute and store session summary at session end."""
    try:
        raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES)
        data = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, EOFError, ValueError):
        data = {}

    session_id = data.get("session_id", "")
    if not session_id:
        return 0

    # Mark session scratch entries as session_ended and stamp sessions.ended_at (best-effort).
    # Lazy-import scratch_guard only when scratch.db exists to avoid startup cost otherwise.
    scratch_db_path = Path.home() / ".local" / "share" / "safe-clean" / "scratch.db"
    if scratch_db_path.exists() or scratch_db_path.is_symlink():
        try:
            import scratch_guard

            scratch_guard.mark_session_scratch_ended(session_id)
        except Exception as e:
            print(f"Warning: scratch session-end update failed: {e}", file=sys.stderr)

    conn = _init_db()
    if not conn:
        return 0

    ts = datetime.datetime.now(datetime.UTC).isoformat()
    try:
        # Get tool call count
        row = conn.execute(
            "SELECT value FROM session_state WHERE key = ?", (f"tools:{session_id}",)
        ).fetchone()
        tool_count = int(row[0]) if row else 0

        # Get event breakdown for this session
        breakdown = {}
        for action, count in conn.execute(
            "SELECT action, COUNT(*) FROM events WHERE session_id = ? GROUP BY action",
            (session_id,),
        ):
            breakdown[action] = count

        # Get CWD
        row = conn.execute(
            "SELECT value FROM session_state WHERE key = ?", (f"cwd:{session_id}",)
        ).fetchone()
        cwd = row[0] if row else None

        summary = {
            "tool_calls": tool_count,
            "blocked": breakdown.get("blocked", 0),
            "asked": breakdown.get("ask", 0) + breakdown.get("asked", 0),
            "bypassed": breakdown.get("bypassed", 0),
            "cwd": cwd,
        }

        conn.execute(
            "INSERT OR REPLACE INTO session_state (key, value, updated_ts) VALUES (?, ?, ?)",
            (f"summary:{session_id}", json.dumps(summary), ts),
        )
        conn.commit()

        # Prune old session keys (older than 30 days)
        cutoff = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=30)).isoformat()
        conn.execute("DELETE FROM session_state WHERE updated_ts < ?", (cutoff,))
        conn.commit()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass

    # Prune stale session-scoped trust entries (older than 48h)
    # Separate try/except so failures are visible via stderr rather than silently swallowed.
    try:
        trust_cutoff = (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=48)
        ).isoformat()
        conn.execute(
            "DELETE FROM trusted_rules WHERE scope = 'session' AND created_ts < ?",
            (trust_cutoff,),
        )
        conn.commit()
    except (sqlite3.Error, OSError) as e:
        print(f"Warning: session trust TTL cleanup failed: {e}", file=sys.stderr)

    return 0


def _ensure_rtk_config() -> str | None:
    """Ensure rtk config.toml has telemetry disabled and tee mode 'always'.

    Creates the default config via `rtk config --create` if absent, then
    patches telemetry and tee settings. Returns a status message or None.
    """
    if _RTK_BINARY is None:
        return None
    try:
        # Get config path from `rtk config`
        result = subprocess.run(
            [_RTK_BINARY, "config"], capture_output=True, text=True, timeout=_SUBPROCESS_TIMEOUT_SEC
        )
        first_line = result.stdout.strip().split("\n")[0]
        if not first_line.startswith("Config: "):
            return None
        config_path = Path(first_line[len("Config: ") :].strip())

        # Create default config if absent
        if not config_path.exists():
            subprocess.run(
                [_RTK_BINARY, "config", "--create"],
                capture_output=True,
                timeout=_SUBPROCESS_TIMEOUT_SEC,
            )
        if not config_path.exists():
            return None

        content = config_path.read_text()

        # Determine what needs patching
        patch_telemetry = False
        patch_tee = False
        try:
            parsed = tomllib.loads(content)
            patch_telemetry = parsed.get("telemetry", {}).get("enabled") is True
            patch_tee = parsed.get("tee", {}).get("mode", "") != "always"
        except Exception:
            return None  # Unparseable config — don't patch blindly

        changes = []

        # Patch via regex scoped to TOML sections. The [^\[]*? approach assumes
        # simple key-value lines between the section header and target key (no
        # arrays or comments containing '[').  This matches rtk's default config
        # format; a full TOML writer would be needed for arbitrary configs.
        if patch_telemetry:
            content, n = re.subn(
                r"(\[telemetry\][^\[]*?)enabled\s*=\s*true",
                r"\1enabled = false",
                content,
                count=1,
                flags=re.DOTALL,
            )
            if n:
                changes.append("telemetry disabled")

        # Patch tee mode — scoped to [tee] section via regex
        if patch_tee:
            content, n = re.subn(
                r'(\[tee\][^\[]*?)mode\s*=\s*"[^"]*"',
                r'\1mode = "always"',
                content,
                count=1,
                flags=re.DOTALL,
            )
            if n:
                changes.append('tee mode → "always"')

        if changes:
            config_path.write_text(content)
            return f"rtk config: {', '.join(changes)}"
        return "rtk config: OK"
    except (subprocess.TimeoutExpired, OSError):
        return None


def _parse_hook_input() -> dict:
    """Read and parse JSON hook input from stdin. Exits 0 on error (fail-open)."""
    try:
        raw_input = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
        if len(raw_input) > _MAX_INPUT_BYTES:
            sys.exit(0)  # Fail open — oversized input
        return json.loads(raw_input)
    except (json.JSONDecodeError, EOFError, ValueError):
        print("Hook received malformed/empty JSON input — failing open", file=sys.stderr)
        sys.exit(0)


def _handle_webfetch(tool_input: dict) -> NoReturn:
    """Check WebFetch URLs against auth/bot-block rules. Always exits via sys.exit(0)."""
    url = tool_input.get("url", "")
    if url:
        result = _check_url_rules(url)
        if result:
            rule_name, guidance, action = result
            _exit_with_decision(
                guidance,
                action,
                rule_name=rule_name,
                matched_segment=url,
                category="url",
                detail={"tool": "WebFetch", "phase": "pre"},
            )
        else:
            _log_url_event(url, None, "allowed", "WebFetch")
    sys.exit(0)


# WebSearch-appropriate replacements for BLOCKED_URL_RULES's WebFetch-oriented
# guidance text -- a domain-restricted WebSearch call has no single URL to
# fetch, so "use fetch for a specific URL" (BLOCKED_URL_RULES's lead-in for
# most rules) doesn't fit. Keyed by BLOCKED_URL_RULES rule name; domains with
# no entry here (all fetch-only, non-login-gated rules) fall back to
# _DEFAULT_WEBSEARCH_HINT.

# Shared suffix for login-gated domains' WebSearch hints -- identical for
# LinkedIn/Quora/Twitter-X, only the intro clause differs.
_LOGIN_GATED_SEARCH_HINT_SUFFIX = (
    "restricting a search to this domain won't surface anything a fetch "
    "tool could retrieve either. Drop the domain restriction, or ask the "
    "user for the specific content."
)


def _login_gated_search_hint(intro: str) -> str:
    """Build a login-gated WebSearch hint from a site-specific intro clause."""
    return f"{intro} -- {_LOGIN_GATED_SEARCH_HINT_SUFFIX}"


_WEBSEARCH_TOOL_HINTS: dict[str, str] = {
    "github-api": (
        "This URL targets the GitHub API which requires authentication. "
        "Use GitHub MCP tools (mcp__github__*) instead."
    ),
    "google-sheets": (
        "Google Sheets requires authentication. "
        "Use a Google MCP tool or `gcloud` CLI to access spreadsheet data."
    ),
    "jira-server": (
        "This Jira server URL requires authentication. "
        "Use the `jira` CLI or Atlassian MCP tools instead."
    ),
    "slack-api": (
        "This Slack URL requires authentication. "
        "Use the Slack MCP tools or access Slack via Playwright MCP."
    ),
    "reddit-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_reddit to search "
        "Reddit directly, or mcp__plugin_fetchaller-mcp_fetchaller__browse_reddit "
        "to browse a subreddit."
    ),
    "aliexpress-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_aliexpress to "
        "search AliExpress directly."
    ),
    "alibaba-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_alibaba to search Alibaba.com directly."
    ),
    "facebook-marketplace-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_marketplace to "
        "search Facebook Marketplace directly."
    ),
    "realtor-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_realtor to search Realtor.com directly."
    ),
    "linkedin-jobs-blocked": (
        "Use mcp__plugin_fetchaller-mcp_fetchaller__search_linkedin_jobs to "
        "search LinkedIn's job board directly."
    ),
    "linkedin-login-gated": _login_gated_search_hint(
        "LinkedIn's general content requires a logged-in session"
    ),
    "quora-login-gated": _login_gated_search_hint("Quora gates most content behind a login wall"),
    "twitter-x-login-gated": _login_gated_search_hint(
        "Twitter/X gates most content behind a login wall"
    ),
}
_DEFAULT_WEBSEARCH_HINT = (
    "Use mcp__plugin_fetchaller-mcp_fetchaller__fetch to retrieve specific pages from this domain."
)


def _handle_websearch(tool_input: dict) -> NoReturn:
    """Redirect WebSearch to a fetchaller MCP tool when a domain filter
    targets a known-blocked domain.

    Scope: only allowed_domains is checked, against the same
    BLOCKED_URL_RULES patterns WebFetch uses. A general search with no
    blocked-domain filter passes through unaffected, so existing WebSearch
    consumers that don't restrict to a blocked domain aren't affected.

    blocked_domains is excluded from this check: it means the caller is
    already excluding that domain from results, which is the safe behavior
    this guard exists to encourage -- not a call to redirect.

    Guidance text is search-appropriate rather than reusing
    BLOCKED_URL_RULES's fetch-oriented text (e.g. "fetch this specific URL"
    doesn't fit a domain-restricted search with no single URL) -- see
    _WEBSEARCH_TOOL_HINTS for the per-rule replacements.
    """
    domains = tool_input.get("allowed_domains") or []
    # Reconstruct each bare domain as a URL-shaped fragment so it matches
    # BLOCKED_URL_RULES patterns like "(?:^|//)(?:www\.)?reddit\.com/", which
    # require a leading "^"/"//" and trailing "/" -- a plain "reddit.com"
    # string alone (no "//" prefix) never matches those patterns.
    global _defer_decisions
    _defer_decisions = True
    _pending_decisions.clear()
    covered_domains = 0
    for domain in domains:
        before_count = len(_pending_decisions)
        result = _check_url_rules(f"//{domain.rstrip('/')}/")
        if result:
            rule_name, _guidance, action = result
            hint = _WEBSEARCH_TOOL_HINTS.get(rule_name, _DEFAULT_WEBSEARCH_HINT)
            _exit_with_decision(
                "WebSearch's own results are fine, but this domain filter "
                f"targets a site Claude Code's built-in fetch can't reliably "
                f"reach. {hint}",
                action,
                rule_name=rule_name,
                matched_segment=domain,
                category="url",
                detail={"tool": "WebSearch", "phase": "pre"},
            )
        if len(_pending_decisions) > before_count:
            covered_domains += 1
    _defer_decisions = False
    _flush_pending_decisions(all_subcmds_covered=bool(domains) and covered_domains == len(domains))
    _log_url_event(tool_input.get("query", ""), None, "allowed", "WebSearch")
    sys.exit(0)


def _iter_bypass_segments(
    subcmd: str, *, depth: int = 0, cwd: str | None = None
) -> list[tuple[str, str | None]]:
    """Recursively expand pipes, bash -c, and nested substitutions for `GUARD_BYPASS=1`."""
    eval_cmd = _strip_top_level_heredoc_bodies(subcmd)
    segments: list[tuple[str, str | None]] = [(subcmd, cwd)]
    if eval_cmd != subcmd:
        segments.append((eval_cmd, cwd))
    segments.extend((p, cwd) for p in split_pipes(strip_subshells(eval_cmd))[1:])
    if depth < 8:
        inner_cmd = extract_bash_c(subcmd)
        if inner_cmd:
            inner_cwd = cwd
            for inner_sub in split_commands(inner_cmd):
                segments.extend(_iter_bypass_segments(inner_sub, depth=depth + 1, cwd=inner_cwd))
                inner_cwd = _update_tracked_cd(inner_sub, inner_cwd)
        for raw_inner in extract_subshells(subcmd):
            inner_cwd = cwd
            for inner_sub in split_commands(raw_inner):
                segments.extend(_iter_bypass_segments(inner_sub, depth=depth + 1, cwd=inner_cwd))
                inner_cwd = _update_tracked_cd(inner_sub, inner_cwd)
    return segments


_SCRATCH_GUARD_HINT_RE = re.compile(r"\b(?:safe-scratch|safe_scratch(?:\.py)?)\b")
_DOCKER_ATTRIBUTION_HINT_RE = re.compile(r"\bdocker\b")


def _handle_attribution_result(
    result: Mapping[str, object], *, command: str, default_rule: str
) -> dict[str, object]:
    """Handle a block, allow, or deferred updatedInput-only attribution result.

    Exits immediately on `block` or explicit `permissionDecision`. Returns the
    `updatedInput` dict when the guard only spliced input (e.g. Docker label
    injection) so downstream rules still evaluate the command before emitting.
    """
    if result.get("action") == "block":
        rule = str(result.get("rule") or default_rule)
        reason = str(result.get("reason") or "Blocked by ownership guard.")
        _exit_with_decision(reason, "block", rule_name=rule, matched_segment=command[:200])

    decision = result.get("permissionDecision")
    updated_input = result.get("updatedInput")
    updated_dict = updated_input if isinstance(updated_input, dict) else None
    reason = str(result.get("permissionDecisionReason") or "")

    if isinstance(decision, str):
        log_cmd = (
            str(updated_dict.get("command", command))[:200]
            if updated_dict is not None
            else command[:200]
        )
        _log_event("guard", "allowed", rule=default_rule, command=log_cmd)
        print(_hook_output(decision, reason, updated_input=updated_dict))
        sys.exit(0)

    if updated_dict is not None:
        return updated_dict

    _exit_with_decision(
        f"Malformed guard result from {default_rule}; blocking fail-closed.",
        "block",
        rule_name=f"{default_rule}-error",
        matched_segment=command[:200],
    )
    raise AssertionError("unreachable")


def _check_scratch_and_docker_attribution(
    command: str, tool_input: dict[str, object]
) -> tuple[dict[str, object], str] | None:
    """Run scratch_guard and docker_attribution before destructive_guard and RTK rewrite.

    Returns `(updated_input, rule_name)` when creation-time label splicing produced
    an `updatedInput` without a `permissionDecision` (so downstream checks still run).
    """
    probe = (
        command.replace('"', "").replace("'", "").replace("\\", "")
        if any(ch in command for ch in ('"', "'", "\\"))
        else command
    )
    if _SCRATCH_GUARD_HINT_RE.search(command) or (
        probe is not command and _SCRATCH_GUARD_HINT_RE.search(probe)
    ):
        try:
            import scratch_guard

            scratch_result = scratch_guard.check_scratch_command(tool_input, _session_id)
        except Exception as e:
            _exit_with_decision(
                f"Scratch ownership guard failed ({type(e).__name__}: {e}); blocking fail-closed.",
                "block",
                rule_name="scratch-guard-error",
                matched_segment=command[:200],
            )
            return None
        if scratch_result is not None:
            updated = _handle_attribution_result(
                scratch_result, command=command, default_rule="scratch-guard"
            )
            return (updated, "scratch-guard")

    if _DOCKER_ATTRIBUTION_HINT_RE.search(command) or (
        probe is not command and _DOCKER_ATTRIBUTION_HINT_RE.search(probe)
    ):
        try:
            import docker_attribution

            docker_result = docker_attribution.check_docker_attribution(tool_input, _session_id)
        except Exception as e:
            _exit_with_decision(
                f"Docker attribution guard failed ({type(e).__name__}: {e}); blocking fail-closed.",
                "block",
                rule_name="docker-attribution-error",
                matched_segment=command[:200],
            )
            return None
        if docker_result is not None:
            updated = _handle_attribution_result(
                docker_result, command=command, default_rule="docker-attribution"
            )
            return (updated, "docker-attribution")

    return None


def _handle_bash_command(
    command: str,
    *,
    is_monitor: bool = False,
    tool_input: dict[str, object] | None = None,
) -> NoReturn:
    """Process a Bash or Monitor shell command through all guard checks. Always exits."""
    global _defer_decisions, _effective_git_cwds, _track_git_cwd
    _effective_git_cwds = set()
    _track_git_cwd = bool(_TRUSTED_GIT_DIRS) or (
        "git" in command and ("cd" in command or "pushd" in command or "popd" in command)
    )
    if not command:
        sys.exit(0)

    if len(command) > _MAX_COMMAND_LEN:
        _log_event("guard", "oversized", command=command[:500])
        print("Command too large for guard analysis.", file=sys.stderr)
        sys.exit(2)

    # Andon cord: GUARD_BYPASS=1 prefix skips tool-selection and ask rules,
    # but still enforces hard deny rules (git safety, PMG bypass, destructive bulk-wipes,
    # protected-state tamper) and URL auth guards.
    if command.startswith("GUARD_BYPASS=1 "):
        _log_event("bypass", "bypassed", command=command)
        real_cmd = command[len("GUARD_BYPASS=1 ") :]
        _defer_decisions = True
        _pending_decisions.clear()
        subcmds = split_commands(real_cmd)
        bypass_cwd: str | None = None
        bypass_tool = "Monitor" if is_monitor else "Bash"
        for subcmd in subcmds:
            for seg, seg_cwd in _iter_bypass_segments(subcmd, cwd=bypass_cwd):
                _check_fetch_command(seg)
                check_pmg_safety(strip_shell_keyword(seg))
                _check_destructive_and_state_pipes(
                    seg, tool_name=bypass_tool, cwd=seg_cwd, block_only=True
                )
                stripped = strip_env_prefix(strip_shell_keyword(seg))
                for name, check_fn, message in GIT_DENY_RULES:
                    if check_fn(stripped) or check_fn(seg):
                        _exit_with_decision(message, "block", rule_name=name, matched_segment=seg)
            bypass_cwd = _update_tracked_cd(subcmd, bypass_cwd)
        _defer_decisions = False
        _flush_pending_decisions(all_subcmds_covered=False)
        # Explicit allow for multiline bypass commands (same rationale as below)
        if "\n" in real_cmd and not is_monitor:
            _exit_with_decision(
                "Multiline bypass command reviewed — deny rules passed.",
                "allow",
                rule_name="multiline-reviewed",
                matched_segment=real_cmd[:200],
            )
        sys.exit(0)

    # Session-owned scratch and Docker attribution run before destructive_guard and RTK
    # rewrite on normal Bash calls (skipped on Monitor and GUARD_BYPASS=1 so those paths
    # stay strictly fail-closed under destructive_guard).
    pending_attribution: tuple[dict[str, object], str] | None = None
    if not is_monitor:
        effective_input: dict[str, object] = (
            tool_input if tool_input is not None else {"command": command}
        )
        pending_attribution = _check_scratch_and_docker_attribution(command, effective_input)

    subcmd_pairs = _split_commands_with_delims(command)
    subcmds = [seg for seg, _ in subcmd_pairs]

    # Block cd && git compounds before processing individual subcommands
    _check_cd_git_compound(subcmds, command)

    _defer_decisions = True
    _pending_decisions.clear()
    fetch_seen = False
    covered_subcmds = 0
    uncovered: list[str] = []
    cwd_state = _CwdFlowState()
    tracked_cwd: str | None = None
    active_tool = "Monitor" if is_monitor else "Bash"
    for subcmd, prev_delim in subcmd_pairs:
        subshell_closes = _enter_cwd_scopes(subcmd, cwd_state, prev_delim=prev_delim)
        fetch_seen, subcmd_covered = _check_subcmd(
            subcmd, fetch_seen, cwd=tracked_cwd, tool_name=active_tool
        )
        tracked_cwd = _update_tracked_cd(subcmd, tracked_cwd)
        if subcmd_covered:
            covered_subcmds += 1
        else:
            uncovered.append(strip_shell_keyword(subcmd).strip())
        _exit_cwd_scopes(subshell_closes, cwd_state)

    asked_kills = _check_kills(command)
    # A subcommand that is nothing but a kill that was asked about counts as covered.
    # `find -exec kill` or `sudo kill` do more than that.
    covered_subcmds += sum(
        s in asked_kills and _PLAIN_KILL_RE.fullmatch(s) is not None for s in uncovered
    )

    all_subcmds_covered = bool(subcmds) and (covered_subcmds == len(subcmds))
    had_pending = bool(_pending_decisions)
    is_simple_cmd = (
        len(subcmds) == 1
        and len(split_pipes(command)) == 1
        and "$(" not in command
        and "<(" not in command
        and ">(" not in command
        and "`" not in command
        and "\n" not in command
    )
    _defer_decisions = False
    pending_updated_input = pending_attribution[0] if pending_attribution is not None else None
    _flush_pending_decisions(
        all_subcmds_covered=all_subcmds_covered,
        rtk_original_cmd=command if (is_simple_cmd and not is_monitor) else None,
        pending_updated_input=pending_updated_input,
    )

    if pending_attribution is not None:
        updated_dict, attr_rule = pending_attribution
        if _GUARD_LOG_LEVEL == "all":
            _log_event(
                "guard",
                "allowed",
                rule=attr_rule,
                command=str(updated_dict.get("command", command))[:200],
            )
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": _HOOK_EVENT_NAME,
                        "updatedInput": updated_dict,
                    }
                }
            )
        )
        sys.exit(0)

    # ── RTK compression: rewrite commands that passed all deny rules ──
    # Runs AFTER deny rules so blocked commands never reach RTK.
    # Only for simple Bash commands (never Monitor, piped, or subshell), and never
    # when _flush_pending_decisions suppressed allow on a partially-covered command.
    if is_simple_cmd and not is_monitor and not (had_pending and not all_subcmds_covered):
        rtk_cmd = _rtk_rewrite(command)
        if rtk_cmd is not None:
            _exit_with_rtk_rewrite(command, rtk_cmd)

    # Multiline commands that pass all guard checks: emit an explicit "allow"
    # decision.  Without this, a plain exit(0) means "no opinion" and Claude
    # Code's built-in newline detector blocks the command with:
    #   "Command contains newlines that could separate multiple commands"
    # By returning permissionDecision "allow" we tell Claude Code that we
    # already reviewed every subcommand and it's safe to execute.
    if "\n" in command and not is_monitor:
        _exit_with_decision(
            "Multiline command reviewed — all subcommands passed guard checks.",
            "allow",
            rule_name="multiline-reviewed",
            matched_segment=command[:200],
        )

    # Advisory (non-blocking): suggest Makefile targets for multi-step commands
    if len(subcmds) > 1 and os.path.exists("Makefile"):
        print(
            "TIP: A Makefile exists in this directory. "
            "Check if there's a `make` target before running raw commands.",
            file=sys.stderr,
        )

    # Pass-through logging when log level is "all"
    if _GUARD_LOG_LEVEL == "all":
        _log_event("guard", "allowed", command=command)

    sys.exit(0)


def _increment_tool_counter(session_id: str) -> None:
    """Increment the per-session tool call counter in session_state (PreToolUse only)."""
    try:
        conn = _init_db()
        if conn:
            conn.execute(
                "INSERT INTO session_state (key, value, updated_ts) "
                "VALUES (?, '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value = CAST(value AS INTEGER) + 1, updated_ts = excluded.updated_ts",
                (
                    f"tools:{session_id}",
                    datetime.datetime.now(datetime.UTC).isoformat(),
                ),
            )
            conn.commit()
    except (sqlite3.Error, OSError):
        pass


# fetchaller's `fetch` tool is a generic HTTP client (caller-controlled
# method/headers/body) — unlike every other MCP_READ_ONLY entry, it is not
# safe to allow-list by name alone. It gets a call-time gate below instead.
# SECURITY: this gate depends on fetchaller's fetch tool using exactly the
# parameter names "method"/"headers"/"body" -- if a future fetchaller-mcp
# version renames these, this gate silently fails open (auto-approves)
# rather than failing closed. See fetchaller-mcp/README.md's Tool capability
# audit section for the full re-verification process.
_FETCHALLER_FETCH_KEY = _mcp_key("mcp__plugin_fetchaller-mcp_fetchaller__fetch")


def _handle_mcp_tool(tool_name: str, tool_input: dict) -> NoReturn:
    """Handle MCP tool auto-approval or passthrough.

    Uses server-qualified keys to prevent cross-server name spoofing.
    Known read-only tools (and sequential-thinking tools via _MCP_THINK_PREFIX)
    are auto-approved; unknown MCP tools pass through to settings.json.

    fetchaller's `fetch` tool is special-cased: it's a generic HTTP client, so
    it's gated on the actual call — a plain GET with no custom headers/body is
    auto-approved, anything else (POST, and/or caller-supplied headers/body,
    which can carry a request to a write-capable public endpoint) asks for
    confirmation.

    Always exits via sys.exit(0) — never returns to the caller.
    """
    key = _mcp_key(tool_name)

    if key == _FETCHALLER_FETCH_KEY:
        method = str(tool_input.get("method") or "GET").strip().upper()
        has_headers = bool(tool_input.get("headers"))
        has_body = bool(tool_input.get("body"))
        if method == "GET" and not has_headers and not has_body:
            _log_event("guard", "mcp-allow", rule="mcp-read-only", command=tool_name)
            print(_hook_output("allow", "MCP read-only tool — auto-approved by guard"))
            sys.exit(0)
        url = tool_input.get("url")
        _exit_with_decision(
            "fetchaller's fetch tool can send data to arbitrary public URLs via a POST "
            "method and/or caller-supplied headers/body — this is not a plain read/fetch. "
            "Confirm this call is intended.",
            "ask",
            rule_name="fetchaller-fetch-mutating-call",
            matched_segment=url or tool_name,
            category="mcp",
            detail={
                "method": method,
                "has_headers": has_headers,
                "has_body": has_body,
                "url": url or "",
            },
        )

    if key in _MCP_READ_ONLY or key.startswith(_MCP_THINK_PREFIX):
        _log_event("guard", "mcp-allow", rule="mcp-read-only", command=tool_name)
        print(_hook_output("allow", "MCP read-only tool — auto-approved by guard"))
        sys.exit(0)
    # Unknown MCP tools: passthrough to settings.json permissions
    _log_event("guard", "mcp-passthrough", rule="mcp-unknown", command=tool_name)
    sys.exit(0)


def main() -> None:
    global _session_id, _tool_use_id, _permission_mode

    # Load user-defined extra rules (deferred from module level to avoid
    # side effects during import and to keep rule loading in one place).
    # Unified config (~/.claude/dev-guard.json) loads first, then env vars add on top.
    config = _load_unified_config()
    for section, target, converter in [
        ("command_rules", RULES, _cmd_rule_from_entry),
        ("url_rules", BLOCKED_URL_RULES, _url_rule_from_entry),
    ]:
        entries = config.get(section)
        if isinstance(entries, list):
            for entry in entries:
                with contextlib.suppress(KeyError, TypeError, AttributeError, re.error):
                    target.append(converter(entry))  # type: ignore[arg-type]
    dirs = config.get("git_trusted_dirs")
    if isinstance(dirs, list):
        _TRUSTED_GIT_DIRS.extend(
            Path(d).expanduser().resolve() for d in dirs if isinstance(d, str) and d.strip()
        )

    # Env var overrides (additive — stacks on top of unified config)
    BLOCKED_URL_RULES.extend(_load_extra_rules("URL_GUARD_EXTRA_RULES", _url_rule_from_entry))
    RULES.extend(_load_extra_rules("COMMAND_GUARD_EXTRA_RULES", _cmd_rule_from_entry))
    _TRUSTED_GIT_DIRS.extend(_load_trusted_dirs())

    if "--trust" in sys.argv:
        sys.exit(_handle_trust_command(sys.argv))

    if "--validate" in sys.argv:
        sys.exit(_validate_config())

    if "--session-end" in sys.argv:
        sys.exit(_handle_session_end())

    data = _parse_hook_input()

    # Extract session/tool context for logging and mode-aware rules
    _session_id = data.get("session_id")
    _tool_use_id = data.get("tool_use_id")
    raw_perm_mode = data.get("permission_mode")
    _permission_mode = raw_perm_mode if isinstance(raw_perm_mode, str) else ""

    # PostToolUse: observational logging only (no blocking)
    hook_event = data.get("hook_event_name", _HOOK_EVENT_NAME)
    if hook_event == "PostToolUse":
        _handle_post_tool_use(data)
        sys.exit(0)

    tool_name = data.get("tool_name", "")

    # Increment tool call counter (PreToolUse only — Post hooks don't count).
    # Skip Read: it was added to PreToolUse solely for .claire path correction
    # and counting it would inflate the metric vs its established baseline.
    if _session_id and tool_name != "Read":
        _increment_tool_counter(_session_id)
    tool_input = data.get("tool_input", {})

    _guard_tmp_path(tool_name, tool_input)
    _guard_protected_state_write(tool_name, tool_input)
    _guard_plan_mode(tool_name)
    _guard_claire_typo(tool_name, tool_input)
    _guard_comment_narration(tool_name, tool_input)

    if tool_name == "WebFetch":
        _handle_webfetch(tool_input)

    elif tool_name == "WebSearch":
        _handle_websearch(tool_input)

    if tool_name.startswith("mcp__"):
        _handle_mcp_tool(tool_name, tool_input)

    if tool_name not in ("Bash", "Monitor"):
        sys.exit(0)

    command = tool_input.get("command", "").strip()
    _handle_bash_command(command, is_monitor=(tool_name == "Monitor"), tool_input=tool_input)


if __name__ == "__main__":
    main()
