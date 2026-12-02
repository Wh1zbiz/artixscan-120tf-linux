#!/bin/sh
# Launch the ArtixScan app (GUI by default; pass a subcommand for the CLI).
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE" && exec python3 -m artixscan "$@"
