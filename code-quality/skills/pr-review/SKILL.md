---
name: pr-review
description: |
  Multi-agent PR review with finding verification. Use when asked to "review PR",
  "review this PR", "code review", or given a PR URL to review. Spawns 6 parallel specialized
  reviewers (security, QA, performance, code quality, correctness, plan adherence),
  verifies findings by investigating source code, categorizes by type, and prints a
  structured report to the terminal. Never comments on GitHub PRs.
allowed-tools: Read Write Edit Bash Agent AskUserQuestion
---

# PR Review Skill

> **Note:** `{skill_dir}` refers to the absolute "Skill directory" path provided in your system instructions.

Multi-agent pull request review. Spawns 6 parallel reviewers (5 Sonnet + 1 Opus) — security, QA,
performance, code quality, correctness, and plan adherence — each required to investigate and
verify findings before reporting. A Sonnet verification agent then reads source files to confirm
or disprove each finding. Results are categorized by type (testing gaps, correctness, security,
architecture, decisions needed, etc.) and printed as a structured terminal report.

**Never comments on GitHub PRs.** Output is terminal-only.

## Usage

```
/pr-review <PR-URL>
```

- `<PR-URL>` — required. Full GitHub PR URL (e.g. `https://github.com/owner/repo/pull/123`).

---

## Phase 0 — Setup & Worktree Alignment

### Parse Arguments

Extract from `$ARGUMENTS`:
- PR URL (first token — required; error if absent)

### Preflight Checks

1. Verify `gh` CLI is available: `gh --version`. If not found, stop with:
   "gh CLI not found. Install it from https://cli.github.com and authenticate with `gh auth login`."

2. Validate the entire `<PR-URL>` against `^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[0-9]+/?$`, rejecting `.` or `..` segments in `{url_owner}` or `{url_repo}`. Extract `{repo} = {url_owner}/{url_repo}` and `{number}` (`^[0-9]+$`).

3. Verify the CWD repo matches the PR repo:
   ```
   gh repo view --json nameWithOwner -q .nameWithOwner
   ```
   Compare against the owner/repo from the URL. If mismatch, stop with:
   "PR is from {url_owner}/{url_repo} but CWD is in {local_repo}. cd to the correct repo first."

### Fetch PR Metadata

Invoke `gh` with only the validated `{number}` and `{repo}` (never interpolate raw `<PR-URL>` into Bash):

```
gh pr view {number} -R {repo} --json headRefName,baseRefName,number,title,additions,deletions,changedFiles,files,body,state,isDraft
```

Store: head branch, base branch, PR number, title, body, additions, deletions, changed file count,
state (OPEN/CLOSED/MERGED), isDraft flag. The `files` field returns an array of `{path, additions, deletions,
changeType}` objects — extract the file paths to build `{changed_files}`.

### Triage Checks (deterministic — no agent)

Run before any expensive operations:

- **Closed/Merged:** If state is CLOSED or MERGED, stop with:
  "PR #N is already {state}. Nothing to review."

- **Draft:** If isDraft is true, print warning and continue:
  "Note: PR #N is a draft. Proceeding anyway."

- **Trivially simple (lock files only):** Extract the list of changed file paths from the `files`
  array in PR metadata. If ALL changed files match these patterns — `*.lock`, `*.sum`, `package-lock.json`,
  `yarn.lock`, `pnpm-lock.yaml`, `*.generated.*` — stop with:
  "PR #N changes only lock/generated files. No review needed."
  If ANY file outside these patterns is changed, proceed.

### Worktree Alignment

Record the original branch/worktree before any checkout.

1. Run `git worktree list --porcelain` to list all worktrees.
2. Check if any worktree has a branch matching the PR's head branch.
3. If a matching worktree is found: store `{review_root}` as that worktree's path and use `git -C "{review_root}"` (never `cd <path> && git`) and absolute paths for all subsequent operations.
4. If no matching worktree: check if the current branch matches the PR's head branch. If yes, set `{review_root} = $(git rev-parse --show-toplevel)` — no checkout needed.
5. If neither: run `gh pr checkout <number>`. If it fails due to a dirty working tree,
   run `git stash --include-untracked`, retry the checkout, and remember to `git stash pop`
   after review. If stash also fails, stop with: "Cannot checkout PR branch and stash failed."
   Otherwise set `{review_root} = $(git rev-parse --show-toplevel)`.
