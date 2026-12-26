# vtsls-npx

TypeScript/JavaScript language server (requires vtsls on PATH).

## Purpose

Provides TypeScript and JavaScript Language Server Protocol (LSP) intelligence (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`) for Claude Code using `@vtsls/language-server` installed as a global npm package.

## Prerequisites & Command

- **Prerequisite:** `vtsls` on `PATH` (`npm install -g @vtsls/language-server`; update with `npm update -g`)
- **LSP Command (`.lsp.json`):** `vtsls --stdio`

## Installation

```bash
claude plugin install vtsls-npx@personal-claude-marketplace
```

## Verification

```bash
vtsls --version
```

