import base64
import importlib.util
import os
from pathlib import Path
import runpy
import socket
import sys
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).parents[1]
RUN = "20261107-120000-01234567"
spec = importlib.util.spec_from_file_location("fen_vnc", ROOT / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
vnc = runpy.run_path(str(ROOT / "scripts/vnc.py"))
# Stands in for docker exec: echo the RFB stream back.
ECHO = [sys.executable, "-c", "import os\nwhile d := os.read(0, 65536): os.write(1, d)"]


def frame(data, opcode=2):
    mask = os.urandom(4)
    length = bytes([0x80 | len(data)]) if len(data) < 126 else bytes([0xFE]) + len(data).to_bytes(2, "big")
    return bytes([0x80 | opcode]) + length + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class VNCTests(unittest.TestCase):
    def setUp(self):
        self.server, self.url = vnc["server"]({"vnc.html": b"<html>", "core/rfb.js": b"export {}"},
                                              lambda: ECHO, 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.token = self.url.rsplit("path=", 1)[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def upgrade(self, path):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(f"GET /{path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
                     f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                     "Sec-WebSocket-Protocol: binary\r\n\r\n".encode())
        stream = sock.makefile("rb")
        status = stream.readline()
        headers = {}
        while (line := stream.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode().partition(":")
            headers[name.lower()] = value.strip()
        return sock, stream, status, headers

    def read_frame(self, stream):
        head = stream.read(2)
        n = head[1] & 0x7F
        if n == 126:
            n = int.from_bytes(stream.read(2), "big")
        return head[0] & 0x0F, stream.read(n)

    def test_serves_novnc_on_loopback(self):
        self.assertTrue(self.url.startswith(f"http://127.0.0.1:{self.port}/vnc.html?"))
        response = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/core/rfb.js")
        self.assertEqual(response.headers["Content-Type"], "text/javascript")
        self.assertEqual(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/").read(), b"<html>")
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/missing.js")

    def test_websocket_requires_token(self):
        sock, _, status, _ = self.upgrade("websockify")
        sock.close()
        self.assertIn(b"404", status)

    def test_relays_binary_stream_and_answers_ping(self):
        sock, stream, status, headers = self.upgrade(self.token)
        with sock:
            self.assertIn(b"101", status)
            self.assertEqual(headers["sec-websocket-protocol"], "binary")
            sock.sendall(frame(b"RFB 003.008\n"))
            self.assertEqual(self.read_frame(stream), (2, b"RFB 003.008\n"))
            large = os.urandom(5000)
            sock.sendall(frame(large))
            received = b""
            while len(received) < len(large):
                received += self.read_frame(stream)[1]
            self.assertEqual(received, large)
            sock.sendall(frame(b"hi", opcode=9))
            self.assertEqual(self.read_frame(stream), (10, b"hi"))
            sock.sendall(frame(b"", opcode=8))
            self.assertEqual(self.read_frame(stream)[0], 8)

    def test_refuses_runs_without_a_browser(self):
        record = {"run_id": RUN, "capabilities": ["docker"], "browser_container": "fen-browser-x"}
        with patch.object(fen, "active_run", return_value=record):
            with self.assertRaisesRegex(ValueError, "fen patch -a mcp:playwright " + RUN):
                fen.browser_container(RUN)
        record["capabilities"].append("mcp:playwright")
        with patch.object(fen, "active_run", return_value=record):
            self.assertEqual(fen.browser_container(RUN), "fen-browser-x")

    def test_accepts_session_numbers(self):
        sessions = [{"name": "fen-" + RUN}, {"name": "fen-20261107-130000-89abcdef"}]
        with patch.object(fen, "list_sessions", return_value=sessions):
            self.assertEqual(fen.session_run("2"), "20261107-130000-89abcdef")
            self.assertEqual(fen.session_run(RUN), RUN)
            with self.assertRaisesRegex(ValueError, "No session numbered 3"):
                fen.session_run("3")


if __name__ == "__main__":
    unittest.main()
