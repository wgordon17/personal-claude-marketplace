# gopls-go

Go language server (requires gopls on PATH).

## Purpose

Provides Go Language Server Protocol (LSP) intelligence (`.go`) for Claude Code using `gopls` with `GOTELEMETRY=off`.

## Prerequisites & Command

- **Prerequisite:** [Go](https://go.dev/) and `gopls` (`go install golang.org/x/tools/gopls@latest`) on `PATH`
- **LSP Command (`.lsp.json`):** `gopls` (stdio transport), started through `launch.sh`

`launch.sh` skips `PATH` entries that belong to the open project (its own folders, `node_modules/.bin`, `.venv`, and empty or relative entries), so a repository can't supply the `gopls` that runs or the `go` that `gopls` calls. It needs `/bin/sh` (macOS or Linux).

Exception: when the session is opened in your home directory or above it, `launch.sh` keeps `PATH` entries under that folder, because per-user installs such as `~/go/bin` live there. Only `node_modules/.bin`, virtual environment, and empty or relative entries are skipped then.

## Installation

```bash
claude plugin install gopls-go@personal-claude-marketplace
```

## Verification

```bash
command -v go && gopls version
```

