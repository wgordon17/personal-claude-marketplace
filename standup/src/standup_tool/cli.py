"""Command-line interface for standup-tool."""

from __future__ import annotations

import argparse
import base64
import dataclasses
import html
import importlib.resources
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from standup_tool.collectors import slack_activity
from standup_tool.collectors.google_auth import credentials_path, get_credentials
from standup_tool.collectors.registry import REGISTRY, Ctx, run_all
from standup_tool.config import (
    Config,
    ConfigError,
    config_dir,
    config_path,
    ensure_dir_mode,
    load_config,
    redact_secrets,
    secret_path,
    state_path,
    validate_https_origin_url,
    write_private,
)
from standup_tool.slack_auth import get_slack_credentials, make_session, safe_get, safe_post
from standup_tool.template import Header, load_template
from standup_tool.verify import VERIFY_NAMES, run_verify
from standup_tool.workspace import list_repos

_SECRET_FIELD_NAMES = frozenset({"token", "cookie", "password"})


def _strip_secret_keys(obj: Any) -> Any:
    """Recursively convert Paths/tuples and strip any key named token, cookie, or password."""
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, tuple | list):
        return [_strip_secret_keys(item) for item in obj]
    if isinstance(obj, dict):
        return {
            str(k): _strip_secret_keys(v)
            for k, v in obj.items()
            if str(k).lower() not in _SECRET_FIELD_NAMES
        }
    return obj


def _get_git_config_value(config: Config, key: str) -> str:
    """Return ``git config <key>`` from repos[0], or empty string if unavailable."""
    if not config.repos:
        return ""
    try:
        result = subprocess.run(
            ["git", "config", key],
            cwd=config.repos[0].path,
            capture_output=True,
            text=True,
            timeout=10,
        )
    # tolerant: missing git binary, timeout, or unreadable repo path returns empty string
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _get_author_email(config: Config) -> str:
    """Return configured identity.email or fall back to `git config user.email` in repos[0]."""
    if config.identity.email:
        return config.identity.email
    return _get_git_config_value(config, "user.email")


def _resolve_self_dm(
    explicit_self_dm: str | None,
    config: Config,
    team: Sequence[dict[str, Any]],
) -> str:
    """Resolve self-DM channel label from CLI/config, team identity match, or git user.name."""
    configured = explicit_self_dm or config.collectors.slack.self_dm_name or ""
    if configured:
        return configured

    author_email = _get_author_email(config).strip().lower()
    if author_email and team:
        for member in team:
            emails = (
                str(member.get(field) or "").strip().lower() for field in ("jira_email", "email")
            )
            if author_email in emails:
                name = str(member.get("name") or "").strip()
                if name:
                    return f"DM with {name}"

    git_name = _get_git_config_value(config, "user.name")
    return f"DM with {git_name}" if git_name else ""


_JIRA_CLI_CONFIG = Path("~/.config/.jira/.config.yml")


def _load_jira_cli_config(path: Path | None = None) -> dict[str, Any]:
    """Return the jira-cli config mapping, or {} when it is absent, unreadable, or malformed."""
    cfg_file = (path if path is not None else _JIRA_CLI_CONFIG).expanduser()
    try:
        if cfg_file.exists():
            doc = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                return doc
    # tolerant: an unreadable or malformed jira-cli config is treated as absent
    except (OSError, yaml.YAMLError):
        pass
    return {}


def _get_jira_server(config: Config, jira_cli_config: Path | None = None) -> str:
    """Return configured Jira server URL or read & validate it from jira-cli config."""
    if config.collectors.jira.server:
        return config.collectors.jira.server.rstrip("/")

    raw_server = _load_jira_cli_config(jira_cli_config).get("server")
    if isinstance(raw_server, str) and raw_server.strip():
        server = raw_server.strip().rstrip("/")
        validate_https_origin_url(server, "jira-cli server")
        return server

    raise ConfigError(
        "Jira server URL is not configured; set collectors.jira.server in config.yaml "
        "or configure ~/.config/.jira/.config.yml"
    )


