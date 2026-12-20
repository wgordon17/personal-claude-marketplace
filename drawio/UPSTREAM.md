# Upstream Tracking

| Field | Value |
|-------|-------|
| **Source repo** | [jgraph/drawio-mcp](https://github.com/jgraph/drawio-mcp) |
| **Source paths** | `plugins/claude-code/skills/drawio/SKILL.md`, `plugins/claude-code/skills/drawio/scripts/find-shapes.js`, `plugins/claude-code/skills/drawio/scripts/mermaid-to-drawio.js`, `shared/mermaid-reference.md`, `shared/xml-essentials.md`, `shared/xml-reference.md` |
| **License** | Apache 2.0 |
| **Vendored SHA** | `43cbb800b53778f4b60de21ae4d9d94e8c57be2c` |
| **Last synced** | `2026-12-20` |

This file is updated automatically by the `sync-drawio-skill` GitHub Actions workflow.

## Runtime Trust Boundaries

- `scripts/find-shapes.js`: `INDEX_URL` is pinned at sync time to the vendored `jgraph/drawio-mcp` commit SHA on `cdn.jsdelivr.net` (see `.github/scripts/patch-drawio-find-shapes.sh`). Fallback icon lookups query `icons.diagrams.net`.
- `scripts/mermaid-to-drawio.js`: kept verbatim from upstream. When draw.io Desktop is absent, it runs a local headless Chrome/Edge/Chromium instance loading draw.io's official converter bundles from `viewer.diagrams.net` (Mermaid source stays local) and only falls back to `--no-sandbox` when running as root on Linux or when Chrome reports an unavailable sandbox.
