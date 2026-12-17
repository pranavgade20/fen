"""macOS (Docker Desktop) controller paths. These run on any POSIX host."""
import importlib.util
import json
import os
from pathlib import Path
import runpy
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fen", Path(__file__).parents[1] / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
ROOT = Path(__file__).parents[1]


class MacOSTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(fen, "MACOS", True).start()
        patch.object(fen, "OPERATOR_UID", os.getuid()).start()

    def test_firewall_admits_replies_statelessly_in_the_bridge_table(self):
        with patch.object(fen, "CFG", {"prefix": "172.30.90", "egress_prefix": "172.30.91",
                                       "blocked_networks": []}):
            text = fen.firewall_text()
        bridge = text.split("table bridge fen {", 1)[1]
        # Docker Desktop's kernel rejects ct expressions in the bridge family.
        self.assertNotIn("ct state", bridge)
        self.assertIn("ip saddr 172.30.90.2 tcp sport { 8080,8081,8082 } accept", bridge)
        self.assertIn("ip saddr { 172.30.90.5,172.30.90.128-172.30.90.254 } ip daddr 172.30.90.2 tcp sport 8931 accept", bridge)
        self.assertIn("ip saddr 172.30.90.2 ip daddr { 172.30.90.5,172.30.90.128-172.30.90.254 } tcp dport 8931 accept", bridge)
        self.assertTrue(bridge.rstrip().endswith("}"))
        self.assertIn("counter drop", bridge)

    def test_compose_adds_the_docker_desktop_overlay(self):
        args = fen.compose_args("ps")
        self.assertEqual(args[args.index(str(ROOT / "compose.yaml")) + 1:], ["-f", str(ROOT / "compose.macos.yaml"), "ps"])

    def test_tcp_request_server_requires_token(self):
        def call(port, lines):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
                connection.sendall(b"".join(line + b"\n" for line in lines))
                return connection.makefile("rb").readline()

        with fen.request_server(None, lambda request: {"echo": request}, token="secret") as port:
            self.assertEqual(json.loads(call(port, [b"secret", b'{"a": 1}'])),
                             {"ok": True, "result": {"echo": {"a": 1}}})
            self.assertEqual(call(port, [b"wrong", b'{"a": 1}']), b"")

    def test_workspace_walk_rejects_symlinks_and_recheck_detects_swaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "project/inner").mkdir(parents=True)
            (root / "elsewhere").mkdir()
            (root / "link").symlink_to(root / "elsewhere")
            with fen.open_directory(root, Path("project/inner")) as fd:
                info = os.fstat(fd)
            with self.assertRaisesRegex(ValueError, "without symlinks"):
                with fen.open_directory(root, Path("link")):
                    pass
            data = {"workspace": str(root / "project"), "device": os.stat(root / "project").st_dev,
                    "inode": os.stat(root / "project").st_ino}
            fen.verify_workspace(data)
            self.assertEqual(info.st_ino, os.stat(root / "project/inner").st_ino)
            (root / "project").rename(root / "moved")
            (root / "project").symlink_to(root / "moved")
            with self.assertRaisesRegex(ValueError, "symlinks"):
                fen.verify_workspace(data)
            (root / "project").unlink()
            (root / "project").mkdir()
            with self.assertRaisesRegex(ValueError, "Workspace changed"):
                fen.verify_workspace(data)

    def test_pin_and_claim_record_identity_without_mounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project = base / "project"
            project.mkdir()
            run_id = "20261022-120000-01234567"
            with patch.object(fen, "STATE", base / "state"), \
                    patch.object(fen, "process_start", return_value="start"), \
                    patch.object(fen, "boot_id", return_value="boot"), \
                    patch.object(fen, "bind_directory", side_effect=AssertionError("no mounts on macOS")):
                (base / "state").mkdir()
                with fen.open_directory(Path("/"), project.relative_to("/")) as fd:
                    fen.pin_workspace(fd, run_id, project)
                self.assertEqual(fen.claim_workspace(run_id), project)
                self.assertEqual(fen.workspace_source(run_id), project)
                fen.release_workspace(run_id)
                self.assertFalse((base / "state/workspaces" / run_id).exists())

    def test_relay_forwards_to_tcp_with_token_preamble(self):
        Relay = runpy.run_path(str(ROOT / "scripts/socket_relay.py"))["Relay"]
        received = []
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def accept():
            connection, _ = server.accept()
            with connection, connection.makefile("rwb") as stream:
                received.append(stream.readline())
                received.append(stream.readline())
                stream.write(b"reply\n")

        thread = threading.Thread(target=accept)
        thread.start()
        with tempfile.TemporaryDirectory() as tmp, patch("os.chown"):
            relay = Relay(Path(tmp) / "r.sock", ("127.0.0.1", server.getsockname()[1]), b"token\n")
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(str(Path(tmp) / "r.sock"))
                    client.sendall(b"request\n")
                    self.assertEqual(client.makefile("rb").readline(), b"reply\n")
            finally:
                relay.close()
        thread.join(5)
        self.assertEqual(received, [b"token\n", b"request\n"])


if __name__ == "__main__":
    unittest.main()
