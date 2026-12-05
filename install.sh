#!/usr/bin/env bash
# Manhunt 1 FIX (Linux) - one-command installer.
#
#   curl -fsSL https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main/install.sh | bash
#
# Downloads the app to ~/.local/share/manhunt1-fix-linux, adds it to the
# application menu (and the desktop), then opens it. Nothing outside your
# home folder is touched and no root password is needed.
set -euo pipefail

RAW="https://raw.githubusercontent.com/nefariousjosiah/Manhunt-1-FIX-Linux/main"
DEST="$HOME/.local/share/manhunt1-fix-linux"
APP="$DEST/manhunt1_fix_linux.py"

echo "== Manhunt 1 FIX (Linux) installer =="

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 was not found. SteamOS includes it; on other distros install it with your package manager." >&2
    exit 1
fi

mkdir -p "$DEST"
echo "Downloading..."
tmp="$(mktemp)"
curl -fsSL "$RAW/manhunt1_fix_linux.py" -o "$tmp"
mv "$tmp" "$APP"

python3 "$APP" --install-shortcut

if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    echo "Opening Manhunt 1 FIX (Linux)..."
    nohup python3 "$APP" >/dev/null 2>&1 &
else
    echo "No desktop session found. Run it later with:  python3 \"$APP\""
fi
