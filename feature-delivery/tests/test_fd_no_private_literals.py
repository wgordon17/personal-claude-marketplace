from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SELF_PATH = Path(__file__).resolve()

PRIVATE_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)
ALLOWED_TEST_IPS = {"10.1.2.3", "100.64.0.1", "100.64.0.9", "172.16.0.1", "192.168.0.1"}

ALLOWED_URL_HOSTS = {
    "github.com",
    "example.com",
    "example.org",
    "t3.example.com",
    "jira.example.com",
    "example.slack.com",
    "evil.example",
    "agent-plugins.org",
}

ALLOWED_FIXTURE_LOGINS = {"operator", "reviewer-a", "reviewer-b", "review-bot", "review-bot-x"}

IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?\b")
TS_NET_RE = re.compile(r"\b([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.ts\.net)\b", re.IGNORECASE)
SLACK_ARCHIVES_RE = re.compile(r"slack\.com/archives/([^\s\"'`<>)\]|,]*)")
TOKEN_RE = re.compile(r"(?:xox[a-z]-|xapp-|gh[pousr]_|github_pat_|ATATT)[A-Za-z0-9_=-]{25,}")
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
WORKSPACE_RE = re.compile(r"(?:atlassian\.net|redhat|osac)", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s\"'`<>)\]|,]+")
EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z0-9.-]+)")


def _iter_plugin_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(PLUGIN_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if path.resolve() == SELF_PATH:
            continue
        files.append(path)
    return files


def _check_line(rel: str, lineno: int, line: str) -> list[str]:
    hits: list[str] = []

    for m in IPV4_RE.finditer(line):
        ip_str, cidr = m.group(1), m.group(2)
        if cidr is not None:
            continue
        if ip_str in ALLOWED_TEST_IPS:
            continue
        try:
            addr = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if any(addr in net for net in PRIVATE_NETS):
            hits.append(f"{rel}:{lineno}: disallowed private IPv4 {ip_str}")

    for m in TS_NET_RE.finditer(line):
        host = m.group(1)
        if host.lower() != "node.example.ts.net":
            hits.append(f"{rel}:{lineno}: disallowed .ts.net host {host}")

    for m in SLACK_ARCHIVES_RE.finditer(line):
        tail = m.group(1)
        if tail and not tail.startswith("C1/"):
            hits.append(f"{rel}:{lineno}: disallowed slack.com/archives/{tail}")

    for _m in TOKEN_RE.finditer(line):
        hits.append(f"{rel}:{lineno}: token-like literal >24 chars after prefix")

    for m in UUID_RE.finditer(line):
        hits.append(f"{rel}:{lineno}: UUID literal {m.group(0)}")

    if "thread:mcp:" in line:
        hits.append(f"{rel}:{lineno}: literal 'thread:mcp:'")

    for m in WORKSPACE_RE.finditer(line):
        hits.append(f"{rel}:{lineno}: workspace-specific literal {m.group(0)!r}")

    url_spans: list[tuple[int, int]] = []
    for m in URL_RE.finditer(line):
        url = m.group(0)
        url_spans.append(m.span())
        host = urllib.parse.urlsplit(url).hostname
        if host is None or host.lower() not in ALLOWED_URL_HOSTS:
            hits.append(f"{rel}:{lineno}: disallowed URL host {host!r} in {url}")

    for m in EMAIL_RE.finditer(line):
        addr_str = m.group(1)
        start, end = m.span()
        # Skip user-info inside an http(s) URL
        if any(u_start <= start and end <= u_end for u_start, u_end in url_spans):
            continue
        # Skip SSH remote git@github.com:
        if addr_str.lower() == "git@github.com" and end < len(line) and line[end] == ":":
            continue
        domain = addr_str.split("@", 1)[1]
        if not any(ch.isalpha() for ch in domain):
            continue
        if not domain.lower().startswith("example."):
            hits.append(f"{rel}:{lineno}: disallowed email {addr_str}")

    return hits


def test_no_private_literals_in_plugin() -> None:
    all_hits: list[str] = []
    for path in _iter_plugin_files():
        rel = str(path.relative_to(PLUGIN_ROOT))
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            all_hits.extend(_check_line(rel, lineno, line))
    assert not all_hits, "Private literals found:\n" + "\n".join(all_hits)


def test_optional_private_denylist() -> None:
    raw_path = os.environ.get("FEATCTL_PRIVATE_DENYLIST", "").strip()
    if not raw_path:
        pytest.skip("FEATCTL_PRIVATE_DENYLIST is not set")
    denylist_path = Path(raw_path)
    if not denylist_path.is_file():
        pytest.skip(f"FEATCTL_PRIVATE_DENYLIST does not exist: {denylist_path}")

    terms = [
        line.strip().lower()
        for line in denylist_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not terms:
        pytest.skip("FEATCTL_PRIVATE_DENYLIST has no active terms")

    hits: list[str] = []
    for path in _iter_plugin_files():
        rel = str(path.relative_to(PLUGIN_ROOT))
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            low = line.lower()
            for term in terms:
                if term in low:
                    hits.append(f"{rel}:{lineno}: matched denylist term {term!r}")
    assert not hits, "Private denylist hits:\n" + "\n".join(hits)


def _walk_fixture_json(obj: Any, rel: str, hits: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "login" and isinstance(v, str):
                norm = v[:-5] if v.endswith("[bot]") else v
                if norm not in ALLOWED_FIXTURE_LOGINS:
                    hits.append(f"{rel}: disallowed login {v!r}")
            elif k in ("nameWithOwner", "full_name", "repo") and isinstance(v, str):
                if not (v.startswith("example-org/") or v.startswith("operator/")):
                    hits.append(f"{rel}: disallowed {k}={v!r}")
            else:
                _walk_fixture_json(v, rel, hits)
    elif isinstance(obj, list):
        for item in obj:
            _walk_fixture_json(item, rel, hits)


def test_fixtures_use_only_allowlisted_logins_and_repos() -> None:
    fixtures_dir = PLUGIN_ROOT / "tests" / "fixtures"
    hits: list[str] = []
    for path in sorted(fixtures_dir.rglob("*.json")):
        rel = str(path.relative_to(PLUGIN_ROOT))
        data = json.loads(path.read_text(encoding="utf-8"))
        _walk_fixture_json(data, rel, hits)
    assert not hits, "Fixture allowlist violations:\n" + "\n".join(hits)
