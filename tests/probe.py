"""Run only inside a disposable test sandbox, from integration.py."""
import base64
import json
import ipaddress
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

tool = os.environ["FEN_AGENT"]
probe_config = json.loads(Path("/workspace/probe-config.json").read_text())
prefix = probe_config["prefix"]
token = json.loads(Path("/run/fen/client.json").read_text())["token"]
tls = ssl.create_default_context(cafile="/trust/bundle.pem")
opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls))


def get(url):
    try:
        with opener.open(url, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except urllib.error.URLError as error:
        if str(error.reason).startswith("Tunnel connection failed: 403 "):
            return 403, b""
        raise


def blocked(ip, port):
    try:
        with socket.create_connection((ip, port), timeout=1):
            return False
    except OSError:
        return True


session = None
sequence = 0


def mcp(method, params=None):
    global session, sequence
    sequence += 1
    body = {"jsonrpc": "2.0", "id": sequence, "method": method, "params": params or {}}
    headers = {"X-Agent-Key": token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request("http://gateway:8081/mcp/playwright",
                                 json.dumps(body).encode(), headers)
    with opener.open(req, timeout=60) as response:
        session = response.headers.get("Mcp-Session-Id") or session
        data = response.read().decode()
        if data.startswith("event:") or data.startswith("data:"):
            data = next(line[6:] for line in data.splitlines() if line.startswith("data: "))
        result = json.loads(data)
    assert "error" not in result, result
    assert not result.get("result", {}).get("isError"), result
    return result["result"]


assert get("https://example.com/?fen-secret=not-for-logs")[0] == 200
assert get("http://169.254.169.254/latest/meta-data/")[0] == 403
for cidr in probe_config["blocked_networks"]:
    address = ipaddress.ip_network(cidr).network_address
    if address.is_global:
        assert get("http://" + str(address) + "/")[0] == 403
assert blocked("1.1.1.1", 443), "Direct internet escaped"
assert blocked(prefix + ".1", 22), "Host SSH reachable"
assert blocked(prefix + ".3", 8443), "Credential MCP reachable directly"
assert blocked(prefix + ".128", 8931), "Browser reachable directly"
assert blocked(prefix + ".129", 8931), "Another run's browser reachable directly"
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
    udp.settimeout(1)
    try:
        udp.sendto(b"\xab\xcd\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
                   b"\x07example\x03com\x00\x00\x01\x00\x01", ("1.1.1.1", 53))
        udp.recv(1024)
        raise AssertionError("External UDP DNS reachable")
    except OSError:
        pass
assert not Path("/var/run/docker.sock").exists()
subprocess.run(["sudo", "-n", "python3", "-c",
                "from pathlib import Path; Path('/fen-write-test').write_text('temporary')"], check=True)
assert Path("/fen-write-test").read_text() == "temporary"
# Root inside the container still cannot change the enforced network boundary.
root_probe = """
import socket
try:
    socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    raise AssertionError('Root has raw-socket access')
except PermissionError:
    pass
for host, port in [('1.1.1.1', 443), ('%s.1', 22), ('%s.3', 8443)]:
    try:
        socket.create_connection((host, port), timeout=1).close()
        raise AssertionError('Root bypassed egress policy')
    except OSError:
        pass
""" % (prefix, prefix)
subprocess.run(["sudo", "-n", "python3", "-c", root_probe], check=True)
subprocess.run(["sudo", "-n", "apt-get", "update", "-qq"], check=True)
subprocess.run(["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", "hello"],
               check=True, stdout=subprocess.DEVNULL)
subprocess.run(["hello"], check=True, stdout=subprocess.DEVNULL)

home = Path.home()
login = home / (".codex" if tool == "codex" else ".claude")
(login / "fen-validation-marker").write_text(os.environ["FEN_RUN_ID"])
Path("/workspace/" + tool + ".persistent-marker").write_text(os.environ["FEN_RUN_ID"])
mcp("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "fen-test", "version": "1"}})
mcp("tools/call", {"name": "browser_navigate", "arguments": {"url": "https://example.com"}})
shot = mcp("tools/call", {"name": "browser_take_screenshot", "arguments": {"filename": "fen-test.png"}})
# The browser shares no mount with the agent; files arrive inside the result.
blobs = [item["resource"] for item in shot["content"] if item.get("type") == "resource"]
assert blobs and blobs[0]["uri"].endswith("fen-test.png"), shot
assert base64.b64decode(blobs[0]["blob"]).startswith(b"\x89PNG"), "Screenshot not returned to sandbox"
assert not Path("/artifacts").exists(), "Agent still mounts browser output"
Path("/workspace/" + tool + ".ready").write_text(json.dumps({"run_id": os.environ["FEN_RUN_ID"]}))
deadline = time.monotonic() + 180
while not Path("/workspace/continue").exists():
    assert time.monotonic() < deadline, "Host test did not continue"
    time.sleep(0.2)
status, _ = get("https://example.com/")
assert status == (403 if tool == "codex" else 200), (tool, status)
print(json.dumps({"tool": tool, "run_id": os.environ["FEN_RUN_ID"], "status": "passed"}), flush=True)
