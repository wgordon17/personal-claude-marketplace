# vscode-html-css-npx

HTML/CSS language servers (requires vscode-langservers-extracted on PATH).

## Purpose

Provides HTML and CSS/SCSS/LESS Language Server Protocol (LSP) intelligence (`.html`, `.htm`, `.css`, `.scss`, `.less`) for Claude Code using `vscode-langservers-extracted` installed as a global npm package.

## Prerequisites & Command

- **Prerequisite:** `vscode-html-language-server` and `vscode-css-language-server` on `PATH` (`npm install -g vscode-langservers-extracted`; update with `npm update -g`), and [Node.js](https://nodejs.org/) (`node`)
- **LSP Commands (`.lsp.json`), started through `launch.sh`:**
  - HTML: `vscode-html-language-server --stdio`
  - CSS: `vscode-css-language-server --stdio`

`launch.sh` skips `PATH` entries that belong to the open project (its own folders, `node_modules/.bin`, `.venv`, and empty or relative entries), so a repository can't supply the server that runs. It needs `/bin/sh` (macOS or Linux).

## Installation

```bash
claude plugin install vscode-html-css-npx@personal-claude-marketplace
```

## Verification

```bash
command -v node && command -v vscode-html-language-server && command -v vscode-css-language-server
```

