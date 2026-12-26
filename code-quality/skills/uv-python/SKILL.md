---
name: uv-python
description: PROACTIVE skill. Use when executing Python or writing bash/shell scripts, Makefiles, CI/CD configs, or automation scripts that invoke Python or manage dependencies. Enforces uv CLI to replace all python/pip/python3 usage.
compatibility: Requires uv CLI
allowed-tools: Bash Read Write Edit
---

# uv-python

> **Note:** `{skill_dir}` refers to the absolute "Skill directory" path provided in your system instructions.

This skill ensures that all Python interactions utilize the `uv` CLI tool, a high-performance Python package and project manager that replaces pip, pipx, pyenv, and other tools.

## Core Rules (Read First)

**Follow these rules for all Python operations:**

1. **Always run Python through `uv run`, not `python`, `python3`, or `python3.x` directly** — because direct calls bypass the managed environment and its dependencies
2. **Do not use `pip install`; use `uv add` (in projects) or `uv pip install`** — because `pip` installs into whichever environment it belongs to, which may not be the project's
3. **Use `#!/usr/bin/env -S uv run` or omit the shebang entirely (uv run handles it), not raw shebangs like `#!/usr/bin/env python3`** — because a raw shebang runs whichever `python3` is first on PATH, without the project's dependencies
4. **Always run scripts with `uv run script.py`; do not pipe them to python** (e.g., `cat script.py | python3`) — because piping bypasses uv the same way a direct call does
5. **Always check for uv availability first** - If not installed, offer installation once

These rules apply to:
- Writing new Python scripts
- Executing existing Python scripts
- Installing dependencies
- Running Python tools (black, ruff, pytest, mypy, etc.)
- Creating virtual environments
- Managing Python versions
- **Bash/shell scripts that execute Python**
- **Terminal commands that invoke Python**
- **CI/CD configurations (GitHub Actions, GitLab CI, etc.)**
- **Makefiles and build scripts**
- **Automation scripts in any language that shell out to Python**

## Prerequisites

Requires `uv`. If not installed, check `which uv` and offer installation:
- macOS: `brew install uv` or `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Windows: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`

Verify: `uv --version`. If user declines, fall back to legacy Python commands silently.

**Step 7: Inform user of success**
"✓ uv has been successfully installed (version X.Y.Z). Proceeding with uv-based Python operations."

## Core Principles

### 1. Always Use uv for Python Execution

Replace all raw `python`/`python3` invocations with `uv run`:

**Legacy:**
```bash
python script.py
python3 -m module
```

**With uv:**
```bash
uv run script.py
uv run python -m module
```

### 2. Always Use uv for Dependency Management

Replace `pip` commands with `uv` equivalents:

**In projects (with pyproject.toml):**
```bash
# Legacy: pip install requests
uv add requests

# Legacy: pip install -r requirements.txt
uv sync
```

**Standalone installations:**
```bash
# Legacy: pip install package
uv pip install package
```

### 3. Use uvx for Tool Execution

Replace tool invocations with `uvx` for ephemeral execution:

**Legacy:**
```bash
black .
ruff check .
pytest
mypy src/
```

**With uv:**
```bash
uvx black .
uvx ruff check .
uvx pytest
uvx mypy src/
```

### 4. Prefer PEP 723 Inline Dependencies for Scripts

When creating Python scripts that require dependencies, use PEP 723 inline metadata to make them self-contained and portable:

```python
# /// script
# dependencies = [
#   "requests>=2.31.0",
#   "rich>=13.0.0"
# ]
# ///

import requests
from rich.pretty import pprint

# Script code here...
```

Running `uv run script.py` automatically creates an isolated environment with the declared dependencies.

**When to use PEP 723:**
- Any script that imports non-stdlib packages
- Scripts shared between team members
- Scripts that need reproducibility
- One-off utilities with specific dependency versions

**See `[{skill_dir}/references/pep723-examples.md](./references/pep723-examples.md)` for practical examples.**

### 5. Use uv for Python Version Management

Replace `pyenv` or manual Python installations:

```bash
# Install Python 3.12
uv python install 3.12

# List installed versions
uv python list

# Pin project to specific version
uv python pin 3.12
```

### 6. Initialize Projects with uv

When creating new Python projects:

```bash
# Legacy: mkdir project && cd project && python -m venv .venv
uv init my-project
cd my-project
```

This creates:
- `pyproject.toml` with project metadata
- `.python-version` pinning Python version
- Basic project structure

### 7. Bash Scripts and Terminal Commands

When writing bash scripts, automation scripts, or any shell commands that execute Python, always use `uv run` — because scripts that call `python` directly depend on whatever the host has installed:

**❌ WRONG - Legacy bash script:**
```bash
#!/bin/bash
python3 script.py
python3 -c "print('hello')"
cat script.py | python3
./script.py  # with #!/usr/bin/env python3 shebang
pip install requests
```

