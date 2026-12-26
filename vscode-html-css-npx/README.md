# vscode-html-css-npx

HTML/CSS language servers (requires vscode-langservers-extracted on PATH).

## Purpose

Provides HTML and CSS/SCSS/LESS Language Server Protocol (LSP) intelligence (`.html`, `.htm`, `.css`, `.scss`, `.less`) for Claude Code using `vscode-langservers-extracted` installed as a global npm package.

## Prerequisites & Command

- **Prerequisite:** `vscode-html-language-server` and `vscode-css-language-server` on `PATH` (`npm install -g vscode-langservers-extracted`; update with `npm update -g`)
- **LSP Commands (`.lsp.json`):**
  - HTML: `vscode-html-language-server --stdio`
  - CSS: `vscode-css-language-server --stdio`

## Installation

```bash
claude plugin install vscode-html-css-npx@personal-claude-marketplace
```

## Verification

```bash
npm ls -g vscode-langservers-extracted
```

