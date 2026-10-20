#!/bin/sh
# Dedicated Debian 13 machine or VM. Source must be installed at /opt/fen.
set -eu
test "$(id -u)" = 0 || { echo 'Run with sudo' >&2; exit 1; }
cd "$(dirname "$0")/.."
test "$(pwd -P)" = /opt/fen || { echo 'Install this repository at /opt/fen first' >&2; exit 1; }
test "$#" -ge 1 || { echo 'Usage: bootstrap.sh USER [fen init flags]' >&2; exit 1; }
FEN_OPERATOR=$1
shift
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose nftables openssl ca-certificates python3 sudo git
# A fresh Hetzner Debian machine commonly starts with root only.
if ! id "$FEN_OPERATOR" >/dev/null 2>&1; then
    useradd --create-home --uid 1000 --shell /bin/bash "$FEN_OPERATOR"
fi
test "$(id -u "$FEN_OPERATOR")" = 1000 || { echo 'Choose the account with UID 1000' >&2; exit 1; }
chown -R root:root /opt/fen
chmod -R go-w /opt/fen
python3 -I scripts/fen.py init --user "$FEN_OPERATOR" "$@"
systemctl enable --now docker
python3 -I scripts/fen.py build
python3 -I scripts/fen.py up
systemctl start fen.service
printf 'Ready. SSH as %s, enter a project directory, and run: fen run codex\n' "$FEN_OPERATOR"
