# Communication Schema

This file contains all JSON schemas for inter-agent communication within the `/business-panel`
skill. Phase 1 stakeholder agents and Phase 3 debate agents return responses matching these schemas.
The Lead uses these schemas to validate incoming agent outputs and to structure its own internal
Phase 2 synthesis. After attempting JSON recovery (slicing between the first `{` and last `}`),
agents whose output fails parsing or schema validation fail closed without retrying — the Lead
discards the malformed output, records the missing perspective or debate side in the Phase 4
Methodology section, and never forwards unparsed output downstream.

---

## StakeholderAnalysis

Phase 1 agent output. Each stakeholder agent returns one `StakeholderAnalysis` object reflecting
its role-specific perspective on the proposal under review.

```json
{
  "schema": "StakeholderAnalysis",
  "role": "CTO | PM | EM | CFO | Security | Operations",
  "position": "support | oppose | neutral | conditional",
  "confidence": "high | medium | low",
  "key_points": [
    {
      "point": "string",
      "evidence": "string",
      "impact": "high | medium | low"
    }
  ],
  "concerns": ["string"],
  "risks": [
    {
      "risk": "string",
      "likelihood": "H | M | L",
      "impact": "H | M | L",
      "mitigation": "string"
    }
  ],
  "cost_assessment": {
    "initial_investment": [{"item": "string", "cost": "string", "notes": "string"}],
    "ongoing_annual": [{"item": "string", "cost": "string", "notes": "string"}],
    "expected_benefits": [{"item": "string", "value": "string", "notes": "string"}],
    "payback_period": "string",
    "three_year_roi": "string"
  },
  "recommendation": "approve | defer | reject | needs-more-info",
  "conditions": ["string"],
  "turn_count": "integer"
}
```

**Note on `cost_assessment`:** Finance / CFO populates detailed financial projections. Non-finance
roles may provide role-relevant cost/benefit items or use empty arrays (`[]`) / `"N/A"` when items
are outside their domain.

---

## DebateRound

Phase 3 debate agent output. Each debate agent returns one `DebateRound` object for its assigned
round and stance (`advocate` or `challenger`) on a single contested point.

```json
{
  "schema": "DebateRound",
  "contested_point": "string — the disagreement being debated",
  "role": "advocate | challenger",
  "round": "integer — 1 or 2",
  "argument": "string — the structured argument",
  "evidence": ["string — supporting evidence cited"],
  "concessions": ["string — points conceded from opponent's position"],
  "rebuttal": "string | null — response to opponent's previous argument (null for round 1)",
  "turn_count": "integer"
}
```

---

## SynthesisResult

Lead's Phase 2 internal output. This schema is not sent to any agent; it documents the structure
the Lead uses to organize stakeholder convergence, divergence, and recommendation counts before
deciding which contested points advance to Phase 3 debate.

```json
{
  "schema": "SynthesisResult",
  "consensus_points": [
    {
      "point": "string",
      "supporting_roles": ["string — roles that agree"],
      "strength": "strong | moderate | weak"
    }
  ],
  "contested_points": [
    {
      "point": "string",
      "positions": {
        "for": ["string — roles supporting"],
        "against": ["string — roles opposing"],
        "neutral": ["string — roles neutral"],
        "conditional": ["string — roles conditional"]
      },
      "severity": "high | medium | low",
      "debate_recommended": "boolean"
    }
  ],
  "overall_sentiment": "positive | mixed | negative",
  "recommendation_tally": {
    "approve": "integer",
    "defer": "integer",
    "reject": "integer",
    "needs-more-info": "integer"
  }
}
```

---

## Schema Design Notes

- **`StakeholderAnalysis` is intentionally simpler than swarm's `ReviewFindings`:** Stakeholder
  outputs omit finding IDs and level-of-effort (LoE) estimates because they capture strategic
  perspectives rather than actionable code issues.
- **`DebateRound` includes `concessions`:** This field enforces the MAD "moderate adversarial
  intensity" principle — debate agents must explicitly acknowledge valid points from their
  opponent's position rather than arguing purely defensively.
- **`SynthesisResult` is Lead-internal:** It is documented here for Lead reference only and is
  never sent to spawned agents.
- **Consistent `turn_count` tracking:** All agent-produced schemas (`StakeholderAnalysis` and
  `DebateRound`) include `turn_count` per swarm convention.
- **Fresh debate agents per contested point:** Debate agents are spawned fresh per contested point
  (0–3 debates × 2 agents × 2 rounds = 0–12 total) and are not reused across debates.
