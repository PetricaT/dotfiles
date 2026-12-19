#!/usr/bin/env bash
SANDBOX=false
SHORTCUT=""
SCHEME=""
NO_TERMINAL=false
DRYRUN=""
while :; do
    case "$1" in
        --dry-run) DRYRUN=1; export PROTON_DRYRUN=1; shift ;;
        --sandbox) SANDBOX=true; shift ;;
        --no-terminal) NO_TERMINAL=true; shift ;;
        --shortcut) SHORTCUT="$2"; shift 2 ;;
        --scheme) SCHEME="$2"; shift 2 ;;
        *) break ;;
    esac
done
TARGET="$1"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Started from a link (sgup://...) by the desktop: find the program that owns the scheme and hand it the link.
if [ -n "$SCHEME" ]; then
    errf="$(mktemp)"
    if ! code="$(python3 "$SCRIPT_DIR/proton_schemes.py" resolve "$SCHEME" "$1" 2>"$errf")"; then
        msg="$(cat "$errf")"; rm -f "$errf"
        echo "$msg" >&2
        command -v notify-send >/dev/null && notify-send "Run with Proton" "$msg"
        exit 1
    fi
    rm -f "$errf"
    eval "$code"
    export PROTON_QUIET_SHORT=1
fi

# Started from a menu shortcut: if the program is gone it was probably uninstalled, so drop the shortcut.
if [ -n "$SHORTCUT" ] && [ ! -e "$TARGET" ] && [ -z "$DRYRUN" ]; then
    python3 "$SCRIPT_DIR/proton_profile.py" shortcut-gone "$SHORTCUT"
    msg="$(basename "$TARGET") no longer exists. Its menu shortcut was removed."
    echo "$msg" >&2
    command -v notify-send >/dev/null && notify-send "Run with Proton" "$msg"
    exit 1
fi

# Set to true for a single shared prefix, false for per-game prefixes
SHARED_PREFIX=true

# PROTON="$HOME/.steam/steam/steamapps/common/Proton Hotfix/proton"
PROTON="$HOME/.steam/steam/steamapps/common/Proton - Experimental/proton"
PREFIXES_BASE="$HOME/.local/share/proton-prefixes"

# Wine DLL overrides. One entry per dll (or comma-separated dlls sharing the
# same flags): "name=flags", flags being n=native, b=builtin, comma-separated
# for fallback order, or empty to disable the dll entirely.
DLL_OVERRIDES=(
    "winhttp=n,b"
)
# Overrides from proton-launch-config.py (SHARED_PREFIX, PROTON, PREFIX, DLL_OVERRIDES)
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/proton-launch/config.sh"
[ -f "$CONFIG" ] && source "$CONFIG"

WINEDLLOVERRIDES="$(IFS=';'; echo "${DLL_OVERRIDES[*]}")"

# Terminal for the monitor: TERMINAL_CMD from the config, else xdg-terminal-exec, $TERMINAL, or any known one.
TERM_ARGV=()
if [ -n "$DRYRUN" ]; then
    :   # only describing the launch, no terminal needed
elif [ "$NO_TERMINAL" = true ]; then
    :   # headless: no terminal needed, the monitor runs without a window
elif TERM_LINE="$(PROTON_TERMINAL="$TERMINAL_CMD" python3 "$SCRIPT_DIR/proton_profile.py" terminal)" && [ -n "$TERM_LINE" ]; then
    eval "TERM_ARGV=($TERM_LINE)"
else
    msg="Run with Proton: no terminal found${TERMINAL_CMD:+ for '$TERMINAL_CMD'}. Pick one in the settings (General tab)."
    echo "$msg" >&2
    command -v notify-send >/dev/null && notify-send "Run with Proton" "$msg"
    exit 1
fi

if [ "$SHARED_PREFIX" = true ]; then
    WINEPREFIX="${PREFIX:-$PREFIXES_BASE/shared}"
else
    WINEPREFIX="$PREFIXES_BASE/$(printf '%s' "$TARGET" | md5sum | cut -c1-8)"
fi

# A caller (the installer flow, the program library) can pin the prefix, but only inside our own prefix folder.
FORCED=false
if [ -n "$PROTON_PREFIX_FORCE" ]; then
    forced="$(realpath -m -- "$PROTON_PREFIX_FORCE")"
    case "$forced" in
        "$PREFIXES_BASE"/*) WINEPREFIX="$forced"; FORCED=true ;;
    esac
fi
unset PROTON_PREFIX_FORCE

if [ "$SANDBOX" = true ]; then
    # Sandboxed runs get their own prefix per exe, never the shared/Steam ones, so a rogue exe
    # can't tamper with anything another program uses.
    if [ -z "$DRYRUN" ] && ! "$SCRIPT_DIR/proton_sandbox.py" check --quick >/dev/null 2>&1; then
        if [ "$NO_TERMINAL" = true ]; then
            echo "Sandbox unavailable - refusing to run unsandboxed." >&2
            command -v notify-send >/dev/null && notify-send "Run with Proton" "Sandbox unavailable - refusing to run unsandboxed. See the System check in the settings window."
            exit 1
        fi
        "${TERM_ARGV[@]}" sh -c '"$1" check --quick; echo; echo "Sandbox unavailable - refusing to run unsandboxed."; printf "Press Enter to close..."; read _' _ "$SCRIPT_DIR/proton_sandbox.py"
        exit 1
    fi
    if [ "$FORCED" != true ]; then
        WINEPREFIX="$PREFIXES_BASE/sandbox-$(printf '%s' "$(realpath -m -- "$TARGET")" | md5sum | cut -c1-8)"
    fi
fi

[ -z "$DRYRUN" ] && mkdir -p "$WINEPREFIX"

# Per-program profile (renderer, wrappers, drives, ...). It may override PROTON / WINEPREFIX and sets
# PROTON_LAUNCH, PROTON_EXTRA_RO, PROTON_PROFILE_* for the monitor and the sandbox. A cancelled DOS
# prompt comes back as "exit 1". If the helper itself fails we carry on with plain defaults.
if [ "$SANDBOX" = true ]; then PROFILE_ARGS=(--sandbox); else PROFILE_ARGS=(); fi
PROFILE_CODE="$(PROTON="$PROTON" WINEPREFIX="$WINEPREFIX" WINEDLLOVERRIDES="$WINEDLLOVERRIDES" \
    python3 "$SCRIPT_DIR/proton_profile.py" env "$TARGET" "${PROFILE_ARGS[@]}")"
eval "$PROFILE_CODE"
[ -z "$DRYRUN" ] && mkdir -p "$WINEPREFIX"

if [ "$SANDBOX" = true ]; then
    export PROTON_REAL="$PROTON"
    export PROTON_SANDBOX=1
    PROTON="$SCRIPT_DIR/proton_sandbox.py"
fi

export STEAM_COMPAT_DATA_PATH="$WINEPREFIX"
export STEAM_COMPAT_CLIENT_INSTALL_PATH="${STEAM_COMPAT_CLIENT_INSTALL_PATH:-$HOME/.steam/steam}"
export WINEPREFIX
export WINEDLLOVERRIDES

if [ -n "$DRYRUN" ]; then
    # Describe everything this launch would do, then stop. Nothing is started or changed.
    PROTON_TERMINAL="$TERMINAL_CMD" NO_TERMINAL="$NO_TERMINAL" python3 "$SCRIPT_DIR/proton_assist.py" plan "$TARGET" "$PROTON"
    exit 0
fi

# A leftover Wine session from a different Wine version in this prefix makes the new one fail ("version mismatch").
[ "$SANDBOX" = true ] || python3 "$SCRIPT_DIR/proton_smart.py" clean-stale "$WINEPREFIX" "$PROTON" >&2

PREFIX_SIZE=$(du -sb "$WINEPREFIX" 2>/dev/null | cut -f1 | awk '
    { b=$1
      if (b < 1024) printf "%d B"      , b
      else if (b < 1048576) printf "%.1f KB", b/1024
      else if (b < 1073741824) printf "%.1f MB", b/1024/1024
      else printf "%.2f GB", b/1024/1024/1024
    }')

MONITOR_ARGS=("$PROTON" "$TARGET" "$WINEPREFIX" "$PREFIX_SIZE" "$WINEDLLOVERRIDES")
if [ "$NO_TERMINAL" = true ]; then
    python3 "$SCRIPT_DIR/proton_monitor.py" --headless "${MONITOR_ARGS[@]}"
else
    "${TERM_ARGV[@]}" python3 "$SCRIPT_DIR/proton_monitor.py" "${MONITOR_ARGS[@]}"
fi
