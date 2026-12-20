#!/usr/bin/env bash
# patch-drawio-xml-reference.sh — Rewrites the upstream shared-reference fetch-URL
# instruction text in a drawio SKILL.md file (mermaid-reference.md, xml-essentials.md,
# and xml-reference.md) to reference the vendored sibling files instead of fetching
# them from raw.githubusercontent.com at runtime, replaces <skill-folder> placeholders
# with {skill_dir}, injects agentskills.io frontmatter (compatibility + allowed-tools)
# and the {skill_dir} note after the H1 heading if missing, and verifies all
# post-conditions.
#
# Usage: patch-drawio-xml-reference.sh <file-path>

set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "::error::Usage: patch-drawio-xml-reference.sh <file-path>" >&2
  exit 1
fi

FILE="$1"

if [[ ! -f "$FILE" ]]; then
  echo "::error::patch-drawio-xml-reference.sh requires a path to an existing file as its only argument" >&2
  exit 1
fi

# 1. Inject compatibility and allowed-tools into YAML frontmatter independently if absent
perl -0777 -i -pe 's|\A(---\n(?:(?!^compatibility:).)*?\n)(---\n)|$1compatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI\n$2|ms' "$FILE"
perl -0777 -i -pe 's|\A(---\n(?:(?!^allowed-tools:).)*?\n)(---\n)|$1allowed-tools: Read Write Bash\n$2|ms' "$FILE"

# 2. Inject {skill_dir} note immediately after # Draw.io Diagram Skill if absent
perl -0777 -i -pe 's|(# Draw\.io Diagram Skill\n\n)(?!> \*\*Note:\*\* `\{skill_dir\}`)|$1> **Note:** `{skill_dir}` refers to the absolute "Skill directory" path provided in your system instructions.\n\n|s' "$FILE"

# 3. Replace upstream <skill-folder> placeholders with {skill_dir}
perl -0777 -i -pe 's|<skill-folder>|\{skill_dir\}|g' "$FILE"

# 4. Rewrite upstream shared reference fetch URLs to vendored sibling markdown links
perl -0777 -i -pe 's#\bfetch\b((?:(?!\bfetch\b)[^\n])*:\n+)https://raw\.githubusercontent\.com/jgraph/drawio-mcp/main/shared/(mermaid-reference|xml-essentials|xml-reference)\.md#read$1Vendored sibling file: `[{skill_dir}/$2.md](./$2.md)`#gs' "$FILE"

# Post-condition 1: no upstream raw.githubusercontent.com URL remains
if grep -q 'raw\.githubusercontent\.com' "$FILE"; then
  echo "::error::$FILE still contains upstream raw.githubusercontent.com URL after patching — upstream may have changed the surrounding text or added a new remote reference" >&2
  exit 1
fi

# Post-condition 2: allowed-tools frontmatter present
if ! grep -q '^allowed-tools: Read Write Bash$' "$FILE"; then
  echo "::error::$FILE missing expected 'allowed-tools: Read Write Bash' frontmatter after patching" >&2
  exit 1
fi

# Post-condition 3: compatibility frontmatter present
if ! grep -q '^compatibility: Optional PNG/SVG/PDF export requires draw.io Desktop CLI$' "$FILE"; then
  echo "::error::$FILE missing expected 'compatibility:' frontmatter after patching" >&2
  exit 1
fi

# Post-condition 4: {skill_dir} note present and no <skill-folder> placeholder remains
# shellcheck disable=SC2016
if ! grep -q '> \*\*Note:\*\* `{skill_dir}`' "$FILE"; then
  echo "::error::$FILE missing expected '{skill_dir}' note after patching" >&2
  exit 1
fi

if grep -q '<skill-folder>' "$FILE"; then
  echo "::error::$FILE still contains '<skill-folder>' placeholder after patching" >&2
  exit 1
fi

# Post-condition 5: all three vendored sibling links present
for ref in mermaid-reference.md xml-essentials.md xml-reference.md; do
  if ! grep -qF "Vendored sibling file: \`[{skill_dir}/${ref}](./${ref})\`" "$FILE"; then
    echo "::error::$FILE missing expected vendored sibling link for ${ref} after patching" >&2
    exit 1
  fi
done
