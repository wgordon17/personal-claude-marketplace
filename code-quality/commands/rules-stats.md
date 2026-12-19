---
description: Show effectiveness counters, overdue reviews, and retirement suggestions for learned review rules
allowed-tools: Bash
---

# Learned Review Rules — Statistics & Suggestions

Upgrade any newly merged `/fix` and `/quality-gate` outcomes, then display rule effectiveness counters, operational warnings, and retirement/periodic-review suggestions.

## Step 1: Upgrade Merged Outcomes and Fetch Tables

Run `merge-check`, `stats`, and `suggestions` using the frozen plugin environment:

```bash
UV_PROJECT_ENVIRONMENT="${REVIEW_RULES_VENV:-$HOME/.cache/review-rules/venv}" \
  uv run --frozen --project "${CLAUDE_PLUGIN_ROOT}/review-rules" review-rules merge-check
UV_PROJECT_ENVIRONMENT="${REVIEW_RULES_VENV:-$HOME/.cache/review-rules/venv}" \
  uv run --frozen --project "${CLAUDE_PLUGIN_ROOT}/review-rules" review-rules stats
UV_PROJECT_ENVIRONMENT="${REVIEW_RULES_VENV:-$HOME/.cache/review-rules/venv}" \
  uv run --frozen --project "${CLAUDE_PLUGIN_ROOT}/review-rules" review-rules suggestions
```

## Step 2: Present Compact Tables

Present the `stats` output (rule counters and any operational warnings such as `open_runs`, `never_fired`, `overdue_review`, or `invalid_citations_30d`) and the `suggestions` output as compact Markdown tables. If `suggestions` returns `(no retirement suggestions)`, state that no rules are currently flagged for retirement or periodic review.
