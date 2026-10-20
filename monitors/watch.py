#!/usr/bin/env python3
"""Example asynchronous URL monitor, dry-run unless --enforce is supplied.

Run as a trusted administrator. It needs only read access to events and write
access to control/, and can also be put in a network-disabled container.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit
import uuid


def block(control, run_id):
    with (control / ".policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = control / "policy.json"
        policy = json.loads(target.read_text())
        policy["blocked_runs"] = sorted(set(policy["blocked_runs"]) | {run_id})
        temporary = control / ("." + uuid.uuid4().hex)
        temporary.write_text(json.dumps(policy) + "\n")
        temporary.chmod(0o644)
        os.replace(temporary, target)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--events", type=Path, default=Path("/var/lib/fen/events"))
    p.add_argument("--control", type=Path, default=Path("/var/lib/fen/control"))
    p.add_argument("--deny-host", action="append", required=True)
    p.add_argument("--enforce", action="store_true")
    args = p.parse_args()
    offsets = {}
    seen = set()
    while True:
        for path in sorted(args.events.glob("????-??-??.jsonl")):
            with path.open() as source:
                source.seek(offsets.get(path.name, 0))
                while True:
                    start = source.tell()
                    line = source.readline()
                    if not line.endswith("\n"):
                        offsets[path.name] = start
                        break
                    event = json.loads(line)
                    offsets[path.name] = source.tell()
                    run_id = event.get("run_id")
                    if event.get("event") != "request" or not run_id or run_id in seen:
                        continue
                    host = (urlsplit(event["url"]).hostname or "").lower()
                    if any(host == h or host.endswith("." + h) for h in args.deny_host):
                        print(json.dumps({"run_id": run_id, "host": host, "enforce": args.enforce}), flush=True)
                        if args.enforce:
                            block(args.control, run_id)
                        seen.add(run_id)
        time.sleep(0.25)


if __name__ == "__main__":
    main()
