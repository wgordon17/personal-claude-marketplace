"""Tests for egress-controlled HTTP client, replay/recording, and caching."""

from __future__ import annotations

import gzip
import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from tech_radar import db, http
from tech_radar.errors import EgressDenied, FetchError


class _FakeTransport:
    """In-memory fake transport for testing redirect chains, size caps, and caching."""

    def __init__(
        self,
        responses: list[tuple[int, dict[str, str], bytes]],
    ) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, bytes | None, dict[str, str]]] = []

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        self.calls.append((method, url, body, dict(headers)))
        if not self._responses:
            raise AssertionError("No fake responses left")
        return self._responses.pop(0)


def test_non_allowlisted_host_and_schemes_denied() -> None:
    """Non-allowlisted host, http://, file://, userinfo, and POST raise EgressDenied."""
    fake = _FakeTransport([(200, {}, b"ok")])

    with pytest.raises(EgressDenied):
        http.fetch("https://evil.example.com/feed.xml", transport=fake)

    with pytest.raises(EgressDenied):
        http.fetch("http://pypi.org/pypi/litellm/json", transport=fake)

    with pytest.raises(EgressDenied):
        http.fetch("file:///etc/passwd", transport=fake)

    with pytest.raises(EgressDenied):
        http.fetch("https://user:pass@pypi.org/pypi/litellm/json", transport=fake)

    with pytest.raises(EgressDenied):
        http.fetch("https://pypi.org/pypi/litellm/json", method="POST", body=b"{}", transport=fake)

    assert fake.calls == []


@pytest.mark.parametrize(
    "bad_ip",
    [
        "169.254.169.254",
        "127.0.0.1",
        "10.0.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "::1",
        "fe80::1",
        "::ffff:169.254.169.254",
    ],
)
def test_live_transport_rejects_private_loopback_link_local_cgnat_ips(bad_ip: str) -> None:
    """LiveTransport with fake resolver returning non-public IPs raises EgressDenied."""
    live = http.LiveTransport(resolver=lambda _host, _port: [bad_ip])
    with pytest.raises(EgressDenied):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=live)


def test_live_transport_peer_ip_recheck_prevents_dns_rebinding() -> None:
    """LiveTransport checks sock.getpeername() even if DNS resolver returned a public IP."""

    class _FakeReboundSocket:
        def getpeername(self) -> tuple[str, int]:
            return ("169.254.169.254", 443)

        def settimeout(self, _t: float) -> None:
            pass

        def close(self) -> None:
            pass

    live = http.LiveTransport(
        resolver=lambda _host, _port: ["151.101.0.223"],
        connect=lambda _addr, _timeout: _FakeReboundSocket(),  # type: ignore[arg-type,return-value]
    )
    with pytest.raises(EgressDenied):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=live)


def test_redirect_chain_revalidates_each_hop_and_caps_hops() -> None:
    """Redirect chain to bad host/scheme raises EgressDenied; >5 hops raises FetchError."""
    redirect_to_evil = _FakeTransport(
        [
            (302, {"Location": "https://pypi.org/simple/litellm/"}, b""),
            (302, {"Location": "https://169.254.169.254/latest/meta-data/"}, b""),
        ]
    )
    with pytest.raises(EgressDenied):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=redirect_to_evil)

    redirect_to_http = _FakeTransport(
        [
            (301, {"Location": "http://pypi.org/pypi/litellm/json"}, b""),
        ]
    )
    with pytest.raises(EgressDenied):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=redirect_to_http)

    too_many = _FakeTransport(
        [(302, {"Location": f"https://pypi.org/pypi/litellm/json?hop={i}"}, b"") for i in range(7)]
    )
    with pytest.raises(FetchError):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=too_many)


