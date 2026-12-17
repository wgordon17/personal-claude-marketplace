# Slack Message Format

Slack messages go out only as a DM to the operator himself, and only through `featctl act slack-dm`.

## Formatting rules

- Links: `<url|label>`
- Header line: `:emoji: Title` (no bold `*...*` markers on headers)
- Items: plain lines, or lines starting with `- ` for a list
- Punctuation: no em dashes (`—`); use colons, commas, or hyphens
- References: a Jira key, PR number, or T3 thread is always formatted as a link

## Sources

- Digest and aged-need DMs come from `featctl render slack --kind digest` or `featctl render slack --kind needs` and are sent unedited.
- A hand-written suggested reply written to `outbox/` for the operator to send himself follows the same formatting rules above and is at most 8 lines.
