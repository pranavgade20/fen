import http.server
import importlib.util
from pathlib import Path
import runpy
import shutil
import socket
import sys
import threading
import unittest
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).parents[1]
RUN = "20261107-120000-01234567"
spec = importlib.util.spec_from_file_location("fen_forward", ROOT / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
forward = runpy.run_path(str(ROOT / "scripts/forward.py"))
# Stands in for docker exec: echo the stream back.
ECHO = [sys.executable, "-c", "import os\nwhile d := os.read(0, 65536): os.write(1, d)"]


class ForwardTests(unittest.TestCase):
    def serve(self, target):
        server = forward["server"](target, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.serve(lambda: ECHO)[0], "127.0.0.1")

    def test_relays_both_directions_and_half_close(self):
        with socket.create_connection(self.serve(lambda: ECHO), timeout=5) as sock:
            large = bytes(range(256)) * 1000
            sock.sendall(large)
            sock.shutdown(socket.SHUT_WR)
            received = b""
            while data := sock.recv(65536):
                received += data
            self.assertEqual(received, large)

    def test_closes_connection_when_target_is_unavailable(self):
        def unavailable():
            raise ValueError("Unknown active run: " + RUN)
        with socket.create_connection(self.serve(unavailable), timeout=5) as sock:
            self.assertEqual(sock.recv(1), b"")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_bridge_reaches_http_server(self):
        class Hello(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"hello")

            def log_message(self, *args):
                pass
        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hello)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        # The docker exec prefix is all that differs from the real command.
        command = forward["bridge_command"]("fen-" + RUN, upstream.server_address[1])
        self.assertEqual(command[:4], ["docker", "exec", "-i", "fen-" + RUN])
        host, port = self.serve(lambda: command[4:])
        self.assertEqual(urllib.request.urlopen(f"http://{host}:{port}/", timeout=10).read(), b"hello")

    def test_forwards_to_the_agent_container(self):
        record = {"run_id": RUN, "agent_container": "fen-" + RUN}
        calls = []
        server = unittest.mock.MagicMock(server_address=("127.0.0.1", 3000))
        server.__enter__.return_value = server

        def make(target, port):
            calls.append((target(), port))
            return server
        with (patch.object(fen, "active_run", return_value=record),
              patch.object(fen.runpy, "run_path", return_value={**forward, "server": make})):
            fen.forward_port(RUN, 3000, None)
            fen.forward_port(RUN, 3000, 8080)
        self.assertEqual(calls[0], (forward["bridge_command"]("fen-" + RUN, 3000), 3000))
        self.assertEqual(calls[1][1], 8080)
        self.assertEqual(server.serve_forever.call_count, 2)


if __name__ == "__main__":
    unittest.main()
