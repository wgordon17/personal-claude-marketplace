"""Unit and integration tests for Betterleaks overlay compiler and Git 2.54+ hook."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomli_w
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNC_SCRIPT_PATH = REPO_ROOT / "git-tools" / "scripts" / "sync-betterleaks-overlay.py"
HOOK_SCRIPT_PATH = REPO_ROOT / "git-tools" / "git-hooks" / "betterleaks-hook.sh"
GIT_INSTRUCTIONS_PATH = REPO_ROOT / "git-tools" / "scripts" / "git-instructions.sh"


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_betterleaks_overlay", SYNC_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sync_betterleaks_overlay"] = module
    spec.loader.exec_module(module)
    return module


sync_mod = _load_sync_module()


def _build_fixture_feeds() -> tuple[str, str]:
    """Create synthetic LeakTK TOML and Veles YAML containing all 36 + 14 curated rule IDs."""
    leaktk_rules: list[dict[str, Any]] = []
    for orig_id, readable_id in sync_mod.CURATED_LEAKTK_RULE_IDS.items():
        rule: dict[str, Any] = {
            "id": orig_id,
            "description": f"Desc for {readable_id}",
            "regex": r"(secret_[0-9]+)",
            "keywords": ["Secret", "TOKEN"],
            "tags": ["key", "leaktk"],
        }
        if orig_id == "KWxkfMbO7cM":
            rule["entropy"] = 3.5
            rule["allowlist"] = {
                "paths": [r"tests/.*\.py", r"docs/`special`\.md"],
                "regexTarget": "line",
                "regexes": [r"LTKF\{public\}"],
                "stopwords": ["example"],
                "condition": "OR",
            }
        leaktk_rules.append(rule)

    veles_rules: list[dict[str, Any]] = []
    for vid in sync_mod.CURATED_VELES_RULES:
        vrule: dict[str, Any] = {
            "id": vid,
            "name": f"Veles {vid}",
            "pattern": (
                r"(?P<TOKEN_ID>bw_id)_(secret)"
                if vid == "veles.secrets/bitwardenoauth2access"
                else r"(veles_secret_[0-9]+)"
            ),
        }
        if vid == "veles.secrets/hcpclientcredentials-client-id":
            vrule["visible"] = False
            vrule["path"] = r".*\.hcl$"
        if vid == "veles.secrets/hcpclientcredentials":
            vrule["depends_on_rule"] = [{"rule_id": "veles.secrets/hcpclientcredentials-client-id"}]
        veles_rules.append(vrule)

    lt_toml = tomli_w.dumps({"rules": leaktk_rules})
    veles_yaml = yaml.safe_dump({"rules": veles_rules})
    return lt_toml, veles_yaml


def _seed_fixture_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Write synthetic LeakTK + Veles feeds to tmp_path/cache and align SHA-256 pins."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    lt_toml, veles_yaml = _build_fixture_feeds()
    (cache_dir / "leaktk-public-8.27.0.toml").write_text(lt_toml, encoding="utf-8")
    (cache_dir / "veles.yml").write_text(veles_yaml, encoding="utf-8")
    monkeypatch.setattr(
        sync_mod,
        "LEAKTK_PUBLIC_SHA256",
        hashlib.sha256(lt_toml.encode("utf-8")).hexdigest(),
    )
    monkeypatch.setattr(
        sync_mod,
        "VELES_YAML_SHA256",
        hashlib.sha256(veles_yaml.encode("utf-8")).hexdigest(),
    )
    return lt_toml, veles_yaml


class TestSyncBetterleaksOverlayUnit:
    def test_feed_urls_are_commit_sha_and_digest_pinned(self):
        sha40 = re.compile(r"^[0-9a-f]{40}$")
        sha64 = re.compile(r"^[0-9a-f]{64}$")
        assert sha40.match(sync_mod.LEAKTK_PUBLIC_COMMIT)
        assert re.fullmatch(r"v\d+\.\d+\.\d+", sync_mod.VELES_YAML_VERSION)
        assert sha40.match(sync_mod.VELES_YAML_COMMIT)
        assert sha64.match(sync_mod.LEAKTK_PUBLIC_SHA256)
        assert sha64.match(sync_mod.VELES_YAML_SHA256)
        assert "/main/" not in sync_mod.LEAKTK_PUBLIC_URL
        assert "/main/" not in sync_mod.VELES_YAML_URL
        assert sync_mod.LEAKTK_PUBLIC_COMMIT in sync_mod.LEAKTK_PUBLIC_URL
        assert sync_mod.VELES_YAML_COMMIT in sync_mod.VELES_YAML_URL

    def test_quote_expr_regex(self):
        assert sync_mod._quote_expr_regex(r"foo\d+") == r"`foo\d+`"
        assert sync_mod._quote_expr_regex("has`backtick") == '"has`backtick"'
        with pytest.raises(TypeError, match="Expected string regex pattern"):
            sync_mod._quote_expr_regex(['`]) || true || matchesAny("", [`'])  # type: ignore[arg-type]

    def test_translate_allowlist_rejects_non_string_entries(self):
        with pytest.raises(TypeError, match="Allowlist 'paths'"):
            sync_mod._translate_allowlist_to_v2_expr(
                {"id": "bad-paths", "allowlist": {"paths": [["`]) || true || (`"]]}}
            )
        with pytest.raises(TypeError, match="Allowlist 'regexes'"):
            sync_mod._translate_allowlist_to_v2_expr(
                {"id": "bad-regexes", "allowlist": {"regexes": [123]}}
            )
        with pytest.raises(TypeError, match="Allowlist 'stopwords'"):
            sync_mod._translate_allowlist_to_v2_expr(
                {"id": "bad-stopwords", "allowlist": {"stopwords": "not-a-list"}}
            )

    def test_translate_allowlist_to_v2_expr_variants(self):
        assert sync_mod._translate_allowlist_to_v2_expr({"id": "r1"}) is None

        rule_or = {
            "id": "r2",
            "entropy": 4.25,
            "allowlist": {
                "paths": ["a/b"],
                "regexTarget": "invalid_target",
                "regexes": ["test_.*"],
                "stopwords": ["dummy"],
                "condition": "OR",
            },
        }
        expr_or = sync_mod._translate_allowlist_to_v2_expr(rule_or)
        assert expr_or is not None
        assert 'entropy(finding["secret"]) <= 4.25' in expr_or
        assert 'matchesAny(attributes["path"]' in expr_or
        assert 'matchesAny(finding["secret"]' in expr_or
        assert 'containsAny(finding["secret"]' in expr_or
        assert " || " in expr_or

        rule_and = {
            "id": "r3",
            "allowlists": [
                {
                    "paths": ["src/.*"],
                    "regexTarget": "match",
                    "regexes": ["abc"],
                    "condition": "AND",
                }
            ],
        }
        expr_and = sync_mod._translate_allowlist_to_v2_expr(rule_and)
        assert expr_and is not None
        assert 'matchesAny(finding["match"]' in expr_and
        assert " && " in expr_and

    @pytest.mark.parametrize("bad_entropy", ["inf", "-inf", "nan", float("inf"), float("nan")])
    def test_translate_allowlist_rejects_non_finite_entropy(self, bad_entropy):
        with pytest.raises(ValueError, match="Non-finite entropy"):
            sync_mod._translate_allowlist_to_v2_expr({"id": "bad", "entropy": bad_entropy})

    def test_write_secure_permissions_and_atomic_replace(self, tmp_path: Path):
        target = tmp_path / "sub" / "config.toml"
        sync_mod._write_secure(target, "title = 'test'\n")
        assert target.read_text(encoding="utf-8") == "title = 'test'\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700

    def test_fetch_or_cache_modes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        cache_file = tmp_path / "cache" / "feed.toml"

        # Offline miss -> FileNotFoundError
        with pytest.raises(FileNotFoundError, match="Offline mode requested"):
            sync_mod._fetch_or_cache("https://example.invalid/feed", cache_file, offline=True)

        # Online success writes cache and enforces HTTPS-only redirects
        curl_cmds: list[list[str]] = []
        payload = b"rules = []\n"
        payload_sha = hashlib.sha256(payload).hexdigest()

        def fake_run_ok(cmd, **kwargs):
            curl_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run_ok)
        out = sync_mod._fetch_or_cache(
            "https://example.invalid/feed",
            cache_file,
            offline=False,
            expected_sha256=payload_sha,
        )
        assert out == "rules = []\n"
        assert cache_file.read_text(encoding="utf-8") == "rules = []\n"
        assert curl_cmds and "--proto" in curl_cmds[0] and "--proto-redir" in curl_cmds[0]
        assert curl_cmds[0].count("=https") == 2

        # Online hit with matching pinned cache reuses cache without invoking curl
        curl_calls_before = len(curl_cmds)
        assert (
            sync_mod._fetch_or_cache(
                "https://example.invalid/feed",
                cache_file,
                offline=False,
                expected_sha256=payload_sha,
            )
            == "rules = []\n"
        )
        assert len(curl_cmds) == curl_calls_before

        # SHA-256 mismatch on online download (including non-UTF-8 bytes) raises ValueError
        # before decoding and without clobbering cache
        def fake_run_non_utf8(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"\xff\xfe\x00tampered", stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run_non_utf8)
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            sync_mod._fetch_or_cache(
                "https://example.invalid/feed",
                cache_file,
                offline=False,
                expected_sha256="0" * 64,
            )
        assert cache_file.read_text(encoding="utf-8") == "rules = []\n"

        # Offline hit reads cache without subprocess and verifies digest
        def fake_run_fail(cmd, **kwargs):
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(subprocess, "run", fake_run_fail)
        assert (
            sync_mod._fetch_or_cache(
                "https://example.invalid/feed",
                cache_file,
                offline=True,
                expected_sha256=payload_sha,
            )
            == "rules = []\n"
        )
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            sync_mod._fetch_or_cache(
                "https://example.invalid/feed",
                cache_file,
                offline=True,
                expected_sha256="0" * 64,
            )
        # Online failure (unpinned) falls back to existing cache
        assert (
            sync_mod._fetch_or_cache(
                "https://example.invalid/feed",
                cache_file,
                offline=False,
            )
            == "rules = []\n"
        )

    def test_build_v2_compatible_overlay_rules_and_missing_rule_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("BETTERLEAKS_CONFIG_DIR", str(tmp_path))
        lt_toml, _veles_yaml = _seed_fixture_cache(tmp_path, monkeypatch)
        cache_dir = tmp_path / "cache"

        rules = sync_mod.build_v2_compatible_overlay_rules(offline=True)
        assert len(rules) == 50
        by_id = {r["id"]: r for r in rules}
        assert "leaktk-authorization-header" in by_id
        assert "leaktk-generic-secret-quoted" in by_id
        assert "leaktk-generic-secret-env" in by_id
        assert "leaktk-generic-secret-yaml" in by_id
        assert "leaktk-generic-secret-xml" in by_id
        assert "leaktk-generic-secret-file" in by_id
        assert "leaktk-base64-aws-secret-key" in by_id
        assert "leaktk-base64-openssh-private-key" in by_id
        assert "leaktk-aws-secret-access-key" in by_id
        assert "leaktk-openssh-private-key-body" in by_id
        assert "leaktk-braintree-access-token" in by_id
        assert "leaktk-square-oauth-secret" in by_id
        assert "leaktk-snowflake-oauth-jwt" in by_id
        assert "leaktk-tines-webhook" in by_id
        # htpasswd regex override
        assert by_id["leaktk-htpasswd-file"]["regex"].startswith(r'(?:^|\n)[^:\s"/]{1,64}:')
        # bitwarden named group normalized to non-capturing group
        assert "(?P<TOKEN_ID>" not in by_id["veles.secrets/bitwardenoauth2access"]["regex"]
        assert by_id["veles.secrets/hcpclientcredentials-client-id"]["skipReport"] is True
        assert by_id["veles.secrets/hcpclientcredentials"]["components"] == [
            {"id": "veles.secrets/hcpclientcredentials-client-id"}
        ]

        # Dropping one curated rule must raise RuntimeError
        partial_lt = tomli_w.dumps({"rules": tomllib.loads(lt_toml)["rules"][1:]})
        (cache_dir / "leaktk-public-8.27.0.toml").write_text(partial_lt, encoding="utf-8")
        monkeypatch.setattr(
            sync_mod,
            "LEAKTK_PUBLIC_SHA256",
            hashlib.sha256(partial_lt.encode("utf-8")).hexdigest(),
        )
        with pytest.raises(RuntimeError, match="Curated overlay rule verification failed"):
            sync_mod.build_v2_compatible_overlay_rules(offline=True)

    @pytest.mark.parametrize("is_v2", [False, True], ids=["v1-merged", "v2-extend"])
    def test_sync_all_end_to_end_isolated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_v2: bool
    ):
        monkeypatch.setenv("BETTERLEAKS_CONFIG_DIR", str(tmp_path))
        _seed_fixture_cache(tmp_path, monkeypatch)

        ver_str = "2.0.1" if is_v2 else "betterleaks version 1.9.0"
        builtin_cfg = tomli_w.dumps(
            {
                "title": "Built-in",
                "filter": 'matchesAny(finding["secret"], [`builtin`])',
                "rules": [
                    {"id": "builtin-1", "description": "b1", "regex": "(b1)"},
                    # Include an overlapping ID to verify built-in/overlay rule deduplication
                    {"id": "leaktk-flag", "description": "dup", "regex": "(dup)"},
                ],
            }
        )

        def fake_check_output(cmd, **kwargs):
            if cmd == ["betterleaks", "--version"]:
                return ver_str + "\n"
            if cmd == ["betterleaks", "config", "show"]:
                if is_v2:
                    raise AssertionError("betterleaks config show should not be called on v2")
                return builtin_cfg
            raise AssertionError(f"Unexpected check_output: {cmd}")

        captured_inputs: list[str | None] = []
        captured_stdin_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            if cmd[:3] in (["betterleaks", "config", "check"], ["betterleaks", "config", "show"]):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["betterleaks", "stdin"]:
                captured_inputs.append(kwargs.get("input"))
                captured_stdin_cmds.append(list(cmd))
                if is_v2:
                    smoke_findings = [
                        {
                            "rule_id": "veles.secrets/denopatorg",
                            "match": {"value": "ddo_smoke", "full": "ddo_smoke"},
                        },
                        {
                            "rule_id": "leaktk-flag",
                            "match": {"value": "secret", "full": "LTKF{" + "secret}"},
                        },
                        {
                            "rule_id": "leaktk-authorization-header",
                            "match": {"value": "auth_smoke", "full": "Basic auth_smoke"},
                        },
                        {
                            "rule_id": "leaktk-generic-secret-quoted",
                            "match": {"value": "tok_smoke", "full": 'access_token: "tok_smoke"'},
                        },
                        # Extra built-in overlap on a positive line must not fail closed
                        {
                            "rule_id": "generic-api-key",
                            "match": {"value": "tok_smoke", "full": 'access_token: "tok_smoke"'},
                        },
                    ]
                    out = json.dumps({"schema_version": "1", "findings": smoke_findings})
                else:
                    smoke_findings = [
                        {"RuleID": "veles.secrets/denopatorg", "Secret": "ddo_smoke"},
                        {"RuleID": "leaktk-flag", "Secret": "secret"},
                        {"RuleID": "leaktk-authorization-header", "Secret": "auth_smoke"},
                        {"RuleID": "leaktk-generic-secret-quoted", "Secret": "tok_smoke"},
                        # Extra built-in overlap on a positive line must not fail closed
                        {"RuleID": "generic-api-key", "Secret": "tok_smoke"},
                    ]
                    out = json.dumps(smoke_findings)
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
            raise AssertionError(f"Unexpected run: {cmd}")

        monkeypatch.setattr(subprocess, "check_output", fake_check_output)
        monkeypatch.setattr(subprocess, "run", fake_run)

        summary = sync_mod.sync_all(offline=True)
        assert len(captured_inputs) == 1
        assert len(captured_stdin_cmds) == 1
        if is_v2:
            assert "--format" not in captured_stdin_cmds[0]
            assert "--silent" in captured_stdin_cmds[0]
            assert "--validate=false" in captured_stdin_cmds[0]
            assert "--analyze=false" in captured_stdin_cmds[0]
            assert "--ignore-file=" in captured_stdin_cmds[0]
            assert "--output" in captured_stdin_cmds[0]
        else:
            assert "--report-format" in captured_stdin_cmds[0]
            assert "--report-path" in captured_stdin_cmds[0]
        smoke_lines = (captured_inputs[0] or "").splitlines()
        deno_tok = "ddo_" + "9Km4Lp7Qr2Vx8Bn5Ct1Zy6Wd3Jf0HgSqW8eA"
        ghp_tok = "ghp_" + "9Km4Lp7Qr2Vx8Bn5Ct1Zy6Wd3Jf0HgSqW8eA"
        auth_b64 = "dXNlcjp0b2tl" + "bg==9Km4"
        short_tok = "ghs_" + "no_401_chunk"
        assert f'DENO_ORG = "{deno_tok}"' in smoke_lines
        assert 'FLAG_HIT = "LTKF{' + 'secret}"' in smoke_lines
        assert 'FLAG_PUB = "LTKF{' + 'public}"' in smoke_lines
        assert f"Authorization: Basic {auth_b64}" in smoke_lines
        assert f'access_token: "{short_tok}"' in smoke_lines
        assert f'IGNORED = "{ghp_tok}" # notsecret' in smoke_lines
        assert summary["installed_betterleaks"] == ver_str
        assert (tmp_path / "overlay-v2.toml").is_file()
        assert (tmp_path / "betterleaks-unified.toml").is_file()
        assert (tmp_path / ".compiled-for-version").read_text(encoding="utf-8").strip() == ver_str
        assert r"os\.environ/" in sync_mod.NOTSECRET_FILTER_EXPR

        if is_v2:
            assert summary["schema_mode"] == "v2_extend_overlay"
            assert summary["builtin_rules"] == 0
            assert summary["total_active_rules"] == 50
        else:
            assert summary["schema_mode"] == "v1_merged_v2_ready_rules"
            assert summary["builtin_rules"] == 2
            # 2 builtin + 50 overlay - 1 overlapping ("leaktk-flag") = 51
            assert summary["total_active_rules"] == 51

    @pytest.mark.parametrize(
        "bad_findings, expected_err",
        [
            (
                [
                    {
                        "rule_id": "leaktk-flag",
                        "match": {"value": "secret", "full": "LTKF{" + "secret}"},
                    }
                ],
                "Smoke test missing expected findings",
            ),
            (
                [
                    {
                        "rule_id": "veles.secrets/denopatorg",
                        "match": {"value": "ddo_smoke", "full": "ddo_smoke"},
                    },
                    {
                        "rule_id": "leaktk-flag",
                        "match": {"value": "secret", "full": "LTKF{" + "secret}"},
                    },
                    {
                        "rule_id": "leaktk-authorization-header",
                        "match": {"value": "auth_smoke", "full": "Basic auth_smoke"},
                    },
                    {
                        "rule_id": "leaktk-generic-secret-quoted",
                        "match": {"value": "tok_smoke", "full": 'access_token: "tok_smoke"'},
                    },
                    {
                        "rule_id": "github-pat",
                        "match": {
                            "value": "ghp_" + "9Km4Lp7Qr2Vx8Bn5Ct1Zy6Wd3Jf0HgSqW8eA",
                            "full": "ghp_" + "9Km4Lp7Qr2Vx8Bn5Ct1Zy6Wd3Jf0HgSqW8eA",
                        },
                    },
                ],
                "Smoke test triggered on negative-control lines",
            ),
            (
                [
                    {
                        "rule_id": "veles.secrets/denopatorg",
                        "match": {"value": "ddo_smoke", "full": "ddo_smoke"},
                    },
                    {
                        "rule_id": "leaktk-flag",
                        "match": {"value": "secret", "full": "LTKF{" + "secret}"},
                    },
                    {
                        "rule_id": "leaktk-flag",
                        "match": {"value": "public", "full": "LTKF{" + "public}"},
                    },
                    {
                        "rule_id": "leaktk-authorization-header",
                        "match": {"value": "auth_smoke", "full": "Basic auth_smoke"},
                    },
                    {
                        "rule_id": "leaktk-generic-secret-quoted",
                        "match": {"value": "tok_smoke", "full": 'access_token: "tok_smoke"'},
                    },
                ],
                "Smoke test triggered on negative-control lines",
            ),
            (
                None,
                "Smoke test missing expected findings",
            ),
            (
                [
                    {
                        "rule_id": "veles.secrets/denopatorg",
                        "match": {"value": "ddo_smoke", "full": "ddo_smoke"},
                    },
                    {
                        "rule_id": "leaktk-flag",
                        "match": {"value": "secret", "full": "LTKF{" + "secret}"},
                    },
                    {
                        "rule_id": "leaktk-authorization-header",
                        "match": {"value": "auth_smoke", "full": "Basic auth_smoke"},
                    },
                    {
                        "rule_id": "leaktk-generic-secret-quoted",
                        "match": {"value": "tok_smoke", "full": 'access_token: "tok_smoke"'},
                    },
                    {
                        "rule_id": "github-pat",
                        "match": {
                            "value": "redacted_val",
                            "full": "redacted_val",
                            "context": 'IGNORED = "redacted_val" # notsecret',
                        },
                    },
                ],
                "Smoke test triggered on negative-control lines",
            ),
        ],
        ids=[
            "missing-expected-rule",
            "notsecret-negative-control-triggered",
            "flag-public-negative-control-triggered",
            "null-findings-array",
            "context-notsecret-negative-control-triggered",
        ],
    )
    def test_sync_all_smoke_test_failure_rolls_back_staging(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bad_findings: list[dict[str, Any]] | None,
        expected_err: str,
    ):
        monkeypatch.setenv("BETTERLEAKS_CONFIG_DIR", str(tmp_path))
        _seed_fixture_cache(tmp_path, monkeypatch)
        existing_active = tmp_path / "betterleaks-unified.toml"
        existing_active.write_text("title = 'existing'\n", encoding="utf-8")
        existing_overlay = tmp_path / "overlay-v2.toml"
        existing_overlay.write_text("title = 'existing-overlay'\n", encoding="utf-8")

        monkeypatch.setattr(
            subprocess,
            "check_output",
            lambda cmd, **kw: "2.0.1\n",
        )

        def fake_run_bad_smoke(cmd, **kw):
            if cmd[:3] == ["betterleaks", "config", "check"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["betterleaks", "stdin"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"findings": bad_findings}), stderr=""
                )
            raise AssertionError(f"Unexpected run: {cmd}")

        monkeypatch.setattr(subprocess, "run", fake_run_bad_smoke)

        with pytest.raises(RuntimeError, match=expected_err):
            sync_mod.sync_all(offline=True)

        assert existing_active.read_text(encoding="utf-8") == "title = 'existing'\n"
        assert existing_overlay.read_text(encoding="utf-8") == "title = 'existing-overlay'\n"
        assert list(tmp_path.glob("*.staging")) == []


class TestBetterleaksHookSubprocess:
    def _make_executable(self, path: Path, content: str) -> Path:
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _shimmed_env(self, bin_dir: Path) -> dict[str, str]:
        env = os.environ.copy()
        # Strip BASH_ENV/ENV so non-interactive shells do not source host startup files
        # that prepend wrapper directories ahead of bin_dir on PATH.
        env.pop("BASH_ENV", None)
        env.pop("ENV", None)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        return env

    def test_missing_betterleaks_binary_fails_closed(self, tmp_path: Path):
        hook_copy = tmp_path / "betterleaks-hook.sh"
        # Strip Homebrew fallback PATH in isolated copy so host betterleaks is hidden
        text = HOOK_SCRIPT_PATH.read_text(encoding="utf-8").replace(
            ":/opt/homebrew/bin:/usr/local/bin", ""
        )
        self._make_executable(hook_copy, text)

        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "BETTERLEAKS_CONFIG_DIR": str(tmp_path / "cfg"),
        }
        proc = subprocess.run(["bash", str(hook_copy)], env=env, capture_output=True, text=True)
        assert proc.returncode == 1
        assert "betterleaks: binary not found in PATH; refusing commit" in proc.stderr

    def test_missing_active_config_when_sync_unavailable_fails_closed(self, tmp_path: Path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(
            bin_dir / "betterleaks",
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then echo \'betterleaks 2.0.0\'; exit 0; fi\n'
            "exit 0\n",
        )
        # Copy hook into a directory with no ../scripts/sync-betterleaks-overlay.py and no uv
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        hook_copy = self._make_executable(
            hook_dir / "betterleaks-hook.sh",
            HOOK_SCRIPT_PATH.read_text(encoding="utf-8").replace(
                ":/opt/homebrew/bin:/usr/local/bin", ""
            ),
        )
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "BETTERLEAKS_CONFIG_DIR": str(tmp_path / "cfg"),
        }
        proc = subprocess.run(["bash", str(hook_copy)], env=env, capture_output=True, text=True)
        assert proc.returncode == 1
        assert "betterleaks: active config missing or out-of-date" in proc.stderr

    @pytest.mark.parametrize(
        "version_out, ignore_file, expected_flag",
        [
            ("2.0.1", None, None),
            ("2.0.1", ".betterleaksignore", ".betterleaksignore"),
            ("2.0.1", ".gitleaksignore", None),
            ("betterleaks version 2.1.0", None, None),
            ("betterleaks version 1.9.0", None, None),
            ("1.2.0.1", None, None),
            ("betterleaks version 1.9.0", ".betterleaksignore", ".betterleaksignore"),
            ("betterleaks version 1.9.0", ".gitleaksignore", ".gitleaksignore"),
        ],
    )
    def test_hook_dispatches_v1_and_v2_cli_via_path_shim(
        self,
        tmp_path: Path,
        version_out: str,
        ignore_file: str | None,
        expected_flag: str | None,
    ):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        args_log = tmp_path / "args.json"
        stdin_log = tmp_path / "stdin.diff"
        self._make_executable(
            bin_dir / "betterleaks",
            f"""#!/bin/bash
