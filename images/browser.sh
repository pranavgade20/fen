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
x11vnc -display :99 -forever -shared -localhost -rfbport 5900 -nopw >/tmp/vnc.log 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
exec playwright-mcp --port 8931 --host 0.0.0.0 --allowed-hosts '*' --executable-path /usr/bin/chromium --no-sandbox --isolated --output-dir /artifacts --proxy-server http://gateway:8080 --viewport-size 1080x720
