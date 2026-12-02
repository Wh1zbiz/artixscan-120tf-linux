#!/bin/sh
# Install (or with --uninstall, remove) the suspend/resume hook that resets
# the FireWire card.  Run with sudo.
set -e
TARGET=/usr/lib/systemd/system-sleep/artixscan-firewire
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ "$1" = "--uninstall" ]; then
    rm -f "$TARGET" && echo "Removed $TARGET"
    exit 0
fi
install -m 0755 "$HERE/system/artixscan-firewire" "$TARGET"
echo "Installed $TARGET"
echo "After the next suspend/resume, check with:  journalctl -t artixscan-firewire"