def test_cross_origin_redirect_strips_sensitive_headers_and_post_downgrade() -> None:
    """Cross-origin redirects strip Authorization/Cookie/tokens; same-origin preserves them."""
    cross_origin = _FakeTransport(
        [
            (302, {"Location": "https://github.com/astral-sh/uv"}, b""),
            (200, {}, b"ok"),
        ]
    )
    res = http.fetch(
        "https://api.github.com/repos/astral-sh/uv",
        headers={
            "Authorization": "Bearer secret-tok",
            "Cookie": "sess=123",
            "X-Api-Key": "secret-key",
            "Accept": "application/json",
        },
        transport=cross_origin,
    )
    assert res.status == 200
    assert len(cross_origin.calls) == 2
    second_headers = {k.lower(): v for k, v in cross_origin.calls[1][3].items()}
    assert "authorization" not in second_headers
    assert "cookie" not in second_headers
    assert "x-api-key" not in second_headers
    assert second_headers.get("accept") == "application/json"

    same_origin = _FakeTransport(
        [
            (302, {"Location": "https://api.github.com/repositories/1"}, b""),
            (200, {}, b"ok"),
        ]
    )
    http.fetch(
        "https://api.github.com/repos/astral-sh/uv",
        headers={"Authorization": "Bearer keep-me"},
        transport=same_origin,
    )
    assert same_origin.calls[1][3].get("Authorization") == "Bearer keep-me"

    post_downgrade = _FakeTransport(
        [
            (302, {"Location": "https://api.osv.dev/v1/vulns/MAL-1"}, b""),
            (200, {}, b"{}"),
        ]
    )
    http.fetch(
        "https://api.osv.dev/v1/querybatch",
        method="POST",
        body=b'{"queries":[]}',
        headers={"Content-Type": "application/json", "Content-Length": "14"},
        transport=post_downgrade,
    )
    assert post_downgrade.calls[1][0] == "GET"
    assert post_downgrade.calls[1][2] is None
    downgraded_hdrs = {k.lower(): v for k, v in post_downgrade.calls[1][3].items()}
    assert "content-type" not in downgraded_hdrs
    assert "content-length" not in downgraded_hdrs


def test_oversize_body_and_gzip_ratio_cap_raise_fetch_error() -> None:
    """25 MB raw body or >100x gzip ratio raises FetchError."""
    oversize_25mb = b"x" * (25 * 1024 * 1024)
    fake = _FakeTransport([(200, {}, oversize_25mb)])
    with pytest.raises(FetchError):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=fake)

    # Highly compressible 500 KB of zeros -> >100x gzip ratio
    raw_zeros = b"\x00" * (500 * 1024)
    compressed = gzip.compress(raw_zeros, compresslevel=9)
    assert len(raw_zeros) > len(compressed) * http.MAX_GZIP_RATIO
    fake_gzip = _FakeTransport([(200, {"Content-Encoding": "gzip"}, compressed)])
    with pytest.raises(FetchError):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=fake_gzip)