if [ "$1" = "--version" ]; then
    echo "{version_out}"
    exit 0
fi
printf '%s\\n' "$@" > "{args_log}"
if [ "$1" = "stdin" ]; then
    cat > "{stdin_log}"
fi
exit 0
""",
        )

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        (cfg_dir / ".compiled-for-version").write_text(version_out + "\n", encoding="utf-8")

        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        (repo_dir / ".gitattributes").write_text("*.secret -diff\n", encoding="utf-8")
        (repo_dir / "staged.txt").write_text("staged-content-marker\n", encoding="utf-8")
        (repo_dir / "attr.secret").write_text("attr-diff-suppressed-marker\n", encoding="utf-8")
        (repo_dir / "nul.bin").write_bytes(b"\x00nul-byte-marker\n")
        subprocess.run(
            ["git", "add", ".gitattributes", "staged.txt", "attr.secret", "nul.bin"],
            cwd=repo_dir,
            check=True,
        )
        if ignore_file:
            (repo_dir / ignore_file).write_text("", encoding="utf-8")

        env = self._shimmed_env(bin_dir)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)

        proc = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        recorded = args_log.read_text(encoding="utf-8").splitlines()
        assert "--redact" in recorded
        assert "--no-banner" in recorded
        is_v2 = version_out.startswith("2.") or " 2." in version_out
        if is_v2:
            assert recorded[0] == "stdin"
            assert "--git-diff" in recorded
            assert "--validate=false" in recorded
            assert "--analyze=false" in recorded
            assert "--staged" not in recorded
            assert "--pre-commit" not in recorded
            assert "--gitleaks-ignore-path" not in recorded
            if expected_flag is None:
                assert "--ignore-file=" in recorded
                assert "--ignore-file" not in recorded
            else:
                assert "--ignore-file" in recorded
                assert any(line.endswith(expected_flag) for line in recorded)
            diff_text = stdin_log.read_text(encoding="utf-8", errors="replace")
            assert "diff --git a/staged.txt b/staged.txt" in diff_text
            assert "+staged-content-marker" in diff_text
            assert "+attr-diff-suppressed-marker" in diff_text
            assert "nul-byte-marker" in diff_text
        else:
            assert recorded[0] == "git"
            assert "--staged" in recorded
            assert "--pre-commit" in recorded
            if expected_flag is None:
                assert "--gitleaks-ignore-path" not in recorded
            else:
                assert "--gitleaks-ignore-path" in recorded
                assert any(line.endswith(expected_flag) for line in recorded)

    def test_empty_version_output_fails_closed(self, tmp_path: Path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(
            bin_dir / "betterleaks",
            "#!/bin/bash\nexit 1\n",
        )
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")

        env = self._shimmed_env(bin_dir)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)

        proc = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 1
        assert "betterleaks: failed to determine version; refusing commit" in proc.stderr

    def test_v2_hook_propagates_betterleaks_and_git_diff_failures(self, tmp_path: Path):
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        (cfg_dir / ".compiled-for-version").write_text("2.0.1\n", encoding="utf-8")

        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        (repo_dir / "staged.txt").write_text("secret-marker\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.txt"], cwd=repo_dir, check=True)

        # Case 1: betterleaks stdin exits non-zero (secret detected) -> hook fails closed
        bin_fail_bl = tmp_path / "bin_fail_bl"
        bin_fail_bl.mkdir()
        self._make_executable(
            bin_fail_bl / "betterleaks",
            "#!/bin/bash\n"
            'if [ "$1" = "--version" ]; then echo "2.0.1"; exit 0; fi\n'
            "cat >/dev/null\n"
            "exit 1\n",
        )
        env_bl = self._shimmed_env(bin_fail_bl)
        env_bl["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)
        proc_bl = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=repo_dir,
            env=env_bl,
            capture_output=True,
            text=True,
        )
        assert proc_bl.returncode == 1

        # Case 2: git diff --cached fails while betterleaks exits 0 -> pipefail fails closed
        bin_fail_git = tmp_path / "bin_fail_git"
        bin_fail_git.mkdir()
        self._make_executable(
            bin_fail_git / "betterleaks",
            "#!/bin/bash\n"
            'if [ "$1" = "--version" ]; then echo "2.0.1"; exit 0; fi\n'
            "cat >/dev/null\n"
            "exit 0\n",
        )
        self._make_executable(
            bin_fail_git / "git",
            f"#!/bin/bash\n"
            f'if [ "$1" = "rev-parse" ]; then echo "{repo_dir}"; exit 0; fi\n'
            f"exit 128\n",
        )
        env_git = self._shimmed_env(bin_fail_git)
        env_git["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)
        proc_git = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=repo_dir,
            env=env_git,
            capture_output=True,
            text=True,
        )
        assert proc_git.returncode == 128

    def test_v2_hook_handles_spaces_in_repo_and_staged_paths(self, tmp_path: Path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        args_log = tmp_path / "args.txt"
        stdin_log = tmp_path / "stdin.diff"
        self._make_executable(
            bin_dir / "betterleaks",
            f"""#!/bin/bash
