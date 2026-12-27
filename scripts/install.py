#!/usr/bin/env python3
"""Install Fen on Linux or macOS. Choose agents and integrations, then connect accounts."""
import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
CATALOG = runpy.run_path(str(ROOT / "scripts/components.py"))
GITHUB = {"kind": "git", "url": "https://github.com/pranavgade20/fen.git", "ref": "main"}
# macOS installs per user and drives Docker Desktop without root.
MACOS = sys.platform == "darwin"
INSTALL_ROOT = Path.home() / ".fen/app" if MACOS else Path("/opt/fen")
DEFAULT_STATE = str(Path.home() / ".fen/state") if MACOS else "/var/lib/fen"
PYTHON = sys.executable if MACOS else "/usr/bin/python3"
EXCLUDED = {".git", ".env", "host.json", "state", ".venv", "__pycache__",
            "node_modules", "dist", ".DS_Store", "temp", "tmp", ".fen", "browser.env", "token.json", "oauth-client.json"}
EXCLUDED_SUFFIXES = (".pyc", ".tar.gz", ".har", ".har.gz", ".log", ".jsonl", ".pem", ".key", ".p12")
SUBMODULES = {item["source"]: name for name, item in CATALOG["INTEGRATIONS"].items() if "source" in item}


def command(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def as_caller(tmp=None):
    """Command prefix and environment that run Git as the administrator who invoked sudo, with their credentials."""
    caller = os.environ.get("SUDO_USER")
    if MACOS or not caller or caller == "root":
        return [], dict(os.environ)
    user = pwd.getpwnam(caller)
    if tmp:
        os.chown(tmp, user.pw_uid, user.pw_gid)
    return ["runuser", "-u", caller, "--"], dict(os.environ, HOME=user.pw_dir)


def source_revision(path, source, selected=None):
    """What is being installed: the source's commit, local changes, submodules, and whether its upstream has moved.

    Read-only: nothing is fetched or changed. The upstream check asks the remote for its branch head with
    `git ls-remote`, so a filesystem checkout that was not pulled shows up as behind.
    """
    prefix, env = as_caller()
    def git(*args, timeout=20):
        try:
            result = subprocess.run([*prefix, "git", "-C", str(path), *args],
                                    capture_output=True, text=True, env=env, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.rstrip("\n") if result.returncode == 0 else None
    info = {"source": {key: source[key] for key in ("kind", "path", "url", "ref") if key in source},
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    commit = git("rev-parse", "HEAD")
    if not commit:
        return info  # not a Git checkout
    info |= {"commit": commit, "commit_date": git("log", "-1", "--format=%cI"),
             "subject": git("log", "-1", "--format=%s"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
             "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}
    submodules = {}
    for line in (git("submodule", "status", "--recursive") or "").splitlines():
        # The first column is a status marker, including a space for a clean checkout.
        if line.startswith("-"):
            continue  # Not initialized.
        parts = line[1:].split()
        if len(parts) >= 2:
            if selected is not None and parts[1] in SUBMODULES and SUBMODULES[parts[1]] not in selected:
                continue
            # A leading + means the checked-out submodule commit differs from the one this commit records.
            submodules[parts[1]] = {"commit": parts[0], "matches_recorded": line[0] == " "}
    info["submodules"] = submodules
    upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    remote = upstream and git("config", "branch." + info["branch"] + ".remote")
    merge = upstream and git("config", "branch." + info["branch"] + ".merge")
    if remote and merge:
        line = git("ls-remote", remote, merge, timeout=30)
        head = line.split()[0] if line else None
        if head is None:
            state = "unknown (remote unreachable)"
        elif head == commit:
            state = "up to date"
        elif git("cat-file", "-e", head + "^{commit}") is None:
            state = "behind"  # the remote has a commit this checkout hasn't fetched
        elif git("merge-base", "--is-ancestor", head, commit) is not None:
            state = "ahead"
        elif git("merge-base", "--is-ancestor", commit, head) is not None:
            state = "behind"
        else:
            state = "diverged"
        info["upstream"] = {"name": upstream, "head": head, "state": state}
    return info


def describe_revision(info):
    """One or two lines for the installer's output; a warning when the source isn't what the remote has."""
    if "commit" not in info:
        return ["Source is not a Git checkout; no commit recorded."]
    lines = [f"Source commit {info['commit'][:12]} on {info['branch']} ({info['commit_date']}): {info['subject']}"
             + (" + uncommitted changes" if info["dirty"] else "")]
    upstream = info.get("upstream") or {}
    if upstream.get("state") in ("behind", "diverged"):
        where = info["source"].get("path") or info["source"].get("url") or "the source"
        lines.append(f"Warning: {upstream['name']} is at {upstream['head'][:12]}, so this source is {upstream['state']}."
                     f" Did you mean to git pull in {where} first?")
    for name, sub in info.get("submodules", {}).items():
        if not sub["matches_recorded"]:
            lines.append(f"Warning: submodule {name} is at {sub['commit'][:12]}, not the commit the source records"
                         " (run git submodule update?)")
    return lines


def read_settings():
    path = INSTALL_ROOT / "host.json"
    return json.loads(path.read_text()) if path.exists() else {}


def source_for(args, settings):
    if args.update or (args.source is None and ROOT == INSTALL_ROOT):
        source = settings.get("source")
        if not source or (source["kind"] == "filesystem" and not source.get("local")):
            return dict(GITHUB)
        return dict(source)
    value = args.source or str(ROOT)
    path = Path(value).expanduser()
    if path.is_dir():
        path = path.resolve()
        if path.is_relative_to(INSTALL_ROOT):
            raise ValueError(f"Choose a source outside the installed runtime at {INSTALL_ROOT}")
        if args.ref or ((path / "HEAD").is_file() and (path / "objects").is_dir()):
            return dict(kind="git", url=str(path), ref=args.ref)
        return dict(kind="filesystem", path=str(path), local=args.local)
    if ":" not in value:
        raise ValueError("Source directory does not exist: " + value)
    return dict(kind="git", url=value, ref=args.ref)


def validate_source(path, selected=()):
    for name in ("install.sh", "scripts/install.py", "scripts/fen.py", "scripts/components.py",
                 "integrations/catalog.json", "compose.yaml"):
        if not (path / name).is_file() or (path / name).is_symlink():
            raise ValueError(f"Not a Fen source directory: {path} (missing {name})")
    for name, component in SUBMODULES.items():
        if component in selected and not (path / name / "package.json").is_file():
            raise ValueError(f"Missing {name} in {path}; run git submodule update --init -- {name}")


def ignored(directory, names):
    return [name for name in names if name in EXCLUDED or name.startswith(".env.") or name.endswith(EXCLUDED_SUFFIXES)
            or (Path(directory) / name).is_symlink()]


def git_as_caller(*args, tmp=None, **kw):
    prefix, env = as_caller(tmp)
    return command(*prefix, "git", *args, env=env, **kw)


def prepare_source(path, selected):
    validate_source(path)
    missing = [name for name, key in SUBMODULES.items()
               if key in selected and not (path / name / "package.json").is_file()]
    if missing and (path / ".git").exists():
        git_as_caller("-C", path, "submodule", "update", "--init", "--", *missing)
    validate_source(path, selected)


@contextmanager
def fetch_source(source, selected=()):
    if source.get("kind") == "filesystem":
        path = Path(source["path"])
        if not path.is_dir():
            raise ValueError(f"Install source is unavailable: {path}. Restore it or rerun ./install.sh from a new source.")
        prepare_source(path, selected)
        # Deliberately include uncommitted files, without pulling or changing Git.
        yield path
    elif source.get("kind") == "git":
        with tempfile.TemporaryDirectory(prefix="fen-fetch-") as tmp:
            path = Path(tmp) / "source"
            flags = ["--branch", source["ref"]] if source.get("ref") else []
            url = source["url"]
            if Path(url).is_absolute():
                url = Path(url).as_uri()
            git_as_caller("-c", "advice.detachedHead=false", "clone",
                          "--depth", "1", "--single-branch", *flags, "--", url, path, tmp=tmp)
            if not source.get("ref"):
                source["ref"] = git_as_caller("-C", path, "symbolic-ref", "--short", "HEAD",
                                             capture_output=True, text=True).stdout.strip()
            prepare_source(path, selected)
            yield path
    else:
        raise ValueError("Unrecognized install source; rerun ./install.sh from your Fen checkout")


def stage_tree(source, staged, ignore=ignored):
    shutil.copytree(source, staged, ignore=ignore)
    for directory, _, files in os.walk(staged):
        Path(directory).chmod(0o755)
        for name in files:
            path = Path(directory) / name
            path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)


def complete_submodules(root, revision, selected):
    """The previous installer may have staged an update without newly introduced submodules."""
    missing = {name: key for name, key in SUBMODULES.items()
               if key in selected and not (root / name / "package.json").is_file()}
    if not missing:
        return False
    source = revision["source"]
    with fetch_source(source, missing.values()) as path:
        fresh = source_revision(path, source, missing.values())
        if fresh.get("commit") != revision.get("commit"):
            raise ValueError("Fen source changed during installation. Run fen update again.")
        for name in missing:
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                staged = Path(tmp) / "source"
                stage_tree(path / name, staged)
                staged.replace(target)  # Only replaces an empty or absent submodule directory.
        revision.setdefault("submodules", {}).update(fresh.get("submodules", {}))
    return True


def sync_source(source, settings, selected=()):
    """Stage a complete snapshot before replacing installed source; keep host state."""
    protected = {"host.json", ".env", "state"}
    state = Path(settings.get("state", DEFAULT_STATE))
    def ignore(directory, names):
        skip = ignored(directory, names) + [name for name in names if Path(directory) / name == state]
        if Path(directory) == source / "vendor":
            skip.extend(Path(name).name for name, key in SUBMODULES.items() if key not in selected)
        return skip

    if state.is_relative_to(INSTALL_ROOT):
        relative = state.relative_to(INSTALL_ROOT)
        if not relative.parts:
            raise ValueError("Runtime state cannot be the installation directory")
        protected.add(relative.parts[0])
    with tempfile.TemporaryDirectory(prefix=".fen-stage-", dir=INSTALL_ROOT.parent) as tmp:
        staged = Path(tmp) / "source"
        stage_tree(source, staged, ignore)
        validate_source(staged, selected)
        if protected.intersection(p.name for p in staged.iterdir()):
            raise ValueError("Source files overlap the configured runtime state directory")
        INSTALL_ROOT.mkdir(mode=0o755, exist_ok=True)
        if not MACOS:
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
    if MACOS:
        current = pwd.getpwuid(os.getuid()).pw_name
        if requested and requested != current:
            raise ValueError("On macOS, the operator is the user running the installer")
        return current
    if requested:
        return requested
    if os.environ.get("SUDO_USER") not in (None, "", "root"):
        return os.environ["SUDO_USER"]
    try:
        return pwd.getpwuid(1000).pw_name
    except KeyError:
        return "agent"


def init_flags(args, settings, operator):
    flags = ["--user", operator]
    values = {}
    for key, default in (("state", DEFAULT_STATE), ("prefix", "172.30.90"), ("egress_prefix", "172.30.91")):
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


def selection(args, settings):
    if args.components is not None:
        return CATALOG["parse_components"](args.components)
    if args.defaults:
        return list(CATALOG["DEFAULTS"])
    # Older installations built every integration, including those awaiting credentials.
    fallback = CATALOG["COMPONENTS"] if settings else CATALOG["DEFAULTS"]
    initial = CATALOG["restore_components"](settings.get("components", fallback))
    if args.select or (not args.update and sys.stdin.isatty()):
        if not sys.stdin.isatty():
            raise ValueError("Use --components with a comma-separated list without a terminal")
        return CATALOG["choose"](initial)
    return initial


def install(args):
    settings = read_settings()
    source = source_for(args, settings)
    operator = operator_name(args.user, settings)
    flags = init_flags(args, settings, operator)
    selected = selection(args, settings)
    flags.extend(["--components", ",".join(selected)])
    print("Selected: " + ", ".join(selected), flush=True)
    if source["kind"] == "filesystem":
        if not Path(source["path"]).is_dir():
            raise ValueError(f"Install source is unavailable: {source['path']}. Restore it or rerun ./install.sh from a new source.")
        validate_source(Path(source["path"]))
    if MACOS:
        install_macos()
    else:
        install_linux(operator)
    print("Installing Fen from " + source.get("path", source.get("url", "")), flush=True)
    with fetch_source(source, selected) as path:
        revision = source_revision(path, source, selected)
        sync_source(path, settings | {"state": flags[flags.index("--state") + 1]}, selected)
    for line in describe_revision(revision):
        print(line, flush=True)
    # fen version reads this; fen build adds the build time and image IDs.
    (INSTALL_ROOT / "version.json").write_text(json.dumps(revision, indent=2) + "\n")
    (INSTALL_ROOT / "version.json").chmod(0o644)
    controller = [PYTHON, "-I", INSTALL_ROOT / "scripts/fen.py"]
    command(*controller, "init", *flags)
    settings = read_settings()
    settings["source"] = GITHUB if source["kind"] == "filesystem" and not source["local"] else source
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
    if not MACOS:
        command("systemctl", "enable", "--now", "docker")
    command(*controller, "build")
    command(*controller, "up")
    if MACOS:
        bin_dir = Path.home() / ".local/bin"
        if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
            print(f"Add {bin_dir} to your PATH, e.g. in ~/.zshrc: export PATH=\"$HOME/.local/bin:$PATH\"")
        print("Docker Desktop must be running. After restarting it, run fen up.")
    else:
        command("systemctl", "start", "fen.service")
    print(f"Ready. As {operator}, run fen run {selected[0]} from a project directory.")
    print("Use fen update to refresh Fen or fen update --select to change components.")
    for key in selected:
        setup = CATALOG["INTEGRATIONS"].get(key, {}).get("setup")
        if setup:
            print(f"  {key} setup: {setup}")
    if any(CATALOG["INTEGRATIONS"].get(key, {}).get("credential") for key in selected):
        print("After adding credentials, run fen up to start the configured services.")


def available(*args):
    return subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def check_docker():
    if not shutil.which("docker") or not available("docker", "compose", "version"):
        raise ValueError("Install Docker Engine with the Compose v2 plugin, then retry")
    if not available("docker", "buildx", "version"):
        raise ValueError("Install the Docker Buildx plugin for multi-context builds, then retry")


def install_macos():
    # Desktop can put its CLI in the user's home instead of /usr/local/bin.
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", os.defpath), str(Path.home() / ".docker/bin"),
                                         "/Applications/Docker.app/Contents/Resources/bin"])
    brew = shutil.which("brew")
    missing = [name for name in ("openssl", "git", "tmux") if not shutil.which(name)]
    if missing and brew:
        command(brew, "install", *missing)
    elif missing:
        raise ValueError("Install " + ", ".join(missing) + " with Homebrew and retry")
    if not shutil.which("docker") and not Path("/Applications/Docker.app").exists():
        if not brew:
            raise ValueError("Install Docker Desktop first: https://docs.docker.com/desktop/setup/install/mac-install/")
        command(brew, "install", "--cask", "docker-desktop")
    if not shutil.which("docker") or not available("docker", "info"):
        print("Starting Docker Desktop. Complete its first-run setup if prompted.", flush=True)
        command("open", "-a", "Docker")
        deadline = time.monotonic() + 180
        while not shutil.which("docker") or not available("docker", "info"):
            if time.monotonic() > deadline:
                raise ValueError("Start Docker Desktop and enable its command line tools, then retry")
            time.sleep(2)
    check_docker()


def apt_candidate(*names):
    for name in names:
        policy = command("apt-cache", "policy", name, capture_output=True, text=True,
                         env={**os.environ, "LC_ALL": "C"}).stdout
        for line in policy.splitlines():
            if line.strip().startswith("Candidate:"):
                version = line.split()[-1].split(":")[-1]
                if version != "(none)" and not (name == "docker-compose" and version.startswith("1.")):
                    return name
    return None


def docker_apt_packages(docker, compose, buildx):
    packages = []
    if not docker:
        packages.append(apt_candidate("docker-ce", "docker.io"))
    if not compose:
        packages.append(apt_candidate("docker-compose-plugin", "docker-compose-v2", "docker-compose"))
    if not buildx:
        packages.append(apt_candidate("docker-buildx-plugin", "docker-buildx"))
    if None not in packages:
        return packages
    # Debian 12 only ships Compose v1. Use Docker's signed repository on
    # fresh machines. Never switch an existing engine to a different vendor.
    info = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines()
                if "=" in line and not line.startswith("#"))
    distro, codename = (info.get(k, "").strip('"') for k in ("ID", "VERSION_CODENAME"))
    key = Path("/etc/apt/keyrings/fen-docker.asc")
    repo = Path("/etc/apt/sources.list.d/fen-docker.sources")
    if (docker or distro not in ("debian", "ubuntu") or not re.fullmatch("[a-z0-9-]+", codename)
            or repo.exists() or key.exists()):
        raise ValueError("Install Docker Engine with Compose v2 and Buildx, then retry")
    url = "https://download.docker.com/linux/" + distro
    print("Adding Docker's signed apt repository for Compose and Buildx.", flush=True)
    command("apt-get", "install", "--no-remove", "-y", "ca-certificates", "curl")
    signing_key = command("curl", "-fsSL", url + "/gpg", capture_output=True).stdout
    arch = command("dpkg", "--print-architecture", capture_output=True, text=True).stdout.strip()
    if not key.parent.exists():
        key.parent.mkdir()
        key.parent.chmod(0o755)
    try:
        key.write_bytes(signing_key)
        key.chmod(0o644)
        repo.write_text(f"Types: deb\nURIs: {url}\nSuites: {codename}\nComponents: stable\n"
                        f"Architectures: {arch}\nSigned-By: {key}\n")
        repo.chmod(0o644)
        command("apt-get", "update", "-qq", "--error-on=any")
    except (OSError, subprocess.CalledProcessError):
        repo.unlink(missing_ok=True)
        key.unlink(missing_ok=True)
        raise
    return ["docker-ce", "docker-ce-cli", "containerd.io", "docker-compose-plugin", "docker-buildx-plugin"]


def install_linux(operator):
    if not Path("/run/systemd/system").is_dir():
        raise ValueError("Fen requires a Linux host running systemd or a Mac with Docker Desktop")
    docker = bool(shutil.which("docker"))
    compose = docker and available("docker", "compose", "version")
    buildx = docker and available("docker", "buildx", "version")
    common = ["nftables", "openssl", "ca-certificates", "sudo", "git", "tmux", "util-linux"]
    if shutil.which("apt-get"):
        command("apt-get", "update", "-qq")
        packages = [*common, "openssh-client", "screen", "gh"]
        if sys.version_info < (3, 11):
            packages.append("python3-tomli")
        packages.extend(docker_apt_packages(docker, compose, buildx))
        command("apt-get", "install", "--no-remove", "-y", *packages,
                env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
    elif shutil.which("dnf"):
        packages = [*common, "openssh-clients", "gh"]
        if sys.version_info < (3, 11):
            packages.append("python3-tomli")
        if not docker:
            packages.append("moby-engine")
        if not compose:
            packages.append("docker-compose")
        if not buildx:
            packages.append("docker-buildx")
        command("dnf", "install", "-y", *packages)
    elif shutil.which("pacman"):
        packages = [*common, "openssh", "github-cli"]
        if not docker:
            packages.append("docker")
        if not compose:
            packages.append("docker-compose")
        if not buildx:
            packages.append("docker-buildx")
        command("pacman", "-S", "--needed", "--noconfirm", *packages)
    else:
        missing = [tool for tool in ("nft", "openssl", "sudo", "git", "tmux", "runuser", "ssh-agent", "visudo")
                   if not shutil.which(tool)]
        if missing:
            raise ValueError("Install these dependencies and retry: " + ", ".join(missing))
    check_docker()
    try:
        user = pwd.getpwnam(operator)
    except KeyError:
        command("useradd", "--create-home", "--shell", "/bin/bash", "--", operator)
        user = pwd.getpwnam(operator)
    if user.pw_uid == 0 or user.pw_gid == 0:
        raise ValueError("Choose a non-root operator with a non-root primary group")


def main(argv=None):
    if sys.version_info < (3, 9):
        raise ValueError("Fen requires Python 3.9 or newer")
    parser = argparse.ArgumentParser(prog="install.sh", description=__doc__)
    parser.add_argument("source", nargs="?", help="Directory or Git URL (default: this checkout, then updates from GitHub main)")
    parser.add_argument("--ref", help="Git branch or tag to install and follow")
    parser.add_argument("--local", action="store_true", help="Developer mode: update from this directory, including uncommitted files")
    parser.add_argument("--user", help="Linux operator (default: invoking user, then UID 1000 or agent)")
    choices = parser.add_mutually_exclusive_group()
    choices.add_argument("--components", help="Comma-separated selection or all: " + ", ".join(CATALOG["COMPONENTS"]))
    choices.add_argument("--defaults", action="store_true", help="Use defaults without prompting: " + ", ".join(CATALOG["DEFAULTS"]))
    choices.add_argument("--select", action="store_true", help="Open the component checklist, even during updates")
    parser.add_argument("--state", help=f"Private runtime directory (default: {DEFAULT_STATE})")
    parser.add_argument("--prefix", help="Internal network prefix (default: 172.30.90)")
    parser.add_argument("--egress-prefix", help="Egress network prefix (default: 172.30.91)")
    parser.add_argument("--blocked-network", action="append", default=[], help="Additional host/hypervisor IPv4 CIDR")
    parser.add_argument("--update", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.update and (args.source or args.ref):
        parser.error("An update uses the recorded source; rerun install.sh to change it")
    if args.ref and args.source is None:
        parser.error("--ref requires a Git source")
    if args.local and (args.update or args.ref or (args.source and not Path(args.source).expanduser().is_dir())):
        parser.error("--local requires a filesystem installation")
    if MACOS and os.geteuid() == 0:
        raise ValueError("On macOS, run the installer as your own user, without sudo")
    if os.geteuid() != 0 and not MACOS:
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
