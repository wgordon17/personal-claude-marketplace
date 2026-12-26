# pyright-uvx

Python language server (requires pyright on PATH).

## Purpose

Provides Python Language Server Protocol (LSP) intelligence (`.py`, `.pyi`) for Claude Code using Pyright installed as a `uv` tool.

## Prerequisites & Command

- **Prerequisite:** `pyright-langserver` on `PATH` (`uv tool install pyright`; update with `uv tool upgrade pyright`)
- **LSP Command (`.lsp.json`):** `pyright-langserver --stdio`

## Installation

```bash
claude plugin install pyright-uvx@personal-claude-marketplace
```

## Verification

```bash
pyright --version
```

