#!/bin/sh
# Start an installed language server without letting the open project supply it.
#
# Usage: launch.sh SERVER [ARG...]
#
# A project's node_modules/.bin or .venv/bin can come first in PATH, and opening
# an untrusted repository would then run its binary. This drops such entries
# before looking up the server. The server inherits the same PATH, so its own
# lookups (node, python, go, cargo) skip them too. Variables that would point the
# Rust tools into the project are dropped for the same reason.
#
# Each language server plugin that uses this script ships an identical copy,
# because plugins install separately.
set -uf

canonical() {
    (CDPATH='' cd -P -- "$1" 2>/dev/null && pwd -P)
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
start=$(pwd -P)
cwd=$start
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

# True when the file or folder $1, and every link that leads to it, is trusted.
# It need not exist yet: cargo creates a missing CARGO_HOME and its parents, so
# this checks the nearest folder that exists.
trusted_target() {
    target=$1
    links=0
    while [ ! -d "$target" ]; do
        # ".." after a missing folder could lead into the project once it exists.
        case "$target" in
            */.. | */node_modules/.bin | */.venv | */venv) return 1 ;;
        esac
        parent=${target%/*}
        if [ -L "$target" ]; then
            trusted "${parent:-/}" || return 1
            links=$((links + 1))
            [ "$links" -le 40 ] || return 1
            link=$(PATH=$PATH:/usr/bin:/bin && readlink "$target") || return 1
            case "$link" in
                /*) target=$link ;;
                *) target=$parent/$link ;;
            esac
        else
            target=${parent:-/}
        fi
    done
    trusted "$target"
}

# rust-analyzer, cargo and the rustup proxies also find programs through these.
# Bare program and toolchain names are fine: they don't name a project path.
for name in CARGO RUSTC RUSTUP RUSTFMT RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER \
    CARGO_BUILD_RUSTC CARGO_BUILD_RUSTC_WRAPPER CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER \
    CARGO_HOME RUSTUP_HOME RUSTUP_TOOLCHAIN; do
    eval "value=\${$name:-}"
    case "$name=$value" in
        # rust-analyzer reads an empty CARGO_HOME as the current folder.
        CARGO_HOME= | RUSTUP_HOME=) unset "$name"; continue ;;
        *_HOME=* | *=*/*) ;;
        *) continue ;;
    esac
    # The tools also run in other folders, where a relative path means another file.
    case "$value" in
        /*) ;;
        *) value=${start%/}/$value; export "$name=$value" ;;
    esac
    trusted_target "$value" || unset "$name"
done

if ! binary=$(command -v "$server"); then
    printf '%s\n' "$server is not installed outside this project. See this plugin's README for the install command." >&2
    exit 127
fi
exec "$binary" "$@"
