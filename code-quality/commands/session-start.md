---
description: Start a session by loading project context or initializing new project
allowed-tools: Read, Write, Edit, Bash, AskUserQuestion
---

# Session Start — Load Context or Initialize Project

Prepare for productive work by loading existing project memory or setting up a new project.

## Your Task

### Step 1: Detect Project State

Detect the project memory directory using the convention in `code-quality/references/project-memory-reference.md` (Directory Detection section).

**If memory directory exists:** → Execute **Existing Project Flow**
**If no memory directory:** → Execute **New Project Flow**

---

## Existing Project Flow

### Step 1: Load Project Memory (Selective)

**Read ONLY these files:**
- `NEXT.md` — Immediate focus for this session
- `PROJECT.md` — Project knowledge (overview, architecture, decisions, gotchas)
- `WORK_ETHIC.md` — Agent behavior rules (if exists)
- `LESSONS.md` — Past lessons and patterns (if exists; silently incorporate relevant ones)

Do NOT recite lessons back to the user. Silently incorporate applicable lessons into your approach.

**DO NOT read at startup:**
- `TODO.md` — Only consult when user asks "what else to work on"
- `SESSIONS.md` — Only consult when historical context is explicitly needed

### Step 2: Check Project Standards

**Read CONTRIBUTING.md** (if exists) to understand:
- Commit message conventions
- Defined scopes
- Development workflow

### Step 3: Check Git State

```bash
git status
git branch
git log --oneline -5
```

Understand:
- Current branch
- Uncommitted changes
- Recent commits

### Step 3b: Tech radar alerts

1. Run `git remote get-url origin`. If there is no `origin` remote (or the command fails), skip silently.
2. Normalize the origin URL to its canonical `project_key`:
   - Convert SCP/SSH forms (`git@host:o/r(.git)` and `ssh://git@host/o/r(.git)`) to `https://host/o/r`
   - Strip userinfo (`user@` / `user:pass@`), lowercase the host and `owner/repo` path, and strip any trailing `.git` or `/`
3. Hash the normalized `project_key` with SHA-256 (lowercase hex) and compute the per-project alert file path:
   `${TECH_RADAR_STATE:-${XDG_DATA_HOME:-$HOME/.local/share}/tech-radar}/project-alerts/<sha256>.json`
4. If that file does not exist, skip silently. Otherwise read ONLY that single file with the Read tool and inspect its `alerts` array.
5. If `alerts` is non-empty, print a block (where `title` is already script-composed from validated fields, and `id` is `item_or_alert_id`):
```markdown
**Tech radar alerts:**
- [tier] title (id)
```
Otherwise print nothing.

### Step 4: Present Project Orientation

Provide a structured summary:

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📂 PROJECT: [Project Name from PROJECT.md or directory name]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

🎯 IMMEDIATE FOCUS (from NEXT.md):
[Specific next actions - pointer to TODO item]

📊 PROJECT CONTEXT (from PROJECT.md):
[Brief summary of current state]

⚠️ GOTCHAS (from PROJECT.md):
[Key things to watch out for]

🌿 GIT STATUS:
Branch: [branch name]
Changes: [summary]
Last commit: [last commit message]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Ready to work! Start with the immediate focus above.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

---

## New Project Flow

### Step 1: Confirm New Project Setup

Ask the user:
```
This appears to be a new project. Would you like me to:
1. Set up project memory (hack/ directory)?
2. Initialize CONTRIBUTING.md with commit standards?
3. Both?
```

If user declines, exit gracefully.

### Step 2: Interview About the Project

Ask targeted questions:

**About the project:**
- What is this project? (1-2 sentence description)
- What language/framework? (Python, Go, TypeScript, etc.)
- What's the primary goal or immediate milestone?

**About commit conventions:**
- Do you want to generate CONTRIBUTING.md now? (recommend yes)
- Any specific scopes you already know about? (optional)

**About initial setup:**
- Any immediate tasks to track?
- Any architectural decisions made?

### Step 3: Create Memory Directory

To ensure the memory directory isn't duplicated when creating git worktrees, you MUST create it in the main repository worktree.

1. Find the main worktree path:
```bash
git worktree list --porcelain | head -1 | sed 's/^worktree //'
```
*(If this fails, fall back to the current directory).*
Store this as `{main_worktree_path}`.

2. Create the directory in the main worktree:
```bash
mkdir -p {main_worktree_path}/hack
echo "hack/" >> {main_worktree_path}/.gitignore
```

Or use `.local/`, `scratch/`, or `.dev/` if the user prefers.

> **Note:** `session-start` and `session-end` are the only paths for creating memory directories. Other skills must
> not create the directory — they should skip memory operations if no validated dir is found.

### Step 4: Initialize Memory Files

**NEXT.md:**
```markdown
# Next Steps

## Immediate Focus

[First concrete action based on user's goal]
```

**PROJECT.md:**
```markdown
# Project

## Overview
[Project description from interview]
[Language/Framework]
[Primary goal/milestone]

## Architecture
[Initial architectural decisions, if any]

## Decisions
### [Date] - Initial Setup
- Language/Framework: [from interview]
- Memory system: hack/ directory
- Commit standards: [if CONTRIBUTING.md created]

## Gotchas & Discoveries
[Leave space for discoveries]

## Tooling
[For Python projects:]
**Always use `uv run` instead of direct `python` invocation** — because direct calls bypass the managed environment and its dependencies
- Use: `uv run script.py` NOT `python script.py`
- Use: `uv add package` NOT `pip install package`
```

**TODO.md:**
```markdown
## Active

- [ ] [Initial task 1]
- [ ] [Initial task 2]

## Completed

[Empty for now]
```

**SESSIONS.md:**
```markdown
# Session Log

## [Date]
- Initialized project memory
- [Created CONTRIBUTING.md if applicable]
- Set up initial TODO list
```

### Step 5: Optionally Generate CONTRIBUTING.md

If user requested it, run:
```
/contributing [project description]
```

### Step 6: Present Setup Summary

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
✨ PROJECT INITIALIZED
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📁 Created: hack/
   ├── NEXT.md       ← Start here
   ├── PROJECT.md    ← Project knowledge
   ├── TODO.md       ← Task tracking
   └── SESSIONS.md   ← Session log

[✓] Added hack/ to .gitignore
[✓] Initialized memory files
[✓] Created CONTRIBUTING.md (if applicable)

🎯 NEXT STEPS:
[From NEXT.md]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Ready to start! Use /session-end before finishing to sync.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

---

## Important Notes

- **Be selective:** Only load the files listed in Step 1 at startup
- **Be concise:** Summaries should be scannable, not essays
- **Don't overwhelm:** Focus on immediate focus from NEXT.md
- **Respect existing structure:** If files have custom formats, preserve them
- **Set expectations:** Remind user about `/session-end` at the end

## Output Format

Keep it visual and structured:
- Use boxes/separators for clarity
- Bullet points for key info
- Clear "Ready to work!" statement at the end

This command should make starting work frictionless—load only what you need to start working immediately.
