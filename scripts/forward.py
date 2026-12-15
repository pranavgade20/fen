"""Forward a loopback port to a TCP port inside a run's agent container.

Agents sit on an internal network with nothing published, so each connection
is one docker exec stream into the container. No network path or firewall rule
is added.
"""
import socketserver
import subprocess
import threading

# Runs inside the agent container. localhost covers servers bound to 127.0.0.1,
# ::1 or all interfaces.
BRIDGE = r"""
const port = Number(process.argv[1]);
const s = require('net').connect(port, 'localhost');
s.on('error', error => { console.error(`fen forward: port ${port}: ${error.message}`); process.exit(1); });
process.stdin.pipe(s).pipe(process.stdout);
"""


def bridge_command(container, port):
    return ["docker", "exec", "-i", container, "node", "-e", BRIDGE, str(port)]


def handler(target):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                command = target()
            except ValueError:
                return
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as proc:
                threading.Thread(target=self.upstream, args=(proc,), daemon=True).start()
                try:
                    while data := proc.stdout.read(65536):
                        self.request.sendall(data)
                except OSError:
                    pass
                finally:
                    proc.kill()

        def upstream(self, proc):
            try:
                while data := self.request.recv(65536):
                    proc.stdin.write(data)
            except (OSError, ValueError):  # ValueError: stream already closed
                pass
            finally:
                try:
                    proc.stdin.close()  # half-close: the bridge ends its socket's write side
                except OSError:
                    pass
    return Handler


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def server(target, port):
    """Return a loopback server. target() gives the bridge command for each connection."""
    return Server(("127.0.0.1", port), handler(target))
