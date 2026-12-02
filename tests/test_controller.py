import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fen", Path(__file__).parents[1] / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)


class ControllerTests(unittest.TestCase):
    def test_allocator_handles_parallel_runs_and_holes(self):
        registry = {str(i): {"slot": i} for i in range(64)}
        self.assertIsNone(fen.next_slot(registry))
        del registry["11"]
        self.assertEqual(fen.next_slot(registry), 11)

    def test_env_cannot_override_network_and_mounts(self):
        with patch.dict(os.environ, {"COMPOSE_FILE": "/evil", "DOCKER_HOST": "tcp://evil",
                                     "FEN_STATE": "/evil", "FEN_WORKSPACE": "/etc"}):
            with patch.object(fen, "CFG", {"home": "/home/agent"}):
                env = fen.runtime_env({"run_id": "test", "agent_ip": "172.30.90.20",
                                       "browser_ip": "172.30.90.128"}, "/home/agent/project")
        self.assertNotIn("DOCKER_HOST", env)
        self.assertNotIn("FEN_STATE", env)
        self.assertEqual(env["FEN_WORKSPACE"], "/home/agent/project")
        self.assertEqual(env["FEN_AGENT_IP"], "172.30.90.20")

    def test_agent_term_falls_back_when_image_lacks_terminfo(self):
        for term, expected in [("tmux-256color", "tmux-256color"), ("xterm", "xterm"),
                               ("xterm-kitty", "xterm-256color"), ("", "xterm-256color")]:
            with patch.dict(os.environ, {"TERM": term}):
                self.assertEqual(fen.agent_term(), expected)

    def test_codex_config_rejects_remote_keys_on_fen_mcps(self):
        with tempfile.TemporaryDirectory() as home, patch.object(fen, "custom_mcps", return_value={}):
            config = Path(home) / ".codex-docker/config.toml"
            config.parent.mkdir()
            fen.check_codex_config(home)  # No config yet.
            config.write_text('[mcp_servers.playwright]\nurl = "http://old/mcp"\n'
                              '[mcp_servers.fireflies]\nenabled_tools = ["a"]\n'
                              '[mcp_servers.mine]\nurl = "http://mine/mcp"\n')
            with self.assertRaisesRegex(ValueError, r"playwright\] url") as error:
                fen.check_codex_config(home)
            self.assertNotIn("fireflies", str(error.exception))
            self.assertNotIn("mine", str(error.exception))

    def test_workspace_rejects_home_and_login_dirs_but_accepts_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            project = home / "project"
            login = home / ".codex-docker"
            project.mkdir(parents=True)
            login.mkdir()
            uid = os.getuid()
            self.assertEqual(fen.validate_workspace(project, home, uid), project)
            for path in (home, Path(tmp), login):
                with self.assertRaises(ValueError):
                    fen.validate_workspace(path, home, uid)
            (project / "link").symlink_to(login, target_is_directory=True)
            with self.assertRaises(ValueError):
                fen.validate_workspace(project / "link", home, uid)

    def test_unregistration_does_not_reuse_ip_if_docker_cannot_remove_container(self):
        record = {"agent_container": "test", "browser_container": "browser"}
        with patch.object(fen.subprocess, "run"), patch.object(fen, "inspect", return_value={"State": {}}):
            with self.assertRaises(RuntimeError):
                fen.unregister(record)


if __name__ == "__main__":
    unittest.main()
