#!/bin/sh
set -eu
exec python3 "$(dirname "$0")/scripts/install_bridge_unix.py" "$@"
