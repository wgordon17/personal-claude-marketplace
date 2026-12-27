---
description: Check configured LSP servers and their status
allowed-tools: Bash, Read, LSP
---

# LSP Status — Check Language Server Configuration

Verify that Language Server Protocol (LSP) servers are configured and available.

## Your Task

### Step 1: Check LSP Feature is Enabled

Verify the `ENABLE_LSP_TOOL` environment variable:

```bash
jq '.env.ENABLE_LSP_TOOL' ~/.claude/settings.json
```

**Expected:** `"1"` (enabled)

### Step 2: Check Enabled LSP Plugins

List all LSP-related plugins that are enabled:

```bash
jq '.enabledPlugins | to_entries | map(select(.value == true)) | map(.key) | map(select(test("lsp|pyright|vtsls|gopls|html|rust"; "i")))' ~/.claude/settings.json
```

### Step 3: Verify Prerequisites

Check that required tools are installed:

```bash
echo "=== Python LSP (pyright) ==="
if command -v pyright-langserver &> /dev/null && command -v node &> /dev/null; then
    echo "✓ pyright-langserver available: $(command -v pyright-langserver)"
elif command -v pyright-langserver &> /dev/null; then
    echo "⚠ pyright-langserver installed, but node is missing: Pyright will try to download its own copy"
else
    echo "✗ pyright NOT installed - Python LSP unavailable"
    echo "  Install with: uv tool install pyright"
fi

echo ""
echo "=== TypeScript/JS LSP (vtsls) ==="
if ! command -v node &> /dev/null; then
    echo "✗ node NOT installed - TypeScript LSP unavailable"
elif command -v vtsls &> /dev/null; then
    echo "✓ vtsls available: $(command -v vtsls)"
else
    echo "✗ vtsls NOT installed - TypeScript LSP unavailable"
    echo "  Install with: npm install -g @vtsls/language-server"
fi

echo ""
echo "=== Go LSP (gopls) ==="
if ! command -v go &> /dev/null; then
    echo "✗ go NOT installed - Go LSP unavailable"
    echo "  Install from: https://go.dev/dl/"
elif command -v gopls &> /dev/null; then
    echo "✓ gopls available: $(command -v gopls) (go: $(command -v go))"
else
    echo "✗ gopls NOT installed - Go LSP unavailable"
    echo "  Install with: go install golang.org/x/tools/gopls@latest"
fi

echo ""
echo "=== HTML/CSS LSP (vscode-langservers-extracted) ==="
if ! command -v node &> /dev/null; then
    echo "✗ node NOT installed - HTML/CSS LSP unavailable"
elif command -v vscode-html-language-server &> /dev/null && command -v vscode-css-language-server &> /dev/null; then
    echo "✓ HTML and CSS language servers available"
else
    echo "✗ vscode-langservers-extracted NOT installed - HTML/CSS LSP unavailable"
    echo "  Install with: npm install -g vscode-langservers-extracted"
fi

echo ""
echo "=== Rust LSP (rust-analyzer via rustup) ==="
# rust-analyzer finds cargo in Cargo's home, then $CARGO if set, then PATH,
# but rustc through $RUSTC if set, then PATH, then Cargo's home.
cargo_bin="${CARGO_HOME:-$HOME/.cargo}/bin"
cargo=$(command -v "$cargo_bin/cargo" || command -v "${CARGO-cargo}")
rustc=$(command -v "${RUSTC-rustc}" || { [ -z "${RUSTC+set}" ] && command -v "$cargo_bin/rustc"; })
if [ -z "$cargo" ] || [ -z "$rustc" ]; then
    echo "✗ cargo or rustc NOT installed - Rust LSP unavailable"
    echo "  Install from: https://rustup.rs/"
elif command -v rust-analyzer &> /dev/null; then
    echo "✓ rust-analyzer available: $(command -v rust-analyzer) (cargo: $cargo, rustc: $rustc)"
else
    echo "✗ rust-analyzer NOT installed - Rust LSP unavailable"
    echo "  Install with: rustup component add rust-analyzer"
fi
```

