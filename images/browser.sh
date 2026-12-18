#!/bin/sh
set -eu
mkdir -p "$HOME/.pki/nssdb"
if [ ! -f "$HOME/.pki/nssdb/cert9.db" ]; then
    certutil -N -d "sql:$HOME/.pki/nssdb" --empty-password
fi
certutil -A -d "sql:$HOME/.pki/nssdb" -n agent-gateway -t 'C,,' -i /trust/ca.pem
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
export DISPLAY=:99
sleep 1
fluxbox >/tmp/fluxbox.log 2>&1 &
# Files stay in the browser; the wrapper returns them inside tool results.
mkdir -p /tmp/fen-output
cd /tmp/fen-output
node /usr/local/lib/fen/playwright-files.mjs 8931 8930 /tmp/fen-output &
if [ "${FEN_SHARED_BROWSER:-}" = 1 ]; then
    # Agents on a shared browser see the same tabs, cookies and logins. An
    # isolated browser would give each its own context, so keep the profile
    # in this container's memory-backed home instead.
    set -- --shared-browser-context --user-data-dir /home/node/profile
else
    set -- --isolated
fi
# Logins the agent types by name (browser_type / browser_fill_form text
# "CODERBYTE_PASSWORD"); Playwright replaces the values in every tool result.
if [ -r /browser-secrets/browser.env ]; then
    set -- "$@" --secrets /browser-secrets/browser.env
fi
exec playwright-mcp --port 8930 --host 127.0.0.1 --allowed-hosts '*' --executable-path /usr/bin/chromium --no-sandbox --output-dir /tmp/fen-output --proxy-server http://gateway:8080 --viewport-size 1080x720 "$@"
