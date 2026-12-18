from __future__ import annotations

import os
from datetime import UTC, datetime


def now() -> str:
    override = os.environ.get("FEATCTL_NOW", "").strip()
    if override:
        return override
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


_UNSET: object = object()


def format_age(since: str, now_dt: datetime | None | object = _UNSET) -> str:
    start = parse_iso(since)
    if now_dt is _UNSET:
        end = parse_iso(now())
    elif isinstance(now_dt, datetime):
        end = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=UTC)
    else:
        end = None
    if start is None or end is None:
        return "0m"
    minutes = max(0, int((end - start).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"
