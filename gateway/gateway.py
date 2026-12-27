"""Single audited exit for sandbox HTTP(S), inference, MCP, and granted SSH traffic.

The kernel firewall is the enforcement boundary. This addon adds identity,
credential injection, destination checks, and request/model-call audit logs.
"""
import asyncio
import hashlib
import hmac
import functools
import inspect
import ipaddress
import json
import logging
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import runpy
import socket
import time
import uuid
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote, quote_plus

from mitmproxy import http

SENSITIVE = re.compile(r"authorization|cookie|token|secret|password|key|credential|signature", re.I)
PROVIDERS = {"api.openai.com", "api.anthropic.com"}
SLACK_USER_READS = frozenset(json.loads((Path(__file__).resolve().parents[1] / 'images/slack-reads.json').read_text()))
SLACK_USER_QUERY = frozenset({
    "_x_id", "_x_gantry", "_x_desktop_ia", "_x_ia_version", "_x_csid", "slack_route",
    "_x_version_ts", "_x_foreground", "_x_fg_v2", "_x_fg_src", "_x_fg_chk",
    "_x_frontend_build_type", "fp", "_x_num_retries",
})
LLM = runpy.run_path(str(Path(__file__).with_name('llm.py')))
SSH_PORT = 8082
SSH_CONNECT = re.compile(rb"CONNECT ([A-Za-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]")


def fail_closed(method):
    # mitmproxy normally reports addon exceptions and continues the flow.
    # A policy/audit exception must instead close the process and its sockets.
    if inspect.iscoroutinefunction(method):
        @functools.wraps(method)
        async def guarded(*args, **kwargs):
            try:
                return await method(*args, **kwargs)
            except Exception:
                os._exit(70)
    else:
        @functools.wraps(method)
        def guarded(*args, **kwargs):
            try:
                return method(*args, **kwargs)
            except Exception:
                os._exit(70)
    return guarded


class AuditHandler(logging.Handler):
    """Daily append-only files: retention is an explicit operator decision."""
    def emit(self, record):
        try:
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with open(f"/logs/{day}.jsonl", "a", encoding="utf-8") as output:
                output.write(self.format(record) + "\n")
                output.flush()
                os.fsync(output.fileno())
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        # No unaudited pass-through if the log volume is full or unwritable.
        # Docker restarts the gateway; sandboxes have no alternate exit.
        os._exit(70)


def redact_url(value):
    parts = urlsplit(value)
    # Slack's one-time upload capability is in the path, not the query.
    if parts.hostname == "files.slack.com" and parts.path.startswith("/upload/"):
        return "https://files.slack.com/upload/[REDACTED]"
    # Query values can contain OAuth codes, signed URLs, search terms, or PII.
    query = urlencode([(k, "[REDACTED]") for k, _ in parse_qsl(parts.query, keep_blank_values=True)])
    authority = parts.netloc.rsplit('@',1)[-1]
    return urlunsplit((parts.scheme, authority, parts.path, query, ""))


def redact_headers(headers):
    return [[k, "[REDACTED]" if SENSITIVE.search(k) else
             redact_url(v) if k.lower() in {"location", "referer", "content-location"} else v]
            for k, v in headers.items(multi=True)]


def slack_user_allowed(client, req):
    """Allow only workspace web API calls and tightly scoped file transfers."""
    if req.scheme != "https" or req.port != 443 or "upgrade" in req.headers:
        return False
    host = req.host.lower()
    path, separator, query = req.path.partition("?")
    if host == "files.slack.com":
        if req.method == "POST":
            return (client.get("uploads") is True and "authorization" not in req.headers and "cookie" not in req.headers
                    and req.headers.get("content-type") == "application/octet-stream"
                    and bool(re.fullmatch(r"/upload/v1/[A-Za-z0-9_+=-]+", req.path)))
        return (req.method == "GET" and path.startswith("/files-pri/")
                and ".." not in path and "%2e" not in path.lower())
    workspace_host = re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,2}slack\.com", host)
    if req.method == "GET" and not separator and (
            (host == "app.slack.com" and re.fullmatch(r"/client/[A-Z][A-Z0-9]{1,31}(?::[A-Z][A-Z0-9]{1,31})?", path))
            or (workspace_host and path == "/")):
        return True
    try:
        query_fields = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return False
    if separator and (not query_fields or any(key not in SLACK_USER_QUERY for key, _ in query_fields)):
        return False
    if (req.method != "POST" or not path.startswith("/api/")
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,2}slack\.com", host)):
        return False
    if path in {"/api/drafts.create", "/api/drafts.update", "/api/drafts.list"}:
        return client.get("drafts") is True
    if path == "/api/files.getUploadURL":
        return client.get("uploads") is True
    if path == "/api/files.completeUpload":
        length = req.headers.get("content-length", "")
        return (client.get("uploads") is True
                and req.headers.get("content-type", "").startswith("multipart/form-data; boundary=")
                and "content-encoding" not in req.headers and "transfer-encoding" not in req.headers
                and bool(re.fullmatch(r"[0-9]{1,4}", length)) and 0 < int(length) <= 8192)
    # Live patches from pre-upgrade controllers rewrite the registry without
    # "reads". A supplied list can narrow the image's read policy, never expand it.
    method = path.removeprefix("/api/")
    return method in SLACK_USER_READS and method in client.get("reads", SLACK_USER_READS)


