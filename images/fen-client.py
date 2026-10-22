#!/usr/bin/env python3
"""Read and write Fen agent terminals through the manager-only Unix socket."""
import argparse
import json
import socket
import sys

MAX_INPUT = 1024 * 1024
SOCKET_PATH = "/run/fen-management/fen.sock"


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
    p = commands.add_parser("read", help="Capture terminal text")
    p.add_argument("run_id", nargs="?", help="Omit to list agents")
    p.add_argument("--lines", type=int, default=200)
    p = commands.add_parser("write", help="Send and submit literal text")
    p.add_argument("run_id")
    p.add_argument("text", nargs="?")
    args = parser.parse_args(argv)
    value = {"action": args.action}
    if args.run_id is not None:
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
    result = request(value)
    if args.action == "read":
        print(result if isinstance(result, str) else json.dumps(result, indent=2),
              end="" if isinstance(result, str) else "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print("fen: " + str(error), file=sys.stderr)
        sys.exit(1)
