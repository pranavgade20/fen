#!/bin/sh
# Bootstrap the platform Python before loading the interactive installer.
set -eu
FEN_SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if [ "$(uname -s)" = Darwin ]; then
    python=python3
    if ! "$python" -I -c 'import tomllib' >/dev/null 2>&1; then
        if ! command -v brew >/dev/null; then
            echo 'Install Python 3.11 or newer, or install Homebrew, then rerun the installer.' >&2
            exit 1
        fi
        brew install python
        python="$(brew --prefix)/bin/python3"
    fi
else
    python=/usr/bin/python3
    if [ ! -x "$python" ]; then
        if [ "$(id -u)" != 0 ]; then
            exec sudo sh "$FEN_SOURCE_DIR/install.sh" "$@"
        fi
        if command -v apt-get >/dev/null; then
            apt-get update -qq
            DEBIAN_FRONTEND=noninteractive apt-get install -y python3
        elif command -v dnf >/dev/null; then
            dnf install -y python3
        elif command -v pacman >/dev/null; then
            pacman -S --needed --noconfirm python
        else
            echo 'Install Python 3.9 or newer as /usr/bin/python3, then rerun the installer.' >&2
            exit 1
        fi
    fi
fi
exec "$python" -I "$FEN_SOURCE_DIR/scripts/install.py" "$@"
