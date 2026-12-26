# pyright-uvx

Python language server (requires pyright on PATH).

## Purpose

Provides Python Language Server Protocol (LSP) intelligence (`.py`, `.pyi`) for Claude Code using Pyright installed as a `uv` tool.

## Prerequisites & Command

- **Prerequisite:** `pyright-langserver` on `PATH` (`uv tool install pyright`; update with `uv tool upgrade pyright`), and [Node.js](https://nodejs.org/) (`node`). Without `node`, Pyright downloads its own copy on first launch. Pyright's Python package can also download the matching Pyright release on first launch
- **LSP Command (`.lsp.json`):** `pyright-langserver --stdio`, started through `launch.sh`

`launch.sh` skips `PATH` entries that belong to the open project (its own folders, `node_modules/.bin`, `.venv`, and empty or relative entries), so a repository can't supply the server that runs. It needs `/bin/sh` (macOS or Linux).

## Installation

```bash
claude plugin install pyright-uvx@personal-claude-marketplace
```

## Verification

```bash
command -v pyright-langserver && command -v node
```