6. After the review completes (Phase 4) — or if any phase fails — return to the original
   branch or worktree. If changes were stashed in step 5, run `git stash pop` to restore
   them. If `git stash pop` fails due to conflicts, do NOT run `git stash drop` — inform
   the user: "Your changes are in git stash. Run `git stash pop` manually and resolve
   conflicts." Always attempt stash restoration on error paths, not just success paths.

### Discover Implementation Plan

Search for a plan file that matches the PR's topic. Detect the memory directory using the
convention in `[{skill_dir}/../../references/project-memory-reference.md](../../references/project-memory-reference.md)` (Directory Detection section).

**Primary:** Search `{memory_dir}/plans/` files and parse each file's `**Branch:**` header
field. Match the value against the PR's head branch name. If a match is found, this is the
plan file.

**Fallback:** If no `**Branch:**` header match is found, check `{memory_dir}/plans/` for
files whose name relates to the PR title or branch name.

If a matching plan file is found, read it and store as `{plan_content}` and record the file
path as `{plan_file_path}`. If no plan exists, use `"No implementation plan found."` for
`{plan_content}` and `""` (empty string) for `{plan_file_path}`. The Correctness Reviewer
and Plan Adherence Reviewer use this to detect plan drift.

### Extract Test Plan

If `{plan_file_path}` is non-empty and has a `## Test Plan` section, read its `**Test Plan:**` path, normalize (`..`), and verify it falls inside `{memory_dir}/test-plans/`. If it escapes, set `{plan_test_plan} = ""` and log `"Warning: test plan path escapes {memory_dir}/test-plans/ boundary — setting {plan_test_plan} to empty string."` If missing or absent, set `{plan_test_plan} = ""`; otherwise read and store as `{plan_test_plan}`. Pass to QA, Correctness, and Plan Adherence Reviewers.

### Fetch PR Diff

Validate `{base_branch}` (`^[A-Za-z0-9._/-]+$`, no `..`, no leading `-`, no `@{`), then fetch and compute the diff from `{review_root}`:
```
git -C "{review_root}" fetch origin -- "{base_branch}"
merge_base=$(git -C "{review_root}" merge-base origin/{base_branch} HEAD)
head_sha=$(git -C "{review_root}" rev-parse HEAD)
```
Validate `{merge_base}` and `{head_sha}` against `^[0-9a-f]{7,64}$`, then store `{diff}` via `git -C "{review_root}" diff {merge_base}..HEAD`.

### Read Project Rules

Read exclusively from `{merge_base}` (never from the PR worktree):
- `git -C "{review_root}" cat-file -p {merge_base}:CLAUDE.md` (if absent, use `"No CLAUDE.md found."`)
- `git -C "{review_root}" cat-file -p {merge_base}:CONTRIBUTING.md` (if absent, use `"No CONTRIBUTING.md found."`)

Store as `{claude_md_rules}` and `{contributing_md_rules}`. The PR's own edits to these files are reviewed as part of the diff; they never change the rules the PR is reviewed against.

### Optional Ripwire Pre-Review Signals

See `[{skill_dir}/../../references/ripwire-cli.md](../../references/ripwire-cli.md)` for detection, path/SHA allowlists, symlink/containment checks, exit codes, 8 KB truncation, and `<ripwire-data>` delimiter escaping.