def _parse_date_range(since_raw: str, until_raw: str | None) -> tuple[date, date]:
    try:
        since = date.fromisoformat(since_raw)
    # fatal
    except ValueError:
        sys.stderr.write(
            f"ERROR: Invalid --since date '{since_raw}'. Expected format: YYYY-MM-DD\n"
        )
        sys.exit(1)

    if until_raw:
        try:
            until = date.fromisoformat(until_raw)
        # fatal
        except ValueError:
            sys.stderr.write(
                f"ERROR: Invalid --until date '{until_raw}'. Expected format: YYYY-MM-DD\n"
            )
            sys.exit(1)
        return since, max(since, until)
    return since, max(since, date.today() - timedelta(days=1))


def _collect(args: argparse.Namespace, config: Config) -> None:
    since, until = _parse_date_range(args.since, args.until)

    cfg_dir = config_dir()
    author_email = _get_author_email(config)
    if not author_email:
        logging.warning(
            "author_email is empty; git_activity and gmail will collect all authors' commits"
        )

    try:
        repos = list_repos(config)
    # fatal
    except ConfigError:
        raise
    # fatal
    except Exception as exc:
        raise ConfigError(f"Repository discovery failed: {exc}") from exc

    selected = set(args.collectors) if args.collectors else None
    ctx = Ctx(
        config=config,
        since=since,
        until=until,
        repos=repos,
        author_email=author_email,
        cfg_dir=cfg_dir,
    )
    outputs_by_key, status_by_name = run_all(REGISTRY, ctx, selected)

    output = {"_status": status_by_name, **outputs_by_key}
    _emit_json(output, getattr(args, "output", None), ".collect-output.json")

    summary_tokens = " ".join(
        f"{name}=ran:{st['count']}" if st["state"] == "ran" else f"{name}={st['state']}"
        for name, st in status_by_name.items()
    )
    sys.stderr.write(f"COLLECTION SUMMARY: {summary_tokens}\n")

    any_failed = any(st["state"] == "failed" for st in status_by_name.values())
    if selected is None and not args.no_marker and not any_failed:
        _write_last_run_marker(cfg_dir, until)


_LAST_RUN_FILE = ".last-run"


def _write_last_run_marker(directory: Path, until_date: date) -> None:
    """Write the day after until_date as the next collection start date."""
    marker = directory / _LAST_RUN_FILE
    next_start = until_date + timedelta(days=1)
    try:
        write_private(marker, next_start.isoformat() + "\n")
    # tolerant: a failed last-run marker write only logs a warning
    except (OSError, ConfigError) as exc:
        logging.warning("Failed to write last-run marker: %s", exc)


