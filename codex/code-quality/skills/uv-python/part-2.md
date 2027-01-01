### Test Execution (Pytest and Pre-commit)

For comprehensive test execution guidance, see `$test-runner skill`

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

See `$test-runner skill` for detailed patterns and workflows.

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

## Additional Resources

- **Command Mappings**: `[references/command-mappings.md](references/command-mappings.md)` - Comprehensive legacy → uv command table
- **PEP 723 Examples**: `[references/pep723-examples.md](references/pep723-examples.md)` - Practical inline dependency examples
- **LSP Navigation**: `lsp-navigation (not available in Codex) skill` - LSP tool usage guide
- **Official Docs**: https://docs.astral.sh/uv/
