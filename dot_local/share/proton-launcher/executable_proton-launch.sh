#!/usr/bin/env bash
SANDBOX=false
if [ "$1" = "--sandbox" ]; then SANDBOX=true; shift; fi
TARGET="$1"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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

if [ "$SHARED_PREFIX" = true ]; then
    WINEPREFIX="${PREFIX:-$PREFIXES_BASE/shared}"
else
    WINEPREFIX="$PREFIXES_BASE/$(printf '%s' "$TARGET" | md5sum | cut -c1-8)"
fi

if [ "$SANDBOX" = true ]; then
    # Sandboxed runs get their own prefix per exe, never the shared/Steam ones, so a rogue exe
    # can't tamper with anything another program uses.
    if ! "$SCRIPT_DIR/proton_sandbox.py" check >/dev/null 2>&1; then
        konsole --hold -e sh -c '"$1" check; echo; echo "Sandbox unavailable - refusing to run unsandboxed."' _ "$SCRIPT_DIR/proton_sandbox.py"
        exit 1
    fi
    WINEPREFIX="$PREFIXES_BASE/sandbox-$(printf '%s' "$(realpath -m -- "$TARGET")" | md5sum | cut -c1-8)"
    export PROTON_REAL="$PROTON"
    export PROTON_SANDBOX=1
    PROTON="$SCRIPT_DIR/proton_sandbox.py"
fi

mkdir -p "$WINEPREFIX"

export STEAM_COMPAT_DATA_PATH="$WINEPREFIX"
export STEAM_COMPAT_CLIENT_INSTALL_PATH="${STEAM_COMPAT_CLIENT_INSTALL_PATH:-$HOME/.steam/steam}"
export WINEPREFIX
export WINEDLLOVERRIDES

PREFIX_SIZE=$(du -sb "$WINEPREFIX" 2>/dev/null | cut -f1 | awk '
    { b=$1
      if (b < 1024) printf "%d B"      , b
      else if (b < 1048576) printf "%.1f KB", b/1024
      else if (b < 1073741824) printf "%.1f MB", b/1024/1024
      else printf "%.2f GB", b/1024/1024/1024
    }')

konsole -e python3 "$SCRIPT_DIR/proton_monitor.py" "$PROTON" "$TARGET" "$WINEPREFIX" "$PREFIX_SIZE" "$WINEDLLOVERRIDES"
