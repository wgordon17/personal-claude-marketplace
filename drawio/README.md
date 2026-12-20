# drawio

Vendored [draw.io](https://github.com/jgraph/drawio-mcp) diagram generation
skill for Claude Code. Creates native `.drawio` files with optional export to
PNG, SVG, or PDF via the draw.io Desktop CLI.

## Prerequisites

- **draw.io Desktop** — required for ELK `--layout` and PNG/SVG/PDF CLI export (optional for `.drawio` and `url` output)
  - macOS: `brew install --cask drawio`
  - Linux: available via snap/apt/flatpak
  - Windows: installer from [draw.io releases](https://github.com/jgraph/drawio-desktop/releases)
- **Node.js 18+** (optional) — used for `url` output mode, `scripts/find-shapes.js` icon lookup, and `scripts/mermaid-to-drawio.js` headless-browser Mermaid conversion when draw.io Desktop is not installed

## Usage

Invoke the skill with `/drawio` followed by a diagram description:

- `/drawio flowchart for user login` → `user-login.drawio`
- `/drawio png architecture overview` → `architecture-overview.drawio.png`
- `/drawio svg ER diagram for users` → `users-er.drawio.svg`
- `/drawio url architecture overview` → opens in `app.diagrams.net`, keeps `architecture-overview.drawio`

## Supported Formats

| Format | Embed XML | Notes |
|--------|-----------|-------|
| `.drawio` | N/A | Native — always generated |
| `.drawio.png` | Yes | Viewable everywhere, editable in draw.io |
| `.drawio.svg` | Yes | Scalable, editable in draw.io |
| `.drawio.pdf` | Yes | Printable, editable in draw.io |
| `url` | N/A | Opens in `app.diagrams.net` and keeps local `.drawio` copy |

## Upstream Tracking

The vendored skill files are synced weekly from
[jgraph/drawio-mcp](https://github.com/jgraph/drawio-mcp) via the
`sync-drawio-skill` GitHub Actions workflow. Changes arrive as PRs.

Alongside `SKILL.md` and its helper scripts (`scripts/find-shapes.js`,
`scripts/mermaid-to-drawio.js`), the plugin vendors three upstream shared guides
([`shared/mermaid-reference.md`](https://github.com/jgraph/drawio-mcp/blob/main/shared/mermaid-reference.md),
[`shared/xml-essentials.md`](https://github.com/jgraph/drawio-mcp/blob/main/shared/xml-essentials.md),
and [`shared/xml-reference.md`](https://github.com/jgraph/drawio-mcp/blob/main/shared/xml-reference.md))
at the same SHA so the skill reads them locally without runtime fetches.

See [UPSTREAM.md](UPSTREAM.md) for the current vendored commit SHA.

## Runtime Trust Boundaries

- `scripts/find-shapes.js` pins its shape-index URL on `cdn.jsdelivr.net` to the vendored upstream commit SHA during sync; fallback icon searches query `icons.diagrams.net`.
- `scripts/mermaid-to-drawio.js` is vendored verbatim from upstream and only runs when draw.io Desktop is unavailable. It loads draw.io's official converter scripts from `viewer.diagrams.net` inside a local headless browser (Mermaid source stays local) and automatically falls back to `--no-sandbox` only when running as Linux root or when Chrome cannot initialize its sandbox.

## License

The vendored skill content is licensed under Apache 2.0 by JGraph Ltd.
See [LICENSE](LICENSE).
