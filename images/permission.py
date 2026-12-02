"""PermissionRequest hook for `fen run --auto`: asks the run's approver through the host.

Without an approver socket it prints nothing, so Claude Code shows its own prompt (or, in -p runs, denies).
"""
import json
from pathlib import Path
import socket
import sys

SOCKET_PATH = Path("/run/fen-approval/fen.sock")
FIELDS = ("tool_name", "tool_input", "mcp_server", "session_id", "cwd", "permission_mode")


def decide(event):
    request = {key: event[key] for key in FIELDS if key in event}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(3700)
        connection.connect(str(SOCKET_PATH))
        with connection.makefile("rwb") as stream:
            stream.write(json.dumps(request).encode() + b"\n")
            stream.flush()
            response = json.loads(stream.readline(4 * 1024 * 1024))
    if response.get("ok"):
        return response["result"]
    return {"behavior": "deny", "message": response.get("error", "Permission request failed")}


def main():
    if not SOCKET_PATH.exists():
        return
    event = json.load(sys.stdin)
    try:
        decision = decide(event)
    except (OSError, ValueError) as error:
        decision = {"behavior": "deny", "message": "Approver unreachable: " + type(error).__name__}
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}))


if __name__ == "__main__":
    main()
