from __future__ import annotations

import os
from datetime import UTC, datetime


def now() -> str:
    override = os.environ.get("FEATCTL_NOW", "").strip()
    if override:
        return override
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
