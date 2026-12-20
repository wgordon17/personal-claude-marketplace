# Review Rules Integration Reference

> **Cross-reference note:** This file is referenced by multiple review and fix skills. When editing, check all consumers.
> Consumers — Skills: pr-review, plan-review, quality-gate, fix.

Canonical integration contract for the `review-rules` CLI (`code-quality/review-rules/`). Every review skill that loads learned rules, records findings, records user/fix outcomes, reconciles disappeared anchors, upgrades merged fixes, and finalizes runs follows this specification so `SKILL.md` files stay concise.

---

## CLI Location & Probe

- **Plugin-relative CLI root:**
  `{rr_root} = {skill_dir}/../../review-rules`
  (The harness provides each skill's base directory as `{skill_dir}`.)
- **Canonical invocation (`RR_CLI`):**
  ```bash
  UV_PROJECT_ENVIRONMENT="${REVIEW_RULES_VENV:-$HOME/.cache/review-rules/venv}" uv run --frozen --project "{rr_root}" review-rules
  ```
  `--project` locates `pyproject.toml`/`uv.lock` without changing the working directory (unlike `--directory`, which would `chdir` into the plugin cache). `UV_PROJECT_ENVIRONMENT` keeps the virtual environment out of `~/.claude/plugins/cache/`. `--frozen` prevents lockfile writes.
- **Pre-use probe:** Before the first `RR_CLI` call, check:
  ```bash
  test -f "{rr_root}/pyproject.toml"
  ```
  - If the probe fails: print `rules: unavailable (plugin root unresolved: {rr_root})`, set `{run_id}` = `null` and all `{learned_rules_*}` = `""`, and skip every subsequent rules step.
  - On any CLI failure (non-zero exit or unparsable JSON): print `rules: unavailable (cli error: <first line of stderr>)`; if `select` failed, set `{run_id}` = `null`, `{rules_banner}` = that line, and all `{learned_rules_*}` = `""`. Never abort a review because `review-rules` is unavailable.
  - If `select` exits `0` with `status: "unavailable"`: print its `banner` once; when `run_id` is `null`, skip `record`, `outcome`, `reconcile`, `merge-check`, and `finalize`.

---

## Input Validation & Trust Boundaries

Validate all untrusted PR/branch metadata and CLI outputs before passing them to `git` or `RR_CLI`:

- **Repository & PR number (from `<PR-URL>`):**
  - `{url_owner}/{url_repo}` must match `^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$` with neither segment equal to `.` or `..`. Store as `{repo}`. Never substitute `gh repo view` when `<PR-URL>` is known (`gh repo view` can resolve to a personal fork when `remote.origin.gh-resolved` is set).
  - `{number}` must match `^[0-9]+$`.
- **Base branch (`{base_branch}`):** Validate against `^[A-Za-z0-9._/-]+$`, reject `..`, leading `-`, and `@{`, **before** running `git -C "{review_root}" fetch origin -- "{base_branch}"`.
- **Commit SHAs (`{merge_base}`, `{head_sha}`):** Validate against `^[0-9a-f]{7,64}$`.
- **Project rules (`CLAUDE.md`, `CONTRIBUTING.md`):** In `pr-review`, read exclusively from `{merge_base}` via `git -C "{review_root}" cat-file -p {merge_base}:CLAUDE.md` and `git -C "{review_root}" cat-file -p {merge_base}:CONTRIBUTING.md` — never from the PR worktree.
- **Scratch directory (`<scratch>`):** Output of `RR_CLI scratch` must be a single line, absolute path matching `^/.+/scratch/[0-9a-f]{32}$`. Reject and degrade to `{run_id}` = `null` if it fails validation.

---

## Scratch Files (`.txt` Extension Required)

Skills never pipe or interpolate JSON payloads, changed-file lists, or option labels into Bash commands. Instead:

1. Run `RR_CLI scratch` to create a `0700` directory under `~/.local/share/review-rules/scratch/<32-hex>`.
2. Use the native `Write` tool to write inputs into `<scratch>/changed-files.txt`, `<scratch>/findings.txt`, and `<scratch>/outcomes.txt`.
3. Pass their absolute paths via `--files-from`, `--findings-file`, and `--outcomes-file`.
4. `RR_CLI finalize --run-id {run_id}` removes `<scratch>` safely at the end of the run (`doctor` prunes scratch directories older than 1 day).

**Why `.txt` is mandatory even when the body is JSON:** `dev-guard`'s `_guard_comment_narration` (`dev-guard/hooks/tool-selection-guard.py`) skips `.txt` (`_COMMENT_NARRATION_SKIP_EXTENSIONS`), whereas `.json` and `.yaml` are scanned by `(?:#|//)[^\n]*` and hard-blocked (exit `2`) whenever `https://` or `#` (such as `PR #45` or source comments inside descriptions) co-occurs with prose keywords (`"Phase 2"`, `"supersedes"`, etc.). The `review-rules` CLI reads JSON payloads with `json.loads` regardless of file extension.

**One-time allow rule:** `review-rules init` prints the optional `~/.claude/settings.json` `permissions.allow` entry:
```text
Edit(~/.local/share/review-rules/scratch/**)
```
`Edit(path)` governs `Edit`, `Write`, `NotebookEdit`, and `MultiEdit`. Do **not** configure `Write(...)` — `Write(path)` matches no tool calls and produces a Claude Code startup warning (`v2.1.210+`). If `permissions.blockWritesOutsideWorkingDirectories: true` is enabled, also add `~/.local/share/review-rules/scratch` to `permissions.additionalDirectories`.

---

## Subcommand Flag Reference

| Subcommand | Flags | Purpose & Output |
|------------|-------|------------------|
| `scratch` | *(none)* | Creates a `0700` scratch dir; prints absolute path. |
| `select` | `--skill {pr-review\|plan-review\|quality-gate\|fix}` `--files-from PATH` `[--repo OWNER/REPO]` `[--pr N]` `[--branch NAME]` `[--base-sha SHA]` `[--head-sha SHA]` `[--repo-path DIR]` `[--scratch DIR]` `[--reviewer NAME ...]` `[--worktree-anchors]` `[--no-fetch]` | Selects, ranks, and records loaded rules; prints JSON `{run_id, status, banner, rules_sha, fetched, fetch_error, per_reviewer: {<name>: {rule_ids, block}}, verifier: {rule_ids, block}, truncated}`. Repeat `--reviewer` once per non-skipped native reviewer. |
| `record` | `--run-id ID` `--findings-file PATH` | Records findings, verifies/redacts anchors, checks suppressions; prints `{"findings": [{"index", "finding_key", "suppressed", "duplicate"}], "invalid_citations": n}`. |
| `outcome` | `--outcomes-file PATH` *(or single-item `--finding-key K --kind accepted\|dismissed\|fixed --strength strong\|weak --source user-answer\|fix\|anchor-diff\|merge --ref REF [--run-id ID] [--repo OWNER/REPO] [--branch NAME] [--carried-over] [--dp FILE,LINE,CAT,SKILL]`)* | Records decisions/fixes and updates suppressions; prints `{"recorded": n, "outcomes": [...]}`. |
| `reconcile` | `--run-id ID` | Infers weak `fixed` (`source=anchor-diff`) outcomes for earlier PR findings whose anchor disappeared at `head_sha`. |
| `merge-check` | `[--repo OWNER/REPO]` | Upgrades weak `source=fix` outcomes to strong `accepted` (`source=merge`) once merged PRs remove the anchor. |
| `finalize` | `--run-id ID` | Marks run `finalized` and deletes its `scratch_dir`. |

---

## Payload Schemas

### `<scratch>/changed-files.txt`

Newline-separated list of repo-relative file paths from `{changed_files}` (empty file if none).

### `<scratch>/findings.txt`

JSON array written before filtering so false positives are recorded too:

```json
[
  {
    "reviewer": "Security",
    "category": "Security",
    "rule": "r-example-rule",
    "path": "src/auth.py",
    "line": 42,
    "anchor": null,
    "description": "Concise finding description",
    "verdict": "verified",
    "classification": "needs-fix"
  }
]
```

- `reviewer`: native reviewer name (`Security`, `QA`, `Performance`, `Code Quality`, `Correctness`, `Plan Adherence`, etc.).
- `category`: verifier-assigned category (or reviewer domain when verification failed).
- `rule`: rule ID cited by the verifier/reviewer, or `"none"`.
- `path` and `line`: split `location` `file:line` on the last `:`; set `line` to `null` when absent or non-integer; for a line range `a-b`, use integer `a`. Normalize `path` to a repo-relative POSIX path before writing `findings.txt`:
  - Convert `\` to `/`, strip leading `./` and trailing `/`.
  - If `path` starts with `{review_root}/`, strip that prefix to make it repo-relative.
  - If `path` is an out-of-repo absolute path (such as `{plan_file_path}` cited by Plan Adherence), map it to `plan/<basename>` (safe relative identifier without leading `/` or `..`).
  - If `path` is empty, starts with `-`, or contains `..` segments, map it to `"unknown"` rather than aborting the batch.
- `anchor`: leave `null` for code reviews (`record` reads and redacts `{head_sha}:<path>` internally via `run_safe_git` without shell-quoting `<path>`).
- `verdict`: one of `verified`, `false_positive`, `needs_context`, `unverified`.
- `classification`: `needs-fix`, `needs-input`, or `user-deferred`.

### `<scratch>/outcomes.txt`

JSON array of resolved `AskUserQuestion` decisions (`source: "user-answer"`) or applied fixes (`source: "fix"`):

```json
[
  {
    "finding_key": "{finding_key}",
    "kind": "accepted",
    "strength": "strong",
    "source": "user-answer",
    "ref": "Use parameterized query",
    "run_id": "{run_id}",
    "repo": "{repo}",
    "carried_over": false,
    "dp": "src/auth.py,42,Security,pr-review"
  }
]
```

- `kind`: `"dismissed"` when `"Defer"` was selected; `"accepted"` for any non-Defer option or applied fix.
- `strength`: `"strong"` for `user-answer` (`record_outcomes` downgrades automatically when `carried_over` is `true` or when `dp` matches an older `review-decisions.json` entry); `"weak"` for `source: "fix"` (upgraded to `"strong"` only by `merge-check` after the PR merges with the fix intact).
- `ref`: selected option label verbatim for `user-answer`; `"working-tree@<head_sha>"` for `source: "fix"`. Resolve `head_sha=$(git rev-parse HEAD)` and validate against `^[0-9a-f]{7,64}$` before writing the literal `working-tree@<head_sha>` string via `Write` (never shell-interpolate).
- `carried_over`: `true` if `dev-guard`'s `Decision persistence: auto-applying …` context line accompanied the `AskUserQuestion` result, else `false` (`user-answer` only).
- `dp`: the four `▸dp:` fields verbatim (`"{file},{line},{Reviewer},{skill}"`, `user-answer` only).

For `source: "fix"` entries (used by `/quality-gate` fixed items and `/fix` `findings_fixed` items having a `finding_key`):
```json
{
  "finding_key": "{finding_key}",
  "kind": "accepted",
  "strength": "weak",
  "source": "fix",
  "ref": "working-tree@<head_sha>",
  "run_id": "{run_id_or_source_run_id}",
  "repo": "{repo}",
  "branch": "{branch}"
}
```
- `run_id` (for `source: "fix"`): `{run_id}` or `{source_run_id}` string, or JSON `null` if absent (never `""` or `"null"`).

---

## Report Suffix Convention

Each reported finding line in the terminal report ends with ` ▸fk:{finding_key}` (omitted when `{finding_key}` is absent). `▸dp:` metadata appears only in `AskUserQuestion` question text and is unchanged.
