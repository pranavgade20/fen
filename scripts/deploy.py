#!/usr/bin/env python3
"""Copy this repository to /opt/fen over an existing SSH connection, then bootstrap."""
import argparse
from pathlib import Path
import shlex
import subprocess
import tarfile
import tempfile

root = Path(__file__).resolve().parents[1]
p = argparse.ArgumentParser(description=__doc__)
p.add_argument("host", help="SSH alias or user@hostname")
p.add_argument("--user", default="agent", help="UID 1000 account that runs the agents")
p.add_argument("--blocked-network", action="append", default=[], help="Additional host/hypervisor public IP/CIDR")
args = p.parse_args()
if args.host.startswith("-"):
    p.error("Invalid SSH target")
excluded = {".git", ".env", "host.json", "state", ".venv", "__pycache__", "node_modules", "dist"}
with tempfile.TemporaryFile() as archive:
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if any(part in excluded for part in relative.parts) or path.is_symlink() or not path.is_file():
                continue
            if path.name.endswith((".pyc", ".tar.gz")):
                continue
            tar.add(path, arcname=str(relative), recursive=False)
    archive.seek(0)
    # No remote temporary credentials or secret-containing tarball.
    subprocess.run(["ssh", args.host, "sudo -n mkdir -p /opt/fen && sudo -n tar --no-same-owner --no-same-permissions -xf - -C /opt/fen"],
                   stdin=archive, check=True)
flags = []
for network in args.blocked_network:
    flags += ["--blocked-network", network]
subprocess.run(["ssh", "-t", args.host, "sudo -n sh /opt/fen/scripts/bootstrap.sh " +
                shlex.join([args.user, *flags])], check=True)