def _jira_basic_auth() -> str:
    """Build Authorization Basic header from JIRA_API_TOKEN and ~/.config/.jira/.config.yml."""
    token = os.environ.get("JIRA_API_TOKEN", "").strip()
    if not token:
        sys.stderr.write("ERROR: JIRA_API_TOKEN not set\n")
        sys.exit(1)

    raw_login = _load_jira_cli_config().get("login")
    login = raw_login.strip() if isinstance(raw_login, str) else ""

    if not login:
        sys.stderr.write("ERROR: jira-cli login not found\n")
        sys.exit(1)

    creds = base64.b64encode(f"{login}:{token}".encode()).decode()
    return f"Basic {creds}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all 3xx redirects so Authorization headers are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _slack_call(
    session: Any, url: str, what: str, *, json_body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Call a Slack API endpoint (POST when *json_body* is given, else GET) and return
    its JSON. Exits with a redacted error on a transport failure or ``ok: false``."""
    try:
        if json_body is None:
            resp = safe_get(session, url)
        else:
            resp = safe_post(session, url, json=json_body)
        resp.raise_for_status()
    # fatal
    except Exception as exc:
        sys.stderr.write(redact_secrets(f"ERROR: {what} HTTP error: {exc}\n"))
        sys.exit(1)
    data = resp.json()
    if not data.get("ok"):
        sys.stderr.write(f"ERROR: {what} failed: {data.get('error')}\n")
        sys.exit(1)
    return data


def _slack_auth(config: Config) -> tuple:
    """Return (session, user_id), exit on auth failure."""
    creds = get_slack_credentials(config.collectors.slack, secret_path("slack-token"))
    session = make_session(creds)
    auth_data = _slack_call(session, "https://slack.com/api/auth.test", "Slack auth.test")
    return session, auth_data["user_id"]


_INLINE_RE = re.compile(r"(<[^>]+>|:[a-zA-Z0-9_+-]+:)")


def _parse_inline_elements(text: str) -> list[dict]:
    """Parse inline mrkdwn into rich_text elements (text, links, emoji)."""
    elements: list[dict] = []
    last = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > last:
            elements.append({"type": "text", "text": html.unescape(text[last : m.start()])})
        token = m.group()
        if token.startswith("<"):
            inner = token[1:-1]
            if "|" in inner:
                url, label = inner.split("|", 1)
                elements.append({"type": "link", "url": url, "text": html.unescape(label)})
            else:
                elements.append({"type": "link", "url": inner})
        else:
            elements.append({"type": "emoji", "name": token[1:-1]})
        last = m.end()
    if last < len(text):
        elements.append({"type": "text", "text": html.unescape(text[last:])})
    return elements


def _is_section_header(line: str, headers: Sequence[Header]) -> bool:
    """Return True if *line* matches one of the configured template section headers."""
    candidate = html.unescape(line.strip())
    return any(candidate == f"{h.emoji} {h.text}" for h in headers)


def _standup_to_blocks(text: str, headers: Sequence[Header]) -> list[dict]:
    """Convert standup text into Slack Block Kit rich_text blocks."""
    lines = text.split("\n")
    block_elements: list[dict] = []
    current_bullets: list[dict] = []

    def flush_bullets() -> None:
        if current_bullets:
            block_elements.append(
                {
                    "type": "rich_text_list",
                    "style": "bullet",
                    "indent": 0,
                    "border": 0,
                    "elements": list(current_bullets),
                }
            )
            current_bullets.clear()

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush_bullets()
            continue

        if _is_section_header(stripped, headers):
            flush_bullets()
            header_elements = _parse_inline_elements(stripped)
            for el in header_elements:
                if el.get("type") in ("text", "link"):
                    el["style"] = {**(el.get("style") or {}), "bold": True}
            prefix = [{"type": "text", "text": "\n"}] if block_elements else []
            block_elements.append(
                {
                    "type": "rich_text_section",
                    "elements": [*prefix, *header_elements, {"type": "text", "text": "\n"}],
                }
            )
        elif stripped.startswith(("• ", "- ", "* ")):
            bullet_text = stripped[2:]
            current_bullets.append(
                {
                    "type": "rich_text_section",
                    "elements": _parse_inline_elements(bullet_text),
                }
            )
        else:
            flush_bullets()
            content_elements = _parse_inline_elements(stripped)
            block_elements.append(
                {
                    "type": "rich_text_section",
                    "elements": [*content_elements, {"type": "text", "text": "\n"}],
                }
            )

    flush_bullets()
    return [{"type": "rich_text", "elements": block_elements}]


def _post_standup(args: argparse.Namespace, config: Config) -> None:
    """Post standup draft to the user's self-DM for review."""
    standup_file = Path(args.file)

    if not standup_file.exists():
        sys.stderr.write(f"ERROR: Standup file not found: {standup_file}\n")
        sys.exit(1)

    text = standup_file.read_text().strip()
    if not text:
        sys.stderr.write("ERROR: Standup file is empty\n")
        sys.exit(1)

    headers = load_template(config_path(config.standup.template_file)).headers
    session, user_id = _slack_auth(config)

    dm_data = _slack_call(
        session,
        "https://slack.com/api/conversations.open",
        "conversations.open",
        json_body={"users": user_id},
    )
    channel_id = dm_data["channel"]["id"]

    blocks = _standup_to_blocks(text, headers)
    fallback = text.replace("• ", "- ").replace("* ", "- ")

    post_data = _slack_call(
        session,
        "https://slack.com/api/chat.postMessage",
        "chat.postMessage",
        json_body={
            "channel": channel_id,
            "text": fallback,
            "blocks": blocks,
            "unfurl_links": False,
            "unfurl_media": False,
        },
    )

    ts = post_data.get("ts", "")
    sys.stdout.write(f"Posted to self-DM (channel {channel_id}, ts {ts})\n")