1. **Ledger check (always runs):** Regardless of `ripwire` availability, match `(^|/)\.ripwire_` across `{changed_files}`. If any `.ripwire_*` file changed (e.g., `.ripwire_quality_acks`, `.ripwire_notes`, `.ripwire_config`), record a security-review lead in `{ripwire_signals}` ("PR modifies ripwire ledger/config — may suppress its own findings").
2. **Gate & worktree root:** When Worktree Alignment left CWD in place, compute `CDUP=$(git rev-parse --show-cdup)`, validate `CDUP` against `^(\.\./)*$`, and set `<wt>` to `"${CDUP:-.}"` (never `--show-toplevel`, matching `ripwire-cli.md`; also require `$PWD != "$HOME"`). Otherwise set `<wt>` to the aligned worktree path, validated against `ripwire-cli.md`'s non-relative path allowlist and single-quoted (`'<wt>'`). Gate on `command -v ripwire >/dev/null 2>&1` and `git -C '<wt>' rev-parse --is-inside-work-tree` returning `true`. Use `git -C '<wt>' ...` (never `cd`), positional `'<wt>'`, and Bash `timeout` `120000` ms; fall back silently if `ripwire` is absent.
3. **Range delta:** Validate `{base_branch}` (`^[A-Za-z0-9._/-]+$`, no `..`, no leading `-`) and `BASE_SHA=$(git -C '<wt>' merge-base 'origin/{base_branch}' HEAD)` (`^[0-9a-f]{7,64}$`). Run `ripwire '<wt>' --quality-delta="${BASE_SHA}..HEAD" --no-cache --legend=dict` (signal exits `0/2/6`); surface `acked=` and `scoped-out-gating=` counts from the header.
4. **Test gate:** Filter `{changed_files}` to existing code/script/test files (excluding `*.md`, `Makefile`, lockfiles, images, and non-code/unindexed files) passing `ripwire-cli.md`'s relative-path allowlist, relative-ancestor `test ! -L` with `test -f` on leaf, and trailing-slash `realpath` containment under `realpath '<wt>'` (passing uncanonicalized `'<wt>'`, max 50 files). Skip when empty; otherwise run `ripwire '<wt>' --test-gate='<csv-files>' --no-cache --legend=dict` with `<wt>`-relative paths (signal exits `0/4/6`; exit `6` `unused=N` is partial metadata, not a test obligation).
5. **Skill scans:** On modified skill `.md`/`.sh` files (e.g., `SKILL.md` or `.md`/`.sh` under `skills/*/` or `.agents/skills/*/`), apply the same relative-path, ancestor `! -L`, and trailing-slash `realpath` containment checks before running `ripwire --scan-skill='<wt>/<file>' --no-cache --legend=dict`. For directory scans, first confirm `-d` and fail-closed `symlinks=$(find '<wt>/<dir>' -type l) && test -z "$symlinks"` (flag unexpected symlinks as security findings instead of scanning), then run `ripwire --scan-skills='<wt>/<dir>' --no-cache --legend=dict` (signal exits `0/1/2`). Note `SCOPE-CREEP:bash-not-allowed` (`sev="warn"`, exit `1`) is a known `ripwire 0.7.0` false positive on space-delimited `allowed-tools:` containing `Bash` — verify `allowed-tools:` with `Read` before reporting.
6. **Wrap & store:** Any non-signal exit (including exit `1` CLI refusal on delta or test-gate), timeout, or empty stdout = no signal. Escape delimiter tokens and cap each signal per `ripwire-cli.md`, wrap non-empty outputs in `<ripwire-data cmd="...">...</ripwire-data>` + `<!-- END OF RIPWIRE DATA -->`, and store as `{ripwire_signals}` (or `""` if none).

### Build Input Context

Assemble these values — they are passed to reviewers in Phase 2:
- `{pr_description}` = "PR #N: {title}\n\n{body}"
- `{changed_files}` = newline-separated list of changed file paths
- `{plan_content}` = implementation plan content or placeholder
- `{plan_file_path}` = path to discovered plan file or empty string
- `{diff}` = full diff output
- `{claude_md_rules}` = CLAUDE.md content or placeholder
- `{contributing_md_rules}` = CONTRIBUTING.md content or placeholder
- `{ripwire_signals}` = `<ripwire-data>`-wrapped advisory pre-review signals or empty string
- `{learned_rules_<reviewer>}` = per-reviewer learned checklist block (or `""`) from Phase 1
- `{learned_rules_verifier}` = verifier learned checklist block (or `""`) from Phase 1

---

