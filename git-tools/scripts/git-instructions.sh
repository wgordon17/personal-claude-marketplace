#!/usr/bin/env bash
# git-instructions.sh — Dynamic git workflow instructions for Claude Code
# Runs at SessionStart via git-tools plugin hook.
# Detects repo configuration and outputs tailored git instructions.
# REPLACES Claude's built-in git instructions (set includeGitInstructions: false).

install_atomic_executable() {
    local src="$1"
    local dst="$2"
    local tmp="${dst}.$$.tmp"

    [ -f "$src" ] || return 1
    if [ -f "$dst" ] && [ ! -L "$dst" ] && [ -x "$dst" ] && cmp -s "$src" "$dst" 2>/dev/null; then
        return 0
    fi
    if cp "$src" "$tmp" 2>/dev/null && chmod 700 "$tmp" 2>/dev/null && mv -f "$tmp" "$dst" 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null || true
    return 1
}

read_plugin_version() {
    local plugin_root="$1"
    local manifest=""
    local ver=""
    local ver_re='"version"[[:space:]]*:[[:space:]]*"([0-9]+\.[0-9]+\.[0-9]+)"'
    local semver_re='^[0-9]+\.[0-9]+\.[0-9]+$'

    for manifest in "$plugin_root/.claude-plugin/plugin.json" "$plugin_root/plugin.json"; do
        if [ -f "$manifest" ] && [ -r "$manifest" ]; then
            local line=""
            while IFS= read -r line || [ -n "$line" ]; do
                if [[ "$line" =~ $ver_re ]]; then
                    ver="${BASH_REMATCH[1]}"
                    break
                fi
            done 2>/dev/null < "$manifest"
            [ -n "$ver" ] && break
        fi
    done
    if [ -z "$ver" ]; then
        local base="$plugin_root"
        while [ "$base" != "/" ] && [ "${base%/}" != "$base" ]; do
            base="${base%/}"
        done
        base="${base##*/}"
        if [[ "$base" =~ $semver_re ]]; then
            ver="$base"
        fi
    fi
    REPLY="$ver"
}