def test_replay_http_get_post_and_osv_querybatch_semantic_matching(tmp_path: Path) -> None:
    """ReplayHttp serves GET by key, POST with sha1(body), and OSV querybatch by subset."""
    fix_dir = tmp_path / "http_fixtures"
    fix_dir.mkdir(parents=True)

    # 1. GET fixture
    get_url = "https://pypi.org/pypi/litellm/json"
    get_key = http.replay_key("GET", get_url)
    (fix_dir / f"{get_key}.body").write_bytes(b'{"info":{"name":"litellm"}}')
    (fix_dir / f"{get_key}.json").write_text(
        json.dumps(
            {
                "status": 200,
                "headers": {"content-type": "application/json"},
                "body_file": f"{get_key}.body",
            }
        ),
        encoding="utf-8",
    )

    # 2. POST fixture (ProductHunt GraphQL) whose key includes sha1(body)
    post_url = "https://api.producthunt.com/v2/api/graphql"
    post_body = b'{"query":"{ posts(first: 1) { edges { node { id } } } }"}'
    post_key = http.replay_key("POST", post_url, post_body)
    (fix_dir / f"{post_key}.body").write_bytes(b'{"data":{"posts":{"edges":[]}}}')
    (fix_dir / f"{post_key}.json").write_text(
        json.dumps(
            {
                "status": 200,
                "headers": {"content-type": "application/json"},
                "body_file": f"{post_key}.body",
            }
        ),
        encoding="utf-8",
    )

    # 3. OSV querybatch semantic fixture declaring 2 tuples
    osv_dir = fix_dir / "osv_batch"
    osv_dir.mkdir()
    (osv_dir / "osv_fixture.body").write_bytes(
        json.dumps(
            {
                "results": [
                    {"vulns": []},
                    {"vulns": [{"id": "MAL-2026-9999", "modified": "2026-10-28T00:00:00Z"}]},
                ]
            }
        ).encode("utf-8")
    )
    (osv_dir / "osv_fixture.json").write_text(
        json.dumps(
            {
                "status": 200,
                "headers": {"content-type": "application/json"},
                "body_file": "osv_fixture.body",
                "queries": [
                    ["PyPI", "litellm", "1.106.2"],
                    ["PyPI", "litellm", "1.107.0"],
                ],
            }
        ),
        encoding="utf-8",
    )

    replay = http.ReplayHttp([fix_dir])

    # GET match
    r_get = http.fetch(get_url, transport=replay)
    assert r_get.status == 200
    assert json.loads(r_get.body)["info"]["name"] == "litellm"

    # POST match
    r_post = http.fetch(post_url, method="POST", body=post_body, transport=replay)
    assert r_post.status == 200
    assert json.loads(r_post.body) == {"data": {"posts": {"edges": []}}}

    # OSV subset match (requesting 1 of the 2 declared tuples)
    osv_url = "https://api.osv.dev/v1/querybatch"
    subset_req = json.dumps(
        {"queries": [{"package": {"ecosystem": "PyPI", "name": "litellm"}, "version": "1.107.0"}]}
    ).encode("utf-8")
    r_osv_sub = http.fetch(osv_url, method="POST", body=subset_req, transport=replay)
    assert r_osv_sub.status == 200
    assert json.loads(r_osv_sub.body) == {
        "results": [{"vulns": [{"id": "MAL-2026-9999", "modified": "2026-10-28T00:00:00Z"}]}]
    }

    # OSV superset (includes an undeclared package) is NOT matched
    superset_req = json.dumps(
        {
            "queries": [
                {"package": {"ecosystem": "PyPI", "name": "litellm"}, "version": "1.106.2"},
                {"package": {"ecosystem": "PyPI", "name": "requests"}, "version": "2.32.3"},
            ]
        }
    ).encode("utf-8")
    with pytest.raises(FetchError):
        http.fetch(osv_url, method="POST", body=superset_req, transport=replay)

    assert len(replay.calls) == 4
    assert replay.calls[0] == ("GET", get_url, None)


def test_recording_http_strips_authorization_and_cookies(tmp_path: Path) -> None:
    """RecordingHttp never writes Authorization, Cookie, or token headers into fixture metadata."""
    rec_dir = tmp_path / "recorded"
    fake_inner = _FakeTransport(
        [
            (
                200,
                {
                    "Content-Type": "application/json",
                    "Set-Cookie": "session=secretcookie",
                    "Authorization": "Bearer secret-tok",
                    "X-Api-Key": "secret-api-key",
                    "ETag": '"v1"',
                },
                b'{"ok":true}',
            )
        ]
    )
    recorder = http.RecordingHttp(rec_dir, inner=fake_inner)
    url = "https://pypi.org/pypi/litellm/json"
    http.fetch(
        url,
        headers={"Authorization": "Bearer req-secret", "Cookie": "c=1"},
        transport=recorder,
    )

    key = http.replay_key("GET", url)
    meta_file = rec_dir / f"{key}.json"
    assert meta_file.is_file()
    meta_text = meta_file.read_text(encoding="utf-8")
    meta = json.loads(meta_text)
    assert "authorization" not in meta_text.lower()
    assert "cookie" not in meta_text.lower()
    assert "secret" not in meta_text.lower()
    assert meta["headers"].get("etag") == '"v1"'


