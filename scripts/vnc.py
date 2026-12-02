"""Serve a run's browser display to a local noVNC page.

x11vnc listens only on a Unix socket inside the browser container, so neither
the pages it renders nor other containers can reach it. Each viewer gets one
docker exec stream carrying raw RFB; this server adds noVNC and WebSockets.
"""
import base64
import hashlib
import http.server
import io
import mimetypes
import secrets
import socketserver
import struct
import subprocess
import tarfile
import threading

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 1024 * 1024
# Runs inside the browser container as its user. x11vnc starts on first use;
# -bg returns once its socket accepts connections.
BRIDGE = r"""
const net = require('net'), fs = require('fs'), {spawnSync} = require('child_process');
const path = '/tmp/vnc.sock';
function attach(started) {
  const vnc = net.connect(path);
  vnc.once('error', error => {
    if (started) { console.error('fen vnc: ' + error.message); process.exit(1); }
    if (error.code === 'ECONNREFUSED') fs.rmSync(path, {force: true});
    spawnSync('x11vnc', ['-display', ':99', '-forever', '-shared', '-nopw', '-noipv6', '-quiet',
                         '-rfbport', '0', '-unixsock', path, '-bg', '-o', '/tmp/vnc.log'],
              {stdio: 'ignore'});
    attach(true);
  });
  vnc.once('connect', () => {
    vnc.removeAllListeners('error');
    vnc.on('error', () => process.exit());
    vnc.on('close', () => process.exit());
    process.stdin.on('end', () => process.exit());
    process.stdin.pipe(vnc);
    vnc.pipe(process.stdout);
  });
}
attach(false);
"""


def bridge_command(container):
    return ["docker", "exec", "-i", container, "node", "-e", BRIDGE]


def novnc(container):
    """Read noVNC's static files from the browser image."""
    archive = subprocess.run(["docker", "exec", container, "tar", "-chf", "-", "-C", "/usr/share/novnc", "."],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {member.name.removeprefix("./"): tar.extractfile(member).read()
                for member in tar.getmembers() if member.isfile()}


def handler(files, token, target):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if self.headers.get("Upgrade", "").lower() == "websocket":
                # The random path keeps other local web pages off the display.
                if not secrets.compare_digest(path, "/" + token):
                    return self.send_error(404)
                return self.viewer()
            body = files.get(path.lstrip("/") or "vnc.html")
            if body is None:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def viewer(self):
            try:
                command = target()
            except ValueError as error:
                return self.send_error(503, str(error))
            key = self.headers.get("Sec-WebSocket-Key", "")
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept",
                             base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode())
            offered = [p.strip() for p in self.headers.get("Sec-WebSocket-Protocol", "").split(",")]
            if "binary" in offered:
                self.send_header("Sec-WebSocket-Protocol", "binary")
            self.end_headers()
            self.close_connection = True
            lock = threading.Lock()

            def send(opcode, data):
                n = len(data)
                length = bytes([n]) if n < 126 else (struct.pack("!BH", 126, n) if n < 65536
                                                     else struct.pack("!BQ", 127, n))
                with lock:
                    self.wfile.write(bytes([0x80 | opcode]) + length + data)
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as proc:
                threading.Thread(target=self.upstream, args=(proc, send), daemon=True).start()
                try:
                    while data := proc.stdout.read(65536):
                        send(2, data)
                    send(8, b"")
                except OSError:
                    pass
                finally:
                    proc.kill()

        def upstream(self, proc, send):
            try:
                while len(head := self.rfile.read(2)) == 2:
                    opcode, n = head[0] & 0x0F, head[1] & 0x7F
                    if n == 126:
                        n = struct.unpack("!H", self.rfile.read(2))[0]
                    elif n == 127:
                        n = struct.unpack("!Q", self.rfile.read(8))[0]
                    if n > MAX_FRAME:
                        break
                    mask = self.rfile.read(4) if head[1] & 0x80 else bytes(4)
                    data = self.rfile.read(n)
                    data = (int.from_bytes(data, "big") ^
                            int.from_bytes((mask * (n // 4 + 1))[:n], "big")).to_bytes(n, "big")
                    if opcode == 8:
                        break
                    elif opcode == 9:
                        send(10, data)
                    elif opcode in (0, 1, 2):
                        # RFB is a byte stream; message boundaries carry no meaning.
                        proc.stdin.write(data)
            except (OSError, ValueError, struct.error):  # ValueError: viewer already closed
                pass
            finally:
                proc.kill()  # ends the downstream loop and closes the viewer
    return Handler


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def server(files, target, port):
    """Return a loopback server and its viewer URL. target() gives the bridge command."""
    token = secrets.token_urlsafe(16)
    result = Server(("127.0.0.1", port), handler(files, token, target))
    port = result.server_address[1]
    return result, f"http://127.0.0.1:{port}/vnc.html?autoconnect=1&resize=scale&path={token}"
