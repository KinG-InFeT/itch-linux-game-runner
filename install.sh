#!/bin/sh
# Add an application-menu entry that starts the runner from this checkout.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APPS="$DATA/applications"
ICONS="$DATA/icons/hicolor/scalable/apps"
mkdir -p "$APPS" "$ICONS"
cp "$HERE/data/icons/hicolor/scalable/apps/io.github.itch_linux_game_runner.svg" "$ICONS/"
gtk-update-icon-cache -q "$DATA/icons/hicolor" 2>/dev/null || true
cat > "$APPS/itch-linux-game-runner.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=itch Linux Game Runner
Comment=Install itch.io games and run the Windows ones through Proton
Exec=$HERE/itch-runner
Icon=io.github.itch_linux_game_runner
Terminal=false
Categories=Game;
DESKTOP
update-desktop-database "$APPS" 2>/dev/null || true
echo "Installed $APPS/itch-linux-game-runner.desktop and the application icon"