def test_second_fetch_with_fresh_etag_uses_cache() -> None:
    """Second fetch with fresh ETag uses http_cache and conditional 304 refreshes cache."""
    cache_conn = db.connect_cache()
    try:
        url = "https://pypi.org/pypi/litellm/json"
        fake = _FakeTransport(
            [
                (200, {"ETag": '"etag-123"', "Content-Type": "application/json"}, b'{"v":1}'),
                (304, {"ETag": '"etag-123"'}, b""),
            ]
        )

        # First fetch populates cache
        first = http.fetch(
            url,
            transport=fake,
            cache_conn=cache_conn,
            ttl_hours=24,
            now="2026-10-28T07:00:00Z",
        )
        assert first.from_cache is False
        assert first.body == b'{"v":1}'
        assert len(fake.calls) == 1

        # Second fetch 1 hour later (within TTL) is served directly from cache
        second = http.fetch(
            url,
            transport=fake,
            cache_conn=cache_conn,
            ttl_hours=24,
            now="2026-10-28T08:00:00Z",
        )
        assert second.from_cache is True
        assert second.body == b'{"v":1}'
        assert len(fake.calls) == 1

        # Third fetch 25 hours later (past TTL) sends If-None-Match and uses cache on 304
        third = http.fetch(
            url,
            transport=fake,
            cache_conn=cache_conn,
            ttl_hours=24,
            now="2026-10-29T09:00:00Z",
        )
        assert third.from_cache is True
        assert third.body == b'{"v":1}'
        assert len(fake.calls) == 2
        assert fake.calls[1][3].get("If-None-Match") == '"etag-123"'

        # POST caching when ttl_hours > 0, body-differentiated keys, and ttl_hours=0 bypass
        post_url = "https://api.osv.dev/v1/querybatch"
        fake_post = _FakeTransport(
            [
                (200, {"Content-Type": "application/json"}, b'{"results":[1]}'),
                (200, {"Content-Type": "application/json"}, b'{"results":[2]}'),
                (200, {"Content-Type": "application/json"}, b'{"results":[3]}'),
            ]
        )
        p1 = http.fetch(
            post_url,
            method="POST",
            body=b'{"queries":[{"package":{"ecosystem":"PyPI","name":"a"}}]}',
            transport=fake_post,
            cache_conn=cache_conn,
            ttl_hours=24,
            now="2026-10-28T07:00:00Z",
        )
        assert p1.from_cache is False
        p1_cached = http.fetch(
            post_url,
            method="POST",
            body=b'{"queries":[{"package":{"ecosystem":"PyPI","name":"a"}}]}',
            transport=fake_post,
            cache_conn=cache_conn,
            ttl_hours=24,
            now="2026-10-28T08:00:00Z",
        )
        assert p1_cached.from_cache is True
        assert p1_cached.body == b'{"results":[1]}'
        assert len(fake_post.calls) == 1

        # Different POST body misses cache; ttl_hours=0 bypasses caching
        p2 = http.fetch(
            post_url,
            method="POST",
            body=b'{"queries":[{"package":{"ecosystem":"PyPI","name":"b"}}]}',
            transport=fake_post,
            cache_conn=cache_conn,
            ttl_hours=0,
            now="2026-10-28T08:00:00Z",
        )
        assert p2.from_cache is False
        assert p2.body == b'{"results":[2]}'
        p3 = http.fetch(
            post_url,
            method="POST",
            body=b'{"queries":[{"package":{"ecosystem":"PyPI","name":"b"}}]}',
            transport=fake_post,
            cache_conn=cache_conn,
            ttl_hours=0,
            now="2026-10-28T08:00:00Z",
        )
        assert p3.from_cache is False
        assert p3.body == b'{"results":[3]}'
    finally:
        cache_conn.close()


def test_replay_http_error_fixture_forms(tmp_path: Path) -> None:
    """ReplayHttp turns {'error': 'timeout'} and {'status': 503} into FetchError (Spec 11 §1)."""
    fix_dir = tmp_path / "err_fixtures"
    fix_dir.mkdir(parents=True)

    timeout_url = "https://pypi.org/pypi/litellm/json"
    timeout_key = http.replay_key("GET", timeout_url)
    (fix_dir / f"{timeout_key}.json").write_text(
        json.dumps({"error": "timeout"}),
        encoding="utf-8",
    )

    status_url = "https://crates.io/api/v1/summary"
    status_key = http.replay_key("GET", status_url)
    (fix_dir / f"{status_key}.json").write_text(
        json.dumps({"status": 503}),
        encoding="utf-8",
    )

    replay = http.ReplayHttp([fix_dir])
    with pytest.raises(FetchError, match="timeout"):
        http.fetch(timeout_url, transport=replay)

    with pytest.raises(FetchError, match="503"):
        http.fetch(status_url, transport=replay)


