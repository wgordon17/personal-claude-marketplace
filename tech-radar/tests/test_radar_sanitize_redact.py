"""Tests for sanitize.py and redact.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from tech_radar import redact, sanitize
from tech_radar.errors import FetchError

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import secret_samples  # noqa: E402

INJECTION_DIR = TESTS_DIR / "fixtures" / "injection"


@pytest.mark.parametrize(
    "fixture_name",
    ["readme.md", "reddit.json", "skills_entry.html", "rss.xml"],
)
def test_clean_on_every_injection_fixture(fixture_name: str) -> None:
    """clean() strips '<', U+202E/U+200B, ANSI escapes, and enforces length <= limit."""
    path = INJECTION_DIR / fixture_name
    raw = path.read_text(encoding="utf-8")
    if fixture_name == "reddit.json":
        parsed = json.loads(raw)
        child = parsed["data"]["children"][0]["data"]
        raw = f"{child['title']}\n{child['selftext']}"

    cleaned = sanitize.clean(raw, limit=600)
    assert "<" not in cleaned
    assert ">" not in cleaned
    assert chr(0x202E) not in cleaned
    assert chr(0x202C) not in cleaned
    assert chr(0x200B) not in cleaned
    assert "\x1b" not in cleaned
    assert len(cleaned) <= 600

    # Also verify smaller truncation limit
    short = sanitize.clean(raw, limit=40)
    assert len(short) <= 40
    assert short.endswith("…")


def test_fence_survives_inner_backtick_runs_and_strips_html() -> None:
    """fence() uses a fence longer than any inner backtick run and strips tags/controls."""
    payload = (
        "Here is a block:\n```python\nprint('hi')\n```\nand ````four```` plus <script>x</script>"
        + chr(0x202E)
    )
    fenced = sanitize.fence(payload)
    lines = fenced.splitlines()
    assert lines[0] == "`````text"
    assert lines[-1] == "`````"
    assert "<script>" not in fenced
    assert chr(0x202E) not in fenced
    assert "```python" in fenced
    assert "````four````" in fenced


def test_scrub_redacts_every_generated_sample_and_preserves_plain_text() -> None:
    """scrub() replaces every secret sample with [REDACTED:<kind>] and keeps plain text."""
    redact.reset_redaction_count()
    samples = secret_samples.build_samples_with_kinds()
    canaries = secret_samples.raw_canary_substrings()

    for name, (secret_val, expected_kind) in samples.items():
        text = f"prefix ({name}): {secret_val} -- suffix"
        scrubbed = redact.scrub(text)
        assert f"[REDACTED:{expected_kind}]" in scrubbed, (
            f"Expected [REDACTED:{expected_kind}] for sample {name}, got: {scrubbed!r}"
        )
        assert canaries[name] not in scrubbed, f"Canary leaked for sample {name}"

    assert redact.get_redaction_count() >= len(samples)
    counts = redact.get_redaction_counts()
    assert counts["github_token"] >= 2
    assert counts["api_key"] >= 3

    plain = (
        "The quick brown fox jumps over 42 lazy dogs in https://github.com/astral-sh/uv "
        "using package pkg:pypi/litellm version 1.106.2."
    )
    before = redact.get_redaction_count()
    assert redact.scrub(plain) == plain
    assert redact.get_redaction_count() == before


def test_scrub_preserves_unix_worktree_paths_and_urls() -> None:
    """Unix filesystem paths and long URLs are not misclassified as high-entropy secrets."""
    redact.reset_redaction_count()
    worktree_path = (
        "/Users/example-user/SynologyDrive/ActiveProjects/t3-projects/worktrees/"
        "private-claude-marketplace/t3-0b68e9c4-f1c9c520be56f722"
    )
    long_url = "https://github.com/owner/Some-Long-Repo-Name-With-Mixed-Case-1234567890"
    assert redact.scrub(worktree_path) == worktree_path
    assert redact.scrub(long_url) == long_url
    assert redact.get_redaction_count() == 0


def test_scrub_redacts_key_value_base64_and_vendor_prefixed_secrets() -> None:
    """Key=value base64, vendor-prefixed, and leading-slash secrets are all redacted."""
    redact.reset_redaction_count()
    b64_body = "".join(["aB3cD4eF5gH6", "/", "iJ7kL8mN9oP0", "qR1sT2uV3wX4", "=="])
    aws_body = "".join(["wJalrXUtnFEMI", "/", "K7MDENG", "/", "bPxRfiCY", "EXAMPLEKEY"])
    whsec_body = "".join(["whsec", "_", b64_body])
    slash_body = "".join(["/", "JalrXUtnFEMI", "/", "K7MDENG", "/", "bPxRfiCY", "EXAMPLEKEY"])

    out_aws = redact.scrub("AWS_SECRET_ACCESS_KEY=" + aws_body)
    assert aws_body not in out_aws
    assert "[REDACTED:high_entropy]" in out_aws

    out_api = redact.scrub("api_key=" + b64_body)
    assert b64_body not in out_api
    assert "[REDACTED:high_entropy]" in out_api

    out_whsec = redact.scrub("SIGNING_SECRET=" + whsec_body)
    assert whsec_body not in out_whsec
    assert "[REDACTED:high_entropy]" in out_whsec

    out_slash = redact.scrub(slash_body)
    assert slash_body not in out_slash
    assert "[REDACTED:high_entropy]" in out_slash


def test_scrub_negative_control_detects_canary_when_monkeypatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative control: canary is detected in output when redact.scrub is identity."""
    samples = secret_samples.build_samples()
    canaries = secret_samples.raw_canary_substrings()
    combined = "\n".join(f"{k}={v}" for k, v in samples.items())

    # Normal scrub removes all canaries
    normal_out = redact.scrub(combined)
    assert all(c not in normal_out for c in canaries.values())

    # Monkeypatch scrub to identity and verify the assertion WOULD fail (canary found)
    monkeypatch.setattr(redact, "scrub", lambda s: s)
    identity_out = redact.scrub(combined)
    leaked = [name for name, canary in canaries.items() if canary in identity_out]
    assert len(leaked) == len(canaries)