def private_slack_upload(req):
    """Validate a single-file multipart completion without any sharing fields."""
    raw = req.raw_content or b""
    content_type = req.headers.get("content-type", "")
    match = re.fullmatch(r"multipart/form-data; boundary=([A-Za-z0-9-]{20,100})", content_type)
    if not raw or len(raw) > 8192 or not match:
        return False
    fields = {}
    for part in raw.split(b"--" + match.group(1).encode())[1:-1]:
        field = re.fullmatch(rb'\r\nContent-Disposition: form-data; name="([A-Za-z0-9_]+)"\r\n\r\n(.*?)\r\n', part, re.S)
        if not field:
            return False
        name = field.group(1).decode()
        if name in fields:
            return False
        try:
            fields[name] = field.group(2).decode("utf-8")
        except UnicodeDecodeError:
            return False
    if set(fields) - {"token", "files", "_x_reason", "_x_mode", "_x_app_name", "_x_sonic"} or "files" not in fields:
        return False
    try:
        body = json.loads(fields["files"])
    except (ValueError, RecursionError):
        return False
    if not isinstance(body, list) or len(body) != 1:
        return False
    file = body[0]
    if not isinstance(file, dict) or set(file) - {"id", "title"}:
        return False
    if not isinstance(file.get("id"), str) or not re.fullmatch(r"F[A-Z0-9]{2,30}", file["id"]):
        return False
    if "title" in file and (not isinstance(file["title"], str) or not 1 <= len(file["title"]) <= 255):
        return False
    return True


