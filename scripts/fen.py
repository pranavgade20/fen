#!/usr/bin/env python3
"""Fen host launcher and container controller. Keep this file outside sandboxes."""
import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / "host.json"
STATE = Path("/var/lib/fen")
CFG = {}
RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")
MAX_INPUT = 1024 * 1024


def new_run_id():
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(4)


def controller_args(args):
    return ["/usr/bin/python3", "-I", str(ROOT / "scripts/fen.py"), *map(str, args)]


def session_env():
    # Use a separate tmux server and permit attaching from another multiplexer.
    return {k: v for k, v in os.environ.items()
            if k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR", "STY", "SCREENDIR")}


def tmux_args(*args):
    # Do not inherit user configuration that could kill sessions on disconnect.
    return ["tmux", "-L", "fen", "-f", "/dev/null", *args]


def start_session(args):
    backend = next((name for name in ("tmux", "screen") if shutil.which(name)), None)
    if backend is None:
        raise ValueError("Install tmux or screen for resumable runs, or use fen run --foreground")
    run_id = new_run_id()
    name = "fen-" + run_id
    workspace = (args.workspace or Path.cwd()).resolve()
    invocation = ["sudo", *controller_args([args.action, "--foreground",
                                           "--run-id", run_id, "--backend", backend, "--workspace", workspace,
                                           args.tool, *args.command])]
    print(f"Fen run {run_id} ({backend}). Resume with: fen resume {run_id}",
          file=sys.stderr, flush=True)
    prefix = "Ctrl-b" if backend == "tmux" else "Ctrl-a"
    print(f"Detach with {prefix}, then d. Exiting the agent ends the run.",
          file=sys.stderr, flush=True)
    if backend == "tmux":
        # A single shell command protects literal arguments (including tmux's
        # own semicolon separator); exec keeps the controller as the pane job.
        invocation = tmux_args("new-session", *(["-d"] if args.detach else []),
                               "-s", name, "-c", str(workspace),
                               "exec " + shlex.join(invocation))
    else:
        invocation = ["screen", "-c", "/dev/null", "-dm" if args.detach else "-m", "-S", name, *invocation]
    result = subprocess.run(invocation, cwd=workspace, env=session_env())
    if result.returncode == 0 and args.detach:
        print(run_id, flush=True)
    return result.returncode


def list_sessions():
    sessions = []
    env = {**session_env(), "LC_ALL": "C"}
    if shutil.which("tmux"):
        result = subprocess.run(tmux_args("list-sessions", "-F",
                                         "#{session_name}|#{session_attached}"),
                                capture_output=True, text=True, env=env)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                name, attached = line.rsplit("|", 1)
                if name.startswith("fen-"):
                    sessions.append(dict(name=name, backend="tmux", target="=" + name,
                                         attached=attached != "0"))
    if shutil.which("screen"):
        result = subprocess.run(["screen", "-ls"], capture_output=True, text=True, env=env)
        for line in result.stdout.splitlines():
            match = re.match(r"\s*(\d+\.(fen-[\w-]+))\s+.*\((Attached|Detached)\)\s*$", line)
            if match:
                sessions.append(dict(name=match[2], backend="screen", target=match[1],
                                     attached=match[3] == "Attached"))
    return sorted(sessions, key=lambda session: session["name"])


def show_sessions(sessions):
    if not sessions:
        print("No active Fen sessions.")
        return
    print(f"{'SESSION':48} {'BACKEND':8} STATE")
    for session in sessions:
        state = "attached" if session["attached"] else "detached"
        print(f"{session['name']:48} {session['backend']:8} {state}")


def resume_session(name):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("Resume requires an interactive terminal (use ssh -t for remote commands)")
    sessions = list_sessions()
    if name:
        sessions = [session for session in sessions
                    if name in (session["name"], session["name"].removeprefix("fen-"), session["target"])]
    if not sessions:
        raise ValueError("No matching active Fen session; use fen ls to list agents")
    if len(sessions) != 1:
        show_sessions(sessions)
        raise ValueError("Choose an agent with fen resume RUN_ID")
    session = sessions[0]
    if session["backend"] == "tmux":
        invocation = tmux_args("attach-session", "-d", "-t", session["target"])
    else:
        invocation = ["screen", "-d", "-r", session["target"]]
    # Detach a stale SSH client before attaching here. The server owns the job.
    return subprocess.run(invocation, env=session_env()).returncode


def operator_command(*args, **kw):
    return command("runuser", "-u", CFG["user"], "--", *args,
                   env=session_env(), timeout=15, **kw)


def active_run(run_id):
    # Never interpret IDs as paths, multiplexer selectors, or container names.
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Use the full run ID from fen ls")
    record = load(STATE / "registry.json", {}).get(run_id)
    if record is None:
        raise ValueError("Unknown active run: " + run_id)
    return record


def agent_list():
    result = []
    for record in load(STATE / "registry.json", {}).values():
        container = inspect(record["agent_container"])
        state = container["State"]["Status"] if container else "starting"
        result.append({k: record.get(k) for k in
                       ("run_id", "tool", "workspace", "started", "backend", "manager")} | {"state": state})
    return sorted(result, key=lambda record: record["run_id"])


def show_agents(records):
    if not records:
        print("No active Fen agents.")
    else:
        print(f"{'ID':25} {'TOOL':7} {'ROLE':8} {'STATE':10} WORKSPACE")
        for record in records:
            role = "manager" if record.get("manager") else "worker"
            print(f"{record['run_id']:25} {record['tool']:7} {role:8} {record['state']:10} {record['workspace']}")


@contextmanager
def terminal_lock(record):
    with (STATE / "runs" / record["run_id"] / ".terminal.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def terminal_target(record):
    if record.get("backend") not in ("tmux", "screen"):
        raise ValueError("This run has no persistent terminal; start a new run without --foreground")
    return "fen-" + record["run_id"]


def screen_command(name, *args):
    operator_command("screen", "-S", name, "-p", "0", "-X", *args, capture_output=True)
    # -X queues work and returns before it runs. A query waits for the server,
    # keeping temporary files alive until hardcopy/readbuf have completed.
    operator_command("screen", "-S", name, "-p", "0", "-Q", "echo", "", capture_output=True)


def read_agent(run_id, lines=200):
    if type(lines) is not int or not 1 <= lines <= 10000:
        raise ValueError("lines must be between 1 and 10000")
    record = active_run(run_id)
    name = terminal_target(record)
    with terminal_lock(record):
        if record["backend"] == "tmux":
            result = operator_command(*tmux_args("capture-pane", "-p", "-J", "-t", "=" + name + ":0.0",
                                                "-S", "-" + str(lines)),
                                      capture_output=True, text=True)
        else:
            with tempfile.TemporaryDirectory(prefix="fen-screen-") as tmp:
                os.chown(tmp, 1000, 1000)
                path = Path(tmp) / "output"
                screen_command(name, "hardcopy", "-h", path)
                # Read as the operator, too: never follow its paths as root.
                result = operator_command("cat", "--", path, capture_output=True, text=True)
    text = result.stdout.rstrip("\n")
    return "\n".join(text.splitlines()[-lines:]) + ("\n" if text else "")


def write_agent(run_id, text):
    if not isinstance(text, str) or len(text.encode()) > MAX_INPUT:
        raise ValueError("Expected text of at most 1 MiB")
    elif any(ord(char) < 32 and char not in "\n\t" for char in text) or "\x7f" in text:
        raise ValueError("Text cannot contain terminal control characters")
    record = active_run(run_id)
    name = terminal_target(record)
    with terminal_lock(record):
        if record["backend"] == "tmux":
            target = "=" + name + ":0.0"
            buffer = "fen-" + uuid.uuid4().hex
            try:
                operator_command(*tmux_args("load-buffer", "-b", buffer, "-"),
                                 input=text.encode(), capture_output=True)
                operator_command(*tmux_args("paste-buffer", "-d", "-p", "-b", buffer, "-t", target),
                                 capture_output=True)
                operator_command(*tmux_args("send-keys", "-t", target, "Enter"), capture_output=True)
            finally:
                try:
                    operator_command(*tmux_args("delete-buffer", "-b", buffer), capture_output=True)
                except subprocess.CalledProcessError:
                    pass  # paste-buffer -d already removed it
        else:
            # Screen does not bracket programmatic pastes. The agent editors
            # understand this protocol; submit outside the pasted text.
            with tempfile.TemporaryDirectory(prefix="fen-screen-") as tmp:
                path = Path(tmp) / "input"
                path.write_bytes(("\x1b[200~" + text + "\x1b[201~").encode())
                os.chown(path, 1000, 1000)
                os.chown(tmp, 1000, 1000)
                screen_command(name, "readbuf", path)
                screen_command(name, "paste", ".")
                # The job may exit on submission, so do not query afterwards.
                operator_command("screen", "-S", name, "-p", "0", "-X", "stuff", "\r", capture_output=True)


def kill_agent(run_id):
    record = active_run(run_id)
    # Prevent a launcher still waiting for its browser from starting the agent
    # after containers were removed. The launcher owns cleanup on normal exit.
    def launcher_alive():
        try:
            start = Path("/proc", str(record["launcher_pid"]), "stat").read_text().rsplit(")", 1)[1].split()[19]
            return (record["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                    and start == record.get("launcher_start"))
        except FileNotFoundError:
            return False

    if launcher_alive():
        try:
            os.kill(record["launcher_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
        if record["launcher_pid"] == os.getpid():
            # A manager may stop itself. Let its request finish so the main
            # thread can shut down this server and clean up the containers.
            return
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if run_id not in load(STATE / "registry.json", {}):
                return
            if not launcher_alive():
                break
            time.sleep(0.1)
        if launcher_alive():
            raise RuntimeError("Launcher is still stopping; retry fen kill after it exits")
    # Also handle launchers which crashed before cleaning up.
    unregister(record)


def management_request(manager, request):
    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object")
    action = request.get("action")
    if action == "ls":
        return agent_list()
    if action == "read":
        return read_agent(request.get("run_id"), request.get("lines", 200))
    if action == "write":
        write_agent(request.get("run_id"), request.get("text"))
        return {"delivered": True}
    if action == "kill":
        kill_agent(request.get("run_id"))
        return {"stopped": True}
    if action == "run":
        tool, argv = request.get("tool"), request.get("command", [])
        if tool not in ("codex", "claude") or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            raise ValueError("Expected codex or claude and an argument list")
        # Container paths refer only to the manager's workspace. Never accept
        # arbitrary host paths or mounts from a management client.
        workspace_path = request.get("workspace", "/workspace")
        if not isinstance(workspace_path, str):
            raise ValueError("Expected a workspace path")
        path = Path(workspace_path)
        if not path.is_absolute():
            path = Path("/workspace") / path
        if not path.is_relative_to("/workspace") or ".." in path.parts:
            raise ValueError("Worker workspaces must be inside /workspace")
        root = Path(manager["workspace"]).resolve()
        workspace = (root / path.relative_to("/workspace")).resolve(strict=True)
        if not workspace.is_relative_to(root):
            raise ValueError("Worker workspace escapes the manager's workspace")
        validate_workspace(workspace, CFG["home"], 1000)
        result = operator_command(*controller_args(["run", "--detach", "--workspace", workspace, tool, *argv]),
                                  capture_output=True, text=True)
        run_id = result.stdout.strip()
        if not RUN_ID.fullmatch(run_id):
            raise RuntimeError("Worker startup did not return a run ID")
        return {"run_id": run_id}
    raise ValueError("Manager commands are limited to ls, run, read, write, and kill")


@contextmanager
def management_server(record):
    if not record.get("manager"):
        yield
        return

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(30)
            try:
                data = self.rfile.readline(MAX_INPUT * 2 + 1)
                if len(data) > MAX_INPUT * 2 or not data.endswith(b"\n"):
                    raise ValueError("Request too large or incomplete")
                result = management_request(record, json.loads(data))
                response = {"ok": True, "result": result}
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                response = {"ok": False, "error": str(error)}
            try:
                self.wfile.write(json.dumps(response).encode() + b"\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

    # Serial requests bound resource usage and avoid concurrent input writes.
    path = STATE / "runs" / record["run_id"] / "management" / "fen.sock"
    with socketserver.UnixStreamServer(str(path), Handler) as server:
        os.chown(path, 1000, 1000)
        path.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=35)
            path.unlink(missing_ok=True)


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
exec /usr/bin/python3 -I {shlex.quote(str(ROOT / "scripts/fen.py"))} "$@"
""", 0o755)
    # Only the designated trusted SSH user can launch containers. Never add
    # agents to the Docker group or mount this launcher into their containers.
    allowed = ("run *", "manage *", "ls", "ls --json", "read *", "write *", "kill *", "status")
    sudoers = f"{CFG['user']} ALL=(root) NOPASSWD: " + ", ".join(
        f"/usr/bin/python3 -I {ROOT}/scripts/fen.py {action}" for action in allowed) + "\n"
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


def register(tool, workspace, run_id=None, backend=None, manager=False):
    name = run_id or new_run_id()
    if not RUN_ID.fullmatch(name):
        raise ValueError("Invalid run ID")
    with locked():
        registry = load(STATE / "registry.json", {})
        slot = next_slot(registry)
        if slot is None:
            raise ValueError("64 runs are registered; stop some runs or use fen gc for crashed launchers")
        if (STATE / "runs" / name).exists():
            raise ValueError("Run ID already exists")
        record = dict(run_id=name, tool=tool, slot=slot, agent_ip=CFG["prefix"] + "." + str(20 + slot),
                      browser_ip=CFG["prefix"] + "." + str(128 + slot), mcps=enabled_mcps(),
                      started=time.time(), workspace=str(workspace), launcher_pid=os.getpid(),
                      launcher_start=Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
                      backend=backend, manager=manager,
                      boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                      agent_container="fen-" + name, browser_container="fen-browser-" + name)
        directory = private_dir("runs/" + name)
        (directory / "config").mkdir(mode=0o755)
        (directory / "config").chmod(0o755)
        private_dir("runs/" + name + "/artifacts", 1000)
        # Every run gets an empty mount point; only managers receive a socket.
        (directory / "management").mkdir(mode=0o755)
        (directory / "management").chmod(0o755)
        token = secrets.token_hex(32)
        atomic(STATE / "secrets/agents" / name, token + "\n", uid=1000)
        atomic(directory / "config/client.json", {"token": token, "mcps": record["mcps"],
                                                 "manager": manager}, 0o644)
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
    record = register(args.tool, workspace, args.run_id, args.backend, args.action == "manage")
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
        with management_server(record):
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


def main(argv=None):
    global CFG, STATE
    argv = sys.argv[1:] if argv is None else argv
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
    sub.add_parser("update", help="Reinstall and rebuild from the original install source")
    for name in ("run", "manage"):
        p = sub.add_parser(name, help="Start an agent" if name == "run" else "Start an agent with Fen management access")
        p.add_argument("--workspace", type=Path)
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--foreground", action="store_true",
                          help="Run without tmux/screen (automatic without a terminal)")
        mode.add_argument("--detach", "-d", action="store_true", help="Start a persistent session in the background")
        p.add_argument("--run-id", help=argparse.SUPPRESS)
        p.add_argument("--backend", choices=("tmux", "screen"), help=argparse.SUPPRESS)
        p.add_argument("tool", choices=["claude", "codex"])
        p.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("ls", help="List active agents")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("read", help="Read an agent's terminal snapshot")
    p.add_argument("run_id")
    p.add_argument("--lines", type=int, default=200)
    p = sub.add_parser("write", help="Send and submit text to an agent")
    p.add_argument("run_id")
    p.add_argument("text", nargs="?", help="Literal text; omit to read stdin")
    p = sub.add_parser("resume", help="Reattach to an active terminal session")
    p.add_argument("session", nargs="?", help="Run ID from fen ls; optional if only one session exists")
    for name in ("block", "unblock", "stop", "kill"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
    for name in ("events", "urls"):
        p = sub.add_parser(name)
        p.add_argument("--run")
    p = sub.add_parser("secret")
    p.add_argument("name", choices=["airtable-token", "fireflies-token", "openai-key", "anthropic-key", "missive-token"])
    p = sub.add_parser("import-google")
    p.add_argument("directory", type=Path)
    args = ap.parse_args(argv)
    session_action = args.action == "resume" or (
        args.action in ("run", "manage") and not args.foreground
        and (args.detach or (sys.stdin.isatty() and sys.stdout.isatty())))
    if session_action:
        if os.geteuid() == 0:
            cfg = load(SETTINGS)
            if not cfg:
                raise ValueError("Initialize this host with ./install.sh first")
            # A root-owned multiplexer would expose a host root shell through
            # its command prompt. Even sudo fen runs it as the operator.
            user = pwd.getpwnam(cfg["user"])
            if user.pw_uid != 1000:
                raise ValueError("The configured SSH/operator account must have UID 1000")
            return subprocess.run(["runuser", "-u", cfg["user"], "--",
                                   *controller_args(argv)]).returncode
        if args.action in ("run", "manage"):
            return start_session(args)
        if args.action == "resume":
            return resume_session(args.session)
    if os.geteuid() != 0:
        return subprocess.run(["sudo", *controller_args(argv)]).returncode
    os.umask(0o077)
    if args.action == "init":
        init(args)
        return 0
    CFG = load(SETTINGS)
    if not CFG:
        raise ValueError("Initialize this host with ./install.sh first")
    STATE = Path(CFG["state"])
    if args.action == "update":
        return command("/usr/bin/python3", "-I", ROOT / "scripts/install.py", "--update").returncode
    elif args.action == "build":
        compose("--profile", "*", "build")
    elif args.action == "up":
        up()
    elif args.action in ("run", "manage"):
        return run_agent(args)
    elif args.action == "ls":
        records = agent_list()
        if args.json:
            print(json.dumps(records))
        else:
            show_agents(records)
    elif args.action == "read":
        print(read_agent(args.run_id, args.lines), end="")
    elif args.action == "write":
        text = args.text
        if text is None:
            if sys.stdin.isatty():
                raise ValueError("Provide text or pipe it over stdin")
            text = sys.stdin.read(MAX_INPUT + 1)
        write_agent(args.run_id, text)
    elif args.action in ("kill", "stop"):
        kill_agent(args.run_id)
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
    elif args.action == "gc":
        registry = load(STATE / "registry.json", {})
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
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print("fen: " + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