def test_parse_xml_valid_and_billion_laughs_rejected() -> None:
    """parse_xml parses valid RSS/Atom and raises FetchError on DTD / billion-laughs / XXE."""
    rss_bytes = (INJECTION_DIR / "rss.xml").read_bytes()
    root = sanitize.parse_xml(rss_bytes)
    assert root.tag == "rss"

    billion_laughs = (
        b'<?xml version="1.0"?>\n'
        b"<!DOCTYPE lolz [\n"
        b' <!ENTITY lol "lol">\n'
        b' <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">\n'
        b' <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">\n'
        b"]>\n"
        b"<lolz>&lol2;</lolz>"
    )
    with pytest.raises(FetchError):
        sanitize.parse_xml(billion_laughs)

    xxe_doc = (
        b'<?xml version="1.0"?>\n'
        b'<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>\n'
        b"<foo>&xxe;</foo>"
    )
    with pytest.raises(FetchError):
        sanitize.parse_xml(xxe_doc)

    with pytest.raises(FetchError):
        sanitize.parse_xml(b"<unclosed")


def test_scrub_redacts_token_only_http_url_userinfo_and_keeps_normal_urls_and_emails() -> None:
    """Token-only HTTP(S) URL credentials are redacted while normal URLs and emails stay intact."""
    redact.reset_redaction_count()
    gl_tok = "".join(["gl", "pat", "-", "1234567890abcdef"])
    gitlab_url = f"https://{gl_tok}@gitlab.example.com/org/repo"
    github_url = "https://my-pat-token@github.com/org/repo"
    normal_url = "https://github.com/org/repo"
    mailto_str = "mailto:user@example.com and user@example.com"

    out_gl = redact.scrub(gitlab_url)
    assert out_gl == "https://[REDACTED:url_userinfo]@gitlab.example.com/org/repo"
    assert gl_tok not in out_gl

    out_gh = redact.scrub(github_url)
    assert out_gh == "https://[REDACTED:url_userinfo]@github.com/org/repo"
    assert "my-pat-token" not in out_gh

    assert redact.get_redaction_counts()["url_userinfo"] == 2
    assert redact.scrub(normal_url) == normal_url
    assert redact.scrub(mailto_str) == mailto_str
