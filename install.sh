#!/bin/sh
# Install from this directory, or from an optional filesystem/Git source.
set -eu
FEN_SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if [ "$(uname -s)" != Darwin ] && ! command -v python3 >/dev/null 2>&1; then
    if [ "$(id -u)" != 0 ]; then
        exec sudo sh "$FEN_SOURCE_DIR/install.sh" "$@"
    fi
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y python3
fi
exec python3 -I "$FEN_SOURCE_DIR/scripts/install.py" "$@"