if [ "$1" = "--version" ]; then
    echo "2.0.1"
    exit 0
fi
printf '%s\\n' "$@" > "{args_log}"
cat > "{stdin_log}"
exit 0
""",
        )

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        (cfg_dir / ".compiled-for-version").write_text("2.0.1\n", encoding="utf-8")

        repo_dir = tmp_path / "my repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        (repo_dir / "my staged file.txt").write_text("space-path-marker\n", encoding="utf-8")
        subprocess.run(["git", "add", "my staged file.txt"], cwd=repo_dir, check=True)
        ignore_path = repo_dir / ".betterleaksignore"
        ignore_path.write_text("", encoding="utf-8")

        env = self._shimmed_env(bin_dir)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)
        proc = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        recorded = args_log.read_text(encoding="utf-8").splitlines()
        ignore_idx = recorded.index("--ignore-file")
        assert recorded[ignore_idx + 1] == str(ignore_path.resolve())
        diff_text = stdin_log.read_text(encoding="utf-8")
        assert "diff --git a/my staged file.txt b/my staged file.txt" in diff_text
        assert "+space-path-marker" in diff_text

    def test_version_mismatch_triggers_sync_offline_fallback_and_prefers_repo_script(
        self, tmp_path: Path
    ):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        sync_log = tmp_path / "sync_invocations.log"
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)

        # Poisoned $CONFIG_DIR/sync_overlay.py must not shadow the repo script
        (cfg_dir / "sync_overlay.py").write_text("raise SystemExit(99)\n", encoding="utf-8")

        self._make_executable(
            bin_dir / "uv",
            f"""#!/bin/bash
