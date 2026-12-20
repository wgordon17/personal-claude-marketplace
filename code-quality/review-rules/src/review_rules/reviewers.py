"""Canonical mapping from skill-native reviewer names to schema reviewer classes."""

from __future__ import annotations

__all__ = ["REVIEWER_ALIASES", "resolve_reviewer"]

REVIEWER_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "pr-review": {
        "Security": ("security",),
        "QA": ("qa",),
        "Performance": ("performance",),
        "Code Quality": ("code-quality",),
        "Correctness": ("correctness",),
        "Plan Adherence": ("plan-adherence",),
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


def resolve_reviewer(skill: str, native_name: str) -> tuple[str, ...]:
    """Map (skill, native_name) to schema reviewer classes, or () if unmapped."""
    return REVIEWER_ALIASES.get(skill, {}).get(native_name, ())
