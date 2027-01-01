### Pre-Commit: Manual Hook Staging

```bash
# Run fast hooks first
uv run pre-commit run trailing-whitespace end-of-file-fixer check-yaml

# Then run slower hooks after fast ones pass
uv run pre-commit run ruff mypy
```

### Capturing Test Output for Analysis

```bash
# Save output for later analysis
uv run pytest --tb=short -v 2>&1 | tee test_results.txt

# Search for specific failures
grep "FAILED" test_results.txt

# Count failures
grep -c "FAILED" test_results.txt
```

## Integration with UV

All test commands use `uv run` for project environment execution:

```bash
# ✅ Correct: Using uv run
uv run pytest
uv run pre-commit run --all-files

# ❌ Wrong: Direct execution (bypasses project environment)
pytest  # Bypassing uv skips the managed environment — use uv run instead
pre-commit run  # Bypassing uv skips the managed environment — use uv run instead

# ✅ Alternative: Ephemeral execution for tools
uvx pytest  # if not in a project context
```

See `$uv-python skill` for comprehensive Python tooling guidance.

## Quick Reference

### Most Common Patterns

```bash
# Initial test run
uv run pytest --tb=short -v 2>&1

# Re-run only failures
uv run pytest --lf -vv

# Re-run specific test
uv run pytest path/to/test.py::test_function -vv

# Initial pre-commit run
uv run pre-commit run --all-files 2>&1

# Re-run specific hook
uv run pre-commit run hook-name

# Re-run on specific files
uv run pre-commit run --files file1.py file2.py
```

### Decision Tree

```
Need to run tests?
├── First run?
│   ├── Yes → uv run pytest --tb=short -v
│   └── No → Did tests fail before?
│       ├── Yes → uv run pytest --lf -vv (re-run failures)
│       └── No → uv run pytest --tb=no -q (quick verification)
│
Need to run pre-commit?
├── First run?
│   ├── Yes → uv run pre-commit run --all-files
│   └── No → Did hooks fail before?
│       ├── Yes (know which hook) → uv run pre-commit run <hook-name>
│       └── Yes (know which files) → uv run pre-commit run --files <files>
```

## When to Use Test-Runner Agent

For complex test workflows, consider launching the test-runner agent via `spawn_agent` tool:

```python
# Launch agent for test execution and failure reporting
spawn_agent(
  task_name="test_runner",
  model="Luna",
  message="First read ../../references/roles/test-runner.md completely and act in that role. Run pre-commit and pytest, report any failures with specific test paths",
  fork_turns="none"
)
```

The agent will:
- Execute commands sequentially
- Parse failures intelligently
- Report failures with specific test paths and error details
- Track progress with checklist.add/checklist.update
- Return verification commands for fixing agents

**Note:** The test-runner agent does NOT fix code. For fixes, spawn a bug-fixing agent with the failure report, then have the fixer spawn test-runner for verification.
