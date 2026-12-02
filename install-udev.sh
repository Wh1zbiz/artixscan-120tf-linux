#!/bin/sh
# Installs the udev rule that lets non-root users open the scanner, and makes
# sure the SCSI-generic driver is loaded at boot.  Run with sudo.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
install -m 0644 "$HERE/udev/60-artixscan.rules" /etc/udev/rules.d/60-artixscan.rules
echo sg > /etc/modules-load.d/artixscan.conf
modprobe sg || true
modprobe firewire-sbp2 || true
udevadm control --reload
udevadm trigger --subsystem-match=scsi_generic --action=change
echo "Done. Scanner devices:"
ls -l /dev/sg* 2>/dev/null || true
