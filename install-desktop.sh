#!/bin/sh
# Add ArtixScan to your desktop's application menu (current user only).
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/applications/artixscan.desktop"
mkdir -p "$(dirname "$DEST")"
cat > "$DEST" <<EOD
[Desktop Entry]
Type=Application
Name=ArtixScan
Comment=Scan film with the Microtek ArtixScan 120tf
Exec="$HERE/artixscan.sh"
Icon=scanner
Categories=Graphics;Scanning;
Terminal=false
EOD
echo "Installed $DEST"