def _is_standup(text: str, headers: Sequence[Header]) -> bool:
    """Return True if *text* contains at least two template section header lines."""
    matched = sum(1 for line in text.splitlines() if _is_section_header(line, headers))
    return matched >= 2


def _build_standup_queries(headers: Sequence[Header]) -> list[str]:
    """Derive Slack search queries from each template header's emoji and first two words."""
    queries: list[str] = []
    for h in headers:
        if h.emoji not in queries:
            queries.append(h.emoji)
        two_words = " ".join(h.text.split()[:2])
        if two_words and two_words not in queries:
            queries.append(two_words)
    return queries


def _emit_json(payload: Any, out_arg: str | None, default_name: str) -> None:
    """Write *payload* as JSON to stdout (``-``), *out_arg*, or the default state file."""
    serialized = json.dumps(payload, indent=2, default=str) + "\n"
    if out_arg == "-":
        sys.stdout.write(serialized)
    else:
        write_private(Path(out_arg) if out_arg else state_path(default_name), serialized)


def _message_local_date(msg: dict[str, Any]) -> date | None:
    """Return the local calendar date of a Slack search match from its ``ts`` field."""
    raw_ts = msg.get("ts")
    if not raw_ts or isinstance(raw_ts, bool):
        return None
    try:
        return datetime.fromtimestamp(float(raw_ts)).date()
    # tolerant: malformed or out-of-range Slack timestamps are skipped
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _find_standups_in_range(
    session: Any,
    scope: str,
    queries: Sequence[str],
    headers: Sequence[Header],
    start_date: date,
    until_date: date,
    existing_by_date: dict[str, str] | None = None,
) -> dict[str, str]:
    """Search *scope* once per query over ``[start_date, until_date]`` and bucket standups by
    local calendar date (``YYYY-MM-DD``), keeping the first match per day."""
    by_date: dict[str, str] = dict(existing_by_date) if existing_by_date else {}
    target_days = (until_date - start_date).days + 1
    after_str = (start_date - timedelta(days=2)).isoformat()
    before_str = (until_date + timedelta(days=2)).isoformat()
    delay = slack_activity.REQUEST_DELAY

    for i, sq in enumerate(queries):
        if len(by_date) >= target_days:
            break
        if i > 0:
            time.sleep(delay)
        query = f"{scope} {sq} after:{after_str} before:{before_str}"
        for m in slack_activity.search_messages(session, query, count=100):
            text = m.get("text", "")
            if not _is_standup(text, headers):
                continue
            msg_date = _message_local_date(m)
            if msg_date is None or msg_date < start_date or msg_date > until_date:
                continue
            day_str = msg_date.isoformat()
            if day_str not in by_date:
                by_date[day_str] = text
    return by_date