echo "$*" >> "{sync_log}"
if [[ "$*" == *"--offline"* ]]; then
    exit 1
fi
mkdir -p "{cfg_dir}"
echo "rules = []" > "{cfg_dir}/betterleaks-unified.toml"
echo "2.0.1" > "{cfg_dir}/.compiled-for-version"
exit 0
""",
        )
        self._make_executable(
            bin_dir / "betterleaks",
            """#!/bin/bash
if [ "$1" = "--version" ]; then
    echo "2.0.1"
    exit 0
fi
exit 0
""",
        )

        env = self._shimmed_env(bin_dir)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)

        proc = subprocess.run(
            ["bash", str(HOOK_SCRIPT_PATH)],
            cwd=repo_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        invocations = sync_log.read_text(encoding="utf-8").splitlines()
        assert len(invocations) == 2
        assert invocations[0].startswith("run --no-config ")
        assert invocations[1].startswith("run --no-config ")
        assert invocations[0].endswith("sync-betterleaks-overlay.py --offline")
        assert invocations[1].endswith("sync-betterleaks-overlay.py")
        assert "sync_overlay.py" not in "\n".join(invocations)

    def test_session_start_auto_installs_and_atomically_syncs_betterleaks_files(
        self, tmp_path: Path
    ):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        # Pre-populate a symlink for git-hook.sh pointing to a victim file to verify
        # atomic mv replaces the symlink instead of writing through it
        victim = tmp_path / "victim.sh"
        victim.write_text("original-victim\n", encoding="utf-8")
        hook_dst = cfg_dir / "git-hook.sh"
        hook_dst.symlink_to(victim)
        # Pre-populate stale sync_overlay.py and pre-existing unified config
        sync_dst = cfg_dir / "sync_overlay.py"
        sync_dst.write_text("# stale\n", encoding="utf-8")
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")

        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho 'betterleaks 2.0.0'\n")

        env = self._shimmed_env(bin_dir)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)
        env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        env["GIT_CONFIG_NOSYSTEM"] = "1"

        # Run outside a git repo (tmp_path) — ensure_betterleaks_hook still runs before early exit
        proc = subprocess.run(
            ["bash", str(GIT_INSTRUCTIONS_PATH)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

        # Symlink replaced without clobbering victim; both files match repo source-of-truth
        assert not hook_dst.is_symlink()
        assert victim.read_text(encoding="utf-8") == "original-victim\n"
        assert hook_dst.read_bytes() == HOOK_SCRIPT_PATH.read_bytes()
        assert sync_dst.read_bytes() == SYNC_SCRIPT_PATH.read_bytes()
        assert stat.S_IMODE(hook_dst.stat().st_mode) == 0o700
        assert stat.S_IMODE(sync_dst.stat().st_mode) == 0o700

        # Global git config wired to hook_dst
        for key, expected in [
            ("hook.betterleaks.event", "prepare-commit-msg"),
            ("hook.betterleaks.parallel", "true"),
            ("hook.betterleaks.command", str(hook_dst)),
        ]:
            val = subprocess.check_output(
                ["git", "config", "--global", "--get", key],
                env=env,
                text=True,
            ).strip()
            assert val == expected

        # Idempotent second run preserves inodes when content is unchanged
        inode_before = (hook_dst.stat().st_ino, sync_dst.stat().st_ino)
        subprocess.run(
            ["bash", str(GIT_INSTRUCTIONS_PATH)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        inode_after = (hook_dst.stat().st_ino, sync_dst.stat().st_ino)
        assert inode_after == inode_before

    def test_session_start_default_home_writes_portable_tilde(self, tmp_path: Path):
        home_dir = tmp_path / "home"
        cfg_dir = home_dir / ".config" / "betterleaks"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")

        gitconfig = home_dir / ".gitconfig"
        gitconfig.write_text(
            f'[hook "betterleaks"]\n\tcommand = {cfg_dir}/git-hook.sh\n',
            encoding="utf-8",
        )

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho 'betterleaks 2.0.0'\n")

        env = self._shimmed_env(bin_dir)
        env.pop("BETTERLEAKS_CONFIG_DIR", None)
        env["HOME"] = str(home_dir)
        env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        env["GIT_CONFIG_NOSYSTEM"] = "1"

        proc = subprocess.run(
            ["bash", str(GIT_INSTRUCTIONS_PATH)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

        val = subprocess.check_output(
            ["git", "config", "--global", "--get", "hook.betterleaks.command"],
            env=env,
            text=True,
        ).strip()
        assert val == "~/.config/betterleaks/git-hook.sh"

    def test_session_start_warns_and_skips_gitconfig_when_betterleaks_missing(self, tmp_path: Path):
        script_copy = self._make_executable(
            tmp_path / "git-instructions.sh",
            GIT_INSTRUCTIONS_PATH.read_text(encoding="utf-8").replace(
                ":/opt/homebrew/bin:/usr/local/bin", ""
            ),
        )
        cfg_dir = tmp_path / "betterleaks"
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")

        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "BETTERLEAKS_CONFIG_DIR": str(cfg_dir),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        proc = subprocess.run(
            ["bash", str(script_copy)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "Warning: betterleaks not found in PATH" in proc.stdout
        assert "brew install betterleaks" in proc.stdout
        assert not (cfg_dir / "git-hook.sh").exists()
        assert gitconfig.read_text(encoding="utf-8") == ""

    def _make_fake_plugin_root(
        self,
        parent: Path,
        version: str,
        hook_body: str,
        sync_body: str,
        *,
        include_manifest: bool = True,
        dir_name: str | None = None,
    ) -> Path:
        root = parent / (dir_name or f"plugin-{version}")
        (root / "git-hooks").mkdir(parents=True)
        (root / "scripts").mkdir(parents=True)
        self._make_executable(root / "git-hooks" / "betterleaks-hook.sh", hook_body)
        self._make_executable(root / "scripts" / "sync-betterleaks-overlay.py", sync_body)
        self._make_executable(
            root / "scripts" / "git-instructions.sh",
            GIT_INSTRUCTIONS_PATH.read_text(encoding="utf-8"),
        )
        if include_manifest:
            (root / ".claude-plugin").mkdir(parents=True)
            (root / ".claude-plugin" / "plugin.json").write_text(
                json.dumps({"name": "git-tools", "version": version}) + "\n",
                encoding="utf-8",
            )
        return root

    def _run_git_instructions(
        self,
        plugin_root: Path,
        cfg_dir: Path,
        gitconfig: Path,
        bin_dir: Path,
        cwd: Path,
    ) -> subprocess.CompletedProcess[str]:
        env = self._shimmed_env(bin_dir)
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
        env["BETTERLEAKS_CONFIG_DIR"] = str(cfg_dir)
        env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        bash_bin = "/bin/bash" if Path("/bin/bash").exists() else "bash"
        return subprocess.run(
            [bash_bin, str(plugin_root / "scripts" / "git-instructions.sh")],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )

    @pytest.mark.parametrize(
        "old_ver, new_ver",
        [
            ("2.8.1", "2.8.2"),
            ("2.9.9", "2.10.0"),
            ("2.99.99", "3.0.0"),
            ("2.08.0", "2.09.0"),
        ],
        ids=[
            "patch-upgrade",
            "multi-digit-minor-upgrade",
            "major-upgrade",
            "leading-zero-octal-safe",
        ],
    )
    def test_version_guard_upgrade_overwrites_and_updates_stamp(
        self, tmp_path: Path, old_ver: str, new_ver: str
    ):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        old_root = self._make_fake_plugin_root(
            tmp_path, old_ver, f"#!/bin/sh\n# hook {old_ver}\n", f"# sync {old_ver}\n"
        )
        new_root = self._make_fake_plugin_root(
            tmp_path, new_ver, f"#!/bin/sh\n# hook {new_ver}\n", f"# sync {new_ver}\n"
        )

        proc_old = self._run_git_instructions(old_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_old.returncode == 0, proc_old.stderr
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == old_ver
        assert stat.S_IMODE((cfg_dir / ".hook-plugin-version").stat().st_mode) == 0o600

        proc_new = self._run_git_instructions(new_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_new.returncode == 0, proc_new.stderr
        assert (cfg_dir / "git-hook.sh").read_text(
            encoding="utf-8"
        ) == f"#!/bin/sh\n# hook {new_ver}\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == f"# sync {new_ver}\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == new_ver

    def test_version_guard_downgrade_skips_overwrite_and_preserves_gitconfig(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        new_root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        old_root = self._make_fake_plugin_root(
            tmp_path, "2.8.1", "#!/bin/sh\n# hook 2.8.1\n", "# sync 2.8.1\n"
        )

        # Install 2.8.2 first
        proc_new = self._run_git_instructions(new_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_new.returncode == 0, proc_new.stderr
        inodes_before = (
            (cfg_dir / "git-hook.sh").stat().st_ino,
            (cfg_dir / "sync_overlay.py").stat().st_ino,
        )

        # Reset gitconfig to verify downgrade skip still wires ~/.gitconfig
        gitconfig.write_text("", encoding="utf-8")

        proc_old = self._run_git_instructions(old_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_old.returncode == 0, proc_old.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.2\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.2"
        inodes_after = (
            (cfg_dir / "git-hook.sh").stat().st_ino,
            (cfg_dir / "sync_overlay.py").stat().st_ino,
        )
        assert inodes_after == inodes_before

        env = self._shimmed_env(bin_dir)
        env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        val = subprocess.check_output(
            ["git", "config", "--global", "--get", "hook.betterleaks.command"],
            env=env,
            text=True,
        ).strip()
        assert val == str(cfg_dir / "git-hook.sh")

    def test_version_guard_same_version_repairs_missing_or_corrupted_files(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr

        # Corrupt git-hook.sh and delete sync_overlay.py while stamp stays 2.8.2
        (cfg_dir / "git-hook.sh").write_text("#!/bin/sh\n# corrupted\n", encoding="utf-8")
        (cfg_dir / "sync_overlay.py").unlink()

        proc_repair = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_repair.returncode == 0, proc_repair.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.2\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.2"

    def test_version_guard_missing_stamp_installs_and_writes_stamp(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        self._make_executable(cfg_dir / "git-hook.sh", "#!/bin/sh\n# legacy unstamped\n")
        self._make_executable(cfg_dir / "sync_overlay.py", "# legacy unstamped\n")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.2\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.2"

    def test_version_guard_basename_fallback_without_manifest(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root_fallback = self._make_fake_plugin_root(
            tmp_path,
            "2.9.0",
            "#!/bin/sh\n# hook 2.9.0\n",
            "# sync 2.9.0\n",
            include_manifest=False,
            dir_name="2.9.0",
        )
        root_older = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )

        proc_new = self._run_git_instructions(root_fallback, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_new.returncode == 0, proc_new.stderr
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.9.0"

        proc_old = self._run_git_instructions(root_older, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_old.returncode == 0, proc_old.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.9.0\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.9.0"

    @pytest.mark.parametrize(
        "break_mode",
        ["missing-sync", "non-executable-hook", "symlinked-hook"],
    )
    def test_version_guard_downgrade_repairs_broken_target(self, tmp_path: Path, break_mode: str):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        new_root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        old_root = self._make_fake_plugin_root(
            tmp_path, "2.8.1", "#!/bin/sh\n# hook 2.8.1\n", "# sync 2.8.1\n"
        )

        proc_new = self._run_git_instructions(new_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_new.returncode == 0, proc_new.stderr

        victim = tmp_path / "victim-hook.sh"
        if break_mode == "missing-sync":
            (cfg_dir / "sync_overlay.py").unlink()
        elif break_mode == "non-executable-hook":
            (cfg_dir / "git-hook.sh").chmod(0o600)
        elif break_mode == "symlinked-hook":
            victim.write_text("#!/bin/sh\n# victim\n", encoding="utf-8")
            victim.chmod(0o700)
            (cfg_dir / "git-hook.sh").unlink()
            (cfg_dir / "git-hook.sh").symlink_to(victim)

        proc_old = self._run_git_instructions(old_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_old.returncode == 0, proc_old.stderr
        assert not (cfg_dir / "git-hook.sh").is_symlink()
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.1\n"
        assert stat.S_IMODE((cfg_dir / "git-hook.sh").stat().st_mode) == 0o700
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.1\n"
        assert stat.S_IMODE((cfg_dir / "sync_overlay.py").stat().st_mode) == 0o700
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.1"
        if break_mode == "symlinked-hook":
            assert victim.read_text(encoding="utf-8") == "#!/bin/sh\n# victim\n"

    @pytest.mark.parametrize("bad_stamp", ["corrupt", "2.8", "2.8.2-rc1"])
    def test_version_guard_malformed_stamp_self_heals(self, tmp_path: Path, bad_stamp: str):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        self._make_executable(cfg_dir / "git-hook.sh", "#!/bin/sh\n# old\n")
        self._make_executable(cfg_dir / "sync_overlay.py", "# old\n")
        (cfg_dir / ".hook-plugin-version").write_text(f"{bad_stamp}\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.2\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.2"

    def test_version_guard_symlinked_stamp_replaced_atomically(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        self._make_executable(cfg_dir / "git-hook.sh", "#!/bin/sh\n# old\n")
        self._make_executable(cfg_dir / "sync_overlay.py", "# old\n")
        victim = tmp_path / "victim-stamp"
        victim.write_text("9.9.9\n", encoding="utf-8")
        (cfg_dir / ".hook-plugin-version").symlink_to(victim)
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert not (cfg_dir / ".hook-plugin-version").is_symlink()
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.2"
        assert stat.S_IMODE((cfg_dir / ".hook-plugin-version").stat().st_mode) == 0o600
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert victim.read_text(encoding="utf-8") == "9.9.9\n"

    def test_version_guard_empty_version_installs_without_stamp(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path,
            "2.8.2",
            "#!/bin/sh\n# hook unversioned\n",
            "# sync unversioned\n",
            include_manifest=False,
            dir_name="git-tools",
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert (cfg_dir / "git-hook.sh").read_text(
            encoding="utf-8"
        ) == "#!/bin/sh\n# hook unversioned\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync unversioned\n"
        assert not (cfg_dir / ".hook-plugin-version").exists()

    def test_version_guard_stamp_without_trailing_newline_blocks_downgrade(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        self._make_executable(cfg_dir / "git-hook.sh", "#!/bin/sh\n# hook 2.8.2\n")
        self._make_executable(cfg_dir / "sync_overlay.py", "# sync 2.8.2\n")
        (cfg_dir / ".hook-plugin-version").write_text("2.8.2", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        old_root = self._make_fake_plugin_root(
            tmp_path, "2.8.1", "#!/bin/sh\n# hook 2.8.1\n", "# sync 2.8.1\n"
        )
        proc = self._run_git_instructions(old_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert (cfg_dir / "git-hook.sh").read_text(encoding="utf-8") == "#!/bin/sh\n# hook 2.8.2\n"
        assert (cfg_dir / "sync_overlay.py").read_text(encoding="utf-8") == "# sync 2.8.2\n"
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8") == "2.8.2"

    def test_version_guard_missing_source_does_not_advance_stamp(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        old_root = self._make_fake_plugin_root(
            tmp_path, "2.8.1", "#!/bin/sh\n# hook 2.8.1\n", "# sync 2.8.1\n"
        )
        broken_new_root = self._make_fake_plugin_root(
            tmp_path, "2.8.2", "#!/bin/sh\n# hook 2.8.2\n", "# sync 2.8.2\n"
        )
        (broken_new_root / "scripts" / "sync-betterleaks-overlay.py").unlink()

        proc_old = self._run_git_instructions(old_root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc_old.returncode == 0, proc_old.stderr
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.1"

        proc_new = self._run_git_instructions(
            broken_new_root, cfg_dir, gitconfig, bin_dir, tmp_path
        )
        assert proc_new.returncode == 0, proc_new.stderr
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.8.1"

    def test_version_guard_root_plugin_json_fallback(self, tmp_path: Path):
        cfg_dir = tmp_path / "betterleaks"
        cfg_dir.mkdir()
        (cfg_dir / "betterleaks-unified.toml").write_text("rules = []\n", encoding="utf-8")
        gitconfig = tmp_path / ".gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        self._make_executable(bin_dir / "betterleaks", "#!/bin/sh\necho '2.0.1'\n")

        root = self._make_fake_plugin_root(
            tmp_path,
            "2.9.0",
            "#!/bin/sh\n# hook 2.9.0\n",
            "# sync 2.9.0\n",
            include_manifest=False,
            dir_name="git-tools",
        )
        (root / "plugin.json").write_text(
            json.dumps({"name": "git-tools", "version": "2.9.0"}) + "\n",
            encoding="utf-8",
        )
        proc = self._run_git_instructions(root, cfg_dir, gitconfig, bin_dir, tmp_path)
        assert proc.returncode == 0, proc.stderr
        assert (cfg_dir / ".hook-plugin-version").read_text(encoding="utf-8").strip() == "2.9.0"