A path inside the open project (for example `node_modules/.bin` or `.venv/bin`) does not count as installed: the plugins skip those locations, so report the server as missing and give the install command. The same applies to the `go` that `gopls` runs: if the `go` path shown is inside the project, run `type -a go`, and report Go as unavailable (✗) only when none of the listed paths is outside the project. Check the `cargo` and `rustc` that `rust-analyzer` runs the same way, but also look in `~/.cargo/bin`, which need not be in `PATH`. The plugin drops a `CARGO`, `RUSTC` or `CARGO_HOME` that points into the project, so if one does, unset it and run the Rust check again.

rustup puts a `rust-analyzer` proxy in `~/.cargo/bin` even when the component is not installed. If the path shown is that proxy, run `~/.cargo/bin/rustup which rust-analyzer`; if it fails, report Rust as unavailable (✗) and give the `rustup component add` command.

### Step 4: List LSP Plugin Configurations

Show the configuration for each LSP plugin:

```bash
echo "=== LSP Plugin Configurations ==="
for config in ~/.claude/plugins/cache/*/*/*/.lsp.json; do
    if [ -f "$config" ]; then
        plugin_name=$(echo "$config" | sed 's|.*/cache/[^/]*/\([^/]*\)/.*|\1|')
        echo ""
        echo "--- $plugin_name ---"
        cat "$config"
    fi
done
```

### Step 5: Test LSP Tool Availability

Attempt a simple LSP operation to verify the tool is accessible:

Use the LSP tool with `hover` operation on any Python file (if available):

```
LSP(operation="hover", filePath="[any .py file]", line=1, character=1)
```

### Step 6: Present Status Summary

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🔧 LSP STATUS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Feature Enabled: ✓/✗

Language Servers:
┌───────────────────┬─────────┬────────────────────────┐
│ Language          │ Status  │ Server                 │
├───────────────────┼─────────┼────────────────────────┤
│ Python            │ ✓/✗     │ pyright                │
│ TypeScript/JS     │ ✓/✗     │ vtsls                  │
│ Go                │ ✓/✗     │ gopls                  │
│ Rust              │ ✓/✗     │ rust-analyzer (rustup) │
│ HTML/CSS          │ ✓/✗     │ vscode-langservers     │
└───────────────────┴─────────┴────────────────────────┘

Available Operations:
• goToDefinition  - Find where symbol is defined
• findReferences  - Find all usages of symbol
• hover           - Get type info and documentation
• documentSymbol  - List symbols in file
• workspaceSymbol - Search symbols across workspace
• goToImplementation - Find implementations
• incomingCalls   - What calls this function
• outgoingCalls   - What this function calls

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[Instructions for fixing any issues found]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

## Troubleshooting

### LSP Tool Not Available

1. Verify `ENABLE_LSP_TOOL` is set to `"1"` in `~/.claude/settings.json`
2. Restart Claude Code after changing settings

### Language Server Not Starting

1. Check debug logs: `tail -f ~/.claude/debug/latest`
2. Test server manually (see Step 3 commands)
3. Update or reinstall if needed:
   - pyright: `uv tool upgrade pyright`
   - npm-installed servers: `npm update -g`

### Missing Plugins

If LSP plugins are not installed:

```bash
# LSP plugins should be installed from personal-claude-marketplace
# If you don't have access to this marketplace, check with the maintainer

# Install individual plugins
/plugin install pyright-uvx@personal-claude-marketplace
/plugin install vtsls-npx@personal-claude-marketplace
/plugin install gopls-go@personal-claude-marketplace
/plugin install rust-analyzer-rustup@personal-claude-marketplace
/plugin install vscode-html-css-npx@personal-claude-marketplace
```

## Documentation

- LSP navigation skill: `/lsp-navigation`
- CLAUDE.md LSP section: See "LSP Tooling — RECOMMENDED"
