"""Run inside fen's --fen-shell. Lists tools; never invokes account write tools."""
import json
from pathlib import Path
import urllib.request

config = json.loads(Path("/run/fen/client.json").read_text())
for name in config["mcps"]:
    headers = {"X-Agent-Key": config["token"], "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}

    def call(method, params, number):
        request = urllib.request.Request(
            "http://gateway:8081/mcp/" + name,
            json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}).encode(),
            headers)
        with urllib.request.urlopen(request, timeout=40) as response:
            if response.headers.get("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            data = response.read().decode()
            if data.startswith(("data:", "event:")):
                data = next(line[6:] for line in data.splitlines() if line.startswith("data: "))
            body = json.loads(data)
            assert "error" not in body, name + ": MCP error"
            return body["result"]

    call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                        "clientInfo": {"name": "fen-validation", "version": "1"}}, 1)
    result = call("tools/list", {}, 2)
    assert result.get("tools"), name + ": empty tool list"
    print(json.dumps({"mcp": name, "tools": len(result["tools"]), "status": "ok"}), flush=True)
