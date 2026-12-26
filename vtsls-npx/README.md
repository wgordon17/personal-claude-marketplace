# vtsls-npx

TypeScript/JavaScript language server (requires vtsls on PATH).

## Purpose

Provides TypeScript and JavaScript Language Server Protocol (LSP) intelligence (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`) for Claude Code using `@vtsls/language-server` installed as a global npm package.

## Prerequisites & Command

- **Prerequisite:** `vtsls` on `PATH` (`npm install -g @vtsls/language-server`; update with `npm update -g`), and [Node.js](https://nodejs.org/) (`node`)
- **LSP Command (`.lsp.json`):** `vtsls --stdio`, started through `launch.sh`

`launch.sh` skips `PATH` entries that belong to the open project (its own folders, `node_modules/.bin`, `.venv`, and empty or relative entries), so a repository can't supply the server that runs. It needs `/bin/sh` (macOS or Linux).

## Installation

```bash
claude plugin install vtsls-npx@personal-claude-marketplace
```

## Verification

```bash
command -v node && vtsls --version
```

