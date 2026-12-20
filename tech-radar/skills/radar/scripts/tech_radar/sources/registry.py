"""Source registry with explicit static imports."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from .. import db, http
from ..errors import FetchError
from . import ai, community, feeds, github, registries, security_feeds
from .base import (
    FetchMeta,
    RawSignal,
    SourceResult,
    SourceSpec,
    make_feed_parser,
    persist_raw_signal,
    record_source_error,
    record_source_ok,
    run_source,
)

if TYPE_CHECKING:
    from ..context import Ctx

SOURCES: tuple[SourceSpec, ...] = (
    *security_feeds.SECURITY_FEED_SPECS,
    *registries.REGISTRY_SPECS,
    *github.GITHUB_SPECS,
    *ai.AI_SPECS,
    *feeds.FEED_SPECS,
    *community.COMMUNITY_SPECS,
)

SOURCES_BY_ID: dict[str, SourceSpec] = {spec.id: spec for spec in SOURCES}


def get_source(source_id: str) -> SourceSpec:
    """Return a registered SourceSpec by id."""
    return SOURCES_BY_ID[source_id]


def by_cadence(cadence: str) -> tuple[SourceSpec, ...]:
    """Return all enabled SourceSpecs matching `cadence` (on-demand is never returned here)."""
    if cadence == "on-demand":
        return ()
    return tuple(s for s in SOURCES if s.enabled and s.cadence == cadence)


def collect_sources_for_run(ctx: Ctx, mode: str | None = None) -> tuple[SourceSpec, ...]:
    """Return the union `by_cadence('hourly') ∪ by_cadence('daily') ∪ due weekly/monthly`."""
    explicit_mode: str | None = mode.lower() if mode else None
    if explicit_mode is None and ctx.run_id and "-" in ctx.run_id:
        suffix = ctx.run_id.rsplit("-", 1)[-1].lower()
        if suffix in ("daily", "weekly", "monthly"):
            explicit_mode = suffix

    if explicit_mode is not None:
        include_weekly = explicit_mode in ("weekly", "monthly")
        include_monthly = explicit_mode == "monthly"
    else:
        include_weekly = ctx.now.weekday() == 0
        include_monthly = ctx.now.weekday() == 0 and 1 <= ctx.now.day <= 7

    ordered: list[SourceSpec] = []
    seen: set[str] = set()

    cadences: list[str] = ["hourly", "daily"]
    if include_weekly:
        cadences.append("weekly")
    if include_monthly:
        cadences.append("monthly")

    for cad in cadences:
        for spec in by_cadence(cad):
            if spec.id not in seen:
                seen.add(spec.id)
                ordered.append(spec)
    return tuple(ordered)


def _can_prefetch_off_thread(spec: SourceSpec, ctx: Ctx) -> bool:
    """Return True if `spec` can fetch+parse without touching SQLite connections."""
    if not spec.enabled or spec.runner is not None or not spec.url:
        return False
    if spec.credential and not (
        ctx.credentials is not None and ctx.credentials.has(spec.credential)
    ):
        return False
    if spec.archetype in ("gh_api", "gh_search"):
        return spec.parser is not None
    return spec.archetype in ("feed", "json_api", "html")


def _fetch_and_parse_pure(
    spec: SourceSpec,
    ctx: Ctx,
    *,
    req_headers: dict[str, str] | None = None,
    cached_row: dict[str, Any] | None = None,
) -> tuple[http.HttpResponse | None, list[RawSignal]]:
    """Execute pure network/gh fetch and parsing on a worker thread (no SQLite access)."""
    if spec.archetype in ("feed", "json_api", "html"):
        assert spec.url is not None
        resp = http.fetch(
            spec.url,
            headers=req_headers,
            transport=ctx.http.transport,
            cache_conn=None,
            ttl_hours=spec.ttl_hours,
            now=ctx.now,
        )
        if resp.status == 304 and cached_row is not None:
            resp = http.HttpResponse(
                status=int(cached_row["status"]),
                headers=resp.headers,
                body=cached_row["body"],
                url=resp.url,
                from_cache=True,
            )
        meta = FetchMeta(
            url=resp.url,
            fetched_at=ctx.now_iso,
            status=resp.status,
            headers=resp.headers,
            params=spec.params,
            source_id=spec.id,
        )
        parser_fn = spec.parser
        if parser_fn is None and spec.archetype == "feed":
            default_type = spec.signal_types[0] if spec.signal_types else "horizon"
            parser_fn = make_feed_parser(spec.id, signal_type=default_type)
        if parser_fn is None:
            raise FetchError(f"source {spec.id} missing parser")
        return resp, parser_fn(resp.body, meta)

    assert spec.url is not None
    res = ctx.gh.api(spec.url)
    if res.returncode != 0:
        raise FetchError(f"gh api failed for {spec.id}: {res.stderr}")
    if spec.parser is None:
        raise FetchError(f"source {spec.id} missing parser")
    meta = FetchMeta(
        url=spec.url,
        fetched_at=ctx.now_iso,
        status=200,
        params=spec.params,
        source_id=spec.id,
    )
    return None, spec.parser(res.stdout.encode("utf-8"), meta)


def run_collect_sources(ctx: Ctx, mode: str | None = None) -> list[SourceResult]:
    """Run all due sources for a `collect` invocation in deterministic registry order."""
    specs = collect_sources_for_run(ctx, mode=mode)
    cache_conn = getattr(ctx.http, "cache_conn", None)
    worker_jobs: list[tuple[SourceSpec, dict[str, str], dict[str, Any] | None, str | None]] = []

    for s in specs:
        if not _can_prefetch_off_thread(s, ctx):
            continue
        req_headers: dict[str, str] = {}
        cached_row: dict[str, Any] | None = None
        cache_key: str | None = None
        if s.archetype in ("feed", "json_api", "html") and cache_conn is not None and s.url:
            cache_key = http.replay_key("GET", s.url, None)
            cached_row = db.cache_get(cache_conn, cache_key)
            if cached_row is not None and s.ttl_hours > 0:
                fetched_dt = db.parse_iso(cached_row["fetched_at"])
                if fetched_dt is not None and (ctx.now - fetched_dt) < timedelta(hours=s.ttl_hours):
                    # Fresh cache hit: run_source handles it directly on the main thread.
                    continue
            if cached_row is not None:
                if cached_row.get("etag"):
                    req_headers["If-None-Match"] = str(cached_row["etag"])
                if cached_row.get("last_modified"):
                    req_headers["If-Modified-Since"] = str(cached_row["last_modified"])
        worker_jobs.append((s, req_headers, cached_row, cache_key))

    prefetched: dict[
        str,
        tuple[
            http.HttpResponse | None,
            list[RawSignal] | None,
            str | None,
            dict[str, Any] | None,
            str | None,
        ],
    ] = {}

    if len(worker_jobs) > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures: dict[
                str,
                tuple[
                    Future[tuple[http.HttpResponse | None, list[RawSignal]]],
                    dict[str, Any] | None,
                    str | None,
                ],
            ] = {
                s.id: (
                    pool.submit(
                        _fetch_and_parse_pure,
                        s,
                        ctx,
                        req_headers=req_headers,
                        cached_row=cached_row,
                    ),
                    cached_row,
                    cache_key,
                )
                for s, req_headers, cached_row, cache_key in worker_jobs
            }
            for sid, (fut, cached_row, cache_key) in futures.items():
                try:
                    resp, signals = fut.result()
                    prefetched[sid] = (resp, signals, None, cached_row, cache_key)
                except Exception as exc:
                    prefetched[sid] = (None, None, str(exc), cached_row, cache_key)

    results: list[SourceResult] = []
    for spec in specs:
        if spec.id in prefetched:
            resp, signals, err_msg, cached_row, cache_key = prefetched[spec.id]
            if err_msg is not None or signals is None:
                err_str = err_msg or "unknown fetch error"
                record_source_error(ctx, spec.id, err_str)
                results.append(SourceResult(source_id=spec.id, signals=[], ok=False, error=err_str))
            else:
                try:
                    if (
                        resp is not None
                        and cache_conn is not None
                        and cache_key is not None
                        and spec.archetype in ("feed", "json_api", "html")
                    ):
                        if resp.from_cache and cached_row is not None:
                            db.cache_put(
                                cache_conn,
                                key=cache_key,
                                url=resp.url,
                                etag=cached_row.get("etag"),
                                last_modified=cached_row.get("last_modified"),
                                fetched_at=ctx.now_iso,
                                status=int(cached_row["status"]),
                                body=cached_row["body"],
                            )
                        elif resp.status == 200:
                            db.cache_put(
                                cache_conn,
                                key=cache_key,
                                url=resp.url,
                                etag=resp.headers.get("etag"),
                                last_modified=resp.headers.get("last-modified"),
                                fetched_at=ctx.now_iso,
                                status=resp.status,
                                body=resp.body,
                            )
                    for sig in signals:
                        persist_raw_signal(ctx, sig, fetched_at=ctx.now_iso, commit=False)
                    record_source_ok(ctx, spec.id, len(signals))
                    results.append(SourceResult(source_id=spec.id, signals=signals, ok=True))
                except Exception as exc:
                    ctx.db.rollback()
                    record_source_error(ctx, spec.id, str(exc))
                    results.append(
                        SourceResult(source_id=spec.id, signals=[], ok=False, error=str(exc))
                    )
        else:
            results.append(run_source(spec, ctx))
    return results


def list_sources(ctx: Ctx) -> list[dict[str, Any]]:
    """Return status dictionaries for all registered `SOURCES` (for `sources list`)."""
    health_rows = ctx.db.execute(
        "SELECT source_id, last_ok_at, last_error, consecutive_failures, "
        "last_item_count, skipped_reason FROM source_health"
    ).fetchall()
    by_id = {str(r["source_id"]): dict(r) for r in health_rows}

    out: list[dict[str, Any]] = []
    for spec in SOURCES:
        h = by_id.get(spec.id, {})
        out.append(
            {
                "id": spec.id,
                "archetype": spec.archetype,
                "cadence": spec.cadence,
                "enabled": spec.enabled,
                "credential": spec.credential,
                "skipped_reason": h.get("skipped_reason") or spec.skipped_reason,
                "last_ok_at": h.get("last_ok_at"),
                "last_error": h.get("last_error"),
                "consecutive_failures": int(h.get("consecutive_failures") or 0),
                "last_item_count": h.get("last_item_count"),
            }
        )
    return out


def check_sources(ctx: Ctx, *, live: bool = False) -> dict[str, Any]:
    """Validate source registry or run each enabled source once when `live=True`."""
    checked: list[dict[str, Any]] = []
    failed = 0
    for spec in SOURCES:
        if not spec.enabled:
            checked.append(
                {
                    "id": spec.id,
                    "ok": True,
                    "enabled": False,
                    "skipped_reason": spec.skipped_reason or "disabled",
                }
            )
            continue
        if not live:
            has_handler = bool(spec.parser is not None or spec.runner is not None)
            if not has_handler:
                failed += 1
            checked.append(
                {
                    "id": spec.id,
                    "ok": has_handler,
                    "enabled": True,
                    "cadence": spec.cadence,
                }
            )
            continue
        if spec.cadence == "on-demand":
            checked.append(
                {
                    "id": spec.id,
                    "ok": True,
                    "enabled": True,
                    "skipped_reason": "on-demand",
                }
            )
            continue
        res = run_source(spec, ctx)
        if not res.ok:
            failed += 1
        checked.append(
            {
                "id": spec.id,
                "ok": res.ok,
                "count": len(res.signals),
                "skipped_reason": res.skipped_reason,
                "error": res.error,
            }
        )
    return {
        "ok": failed == 0,
        "live": live,
        "total": len(SOURCES),
        "failed": failed,
        "sources": checked,
    }