class Gateway:
    def __init__(self, config=None, audit=None):
        self.config_file = None if config is not None else Path('/config/gateway.json')
        self.config_mtime = self.config_file.stat().st_mtime_ns if self.config_file else None
        self.config = config or json.loads(Path("/config/gateway.json").read_text())
        self.clients = self.config["clients"]
        self.secrets = Path(os.environ.get("GATEWAY_SECRETS", "/secrets"))
        self.policy_file = Path(os.environ.get("FEN_POLICY", "/control/policy.json")) if config is None else None
        self.approvals = Path(os.environ.get("FEN_APPROVALS", "/approvals"))
        self.policy_mtime = None
        self.policy = {"schema_version": 1, "blocked_runs": [], "blocked_hosts": []}
        self.active = {}
        self.tunnels = {}
        self.ssh_server = None
        self.llm_calls = {}
        self.llm_directory = Path(os.environ.get('FEN_LLM_LOGS', '/logs/llm'))
        # What this process is running, for GET /version; fen publishes what it should run in /config/version.json.
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        here = Path(__file__).resolve().parent
        self.code = {name: hashlib.sha256((here / name).read_bytes()).hexdigest()
                     for name in ("gateway.py", "llm.py", "health.py") if (here / name).is_file()}
        self.version_file = Path(os.environ.get("FEN_VERSION_FILE", "/config/version.json"))
        self.watcher = None
        self.refresh_policy()
        self.audit = audit or logging.getLogger("agent-audit")
        if audit is None:
            os.umask(0o077)
            handler = AuditHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            self.audit.addHandler(handler)
            self.audit.setLevel(logging.INFO)
            self.audit.propagate = False

    def refresh_policy(self):
        if self.policy_file:
            mtime = self.policy_file.stat().st_mtime_ns
            if mtime != self.policy_mtime:
                policy = json.loads(self.policy_file.read_text())
                if policy.get("schema_version") != 1 or any(
                    not isinstance(policy.get(k), list) or
                    any(not isinstance(x, str) for x in policy[k])
                    for k in ("blocked_runs", "blocked_hosts")
                ):
                    raise ValueError("Invalid monitor policy")
                self.policy, self.policy_mtime = policy, mtime

    def blocked(self, flow):
        self.refresh_policy()
        client = flow.metadata.get("fen_client") or self.client(flow) or {}
        host = flow.request.host.lower().rstrip(".")
        current = self.client(flow) or {}
        mcp = flow.metadata.get('fen_mcp')
        return ((mcp is not None and (current.get('run_id') != client.get('run_id') or
                                     mcp not in current.get('mcps', []))) or
                client.get("run_id") in self.policy["blocked_runs"] or
                any(host == d or host.endswith("." + d) for d in self.policy["blocked_hosts"]))

    @fail_closed
    async def watch_policy(self):
        while True:
            self.refresh_policy()
            for flow in list(self.active.values()):
                if self.blocked(flow) and flow.killable:
                    self.log(flow, "terminated", reason="monitor policy")
                    self.finish_llm(flow, 'terminated')
                    flow.kill()
                    self.active.pop(flow.id, None)
            self.revoke_tunnels()
            await asyncio.sleep(0.25)

    def revoke_tunnels(self):
        # mitmproxy cannot kill raw streams in transit, so SSH has its own relay.
        for tunnel in list(self.tunnels.values()):
            current = self.client_for(tunnel["source"]) or {}
            if (current.get("run_id") != tunnel["client"].get("run_id") or
                    not self.ssh_allowed(current, tunnel["host"], tunnel["port"])):
                self.tunnel_log(tunnel, "terminated", reason="SSH grant dropped or monitor policy")
                self.tunnels.pop(tunnel["id"], None)
                for writer in tunnel["writers"]:
                    writer.close()

    @fail_closed
    async def running(self):
        self.watcher = asyncio.create_task(self.watch_policy())
        self.ssh_server = await asyncio.start_server(self.ssh_tunnel, "0.0.0.0", SSH_PORT)

    def done(self):
        if self.watcher:
            self.watcher.cancel()
        if self.ssh_server:
            self.ssh_server.close()

    def secret(self, name):
        path = self.secrets / name
        return path.read_text().strip() if path.is_file() else ""

    def client(self, flow):
        return self.client_for(flow.client_conn.peername[0])

    def client_for(self, address):
        # Adding a sandbox updates this root-owned config atomically. Existing
        # HTTP/SSE sessions stay connected; no gateway restart is required.
        if self.config_file:
            mtime = self.config_file.stat().st_mtime_ns
            if mtime != self.config_mtime:
                self.config = json.loads(self.config_file.read_text())
                self.clients = self.config['clients']
                self.config_mtime = mtime
        return self.clients.get(address)

    def log(self, flow, event, **extra):
        client = flow.metadata.get("fen_client") or self.client(flow) or {}
        self.record(client, flow.id, flow.client_conn.peername[0], event, **extra)

    def record(self, client, flow_id, source, event, **extra):
        record = dict(schema_version=1, time=time.time(), event=event, flow_id=flow_id,
                      run_id=client.get("run_id"), tool=client.get("tool"),
                      agent=client.get("name", "unknown"), role=client.get("role"),
                      source=source, **extra)
        self.audit.info(json.dumps(record, ensure_ascii=True))

    def deny(self, flow, message, status=403):
        flow.response = http.Response.make(status, json.dumps({"error": message}),
                                          {"content-type": "application/json", "cache-control": "no-store"})
        self.log(flow, "denied", reason=message)

    def start_llm(self, flow, kind, call_id=None):
        call_id = call_id or flow.id
        capture = LLM['Capture'](self.llm_directory, call_id, kind,
            lambda summary: self.log(flow, 'llm_update', call_id=call_id, llm=kind,
                url=flow.metadata.get('fen_url'), method='WS' if flow.metadata.get('fen_llm_websocket') else flow.request.method,
                transport='websocket' if flow.metadata.get('fen_llm_websocket') else 'http', **summary))
        self.llm_calls[flow.id] = capture
        return capture

    def finish_llm(self, flow, state=None):
        capture = self.llm_calls.pop(flow.id, None)
        if capture:
            if state:
                capture.data['result'] = state
            capture.save(force=True)

    def body_tap(self, capture, direction, message):
        tap = LLM['BodyTap'](capture, direction, message.headers.get('content-encoding', ''),
                             'text/event-stream' in message.headers.get('content-type', ''))
        # Stream callbacks run outside mitmproxy's event hooks; audit writes
        # retain the same fail-closed behavior as the rest of the gateway.
        return fail_closed(tap)

    async def public_address(self, host, port, private=()):
        """Resolve to one checked address. SSH may also reach the operator's ssh_networks (private)."""
        answers = await asyncio.get_running_loop().getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
        addresses = {item[4][0] for item in answers}
        if not addresses or any(not (ipaddress.ip_address(a).is_global or
                                     any(ipaddress.ip_address(a) in ipaddress.ip_network(n) for n in private)) or
            any(ipaddress.ip_address(a) in ipaddress.ip_network(n) for n in self.config.get("blocked_networks", []))
            for a in addresses):
            raise ValueError("Non-public destination")
        return sorted(addresses)[0]

    @fail_closed
    async def http_connect(self, flow):
        self.log(flow, 'connect', host=flow.request.host, port=flow.request.port)
        if self.blocked(flow):
            self.deny(flow, "Blocked by monitor policy")
            return
        if not self.client(flow) or flow.request.port != 443:
            self.deny(flow, "CONNECT is restricted to registered clients and TLS port 443")
            return
        try:
            await self.public_address(flow.request.host, flow.request.port)
        except (ValueError, OSError):
            self.deny(flow, "CONNECT destination denied")

    def ssh_allowed(self, client, host, port):
        """Agents reach the HOST:PORT their ssh:NAME grants resolved to, or any public host with
        the ssh capability, unless policy blocks the run or host."""
        self.refresh_policy()
        return (client.get("role") == "agent" and
                (client.get("ssh_any") or f"{host}:{port}" in client.get("ssh", [])) and
                client.get("run_id") not in self.policy["blocked_runs"] and
                not any(host == d or host.endswith("." + d) for d in self.policy["blocked_hosts"]))

    def tunnel_log(self, tunnel, event, **extra):
        self.record(tunnel["client"], tunnel["id"], tunnel["source"], event, **extra)

    @fail_closed
    async def ssh_tunnel(self, reader, writer):
        source = (writer.get_extra_info("peername") or ("unknown",))[0]
        tunnel = {"id": str(uuid.uuid4()), "source": source, "client": self.client_for(source) or {},
                  "writers": [writer], "sent": 0, "received": 0}
        try:
            await self.ssh_session(tunnel, reader, writer)
        finally:
            self.tunnels.pop(tunnel["id"], None)
            for stream in tunnel["writers"]:
                stream.close()

    async def ssh_session(self, tunnel, reader, writer):
        """Serve one HTTP-style CONNECT for SSH, then relay bytes without inspecting them."""
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return
        match = SSH_CONNECT.fullmatch(head.split(b"\r\n", 1)[0])
        if not match:
            return await self.ssh_refuse(tunnel, writer, 400, "Expected CONNECT HOST:PORT HTTP/1.1")
        tunnel.update(host=match[1].decode().lower().rstrip("."), port=int(match[2]), started=time.time())
        client, host, port = tunnel["client"], tunnel["host"], tunnel["port"]
        self.tunnel_log(tunnel, "connect", lane="ssh", host=host, port=port)
        if not client:
            return await self.ssh_refuse(tunnel, writer, 403, "Unknown client")
        self.refresh_policy()
        if client.get("run_id") in self.policy["blocked_runs"]:
            return await self.ssh_refuse(tunnel, writer, 403, "Blocked by monitor policy")
        if not self.ssh_allowed(client, host, port):
            return await self.ssh_refuse(tunnel, writer, 403, "SSH to this host and port is not granted to this agent")
        try:
            # Connect to the address that was checked, so DNS cannot rebind in between.
            address = await self.public_address(host, port, self.config.get("ssh_networks", []))
        except (OSError, ValueError):
            return await self.ssh_refuse(tunnel, writer, 403, "SSH destination is private; the operator can allow "
                                                              "its range with fen config ssh_networks")
        try:
            upstream_reader, upstream = await asyncio.wait_for(asyncio.open_connection(address, port), 15)
        except (OSError, asyncio.TimeoutError):
            self.tunnel_log(tunnel, "error", reason="upstream transport failure")
            return await self.ssh_respond(writer, 502, "SSH host unreachable")
        tunnel["writers"].append(upstream)
        self.tunnels[tunnel["id"]] = tunnel
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
        except OSError:
            pass
        await asyncio.gather(self.ssh_pump(tunnel, reader, upstream, "sent"),
                             self.ssh_pump(tunnel, upstream_reader, writer, "received"))
        if self.tunnels.pop(tunnel["id"], None):
            self.tunnel_log(tunnel, "tunnel_end", sent=tunnel["sent"], received=tunnel["received"],
                            duration=round(time.time() - tunnel["started"], 3))

    async def ssh_pump(self, tunnel, source, target, counter):
        try:
            while data := await source.read(65536):
                tunnel[counter] += len(data)
                target.write(data)
                await target.drain()
            if target.can_write_eof():
                target.write_eof()
        except OSError:
            for stream in tunnel["writers"]:
                stream.close()

    async def ssh_refuse(self, tunnel, writer, status, message):
        self.tunnel_log(tunnel, "denied", reason=message)
        await self.ssh_respond(writer, status, message)

    async def ssh_respond(self, writer, status, message):
        body = json.dumps({"error": message}).encode()
        try:
            writer.write(b"HTTP/1.1 %d %s\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n%s" % (
                status, {400: b"Bad Request", 403: b"Forbidden", 502: b"Bad Gateway"}[status], len(body), body))
            await writer.drain()
        except OSError:
            pass

    @fail_closed
    def tcp_start(self, flow):
        self.log(flow, 'denied', reason='Raw TCP tunnels are disabled')
        flow.kill()

    @fail_closed
    async def requestheaders(self, flow):
        client = self.client(flow)
        if client:
            flow.metadata["fen_client"] = dict(client)
        api = flow.client_conn.sockname[1] == 8081
        lane = ('mcp' if flow.request.path.startswith('/mcp/') else 'inference') if api else (
            "inference" if flow.request.host in PROVIDERS or (flow.request.host == "chatgpt.com" and flow.request.path.startswith("/backend-api/")) else "network")
        url = 'http://gateway:8081' + flow.request.path if api else flow.request.url
        kind = LLM['protocol'](flow.request.method, url)
        websocket = kind == 'responses' and flow.request.method == 'GET' and flow.request.headers.get('upgrade', '').lower() == 'websocket'
        if flow.request.method == 'GET' and not websocket:
            kind = None
        flow.metadata['fen_llm_kind'] = kind
        flow.metadata['fen_llm_websocket'] = websocket
        self.log(flow, "request", lane=lane, method=flow.request.method, url=redact_url(url),
                 headers=redact_headers(flow.request.headers), llm=kind if not websocket else None)
        flow.metadata["fen_url"] = redact_url(url)
        if not client:
            self.deny(flow, "Unknown client")
            return
        if self.blocked(flow):
            self.deny(flow, "Blocked by monitor policy")
            return
        req = flow.request
        internal = False
        if api:
            if req.headers.get("origin"):
                self.deny(flow, "Browser origins are not accepted by this API")
                return
            if client["role"] != "agent":
                self.deny(flow, "API access is restricted to agents")
                return
            token = self.secret("agents/" + client["name"])
            supplied = req.headers.get("x-agent-key", "") or req.headers.get("authorization", "").removeprefix("Bearer ") or req.headers.get("x-api-key", "")
            if not token or not hmac.compare_digest(supplied, token):
                self.deny(flow, "Invalid agent key", 401)
                return
            for key in ("authorization", "x-api-key", "x-agent-key", "cookie", "proxy-authorization"):
                req.headers.pop(key, None)
            path = urlsplit(req.path).path
            if path == "/health":
                flow.response = http.Response.make(200, b'{"status":"ok"}', {"content-type":"application/json"})
                return
            if path == "/version":
                flow.response = http.Response.make(200, json.dumps(self.version(), indent=2).encode(),
                                                   {"content-type": "application/json", "cache-control": "no-store"})
                return
            if path.startswith("/openai/v1/") or path.startswith("/anthropic/v1/"):
                provider = path.split("/")[1]
                key = self.secret(provider + "-key")
                if not key:
                    self.deny(flow, provider + " API key is not configured", 503)
                    return
                req.path = req.path[len(provider)+1:]
                req.host = "api.openai.com" if provider == "openai" else "api.anthropic.com"
                req.port, req.scheme = 443, "https"
                req.headers["authorization" if provider == "openai" else "x-api-key"] = ("Bearer " if provider == "openai" else "") + key
            elif path.startswith("/mcp/"):
                name = path[len("/mcp/"):]
                flow.metadata['fen_mcp'] = name
                if name not in client.get("mcps", []):
                    self.deny(flow, "MCP is not granted to this agent")
                    return
                # Instances such as gmail_2 reuse their base route; each playwright_N has its own browser.
                base = client.get("instances", {}).get(name, name)
                route = client.get("custom_mcps", {}).get(name) or self.config["mcps"].get(base)
                if base == "playwright":
                    host = client.get("browsers", {}).get(name)
                    route = host and {"host": host, "port": 8931, "scheme": "http", "path": "/mcp", "internal": True}
                    # Browser secrets stay here: an approved call gets the value, and responses are redacted.
                    flow.metadata["fen_browser"] = True
                    req.headers.pop("accept-encoding", None)  # keep responses plain so they can be redacted
                if not route:
                    self.deny(flow, "Unknown MCP", 404)
                    return
                internal = route.get("internal", False)
                req.host, req.port, req.scheme, req.path = route["host"], route["port"], route["scheme"], route["path"]
                if route.get("secret"):
                    key = self.secret(route["secret"])
                    if not key:
                        self.deny(flow, "MCP credential is not configured", 503)
                        return
                    req.headers["authorization"] = "Bearer " + key
                for key, value in route.get("headers", {}).items():
                    req.headers[key] = value
                if route.get("confirm_tools"):
                    flow.metadata["fen_confirm"] = list(route["confirm_tools"])
            else:
                self.deny(flow, "Unknown gateway route", 404)
                return
        else:
            if req.port not in (80, 443) or req.scheme not in ("http", "https"):
                self.deny(flow, "Only HTTP(S) on ports 80 and 443 is allowed")
                return
            if client["role"] == "service":
                host = req.host.lower().rstrip(".")
                if not any(host == d or host.endswith("." + d) for d in client["domains"]):
                    self.deny(flow, "Service destination is not allowed")
                    return
                if client["name"] == "slack_user" and not slack_user_allowed(client, req):
                    self.deny(flow, "Slack user API method is not allowed")
                    return
                if client["name"] == "slack_user" and req.path.partition("?")[0] == "/api/files.completeUpload":
                    flow.metadata["fen_private_upload"] = True
        req.headers.pop("proxy-authorization", None)
        req.headers.pop("x-agent-key", None)
        # Do not trust an independently supplied Host header. Keep mitmproxy's
        # logical hostname intact across pooled CONNECT/HTTP2 requests. The
        # kernel checks actual destination IPs, including after DNS rebinding.
        req.host_header = req.host + (":" + str(req.port) if req.port not in (80, 443) else "")
        try:
            if not internal:
                await self.public_address(req.host, req.port)
        except (OSError, ValueError):
            self.deny(flow, "Upstream destination denied")
            return
        flow.metadata["route"] = req.host
        if self.blocked(flow):
            self.deny(flow, "Upstream blocked by monitor policy")
            return
        self.active[flow.id] = flow
        if self.gated(flow) or flow.metadata.get("fen_private_upload"):
            req.stream = False  # Validate the body before any of it reaches the upstream.
        else:
            req.stream = self.body_tap(self.start_llm(flow, kind), 'request', req) if kind and not websocket else True

    @fail_closed
    async def request(self, flow):
        if flow.metadata.get("fen_private_upload") and not flow.response:
            if not private_slack_upload(flow.request):
                self.deny(flow, "Only private Slack uploads are allowed")
            return
        # Covers non-streamed synthetic/replayed bodies as well as normal EOF.
        capture = self.llm_calls.get(flow.id)
        if capture and capture.data['request'] is None and flow.request.raw_content:
            capture.request(flow.request.raw_content[:LLM['PAYLOAD_LIMIT']],
                            flow.request.headers.get('content-encoding', ''),
                            len(flow.request.raw_content) > LLM['PAYLOAD_LIMIT'])
        if self.gated(flow) and not flow.response:
            await self.confirm(flow)

    @staticmethod
    def gated(flow):
        return bool(flow.metadata.get("fen_confirm")) or bool(flow.metadata.get("fen_browser"))

    def browser_secrets(self):
        """NAME=value lines of /secrets/browser.env (dotenv), read on each use; only the gateway can read it."""
        try:
            lines = (self.secrets / "browser.env").read_text().splitlines()
        except (OSError, UnicodeDecodeError):
            return {}
        values = {}
        for line in lines:
            name, sep, value = line.partition("=")
            name = name.strip()
            name = name[len("export "):].strip() if name.startswith("export ") else name
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if sep and value and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                values[name] = value
        return values

    @staticmethod
    def secret_forms(secrets):
        """(bytes, placeholder) for each value as it may appear in a response: raw, JSON, JS-quoted, URL-encoded."""
        forms = {}
        for name, value in secrets.items():
            base = {value, value.replace("\\", "\\\\").replace("'", "\\'"), quote(value, safe=""), quote_plus(value)}
            for text in list(base):
                base.add(json.dumps(text)[1:-1])
                base.add(json.dumps(text, ensure_ascii=False)[1:-1])
            for text in base:
                if len(text) >= 4:
                    forms[text.encode()] = f"<secret>{name}</secret>".encode()
        return sorted(forms.items(), key=lambda item: -len(item[0]))

    def redactor(self, secrets):
        """A response stream filter that replaces secret values, holding back a tail so a split value is caught."""
        forms = self.secret_forms(secrets)
        keep = max((len(form) for form, _ in forms), default=1) - 1
        carry = b""
        def stream(chunk):
            nonlocal carry
            data = carry + chunk
            for form, placeholder in forms:
                data = data.replace(form, placeholder)
            if not chunk or not keep:
                carry = b""
                return data
            carry = data[-keep:]
            return data[:-keep]
        return stream

    @staticmethod
    def secrets_used(value, names):
        """Secret names mentioned anywhere in a tool call's arguments."""
        found, stack = set(), [value]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str):
                found.update(name for name in names if name in item)
        return sorted(found)

    def tool_error(self, flow, call, text):
        result = {"isError": True, "content": [{"type": "text", "text": text}]}
        flow.response = http.Response.make(200, json.dumps({"jsonrpc": "2.0", "id": call.get("id"), "result": result}),
                                           {"content-type": "application/json", "cache-control": "no-store"})

    def version(self):
        """The installed Fen version (no paths or hosts) and whether this gateway process runs that code."""
        try:
            installed = json.loads(self.version_file.read_text())
        except (OSError, ValueError):
            installed = {}
        expected = installed.pop("gateway_code", None)
        return {"installed": installed,
                "gateway": {"started_at": self.started_at, "code": self.code,
                            # None: fen hasn't published the expected code yet (older fen, or no build/up since).
                            "runs_installed_code": None if not expected else expected == self.code}}

    async def confirm(self, flow):
        """Ask the run's approver before forwarding a tools/call for a route's confirm_tools.

        The agent can't skip this: it runs in the gateway, after authentication and before the MCP's
        credential is used. Anything unclear (bad JSON, batches, no approver) is refused.
        """
        names = set(flow.metadata.get("fen_confirm") or ())
        browser = bool(flow.metadata.get("fen_browser"))
        secret_values = self.browser_secrets() if browser else {}
        try:
            raw = flow.request.get_content(strict=False) or b""
        except ValueError:
            raw = None
        if raw == b"":
            return
        try:
            body = json.loads(raw) if raw is not None else None
        except ValueError:
            body = None
        if not isinstance(body, (dict, list)):
            self.deny(flow, "MCP request body must be JSON", 400)
            return
        messages = body if isinstance(body, list) else [body]
        tool_calls = [m for m in messages if isinstance(m, dict) and m.get("method") == "tools/call"
                      and isinstance(m.get("params"), dict)]
        reasons = {}
        if browser:
            # The agent's bridge adds an optional `reason` to every browser tool; Playwright doesn't know it.
            for m in tool_calls:
                arguments = m["params"].get("arguments")
                if isinstance(arguments, dict) and "reason" in arguments:
                    reasons[id(m)] = arguments.pop("reason")
            if reasons:
                flow.request.set_content(json.dumps(body).encode())
        used = {id(m): self.secrets_used(m["params"].get("arguments"), secret_values) for m in tool_calls} if browser else {}
        calls = [m for m in tool_calls if m["params"].get("name") in names or used.get(id(m))]
        if not calls:
            return
        if isinstance(body, list):
            self.deny(flow, "Tools that need confirmation can't be called in a JSON-RPC batch", 400)
            return
        call = calls[0]
        mcp, tool = flow.metadata.get("fen_mcp"), call["params"]["name"]
        arguments = call["params"].get("arguments")
        arguments = arguments if isinstance(arguments, dict) else {}
        secrets = used.get(id(call))
        if secrets and tool not in ("browser_type", "browser_fill_form"):
            self.log(flow, "mcp_confirmation", mcp=mcp, mcp_tool=tool, secrets=secrets, behavior="deny")
            self.tool_error(flow, call, "Not run: browser secrets can only be typed into a field, with browser_type "
                            "(text) or browser_fill_form (value) set to exactly the secret's name.")
            return
        if secrets:
            reason = reasons.get(id(call))
            if not isinstance(reason, str) or not reason.strip():
                self.log(flow, "mcp_confirmation", mcp=mcp, mcp_tool=tool, secrets=secrets, behavior="deny")
                self.tool_error(flow, call, "Not run: this call uses the browser secret(s) " + ", ".join(secrets) +
                                ". Repeat it with a `reason` argument saying which site and task the login is for; "
                                "a person is then asked to Allow or Deny.")
                return
            request = {"tool_name": f"mcp__{mcp}__{tool}", "mcp_server": mcp, "permission_mode": "browser_secret",
                       "tool_input": {"reason": reason.strip()[:1000], "secrets_used": secrets, **arguments}}
        else:
            request = {"tool_name": f"mcp__{mcp}__{tool}", "tool_input": arguments,
                       "mcp_server": mcp, "permission_mode": "mcp_confirmation"}
        decision = await self.ask_approver(flow, request)
        allowed = decision.get("behavior") == "allow"
        self.log(flow, "mcp_confirmation", mcp=mcp, mcp_tool=tool, behavior="allow" if allowed else "deny",
                 **({"secrets": secrets} if secrets else {}))
        if allowed:
            if secrets:
                # Only now does the browser get the value; the agent's own request held just the name.
                if tool == "browser_type" and arguments.get("text") in secret_values:
                    arguments["text"] = secret_values[arguments["text"]]
                for field in arguments.get("fields") or [] if tool == "browser_fill_form" else []:
                    if isinstance(field, dict) and field.get("value") in secret_values:
                        field["value"] = secret_values[field["value"]]
                flow.request.set_content(json.dumps(body).encode())
            return
        message = decision.get("message") or "Denied"
        self.tool_error(flow, call, f"Not run: this tool needs a person's confirmation. {message}")

    async def ask_approver(self, flow, request):
        run_id = (flow.metadata.get("fen_client") or {}).get("run_id") or ""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id) or run_id.startswith("."):
            return {"behavior": "deny", "message": "Unknown run."}
        path = self.approvals / (run_id + ".sock")
        if not path.exists():
            return {"behavior": "deny", "message": "This run has no approver to ask."}
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path), limit=1 << 20), 10)
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), 3700)
            finally:
                writer.close()
            response = json.loads(line)
        except (OSError, ValueError, asyncio.TimeoutError):
            return {"behavior": "deny", "message": "The approver could not be reached."}
        if not isinstance(response, dict) or not response.get("ok") or not isinstance(response.get("result"), dict):
            error = response.get("error") if isinstance(response, dict) else None
            return {"behavior": "deny", "message": str(error or "The approver gave no decision.")[:200]}
        return response["result"]

    @fail_closed
    def responseheaders(self, flow):
        self.log(flow, "response_headers", status=flow.response.status_code,
                 url=flow.metadata.get("fen_url"), route=flow.metadata.get("route"),
                 headers=redact_headers(flow.response.headers))
        # SSE, downloads, and uploads must not be buffered in memory.
        capture = self.llm_calls.get(flow.id)
        flow.response.stream = self.body_tap(capture, 'response', flow.response) if capture else True
        if flow.metadata.get("fen_browser"):
            secrets = self.browser_secrets()
            if secrets:
                flow.response.stream = self.redactor(secrets)

    @fail_closed
    def response(self, flow):
        capture = self.llm_calls.get(flow.id)
        if capture and flow.response.raw_content:
            tap = self.body_tap(capture, 'response', flow.response)
            tap(flow.response.raw_content)
            tap(b'')
        self.finish_llm(flow)
        self.log(flow, "complete", status=flow.response.status_code)
        if not flow.websocket:
            self.active.pop(flow.id, None)

    @fail_closed
    def websocket_message(self, flow):
        if not flow.metadata.get('fen_llm_websocket'):
            return
        message = flow.websocket.messages[-1]
        if not message.is_text:
            return
        value = LLM['json_object'](message.content) if len(message.content) <= 16 * LLM['PAYLOAD_LIMIT'] else None
        if not value:
            capture = self.llm_calls.get(flow.id)
            if capture:
                capture.note('Malformed or oversized WebSocket message omitted (limit 16 MiB).')
                capture.save(force=True)
            return
        if message.from_client:
            if value.get('type') != 'response.create':
                return
            self.finish_llm(flow, 'interrupted')
            # Codex also sends generation-free connection warmups.
            if value.get('generate') is False:
                return
            number = flow.metadata.get('fen_llm_turn', 0) + 1
            flow.metadata['fen_llm_turn'] = number
            call_id = flow.id + '-' + str(number)
            self.log(flow, 'llm_start', call_id=call_id, llm='responses', method='WS',
                     url=flow.metadata.get('fen_url'), lane='inference', transport='websocket')
            capture = self.start_llm(flow, 'responses', call_id)
            capture.request(message.content[:LLM['PAYLOAD_LIMIT']], truncated=len(message.content) > LLM['PAYLOAD_LIMIT'])
        else:
            capture = self.llm_calls.get(flow.id)
            if capture:
                capture.response(value)
                if capture.finished:
                    self.finish_llm(flow)

    @fail_closed
    def websocket_end(self, flow):
        self.finish_llm(flow, 'interrupted')
        self.log(flow, "websocket_end")
        self.active.pop(flow.id, None)

    @fail_closed
    def error(self, flow):
        self.finish_llm(flow, 'error')
        self.log(flow, "error", reason="upstream transport failure")
        self.active.pop(flow.id, None)


if os.environ.get("GATEWAY_TESTING") != "1":
    try:
        addons = [Gateway()]
    except Exception:
        os._exit(70)
