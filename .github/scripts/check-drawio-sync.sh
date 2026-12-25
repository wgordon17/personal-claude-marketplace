#!/usr/bin/env bash
# check-drawio-sync.sh — Safety and diff helpers for sync-drawio-skill.yml:
#   check-unicode <file>                Reject Unicode bidi-control, zero-width, and tag chars;
#                                       fail closed on input that is not NUL-free UTF-8
#   check-size <local-file> <new-file>  Reject >2x byte growth relative to existing vendored file
#   diff-find-shapes <upstream> <local> Exit 0 if identical ignoring pinned 40-hex SHA, 1 if changed

set -euo pipefail

CMD="${1:-}"
shift || true

case "$CMD" in
  check-unicode)
    if [[ $# -ne 1 || ! -f "$1" ]]; then
      echo "::error::Usage: check-drawio-sync.sh check-unicode <existing-file>" >&2
      exit 2
    fi
    FILE="$1"
    set +e
    perl -e '
      use strict;
      use warnings;
      use Encode qw(decode FB_CROAK);
      open my $fh, "<:raw", $ARGV[0] or do {
        warn "open $ARGV[0]: $!\n";
        exit 2;
      };
      local $/;
      $! = 0;
      my $raw = <$fh>;
      close $fh;
      if (!defined $raw) {
        if ($!) {
          warn "read $ARGV[0]: $!\n";
          exit 2;
        }
        $raw = "";
      }
      # UTF-16 without a byte-order mark can be valid UTF-8, but its ASCII text contains NULs.
      if ($raw =~ /\x00/) {
        warn "NUL byte in $ARGV[0]\n";
        exit 2;
      }
      my $text = eval { decode("UTF-8", $raw, FB_CROAK) };
      if ($@) {
        warn "invalid UTF-8 in $ARGV[0]: $@";
        exit 2;
      }
      if ($text =~ /[\x{061C}\x{200B}-\x{200F}\x{202A}-\x{202E}\x{2060}\x{2066}-\x{2069}\x{FE00}-\x{FE0F}\x{FEFF}\x{E0000}-\x{E007F}\x{E0100}-\x{E01EF}]/) {
        exit 1;
      }
      exit 0;
    ' -- "$FILE"
    status=$?
    set -e
    if [[ "$status" -eq 1 ]]; then
      echo "::error::${FILE} contains Unicode bidi-control, zero-width, variation-selector, or tag characters -- refusing to sync" >&2
      exit 1
    elif [[ "$status" -ne 0 ]]; then
      echo "::error::Unicode safety check failed to read ${FILE} (exit ${status}) -- refusing to sync" >&2
      exit 2
    fi
    ;;

  check-size)
    if [[ $# -ne 2 || ! -f "$2" ]]; then
      echo "::error::Usage: check-drawio-sync.sh check-size <local-file> <new-file>" >&2
      exit 2
    fi
    LOCAL_FILE="$1"
    NEW_FILE="$2"
    if [[ ! -f "$LOCAL_FILE" ]]; then
      exit 0
    fi
    OLD_SIZE=$(wc -c < "$LOCAL_FILE")
    NEW_SIZE=$(wc -c < "$NEW_FILE")
    LIMIT=$((OLD_SIZE * 2))
    if (( OLD_SIZE > 0 && NEW_SIZE > LIMIT )); then
      echo "::error::${NEW_FILE} size (${NEW_SIZE} bytes) exceeds 2x current vendored size (${OLD_SIZE} bytes, limit ${LIMIT}) -- refusing to sync" >&2
      exit 1
    fi
    ;;

  diff-find-shapes)
    if [[ $# -ne 2 || ! -f "$1" ]]; then
      echo "::error::Usage: check-drawio-sync.sh diff-find-shapes <upstream-file> <local-file>" >&2
      exit 2
    fi
    UPSTREAM_FILE="$1"
    LOCAL_FILE="$2"
    if [[ ! -f "$LOCAL_FILE" ]]; then
      exit 1
    fi
    perl -e '
      use strict;
      use warnings;
      sub norm {
        open my $fh, "<:raw", $_[0] or do {
          warn "open $_[0]: $!\n";
          exit 2;
        };
        local $/;
        my $s = <$fh>;
        close $fh;
        $s =~ s#(https://cdn\.jsdelivr\.net/gh/jgraph/drawio-mcp\@)[0-9a-f]{40}(/shape-search/search-index\.json)#${1}PINNED_SHA${2}#g;
        return $s;
      }
      exit(norm($ARGV[0]) eq norm($ARGV[1]) ? 0 : 1);
    ' -- "$UPSTREAM_FILE" "$LOCAL_FILE"
    ;;

  *)
    echo "::error::Usage: check-drawio-sync.sh <check-unicode|check-size|diff-find-shapes> ..." >&2
    exit 2
    ;;
esac
