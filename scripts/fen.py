#!/usr/bin/env python3
"""Trusted host controller. This file and the Compose project stay outside sandboxes."""
import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import signal
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / "host.json"
STATE = Path("/var/lib/fen")
CFG = {}


def command(*args, **kw):
    return subprocess.run([str(a) for a in args], check=True, **kw)


def atomic(path, content, mode=0o600, uid=0):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content, indent=2) + "\n"
    tmp = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        with tmp.open("x") as out:
            os.chmod(tmp, mode)
            os.chown(tmp, uid, uid)
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def locked():
    with (STATE / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def policy_locked():
    with (STATE / "control/.policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def compose_args(*args):
    return ["docker", "compose", "--project-directory", str(ROOT), "-p", "fen",
            "--env-file", str(ROOT / ".env"), "-f", str(ROOT / "compose.yaml"), *map(str, args)]


def compose(*args, **kw):
    return command(*compose_args(*args), **kw)


def runtime_env(record, workspace):
    # Avoid caller environment overriding Compose bindings.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FEN_", "COMPOSE_", "DOCKER_"))}
    env.update(FEN_RUN_ID=record["run_id"], FEN_RUN_DIR=str(STATE / "runs" / record["run_id"]),
               FEN_HOME=CFG["home"], FEN_WORKSPACE=str(workspace),
               FEN_AGENT_IP=record["agent_ip"], FEN_BROWSER_IP=record["browser_ip"])
    return env


def enabled_mcps():
    names = ["playwright", "openaiDeveloperDocs"]
    for name in ("airtable", "fireflies"):
        if (STATE / "secrets" / (name + "-token")).is_file():
            names.append(name)
    if (STATE / "services/gmail/google/token.json").is_file():
        names.append("gmail")
    if (STATE / "services/missive/credentials/token").is_file():
        names.append("missive")
    return names


def render_registry():
    prefix = CFG["prefix"]
    clients = {
        prefix + ".3": {"name": "gmail", "role": "service",
                       "domains": ["googleapis.com", "accounts.google.com"]},
        prefix + ".4": {"name": "missive", "role": "service", "domains": ["public.missiveapp.com"]},
    }
    for record in load(STATE / "registry.json", {}).values():
        common = {k: record[k] for k in ("run_id", "tool")}
        common["name"] = record["run_id"]
        clients[record["agent_ip"]] = {**common, "role": "agent", "browser_ip": record["browser_ip"],
                                       "mcps": record["mcps"]}
        clients[record["browser_ip"]] = {**common, "role": "browser"}
    atomic(STATE / "config/gateway.json", {
        "clients": clients, "blocked_networks": CFG["blocked_networks"],
        "mcps": {
            "gmail": {"host": prefix + ".3", "port": 8443, "scheme": "https", "path": "/mcp",
                      "internal": True, "secret": "gmail-mcp-key"},
            "missive": {"host": prefix + ".4", "port": 8443, "scheme": "https", "path": "/mcp",
                        "internal": True, "secret": "missive-mcp-key"},
            "airtable": {"host": "mcp.airtable.com", "port": 443, "scheme": "https",
                         "path": "/mcp", "secret": "airtable-token"},
            "fireflies": {"host": "api.fireflies.ai", "port": 443, "scheme": "https",
                          "path": "/mcp", "secret": "fireflies-token"},
            "openaiDeveloperDocs": {"host": "developers.openai.com", "port": 443,
                                    "scheme": "https", "path": "/mcp"},
        }}, 0o644)


def firewall_text():
    prefix, ext = CFG["prefix"], CFG["egress_prefix"]
    blocked = ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
               "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16",
               "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3"]
    blocked += CFG["blocked_networks"]
    return f"""add table inet fen
delete table inet fen
table inet fen {{
 set private4 {{ type ipv4_addr; flags interval; auto-merge; elements = {{ {", ".join(blocked)} }} }}
 chain input {{ type filter hook input priority -20; policy accept;
  iifname {{ "br-fen", "br-fen-out" }} ct state established,related accept
  iifname {{ "br-fen", "br-fen-out" }} counter drop
 }}
 chain forward {{ type filter hook forward priority -20; policy accept;
  iifname {{ "br-fen", "br-fen-out" }} meta nfproto ipv6 counter drop
  iifname "br-fen" oifname != "br-fen" counter drop
  iifname "br-fen-out" ip saddr {ext}.2 ip daddr @private4 counter drop
  iifname "br-fen-out" ip saddr {ext}.2 tcp dport {{ 80,443 }} accept
  iifname "br-fen-out" ip saddr {ext}.2 ip daddr {{ 1.1.1.1,9.9.9.9 }} udp dport 53 accept
  iifname "br-fen-out" ip saddr {ext}.2 ip daddr {{ 1.1.1.1,9.9.9.9 }} tcp dport 53 accept
  iifname "br-fen-out" counter drop
 }}
}}
add table bridge fen
delete table bridge fen
table bridge fen {{
 chain isolated {{
  ether type arp accept
  ct state established,related accept
  ip daddr {prefix}.2 tcp dport {{ 8080,8081 }} accept
  ip saddr {prefix}.2 ip daddr {{ {prefix}.3,{prefix}.4 }} tcp dport 8443 accept
  ip saddr {prefix}.2 ip daddr {prefix}.128-{prefix}.191 tcp dport 8931 accept
  counter drop
 }}
 chain forward {{ type filter hook forward priority -200; policy accept;
  meta ibrname "br-fen" jump isolated
 }}
}}
"""


def install_firewall():
    atomic(STATE / "firewall.nft", firewall_text())
    command("nft", "-c", "-f", STATE / "firewall.nft")
    atomic("/etc/systemd/system/fen-firewall.service", f"""[Unit]
Description=Fen container network isolation
Before=docker.service
[Service]
Type=oneshot
ExecStart=/usr/sbin/nft -f {STATE}/firewall.nft
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
""", 0o644)
    atomic("/etc/systemd/system/docker.service.d/fen-firewall.conf", """[Unit]
Requires=fen-firewall.service
After=fen-firewall.service
""", 0o644)
    command("systemctl", "daemon-reload")
    command("systemctl", "enable", "fen-firewall.service", stdout=subprocess.DEVNULL)
    # Do not restart a required unit: that would stop Docker and unrelated runs.
    command("nft", "-f", STATE / "firewall.nft")
    command("systemctl", "start", "fen-firewall.service")


def private_dir(relative, uid=0):
    path = STATE / relative
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Unexpected symlink: " + str(path))
    path.chmod(0o700 if uid == 0 else 0o750)
    os.chown(path, uid, uid)
    return path


def prepare_ca():
    ca = private_dir("ca", 1000)
    quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not (ca / "mitmproxy-ca.pem").exists():
        command("openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "3650",
                "-subj", "/CN=Fen local MITM CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout", ca / "key.pem", "-out", ca / "mitmproxy-ca-cert.pem", **quiet)
        atomic(ca / "mitmproxy-ca.pem",
               (ca / "key.pem").read_text() + (ca / "mitmproxy-ca-cert.pem").read_text(), uid=1000)
        for name in ("key.pem", "mitmproxy-ca-cert.pem"):
            os.chown(ca / name, 1000, 1000)
            (ca / name).chmod(0o600)
    # Agents receive public certificates only.
    (STATE / "trust").mkdir(exist_ok=True)
    (STATE / "trust").chmod(0o755)
    atomic(STATE / "trust/ca.pem", (ca / "mitmproxy-ca-cert.pem").read_text(), 0o644)
    atomic(STATE / "trust/bundle.pem", Path("/etc/ssl/certs/ca-certificates.crt").read_text() +
           (ca / "mitmproxy-ca-cert.pem").read_text(), 0o644)
    for name, num in (("gmail", 3), ("missive", 4)):
        tls = private_dir("services/" + name + "/tls", 1000)
        valid = (tls / "server.crt").is_file() and subprocess.run(
            ["openssl", "x509", "-checkend", "2592000", "-noout", "-in", str(tls / "server.crt")],
            **quiet).returncode == 0
        if not valid:
            command("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name,
                    "-keyout", tls / "server.key", "-out", tls / "server.csr", **quiet)
            atomic(tls / "extensions.cnf",
                   f"subjectAltName=IP:{CFG['prefix']}.{num},DNS:{name}\nextendedKeyUsage=serverAuth\n")
            command("openssl", "x509", "-req", "-in", tls / "server.csr",
                    "-CA", ca / "mitmproxy-ca-cert.pem", "-CAkey", ca / "key.pem",
                    "-CAcreateserial", "-days", "365", "-extfile", tls / "extensions.cnf",
                    "-out", tls / "server.crt", **quiet)
            for file in ("server.key", "server.crt"):
                os.chown(tls / file, 1000, 1000)
                (tls / file).chmod(0o600)


def init(args):
    global CFG, STATE
    user = pwd.getpwnam(args.user)
    if user.pw_uid != 1000:
        raise ValueError("This version expects the SSH/operator account to have UID 1000")
    for network in args.blocked_network:
        if ipaddress.ip_network(network).version != 4:
            raise ValueError("blocked-network must be IPv4")
    if SETTINGS.exists():
        CFG = load(SETTINGS)
        if CFG["user"] != args.user or CFG["prefix"] != args.prefix or CFG["egress_prefix"] != args.egress_prefix:
            raise ValueError("Existing host settings differ; do not change live network/user identities")
        CFG["blocked_networks"] = sorted(set(CFG["blocked_networks"] + args.blocked_network))
        atomic(SETTINGS, CFG)
    else:
        for p in (args.prefix, args.egress_prefix):
            net = ipaddress.ip_network(p + ".0/24")
            if net.version != 4 or not any(net.subnet_of(ipaddress.ip_network(n))
                                          for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
                raise ValueError("Use RFC1918 IPv4 prefixes")
        if args.prefix == args.egress_prefix:
            raise ValueError("The internal and egress networks must be distinct")
        CFG = dict(user=args.user, home=user.pw_dir, prefix=args.prefix, egress_prefix=args.egress_prefix,
                   state=str(args.state.resolve()), blocked_networks=args.blocked_network)
        for network in CFG["blocked_networks"]:
            if ipaddress.ip_network(network).version != 4:
                raise ValueError("blocked-network must be IPv4")
        atomic(SETTINGS, CFG)
    STATE = Path(CFG["state"])
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    for folder in ("config", "control"):
        (STATE / folder).mkdir(exist_ok=True)
        (STATE / folder).chmod(0o755)
    private_dir("runs")
    private_dir("secrets", 1000)
    private_dir("secrets/agents", 1000)
    private_dir("events", 1000)
    private_dir("services/gmail/google", 1000)
    private_dir("services/missive/credentials", 1000)
    if not (STATE / "control/policy.json").exists():
        atomic(STATE / "control/policy.json", {"schema_version": 1, "blocked_runs": [], "blocked_hosts": []}, 0o644)
    for service in ("gmail", "missive"):
        path = STATE / "secrets" / (service + "-mcp-key")
        if not path.exists():
            atomic(path, secrets.token_hex(32) + "\n", uid=1000)
    atomic(ROOT / ".env", f"FEN_STATE={STATE}\nFEN_PREFIX={CFG['prefix']}\n"
           f"FEN_EGRESS_PREFIX={CFG['egress_prefix']}\nFEN_HOME={CFG['home']}\n")
    prepare_ca()
    with locked():
        render_registry()
    install_firewall()
    atomic("/usr/local/bin/fen", f"""#!/bin/sh
exec sudo /usr/bin/python3 -I {ROOT}/scripts/fen.py "$@"
""", 0o755)
    # Only the designated trusted SSH user can launch containers. Never add
    # agents to the Docker group or mount this launcher into their containers.
    sudoers = (f"{CFG['user']} ALL=(root) NOPASSWD: /usr/bin/python3 -I {ROOT}/scripts/fen.py run *, "
               f"/usr/bin/python3 -I {ROOT}/scripts/fen.py status\n")
    check = STATE / "sudoers.check"
    atomic(check, sudoers, 0o440)
    command("visudo", "-cf", check, stdout=subprocess.DEVNULL)
    atomic("/etc/sudoers.d/fen", sudoers, 0o440)
    atomic("/etc/systemd/system/fen.service", f"""[Unit]
Description=Fen gateway and configured MCP services
Requires=docker.service fen-firewall.service
After=docker.service fen-firewall.service
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {ROOT}/scripts/fen.py up
RemainAfterExit=yes
TimeoutStartSec=300
[Install]
WantedBy=multi-user.target
""", 0o644)
    command("systemctl", "daemon-reload")
    command("systemctl", "enable", "fen.service", stdout=subprocess.DEVNULL)


def validate_workspace(path, home, uid):
    path, home = Path(path).resolve(strict=True), Path(home).resolve(strict=True)
    forbidden = [home, Path("/"), ROOT, STATE, home / ".ssh",
                 *(home / n for n in (".codex-docker", ".npm-codex-docker", ".claude-docker"))]
    if path == home or home.is_relative_to(path):
        raise ValueError("Run inside a project directory, not your home or one of its parents")
    if any(path.is_relative_to(p) or p.is_relative_to(path) for p in forbidden[2:]):
        raise ValueError("Do not mount host control files or login directories as a workspace")
    if not path.is_dir() or path.stat().st_uid != uid:
        raise ValueError("The workspace must be an existing directory owned by the SSH user")
    return path


def prepare_login_dirs():
    # All creation happens as the user, never follow user-controlled paths as root.
    command("runuser", "-u", CFG["user"], "--", "python3", "-c", """
import os, pathlib, stat, sys
home=pathlib.Path(sys.argv[1])
os.umask(0o077)
for name in ('.codex-docker','.npm-codex-docker','.claude-docker'):
    p=home/name
    p.mkdir(exist_ok=True,mode=0o700)
    if not stat.S_ISDIR(p.lstat().st_mode):raise SystemExit('Login mount cannot be a symlink')
p=home/'.claude-docker.json'
if not p.exists():
    fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as f:f.write('{}\\n')
if not stat.S_ISREG(p.lstat().st_mode):raise SystemExit('Login JSON must be a regular file')
""", CFG["home"])


def next_slot(registry):
    used = {r["slot"] for r in registry.values()}
    return next((i for i in range(64) if i not in used), None)


def register(tool, workspace):
    with locked():
        registry = load(STATE / "registry.json", {})
        slot = next_slot(registry)
        if slot is None:
            raise ValueError("64 runs are registered; stop some runs or use fen gc for crashed launchers")
        name = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(4)
        record = dict(run_id=name, tool=tool, slot=slot, agent_ip=CFG["prefix"] + "." + str(20 + slot),
                      browser_ip=CFG["prefix"] + "." + str(128 + slot), mcps=enabled_mcps(),
                      started=time.time(), workspace=str(workspace), launcher_pid=os.getpid(),
                      boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                      agent_container="fen-" + name, browser_container="fen-browser-" + name)
        directory = private_dir("runs/" + name)
        (directory / "config").mkdir(mode=0o755)
        (directory / "config").chmod(0o755)
        private_dir("runs/" + name + "/artifacts", 1000)
        token = secrets.token_hex(32)
        atomic(STATE / "secrets/agents" / name, token + "\n", uid=1000)
        atomic(directory / "config/client.json", {"token": token, "mcps": record["mcps"]}, 0o644)
        atomic(directory / "config/mcp.json", {"mcpServers": {
            m: {"type": "http", "url": "http://gateway:8081/mcp/" + m, "headers": {"X-Agent-Key": token}}
            for m in record["mcps"]}}, 0o644)
        atomic(directory / "run.json", record)
        registry[name] = record
        atomic(STATE / "registry.json", registry)
        render_registry()
        return record


def inspect(name):
    result = subprocess.run(["docker", "inspect", name], capture_output=True, text=True)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def unregister(record):
    # Stop both network identities before their addresses can be reused.
    for key in ("agent_container", "browser_container"):
        subprocess.run(["docker", "rm", "-f", record[key]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if inspect(record[key]) is not None:
            raise RuntimeError("Container could not be removed; keeping its run registration")
    with locked():
        registry = load(STATE / "registry.json", {})
        registry.pop(record["run_id"], None)
        atomic(STATE / "registry.json", registry)
        render_registry()
        (STATE / "secrets/agents" / record["run_id"]).unlink(missing_ok=True)
        directory = STATE / "runs" / record["run_id"]
        shutil.rmtree(directory / "config", ignore_errors=True)  # root-owned, mounted read-only
        atomic(directory / "run.json", {**record, "ended": time.time()})


def wait_healthy(name, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        container = inspect(name)
        if not container or not container["State"]["Running"]:
            raise RuntimeError("Container failed to start: " + name)
        if container["State"].get("Health", {}).get("Status") == "healthy":
            return
        time.sleep(1)
    raise RuntimeError("Container did not become healthy: " + name)


def run_agent(args):
    uid = int(os.environ.get("SUDO_UID", "0"))
    if uid not in (0, 1000):
        raise ValueError("Run from the configured SSH account")
    workspace = validate_workspace(args.workspace or Path.cwd(), CFG["home"], 1000)
    # Refuse to run if the enforcing firewall was removed.
    for family in ("inet", "bridge"):
        command("nft", "list", "table", family, "fen", stdout=subprocess.DEVNULL)
    gateway_id = compose("ps", "-q", "gateway", capture_output=True, text=True).stdout.strip()
    if not gateway_id or inspect(gateway_id)["State"].get("Health", {}).get("Status") != "healthy":
        raise ValueError("Gateway is not healthy; run sudo fen up first")
    prepare_login_dirs()
    record = register(args.tool, workspace)
    env = runtime_env(record, workspace)
    print(f"Fen run {record['run_id']} · {args.tool} · {workspace}", file=sys.stderr, flush=True)
    print(f"Browser files: /artifacts (host: {STATE}/runs/{record['run_id']}/artifacts)", file=sys.stderr, flush=True)
    try:
        compose("run", "--rm", "-d", "--no-deps", "--name", record["browser_container"],
                "--label", "fen.run=" + record["run_id"], "browser", env=env, stdout=subprocess.DEVNULL)
        wait_healthy(record["browser_container"])
        invocation = args.command
        if invocation and invocation[0] == "--":
            invocation = invocation[1:]
        tty = [] if sys.stdin.isatty() and sys.stdout.isatty() else ["-T"]
        result = subprocess.run(compose_args("run", "--rm", "--no-deps", *tty,
                               "--name", record["agent_container"], "--label", "fen.run=" + record["run_id"],
                               args.tool, *invocation), env=env)
        return result.returncode
    finally:
        unregister(record)


def up():
    install_firewall()
    services = ["gateway"]
    mcps = enabled_mcps()
    if "gmail" in mcps:
        services.append("gmail")
    if "missive" in mcps:
        services.append("missive")
    compose("up", "-d", "--wait", "--wait-timeout", "90", *services)


def main():
    global CFG, STATE
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="action", required=True)
    p = sub.add_parser("init")
    p.add_argument("--user", required=True)
    p.add_argument("--state", type=Path, default=STATE)
    p.add_argument("--prefix", default="172.30.90")
    p.add_argument("--egress-prefix", default="172.30.91")
    p.add_argument("--blocked-network", action="append", default=[])
    for name in ("build", "up", "status", "gc"):
        sub.add_parser(name)
    p = sub.add_parser("run")
    p.add_argument("--workspace", type=Path)
    p.add_argument("tool", choices=["claude", "codex"])
    p.add_argument("command", nargs=argparse.REMAINDER)
    for name in ("block", "unblock", "stop"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
    for name in ("events", "urls"):
        p = sub.add_parser(name)
        p.add_argument("--run")
    p = sub.add_parser("secret")
    p.add_argument("name", choices=["airtable-token", "fireflies-token", "openai-key", "anthropic-key", "missive-token"])
    p = sub.add_parser("import-google")
    p.add_argument("directory", type=Path)
    args = ap.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Use sudo or the installed fen launcher")
    os.umask(0o077)
    if args.action == "init":
        init(args)
        return 0
    CFG = load(SETTINGS)
    if not CFG:
        raise ValueError("Initialize this host with scripts/bootstrap.sh first")
    STATE = Path(CFG["state"])
    if args.action == "build":
        compose("--profile", "*", "build")
    elif args.action == "up":
        up()
    elif args.action == "run":
        return run_agent(args)
    elif args.action == "status":
        compose("ps", "--all")
        print(json.dumps(load(STATE / "registry.json", {}), indent=2))
    elif args.action in ("block", "unblock"):
        with policy_locked():
            policy = load(STATE / "control/policy.json")
            blocked = set(policy["blocked_runs"])
            (blocked.add if args.action == "block" else blocked.discard)(args.run_id)
            policy["blocked_runs"] = sorted(blocked)
            atomic(STATE / "control/policy.json", policy, 0o644)
        print("Policy updated. New requests are checked immediately; active flows are checked every 250 ms.")
    elif args.action in ("stop", "gc"):
        registry = load(STATE / "registry.json", {})
        if args.action == "stop":
            if args.run_id not in registry:
                raise ValueError("Unknown active run")
            unregister(registry[args.run_id])
        else:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            for record in registry.values():
                if record["boot_id"] != boot or not Path("/proc", str(record["launcher_pid"])).exists():
                    unregister(record)
    elif args.action in ("events", "urls"):
        for path in sorted((STATE / "events").glob("????-??-??.jsonl")):
            with path.open() as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # a concurrent writer may be appending the last line
                    if args.run and event.get("run_id") != args.run:
                        continue
                    if args.action == "events":
                        print(line, end="")
                    elif event.get("event") == "request":
                        print(json.dumps({k: event.get(k) for k in ("time", "run_id", "role", "method", "url")}))
    elif args.action == "secret":
        if sys.stdin.isatty():
            raise ValueError("Pipe one token over stdin; do not put credentials on the command line")
        value = sys.stdin.read().strip()
        if not value or "\n" in value:
            raise ValueError("Expected one nonempty token")
        path = STATE / "secrets" / args.name
        if args.name == "missive-token":
            path = STATE / "services/missive/credentials/token"
        atomic(path, value + "\n", uid=1000)
        print("Credential saved. Use sudo fen up; new runs will receive this MCP.")
    elif args.action == "import-google":
        for name in ("oauth-client.json", "token.json"):
            if name == "oauth-client.json" and not (args.directory / name).is_file():
                continue
            value = json.loads((args.directory / name).read_text())
            atomic(STATE / "services/gmail/google" / name, value, uid=1000)
        print("Google OAuth files imported. Use sudo fen up; new runs will receive Google tools.")
    return 0


def interrupted(signum, frame):
    raise KeyboardInterrupt()


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print("fen: " + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