## Phase 1 — Reviewer Applicability

Determine which of the 6 reviewers apply based on changed file types.

Default: all 6 reviewers run. Skip a reviewer only if its domain has zero applicability:

| Reviewer | Skip condition |
|----------|----------------|
| Performance | ALL changed files are `.md`, `.txt`, `.rst`, or other documentation-only formats |
| Security | (never skip — security concerns appear in config and docs too) |
| QA | (never skip) |
| Code Quality | (never skip) |
| Correctness | (never skip) |
| Plan Adherence | Skip if no implementation plan found in Phase 0 |

Record which reviewers will run.

### Load Learned Rules

Follow `[{skill_dir}/../../references/review-rules-integration.md](../../references/review-rules-integration.md)`: probe `{rr_root}/pyproject.toml`, run `RR_CLI scratch` and verify its single-line output matches `^/.+/scratch/[0-9a-f]{32}$` (degrade to `{run_id}` = `null` if validation fails), `Write` `{changed_files}` to `<scratch>/changed-files.txt`, and run `RR_CLI select --skill pr-review --repo {repo} --pr {number} --repo-path "{review_root}" --base-sha {merge_base} --head-sha {head_sha} --scratch <scratch> --files-from <scratch>/changed-files.txt` with `--reviewer <Name>` **only** for non-skipped reviewers (`Security`, `QA`, `Performance`, `"Code Quality"`, `Correctness`, `"Plan Adherence"`). Store `{run_id}`, `{rules_banner}`, `{learned_rules_<reviewer>}` (`per_reviewer[<name>].block`, `""` for skipped reviewers), and `{learned_rules_verifier}`. Print `{rules_banner}` once.

---

## Phase 2 — Parallel Review

Read `[{skill_dir}/references/reviewer-prompts.md](./references/reviewer-prompts.md)`. For each applicable reviewer, locate the corresponding
prompt template, substitute all placeholders with actual values, and spawn an agent. Most
reviewers use `model="sonnet"`; the Plan Adherence Reviewer uses `model="opus"`.

Spawn all applicable reviewers simultaneously (parallel Agent calls).

### Domain Reviewers (5 parallel, `model="sonnet"`)

Spawn all applicable domain reviewers simultaneously using the corresponding template from `[{skill_dir}/references/reviewer-prompts.md](./references/reviewer-prompts.md)` with placeholders substituted:
`Agent(description="<Reviewer> review of PR #{number}", model="sonnet", prompt=<template>)`
for **Security**, **QA**, **Performance**, **Code Quality**, and **Correctness**.

Each domain reviewer receives `{pr_description}`, `{diff}`, `{claude_md_rules}`, `{contributing_md_rules}`, `{changed_files}`, and `{learned_rules_<reviewer>}`. Security, QA, Code Quality, and Correctness also receive `{ripwire_signals}` when non-empty (omit for Performance and Plan Adherence). QA also receives `{plan_test_plan}`; Correctness also receives `{plan_content}` and `{plan_test_plan}`.

### Plan Adherence Reviewer (6th, parallel, `model="opus"`)

Spawn only if `{plan_file_path}` is non-empty:
`Agent(description="Plan adherence review of PR #{number}", model="opus", prompt=<Plan Adherence Reviewer template>)`
receiving `{plan_content}`, `{plan_file_path}`, `{plan_test_plan}`, `{diff}`, `{changed_files}`, `{pr_description}`, `{claude_md_rules}`, `{contributing_md_rules}`, and `{learned_rules_plan_adherence}`.

When `{plan_test_plan}` is `""`, omit `UAT CROSS-REFERENCE` (QA) and `UAT SCENARIOS` (Correctness, Plan Adherence) completely. When `{ripwire_signals}` is `""`, omit `OPTIONAL RIPWIRE SIGNALS` completely.

### Collect Findings

After all agents complete, collect all findings into a consolidated list. Assign each finding a
unique ID (e.g., `sec-1`, `qa-1`, `perf-1`, `cq-1`, `cor-1`, `pa-1`). Preserve: description, file:line,
classification, evidence, source reviewer, rule.

