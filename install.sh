#!/bin/sh
# Add an application-menu entry that starts the runner from this checkout.
# The entry is named after the application ID: GNOME on Wayland matches windows to their entry by it.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
APP_ID=io.github.itch_linux_game_runner
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APPS="$DATA/applications"
ICONS="$DATA/icons/hicolor/scalable/apps"
mkdir -p "$APPS" "$ICONS"
cp "$HERE/data/icons/hicolor/scalable/apps/$APP_ID.svg" "$ICONS/"
gtk-update-icon-cache -q "$DATA/icons/hicolor" 2>/dev/null || true
# Older versions wrote the entry under another name, which Wayland could not match to the window.
rm -f "$APPS/itch-linux-game-runner.desktop"
cat > "$APPS/$APP_ID.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=itch Linux Game Runner
Comment=Install itch.io games and run the Windows ones through Proton
Exec=$HERE/itch-runner
Icon=$APP_ID
Terminal=false
Categories=Game;
DESKTOP
update-desktop-database "$APPS" 2>/dev/null || true
echo "Installed $APPS/$APP_ID.desktop and the application icon"
