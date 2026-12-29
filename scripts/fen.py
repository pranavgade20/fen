#!/usr/bin/env python3
"""Fen host launcher and container controller. Keep this file outside sandboxes."""
import argparse
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import secrets
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10 on Linux
    import tomli as tomllib
import uuid
from urllib.parse import urlsplit
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / "host.json"
VERSION = ROOT / "version.json"  # written by install.py (source commit) and fen build (build time, images)
GATEWAY_CODE = ("gateway.py", "llm.py", "health.py")  # what the gateway image copies; it hashes the same files
# On macOS, Fen runs as the logged-in user against Docker Desktop. There is no
# root controller: the user already controls Docker Desktop's VM.
MACOS = sys.platform == "darwin"
if MACOS:
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", os.defpath), str(Path.home() / ".docker/bin"),
                                         "/Applications/Docker.app/Contents/Resources/bin"])
STATE = Path.home() / ".fen/state" if MACOS else Path("/var/lib/fen")
PYTHON = sys.executable if MACOS else "/usr/bin/python3"
OPERATOR_UID = os.getuid() if MACOS else 1000
ADMIN = "" if MACOS else "sudo "  # How to spell administrative commands in messages
CFG = {}
RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")
MAX_INPUT = 1024 * 1024
CATALOG = runpy.run_path(str(ROOT / "scripts/components.py"))
INTEGRATIONS = CATALOG["INTEGRATIONS"]
MCP_NAMES = tuple(INTEGRATIONS)
# Every bot write tool, enabled or not, so turning a flag on in compose.yaml can't skip approval.
SLACK_WRITE_TOOLS = ["post_message", "add_reaction", "add_reactions", "upload_file",
                     "create_channel", "set_channel_details", "invite_to_channel"]
# Configured but never granted by default: slack_user reads Slack as the operator, DMs included.
OPT_IN_MCPS = ("slack_user",)
SLACK_SESSION = runpy.run_path(str(ROOT / "scripts/slack_session.py"))
SLACK_WORKSPACE = SLACK_SESSION["WORKSPACE"]
slack_session = SLACK_SESSION["parse"]
SLACK_USER_READS = json.loads((ROOT / "images/slack-reads.json").read_text())
# Host settings changeable with fen config; they apply to runs started afterwards.
OPTIONS = {"share_browser": "Runs share one browser (tabs, cookies and logins) instead of one each",
           "slack_user_drafts": "Allow slack_user to create unsent drafts in workspaces with a web session",
           "slack_user_uploads": "Allow private Slack file uploads without sharing"}
# Text settings; slack_mcp_source applies at the next fen build and fen up.
TEXT_OPTIONS = {"slack_mcp_source": "Absolute path of the slack-mcp source the slack service is built from",
                "ssh_networks": "Private IPv4 ranges SSH grants may reach, comma-separated (100.64.0.0/10 for Tailscale)"}
SHARED_BROWSER = "fen-browser-shared"
# NAME_1 to NAME_9 grant further copies of an MCP; each playwright_N has its own browser.
INSTANCE = re.compile(r"(.+)_([1-9])")
SSH_ALIAS = re.compile(r"[a-z0-9][a-z0-9._-]{0,252}")
SSH_HOST = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
# On macOS this is Docker Desktop's socket inside its VM, not a host path.
DOCKER_SOCKET = Path("/var/run/docker.sock")
CA_BUNDLE = next((p for p in map(Path, ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                                       "/etc/ssl/cert.pem")) if p.is_file()), Path("/etc/ssl/cert.pem"))
# Apple's screen 4.00 predates the -Q query used to synchronize hardcopy/paste.
BACKENDS = ("tmux",) if MACOS else ("tmux", "screen")
MCP_CONFIG = runpy.run_path(str(ROOT / 'scripts/mcp_config.py'))


def custom_mcps():
    path = Path(CFG.get('home', Path.home())) / '.fen/mcp.json'
    if os.geteuid() == 0 and CFG.get('user'):
        # User-controlled paths must not turn the privileged launcher into a
        # reader of root-only files, including through directory symlinks.
        try:
            result = operator_command('/usr/bin/python3', '-I', ROOT / 'scripts/mcp_config.py', path,
                                      capture_output=True, text=True)
        except subprocess.CalledProcessError:
            raise ValueError('Cannot read MCP catalog; check ~/.fen/mcp.json and its permissions') from None
        return json.loads(result.stdout)
    return MCP_CONFIG['read'](path)


def check_codex_config(home):
    # Codex merges Fen's MCP overrides into the shared login config and refuses
    # a command-based server that also carries a remote transport key there.
    try:
        servers = tomllib.loads((Path(home) / ".codex-docker/config.toml").read_text()).get("mcp_servers", {})
    except (OSError, tomllib.TOMLDecodeError):
        return
    names = set(MCP_NAMES) | set(custom_mcps())
    clashes = [f"[mcp_servers.{name}] {key}" for name, entry in servers.items() if name in names
               for key in ("url", "bearer_token_env_var", "http_headers", "env_http_headers", "auth")
               if isinstance(entry, dict) and key in entry]
    if clashes:
        raise ValueError(f"Remove these keys from {home}/.codex-docker/config.toml; Fen provides "
                         "these MCPs itself and Codex will not start with both:\n  " + "\n  ".join(clashes))


class CapabilityChange(argparse.Action):
    def __call__(self, parser, namespace, value, option_string=None):
        changes = list(getattr(namespace, self.dest, None) or [])
        changes.append(("add" if option_string in ("--add", "-a") else "drop", value))
        setattr(namespace, self.dest, changes)


def capability_options(parser):
    for name, short in (("add", "a"), ("drop", "d")):
        parser.add_argument("--" + name, "-" + short, dest="changes", action=CapabilityChange,
                            metavar="CAP", help=name.capitalize() +
                            " docker, github, ssh, ssh:NAME, or mcp:NAME (repeatable; applied in order)")


def capabilities(record):
    return record.get("capabilities", ["mcp:" + name for name in record.get("mcps", [])])


def select_capabilities(changes, current=None, allowed=None):
    selected = set(current if current is not None else
                   ("mcp:" + name for name in enabled_mcps() if name not in OPT_IN_MCPS))
    if not isinstance(changes, (list, tuple)) or len(changes) > 128:
        raise ValueError("Expected a list of capability changes (at most 128)")
    custom = custom_mcps()
    available = {"mcp:" + name for name in [*enabled_mcps(), *custom]} | {"docker", "github", "ssh"}
    known = available | {"mcp:" + name for name in MCP_NAMES}
    names = {name[4:] for name in known if name.startswith("mcp:")}
    for change in changes:
        if not isinstance(change, (list, tuple)) or len(change) != 2:
            raise ValueError("Expected add/drop capability pairs")
        action, name = change
        alias = ssh_alias(name)
        if alias:
            name = "ssh:" + alias
        base = capability_base(name, names) if isinstance(name, str) else None
        if action not in ("add", "drop") or not isinstance(name, str) or (
                base not in known and not alias and name not in set(current or [])):
            raise ValueError("Unknown capability change: " + str(change))
        if action == "add":
            if allowed is not None and name not in allowed and base not in allowed:
                raise ValueError("Manager has not been granted " + base)
            if base not in available and not alias:
                if base.startswith("mcp:") and base[4:] in INTEGRATIONS:
                    require_component(base[4:])
                raise ValueError(name + " is not configured on this host; configure its credentials first")
            selected.add(name)
        else:
            selected.discard(name)
    return sorted(selected)


def mcp_base(name, names):
    """Return the MCP that an instance name such as playwright_2 copies, or the name itself."""
    match = INSTANCE.fullmatch(name)
    return match[1] if name not in names and match and match[1] in names else name


def capability_base(name, names):
    return "mcp:" + mcp_base(name[4:], names) if name.startswith("mcp:") else name


def ssh_alias(name):
    """Return the ~/.ssh/config Host (or plain hostname) an ssh:NAME capability names, or None."""
    if not isinstance(name, str) or not name.startswith("ssh:"):
        return None
    alias = name[4:].lower().rstrip(".")
    return alias if SSH_ALIAS.fullmatch(alias) else None


def ssh_aliases(selected):
    return sorted(alias for name in selected if (alias := ssh_alias(name)))


def capability_flags(changes):
    return [arg for action, name in (changes or []) for arg in ("--" + action, name)]


def new_run_id():
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(4)


def controller_args(args):
    return [PYTHON, "-I", str(ROOT / "scripts/fen.py"), *map(str, args)]


def chown(path, uid):
    # Docker Desktop presents shared files as owned by the container user, so
    # macOS files stay owned by the operator, who is the only Fen account.
    if not MACOS:
        os.chown(path, uid, CFG.get("gid", uid) if uid == OPERATOR_UID else uid)