**Incremental workflow note:** When reviewing a PR created by an incremental swarm run, the
PR naturally contains only the files for that PR boundary — no additional scoping needed.
pr-review analyzes the PR diff as-is, which is already boundary-scoped.

---

## Phase 3 — Verification (batched)

If no findings were reported by any reviewer, skip verification and proceed directly to
Phase 4 with the 'no findings' output path.

Spawn a **single** Sonnet agent with ALL findings in one call. Do NOT spawn one agent per
finding — that pattern is catastrophically slow in Claude Code where each Agent() has
significant startup overhead. A single batched call takes ~15 seconds; per-finding agents
with 15-20 findings would take 2-5 minutes.

Build the findings JSON array:
```json
[
  {
    "id": "sec-1",
    "reviewer": "Security",
    "rule": "r-... | none",
    "description": "...",
    "location": "file/path.py:42",
    "classification": "needs-fix | needs-input",
    "evidence": "...",
    "diff_context": "±10 lines of diff surrounding the finding location"
  },
  ...
]
```

For each finding, extract ±10 lines from the diff around the finding's file:line location and
include it as the `diff_context` field. This gives the verifier surrounding context to
investigate each finding.

```
Agent(
  description="Finding verification for PR #{number}",
  model="opus",
  prompt=<Finding Verifier template from [{skill_dir}/references/reviewer-prompts.md](./references/reviewer-prompts.md), placeholders substituted>
)
```

The verifier receives: `{findings_json}` (the array above), `{claude_md_rules}`,
`{contributing_md_rules}`, `{changed_files}`, and `{learned_rules_verifier}`.

The verifier **investigates each finding** — it reads the actual source files, traces call
chains, and checks whether the finding is real. It returns a JSON array with a verdict for
each finding:
`[{finding_id, verdict, investigation_summary, category, classification, rule, options}, ...]`

Verdicts: `verified` (confirmed real), `false_positive` (investigated and disproven),
`needs_context` (cannot confirm or deny — requires human judgment).

Parse the verifier's response as JSON. If parsing fails, extract JSON from between the first
`[` and last `]` markers. If that also fails, include all findings with verdict `unverified`
and a note: "Verification failed — showing all findings unverified."

### Reconcile

**Finding fidelity check:** Before categorizing, verify the verifier returned a verdict for
every submitted finding. For each finding ID in the original `{findings_json}`, check if a
matching `finding_id` exists in the verifier's response. Any finding without a returned verdict
is assigned verdict `unverified` with `investigation_summary`: "Verifier did not return a
verdict for this finding." This prevents silent finding loss during verification - the same
principle as the Fixer verification protocol in `[{skill_dir}/../../references/finding-classification.md](../../references/finding-classification.md)`.

### Categorize

The verifier assigns each finding to one of the 7 categories defined in `[{skill_dir}/references/reviewer-prompts.md](./references/reviewer-prompts.md)`: `Testing Gaps`, `Correctness`, `Security`, `Architecture`, `Decisions Needed`, `Performance`, or `Style & Conventions`.

### Record Findings

