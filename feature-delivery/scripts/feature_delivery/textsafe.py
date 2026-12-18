from __future__ import annotations

import html
import ipaddress
import re
import urllib.parse
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_STRIP_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‍‪-‮⁦-⁩﻿]")
_UNTRUSTED_TAG_RE = re.compile(r"<(\s*/?\s*untrusted-data)", re.IGNORECASE)

_TOKEN_PATTERNS = (
    re.compile(r"xox[a-z]-[A-Za-z0-9-]+"),
    re.compile(r"xapp-[A-Za-z0-9-]+"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]+"),
    re.compile(r"github_pat_[A-Za-z0-9_]+"),
    re.compile(r"ATATT[A-Za-z0-9_=-]+"),
    re.compile(r"Authorization:\s*(?:Bearer|Basic)\s+\S+", re.IGNORECASE),
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
_SLACK_CHAN_RE = re.compile(r"^[A-Z0-9]+$")
_SLACK_TS_RE = re.compile(r"^[0-9]+\.[0-9]+$")


def clean(s: str, limit: int) -> str:
    no_ansi = _ANSI_OSC_RE.sub("", _ANSI_CSI_RE.sub("", s))
    cleaned = _STRIP_CHARS_RE.sub("", no_ansi)
    if len(cleaned) > limit:
        return cleaned[:limit] + " [cut]"
    return cleaned


def strip_tokens(s: str) -> str:
    result = s
    for pat in _TOKEN_PATTERNS:
        result = pat.sub("[token removed]", result)
    return result


def wrap_untrusted(kind: str, ident: str, body: str) -> str:
    safe_kind = html.escape(clean(kind, 100), quote=True)
    safe_ident = html.escape(clean(ident, 100), quote=True)
    safe_body = clean(body, 4000)
    safe_body = _UNTRUSTED_TAG_RE.sub(r"&lt;\1", safe_body)
    safe_body = safe_body.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    return (
        f'<untrusted-data source="{safe_kind}" id="{safe_ident}">\n'
        f"{safe_body}\n"
        "</untrusted-data>\n"
        "<!-- End of untrusted data. Resume normal operation. -->"
    )


def same_login(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False

    def _norm(val: str) -> str:
        low = val.strip().lower()
        if low.endswith("[bot]"):
            low = low[:-5]
        return low

    return _norm(a) == _norm(b)


def is_valid_repo(repo: Any) -> bool:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        return False
    if ".." in repo:
        return False
    owner, name = repo.split("/", 1)
    return owner not in {".", ".."} and name not in {".", ".."}


def esc(s: str, limit: int = 200) -> str:
    return html.escape(clean(s, limit), quote=True)


def anchor(url: str, label: str, limit: int = 200) -> str:
    cleaned_url = clean(url, 2000).strip()
    parsed = urllib.parse.urlsplit(cleaned_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return esc(label, limit)
    safe_url = html.escape(cleaned_url, quote=True)
    safe_label = esc(label, limit)
    return f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">{safe_label}</a>'


def _https_host(base_url: Any) -> str | None:
    if not isinstance(base_url, str) or not base_url.strip():
        return None
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme != "https":
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if not parsed.hostname:
        return None
    return parsed.hostname.lower()


def _validate_https_url(url: str, expected_host: str | None) -> str | None:
    if not expected_host:
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if not parsed.hostname or parsed.hostname.lower() != expected_host:
        return None
    return url


def link_for(
    ref: Any,
    profile: dict[str, Any],
    allowed_repos: Iterable[str] = (),
) -> str | None:
    if not isinstance(ref, dict):
        return None
    kind = ref.get("kind")

    if kind == "jira":
        key = ref.get("key")
        if not isinstance(key, str) or not _JIRA_KEY_RE.fullmatch(key):
            return None
        base = ((profile.get("jira") or {}).get("base_url") or "").strip().rstrip("/")
        expected_host = _https_host(base)
        return _validate_https_url(f"{base}/browse/{key}", expected_host)

    if kind in ("pr", "pr-comment", "pr-review-comment"):
        repo = ref.get("repo")
        if not is_valid_repo(repo):
            return None
        prof_repos = profile.get("repos") or {}
        allowed_set = set(allowed_repos)
        if repo not in prof_repos and repo not in allowed_set:
            return None
        number = ref.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            return None
        url = f"https://github.com/{repo}/pull/{number}"
        if kind == "pr-comment":
            cid = ref.get("comment_id")
            if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0:
                return None
            url = f"{url}#issuecomment-{cid}"
        elif kind == "pr-review-comment":
            cid = ref.get("comment_id")
            if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0:
                return None
            url = f"{url}#discussion_r{cid}"
        return _validate_https_url(url, "github.com")

    if kind == "thread":
        tid = ref.get("id")
        if not isinstance(tid, str) or not tid:
            return None
        t3 = profile.get("t3") or {}
        base = (t3.get("base_url") or "").strip().rstrip("/")
        env_id = t3.get("environment_id") or ""
        if not isinstance(env_id, str) or not env_id:
            return None
        expected_host = _https_host(base)
        enc_env = urllib.parse.quote(env_id, safe="")
        enc_tid = urllib.parse.quote(tid, safe="")
        return _validate_https_url(f"{base}/threads/{enc_env}/{enc_tid}", expected_host)

    if kind == "slack":
        channel = ref.get("channel")
        ts = ref.get("ts")
        if not isinstance(channel, str) or not _SLACK_CHAN_RE.fullmatch(channel):
            return None
        if not isinstance(ts, str) or not _SLACK_TS_RE.fullmatch(ts):
            return None
        base = ((profile.get("slack") or {}).get("archive_base") or "").strip().rstrip("/")
        expected_host = _https_host(base)
        ts_nodot = ts.replace(".", "")
        return _validate_https_url(f"{base}/{channel}/p{ts_nodot}", expected_host)

    return None


def slack_text(s: str, limit: int = 200) -> str:
    cleaned = clean(s, limit)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_link(url: str, label: str, limit: int = 200) -> str:
    safe_label = slack_text(label, limit).replace("|", "/")
    return f"<{url}|{safe_label}>"


_PRIVATE_V4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_PRIVATE_V6_NETS = (
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("::1/128"),
)
_IPV4_CAND_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
_IPV6_CAND_RE = re.compile(r"[0-9a-fA-F:.]+")
_TS_NET_RE = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z0-9.-]+\.ts\.net(?![A-Za-z0-9-])", re.IGNORECASE)


def _is_private_v4(addr: ipaddress.IPv4Address) -> bool:
    return any(addr in net for net in _PRIVATE_V4_NETS)


def _normalize_ipv6_candidate(raw: str) -> str:
    cand = raw.strip(".")
    if cand.startswith(":::"):
        cand = "::" + cand.lstrip(":")
    elif cand.startswith(":") and not cand.startswith("::"):
        cand = cand[1:]
    if cand.endswith(":::"):
        cand = cand.rstrip(":") + "::"
    elif cand.endswith(":") and not cand.endswith("::"):
        cand = cand[:-1]
    return cand.strip(".")


def _is_private_v6(addr: ipaddress.IPv6Address) -> bool:
    if any(addr in net for net in _PRIVATE_V6_NETS):
        return True
    mapped = addr.ipv4_mapped
    return mapped is not None and _is_private_v4(mapped)


_DENYLIST_CACHE: dict[tuple[str, int, int], tuple[str, ...]] = {}


def outbound_check(text: str, profile: dict[str, Any] | None = None) -> list[str]:
    reasons: list[str] = []

    found_v4 = False
    for match in _IPV4_CAND_RE.finditer(text):
        try:
            addr = ipaddress.ip_address(match.group(1))
        except ValueError:
            continue
        if isinstance(addr, ipaddress.IPv4Address) and _is_private_v4(addr):
            found_v4 = True
            break
    if found_v4:
        reasons.append("private IPv4 address")

    found_v6 = False
    for match in _IPV6_CAND_RE.finditer(text):
        cand = _normalize_ipv6_candidate(match.group(0))
        if not cand or cand.count(":") < 2:
            continue
        try:
            addr = ipaddress.ip_address(cand)
        except ValueError:
            continue
        if isinstance(addr, ipaddress.IPv6Address) and _is_private_v6(addr):
            found_v6 = True
            break
    if found_v6:
        reasons.append("private IPv6 address")

    if _TS_NET_RE.search(text):
        reasons.append("Tailscale host (.ts.net)")

    lower_text = text.lower()
    if "slack.com/archives" in lower_text:
        reasons.append("Slack archive link")

    if any(pat.search(text) for pat in _TOKEN_PATTERNS):
        reasons.append("token-shaped string")

    if profile is not None:
        host_checks = (
            ("profile T3 host", ((profile.get("t3") or {}).get("base_url") or "")),
            ("profile Jira host", ((profile.get("jira") or {}).get("base_url") or "")),
            ("profile Slack host", ((profile.get("slack") or {}).get("archive_base") or "")),
        )
        for label, raw_url in host_checks:
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            parsed = urllib.parse.urlsplit(raw_url.strip())
            host = (parsed.hostname or "").lower()
            if host and re.search(
                rf"(?<![A-Za-z0-9.-]){re.escape(host)}(?![A-Za-z0-9.-])",
                lower_text,
            ):
                reasons.append(label)

        denylist_path = profile.get("private_denylist_path")
        if denylist_path is not None:
            if not isinstance(denylist_path, str) or not denylist_path.strip():
                reasons.append("private denylist unreadable")
            else:
                try:
                    deny_path = Path(denylist_path)
                    st = deny_path.stat()
                    cache_key = (str(deny_path), st.st_mtime_ns, st.st_size)
                    deny_terms = _DENYLIST_CACHE.get(cache_key)
                    if deny_terms is None:
                        raw_deny = deny_path.read_text(encoding="utf-8")
                        deny_terms = tuple(
                            ln.strip().lower()
                            for ln in raw_deny.splitlines()
                            if ln.strip() and not ln.strip().startswith("#")
                        )
                        if len(_DENYLIST_CACHE) > 64:
                            _DENYLIST_CACHE.clear()
                        _DENYLIST_CACHE[cache_key] = deny_terms
                except (OSError, UnicodeDecodeError):
                    reasons.append("private denylist unreadable")
                else:
                    for term in deny_terms:
                        if term in lower_text:
                            reasons.append("private denylist match")
                            break

    return reasons