def _standup_history(args: argparse.Namespace, config: Config) -> None:
    """Fetch recent standup pairs (draft + published) from Slack for edit learning."""
    days = args.days

    if days <= 0:
        sys.stderr.write("ERROR: --days must be a positive integer\n")
        sys.exit(1)
    if days > 90:
        sys.stderr.write("ERROR: --days maximum is 90\n")
        sys.exit(1)

    headers = load_template(config_path(config.standup.template_file)).headers
    standup_queries = _build_standup_queries(headers)
    standup_channels = config.collectors.slack.standup_channels

    session, user_id = _slack_auth(config)

    end = date.today()
    until_date = end - timedelta(days=1)
    start_date = end - timedelta(days=days)
    published_by_date: dict[str, str] = {}

    delay = slack_activity.REQUEST_DELAY
    try:
        drafts_by_date = _find_standups_in_range(
            session,
            f"from:<@{user_id}> to:<@{user_id}>",
            standup_queries,
            headers,
            start_date,
            until_date,
        )

        for ch in standup_channels:
            if len(published_by_date) >= days:
                break
            time.sleep(delay)
            published_by_date = _find_standups_in_range(
                session,
                f"from:<@{user_id}> in:{ch}",
                standup_queries,
                headers,
                start_date,
                until_date,
                existing_by_date=published_by_date,
            )
    # fatal
    except PermissionError as exc:
        sys.stderr.write(redact_secrets(f"ERROR: {exc}\n"))
        sys.exit(1)

    all_dates = sorted(set(drafts_by_date) | set(published_by_date), reverse=True)
    pairs = [
        {
            "date": d,
            "draft": drafts_by_date.get(d, ""),
            "published": published_by_date.get(d, ""),
        }
        for d in all_dates
    ]

    _emit_json(pairs, getattr(args, "output", None), ".standup-history.json")

    sys.stderr.write(
        f"STANDUP HISTORY: {len(pairs)} day(s) with standup data over {days}-day window\n"
    )


