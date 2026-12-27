#!/bin/sh
# Start an installed language server without letting the open project supply it.
#
# Usage: launch.sh SERVER [ARG...]
#
# A project's node_modules/.bin or .venv/bin can come first in PATH, and opening
# an untrusted repository would then run its binary. This drops such entries
# before looking up the server. The server inherits the same PATH, so its own
# lookups (node, python, go) skip them too.
#
# Each language server plugin that uses this script ships an identical copy,
# because plugins install separately.
set -uf

canonical() {
    (CDPATH='' cd -- "$1" 2>/dev/null && pwd -P)
}

# True when $1 is $2 or inside it.
inside() {
    [ -n "$2" ] || return 1
    case "$1/" in
        "${2%/}"/*) return 0 ;;
    esac
    return 1
}

home=$(canonical "${HOME:-/}")
cwd=$(pwd -P)
project=$(canonical "${CLAUDE_PROJECT_DIR:-$cwd}")

# A session opened in the home directory, or above it, must not rule out
# per-user install locations such as ~/.local/bin.
if inside "$home" "$cwd"; then cwd=''; fi
if inside "$home" "$project"; then project=''; fi

trusted() {
    case "$1" in
        /*) ;;
        *) return 1 ;;
    esac
    dir=$(canonical "$1") || return 1
    for candidate in "$1" "$dir"; do
        case "$candidate/" in
            */node_modules/.bin/* | */.venv/* | */venv/*) return 1 ;;
        esac
    done
    if inside "$dir" "$cwd" || inside "$dir" "$project"; then return 1; fi
    return 0
}

safe_path=''
old_ifs=$IFS
IFS=:
for entry in ${PATH:-}; do
    IFS=$old_ifs
    if trusted "$entry"; then
        safe_path="${safe_path:+$safe_path:}$entry"
    fi
done
IFS=$old_ifs

server=$1
shift
PATH=${safe_path:-/usr/bin:/bin}
export PATH

if ! binary=$(command -v "$server"); then
    printf '%s\n' "$server is not installed outside this project. See this plugin's README for the install command." >&2
    exit 127
fi
exec "$binary" "$@"