def test_allowlist_matches_registry() -> None:
    """EGRESS_ALLOWLIST equals enabled feed/json_api/html hosts + api.github.com + vis hosts."""
    import urllib.parse

    from tech_radar import sources

    expected_hosts: set[str] = {"api.github.com", *http.VISIBILITY_HOSTS}
    disabled_hosts: set[str] = set()

    for spec in sources.SOURCES:
        assert spec.hosts or spec.archetype == "subprocess", f"source {spec.id} must declare hosts"
        if not spec.enabled:
            disabled_hosts.update(spec.hosts)
            continue
        if spec.archetype in ("feed", "json_api", "html"):
            expected_hosts.update(spec.hosts)
            if spec.url and spec.url.startswith("https://"):
                parsed_host = (urllib.parse.urlsplit(spec.url).hostname or "").lower()
                assert parsed_host in spec.hosts
                assert parsed_host in http.EGRESS_ALLOWLIST

    assert frozenset(expected_hosts) == http.EGRESS_ALLOWLIST

    for reddit_host in ("www.reddit.com", "api.reddit.com", "oauth.reddit.com"):
        assert reddit_host not in http.EGRESS_ALLOWLIST

    for broken_host in disabled_hosts:
        assert broken_host not in http.EGRESS_ALLOWLIST


