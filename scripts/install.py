#!/usr/bin/env python3
"""Install Fen on a dedicated Debian host; remember the source for fen update."""
import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
INSTALL_ROOT = Path("/opt/fen")
EXCLUDED = {".git", ".env", "host.json", "state", ".venv", "__pycache__",
            "node_modules", "dist", ".DS_Store"}
PACKAGES = ["docker.io", "docker-compose", "nftables", "openssl", "ca-certificates",
            "python3", "sudo", "git", "gh", "tmux", "screen"]


def command(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def read_settings():
    path = INSTALL_ROOT / "host.json"
    return json.loads(path.read_text()) if path.exists() else {}


def source_for(args, settings):
    if args.update or (args.source is None and ROOT == INSTALL_ROOT):
        source = settings.get("source")
        if not source:
            raise ValueError("No install source recorded. Run ./install.sh from your Fen checkout once.")
        return dict(source)
    value = args.source or str(ROOT)
    path = Path(value).expanduser()
    if path.is_dir():
        path = path.resolve()
        if path.is_relative_to(INSTALL_ROOT):
            raise ValueError("Choose a source outside the installed runtime at /opt/fen")
        if args.ref or ((path / "HEAD").is_file() and (path / "objects").is_dir()):
            return dict(kind="git", url=str(path), ref=args.ref)
        return dict(kind="filesystem", path=str(path))
    if ":" not in value:
        raise ValueError("Source directory does not exist: " + value)
    return dict(kind="git", url=value, ref=args.ref)


def validate_source(path):
    for name in ("install.sh", "scripts/install.py", "scripts/fen.py", "compose.yaml"):
        if not (path / name).is_file() or (path / name).is_symlink():
            raise ValueError(f"Not a Fen source directory: {path} (missing {name})")


def ignored(directory, names):
    return [name for name in names if name in EXCLUDED or name.endswith((".pyc", ".tar.gz"))
            or (Path(directory) / name).is_symlink()]


@contextmanager
def fetch_source(source):
    if source.get("kind") == "filesystem":
        path = Path(source["path"])
        if not path.is_dir():
            raise ValueError(f"Install source is unavailable: {path}. Restore it or rerun ./install.sh from a new source.")
        validate_source(path)
        # Deliberately include uncommitted files, without pulling or changing Git.
        yield path
    elif source.get("kind") == "git":
        with tempfile.TemporaryDirectory(prefix="fen-fetch-") as tmp:
            prefix = []
            env = dict(os.environ)
            # Use the invoking administrator's Git/SSH credentials, not root's.
            caller = os.environ.get("SUDO_USER")
            if caller and caller != "root":
                user = pwd.getpwnam(caller)
                os.chown(tmp, user.pw_uid, user.pw_gid)
                prefix = ["runuser", "-u", caller, "--"]
                env["HOME"] = user.pw_dir
            path = Path(tmp) / "source"
            flags = ["--branch", source["ref"]] if source.get("ref") else []
            url = source["url"]
            if Path(url).is_absolute():
                url = Path(url).as_uri()
            command(*prefix, "git", "-c", "advice.detachedHead=false", "clone",
                    "--depth", "1", "--single-branch", *flags, "--", url, path, env=env)
            if not source.get("ref"):
                source["ref"] = command(*prefix, "git", "-C", path, "symbolic-ref", "--short", "HEAD",
                                        capture_output=True, text=True, env=env).stdout.strip()
            validate_source(path)
            yield path
    else:
        raise ValueError("Unrecognized install source; rerun ./install.sh from your Fen checkout")


def sync_source(source, settings):
    """Stage a complete snapshot before replacing installed source; keep host state."""
    protected = {"host.json", ".env", "state"}
    state = Path(settings.get("state", "/var/lib/fen"))
    def ignore(directory, names):
        return ignored(directory, names) + [name for name in names if Path(directory) / name == state]

    if state.is_relative_to(INSTALL_ROOT):
        relative = state.relative_to(INSTALL_ROOT)
        if not relative.parts:
            raise ValueError("Runtime state cannot be the installation directory")
        protected.add(relative.parts[0])
    with tempfile.TemporaryDirectory(prefix=".fen-stage-", dir=INSTALL_ROOT.parent) as tmp:
        staged = Path(tmp) / "source"
        shutil.copytree(source, staged, ignore=ignore)
        validate_source(staged)
        if protected.intersection(p.name for p in staged.iterdir()):
            raise ValueError("Source files overlap the configured runtime state directory")
        for directory, _, files in os.walk(staged):
            Path(directory).chmod(0o755)
            for name in files:
                path = Path(directory) / name
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
        INSTALL_ROOT.mkdir(mode=0o755, exist_ok=True)
        os.chown(INSTALL_ROOT, 0, 0)
        INSTALL_ROOT.chmod(0o755)
        # Remove obsolete source too, including the old deployment scripts.
        for path in INSTALL_ROOT.iterdir():
            if path.name in protected:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        for path in staged.iterdir():
            path.replace(INSTALL_ROOT / path.name)


def operator_name(requested, settings):
    if settings:
        if requested and requested != settings["user"]:
            raise ValueError("Existing host settings differ; do not change the operator account")
        return settings["user"]
    if requested:
        return requested
    try:
        return pwd.getpwuid(1000).pw_name
    except KeyError:
        return "agent"


def init_flags(args, settings, operator):
    flags = ["--user", operator]
    values = {}
    for key, default in (("state", "/var/lib/fen"), ("prefix", "172.30.90"), ("egress_prefix", "172.30.91")):
        value = getattr(args, key)
        if key == "state" and value is not None:
            value = str(Path(value).expanduser().resolve())
        if settings and value is not None and value != settings[key]:
            raise ValueError("Existing host settings differ; do not change " + key)
        values[key] = value or settings.get(key, default)
        flags += ["--" + key.replace("_", "-"), values[key]]
    for key in ("prefix", "egress_prefix"):
        network = ipaddress.ip_network(values[key] + ".0/24")
        if not any(network.subnet_of(ipaddress.ip_network(private))
                   for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise ValueError("Use RFC1918 IPv4 prefixes")
    if values["prefix"] == values["egress_prefix"]:
        raise ValueError("The internal and egress networks must be distinct")
    for network in args.blocked_network:
        if ipaddress.ip_network(network).version != 4:
            raise ValueError("blocked-network must be IPv4")
        flags += ["--blocked-network", network]
    return flags


def install(args):
    settings = read_settings()
    source = source_for(args, settings)
    operator = operator_name(args.user, settings)
    flags = init_flags(args, settings, operator)
    if source["kind"] == "filesystem":
        if not Path(source["path"]).is_dir():
            raise ValueError(f"Install source is unavailable: {source['path']}. Restore it or rerun ./install.sh from a new source.")
        validate_source(Path(source["path"]))
    command("apt-get", "update", "-qq")
    command("apt-get", "install", "-y", *PACKAGES,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
    try:
        user = pwd.getpwnam(operator)
    except KeyError:
        command("useradd", "--create-home", "--uid", "1000", "--shell", "/bin/bash", operator)
        user = pwd.getpwnam(operator)
    if user.pw_uid != 1000:
        raise ValueError("Choose the operator account with UID 1000")
    print("Installing Fen from " + source.get("path", source.get("url", "")), flush=True)
    with fetch_source(source) as path:
        sync_source(path, settings | {"state": flags[flags.index("--state") + 1]})
    controller = ["/usr/bin/python3", "-I", INSTALL_ROOT / "scripts/fen.py"]
    command(*controller, "init", *flags)
    settings = read_settings()
    settings["source"] = source
    # Record the source before building so a failed build can be retried with fen update.
    with tempfile.NamedTemporaryFile(mode="w", prefix=".host-", dir=INSTALL_ROOT, delete=False) as out:
        path = Path(out.name)
        try:
            out.write(json.dumps(settings, indent=2) + "\n")
            out.flush()
            os.fsync(out.fileno())
            path.replace(INSTALL_ROOT / "host.json")
        finally:
            path.unlink(missing_ok=True)
    command("systemctl", "enable", "--now", "docker")
    command(*controller, "build")
    command(*controller, "up")
    command("systemctl", "start", "fen.service")
    print(f"Ready. Run fen run codex as {operator} from a project directory. Update with: fen update")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="install.sh", description=__doc__)
    parser.add_argument("source", nargs="?", help="Filesystem directory or Git URL (default: this checkout)")
    parser.add_argument("--ref", help="Git branch or tag to install and follow")
    parser.add_argument("--user", help="Operator account (default: existing UID 1000 account, otherwise agent)")
    parser.add_argument("--state", help="Private runtime directory (default: /var/lib/fen)")
    parser.add_argument("--prefix", help="Internal network prefix (default: 172.30.90)")
    parser.add_argument("--egress-prefix", help="Egress network prefix (default: 172.30.91)")
    parser.add_argument("--blocked-network", action="append", default=[], help="Additional host/hypervisor IPv4 CIDR")
    parser.add_argument("--update", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.update and (args.source or args.ref):
        parser.error("An update uses the recorded source; rerun install.sh to change it")
    if args.ref and args.source is None:
        parser.error("--ref requires a Git source")
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", "/usr/bin/python3", "-I", str(Path(__file__).resolve()),
                           *(sys.argv[1:] if argv is None else argv)])
    os.umask(0o077)
    INSTALL_ROOT.parent.mkdir(parents=True, exist_ok=True)
    if INSTALL_ROOT.is_symlink():
        raise ValueError("The installation directory must not be a symlink")
    with (INSTALL_ROOT.parent / ".fen-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install(args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print("fen install: " + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
