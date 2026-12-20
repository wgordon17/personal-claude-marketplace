"""Canonical mapping from skill-native reviewer names to schema reviewer classes."""

from __future__ import annotations

__all__ = [
    "FINDING_REVIEWER_OVERRIDES",
    "REVIEWER_ALIASES",
    "resolve_finding_reviewer",
    "resolve_reviewer",
]

REVIEWER_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "pr-review": {
        "Security": ("security",),
        "QA": ("qa",),
        "Performance": ("performance",),
        "Code Quality": ("code-quality",),
        "Correctness": ("correctness",),
        "Plan Adherence": ("plan-adherence",),
        "Convention Adherence": ("code-quality",),
    },
    "plan-review": {
        "Security": ("security",),
        "Architect": ("code-quality", "performance"),
        "Feasibility": ("correctness",),
        "Dependency & Ordering": ("correctness",),
        "Dependencies": ("correctness",),
        "Unknown Unknowns": ("correctness",),
        "Scope & Completeness": ("plan-adherence", "qa"),
        "Scope": ("plan-adherence", "qa"),
    },
    "quality-gate": {
        "security": ("security",),
        "qa": ("qa",),
        "performance": ("performance",),
        "code-reviewer": ("code-quality",),
    },
    "fix": {
        "investigator": ("*",),
    },
}


# Many-to-one native reviewers that share a schema class with another native reviewer
# in the same skill get a distinct finding-key prefix so findings/suppressions do not collide.
FINDING_REVIEWER_OVERRIDES: dict[tuple[str, str], str] = {
    ("pr-review", "Convention Adherence"): "convention-adherence",
}


def resolve_reviewer(skill: str, native_name: str) -> tuple[str, ...]:
    """Map (skill, native_name) to schema reviewer classes, or () if unmapped."""
    return REVIEWER_ALIASES.get(skill, {}).get(native_name, ())


def resolve_finding_reviewer(skill: str, native_name: str) -> str:
    """Return the finding-key reviewer prefix for (skill, native_name)."""
    if (override := FINDING_REVIEWER_OVERRIDES.get((skill, native_name))) is not None:
        return override
    if mapped := resolve_reviewer(skill, native_name):
        return mapped[0]
    return native_name.lower() or "unknown"