def test_live_transport_connection_reuse_close_and_stale_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiveTransport reuses keep-alive conns, honours close(), and retries stale GET."""
    from http.client import RemoteDisconnected
    from typing import Any

    class _FakeHttpResp:
        def __init__(
            self,
            status: int,
            headers: list[tuple[str, str]],
            body: bytes,
            *,
            will_close: bool = False,
        ) -> None:
            self.status = status
            self._headers = headers
            self._body = body
            self._offset = 0
            self.will_close = will_close

        def getheaders(self) -> list[tuple[str, str]]:
            return list(self._headers)

        def read(self, amt: int = -1) -> bytes:
            if self._offset >= len(self._body):
                return b""
            if amt < 0:
                chunk = self._body[self._offset :]
                self._offset = len(self._body)
                return chunk
            chunk = self._body[self._offset : self._offset + amt]
            self._offset += len(chunk)
            return chunk

    created_conns: list[Any] = []
    # Each entry in scripted_outcomes is either an Exception to raise in request/getresponse
    # or a _FakeHttpResp to return.
    scripted_outcomes: list[Any] = []

    class _FakePinnedConn:
        def __init__(self, host: str, port: int = 443, **_kwargs: Any) -> None:
            self.host = host
            self.port = port
            self.closed = False
            self.requests: list[tuple[str, str]] = []
            created_conns.append(self)

        def request(
            self,
            method: str,
            path: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            _ = (body, headers)
            self.requests.append((method, path))

        def getresponse(self) -> _FakeHttpResp:
            outcome = scripted_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(http, "_PinnedHTTPSConnection", _FakePinnedConn)
    live = http.LiveTransport(resolver=lambda _host, _port: ["151.101.0.223"])

    # (a) Two sequential GET requests to the same (host, port) reuse 1 connection
    scripted_outcomes.extend(
        [
            _FakeHttpResp(
                200, [("Content-Type", "application/json")], b'{"n":1}', will_close=False
            ),
            _FakeHttpResp(
                200, [("Content-Type", "application/json")], b'{"n":2}', will_close=False
            ),
        ]
    )
    r1 = http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    r2 = http.fetch("https://pypi.org/pypi/requests/json", transport=live)
    assert r1.body == b'{"n":1}'
    assert r2.body == b'{"n":2}'
    assert len(created_conns) == 1
    assert len(created_conns[0].requests) == 2
    assert created_conns[0].closed is False

    # (b1) Connection: close closes the pooled connection and forces a new one next time
    scripted_outcomes.extend(
        [
            _FakeHttpResp(200, [("Connection", "close")], b'{"n":3}', will_close=False),
            _FakeHttpResp(200, [], b'{"n":4}', will_close=False),
        ]
    )
    r3 = http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    assert r3.body == b'{"n":3}'
    assert created_conns[0].closed is True

    r4 = http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    assert r4.body == b'{"n":4}'
    assert len(created_conns) == 2
    assert created_conns[1].closed is False

    # (b2) live.close() closes pooled connections and forces a new one next time
    live.close()
    assert created_conns[1].closed is True

    # (c1) Reused GET raising RemoteDisconnected retries once on a fresh connection and succeeds
    scripted_outcomes.extend(
        [
            _FakeHttpResp(200, [], b'{"n":5}', will_close=False),
            RemoteDisconnected("stale"),
            _FakeHttpResp(200, [], b'{"n":6}', will_close=False),
        ]
    )
    r5 = http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    assert r5.body == b'{"n":5}'
    assert len(created_conns) == 3

    r6 = http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    assert r6.body == b'{"n":6}'
    assert len(created_conns) == 4
    assert created_conns[2].closed is True
    assert created_conns[3].closed is False

    # (c2) Non-reused GET raising RemoteDisconnected raises FetchError without retrying
    live.close()
    scripted_outcomes.append(RemoteDisconnected("fresh-drop"))
    with pytest.raises(FetchError, match="HTTP transport error"):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=live)

    assert len(created_conns) == 5

    # (c3) Reused POST raising RemoteDisconnected raises FetchError without retrying
    scripted_outcomes.extend(
        [
            _FakeHttpResp(200, [], b'{"results":[]}', will_close=False),
            RemoteDisconnected("post-drop"),
        ]
    )
    p1 = http.fetch(
        "https://api.osv.dev/v1/querybatch",
        method="POST",
        body=b'{"queries":[]}',
        transport=live,
    )
    assert p1.body == b'{"results":[]}'
    assert len(created_conns) == 6
    with pytest.raises(FetchError, match="HTTP transport error"):
        http.fetch(
            "https://api.osv.dev/v1/querybatch",
            method="POST",
            body=b'{"queries":[]}',
            transport=live,
        )
    assert len(created_conns) == 6
    assert created_conns[5].closed is True


def test_live_transport_incomplete_read_closes_conn_and_raises_fetch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """http.client.IncompleteRead closes conn and raises FetchError."""
    from http.client import IncompleteRead
    from typing import Any

    created_conns: list[Any] = []

    class _IncompleteConn:
        def __init__(self, _host: str, port: int = 443, **_kwargs: Any) -> None:
            _ = port
            self.closed = False
            created_conns.append(self)

        def request(
            self,
            _method: str,
            _path: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            _ = (body, headers)

        def getresponse(self) -> Any:
            raise IncompleteRead(b"partial", 100)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(http, "_PinnedHTTPSConnection", _IncompleteConn)
    live = http.LiveTransport(resolver=lambda _host, _port: ["151.101.0.223"])
    with pytest.raises(FetchError, match="HTTP protocol error"):
        http.fetch("https://pypi.org/pypi/litellm/json", transport=live)
    assert len(created_conns) == 1
    assert created_conns[0].closed is True


def test_ephemeral_live_transport_closed_on_fetch_without_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """http.fetch(transport=None) closes its temporary LiveTransport on completion and error."""
    from typing import Any

    closed_count = 0

    class _SpyLiveTransport:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def request(
            self,
            _method: str,
            _url: str,
            _body: bytes | None,
            _headers: Mapping[str, str],
        ) -> tuple[int, dict[str, str], bytes]:
            return (200, {"Content-Type": "application/json"}, b'{"ok":true}')

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    monkeypatch.setattr(http, "LiveTransport", _SpyLiveTransport)
    resp = http.fetch("https://pypi.org/pypi/litellm/json", transport=None)
    assert resp.status == 200
    assert closed_count == 1
