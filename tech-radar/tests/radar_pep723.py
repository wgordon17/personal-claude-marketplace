"""Version-agnostic PEP 723 pin and lockfile checks for tech-radar scripts."""

from __future__ import annotations

import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path

_BLOCK_RE = re.compile(r"(?m)^# /// script\n(?P<body>(?:^#(?: .*)?\n)+?)^# ///$")
# One exact release: no extras, ranges, wildcards, direct URLs, or environment markers.
_EXACT_PIN_RE = re.compile(
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==(?P<version>[0-9][A-Za-z0-9.!+]*)"
)


def assert_pinned_and_locked(script_path: Path, *, now: datetime | None = None) -> dict[str, str]:
    """Assert `script_path` is exactly pinned, time-bounded, and in sync with its uv lockfile.

    Returns the direct dependencies as `{name: version}`.
    """
    text = script_path.read_text(encoding="utf-8")
    block = _BLOCK_RE.search(text)
    assert block is not None, f"Missing PEP 723 script block in {script_path.name}"
    meta = tomllib.loads("".join(ln[2:] for ln in block["body"].splitlines(keepends=True)))

    pins: dict[str, str] = {}
    for dep in meta.get("dependencies", []):
        match = _EXACT_PIN_RE.fullmatch(dep)
        assert match is not None, f"{dep!r} in {script_path.name} must be an exact 'name==X.Y.Z'"
        pins[match["name"]] = match["version"]
    assert pins, f"No PEP 723 dependencies in {script_path.name}"

    # Other uv settings can exempt a package from the cutoff or change where it comes from.
    uv_settings = meta.get("tool", {}).get("uv", {})
    assert set(uv_settings) == {"exclude-newer"}, (
        f"[tool.uv] in {script_path.name} must set exclude-newer and nothing else"
    )
    exclude_newer = uv_settings["exclude-newer"]
    cutoff = datetime.fromisoformat(exclude_newer)
    assert cutoff.tzinfo is not None, f"exclude-newer {exclude_newer!r} must carry a UTC offset"
    # A future cutoff excludes nothing, so later uploads could enter the next lock unreviewed.
    assert cutoff <= (now or datetime.now(UTC)), f"exclude-newer {exclude_newer!r} is in the future"

    lock_path = script_path.with_name(f"{script_path.name}.lock")
    assert lock_path.is_file(), f"Missing {lock_path.name}"
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    # `uv lock` keeps the older cutoff when a refresh does not change the resolution.
    lock_cutoff = datetime.fromisoformat(lock["options"]["exclude-newer"])
    assert lock_cutoff <= cutoff, f"{lock_path.name} cutoff is later than {script_path.name}"
    requirements = {r["name"]: r.get("specifier") for r in lock["manifest"]["requirements"]}
    assert requirements == {name: f"=={version}" for name, version in pins.items()}, (
        f"{lock_path.name} requirements do not match {script_path.name}"
    )
    locked = {(p["name"], p["version"]) for p in lock["package"]}
    assert pins.items() <= locked, f"{lock_path.name} does not lock the pinned versions"
    return pins
