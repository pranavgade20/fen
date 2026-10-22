#!/usr/bin/env python3
"""Fen management client. Authority comes from the manager-only Unix socket."""
import argparse
import json
from pathlib import Path
import socket
import sys

MAX_INPUT = 1024 * 1024
SOCKET_PATH = "/run/fen-management/fen.sock"


class CapabilityChange(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        changes = list(getattr(namespace, self.dest, None) or [])
        changes.append(("add" if option_string in ("--add", "-a") else "drop", value))
        setattr(namespace, self.dest, changes)


def capability_options(parser):
    parser.add_argument("--add", "-a", dest="changes", action=CapabilityChange, metavar="CAP")
    parser.add_argument("--drop", "-d", dest="changes", action=CapabilityChange, metavar="CAP")


def request(value):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(45)
        try:
            connection.connect(SOCKET_PATH)
        except FileNotFoundError:
            raise ValueError("Management access is available only in agents started with fen manage") from None
        with connection.makefile("rwb") as stream:
            stream.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")
            stream.flush()
            data = stream.readline(8 * MAX_INPUT + 1)
            if len(data) > 8 * MAX_INPUT or not data.endswith(b"\n"):
                raise ValueError("Incomplete or oversized response from Fen")
            response = json.loads(data)
    if not response["ok"]:
        raise ValueError(response["error"])
    return response["result"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    p = commands.add_parser("ls", help="List all agents for the operator account")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("run", help="Start a detached worker in this workspace")
    p.add_argument("--workspace", default=str(Path.cwd()))
    p.add_argument("--detach", action="store_true", help="Workers always start detached")
    capability_options(p)
    p.add_argument("tool", choices=("codex", "claude"))
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = commands.add_parser("patch", help="Add or drop a running agent's capabilities")
    capability_options(p)
    p.add_argument("run_id")
    p = commands.add_parser("read", help="Capture terminal text")
    p.add_argument("run_id")
    p.add_argument("--lines", type=int, default=200)
    p = commands.add_parser("write", help="Send and submit literal text")
    p.add_argument("run_id")
    p.add_argument("text", nargs="?")
    p = commands.add_parser("kill", help="Stop an agent and its browser")
    p.add_argument("run_id")
    args = parser.parse_args(argv)
    value = {"action": args.action}
    if args.action in ("read", "write", "kill", "patch"):
        value["run_id"] = args.run_id
    if args.action == "read":
        value["lines"] = args.lines
    elif args.action == "write":
        text = args.text
        if text is None:
            if sys.stdin.isatty():
                raise ValueError("Provide text or pipe it over stdin")
            text = sys.stdin.read(MAX_INPUT + 1)
        if text is not None and len(text.encode()) > MAX_INPUT:
            raise ValueError("Text exceeds 1 MiB")
        value["text"] = text
    elif args.action == "run":
        value.update(tool=args.tool, workspace=args.workspace, command=args.command)
    if args.action in ("run", "patch") and args.changes:
        value["changes"] = args.changes
    result = request(value)
    if args.action == "ls":
        if args.json:
            print(json.dumps(result))
        elif not result:
            print("No active Fen agents.")
        else:
            print(f"{'ID':25} {'TOOL':7} {'ROLE':8} {'STATE':10} WORKSPACE")
            for record in result:
                role = "manager" if record.get("manager") else "worker"
                print(f"{record['run_id']:25} {record['tool']:7} {role:8} {record['state']:10} {record['workspace']}")
    elif args.action == "read":
        print(result, end="")
    elif args.action == "run":
        print(result["run_id"])
    elif args.action == "patch":
        print("Patched " + result["run_id"] + ": " + (", ".join(result["capabilities"]) or "no capabilities"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print("fen: " + str(error), file=sys.stderr)
        sys.exit(1)