def _backlog(args: argparse.Namespace, config: Config) -> None:
    """Move issues to backlog (removes from sprint) via Jira Agile REST API."""
    issues = args.issues
    for key in issues:
        if not re.match(r"^[A-Z][A-Z0-9_]*-[0-9]+$", key):
            sys.stderr.write(f"ERROR: Invalid issue key '{key}'\n")
            sys.exit(1)

    auth_header = _jira_basic_auth()
    server = _get_jira_server(config)
    url = f"{server}/rest/agile/1.0/backlog/issue"

    if getattr(args, "dry_run", False):
        sys.stdout.write(f"POST {url} issues={issues}\n")
        return

    data = json.dumps({"issues": issues}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", auth_header)
    req.add_header("Content-Type", "application/json")

    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        resp = opener.open(req, timeout=30)
        if resp.status == 204:
            for key in issues:
                sys.stdout.write(f"{key}: removed from sprint\n")
        else:
            sys.stdout.write(f"Unexpected status: {resp.status}\n")
    # fatal
    except urllib.error.HTTPError as e:
        body = ""
        if e.fp is not None:
            try:
                body = e.read().decode(errors="replace")
            # tolerant: an unreadable HTTP error body is reported as empty
            except Exception:
                body = ""
        sys.stderr.write(redact_secrets(f"ERROR: {e.code} — {body}\n"))
        sys.exit(1)
    # fatal
    except urllib.error.URLError as e:
        sys.stderr.write(redact_secrets(f"ERROR: {e.reason}\n"))
        sys.exit(1)


def _digest(args: argparse.Namespace, config: Config) -> None:
    """Run entity-linked work-unit grouping on collector JSON."""
    from standup_tool.digest import build_digest, load_team

    json_path = Path(args.file)
    if not json_path.exists():
        sys.stderr.write(f"ERROR: file not found: {json_path}\n")
        sys.exit(1)

    with open(json_path) as f:
        parsed_json = json.load(f)

    team = load_team(config_path("team-members.yaml"))
    since, until = _parse_date_range(args.since, args.until)

    self_dm = _resolve_self_dm(args.self_dm, config, team)

    digest = build_digest(parsed_json, team, since, until, self_dm=self_dm)

    output_path = Path(args.output) if args.output else state_path(".digest.json")
    write_private(output_path, json.dumps(digest, indent=2, default=str) + "\n")

    n_units = len(digest.get("work_units", []))
    n_uncorrelated = len(digest.get("uncorrelated", []))
    sys.stderr.write(
        f"DIGEST: {n_units} work units, {n_uncorrelated} uncorrelated items → {output_path}\n"
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser for standup-tool."""
    parser = argparse.ArgumentParser(
        prog="standup-tool",
        description="Daily standup data collector, digest formatter, and helper CLI.",
    )
    subparsers = parser.add_subparsers(dest="command")

    collect_parser = subparsers.add_parser(
        "collect",
        help="Collect activity data and output JSON",
    )
    collect_parser.add_argument("--since", required=True, help="Start date (YYYY-MM-DD)")
    collect_parser.add_argument(
        "--until",
        default=None,
        help="End date (YYYY-MM-DD), defaults to yesterday",
    )
    collect_parser.add_argument(
        "--collectors",
        nargs="*",
        choices=[c.name for c in REGISTRY],
        default=None,
        help="Collectors to run (default: all)",
    )
    collect_parser.add_argument(
        "--no-marker",
        action="store_true",
        help="Skip writing the last-run marker, even when running all collectors "
        "(for preview/guidance runs that must not shift the next real run's date range)",
    )
    collect_parser.add_argument(
        "--output",
        default=None,
        help="Output file path (default: <config_dir>/.collect-output.json; use '-' for stdout)",
    )

    digest_parser = subparsers.add_parser(
        "digest",
        help="Entity-linked work-unit grouping from collector JSON",
    )
    digest_parser.add_argument("--file", required=True, help="Path to collector JSON output")
    digest_parser.add_argument("--since", required=True, help="Start date (YYYY-MM-DD)")
    digest_parser.add_argument(
        "--until",
        default=None,
        help="End date (YYYY-MM-DD), defaults to yesterday",
    )
    digest_parser.add_argument(
        "--self-dm",
        default=None,
        help="Self-DM channel name to exclude",
    )
    digest_parser.add_argument(
        "--output",
        default=None,
        help="Output file path (default: <config_dir>/.digest.json)",
    )

    post_parser = subparsers.add_parser(
        "post-standup",
        help="Post standup draft to self-DM for review",
    )
    post_parser.add_argument("--file", required=True, help="Path to standup draft file")

    backlog_parser = subparsers.add_parser(
        "backlog",
        help="Move issues to backlog (remove from sprint)",
    )
    backlog_parser.add_argument(
        "issues",
        nargs="+",
        help="Issue keys to move to backlog (e.g. PROJ-123)",
    )
    backlog_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print method, URL, and issue keys without sending the request",
    )

    enrich_parser = subparsers.add_parser(
        "enrich-team",
        help="Populate team-members.yaml from GitHub org + optional LDAP + Slack",
    )
    enrich_parser.add_argument(
        "--org",
        default=None,
        help="GitHub org to enumerate (default: github.org from config)",
    )
    enrich_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print enriched YAML without writing",
    )

    history_parser = subparsers.add_parser(
        "standup-history",
        help="Fetch recent standup draft/published pairs for edit learning",
    )
    history_parser.add_argument(
        "--days",
        type=int,
        default=14,
        help="Days to look back (default: 14)",
    )
    history_parser.add_argument(
        "--output",
        default=None,
        help="Output file path (default: <config_dir>/.standup-history.json; use '-' for stdout)",
    )

    config_parser = subparsers.add_parser(
        "config",
        help="Inspect or validate standup configuration.",
    )
    config_subparsers = config_parser.add_subparsers(dest="config_command")
    config_subparsers.add_parser(
        "show",
        help="Print effective configuration as JSON (without requiring repo paths to exist).",
    )
    config_subparsers.add_parser(
        "validate",
        help="Validate configuration file and repository paths.",
    )
    config_subparsers.add_parser(
        "path",
        help="Print the resolved configuration directory path.",
    )
    config_parser.set_defaults(_config_parser=config_parser)

    verify_parser = subparsers.add_parser(
        "verify",
        help="Verify collector binaries, credentials, LDAP, and Claude Code permissions.",
    )
    verify_parser.add_argument(
        "--only",
        choices=VERIFY_NAMES,
        default=None,
        help="Run only a single verification check.",
    )

    subparsers.add_parser(
        "init",
        help="Initialize config.yaml and template.md in the config directory without overwriting.",
    )

    subparsers.add_parser(
        "google-auth",
        help="Run interactive Google OAuth2 flow (must be run in your own terminal).",
    )

    return parser


def subcommand_names(parser: argparse.ArgumentParser) -> set[str]:
    """Return the set of top-level subcommand names registered on *parser*."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices.keys())
    return set()


def _handle_config(args: argparse.Namespace) -> None:
    subcmd = getattr(args, "config_command", None)
    if subcmd is None:
        config_parser: argparse.ArgumentParser | None = getattr(args, "_config_parser", None)
        if config_parser is not None:
            config_parser.print_help(sys.stderr)
        sys.exit(2)

    if subcmd == "path":
        sys.stdout.write(f"{config_dir()}\n")
        return

    if subcmd == "show":
        cfg = load_config(require_repos=False)
        raw = dataclasses.asdict(cfg)
        raw["config_dir"] = str(config_dir())
        cleaned = _strip_secret_keys(raw)
        sys.stdout.write(json.dumps(cleaned, indent=2) + "\n")
        return

    if subcmd == "validate":
        load_config(require_repos=True)
        sys.stdout.write("ok\n")
        return


def _init() -> None:
    """Initialize config.yaml and template.md from packaged examples without overwriting."""
    ensure_dir_mode()
    examples_pkg = importlib.resources.files("standup_tool.examples")
    cfg_target = config_path("config.yaml")
    tpl_target = config_path("template.md")

    if not cfg_target.exists():
        cfg_text = examples_pkg.joinpath("config.example.yaml").read_text(encoding="utf-8")
        write_private(cfg_target, cfg_text)

    if not tpl_target.exists():
        tpl_text = examples_pkg.joinpath("template.example.md").read_text(encoding="utf-8")
        write_private(tpl_target, tpl_text)

    sys.stdout.write(f"{cfg_target}\n{tpl_target}\n")


def _google_auth() -> None:
    """Run interactive Google OAuth2 authorization in the user's own terminal.

    Must be run directly in the user's terminal because it prints a browser URL to open.
    """
    cfg_dir = ensure_dir_mode()
    try:
        get_credentials(cfg_dir, interactive=True)
    # fatal
    except FileNotFoundError:
        creds_path = credentials_path(cfg_dir)
        sys.stderr.write(f"credentials.json not found at {creds_path}\n")
        sys.exit(1)
    sys.stdout.write("ok\n")


def _verify(args: argparse.Namespace) -> None:
    """Verify enabled collectors, LDAP, and settings permissions."""
    cfg = load_config(require_repos=False)
    cfg_dir = config_dir()
    code = run_verify(cfg, cfg_dir, only=getattr(args, "only", None))
    if code != 0:
        sys.exit(code)


def main(argv: list[str] | None = None) -> None:
    """Entry point for the standup-tool console script."""
    parser = build_parser()
    args = parser.parse_args(argv)
    command = getattr(args, "command", None)
    if command is None:
        parser.print_help(sys.stderr)
        sys.exit(2)

    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s: %(message)s", stream=sys.stderr
    )

    try:
        if command == "config":
            _handle_config(args)
            return
        if command == "init":
            _init()
            return
        if command == "google-auth":
            _google_auth()
            return
        if command == "verify":
            _verify(args)
            return

        cfg = load_config()
        if command == "collect":
            _collect(args, cfg)
        elif command == "digest":
            _digest(args, cfg)
        elif command == "post-standup":
            _post_standup(args, cfg)
        elif command == "backlog":
            _backlog(args, cfg)
        elif command == "standup-history":
            _standup_history(args, cfg)
        elif command == "enrich-team":
            from standup_tool.enrich_team import run_enrichment

            run_enrichment(cfg, org=args.org, dry_run=args.dry_run)
    # fatal
    except ConfigError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