def process_start(pid):
    """Return a token identifying this process instance, or None if it is gone."""
    if MACOS:
        result = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)],
                                capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
        fields = result.stdout.split(None, 1)
        return fields[1].strip() if len(fields) == 2 and not fields[0].startswith("Z") else None
    try:
        fields = Path("/proc", str(pid), "stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    return None if fields[0] == "Z" else fields[19]


def boot_id():
    if MACOS:
        return command("sysctl", "-n", "kern.bootsessionuuid", capture_output=True, text=True).stdout.strip()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def session_env():
    # Use a separate tmux server and permit attaching from another multiplexer.
    return {k: v for k, v in os.environ.items()
            if k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR", "STY", "SCREENDIR")}


def tmux_args(*args):
    # Do not inherit user configuration that could kill sessions on disconnect.
    return ["tmux", "-L", "fen", "-f", "/dev/null", *args]


def tmux_attach_args(*args):
    # Leave the mouse to the local terminal (tmux 3.6+ captures it by default)
    # so selection and copying behave as they do outside Fen.
    return tmux_args("set-option", "-g", "mouse", "off", ";", *args)


def start_session(args):
    backend = next((name for name in BACKENDS if shutil.which(name)), None)
    if backend is None:
        raise ValueError(("Install tmux (brew install tmux)" if MACOS else "Install tmux or screen")
                         + " for resumable runs, or use fen run --foreground")
    if args.tool == "codex":
        check_codex_config(Path.home())
    run_id = getattr(args, "run_id", None) or new_run_id()
    name = "fen-" + run_id
    pin = getattr(args, "workspace_pin", None)
    workspace = Path("/") if pin else (args.workspace or Path.cwd()).resolve()
    if not pin:
        # Check here too: an error inside the new session vanishes when it closes.
        validate_workspace(workspace, Path.home(), os.getuid())
    workspace_args = ["--workspace-pin", pin] if pin else ["--workspace", workspace]
    invocation = [*([] if MACOS else ["sudo"]), *controller_args([args.action, "--foreground",
                                           "--run-id", run_id, "--backend", backend, *workspace_args,
                                           *capability_flags(getattr(args, "changes", None)),
                                           *(["--account", args.account] if getattr(args, "account", None) else []),
                                           *(["--auto"] if getattr(args, "auto", False) else []),
                                           *(["--approver", str(args.approver)] if getattr(args, "approver", None) else []),
                                           args.tool, *args.command])]
    print(f"Fen run {run_id} ({backend}). Resume with: fen resume {run_id}",
          file=sys.stderr, flush=True)
    prefix = "Ctrl-b" if backend == "tmux" else "Ctrl-a"
    print(f"Detach with {prefix}, then d. Exiting the agent ends the run.",
          file=sys.stderr, flush=True)
    if backend == "tmux":
        # A single shell command protects literal arguments (including tmux's
        # own semicolon separator); exec keeps the controller as the pane job.
        invocation = tmux_attach_args("new-session", *(["-d"] if args.detach else []),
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
    # Multiplexer servers are per user; root asks the operator's.
    prefix = ["runuser", "-u", CFG["user"], "--"] if os.geteuid() == 0 and not MACOS and CFG else []
    if shutil.which("tmux"):
        result = subprocess.run([*prefix, *tmux_args("list-sessions", "-F",
                                          "#{session_name}|#{session_attached}")],
                                capture_output=True, text=True, env=env)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                name, attached = line.rsplit("|", 1)
                if name.startswith("fen-"):
                    sessions.append(dict(name=name, backend="tmux", target="=" + name,
                                         attached=attached != "0"))
    if "screen" in BACKENDS and shutil.which("screen"):
        result = subprocess.run([*prefix, "screen", "-ls"], capture_output=True, text=True, env=env)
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
    print(f"{'#':>3} {'SESSION':48} {'BACKEND':8} STATE")
    for number, session in enumerate(sessions, 1):
        state = "attached" if session["attached"] else "detached"
        print(f"{number:>3} {session['name']:48} {session['backend']:8} {state}")


def resume_session(name):
    sessions = list_sessions()
    if not name:
        show_sessions(sessions)
        if sessions:
            print("Resume with: fen resume NUMBER (or RUN_ID)")
        return 0
    if re.fullmatch(r"[0-9]+", name):
        number = int(name)
        if not 1 <= number <= len(sessions):
            raise ValueError("No session numbered " + name + "; use fen resume to list sessions")
        sessions = [sessions[number - 1]]
    else:
        sessions = [session for session in sessions
                    if name in (session["name"], session["name"].removeprefix("fen-"), session["target"])]
    if not sessions:
        raise ValueError("No matching active Fen session; use fen resume to list sessions")
    if len(sessions) != 1:
        raise ValueError("Multiple matching sessions; use fen resume to list them and choose a number")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("Resume requires an interactive terminal (use ssh -t for remote commands)")
    session = sessions[0]
    if session["backend"] == "tmux":
        invocation = tmux_attach_args("attach-session", "-d", "-t", session["target"])
    else:
        invocation = ["screen", "-d", "-r", session["target"]]
    # Detach a stale SSH client before attaching here. The server owns the job.
    return subprocess.run(invocation, env=session_env()).returncode


def operator_command(*args, **kw):
    prefix = [] if MACOS else ["runuser", "-u", CFG["user"], "--"]
    return command(*prefix, *args, env=session_env(), timeout=15, **kw)


def active_run(run_id):
    # Never interpret IDs as paths, multiplexer selectors, or container names.
    if isinstance(run_id, str):
        run_id = run_id.removeprefix("fen-")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Use the full run ID from fen ls")
    record = load(STATE / "registry.json", {}).get(run_id)
    if record is None:
        raise ValueError("Unknown active run: " + run_id)
    return record


def session_run(name):
    """Resolve a session number from fen resume, or a run ID, to a run ID."""
    if not re.fullmatch(r"[0-9]+", name):
        return name
    sessions = list_sessions()
    if not 1 <= int(name) <= len(sessions):
        raise ValueError("No session numbered " + name + "; use fen resume to list sessions")
    return sessions[int(name) - 1]["name"].removeprefix("fen-")


def browser_container(run_id, name="playwright"):
    record = active_run(run_id)
    if "mcp:" + name not in capabilities(record) or mcp_base(name, {"playwright"}) != "playwright":
        raise ValueError(f"This run has no {name} browser; grant one with fen patch -a mcp:{name} " + record["run_id"])
    if name != "playwright":
        return record["browsers"][name]["container"]
    return SHARED_BROWSER if record.get("shared_browser") else record["browser_container"]


def view_browser(session, port, name="playwright"):
    # Resolve once: numbers shift as sessions end, but reconnects need this run.
    run_id = session_run(session)
    vnc = runpy.run_path(str(ROOT / "scripts/vnc.py"))
    files = vnc["novnc"](browser_container(run_id, name))
    server, url = vnc["server"](files, lambda: vnc["bridge_command"](browser_container(run_id, name)), port)
    with server:
        print(url, flush=True)
        if MACOS:
            subprocess.run(["open", url])
        else:
            print(f"From another machine: ssh -L {server.server_address[1]}:127.0.0.1:"
                  f"{server.server_address[1]} this host, then open the URL there.", file=sys.stderr)
        print("Press Ctrl-C to stop.", file=sys.stderr, flush=True)
        server.serve_forever()


def forward_port(session, port, local_port):
    run_id = session_run(session)
    forward = runpy.run_path(str(ROOT / "scripts/forward.py"))
    container = active_run(run_id)["agent_container"]
    server = forward["server"](lambda: forward["bridge_command"](active_run(run_id)["agent_container"], port),
                               port if local_port is None else local_port)
    with server:
        local = server.server_address[1]
        print(f"http://localhost:{local} -> {container}:{port}", flush=True)
        if not MACOS:
            print(f"From another machine: ssh -L {local}:127.0.0.1:{local} this host.", file=sys.stderr)
        print("Press Ctrl-C to stop.", file=sys.stderr, flush=True)
        server.serve_forever()


def agent_list():
    registry = load(STATE / "registry.json", {})
    if not registry:
        return []
    # Query once; daemon errors must never masquerade as missing containers.
    try:
        output = command("docker", "container", "ls", "--all", "--filter", "label=fen.run",
                         "--format", "{{json .}}", capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as error:
        raise RuntimeError("Cannot list Fen containers: " + error.stderr.strip()) from None
    containers = {item["Names"]: item for item in (json.loads(line) for line in output.splitlines())}
    result = []
    for record in registry.values():
        container = containers.get(record["agent_container"])
        alive = launcher_alive(record)
        state = container["State"] if container else (
            record.get("phase", "starting") if alive else "stale")
        result.append({k: record.get(k) for k in
                       ("run_id", "tool", "workspace", "started", "backend", "manager", "mcps")} |
                      {"state": state, "launcher_alive": alive, "capabilities": capabilities(record)})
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
                chown(tmp, OPERATOR_UID)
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
                chown(path, OPERATOR_UID)
                chown(tmp, OPERATOR_UID)
                screen_command(name, "readbuf", path)
                screen_command(name, "paste", ".")
                # The job may exit on submission, so do not query afterwards.
                operator_command("screen", "-S", name, "-p", "0", "-X", "stuff", "\r", capture_output=True)


def launcher_alive(record):
    try:
        start = process_start(record["launcher_pid"])
        return (start is not None and record["boot_id"] == boot_id()
                and start == record.get("launcher_start"))
    except KeyError:
        return False


def kill_agent(run_id):
    record = active_run(run_id)
    run_id = record["run_id"]
    # Prevent a launcher still waiting for its browser from starting the agent
    # after containers were removed. The launcher owns cleanup on normal exit.

    if launcher_alive(record):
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
            if not launcher_alive(record):
                break
            time.sleep(0.1)
        if launcher_alive(record):
            raise RuntimeError("Launcher is still stopping; retry fen kill after it exits")
    # Also handle launchers which crashed before cleaning up.
    unregister(record)


def management_request(manager, request):
    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object")
    action = request.get("action")
    fields = {"action", "run_id", "lines"} if action == "read" else {"action", "run_id", "text"}
    if action not in ("read", "write") or set(request) - fields:
        raise ValueError("Manager access is limited to read and write")
    if action == "read":
        if request.get("run_id") is None:
            return agent_list()
        return read_agent(request["run_id"], request.get("lines", 200))
    write_agent(request.get("run_id"), request.get("text"))
    return {"delivered": True}


@contextmanager
def request_server(path, dispatch, uid=0, token=None):
    """Serve JSON requests on a Unix socket, or with a token on loopback TCP.

    The TCP form yields its port. It exists for macOS, where a relay inside
    Docker Desktop's VM forwards a container's socket to the host controller.
    """
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(30)
            if token is not None and not hmac.compare_digest(
                    self.rfile.readline(256).rstrip(b"\n"), token.encode()):
                return
            try:
                data = self.rfile.readline(MAX_INPUT * 2 + 1)
                if len(data) > MAX_INPUT * 2 or not data.endswith(b"\n"):
                    raise ValueError("Request too large or incomplete")
                result = dispatch(json.loads(data))
                response = {"ok": True, "result": result}
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                response = {"ok": False, "error": str(error)}
            try:
                self.wfile.write(json.dumps(response).encode() + b"\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

    # Serial requests bound resource usage and avoid concurrent input writes.
    if token is not None:
        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    else:
        server = socketserver.UnixStreamServer(str(path), Handler)
        chown(path, uid)
        path.chmod(0o600)
    with server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1] if token is not None else None
        finally:
            server.shutdown()
            thread.join(timeout=35)
            if token is None:
                path.unlink(missing_ok=True)


class VMRelay:
    """A socket relay inside Docker Desktop's VM, reachable by one run (macOS).

    It serves NAME in the run's socket volume, mounted at /run/fen-management
    in the agent. Removing the container closes every relayed connection.
    """

    def __init__(self, run_id, kind, name, upstream, network="none", mounts=(), token=None, before=None):
        self.container = "fen-" + kind + "-" + run_id
        relay = ["python3", "/app/socket_relay.py", "/sockets/" + name, upstream]
        if before:
            # Start a helper such as ssh-agent, then relay in front of it.
            relay = ["sh", "-c", before + ' && exec "$@"', "sh", *relay]
        command("docker", "run", "-d", "--rm", "--name", self.container, "--label", "fen.run=" + run_id,
                "--network", network, "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--cap-add", "CHOWN",
                "--security-opt", "no-new-privileges:true", "--pids-limit", "64", "--memory", "128m",
                *(["--env", "FEN_RELAY_TOKEN"] if token else []),
                *(arg for mount in mounts for arg in ("--volume", mount)),
                "--volume", socket_volume(run_id) + ":/sockets", "fen-vm:local", *relay,
                # The token stays out of the process list; docker reads it from its environment.
                env={**os.environ, "FEN_RELAY_TOKEN": token or ""}, stdout=subprocess.DEVNULL)
        end = time.monotonic() + 30
        while True:
            logs = subprocess.run(["docker", "logs", self.container], capture_output=True, text=True)
            if "ready" in logs.stdout:
                return
            container = inspect(self.container)
            if time.monotonic() > end or not container or not container["State"]["Running"]:
                self.close()
                raise RuntimeError("Relay did not start: " + self.container + " " + logs.stderr.strip())
            time.sleep(0.1)

    def close(self):
        subprocess.run(["docker", "rm", "-f", self.container],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def socket_volume(run_id):
    return "fen-sockets-" + run_id


@contextmanager
def management_server(record):
    if not record.get("manager"):
        yield
        return
    dispatch = lambda request: management_request(record, request)
    if MACOS:
        token = secrets.token_hex(32)
        with request_server(None, dispatch, token=token) as port:
            relay = VMRelay(record["run_id"], "manage", "fen.sock", f"tcp:host.docker.internal:{port}",
                            network="bridge", token=token)
            try:
                yield
            finally:
                relay.close()
        return
    path = STATE / "runs" / record["run_id"] / "management" / "fen.sock"
    with request_server(path, dispatch, uid=OPERATOR_UID):
        yield


APPROVAL_WAIT = 3600  # Seconds a permission request may wait for the approver; matches the hook timeout.
DECISION_FIELDS = {"behavior", "message", "updatedInput", "interrupt"}


def approver_decision(record, request):
    """Forward one PermissionRequest hook input to the run's approver and return a validated decision.

    Protocol: one JSON line each way on the approver's Unix socket. Fen adds the run identity; the approver
    answers {"behavior": "allow"|"deny", "message"?, "updatedInput"?, "interrupt"?}. Permission updates
    (rules, mode changes) are never passed back, so an approver can't switch a run to bypass mode.
    """
    if not isinstance(request, dict) or set(request) - {"tool_name", "tool_input", "mcp_server", "session_id", "cwd", "permission_mode"}:
        raise ValueError("Unexpected permission request fields")
    if not isinstance(request.get("tool_name"), str) or not isinstance(request.get("tool_input"), dict):
        raise ValueError("Permission request needs tool_name and tool_input")
    path = Path(record["approver"])
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid not in (OPERATOR_UID, 0):
        raise ValueError("Approver socket is missing or not owned by the operator")
    message = {"type": "permission_request", "run_id": record["run_id"], "account": record.get("account"),
               "workspace": record["workspace"], **request}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(APPROVAL_WAIT)
        connection.connect(str(path))
        with connection.makefile("rwb") as stream:
            stream.write(json.dumps(message).encode() + b"\n")
            stream.flush()
            data = stream.readline(MAX_INPUT * 2 + 1)
    decision = json.loads(data)
    if not isinstance(decision, dict) or set(decision) - DECISION_FIELDS or decision.get("behavior") not in ("allow", "deny"):
        raise ValueError("Invalid approver decision")
    if decision["behavior"] == "allow":
        decision.pop("message", None); decision.pop("interrupt", None)
        if "updatedInput" in decision and not isinstance(decision["updatedInput"], dict):
            raise ValueError("Invalid approver decision")
    else:
        decision.pop("updatedInput", None)
        if not isinstance(decision.get("message", ""), str) or not isinstance(decision.get("interrupt", False), bool):
            raise ValueError("Invalid approver decision")
    return decision


@contextmanager
def approval_server(record):
    # Per-run socket for the agent's PermissionRequest hook (images/permission.py). Unlike request_server it
    # answers concurrently and waits as long as the approver does.
    if not record.get("approver"):
        yield
        return

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(APPROVAL_WAIT + 30)
            try:
                data = self.rfile.readline(MAX_INPUT * 2 + 1)
                if len(data) > MAX_INPUT * 2 or not data.endswith(b"\n"):
                    raise ValueError("Request too large or incomplete")
                response = {"ok": True, "result": approver_decision(record, json.loads(data))}
            except (ValueError, OSError) as error:
                # The hook turns this into a denial; Claude sees the reason.
                response = {"ok": False, "error": "Approver unavailable: " + str(error)[:200]}
            try:
                self.wfile.write(json.dumps(response).encode() + b"\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

    # The agent's hook uses the first socket; the gateway uses the second to confirm MCP tools listed in a
    # route's confirm_tools (gateway/gateway.py) before forwarding them, so the agent can't skip it.
    paths = [STATE / "runs" / record["run_id"] / "approval" / "fen.sock",
             STATE / "approvals" / (record["run_id"] + ".sock")]
    servers = []
    try:
        for path in paths:
            path.unlink(missing_ok=True)
            server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
            server.daemon_threads = True
            servers.append((server, path))
            chown(path, OPERATOR_UID if path == paths[0] else 1000)
            path.chmod(0o600)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        yield
    finally:
        for server, path in servers:
            server.shutdown()
            server.server_close()
            path.unlink(missing_ok=True)


def github_token():
    try:
        token = operator_command("gh", "auth", "token", "--hostname", "github.com",
                                 capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError("GitHub credentials unavailable; run gh auth login --hostname github.com as " + CFG["user"]) from None
    if not token or any(char.isspace() for char in token):
        raise ValueError("GitHub CLI did not return a valid token")
    return token


def prepare_capabilities(selected):
    if "docker" in selected and MACOS:
        if subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=30).returncode != 0:
            raise ValueError("Docker Desktop is unavailable")
    elif "docker" in selected:
        if not DOCKER_SOCKET.exists() or not stat.S_ISSOCK(DOCKER_SOCKET.stat().st_mode):
            raise ValueError("Docker socket is unavailable: " + str(DOCKER_SOCKET))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(DOCKER_SOCKET))
    return github_token() if "github" in selected else None


def ssh_key():
    """Fen's SSH key. It stays on the host; runs use it only through their ssh-agent."""
    key = private_dir("ssh") / "id_ed25519"
    if not key.exists():
        command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "fen@" + socket.gethostname(),
                "-f", key, stdout=subprocess.DEVNULL)
    return key


def known_host_lines(hosts):
    """Lines of Fen's known_hosts naming any of these hosts. Hashed entries never match."""
    path = STATE / "ssh/known_hosts"
    wanted, lines = set(hosts), []
    for line in (path.read_text().splitlines() if path.exists() else []):
        fields = line.split()
        if fields and fields[0].startswith("@"):
            fields = fields[1:]  # @cert-authority / @revoked markers
        if len(fields) >= 3 and not fields[0].startswith("#") and wanted & set(fields[0].lower().split(",")):
            lines.append(line)
    return lines


DEFAULT_IDENTITIES = {"~/.ssh/id_" + name for name in ("rsa", "ecdsa", "ecdsa_sk", "ed25519", "ed25519_sk", "xmss", "dsa")}


def known_hosts_name(host, port):
    return host if port == 22 else f"[{host}]:{port}"


def public_ssh_host(host, port):
    try:
        answers = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        raise ValueError("Cannot resolve SSH host " + host) from None
    blocked = [ipaddress.ip_network(network) for network in CFG.get("blocked_networks", [])]
    for answer in answers:
        address = ipaddress.ip_address(answer[4][0])
        if (not address.is_global and not any(address in network for network in ssh_networks())) or \
                any(address in network for network in blocked):
            raise ValueError(host + " resolves to a non-public address; the gateway cannot reach it")


def ssh_networks():
    """Private ranges the operator lets SSH reach, such as a tailnet."""
    return [ipaddress.ip_network(network) for network in (CFG.get("ssh_networks") or "").split(",") if network]


def check_ssh_networks(value):
    """Refuse ranges that would expose loopback, link-local metadata, Fen's own networks or blocked networks."""
    forbidden = [ipaddress.ip_network(network) for network in (
        "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/3",
        CFG["prefix"] + ".0/24", CFG["egress_prefix"] + ".0/24", *CFG.get("blocked_networks", []))]
    networks = []
    for item in filter(None, (part.strip() for part in value.split(","))):
        try:
            network = ipaddress.IPv4Network(item)
        except ValueError:
            raise ValueError(f"ssh_networks: {item} is not an IPv4 network such as 100.64.0.0/10") from None
        clash = next((other for other in forbidden if network.overlaps(other)), None)
        if clash:
            raise ValueError(f"ssh_networks: {network} overlaps {clash}, which SSH must not reach")
        networks.append(str(network))
    return ",".join(networks)


def resolve_ssh(alias):
    """Connect the way the operator's own `ssh ALIAS` would: ~/.ssh/config, as applied by ssh -G."""
    try:
        output = operator_command("ssh", "-G", alias, capture_output=True, text=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Cannot read the SSH configuration for " + alias) from None
    options = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        options.setdefault(key.lower(), []).append(value)
    option = lambda key: options.get(key, [""])[0]
    if option("proxyjump") not in ("", "none") or option("proxycommand") not in ("", "none"):
        raise ValueError(alias + " uses ProxyJump or ProxyCommand, which Fen does not support")
    host, port = option("hostname").lower().rstrip("."), int(option("port") or 22)
    if not SSH_HOST.fullmatch(host) or not 0 < port < 65536:
        raise ValueError(f"{alias} resolves to an unsupported address: {host}:{port}")
    public_ssh_host(host, port)
    home = CFG.get("home", str(Path.home()))
    expand = lambda path: home + path[1:] if path.startswith("~/") else path
    keys, public = [], []
    for configured in options.get("identityfile", []):
        path = Path(expand(configured))
        if not path.is_file():
            continue
        derived = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(path)], capture_output=True, text=True)
        if derived.returncode:
            if configured in DEFAULT_IDENTITIES:
                continue
            raise ValueError(f"{path} is passphrase-protected, so Fen cannot load it unattended. Use an unencrypted "
                             f"key for {alias}, or add Fen's key (fen ssh-key) to the host instead")
        keys.append(str(path))
        public.append(" ".join(derived.stdout.split()[:2]))
    grant = {"host": host, "port": port, "user": option("user"), "keys": keys, "public_keys": public}
    known = [expand(path) for value in options.get("userknownhostsfile", []) for path in value.split()]
    pin_host_keys(grant, known, option("hostkeyalias"))
    return grant


def ssh_grants(selected, current, refresh=()):
    """Resolved ssh:NAME grants. Earlier resolutions are kept unless NAME is in refresh (added again)."""
    return {alias: current[alias] if alias in current and alias not in refresh else resolve_ssh(alias)
            for alias in ssh_aliases(selected)}


def pin_host_keys(grant, known_files, key_alias=""):
    """Pin a host's keys on first grant, from the operator's known_hosts or else by scanning.

    Later runs reuse the pinned keys, so a changed host key fails the connection.
    """
    ssh_key()
    path, name = STATE / "ssh/known_hosts", known_hosts_name(grant["host"], grant["port"])
    with (STATE / "ssh/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if known_host_lines([name]):
            return
        lines = []
        for lookup in filter(None, (key_alias, name)):
            for known in known_files:
                if Path(known).is_file():
                    found = subprocess.run(["ssh-keygen", "-F", lookup, "-f", known], capture_output=True, text=True).stdout
                    # Entries may be hashed; rewrite them under the name agents connect with.
                    lines += [name + " " + " ".join(line.split()[1:3]) for line in found.splitlines()
                              if line and not line.startswith(("#", "@"))]
        if not lines:
            scan = subprocess.run(["ssh-keyscan", "-T", "10", "-p", str(grant["port"]), grant["host"]],
                                  capture_output=True, text=True).stdout
            lines = [line for line in scan.splitlines() if line.split()[:1] == [name]]
        if not lines:
            raise ValueError(f"Could not read SSH host keys for {name}; add them to {path} yourself")
        atomic(path, (path.read_text() if path.exists() else "") + "".join(line + "\n" for line in dict.fromkeys(lines)), 0o644)


def ssh_key_file(public):
    return "ssh-key-" + hashlib.sha256(public.encode()).hexdigest()[:16] + ".pub"


def ssh_client_config(grants, anywhere=False):
    """Each granted name connects as the operator's ssh would, offering only its own keys and Fen's.

    With the ssh capability (anywhere), other hosts use the agent's own keys
    and trust host keys on first use, remembered in the shared home.
    """
    if not grants and not anywhere:
        return ""
    fen = " ".join(ssh_key().with_suffix(".pub").read_text().split()[:2])
    blocks = []
    for alias, grant in sorted(grants.items()):
        lines = ["Host " + alias, "    HostName " + grant["host"], "    Port " + str(grant["port"])]
        if grant["user"]:
            lines.append("    User " + grant["user"])
        lines += ["    IdentityFile /run/fen/" + ssh_key_file(key) for key in [*grant["public_keys"], fen]]
        lines.append("    IdentitiesOnly yes")
        blocks.append("\n".join(lines) + "\n")
    if anywhere:
        blocks.append("Host *\n    UserKnownHostsFile ~/.ssh/known_hosts /run/fen/known_hosts\n"
                      "    StrictHostKeyChecking accept-new\n")
    return "\n".join(blocks)


def open_ssh_ports(ports):
    """Let the gateway reach these SSH ports. The gateway still checks each run's host and port."""
    if not ports:
        return
    rule = "add element inet fen ssh_ports { " + ", ".join(map(str, sorted(ports, key=str))) + " }\n"
    if MACOS:
        vm_nft("-f", "-", input=rule.encode(), stdout=subprocess.DEVNULL)
    else:
        command("nft", "-f", "-", input=rule.encode(), stdout=subprocess.DEVNULL)


def write_client_config(record):
    directory = STATE / "runs" / record["run_id"] / "config"
    token = (STATE / "secrets/agents" / record["run_id"]).read_text().strip()
    catalog = custom_mcps()
    # Removing a catalog entry affects future grants. Existing runs retain
    # their snapshot until the operator drops that capability explicitly.
    definitions = {**load(directory.parent / 'custom-mcps.json', {}), **catalog}
    # Instances copy the current definition; a snapshot covers one removed from the catalog.
    bases = {name: mcp_base(name, set(MCP_NAMES) | set(catalog)) for name in record['mcps']}
    missing = set(bases.values()) - set(MCP_NAMES) - set(definitions)
    if missing:
        raise ValueError('MCP definition missing; restore it or drop its capability: ' + ', '.join(sorted(missing)))
    custom = {name: definitions[bases[name]] for name in record["mcps"] if bases[name] in definitions}
    # The complete snapshot stays outside agent mounts. Only stdio definitions
    # need to enter the agent; remote headers remain with the gateway.
    atomic(directory.parent / "custom-mcps.json", custom)
    local = {name: entry for name, entry in custom.items() if entry['type'] == 'stdio'}
    atomic(directory / "client.json", {"token": token, "mcps": record["mcps"], "servers": local,
           "capabilities": capabilities(record), "manager": record.get("manager", False),
           "auto": record.get("auto", False)}, 0o644)
    # Lets an agent see which Fen build it runs under (cat /run/fen/version.json).
    atomic(directory / "version.json", agent_version(), 0o644)
    grants = record.get("ssh", {})
    atomic(directory / "known_hosts", "".join(line + "\n" for line in known_host_lines(
        [known_hosts_name(grant["host"], grant["port"]) for grant in grants.values()])), 0o644)
    anywhere = "ssh" in capabilities(record)
    atomic(directory / "ssh_config", ssh_client_config(grants, anywhere), 0o644)
    if grants or anywhere:
        for key in {key for grant in grants.values() for key in grant["public_keys"]} | {
                " ".join(ssh_key().with_suffix(".pub").read_text().split()[:2])}:
            atomic(directory / ssh_key_file(key), key + "\n", 0o644)
    adapter = {"command": "python3", "args": ["/usr/local/lib/fen/mcp.py"]}
    servers = {"fen": adapter}
    if record.get('manager'):
        servers['fen_agents'] = {**adapter, 'args': [*adapter['args'], '--manage']}
    toml_servers = {name: {**entry, 'enabled': True} for name, entry in servers.items()}
    for name in sorted(set(MCP_NAMES) | set(catalog) | set(record['mcps'])):
        enabled = name in record['mcps']
        if name in local:
            entry = {"command": "python3", "args": ["/usr/local/lib/fen/mcp_stdio.py", name]}
            codex = entry
        else:
            # The bridge reaches the gateway route and saves large results to files.
            entry = {"command": "python3", "args": ["/usr/local/lib/fen/mcp_http.py", name]}
            codex = entry
        if enabled:
            servers[name] = entry
        toml_servers[name] = {**codex, 'enabled': enabled}
    atomic(directory / "mcp.json", {"mcpServers": servers}, 0o644)
    toml = []
    for name, entry in toml_servers.items():
        toml.append('[mcp_servers.' + json.dumps(name) + ']')
        for key, value in entry.items():
            if isinstance(value, dict):
                value = '{' + ', '.join(json.dumps(k) + '=' + json.dumps(v) for k, v in value.items()) + '}'
            else:
                value = json.dumps(value)
            toml.append(key + ' = ' + value)
        toml.append('')
    atomic(directory / "mcp.toml", "\n".join(toml) + "\n", 0o644)
    # OpenCode loads this through OPENCODE_CONFIG (images/entrypoint.py), over its shared global config.
    # The container is the boundary, so every permission is allowed, like the other agents' skip flags.
    opencode = {"autoupdate": False, "permission": "allow",
                "mcp": {name: {"type": "local", "command": [entry["command"], *entry["args"]], "enabled": entry["enabled"]}
                        for name, entry in toml_servers.items()}}
    if record.get('manager'):
        opencode["instructions"] = ["/usr/local/share/fen-manager.txt"]
    atomic(directory / "opencode.json", opencode, 0o644)


def docker_relay(record):
    if MACOS:
        return VMRelay(record["run_id"], "docker", "docker.sock", "unix:" + str(DOCKER_SOCKET),
                       mounts=[f"{DOCKER_SOCKET}:{DOCKER_SOCKET}"])
    Relay = runpy.run_path(str(ROOT / "scripts/socket_relay.py"))["Relay"]
    return Relay(STATE / "runs" / record["run_id"] / "config/docker.sock", DOCKER_SOCKET, uid=OPERATOR_UID)


def ssh_agent_keys(grants):
    """Fen's key, plus the keys the operator's ssh config names for each granted host."""
    return (str(ssh_key()), *sorted({key for grant in grants.values() for key in grant["keys"]}))


class SSHAgent:
    """A run's own ssh-agent, reached through a revocable relay.

    Private keys never enter the container. Closing the relay ends every
    connection to the agent; the network still limits keys to granted hosts.
    On macOS the agent runs in a helper container inside Docker Desktop's VM.
    """

    def __init__(self, record):
        self.keys, self.relay, self.process = (), None, None
        if MACOS:
            self.relay = VMRelay(record["run_id"], "ssh", "ssh-agent.sock", "unix:/tmp/agent.sock",
                                 before="ssh-agent -a /tmp/agent.sock >/dev/null")
            return
        directory = STATE / "runs" / record["run_id"]
        self.path = directory / "ssh-agent.sock"
        self.path.unlink(missing_ok=True)
        self.process = subprocess.Popen(["ssh-agent", "-D", "-a", str(self.path)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            end = time.monotonic() + 10
            while not self.path.exists():
                if self.process.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("ssh-agent did not start")
                time.sleep(0.05)
            Relay = runpy.run_path(str(ROOT / "scripts/socket_relay.py"))["Relay"]
            self.relay = Relay(directory / "config/ssh-agent.sock", self.path, uid=OPERATOR_UID)
        except BaseException:
            self.close()
            raise

    def ssh_add(self, *args, key=None):
        if MACOS:
            command("docker", "exec", "-i", "-e", "SSH_AUTH_SOCK=/tmp/agent.sock", self.relay.container,
                    "ssh-add", "-q", *args, input=key, stdout=subprocess.DEVNULL)
        else:
            command("ssh-add", "-q", *args, input=key, env={**os.environ, "SSH_AUTH_SOCK": str(self.path)},
                    stdout=subprocess.DEVNULL)

    def load(self, keys):
        """Hold exactly these private keys, read on the host and passed over stdin."""
        if keys == self.keys:
            return
        self.ssh_add("-D")
        self.keys = ()
        for key in keys:
            self.ssh_add("-", key=Path(key).read_bytes())
        self.keys = keys

    def close(self):
        if self.relay:
            self.relay.close()
        if self.process:
            self.process.terminate()
            self.process.wait()
            self.path.unlink(missing_ok=True)


class Browser:
    """A run's browser container, present only while Playwright is granted."""

    def __init__(self, record, container=None, ip=None):
        self.container = container or record["browser_container"]
        # The browser mounts no workspace; the path only satisfies Compose interpolation.
        compose("run", "--rm", "-d", "--no-deps", "--name", self.container,
                "--label", "fen.run=" + record["run_id"], "browser",
                env=runtime_env(record, record["workspace"]) | ({"FEN_BROWSER_IP": ip} if ip else {}),
                stdout=subprocess.DEVNULL)
        try:
            wait_healthy(self.container)
        except BaseException:
            self.close()
            raise

    def close(self):
        subprocess.run(["docker", "rm", "-f", self.container],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reserve_browser(record, name):
    """Reserve an address for a playwright_N browser; .192-.254 are shared by every run."""
    with locked():
        registry = load(STATE / "registry.json", {})
        current = registry.get(record["run_id"])
        if current is None:
            raise ValueError("Run is no longer active")
        browsers = current.setdefault("browsers", {})
        if name not in browsers:
            used = {entry["ip"] for run in registry.values() for entry in run.get("browsers", {}).values()}
            ip = next((ip for ip in (CFG["prefix"] + "." + str(n) for n in range(192, 255)) if ip not in used), None)
            if ip is None:
                raise ValueError("Every extra browser address is in use; drop playwright_N from other runs")
            browsers[name] = {"ip": ip, "container": record["browser_container"] + "-" + name}
            atomic(STATE / "registry.json", registry)
            atomic(STATE / "runs" / record["run_id"] / "run.json", current)
        record["browsers"] = browsers
        return browsers[name]


def release_browser(record, name):
    with locked():
        registry = load(STATE / "registry.json", {})
        current = registry.get(record["run_id"])
        if current is not None and current.get("browsers", {}).pop(name, None):
            atomic(STATE / "registry.json", registry)
            atomic(STATE / "runs" / record["run_id"] / "run.json", current)
            render_registry()
        record.get("browsers", {}).pop(name, None)


class ExtraBrowser:
    """A playwright_N browser, holding its address only while it runs."""

    def __init__(self, record, name):
        self.record, self.name = record, name
        entry = reserve_browser(record, name)
        try:
            self.browser = Browser(record, entry["container"], entry["ip"])
        except BaseException:
            release_browser(record, name)
            raise

    def close(self):
        self.browser.close()
        release_browser(self.record, self.name)


def shared_browser_ip():
    return CFG["prefix"] + ".5"


def browser_ip(record):
    return shared_browser_ip() if record.get("shared_browser") else record["browser_ip"]


@contextmanager
def shared_browser_users():
    """Serialize starting and stopping the shared browser around its user list."""
    with (STATE / ".shared-browser.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Runs that ended without releasing (crashed launchers) drop out here.
        registry = load(STATE / "registry.json", {})
        users = {run for run in load(STATE / "shared-browser.json", []) if run in registry}
        yield users
        atomic(STATE / "shared-browser.json", sorted(users))


class SharedBrowser:
    """The browser shared by share_browser runs; it stops with its last user."""

    def __init__(self, record):
        self.run_id = record["run_id"]
        with shared_browser_users() as users:
            container = inspect(SHARED_BROWSER)
            if not (container and container["State"]["Running"]):
                stop_shared_browser()
                compose("run", "--rm", "-d", "--no-deps", "--name", SHARED_BROWSER,
                        "--label", "fen.browser=shared", "browser",
                        env=runtime_env(record, record["workspace"]) | {
                            "FEN_RUN_ID": "shared-browser", "FEN_BROWSER_IP": shared_browser_ip(),
                            "FEN_SHARED_BROWSER": "1"},
                        stdout=subprocess.DEVNULL)
            try:
                wait_healthy(SHARED_BROWSER)
            except BaseException:
                if not users:
                    stop_shared_browser()
                raise
            users.add(self.run_id)

    def close(self):
        release_shared_browser(self.run_id)


def stop_shared_browser():
    subprocess.run(["docker", "rm", "-f", SHARED_BROWSER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def release_shared_browser(run_id):
    with shared_browser_users() as users:
        users.discard(run_id)
        if not users:
            stop_shared_browser()


@contextmanager
def capability_server(record, token=None, grants=None):
    directory = STATE / "runs" / record["run_id"]
    relay = agent = None
    browsers = {}  # MCP name -> browser handle

    def apply(selected, credential, grants):
        nonlocal relay, agent
        old = capabilities(record)
        created = created_agent = None
        started = {}
        held = agent.keys if agent else ()
        try:
            if "docker" in selected and relay is None:
                created = docker_relay(record)
            if "ssh" in selected:
                open_ssh_ports({"1-65535"})
            if grants or "ssh" in selected:
                open_ssh_ports({grant["port"] for grant in grants.values()} - {22})
                if agent is None:
                    created_agent = SSHAgent(record)
                (created_agent or agent).load(ssh_agent_keys(grants))
            for name in selected:
                if name in browsers or capability_base(name, {"playwright"}) != "mcp:playwright":
                    continue
                if name == "mcp:playwright":
                    started[name] = (SharedBrowser if record.get("shared_browser") else Browser)(record)
                else:
                    started[name] = ExtraBrowser(record, name[4:])
            with locked():
                registry = load(STATE / "registry.json", {})
                current = registry.get(record["run_id"])
                if current is None:
                    raise ValueError("Run is no longer active")
                updated = {**current, "capabilities": selected, "ssh": grants,
                           "mcps": [name[4:] for name in selected if name.startswith("mcp:")]}
                paths = [STATE / "registry.json", STATE / "config/gateway.json", directory / "run.json", directory / "custom-mcps.json",
                         *(directory / "config" / name for name in
                           ("client.json", "mcp.json", "mcp.toml", "github-token", "known_hosts", "ssh_config"))]
                previous = {path: (path.read_text(), path.stat().st_mode & 0o777, path.stat().st_uid)
                            if path.exists() else None for path in paths}
                try:
                    if credential is not None:
                        atomic(directory / "config/github-token", credential + "\n", uid=OPERATOR_UID)
                    else:
                        (directory / "config/github-token").unlink(missing_ok=True)
                    registry[record["run_id"]] = updated
                    atomic(STATE / "registry.json", registry)
                    write_client_config(updated)
                    render_registry()
                    atomic(directory / "run.json", updated)
                except BaseException:
                    for path, content in previous.items():
                        if content is None:
                            path.unlink(missing_ok=True)
                        else:
                            atomic(path, *content)
                    raise
                record.update(updated)
            if created:
                relay = created
            if created_agent:
                agent, created_agent = created_agent, None
            browsers.update(started)
            started = {}
            if "docker" not in selected and relay:
                relay.close()
                relay = None
            if not grants and "ssh" not in selected and agent:
                agent.close()
                agent = None
            for name in [name for name in browsers if name not in selected]:
                browsers.pop(name).close()
        except BaseException:
            for handle in (created, created_agent, *started.values()):
                if handle:
                    handle.close()
            if agent and agent.keys != held:
                agent.load(held)
            raise
        return {"run_id": record["run_id"], "capabilities": selected, "changed": selected != old}

    def dispatch(request):
        if not isinstance(request, dict) or request.get("action") != "patch":
            raise ValueError("Expected a capability patch")
        allowed = None
        if request.get("manager_id"):
            manager = active_run(request["manager_id"])
            if not manager.get("manager"):
                raise ValueError("Management access is required")
            allowed = capabilities(manager)
        changes = request.get("changes", [])
        selected = select_capabilities(changes, capabilities(record), allowed)
        additions = {name for action, name in changes if action == "add"}
        checking = [name for name in selected if name not in capabilities(record) or name in additions]
        credential = prepare_capabilities(checking)
        if "github" in selected and "github" not in checking:
            credential = (directory / "config/github-token").read_text().strip()
        grants = ssh_grants(selected, record.get("ssh", {}), {ssh_alias(name) for name in additions})
        return apply(selected, credential, grants)

    try:
        apply(capabilities(record), token,
              ssh_grants(capabilities(record), record.get("ssh", {})) if grants is None else grants)
        with request_server(directory / "control.sock", dispatch):
            yield
    finally:
        for handle in (relay, agent, *browsers.values()):
            if handle:
                handle.close()
        (directory / "config/github-token").unlink(missing_ok=True)


def patch_agent(run_id, changes, manager_id=None):
    if not changes:
        raise ValueError("Specify --add/-a or --drop/-d")
    record = active_run(run_id)
    if not record.get("live_capabilities"):
        raise ValueError("This run predates live capabilities; start a new run after fen update")
    path = STATE / "runs" / record["run_id"] / "control.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        try:
            connection.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            raise ValueError("Run controller is not ready or has stopped; check fen ls") from None
        with connection.makefile("rwb") as stream:
            stream.write(json.dumps({"action": "patch", "changes": changes, "manager_id": manager_id}).encode() + b"\n")
            stream.flush()
            response = json.loads(stream.readline(MAX_INPUT))
    if not response["ok"]:
        raise ValueError(response["error"])
    return response["result"]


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
            chown(tmp, uid)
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
    overlay = ["-f", str(ROOT / "compose.macos.yaml")] if MACOS else []
    return ["docker", "compose", "--project-directory", str(ROOT), "-p", "fen",
            "--env-file", str(ROOT / ".env"), "-f", str(ROOT / "compose.yaml"), *overlay, *map(str, args)]


def compose(*args, **kw):
    return command(*compose_args(*args), **kw)


AGENT_CLIS = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code", "opencode": "opencode-ai"}


def latest_cli_versions():
    """Build arguments naming the newest published agent CLIs; Compose's pinned defaults cover any lookup that fails."""
    env = {}
    for tool, package in AGENT_CLIS.items():
        if not installed(tool):
            continue
        try:
            with urllib.request.urlopen(f"https://registry.npmjs.org/{package}/latest", timeout=15) as response:
                version = json.load(response)["version"]
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.+-]*", version):
                raise ValueError("unexpected version " + repr(version))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Could not look up the latest {package}; building the pinned version ({error})", file=sys.stderr)
            continue
        print(f"Building {tool} with {package}@{version}", flush=True)
        env[f"FEN_{tool.upper()}_VERSION"] = version
    return env


def runtime_env(record, workspace):
    # Avoid caller environment overriding Compose bindings.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FEN_", "COMPOSE_", "DOCKER_"))}
    env.update(FEN_RUN_ID=record["run_id"], FEN_RUN_DIR=str(STATE / "runs" / record["run_id"]),
               FEN_HOME=CFG["home"], FEN_WORKSPACE=str(workspace),
               FEN_AGENT_IP=record["agent_ip"], FEN_BROWSER_IP=record["browser_ip"],
               FEN_TERM=agent_term(), **claude_login_env(record.get("account")))
    return env


ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# Credentials and account settings stay in the account's own directory; every other ~/.claude entry is a symlink to
# the shared login directory, mounted at this path, so memory, transcripts, settings and skills are shared.
SHARED_CLAUDE = "/home/claude/.claude-shared"


def account_dir(account):
    if not ACCOUNT.fullmatch(account or ""):
        raise ValueError("Account names use letters, digits, '.', '_' or '-' (at most 64)")
    return Path(CFG["home"]) / ".fen-accounts" / account


def claude_login_env(account):
    home = Path(CFG["home"])
    base = account_dir(account) if account else home
    return dict(FEN_CLAUDE_DIR=str(base / ".claude-docker"), FEN_CLAUDE_JSON=str(base / ".claude-docker.json"))


def agent_term():
    # Agent images only ship ncurses-base terminfo; Docker would otherwise use "xterm".
    term = os.environ.get("TERM", "")
    return term if re.fullmatch(r"(tmux|screen|xterm)(-256color)?|linux|dumb", term) else "xterm-256color"


def installed(name):
    # Existing hosts predate component selection and have all integrations available.
    return "components" not in CFG or name in CFG["components"]


def require_component(name):
    if not installed(name):
        raise ValueError(f"{name} is not installed. Select it with fen update --select.")


def build_services():
    services = ["gateway", *[name for name in CATALOG["AGENTS"] if installed(name)]]
    if MACOS:
        services.append("vm")
    for name, item in INTEGRATIONS.items():
        if not installed(name) or "service" not in item:
            continue
        if name == "slack" and not CFG.get("slack_mcp_source"):
            continue
        services.append(item["service"])
    return services


def enabled_mcps():
    names = []
    for name, item in INTEGRATIONS.items():
        if not installed(name):
            continue
        if "credential" in item and not (STATE / item["credential"]).is_file():
            continue
        if name == "slack" and not CFG.get("slack_mcp_source"):
            continue
        if name == "slack_user" and not slack_workspaces():
            continue
        names.append(name)
    return names


def local_services():
    return {name: item for name, item in INTEGRATIONS.items() if installed(name) and "address" in item}


def integration_routes():
    clients, routes = {}, {}
    for name, item in local_services().items():
        host = f"{CFG['prefix']}.{item['address']}"
        clients[host] = {"name": name, "role": "service", "domains": item["domains"]}
        route = {"host": host, "port": 8443, "scheme": "https", "path": "/mcp",
                 "internal": True, "secret": item["service"] + "-mcp-key"}
        # Write approvals remain mandatory regardless of the component selection.
        if name == "gmail":
            route["confirm_tools"] = ["drive_trash_file", "drive_trash_files"]
        elif name == "missive":
            route["confirm_tools"] = ["create_shared_labels"]
        elif name == "slack":
            route["confirm_tools"] = SLACK_WRITE_TOOLS
        elif name == "slack_user":
            clients[host].update(reads=SLACK_USER_READS, drafts=CFG.get("slack_user_drafts") is True,
                                 uploads=CFG.get("slack_user_uploads") is True)
        routes[name] = route
    for name, item in INTEGRATIONS.items():
        if installed(name) and "host" in item:
            routes[name] = {"host": item["host"], "port": 443, "scheme": "https", "path": "/mcp"}
            if "credential" in item:
                routes[name]["secret"] = Path(item["credential"]).name
    return clients, routes


def render_registry():
    clients, mcps = integration_routes()
    shared = False
    for record in load(STATE / "registry.json", {}).values():
        common = {k: record[k] for k in ("run_id", "tool")}
        common["name"] = record["run_id"]
        routes = {}
        custom = load(STATE / 'runs' / record['run_id'] / 'custom-mcps.json', {})
        for name, entry in custom.items():
            if entry['type'] == 'http':
                url = urlsplit(entry['url'])
                routes[name] = {'host': url.hostname, 'port': url.port or (443 if url.scheme == 'https' else 80),
                                'scheme': url.scheme, 'path': (url.path or '/') + ('?' + url.query if url.query else ''),
                                'headers': entry.get('headers', {})}
        extra = record.get("browsers", {})
        clients[record["agent_ip"]] = {**common, "role": "agent",
                                       "browsers": {"playwright": browser_ip(record),
                                                    **{name: entry["ip"] for name, entry in extra.items()}},
                                       "instances": {name: base for name in record["mcps"]
                                                     if (base := mcp_base(name, MCP_NAMES)) != name},
                                       "mcps": record["mcps"], "custom_mcps": routes,
                                       "ssh": sorted({f"{grant['host']}:{grant['port']}"
                                                      for grant in record.get("ssh", {}).values()}),
                                       "ssh_any": "ssh" in capabilities(record)}
        for entry in extra.values():
            clients[entry["ip"]] = {**common, "role": "browser"}
        if record.get("shared_browser"):
            shared = True
        else:
            clients[record["browser_ip"]] = {**common, "role": "browser"}
    if shared:
        # Its traffic belongs to no single run; fen block shared-browser stops it.
        clients[shared_browser_ip()] = {"run_id": "shared-browser", "tool": "browser",
                                        "name": "shared-browser", "role": "browser"}
    atomic(STATE / "config/gateway.json", {
        "clients": clients, "blocked_networks": CFG["blocked_networks"],
        "ssh_networks": [str(network) for network in ssh_networks()],
        "mcps": mcps,
    }, 0o644)


def firewall_text():
    prefix, ext = CFG["prefix"], CFG["egress_prefix"]
    blocked = ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
               "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16",
               "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3"]
    blocked += CFG["blocked_networks"]
    # SSH ports of current grants; open_ssh_ports adds new ones without a reload.
    # The ssh capability (any host) opens every port; the gateway still checks each run.
    records = load(STATE / "registry.json", {}).values()
    ssh_ports = ["1-65535"] if any("ssh" in capabilities(record) for record in records) else sorted(
        {22} | {grant["port"] for record in records for grant in record.get("ssh", {}).values()})
    # Operator-chosen private ranges (such as a tailnet) that SSH alone may reach.
    reachable = ", ".join(map(str, ssh_networks()))
    ssh_private = (f'\n  iifname "br-fen-out" ip saddr {ext}.2 ip daddr {{ {reachable} }} tcp dport @ssh_ports accept'
                   if reachable else "")
    if MACOS:
        # Docker Desktop's kernel has no bridge connection tracking. Admit
        # replies statelessly: agents and browsers lack NET_RAW and cannot
        # spoof the trusted gateway and service source addresses.
        replies = f"""ip saddr {prefix}.2 tcp sport {{ 8080,8081,8082 }} accept
  ip saddr {{ {prefix}.3,{prefix}.4,{prefix}.6,{prefix}.7 }} ip daddr {prefix}.2 tcp sport 8443 accept
  ip saddr {{ {prefix}.5,{prefix}.128-{prefix}.254 }} ip daddr {prefix}.2 tcp sport 8931 accept"""
    else:
        replies = "ct state established,related accept"
    return f"""add table inet fen
delete table inet fen
table inet fen {{
 set private4 {{ type ipv4_addr; flags interval; auto-merge; elements = {{ {", ".join(blocked)} }} }}
 set ssh_ports {{ type inet_service; flags interval; auto-merge; elements = {{ {", ".join(map(str, ssh_ports))} }} }}
 chain input {{ type filter hook input priority -20; policy accept;
  iifname {{ "br-fen", "br-fen-out" }} ct state established,related accept
  iifname {{ "br-fen", "br-fen-out" }} counter drop
 }}
 chain forward {{ type filter hook forward priority -20; policy accept;
  iifname {{ "br-fen", "br-fen-out" }} meta nfproto ipv6 counter drop
  iifname "br-fen" oifname != "br-fen" counter drop{ssh_private}
  iifname "br-fen-out" ip saddr {ext}.2 ip daddr @private4 counter drop
  iifname "br-fen-out" ip saddr {ext}.2 tcp dport {{ 80,443 }} accept
  iifname "br-fen-out" ip saddr {ext}.2 tcp dport @ssh_ports accept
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
  {replies}
  ip daddr {prefix}.2 tcp dport {{ 8080,8081,8082 }} accept
  ip saddr {prefix}.2 ip daddr {{ {prefix}.3,{prefix}.4,{prefix}.6,{prefix}.7 }} tcp dport 8443 accept
  ip saddr {prefix}.2 ip daddr {{ {prefix}.5,{prefix}.128-{prefix}.254 }} tcp dport 8931 accept
  counter drop
 }}
 chain forward {{ type filter hook forward priority -200; policy accept;
  meta ibrname "br-fen" jump isolated
 }}
}}
"""


def vm_nft(*args, **kw):
    # Docker Desktop's Linux VM owns the container bridges; edit its ruleset.
    return command("docker", "run", "--rm", "-i", "--privileged", "--network", "host",
                   "fen-vm:local", "nft", *args, **kw)


def install_firewall():
    atomic(STATE / "firewall.nft", firewall_text())
    if MACOS:
        # The VM ruleset does not survive Docker Desktop restarts, so up and
        # every run reload it. Loading replaces only Fen's own tables.
        vm_nft("-c", "-f", "-", input=firewall_text().encode(), stdout=subprocess.DEVNULL)
        vm_nft("-f", "-", input=firewall_text().encode(), stdout=subprocess.DEVNULL)
        return
    command("nft", "-c", "-f", STATE / "firewall.nft")
    atomic("/etc/systemd/system/fen-firewall.service", f"""[Unit]
Description=Fen container network isolation
Before=docker.service
[Service]
Type=oneshot
ExecStart={shutil.which("nft") or "/usr/sbin/nft"} -f "{STATE}/firewall.nft"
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
    chown(path, uid)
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
            chown(ca / name, 1000)
            (ca / name).chmod(0o600)
    # Agents receive public certificates only.
    (STATE / "trust").mkdir(exist_ok=True)
    (STATE / "trust").chmod(0o755)
    atomic(STATE / "trust/ca.pem", (ca / "mitmproxy-ca-cert.pem").read_text(), 0o644)
    atomic(STATE / "trust/bundle.pem", CA_BUNDLE.read_text() +
           (ca / "mitmproxy-ca-cert.pem").read_text(), 0o644)
    for item in local_services().values():
        name, num = item["service"], item["address"]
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
                chown(tls / file, 1000)
                (tls / file).chmod(0o600)


def write_env():
    # The slack service builds from source outside Fen, so it only exists once slack_mcp_source is set.
    slack = f"FEN_SLACK_MCP={CFG['slack_mcp_source']}\n" if CFG.get("slack_mcp_source") else ""
    atomic(ROOT / ".env", f"FEN_STATE={STATE}\nFEN_PREFIX={CFG['prefix']}\n"
           f"FEN_EGRESS_PREFIX={CFG['egress_prefix']}\nFEN_HOME={CFG['home']}\n"
           f"FEN_AGENT_UID={CFG.get('uid', 1000)}\nFEN_AGENT_GID={CFG.get('gid', 1000)}\n"
           f"FEN_SLACK_USER_DRAFTS={str(CFG.get('slack_user_drafts') is True).lower()}\n"
           f"FEN_SLACK_USER_UPLOADS={str(CFG.get('slack_user_uploads') is True).lower()}\n" + slack)


def init(args):
    global CFG, STATE
    user = pwd.getpwnam(args.user)
    if MACOS and user.pw_uid != os.getuid():
        raise ValueError("On macOS, install Fen as the user who will run it")
    if not MACOS and (not user.pw_uid or not user.pw_gid):
        raise ValueError("Choose a non-root operator with a non-root primary group")
    for network in args.blocked_network:
        if ipaddress.ip_network(network).version != 4:
            raise ValueError("blocked-network must be IPv4")
    if SETTINGS.exists():
        CFG = load(SETTINGS)
        if CFG["user"] != args.user or CFG["prefix"] != args.prefix or CFG["egress_prefix"] != args.egress_prefix:
            raise ValueError("Existing host settings differ; do not change live network/user identities")
        CFG["blocked_networks"] = sorted(set(CFG["blocked_networks"] + args.blocked_network))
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
    if not MACOS:
        if CFG.get("uid", user.pw_uid) != user.pw_uid:
            raise ValueError("The operator UID changed. Restore the original account before updating.")
        CFG.update(uid=user.pw_uid, gid=user.pw_gid)
    if args.components is not None:
        # During an upgrade the previous installer passes its saved selection to the new controller.
        CFG["components"] = CATALOG["parse_components"](args.components, saved=True)
        revision = load(VERSION, {})
        if revision.get("source") and not (ROOT / ".git").exists():
            installer = runpy.run_path(str(ROOT / "scripts/install.py"))
            if installer["complete_submodules"](ROOT, revision, CFG["components"]):
                atomic(VERSION, revision, 0o644)
    atomic(SETTINGS, CFG)
    # The interactive launcher runs unprivileged and cannot read host.json.
    atomic(ROOT / "components.json", CFG.get("components", list(CATALOG["COMPONENTS"])), 0o644)
    STATE = Path(CFG["state"])
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    for folder in ("config", "control", "approvals"):
        (STATE / folder).mkdir(exist_ok=True)
        (STATE / folder).chmod(0o755)
    private_dir("runs")
    private_dir("secrets", 1000)
    private_dir("secrets/agents", 1000)
    private_dir("events", 1000)
    if not (STATE / "control/policy.json").exists():
        atomic(STATE / "control/policy.json", {"schema_version": 1, "blocked_runs": [], "blocked_hosts": []}, 0o644)
    for name, item in local_services().items():
        folder = "services/slack-user/sessions" if name == "slack_user" else str(Path(item["credential"]).parent)
        private_dir(folder, 1000)
        path = STATE / "secrets" / (item["service"] + "-mcp-key")
        if not path.exists():
            atomic(path, secrets.token_hex(32) + "\n", uid=1000)
    write_env()
    prepare_ca()
    with locked():
        render_registry()
    if MACOS:
        # Loading needs the fen-vm image, so fen up installs the rules.
        atomic(STATE / "firewall.nft", firewall_text())
        launcher = Path.home() / ".local/bin/fen"
        atomic(launcher, f"""#!/bin/sh
exec {shlex.quote(PYTHON)} -I {shlex.quote(str(ROOT / "scripts/fen.py"))} "$@"
""", 0o755)
        return
    install_firewall()
    atomic("/usr/local/bin/fen", f"""#!/bin/sh
exec /usr/bin/python3 -I {shlex.quote(str(ROOT / "scripts/fen.py"))} "$@"
""", 0o755)
    # Only the designated trusted SSH user can launch containers. Never add
    # agents to the Docker group or mount this launcher into their containers.
    allowed = ("run *", "manage *", "ls", "ls --json", "read *", "write *", "kill *", "patch *", "status", "dashboard --stream")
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
    forbidden = [home, Path("/"), ROOT, STATE, home / ".ssh", home / '.fen',
                 *(home / n for n in (".codex-docker", ".npm-codex-docker", ".claude-docker", ".antigravity-docker",
                                    ".opencode-docker", ".fen-accounts", ".fen-home"))]
    if path == home or home.is_relative_to(path):
        raise ValueError(f"Fen mounts the current directory into the agent, and {path} would expose your "
                         "whole home directory. cd into a project first, e.g. cd ~/projects/my-app && fen run codex")
    if any(path.is_relative_to(p) or p.is_relative_to(path) for p in forbidden[2:]):
        raise ValueError("Do not mount host control files or login directories as a workspace")
    if not path.is_dir() or path.stat().st_uid != uid:
        raise ValueError("The workspace must be an existing directory owned by the SSH user")
    return path


@contextmanager
def open_directory(root, relative=Path(".")):
    """Resolve beneath a pinned root in one kernel operation, then retain it."""
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Worker workspace escapes the manager's workspace")
    if MACOS:
        fd = walk_directory(root, relative)
        try:
            if os.fstat(fd).st_uid != OPERATOR_UID:
                raise ValueError("The workspace must be owned by the SSH user")
            yield fd
        finally:
            os.close(fd)
        return
    # Debian's supported Linux ABIs use syscall 437 for openat2. Fail closed
    # on other architectures instead of falling back to pathname validation.
    if os.uname().machine not in ("x86_64", "aarch64", "armv7l", "ppc64le", "s390x", "riscv64", "i686"):
        raise ValueError("Workspace pinning is unsupported on this architecture")

    class OpenHow(ctypes.Structure):
        _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]

    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    how = OpenHow(flags, 0, 0x08 | 0x04)  # RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS
    root_fd = os.open(root, flags)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        fd = libc.syscall(ctypes.c_long(437), ctypes.c_int(root_fd), ctypes.c_char_p(os.fsencode(relative)),
                          ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
        if fd < 0:
            error = ctypes.get_errno()
            if error in (errno.ELOOP, errno.EXDEV, errno.EAGAIN, errno.ENOTDIR):
                raise ValueError("Workspace must stay beneath its root without symlinks or concurrent path changes")
            raise OSError(error, os.strerror(error), str(relative))
    finally:
        os.close(root_fd)
    try:
        if os.fstat(fd).st_uid != OPERATOR_UID:
            raise ValueError("The workspace must be owned by the SSH user")
        yield fd
    finally:
        os.close(fd)


def walk_directory(root, relative):
    """Open each component without following symlinks (macOS has no openat2)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for part in relative.parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Workspace must stay beneath its root without symlinks") from None
        raise
    return fd


def workspace_mount(run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid workspace pin ID")
    return STATE / "workspaces" / run_id / "root"


def bind_directory(fd, target):
    # Call mount(2) directly: a mount utility may canonicalize /proc/.../fd
    # back into the mutable source pathname. The kernel follows the open FD.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.mount(os.fsencode(f"/proc/self/fd/{fd}"), os.fsencode(target), None,
                  ctypes.c_ulong(4096), None) != 0:  # MS_BIND, nonrecursive
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def pin_workspace(fd, run_id, workspace):
    with locked():
        mount = workspace_mount(run_id)
        private_dir("workspaces")
        mount.parent.mkdir(mode=0o700)
        try:
            # macOS cannot bind an open directory. Record its identity instead;
            # verify_workspace rechecks the path just before Docker mounts it.
            if not MACOS:
                mount.mkdir(mode=0o700)
                bind_directory(fd, mount)
            info = os.fstat(fd)
            atomic(mount.parent / "pending.json", {"workspace": str(workspace), "created": time.time(),
                                                   "device": info.st_dev, "inode": info.st_ino})
        except BaseException:
            release_workspace(run_id)
            raise


def release_workspace(run_id):
    mount = workspace_mount(run_id)
    if not mount.parent.exists():
        return
    libc = None if MACOS else ctypes.CDLL(None, use_errno=True)
    if libc and libc.umount2(os.fsencode(mount), 0) != 0:
        error = ctypes.get_errno()
        if error not in (errno.EINVAL, errno.ENOENT):
            raise OSError(error, os.strerror(error), str(mount))
    # Never recursively delete a mount, including when cleanup fails.
    try:
        mount.rmdir()
    except FileNotFoundError:
        pass
    for name in ("pending.json", "active.json"):
        (mount.parent / name).unlink(missing_ok=True)
    mount.parent.rmdir()


def claim_workspace(run_id):
    with locked():
        directory = workspace_mount(run_id).parent
        pending = directory / "pending.json"
        data = load(pending)
        if data is None:
            raise ValueError("Workspace pin is unavailable or already claimed")
        if MACOS:
            verify_workspace(data)
        else:
            info = (directory / "root").stat()
            if (info.st_dev, info.st_ino) != (data["device"], data["inode"]):
                raise ValueError("Workspace pin was lost; start a new worker")
        data.update(launcher_pid=os.getpid(), launcher_start=process_start(os.getpid()), boot_id=boot_id())
        atomic(directory / "active.json", data)
        pending.unlink()
        return Path(data["workspace"])


def verify_workspace(data):
    """macOS: the recorded path must still reach the pinned directory without symlinks."""
    path = Path(data["workspace"])
    try:
        with open_directory(Path("/"), path.relative_to("/")) as fd:
            info = os.fstat(fd)
    except FileNotFoundError:
        info = None
    if info is None or (info.st_dev, info.st_ino) != (data["device"], data["inode"]):
        raise ValueError("Workspace changed after it was selected; start a new run")


def workspace_source(run_id):
    """The host path Docker mounts at /workspace."""
    if MACOS:
        data = load(workspace_mount(run_id).parent / "active.json")
        verify_workspace(data)
        return Path(data["workspace"])
    return workspace_mount(run_id)


def gc_workspaces():
    with locked():
        registry = load(STATE / "registry.json", {})
        boot = boot_id()
        for directory in (STATE / "workspaces").glob("*"):
            if directory.name in registry or not RUN_ID.fullmatch(directory.name):
                continue
            pending = load(directory / "pending.json")
            if pending and time.time() - pending["created"] < 300:
                continue
            active = load(directory / "active.json")
            if (active and active["boot_id"] == boot
                    and process_start(active["launcher_pid"]) == active["launcher_start"]):
                continue
            release_workspace(directory.name)


def prepare_login_dirs():
    # All creation happens as the user, never follow user-controlled paths as root.
    prefix = [PYTHON] if MACOS else ["runuser", "-u", CFG["user"], "--", "python3"]
    command(*prefix, "-c", """
import os, pathlib, stat, sys
home=pathlib.Path(sys.argv[1])
os.umask(0o077)
for name in ('.codex-docker','.npm-codex-docker','.claude-docker','.antigravity-docker','.opencode-docker'):
    p=home/name
    p.mkdir(exist_ok=True,mode=0o700)
    if not stat.S_ISDIR(p.lstat().st_mode):raise SystemExit('Login mount cannot be a symlink')
p=home/'.claude-docker.json'
if not p.exists():
    fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'w') as f:f.write('{}\\n')
if not stat.S_ISREG(p.lstat().st_mode):raise SystemExit('Login JSON must be a regular file')
# Antigravity reads MCPs only from ~/.gemini/config/mcp_config.json. Point it at the run's own
# /run/fen/mcp.json (a container path, dangling on the host) so the shared directory holds no grants.
c=home/'.antigravity-docker'/'config'
c.mkdir(exist_ok=True,mode=0o700)
if not stat.S_ISDIR(c.lstat().st_mode):raise SystemExit('.antigravity-docker/config cannot be a symlink')
p=c/'mcp_config.json'
if not os.path.lexists(p):p.symlink_to('/run/fen/mcp.json')
if not (stat.S_ISLNK(p.lstat().st_mode) and os.readlink(p)=='/run/fen/mcp.json'):
    raise SystemExit('Replace .antigravity-docker/config/mcp_config.json with a link to /run/fen/mcp.json; Fen provides MCPs')
# Persistent home for every run, with mount points for the login mounts inside it.
h=home/'.fen-home'
h.mkdir(exist_ok=True,mode=0o700)
if not stat.S_ISDIR(h.lstat().st_mode):raise SystemExit('Home mount cannot be a symlink')
for name in ('.claude','.claude-shared','.codex','.npm','.gemini'):
    p=h/name
    if not os.path.lexists(p):p.mkdir(mode=0o700)
    if not stat.S_ISDIR(p.lstat().st_mode):raise SystemExit(f'.fen-home/{name} must be a directory')
# OpenCode's data directory (provider logins and sessions) is the .opencode-docker mount.
p=h
for name in ('.local','share','opencode'):
    p=p/name
    if not os.path.lexists(p):p.mkdir(mode=0o700)
    if not stat.S_ISDIR(p.lstat().st_mode):raise SystemExit('.fen-home/.local/share/opencode must be a directory')
p=h/'.claude.json'
if not os.path.lexists(p):os.close(os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600))
if not stat.S_ISREG(p.lstat().st_mode):raise SystemExit('.fen-home/.claude.json must be a regular file')
""", CFG["home"])


def prepare_account_dir(account):
    # As the user, like prepare_login_dirs. Links every shared entry except the credentials into the account's
    # directory; entries the CLI creates later only in the account directory are not shared.
    prefix = [PYTHON] if MACOS else ["runuser", "-u", CFG["user"], "--", "python3"]
    command(*prefix, "-c", """
import os, pathlib, stat, sys
home, account, shared_mount = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
os.umask(0o077)
root = home / '.fen-accounts'
for p in (root, root / account, root / account / '.claude-docker'):
    p.mkdir(exist_ok=True, mode=0o700)
    if not stat.S_ISDIR(p.lstat().st_mode): raise SystemExit('Account directory cannot be a symlink')
shared, mine = home / '.claude-docker', root / account / '.claude-docker'
for name in ('projects', 'todos', 'plugins', 'skills', 'agents', 'commands'):
    (shared / name).mkdir(exist_ok=True, mode=0o700)
for entry in shared.iterdir():
    if entry.name in ('.credentials.json', '.device-keys.json'): continue
    link = mine / entry.name
    if not os.path.lexists(link): link.symlink_to(shared_mount + '/' + entry.name)
p = root / account / '.claude-docker.json'
if not p.exists():
    fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w') as f: f.write('{}\\n')
if not stat.S_ISREG(p.lstat().st_mode): raise SystemExit('Login JSON must be a regular file')
""", CFG["home"], account, SHARED_CLAUDE)


def next_slot(registry):
    used = {r["slot"] for r in registry.values()}
    return next((i for i in range(64) if i not in used), None)


def register(tool, workspace, run_id=None, backend=None, manager=False, workspace_pinned=False, selected=None, account=None,
             auto=False, approver=None):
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
        selected = select_capabilities([]) if selected is None else selected
        record = dict(run_id=name, tool=tool, slot=slot, agent_ip=CFG["prefix"] + "." + str(20 + slot),
                      browser_ip=CFG["prefix"] + "." + str(128 + slot),
                      mcps=[name[4:] for name in selected if name.startswith("mcp:")],
                      capabilities=selected, live_capabilities=True, phase="starting",
                      started=time.time(), workspace=str(workspace), launcher_pid=os.getpid(),
                      launcher_start=process_start(os.getpid()),
                      backend=backend, manager=manager, workspace_pinned=workspace_pinned,
                      boot_id=boot_id(),
                      agent_container="fen-" + name, browser_container="fen-browser-" + name,
                      shared_browser=bool(CFG.get("share_browser")), account=account, auto=auto,
                      approver=str(approver) if approver else None)
        directory = private_dir("runs/" + name)
        (directory / "config").mkdir(mode=0o755)
        (directory / "config").chmod(0o755)
        # Every run gets an empty mount point; only managers receive a socket.
        (directory / "management").mkdir(mode=0o755)
        (directory / "management").chmod(0o755)
        (directory / "approval").mkdir(mode=0o755)
        (directory / "approval").chmod(0o755)
        token = secrets.token_hex(32)
        atomic(STATE / "secrets/agents" / name, token + "\n", uid=1000)
        write_client_config(record)
        atomic(directory / "run.json", record)
        registry[name] = record
        atomic(STATE / "registry.json", registry)
        render_registry()
        return record


def inspect(name):
    result = subprocess.run(["docker", "inspect", name], capture_output=True, text=True)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def set_run_phase(record, phase):
    with locked():
        registry = load(STATE / "registry.json", {})
        current = registry.get(record["run_id"])
        if current is not None:
            current["phase"] = phase
            atomic(STATE / "registry.json", registry)
            atomic(STATE / "runs" / record["run_id"] / "run.json", current)
            record.update(current)


def unregister(record):
    if record.get("shared_browser"):
        release_shared_browser(record["run_id"])
    # Stop every network identity before its address can be reused.
    for container in (record["agent_container"], record["browser_container"],
                      *(entry["container"] for entry in record.get("browsers", {}).values())):
        subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if inspect(container) is not None:
            raise RuntimeError("Container could not be removed; keeping its run registration")
    if MACOS:
        # Relays of a crashed launcher, then the volume holding their sockets.
        subprocess.run(["docker", "rm", "-f", *("fen-" + kind + "-" + record["run_id"] for kind in ("docker", "manage", "ssh"))],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "volume", "rm", "-f", socket_volume(record["run_id"])],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with locked():
        if record.get("workspace_pinned"):
            release_workspace(record["run_id"])
        registry = load(STATE / "registry.json", {})
        registry.pop(record["run_id"], None)
        atomic(STATE / "registry.json", registry)
        render_registry()
        (STATE / "secrets/agents" / record["run_id"]).unlink(missing_ok=True)
        directory = STATE / "runs" / record["run_id"]
        shutil.rmtree(directory / "config", ignore_errors=True)  # root-owned, mounted read-only
        (directory / 'custom-mcps.json').unlink(missing_ok=True)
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
    if not MACOS and uid not in (0, OPERATOR_UID):
        raise ValueError("Run from the configured SSH account")
    account = getattr(args, "account", None)
    if account is not None:
        if args.tool != "claude":
            raise ValueError("--account is supported for claude only")
        account_dir(account)  # Validates the name.
    auto, approver = getattr(args, "auto", False), getattr(args, "approver", None)
    if auto and args.tool not in ("claude", "antigravity"):
        raise ValueError("--auto is supported for claude and antigravity only")
    if approver is not None and args.tool != "claude":
        raise ValueError("--approver is supported for claude only")
    if approver is not None:
        if not auto:
            raise ValueError("--approver requires --auto")
        if MACOS:
            raise ValueError("--approver is not supported on macOS yet")
        approver = Path(approver).resolve()
        if not approver.is_socket() or approver.lstat().st_uid not in (OPERATOR_UID, 0):
            raise ValueError("--approver must be a Unix socket owned by " + CFG["user"])
    selected = select_capabilities(getattr(args, "changes", None) or [])
    credential = prepare_capabilities(selected)
    grants = ssh_grants(selected, {})
    if args.tool == "codex" and os.geteuid() != 0:
        check_codex_config(CFG.get("home", Path.home()))
    run_id = args.run_id or new_run_id()
    if args.workspace_pin:
        if args.workspace_pin != run_id or args.workspace is not None or args.action != "run":
            raise ValueError("Invalid pinned worker invocation")
    else:
        workspace = validate_workspace(args.workspace or Path.cwd(), CFG["home"], OPERATOR_UID)
        with open_directory(Path("/"), workspace.relative_to("/")) as fd:
            pin_workspace(fd, run_id, workspace)
    workspace = claim_workspace(run_id)
    record = None
    try:
        if MACOS:
            # Docker Desktop restarts discard the VM ruleset; reapply it.
            install_firewall()
        else:
            # Refuse to run if the enforcing firewall was removed.
            for family in ("inet", "bridge"):
                command("nft", "list", "table", family, "fen", stdout=subprocess.DEVNULL)
        gateway_id = compose("ps", "-q", "gateway", capture_output=True, text=True).stdout.strip()
        if not gateway_id or inspect(gateway_id)["State"].get("Health", {}).get("Status") != "healthy":
            raise ValueError(f"Gateway is not healthy; run {ADMIN}fen up first")
        prepare_login_dirs()
        if account:
            prepare_account_dir(account)
        record = register(args.tool, workspace, run_id, args.backend, args.action == "manage",
                          workspace_pinned=True, selected=selected, account=account, auto=auto, approver=approver)
        if MACOS:
            command("docker", "volume", "create", "--label", "fen.run=" + run_id,
                    socket_volume(run_id), stdout=subprocess.DEVNULL)
        env = runtime_env(record, workspace_source(run_id))
        print(f"Fen run {record['run_id']} · {args.tool} · {workspace}", file=sys.stderr, flush=True)
        print(f"Large MCP results: {workspace}/.fen/mcp-output", file=sys.stderr, flush=True)
        invocation = args.command
        if invocation and invocation[0] == "--":
            invocation = invocation[1:]
        tty = [] if sys.stdin.isatty() and sys.stdout.isatty() else ["-T"]
        with capability_server(record, credential, grants), management_server(record), approval_server(record):
            if MACOS:
                workspace_source(run_id)  # Narrow the path recheck window before Docker mounts it.
            set_run_phase(record, "launching")
            try:
                result = subprocess.run(compose_args("run", "--rm", "--no-deps", *tty,
                                       "--name", record["agent_container"], "--label", "fen.run=" + record["run_id"],
                                       args.tool, *invocation), env=env)
            finally:
                set_run_phase(record, "stopping")
        return result.returncode
    finally:
        if record is not None:
            unregister(record)
        else:
            release_workspace(run_id)


def config_helpers():
    """Only installed integrations can provide a host command. Never search the current directory."""
    root = ROOT / "integrations"
    if root.is_symlink() or not root.is_dir():
        return {}
    helpers = {}
    for directory in sorted(root.iterdir()):
        name = directory.name
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name)
                or name in OPTIONS or name in TEXT_OPTIONS or directory.is_symlink()):
            continue
        script = directory / "config"
        if not script.is_symlink() and script.is_file() and os.access(script, os.X_OK):
            helpers[name] = script
    return helpers


def run_config_helper(script, args):
    # Hand the terminal to the integration. Only ordinary Fen administrative
    # commands that it explicitly calls (e.g. fen secret) need sudo.
    command = [str(script), *args]
    if os.geteuid() == 0:
        uid = int(os.environ.get("SUDO_UID", "0")) or OPERATOR_UID
        user = pwd.getpwuid(uid)
        command = ["runuser", "-u", user.pw_name, "--", *command]
    launcher = Path.home() / ".local/bin/fen" if MACOS else Path("/usr/local/bin/fen")
    os.umask(0o077)
    return os.execvpe(command[0], command, os.environ | {"FEN_BIN": str(launcher)})


def configure(name=None, value=None):
    if value is not None:
        if name == "slack_mcp_source":
            if value and not (Path(value).is_absolute() and (Path(value) / "package.json").is_file()):
                raise ValueError("slack_mcp_source must be an absolute path to a slack-mcp checkout")
        elif name == "ssh_networks":
            value = check_ssh_networks(value)
        elif value not in ("true", "false"):
            raise ValueError(f"{name} takes true or false")
        slack_user_setting = name in ("slack_user_drafts", "slack_user_uploads")
        with locked():
            settings = load(SETTINGS)
            settings[name] = value if name in TEXT_OPTIONS else value == "true"
            atomic(SETTINGS, settings)
            CFG.update(settings)
            if name == "slack_mcp_source" or slack_user_setting:
                write_env()
            if name == "ssh_networks" or slack_user_setting:
                render_registry()
        if name == "ssh_networks":
            install_firewall()
            print(f"ssh_networks = {value or '(none)'}. Applied to the gateway and firewall now.")
        elif name in TEXT_OPTIONS or slack_user_setting:
            print(f"{name} = {value}. Run {ADMIN}fen up to apply it.")
        else:
            print(f"{name} = {value}. New runs use it; running ones keep their setting.")
        return
    if not name and "components" in CFG:
        print("components = " + ", ".join(CFG["components"]) + "  # Change with fen update --select")
    for option in [name] if name else sorted([*OPTIONS, *TEXT_OPTIONS]):
        if option in TEXT_OPTIONS:
            print(f"{option} = {CFG.get(option, '')}  # {TEXT_OPTIONS[option]}")
        else:
            print(f"{option} = {str(bool(CFG.get(option))).lower()}  # {OPTIONS[option]}")
    if not name:
        for helper in config_helpers():
            print(f"fen config {helper}  # Guided setup. Add --help for options.")


def slack_session_dir():
    directory = STATE / "services/slack-user/sessions"
    if directory.is_symlink():
        raise ValueError("Refusing to use a symlink as the Slack session directory")
    return directory


def slack_workspaces():
    """Each private web session file defines a workspace."""
    directory = slack_session_dir()
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.iterdir()
                  if SLACK_WORKSPACE.fullmatch(path.name) and not path.is_symlink() and path.is_file())


def saved_slack_subdomain(path):
    # Older installations used aliases. Check the stored domain, never infer
    # the target of a refresh from the filename alone.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077 and info.st_size <= MAX_INPUT:
                return slack_session(stream.read(MAX_INPUT + 1))["subdomain"]
    except (OSError, ValueError):
        pass  # Never include a credential or parse error in the listing.
    return None


def manage_slack_session(action, workspace):
    directory = slack_session_dir()
    if action == "list":
        if workspace is not None:
            raise ValueError("Listing Slack sessions takes no workspace name")
        names = slack_workspaces()
        if not names:
            print("No Slack workspaces configured. Use fen config slack_user --login.")
        for name in names:
            domain = saved_slack_subdomain(directory / name)
            print(name, f"{domain}.slack.com" if domain else "(invalid session file)", sep="\t")
        return
    if not workspace:
        raise ValueError("Name the workspace or use fen config slack_user --login")
    if not SLACK_WORKSPACE.fullmatch(workspace):
        raise ValueError("Workspace names use 1 to 63 characters from a-z, 0-9 and -, starting with a letter or digit")
    path = directory / workspace
    if action != "remove":
        if sys.stdin.isatty():
            raise ValueError("Pipe the credential over stdin or use fen config slack_user --login")
        value = sys.stdin.read(MAX_INPUT + 1)
        if len(value) > MAX_INPUT:
            raise ValueError("Slack session exceeds 1 MiB")
        session = slack_session(value)

    # Serialize the check, change and reload without blocking unrelated run operations.
    with (STATE / ".slack-user.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Expected a regular Slack session file")
        exists = path.is_file()
        if action in ("remove", "reauth") and not exists:
            raise ValueError(f"No saved Slack workspace named {workspace}. Use fen config slack_user --list.")
        if action == "add" and exists:
            raise ValueError(f"Workspace {workspace} already exists. Use fen config slack_user --reauth {workspace}.")
        if action == "remove":
            path.unlink()
            change = f"Removed {workspace} from Fen."
        else:
            if exists and saved_slack_subdomain(path) != session["subdomain"]:
                raise ValueError(f"Cannot match the saved workspace {workspace} to this session. "
                                 "No changes made. Use fen config slack_user --list.")
            atomic(path, session, uid=1000)
            change = f"Saved session for {workspace}."

        # The service caches all sessions in memory until it exits.
        names = slack_workspaces()
        operation = "restart" if names and installed("slack_user") else "stop"
        try:
            if action != "remove":
                up()
            compose(operation, "slack-user")
        except (OSError, subprocess.SubprocessError) as error:
            retry = shlex.join(compose_args(operation, "slack-user"))
            raise RuntimeError(f"{change} Failed to {operation} slack-user. Cached sessions may still be active. "
                               f"After fixing Docker, run {ADMIN}{retry}") from error
        if operation == "stop":
            print(f"{change} Stopped slack-user.")
        elif action == "remove":
            print(f"{change} Restarted slack-user with {', '.join(names)}.")
        else:
            print(f"{change} slack_user reads {', '.join(names)}. Grant it per run with -a mcp:slack_user.")


def image_ids(names):
    """{image name: {"id", "created"}} for the local images that exist."""
    images = {}
    for name in names:
        result = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}} {{.Created}}", name],
                                capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            image_id, created = result.stdout.split(None, 1)
            images[name] = {"id": image_id, "created": created.strip()}
    return images


def compose_images():
    names = compose("config", "--images", *build_services(), capture_output=True, text=True).stdout.split()
    return sorted(set(names))


def record_build():
    """Add the build time and the image IDs just built to version.json, so fen version can spot stale containers."""
    info = load(VERSION, {})
    info |= {"built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "images": image_ids(compose_images())}
    atomic(VERSION, info, 0o644)
    publish_version()


def running_containers():
    """Fen's running containers: name, image name, image ID and start time."""
    ids = subprocess.run(["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=fen"],
                         capture_output=True, text=True).stdout.split()
    if not ids:
        return []
    result = subprocess.run(["docker", "inspect", "--format",
                             "{{.Name}} {{.Config.Image}} {{.Image}} {{.State.StartedAt}}", *ids],
                            capture_output=True, text=True)
    containers = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4:
            containers.append({"name": parts[0].lstrip("/"), "image": parts[1], "image_id": parts[2], "started": parts[3]})
    return containers


def version_report(info, current, containers):
    """What fen version prints: the installed source, the build, and containers still on an older image."""
    lines = []
    source = info.get("source") or {}
    where = source.get("path") or source.get("url") or "unknown source"
    lines.append(f"Source:    {where} ({source.get('kind', '?')}" + (f", {source['ref']}" if source.get("ref") else "") + ")")
    if info.get("commit"):
        lines.append(f"Commit:    {info['commit'][:12]} on {info.get('branch')} ({info.get('commit_date')})"
                     + (" + uncommitted changes" if info.get("dirty") else ""))
        lines.append(f"           {info.get('subject', '')}")
        upstream = info.get("upstream")
        if upstream:
            head = (upstream.get("head") or "?")[:12]
            lines.append(f"Upstream:  {upstream['name']} at {head}: {upstream['state']} when installed")
        for name, sub in (info.get("submodules") or {}).items():
            lines.append(f"Submodule: {name} {sub['commit'][:12]}" + ("" if sub["matches_recorded"] else " (differs from recorded)"))
    else:
        lines.append("Commit:    not recorded (installed before fen version existed, or not a Git checkout)")
    lines.append(f"Installed: {info.get('installed_at', 'unknown')}")
    lines.append(f"Built:     {info.get('built_at', 'unknown')}")
    stale = [c for c in containers if c["image"] in current and c["image_id"] != current[c["image"]]["id"]]
    for image, entry in sorted(current.items()):
        users = [c["name"] for c in containers if c["image"] == image]
        lines.append(f"Image:     {image} {entry['id'].split(':')[-1][:12]} built {entry['created'][:19]}"
                     + (f", running in {', '.join(users)}" if users else ""))
    for container in stale:
        lines.append(f"Warning: {container['name']} (started {container['started'][:19]}) runs an older {container['image']};"
                     " restart it (fen up, or end the run) to use the current build.")
    return lines


def publish_version():
    """Share the installed version with the gateway (via its /config mount), which serves it to agents at
    http://gateway:8081/version together with the code it is actually running."""
    code = {name: hashlib.sha256((ROOT / "gateway" / name).read_bytes()).hexdigest()
            for name in GATEWAY_CODE if (ROOT / "gateway" / name).is_file()}
    atomic(STATE / "config/version.json", agent_version() | {"gateway_code": code}, 0o644)


def agent_version():
    """The part of version.json agents may read (no paths or hosts): mounted at /run/fen/version.json."""
    info = load(VERSION, {})
    return {key: info[key] for key in ("commit", "commit_date", "subject", "branch", "dirty", "upstream",
                                       "submodules", "installed_at", "built_at") if key in info}


def up():
    install_firewall()
    publish_version()
    services, stopped = ["gateway"], []
    enabled = enabled_mcps()
    for name, item in INTEGRATIONS.items():
        if "service" not in item or name == "playwright":
            continue  # Browsers belong to individual runs.
        if name in enabled:
            services.append(item["service"])
        elif not installed(name) or name == "slack_user":
            stopped.append(item["service"])
    if stopped:
        # Do not leave a deselected service running with cached credentials.
        compose("stop", *stopped)
    compose("up", "-d", "--wait", "--wait-timeout", "90", *services)


PRESET_NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")


def presets_path():
    return Path.home() / ".fen/presets.json"


def load_presets():
    """Saved fen run argument lists by name, from the operator's own file."""
    path = presets_path()
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or not all(
            isinstance(args, list) and all(isinstance(arg, str) for arg in args) for args in data.values()):
        raise ValueError(f"{path}: expected an object mapping preset names to lists of fen run arguments")
    return data


def preset_command(argv, check_run, commands):
    ap = argparse.ArgumentParser(prog="fen preset", description="Named fen run command lines. Run one with fen NAME [fen run options].")
    sub = ap.add_subparsers(dest="action", required=True)
    p = sub.add_parser("add", help="Save or replace a preset: fen preset add NAME [fen run options] TOOL [ARGS...]")
    p.add_argument("name")
    p.add_argument("run", nargs=argparse.REMAINDER)
    sub.add_parser("list")
    p = sub.add_parser("remove")
    p.add_argument("name")
    args = ap.parse_args(argv)
    saved = load_presets()
    if args.action == "list":
        for name, run in sorted(saved.items()):
            print(f"{name}: fen run {shlex.join(run)}")
        return 0
    if args.action == "remove":
        if saved.pop(args.name, None) is None:
            raise ValueError("No preset named " + args.name)
    else:
        if not PRESET_NAME.fullmatch(args.name) or args.name in commands:
            raise ValueError("Use a preset name of lowercase letters, digits and hyphens that isn't a fen command")
        if args.run and args.run[0] == "--":
            args.run = args.run[1:]
        run = check_run(args.run)
        if run.run_id or run.workspace_pin or run.backend:
            raise ValueError("Presets cannot set internal options")
        saved[args.name] = args.run
    path = presets_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    atomic(path, dict(sorted(saved.items())), 0o600, os.getuid())
    print(f"Saved {path}.")
    return 0


def main(argv=None):
    global CFG, STATE, OPERATOR_UID
    argv = sys.argv[1:] if argv is None else argv
    if MACOS and os.geteuid() == 0:
        raise ValueError("On macOS, run fen as your own user, without sudo")
    helpers = config_helpers() if argv and argv[0] == "config" else {}
    if len(argv) >= 2 and argv[1] in helpers:
        return run_config_helper(helpers[argv[1]], argv[2:])
    if argv and argv[0] == 'mcp':
        # Catalog edits need neither initialization nor privilege. With sudo,
        # write as its invoking user so files and commands stay user-owned.
        if os.geteuid() == 0 and os.environ.get('SUDO_UID', '0') != '0':
            user = pwd.getpwuid(int(os.environ['SUDO_UID']))
            return os.execvp('runuser', ['runuser', '-u', user.pw_name, '--', *controller_args(argv)])
        return MCP_CONFIG['main'](argv[1:])
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("mcp", help="Manage MCP definitions in ~/.fen/mcp.json")
    sub.add_parser("preset", help="Save fen run command lines as named presets in ~/.fen/presets.json; run one with fen NAME")
    p = sub.add_parser("init")
    p.add_argument("--components")
    p.add_argument("--user", required=True)
    p.add_argument("--state", type=Path, default=STATE)
    p.add_argument("--prefix", default="172.30.90")
    p.add_argument("--egress-prefix", default="172.30.91")
    p.add_argument("--blocked-network", action="append", default=[])
    for name in ("build", "up", "status", "gc"):
        sub.add_parser(name)
    p = sub.add_parser("version", help="Show the installed source commit, when it was built, and containers on older images")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("update", help="Fetch the latest Fen from GitHub and rebuild selected components")
    options = p.add_mutually_exclusive_group()
    options.add_argument("--select", action="store_true", help="Change installed agents and integrations")
    options.add_argument("--components", help="Comma-separated selection or all: " + ", ".join(CATALOG["COMPONENTS"]))
    settings = OPTIONS | TEXT_OPTIONS
    config_help = ["Host settings", *(f"  {name:<20} {settings[name]}" for name in sorted(settings))]
    if helpers:
        config_help += ["", "Guided setup", *(f"  fen config {name} [--help]" for name in helpers)]
    p = sub.add_parser("config", prog="fen config", help="Show or change host settings and run integration setup",
                       description="List settings, read NAME, set NAME VALUE, or run an integration's setup guide.",
                       epilog="\n".join(config_help),
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("name", nargs="?", metavar="NAME", choices=sorted(settings))
    p.add_argument("value", nargs="?", metavar="VALUE")
    p = sub.add_parser("dashboard", help="Open the live agent and request dashboard")
    p.add_argument("--stream", action="store_true", help=argparse.SUPPRESS)
    for name in ("run", "manage"):
        p = sub.add_parser(name, help="Start an agent" if name == "run" else "Start an agent with read/write access to Fen agents")
        p.add_argument("--workspace", type=Path)
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--foreground", action="store_true",
                          help="Run without tmux/screen (automatic without a terminal)")
        mode.add_argument("--detach", action="store_true", help="Start a persistent session in the background")
        capability_options(p)
        p.add_argument("--run-id", help=argparse.SUPPRESS)
        p.add_argument("--workspace-pin", help=argparse.SUPPRESS)
        p.add_argument("--backend", choices=("tmux", "screen"), help=argparse.SUPPRESS)
        p.add_argument("--account", help="Use this account's own Claude login; memory, transcripts and settings stay shared")
        p.add_argument("--auto", action="store_true", help="Claude: auto permission mode; Antigravity: its own permission prompts (e.g. over `agy acp`). Instead of skipping permission checks")
        p.add_argument("--approver", type=Path, help="With --auto: a Unix socket that decides permission prompts (see docs/events-and-control.md)")
        # Antigravity has no documented way to add the manager instructions, so it can't manage.
        p.add_argument("tool", choices=["claude", "codex", "opencode", "antigravity"] if name == "run"
                       else ["claude", "codex", "opencode"])
        p.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("ls", help="List active agents")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("patch", help="Add or drop capabilities on a running agent")
    capability_options(p)
    p.add_argument("run_id", help="Run ID or fen-RUN_ID from fen ls")
    p = sub.add_parser("read", help="Read an agent's terminal snapshot")
    p.add_argument("run_id")
    p.add_argument("--lines", type=int, default=200)
    p = sub.add_parser("write", help="Send and submit text to an agent")
    p.add_argument("run_id")
    p.add_argument("text", nargs="?", help="Literal text; omit to read stdin")
    p = sub.add_parser("vnc", help="View and control an agent's browser through noVNC")
    p.add_argument("session", help="Session number from fen resume, or a run ID")
    p.add_argument("mcp", nargs="?", default="playwright", help="Browser to view, such as playwright_2 (default: playwright)")
    p.add_argument("--port", type=int, default=0, help="Loopback port to serve on (default: any free port)")
    p = sub.add_parser("forward", help="Forward a loopback port to a port inside an agent's container")
    p.add_argument("session", help="Session number from fen resume, or a run ID")
    p.add_argument("port", type=int, help="Port inside the agent container")
    p.add_argument("--local-port", type=int, help="Loopback port to listen on (default: the same port; 0 for any free port)")
    p = sub.add_parser("resume", help="List sessions or reattach to one")
    p.add_argument("session", nargs="?", help="Session number or run ID; omit to list sessions")
    for name in ("block", "unblock", "stop", "kill"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
    for name in ("events", "urls"):
        p = sub.add_parser(name)
        p.add_argument("--run")
    sub.add_parser("ssh-key", help="Print Fen's SSH public key (created on first use) for hosts granted with -a ssh:NAME")
    p = sub.add_parser("secret", allow_abbrev=False)
    p.add_argument("name", choices=["airtable-token", "fireflies-token", "openai-key", "anthropic-key", "missive-token", "slack-token", "slack-user-session"])
    p.add_argument("workspace", nargs="?", help="Workspace name for slack-user-session")
    sessions = p.add_argument_group("Slack workspace operations", "Only for slack-user-session. "
                                    "For guided setup, use fen config slack_user --help.").add_mutually_exclusive_group()
    for action, help_text in (("list", "List saved workspaces"), ("add", "Add a new session"),
                              ("reauth", "Refresh an existing session"), ("remove", "Remove a saved session")):
        sessions.add_argument("--" + action, dest="session_action", action="store_const", const=action,
                              help=help_text)
    p = sub.add_parser("import-google")
    p.add_argument("directory", type=Path)
    if argv and (argv[0] == "preset" or argv[0] not in sub.choices and not argv[0].startswith("-")):
        # Presets live in the operator's home; with sudo, read them as that user.
        if os.geteuid() == 0 and not MACOS and os.environ.get("SUDO_UID", "0") != "0":
            user = pwd.getpwuid(int(os.environ["SUDO_UID"]))
            return os.execvp("runuser", ["runuser", "-u", user.pw_name, "--", *controller_args(argv)])
        if argv[0] == "preset":
            return preset_command(argv[1:], lambda run: ap.parse_args(["run", *run]), sub.choices)
        saved = load_presets().get(argv[0])
        if saved is not None:
            # Extra arguments are fen run options, so they go before the saved agent and its arguments.
            return main(["run", *argv[1:], *saved])
    args = ap.parse_args(argv)
    if (args.action in ("run", "manage") and (ROOT / "components.json").is_file()
            and args.tool not in load(ROOT / "components.json")):
        raise ValueError(f"{args.tool} is not installed. Select it with fen update --select.")
    dashboard_ui = args.action == "dashboard" and not args.stream
    if dashboard_ui and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("Dashboard requires an interactive terminal (use ssh -t for remote commands)")
    session_action = dashboard_ui or args.action == "resume" or (
        args.action in ("run", "manage") and not args.foreground
        and (args.detach or (sys.stdin.isatty() and sys.stdout.isatty())))
    if session_action:
        if os.geteuid() == 0 and not MACOS:
            cfg = load(SETTINGS)
            if not cfg:
                raise ValueError("Initialize this host with ./install.sh first")
            # A root-owned multiplexer would expose a host root shell through
            # its command prompt. Even sudo fen runs it as the operator.
            user = pwd.getpwnam(cfg["user"])
            if user.pw_uid != cfg.get("uid", 1000):
                raise ValueError("The configured operator UID changed")
            return os.execvp("runuser", ["runuser", "-u", cfg["user"], "--", *controller_args(argv)])
        if dashboard_ui:
            dashboard = runpy.run_path(str(ROOT / "scripts/dashboard.py"))
            return dashboard["run"]([*([] if MACOS else ["sudo", "-n"]),
                                     *controller_args(["dashboard", "--stream"])])
        if args.action in ("run", "manage"):
            return start_session(args)
        if args.action == "resume":
            return resume_session(args.session)
    if os.geteuid() != 0 and not MACOS:
        return os.execvp("sudo", ["sudo", *controller_args(argv)])
    os.umask(0o077)
    if args.action == "init":
        init(args)
        return 0
    CFG = load(SETTINGS)
    if not CFG:
        raise ValueError("Initialize this host with ./install.sh first")
    STATE = Path(CFG["state"])
    if not MACOS:
        OPERATOR_UID = CFG.get("uid", 1000)
    if args.action == "dashboard":
        dashboard = runpy.run_path(str(ROOT / "scripts/dashboard.py"))
        dashboard["stream"](STATE, sys.stdout, sys.stdin)
    elif args.action == "update":
        flags = ["--select"] if args.select else []
        if args.components is not None:
            flags += ["--components", args.components]
        return command(PYTHON, "-I", ROOT / "scripts/install.py", "--update", *flags).returncode
    elif args.action == "config":
        configure(args.name, args.value)
    elif args.action == "build":
        compose("build", *build_services(), env=os.environ | latest_cli_versions())
        record_build()
    elif args.action == "version":
        info = load(VERSION, {})
        current = image_ids(compose_images())
        containers = running_containers()
        if args.json:
            print(json.dumps({**info, "current_images": current, "containers": containers}, indent=2))
        else:
            print("\n".join(version_report(info, current, containers)))
    elif args.action == "up":
        up()
    elif args.action in ("run", "manage"):
        require_component(args.tool)
        return run_agent(args)
    elif args.action == "ls":
        records = agent_list()
        if args.json:
            print(json.dumps(records))
        else:
            show_agents(records)
    elif args.action == "patch":
        result = patch_agent(args.run_id, args.changes)
        print("Patched " + result["run_id"] + ": " + (", ".join(result["capabilities"]) or "no capabilities"))
    elif args.action == "read":
        print(read_agent(args.run_id, args.lines), end="")
    elif args.action == "write":
        text = args.text
        if text is None:
            if sys.stdin.isatty():
                raise ValueError("Provide text or pipe it over stdin")
            text = sys.stdin.read(MAX_INPUT + 1)
        write_agent(args.run_id, text)
    elif args.action == "vnc":
        view_browser(args.session, args.port, args.mcp)
    elif args.action == "forward":
        forward_port(args.session, args.port, args.local_port)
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
        for record in registry.values():
            if not launcher_alive(record):
                unregister(record)
        gc_workspaces()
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
    elif args.action == "ssh-key":
        print(ssh_key().with_suffix(".pub").read_text(), end="")
    elif args.action == "secret":
        if args.name == "slack-user-session":
            if args.session_action not in ("remove", "list"):
                require_component("slack_user")
            manage_slack_session(args.session_action, args.workspace)
            return 0
        if args.workspace is not None or args.session_action:
            raise ValueError("Only slack-user-session takes workspace arguments")
        provider = args.name.removesuffix("-token")
        if provider in INTEGRATIONS:
            require_component(provider)
        if sys.stdin.isatty():
            raise ValueError("Pipe the credential over stdin; do not put credentials on the command line")
        value = sys.stdin.read().strip()
        if not value or "\n" in value:
            raise ValueError("Expected one nonempty token")
        path = STATE / "secrets" / args.name
        if args.name == "missive-token":
            path = STATE / "services/missive/credentials/token"
        if args.name == "slack-token":
            path = STATE / "services/slack/credentials/token"
        atomic(path, value + "\n", uid=1000)
        print(f"Credential saved. Use {ADMIN}fen up; new runs will receive this MCP.")
    elif args.action == "import-google":
        require_component("gmail")
        for name in ("oauth-client.json", "token.json"):
            if name == "oauth-client.json" and not (args.directory / name).is_file():
                continue
            value = json.loads((args.directory / name).read_text())
            atomic(STATE / "services/gmail/google" / name, value, uid=1000)
        print(f"Google OAuth files imported. Use {ADMIN}fen up; new runs will receive Google tools.")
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