semver_gt() {
    local a="$1" b="$2"
    local semver_re='^[0-9]+\.[0-9]+\.[0-9]+$'
    [[ "$a" =~ $semver_re ]] && [[ "$b" =~ $semver_re ]] || return 1

    local a1 a2 a3 b1 b2 b3
    IFS=. read -r a1 a2 a3 <<< "$a"
    IFS=. read -r b1 b2 b3 <<< "$b"

    if [ $((10#$a1)) -ne $((10#$b1)) ]; then
        [ $((10#$a1)) -gt $((10#$b1)) ]
        return
    fi
    if [ $((10#$a2)) -ne $((10#$b2)) ]; then
        [ $((10#$a2)) -gt $((10#$b2)) ]
        return
    fi
    [ $((10#$a3)) -gt $((10#$b3)) ]
}

write_atomic_stamp() {
    local content="$1"
    local dst="$2"
    local tmp="${dst}.$$.tmp"

    if [ -f "$dst" ] && [ ! -L "$dst" ] && [ -r "$dst" ]; then
        local existing=""
        IFS= read -r existing 2>/dev/null < "$dst" || true
        if [ "$existing" = "$content" ]; then
            return 0
        fi
    fi
    if printf '%s\n' "$content" > "$tmp" 2>/dev/null && chmod 600 "$tmp" 2>/dev/null && mv -f "$tmp" "$dst" 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null || true
    return 1
}

ensure_betterleaks_hook() {
    # Skip during pytest runs unless GIT_CONFIG_GLOBAL is isolated to a test file
    if [ -n "${PYTEST_CURRENT_TEST:-}" ] && [ -z "${GIT_CONFIG_GLOBAL:-}" ]; then
        return 0
    fi

    export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.cargo/bin"
    if ! command -v betterleaks >/dev/null 2>&1; then
        echo "Warning: betterleaks not found in PATH — global secret-scanning hook not enabled. Install with: brew install betterleaks"
        echo ""
        return 0
    fi

    local script_dir plugin_root config_dir hook_src sync_src hook_dst sync_dst hook_cmd
    local version_stamp this_ver installed_ver skip_install
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || return 0
    plugin_root="${CLAUDE_PLUGIN_ROOT:-$(cd "$script_dir/.." 2>/dev/null && pwd)}" || return 0
    config_dir="${BETTERLEAKS_CONFIG_DIR:-$HOME/.config/betterleaks}"
    hook_src="$plugin_root/git-hooks/betterleaks-hook.sh"
    sync_src="$plugin_root/scripts/sync-betterleaks-overlay.py"
    hook_dst="$config_dir/git-hook.sh"
    sync_dst="$config_dir/sync_overlay.py"
    version_stamp="$config_dir/.hook-plugin-version"
    if [ -n "${BETTERLEAKS_CONFIG_DIR:-}" ]; then
        hook_cmd="$hook_dst"
    else
        # Use literal ~ (not $HOME): written to ~/.gitconfig where ~/ is idiomatic, avoids
        # baking /Users/<name> into tracked dotfiles, and expands via Git's /bin/sh hook runner.
        # shellcheck disable=SC2088
        hook_cmd="~/.config/betterleaks/git-hook.sh"
    fi

    mkdir -p "$config_dir" 2>/dev/null || return 0
    chmod 700 "$config_dir" 2>/dev/null || true

    local REPLY=""
    read_plugin_version "$plugin_root"
    this_ver="$REPLY"
    installed_ver=""
    if [ -f "$version_stamp" ] && [ ! -L "$version_stamp" ] && [ -r "$version_stamp" ]; then
        IFS= read -r installed_ver 2>/dev/null < "$version_stamp" || true
        installed_ver="${installed_ver%$'\r'}"
        installed_ver="${installed_ver#"${installed_ver%%[![:space:]]*}"}"
        installed_ver="${installed_ver%"${installed_ver##*[![:space:]]}"}"
    fi

    skip_install=0
    if [ -n "$this_ver" ] \
        && semver_gt "$installed_ver" "$this_ver" \
        && [ -f "$hook_dst" ] && [ ! -L "$hook_dst" ] && [ -x "$hook_dst" ] \
        && [ -f "$sync_dst" ] && [ ! -L "$sync_dst" ] && [ -x "$sync_dst" ]; then
        skip_install=1
    fi

    if [ "$skip_install" -eq 0 ]; then
        if install_atomic_executable "$hook_src" "$hook_dst" \
            && install_atomic_executable "$sync_src" "$sync_dst" \
            && [ -n "$this_ver" ] && [ -f "$hook_dst" ] && [ -f "$sync_dst" ]; then
            write_atomic_stamp "$this_ver" "$version_stamp"
        fi
    fi

    if [ "$(git config --global --get hook.betterleaks.event 2>/dev/null || true)" != "prepare-commit-msg" ]; then
        git config --global hook.betterleaks.event prepare-commit-msg 2>/dev/null || true
    fi
    if [ "$(git config --global --get hook.betterleaks.parallel 2>/dev/null || true)" != "true" ]; then
        git config --global hook.betterleaks.parallel true 2>/dev/null || true
    fi
    if [ "$(git config --global --get hook.betterleaks.command 2>/dev/null || true)" != "$hook_cmd" ]; then
        git config --global hook.betterleaks.command "$hook_cmd" 2>/dev/null || true
    fi

    if [ -z "${PYTEST_CURRENT_TEST:-}" ] && [ -x "$sync_dst" ] && command -v uv >/dev/null 2>&1; then
        local active_cfg="$config_dir/betterleaks-unified.toml"
        if [ ! -f "$active_cfg" ] || [ "$sync_dst" -nt "$active_cfg" ]; then
            ({ uv run --no-config "$sync_dst" --offline || uv run --no-config "$sync_dst"; } </dev/null >/dev/null 2>&1 &)
        fi
    fi
}

ensure_betterleaks_hook

# Early exit: not a git repo
if ! git rev-parse --git-dir >/dev/null 2>&1; then
    exit 0
fi

# Temp file for network fallback in detect_mainline; cleaned up on any exit
TMPFILE=$(mktemp /tmp/.git-instructions-lsremote.XXXXXX)
trap 'rm -f "$TMPFILE" 2>/dev/null' EXIT

# ============================================================================
# Detection functions (macOS bash 3.2 compatible — no associative arrays,
# no mapfile, no GNU timeout)
# ============================================================================

detect_mainline() {
    local mainline=""

    # Try symbolic ref for origin HEAD (no network call)
    mainline=$(git symbolic-ref refs/remotes/origin/HEAD 2>/dev/null | sed 's|refs/remotes/origin/||')

    if [ -z "$mainline" ]; then
        # Try upstream HEAD (fork repos)
        mainline=$(git symbolic-ref refs/remotes/upstream/HEAD 2>/dev/null | sed 's|refs/remotes/upstream/||')
    fi

    if [ -z "$mainline" ]; then
        # Network fallback: git ls-remote with 5s timeout
        # Uses polling loop (bash 3.2 compatible — no wait -n, no GNU timeout)
        # TMPFILE created at script level with mktemp; cleaned up by EXIT trap
        git ls-remote --symref origin HEAD >"$TMPFILE" 2>/dev/null &
        local LS_PID=$!
        local TIMEOUT=5
        while [ $TIMEOUT -gt 0 ]; do
            if ! kill -0 $LS_PID 2>/dev/null; then break; fi
            sleep 1
            TIMEOUT=$((TIMEOUT - 1))
        done
        kill $LS_PID 2>/dev/null || true
        wait $LS_PID 2>/dev/null || true
        if [ -s "$TMPFILE" ]; then
            mainline=$(grep "^ref: refs/heads/" "$TMPFILE" 2>/dev/null | head -1 | sed 's|ref: refs/heads/||' | awk '{print $1}')
        fi
    fi

    if [ -z "$mainline" ]; then
        # Local branch existence fallback
        if git show-ref --verify --quiet refs/heads/main 2>/dev/null; then
            mainline="main"
        elif git show-ref --verify --quiet refs/heads/master 2>/dev/null; then
            mainline="master"
        else
            mainline="main"
        fi
    fi

    echo "$mainline"
}

parse_url_owner() {
    # Extract owner from a git remote URL (SSH SCP-style, ssh://, or HTTPS)
    echo "$1" | sed -E 's|\.git$||; s|.*[:/]([^/]+)/[^/]+$|\1|'
}

parse_url_owner_repo() {
    # Extract owner/repo from a git remote URL (SSH SCP-style, ssh://, or HTTPS)
    echo "$1" | sed -E 's|\.git$||; s|.*[:/]([^/]+/[^/]+)$|\1|'
}

detect_fork() {
    # Returns owner of upstream remote if fork, empty string otherwise
    local upstream_url
    upstream_url=$(git remote get-url upstream 2>/dev/null || echo "")
    if [ -z "$upstream_url" ]; then
        echo ""
        return
    fi

    local owner
    owner=$(parse_url_owner "$upstream_url")
    # Validate owner contains only safe characters
    if echo "$owner" | grep -qE '^[a-zA-Z0-9_.-]+$'; then
        echo "$owner"
    else
        echo ""
    fi
}

detect_conventions() {
    # Returns "yes", "maybe", or "no"
    # First check for commitlint config files
    local config_found=0
    for f in .commitlintrc .commitlintrc.js .commitlintrc.ts .commitlintrc.json .commitlintrc.yaml .commitlintrc.yml commitlint.config.js commitlint.config.ts commitlint.config.mjs; do
        if [ -f "$f" ]; then
            config_found=1
            break
        fi
    done

    if [ "$config_found" -eq 1 ]; then
        echo "yes"
        return
    fi

    # Analyze last 10 commit messages for conventional commit pattern
    local total=0
    local matching=0
    while IFS= read -r msg; do
        total=$((total + 1))
        if echo "$msg" | grep -qE "^(feat|fix|docs|chore|refactor|test|perf|style|build|ci)(\(.+\))?!?:[[:space:]].+"; then
            matching=$((matching + 1))
        fi
    done < <(git log -10 --format="%s" 2>/dev/null || true)

    if [ "$total" -eq 0 ]; then
        echo "no"
        return
    fi

    # 7/10 or more = yes, 3/10 or more = maybe
    local threshold_yes=7
    local threshold_maybe=3
    # Scale thresholds to actual total
    if [ "$total" -lt 10 ]; then
        threshold_yes=$(( (total * 7 + 9) / 10 ))
        threshold_maybe=$(( (total * 3 + 9) / 10 ))
    fi

    if [ "$matching" -ge "$threshold_yes" ]; then
        echo "yes"
    elif [ "$matching" -ge "$threshold_maybe" ]; then
        echo "maybe"
    else
        echo "no"
    fi
}

# ============================================================================
# Gather detection results
# ============================================================================

MAINLINE=$(detect_mainline)
UPSTREAM_OWNER=$(detect_fork)
TRAILERS_REQUIRED=$(git config --get --type=bool claude-code.commit-trailers-required 2>/dev/null || echo "false")
SUBJECT_PATTERN=$(git config --get claude-code.commit-subject-pattern 2>/dev/null || true)
if [ "$TRAILERS_REQUIRED" = "true" ]; then
    CONVENTIONS="no"
else
    CONVENTIONS=$(detect_conventions)
fi

# Determine if this is a fork
IS_FORK=0
if [ -n "$UPSTREAM_OWNER" ]; then
    IS_FORK=1
fi

# ============================================================================
# Output: Git Instructions for Claude
# ============================================================================

cat <<'HEADER'
# Git Workflow Instructions

These instructions replace Claude Code's built-in git instructions.
If you see duplicate built-in git instructions in this session, warn the user:
"Built-in git instructions may be duplicating these — set includeGitInstructions: false in settings.json."

HEADER

DETECTED_CONFIG="mainline=\`${MAINLINE}\`"
if [ "$IS_FORK" -eq 1 ]; then
    DETECTED_CONFIG="${DETECTED_CONFIG}, fork (upstream owner: \`${UPSTREAM_OWNER}\`)"
fi
if [ "$TRAILERS_REQUIRED" = "true" ]; then
    DETECTED_CONFIG="${DETECTED_CONFIG}, project commit format (trailers required)"
elif [ "$CONVENTIONS" = "yes" ]; then
    DETECTED_CONFIG="${DETECTED_CONFIG}, conventional commits"
elif [ "$CONVENTIONS" = "maybe" ]; then
    DETECTED_CONFIG="${DETECTED_CONFIG}, conventional commits (likely)"
fi
echo "**Detected configuration:** ${DETECTED_CONFIG}"
echo ""

if [ "$TRAILERS_REQUIRED" = "true" ]; then
    cat <<'GIT_SAFETY_PROJECT'

## Git Safety Protocol

- NEVER force push to the mainline branch
- NEVER skip hooks (--no-verify, --no-gpg-sign)
- NEVER commit directly to mainline — always use feature branches
- NEVER update git config
- NEVER add Co-Authored-By trailers to commits
- Prefer staging specific files by name over `git add -A` or `git add .`
- Create new commits rather than amending existing ones
- Use HEREDOC format for commit messages (see Commit Workflow below)

GIT_SAFETY_PROJECT
else
    cat <<'GIT_SAFETY'

## Git Safety Protocol

- NEVER force push to the mainline branch
- NEVER skip hooks (--no-verify, --no-gpg-sign)
- NEVER commit directly to mainline — always use feature branches
- NEVER update git config
- NEVER add Signed-off-by, Assisted-by, or Co-Authored-By trailers to commits
- Prefer staging specific files by name over `git add -A` or `git add .`
- Create new commits rather than amending existing ones
- Use HEREDOC format for commit messages (see Commit Workflow below)

GIT_SAFETY
fi

# Branch workflow section with dynamic mainline
cat <<BRANCH_WORKFLOW

## Branch Workflow

Create all feature branches from \`${MAINLINE}\`:

\`\`\`bash
git fetch origin ${MAINLINE}
git switch -c <branch-name> origin/${MAINLINE}
\`\`\`

BRANCH_WORKFLOW

if [ "$IS_FORK" -eq 1 ]; then
    cat <<FORK_BRANCH
In this fork repo, sync from upstream before branching:

\`\`\`bash
git fetch upstream ${MAINLINE}
git switch -c <branch-name> upstream/${MAINLINE}
\`\`\`

FORK_BRANCH
fi

cat <<'BRANCH_RULES'
Branch naming: kebab-case descriptive names. Never stack branches — every feature branch is independent of other feature branches.

BRANCH_RULES

if [ "$CONVENTIONS" = "yes" ] || [ "$CONVENTIONS" = "maybe" ]; then
    cat <<'BRANCH_CONVENTIONAL'
Conventional commit prefixes for branch names: `feat/`, `fix/`, `docs/`, `chore/`, `refactor/`, `test/`.

BRANCH_CONVENTIONAL
fi

if [ "$TRAILERS_REQUIRED" = "true" ]; then
    EFFECTIVE_SUBJECT_PATTERN="${SUBJECT_PATTERN:-^([A-Z][A-Z0-9]+-[0-9]+|NO-ISSUE): }"
    cat <<COMMIT_WORKFLOW_PROJECT

## Commit Workflow

Follow these steps in order:

1. **Status** — see what changed:
   \`\`\`bash
   git status
   \`\`\`

2. **Diff** — review staged and unstaged changes:
   \`\`\`bash
   git diff
   git diff --staged
   \`\`\`

3. **Log** — check recent commit messages for style reference:
   \`\`\`bash
   git log --oneline -10
   \`\`\`

4. **Draft the commit message** — write it mentally before staging.

5. **Stage specific files** — never use \`git add -A\` or \`git add .\`:
   \`\`\`bash
   git add path/to/file1 path/to/file2
   \`\`\`

6. **Commit with signoff and HEREDOC** — always use \`-s\` and include \`Assisted-by:\` (never inline -m for multi-word messages):
   \`\`\`bash
   git commit -s -m "\$(cat <<'EOF'
   PROJ-123: short description

   Assisted-by: Claude <noreply@anthropic.com>
   EOF
   )"
   \`\`\`

**Commit message rules:**
- Subject line MUST match \`${EFFECTIVE_SUBJECT_PATTERN}\` (e.g., \`PROJ-123: description\` or \`NO-ISSUE: description\`)
- Include \`Signed-off-by:\` via \`git commit -s\`
- Include an \`Assisted-by:\` trailer line
- NEVER include Co-Authored-By trailers

COMMIT_WORKFLOW_PROJECT
else
    cat <<'COMMIT_WORKFLOW'

## Commit Workflow

Follow these steps in order:

1. **Status** — see what changed:
   ```bash
   git status
   ```

2. **Diff** — review staged and unstaged changes:
   ```bash
   git diff
   git diff --staged
   ```

3. **Log** — check recent commit messages for style reference:
   ```bash
   git log --oneline -10
   ```

4. **Draft the commit message** — write it mentally before staging.

5. **Stage specific files** — never use `git add -A` or `git add .`:
   ```bash
   git add path/to/file1 path/to/file2
   ```

6. **Commit with HEREDOC** — always use this format (never inline -m for multi-word messages):
   ```bash
   git commit -m "$(cat <<'EOF'
   type(scope): short present-tense description
   EOF
   )"
   ```

**Commit message rules:**
- Use present indicative tense: "adds feature" not "add feature" or "added feature"
- Keep the subject line under 72 characters
- No trailing period
- NEVER include Signed-off-by, Assisted-by, or Co-Authored-By trailers

COMMIT_WORKFLOW
fi

if [ "$CONVENTIONS" = "yes" ] || [ "$CONVENTIONS" = "maybe" ]; then
    cat <<'CONVENTIONAL_TABLE'

### Conventional Commits

This repository uses Conventional Commits format: `type(scope): description`

| Type | When to use |
|------|-------------|
| `feat` | New feature or capability |
| `fix` | Bug fix |
| `docs` | Documentation only |
| `chore` | Maintenance, dependencies, config |
| `refactor` | Code restructure (no behavior change) |
| `test` | Tests only |
| `perf` | Performance improvement |
| `style` | Formatting only (no logic change) |
| `build` | Build system, CI |
| `ci` | CI/CD config only |

Breaking changes: append `!` after type/scope — `feat(api)!: renames endpoint`

CONVENTIONAL_TABLE
fi

# PR workflow with dynamic fork/non-fork behavior
cat <<PR_WORKFLOW

## PR Workflow

1. **Analyze changes** — review all commits since branching from \`${MAINLINE}\`:
   \`\`\`bash
   git log --oneline origin/${MAINLINE}..HEAD
   git diff origin/${MAINLINE}...HEAD
   \`\`\`
   Check the commit list for WIP-style language (wip, try, maybe, testing, debug, temp,
   experiment, fixup, squash) or more than 2 commits sharing the same \`(scope)\` —
   squash or reword before pushing if either turns up.

2. **Push to origin**:
   \`\`\`bash
   git push -u origin HEAD
   \`\`\`

3. **Create PR** via \`gh\` CLI — always pass \`--title\`, \`--body\`, and \`--head\` (no interactive prompts):

PR_WORKFLOW

if [ "$IS_FORK" -eq 1 ]; then
    UPSTREAM_REPO=$(parse_url_owner_repo "$(git remote get-url upstream 2>/dev/null)")
    ORIGIN_OWNER=$(parse_url_owner "$(git remote get-url origin 2>/dev/null)")
    # Validate before interpolation into session instructions
    if ! echo "$UPSTREAM_REPO" | grep -qE '^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$'; then
        UPSTREAM_REPO="<upstream-owner>/<upstream-repo>"
    fi
    if ! echo "$ORIGIN_OWNER" | grep -qE '^[a-zA-Z0-9_.-]+$'; then
        ORIGIN_OWNER="<fork-owner>"
    fi
    cat <<FORK_PR
   **Fork repo — \`upstream\` = PR target, \`origin\` = PR head (your fork).**
   Use a multiline double-quoted string for \`--body\`. Never use HEREDOC, \`--body-file\`, or pipes.
   \`\`\`bash
   BRANCH=\$(git branch --show-current)
   gh pr create --repo ${UPSTREAM_REPO} --head "${ORIGIN_OWNER}:\$BRANCH" --draft \\
     --title "type(scope): description" \\
     --body "## Summary
- What changed and why"
   \`\`\`

FORK_PR
else
    cat <<'NONFORK_PR'
   Use a multiline double-quoted string for `--body`. Never use HEREDOC, `--body-file`, or pipes.
   ```bash
   BRANCH=$(git branch --show-current)
   gh pr create --head "$BRANCH" --draft \
     --title "type(scope): description" \
     --body "## Summary
- What changed and why"
   ```

NONFORK_PR
fi

cat <<'PR_FORMAT'
**Always create PRs as drafts** (`--draft`). Draft PRs signal that the work is not ready
for human review — the LLM created the PR for CI and visibility, not for merge. The user
marks it ready-for-review when they are satisfied with the changes.

**PR body rules:** Max 3 bullets under `## Summary`.

**NEVER include in PR descriptions:**
- "Test plan" sections
- TODO lists or checkbox checklists (`- [ ]`)
- File lists ("Files changed: ...")
- Meta-commentary ("This PR is a work in progress...")
- More than 3 bullet points under Summary

**Issue linking:** If the current branch has a plan file with a `**Tracker:**` field, follow
the parsing, validation, and linking rules in `code-quality/references/tracker-field-spec.md`.
Use `--repo <owner/repo>` parsed from the Tracker field value (not from git remotes).

PR_FORMAT

# Before PR: rebase instructions
cat <<REBASE
**Before opening the PR**, rebase onto the latest \`${MAINLINE}\`:
\`\`\`bash
git fetch origin ${MAINLINE}
git rebase origin/${MAINLINE}
\`\`\`

REBASE

if [ "$IS_FORK" -eq 1 ]; then
    cat <<FORK_REBASE
In this fork repo, rebase onto upstream instead:
\`\`\`bash
git fetch upstream ${MAINLINE}
git rebase upstream/${MAINLINE}
\`\`\`

FORK_REBASE
fi

cat <<AFTER_MERGE
After PR merge, sync and rebase any other active branches:
\`\`\`bash
git fetch --all
git switch <other-branch>
git rebase origin/${MAINLINE}
\`\`\`

AFTER_MERGE

# ============================================================================
# Project-specific overrides
# ============================================================================

REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null)

# Include CONTRIBUTING guide if present (commit scopes, conventions)
# Check common community locations: root, .github/, docs/
CONTRIBUTING_FILE=""
for candidate in \
    "$REPO_ROOT/CONTRIBUTING.md" \
    "$REPO_ROOT/contributing.md" \
    "$REPO_ROOT/.github/CONTRIBUTING.md" \
    "$REPO_ROOT/.github/contributing.md" \
    "$REPO_ROOT/docs/CONTRIBUTING.md" \
    "$REPO_ROOT/docs/contributing.md"; do
    if [ -f "$candidate" ]; then
        CONTRIBUTING_FILE="$candidate"
        break
    fi
done

if [ -n "$CONTRIBUTING_FILE" ]; then
    echo ""
    echo "# Project Contributing Guidelines"
    echo ""
    echo "Follow the commit conventions and scopes from this project's contributing guide."
    echo ""
    cat "$CONTRIBUTING_FILE"
fi

# Include project-specific git overrides if present
if [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/hack/git-instructions.md" ]; then
    echo ""
    echo "# Project-Specific Git Instructions"
    echo ""
    cat "$REPO_ROOT/hack/git-instructions.md"
fi