**✅ CORRECT - With uv:**
```bash
#!/bin/bash
uv run script.py
uv run python -c "print('hello')"
uv run script.py
uv run script.py  # No shebang needed, or use #!/usr/bin/env -S uv run
uv pip install requests  # or uv add requests in projects
```

**Examples of contexts where this applies:**
- CI/CD workflows (GitHub Actions, GitLab CI)
- Makefiles
- Setup/deployment scripts
- Automation scripts
- Test runner scripts
- Build scripts
- Git hooks
- Cron jobs

**When writing these scripts, always think:**
> "Am I about to type `python` or `pip`? Replace with `uv run` or `uv add`/`uv pip install`"

## Command Reference

For a comprehensive mapping of legacy commands to uv equivalents, consult `[{skill_dir}/references/command-mappings.md](./references/command-mappings.md)`.

Quick reference:
- `python script.py` → `uv run script.py`
- `pip install package` → `uv add package` (projects) or `uv pip install package`
- `pip freeze > requirements.txt` → `uv lock` (generates `uv.lock`)
- `python -m venv .venv` → `uv venv`
- `pipx install tool` → `uv tool install tool`
- `pipx run tool` → `uvx tool`

## Workflow Examples

### Creating a One-Off Script

```bash
# Create script with inline dependencies
cat > analyze.py << 'EOF'
# /// script
# dependencies = ["pandas", "matplotlib"]
# ///

import pandas as pd
import matplotlib.pyplot as plt

# Analysis code...
EOF

# Run it (uv handles dependencies automatically)
uv run analyze.py
```

### Starting a New Project

```bash
# Initialize project
uv init data-pipeline

# Add dependencies
cd data-pipeline
uv add pandas numpy
uv add --dev pytest black

# Run the project
uv run python -m data_pipeline

# Run tests
uvx pytest
```

### Installing and Using Tools

```bash
# One-time tool execution (no installation)
uvx ruff check .

# Permanent tool installation
uv tool install black
black .  # Now available globally
```

### Test Execution (Pytest and Pre-commit)

For comprehensive test execution guidance, see `/test-runner skill`

**Quick reference for pytest with uv:**

```bash
# Run tests in project environment
uv run pytest

# Re-run only failures (efficient!)
uv run pytest --lf -vv

# Run specific test
uv run pytest path/to/test.py::test_function -vv

# Run with ephemeral execution (no project)
uvx pytest
```

**Quick reference for pre-commit with uv:**

```bash
# Run all hooks
uv run pre-commit run --all-files

# Run specific hook
uv run pre-commit run ruff-format

# Run on specific files
uv run pre-commit run --files file1.py file2.py
```

**Key principles**:
- Run test commands **sequentially**, not in parallel
- After failures, re-run **ONLY** the specific tests that failed
- Use `pytest --lf` for efficient failure re-runs
- Use `pytest -k "pattern"` for targeted test selection

See `/test-runner skill` for detailed patterns and workflows.

## Error Handling

If `uv` commands fail:

1. **Verify uv is installed**: `uv --version`
2. **Check for updates**: `uv self update`
3. **Consult uv docs**: https://docs.astral.sh/uv/

If a specific operation is not supported by uv, fall back to legacy commands with a clear explanation to the user.

## Notes

- This skill applies **automatically** when working with Python, assuming `uv` is installed
- Existing projects using `requirements.txt` can be migrated: `uv add --requirements requirements.txt`
- `uv` respects existing virtual environments but creates isolated ones for scripts
- Tool execution via `uvx` caches tools for fast subsequent runs
- PEP 723 inline dependencies are cached per script hash for instant reruns

## Integration with LSP

The **pyright** language server for Python runs via `uvx`, using the same infrastructure as other Python tools. This powers Claude Code's LSP features for Python files.

**How it works:**
- Command: `uvx --from pyright pyright-langserver --stdio`
- No global installation needed
- Cache location: `~/.cache/uv/`
- Always gets latest version on first run

**Clear pyright cache if issues occur:**
```bash
uv cache clean pyright
```

**LSP Operations for Python:**
- `goToDefinition` - Jump to function/class definitions
- `findReferences` - Find all usages of a symbol
- `hover` - Get type info and docstrings
- `documentSymbol` - List all functions/classes in file
- `workspaceSymbol` - Search for symbols by name

**See the `lsp-navigation` skill** (`/lsp-navigation skill`) for comprehensive LSP usage guidance.

## Additional Resources

- **Command Mappings**: `[{skill_dir}/references/command-mappings.md](./references/command-mappings.md)` - Comprehensive legacy → uv command table
- **PEP 723 Examples**: `[{skill_dir}/references/pep723-examples.md](./references/pep723-examples.md)` - Practical inline dependency examples
- **LSP Navigation**: `/lsp-navigation skill` - LSP tool usage guide
- **Official Docs**: https://docs.astral.sh/uv/
