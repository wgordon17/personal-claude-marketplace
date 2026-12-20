#!/usr/bin/env bash
# patch-drawio-find-shapes.sh — Pins INDEX_URL in vendored drawio
# scripts/find-shapes.js from mutable @main to the synced upstream commit SHA
# and verifies the post-conditions.
#
# Usage: patch-drawio-find-shapes.sh <file-path> <40-char-sha>

set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "::error::Usage: patch-drawio-find-shapes.sh <file-path> <40-char-sha>" >&2
  exit 1
fi

FILE="$1"
UPSTREAM_SHA="$2"

if [[ ! -f "$FILE" ]]; then
  echo "::error::patch-drawio-find-shapes.sh requires a path to an existing file as its first argument" >&2
  exit 1
fi

if ! [[ "$UPSTREAM_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::patch-drawio-find-shapes.sh requires a 40-character lowercase hex commit SHA as its second argument" >&2
  exit 1
fi

# Pin mutable @main (or an already-pinned SHA on re-runs) to UPSTREAM_SHA
UPSTREAM_SHA="$UPSTREAM_SHA" perl -0777 -i -pe 's#(https://cdn\.jsdelivr\.net/gh/jgraph/drawio-mcp\@)(?:main|[0-9a-f]{40})(/shape-search/search-index\.json)#$1$ENV{UPSTREAM_SHA}$2#g' "$FILE"

# Post-condition 1: no mutable @main reference remains
if grep -q 'jgraph/drawio-mcp@main' "$FILE"; then
  echo "::error::$FILE still contains mutable jgraph/drawio-mcp@main URL after patching" >&2
  exit 1
fi

# Post-condition 2: SHA-pinned search-index.json URL is present
EXPECTED_URL="https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@${UPSTREAM_SHA}/shape-search/search-index.json"
if ! grep -qF "$EXPECTED_URL" "$FILE"; then
  echo "::error::$FILE missing expected SHA-pinned INDEX_URL (${EXPECTED_URL}) after patching" >&2
  exit 1
fi