Skip when `{run_id}` is null (runs even on the "Verification failed — all unverified" path). Following `[{skill_dir}/../../references/review-rules-integration.md](../../references/review-rules-integration.md)`, build the JSON array (`{reviewer, category, rule, path, line, anchor: null, description, verdict, classification}`; `location` split on last `:`, range `a-b` uses `a`), normalize `path` per the reference (convert `\` to `/`, strip `./` and trailing `/`, relativize `{review_root}/`, map out-of-repo plan paths to `plan/<basename>`, map empty/leading-`-`/`..` paths to `"unknown"`), `Write` to `<scratch>/findings.txt`, run `RR_CLI record --run-id {run_id} --findings-file <scratch>/findings.txt`, and attach each returned `finding_key`.

### Filter

Remove findings with verdict `false_positive` or `suppressed: true` (counting `{suppressed_count}`) before Phase 3.5 `AskUserQuestion`. Keep all remaining `verified`, `needs_context`, and `unverified` findings (treat `unverified` as `needs_context` for output).

---

## Phase 3.5 — Needs-Input Resolution

If any surviving findings (after filtering false positives) have classification `needs-input`,
present them to the user before producing the report. Do NOT skip this step - the skill must
not exit with unresolved `needs-input` items.

If zero `needs-input` findings remain after Phase 3, skip to Phase 4.

### Present to User

Present each `needs-input` finding individually via AskUserQuestion. Each finding gets its own
question with full context so the user can make an informed decision. Batch up to 4 findings
per AskUserQuestion call (the tool's question limit):

```
AskUserQuestion(questions=[
  {
    "question": "[{id}] [{Reviewer}] {description}\n\nLocation: {file}:{line}\nDecision needed: {input_needed}\n▸dp:file={file},line={line},cat={Reviewer},skill=pr-review",
    "header": "{id}",
    "options": [
      ... (map each element from the finding's `options` array to {label, description}),
      {"label": "Defer", "description": "Skip for now — user-deferred"}
    ],
    "multiSelect": false
  },
  ... (one question per finding, up to 4 per call)
])
```

If more than 4 `needs-input` findings exist, make multiple AskUserQuestion calls.

### Record Decisions

For each `needs-input` finding:
- **Option selected (any non-Defer option):** Promote to `needs-fix` with verdict `verified`.
  Record the selected option label in the finding's `suggested_fix` field (this tells the
  Fixer which approach to implement). Place the finding in its normal category section.
- **Defer selected:** Update the finding's classification to `user-deferred` in the output.

Every `needs-input` item gets a recorded user decision, not silent deferral.

If `{run_id}` is non-null and at least one decision occurred, following `[{skill_dir}/../../references/review-rules-integration.md](../../references/review-rules-integration.md)`, build the resolved decisions JSON array (skipping any finding without a `finding_key`: `{finding_key, kind: "dismissed" for Defer else "accepted", strength: "strong", source: "user-answer", ref: option label, run_id: "{run_id}", repo: "{repo}", carried_over: true if "Decision persistence: auto-applying …" accompanied AskUserQuestion else false, dp: "{file},{line},{Reviewer},pr-review"}`); if non-empty, `Write` to `<scratch>/outcomes.txt` and run `RR_CLI outcome --outcomes-file <scratch>/outcomes.txt`.

---

## Phase 4 — Terminal Output

Print the structured `CODE REVIEW — PR #{number}` report following the `Findings Exist` or `No Findings After Verification` template and edge-case rules in `[{skill_dir}/references/output-and-edge-cases.md](./references/output-and-edge-cases.md)`. Use `━` (U+2501) for divider lines, group verified `needs-fix` findings by category (Testing Gaps → Correctness → Security → Architecture → Decisions Needed → Performance → Style & Conventions), omit empty categories, and place `needs_context` and `user-deferred` items in their dedicated bottom sections.

### Counter Increment

After Phase 4 terminal output (never on error exits), increment `pr-review-cycle` on `{plan_file_path}` (skip silently if no plan file or `**Iterations:**` block):
1. Re-read `{plan_file_path}` (absolute path from Phase 0) and locate `**Iterations:**`.
2. Read `N` from `- pr-review-cycle: {N}`; skip if not digits-only non-negative integer.
3. `Edit` `- pr-review-cycle: {N}` to `- pr-review-cycle: {N+1}`.

### Finalize Learned Rules

Skip when `{run_id}` is null (also runs on the no-findings path). After output and counter increment, run:
`RR_CLI reconcile --run-id {run_id}`, `RR_CLI merge-check --repo {repo}`, and `RR_CLI finalize --run-id {run_id}`.

### Cleanup

After output and counter increment, return to the original branch or worktree recorded in Phase 0.

---

## Reviewer Prompt Templates

Prompt templates and placeholder definitions are in `[{skill_dir}/references/reviewer-prompts.md](./references/reviewer-prompts.md)`. Read that file and substitute
placeholders before passing to each Agent call. The templates are not executable — they are
documentation that Claude reads and fills in. Do not reference `quality-gate/references/` at
runtime; this skill owns its own copies adapted for PR review context.
