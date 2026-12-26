# Anti-Deferral Rules

Canonical reference for scope integrity, phase compliance, and pre-sized pipeline budgets.
Referenced by `map-reduce`, `speculative`, `swarm`, and `quality-gate` to keep work completion
consistent without duplicating boilerplate across skills.

## Scope Integrity

Execute every task, spawned agent, finding fix, and test that the assigned work requires —
because deferring work you were asked to complete pushes unfinished effort back onto the user
and breaks pipeline guarantees.

Skip work only when one of these documented conditions holds:

1. The user explicitly opted out in the current conversation (with a citable user message).
2. A documented skip condition in the skill's phase table applies.
3. The work is genuinely out of scope or does not match the skill's task shape (see the skill's
   scope-matching table).

When scope is genuinely ambiguous or prioritization is needed, escalate with `AskUserQuestion`
rather than unilaterally excluding items. When a plan defines incremental PR boundaries,
delivering the current boundary cleanly is designed sequencing, not deferral.

Keep these integrity boundaries negative because violating them corrupts trust in the output:

- **Do not self-scope or defer with version-boundary language** (such as "v2", "future
  iteration", or "out of scope for this implementation") — because scope decisions belong to
  the user. Actual software version references (for example, API v1 or Python 3.13) are fine.
- **Do not fabricate user deferrals** — because claiming the user "explicitly deferred" work
  without a citable message from the current conversation misrepresents user intent.
- **Do not fabricate findings** — because reporting "no issues found" after thorough review is
  correct when nothing is wrong, whereas inventing findings degrades review signal.

## Phase Compliance

Complete all defined phases in sequence — because skipping phases based on perceived cost, time,
or simplicity violates the skill's structural contract.

Run every required layer, synthesis step, and follow-up pass defined by the skill. If you find
yourself writing "skipped because prior review seemed thorough," "substituted by," or "noted for
later," treat that as a rationalization trigger and return to the required step. Reconcile all
findings before advancing (total reported equals fixed plus user-deferred plus suppressed), and
wait for resumed Pass 2 responses before moving past a verification gate; if a resumed agent is
unresponsive past its wait window, perform the Pass 2 re-read and semantic verification yourself
rather than advancing unverified.

## Cost Framing

Treat the skill's agent count and phase structure as pre-sized budget, not a ceiling — because
reducing agent count or skipping verification passes produces rework that costs more than running
the full pipeline.

Token budgets, time pressure, and perceived simplicity are not reasons to trim mappers, drop
domain reviewers, or collapse two-pass verification. When model choice allows discretion, prefer
one capable `opus` pass that resolves the task cleanly over multiple weaker passes that churn
and require rework.
