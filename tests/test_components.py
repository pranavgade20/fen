"""Installer and controller agree on the components a host should use."""
import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fen, install, catalog = map(module, ["fen", "install", "components"])


class ComponentTests(unittest.TestCase):
    def test_slack_user_read_methods_match_gateway_policy(self):
        policy = ROOT / catalog.INTEGRATIONS["slack_user"]["source"] / "slack-reads.json"
        if not (policy.parent / "package.json").exists():
            self.skipTest("Slack User MCP submodule is not initialized")
        self.assertCountEqual(json.loads(policy.read_text()), fen.SLACK_USER_READS)

    def test_numbered_menu_toggles_and_cancels(self):
        number = str(list(catalog.COMPONENTS).index("gmail") + 1)
        with patch.dict(os.environ, TERM="dumb"), patch("sys.stdout", io.StringIO()), \
                patch("builtins.input", side_effect=["1", "", "invalid", f"1,{number}", "", "q"]):
            self.assertEqual(catalog.choose(["codex"]), ["codex", "gmail"])
            with self.assertRaises(KeyboardInterrupt):
                catalog.choose(["codex"])

    def test_checklist_space_and_arrows_and_at_least_one_agent(self):
        from unittest.mock import Mock
        import curses
        screen = Mock()
        screen.getmaxyx.return_value = 24, 80
        screen.getch.side_effect = [32, 10, curses.KEY_DOWN, 32, 10]
        with patch.object(curses, "curs_set"):
            self.assertEqual(catalog.checklist(screen, {"codex"}, curses), ["claude"])
        self.assertIn("Integrations", [call.args[2] for call in screen.addnstr.call_args_list])

    def test_selected_services_and_capabilities_require_both_selection_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, "STATE", Path(tmp)), \
                patch.object(fen, "CFG", {"components": ["codex", "gmail", "fireflies", "slack_user"]}), \
                patch.object(fen, "MACOS", False), patch.object(fen, "install_firewall"), \
                patch.object(fen, "custom_mcps", return_value={}), patch.object(fen, "compose") as compose:
            self.assertEqual(fen.build_services(), ["gateway", "codex", "gmail", "slack-user"])
            self.assertEqual(fen.enabled_mcps(), [])
            for key in ("gmail", "missive", "airtable", "fireflies"):
                path = Path(tmp) / catalog.INTEGRATIONS[key]["credential"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertEqual(fen.select_capabilities([]), ["mcp:fireflies", "mcp:gmail"])
            with self.assertRaisesRegex(ValueError, "fen update --select"):
                fen.select_capabilities([("add", "mcp:missive")])
            with patch.dict(fen.CFG, prefix="172.30.90", blocked_networks=[]), patch.object(fen, "chown"):
                fen.render_registry()
            gateway = json.loads((Path(tmp) / "config/gateway.json").read_text())
            self.assertEqual(set(gateway["mcps"]), {"gmail", "slack_user", "fireflies"})
            self.assertEqual(set(gateway["clients"]), {"172.30.90.3", "172.30.90.7"})
            self.assertEqual(gateway["mcps"]["fireflies"]["secret"], "fireflies-token")
            self.assertTrue((Path(tmp) / catalog.INTEGRATIONS["missive"]["credential"]).exists())
            with self.assertRaisesRegex(ValueError, "fen update --select"):
                fen.require_component("claude")
            with patch.object(fen, "chown"):
                fen.up()
            self.assertTrue((Path(tmp) / "config/version.json").is_file())
            self.assertIn("missive", compose.call_args_list[0].args)
            self.assertIn("gmail", compose.call_args.args)
            self.assertNotIn("missive", compose.call_args.args)
            with patch.object(fen, "MACOS", True):
                self.assertIn("vm", fen.build_services())

    def test_init_saves_components_and_maps_agent_ownership_only_on_linux(self):
        for mac in (False, True):
            with self.subTest(mac=mac), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(fen, "MACOS", mac), patch.object(fen, "ROOT", Path(tmp)), \
                    patch.object(fen, "STATE", None), patch.object(fen, "CFG", {}), \
                    patch.object(fen, "SETTINGS", Path(tmp) / "host.json"), patch.object(fen, "locked"), \
                    patch.object(fen, "prepare_ca"), patch.object(fen, "render_registry"), \
                    patch.object(fen, "install_firewall"), patch.object(fen, "command"), \
                    patch.object(fen, "chown"), patch.object(Path, "home", return_value=Path(tmp)), \
                    patch.object(fen.pwd, "getpwnam", return_value=argparse.Namespace(
                        pw_uid=os.getuid() if mac else 1201, pw_gid=2302, pw_dir=tmp)):
                args = argparse.Namespace(user="operator", prefix="172.30.90", egress_prefix="172.30.91",
                                          state=Path(tmp) / "state", blocked_network=[],
                                          components="claude,playwright,openaiDeveloperDocs")
                real_atomic = fen.atomic

                def write(path, *args, **kw):
                    if Path(path).is_relative_to(tmp):
                        real_atomic(path, *args, **kw)

                with patch.object(fen, "atomic", side_effect=write):
                    fen.init(args)
                self.assertEqual(json.loads(fen.SETTINGS.read_text())["components"], ["claude", "playwright"])
                self.assertEqual(json.loads((Path(tmp) / "components.json").read_text()), ["claude", "playwright"])
                self.assertFalse((Path(tmp) / "state/services").exists())
                env = (Path(tmp) / ".env").read_text()
                self.assertIn("FEN_AGENT_UID=1000" if mac else "FEN_AGENT_UID=1201", env)
                self.assertIn("FEN_AGENT_GID=1000" if mac else "FEN_AGENT_GID=2302", env)
                with self.assertRaisesRegex(ValueError, "not installed"):
                    fen.main(["run", "codex"])

    def test_existing_docker_plugins_are_not_replaced(self):
        with patch.object(Path, "is_dir", return_value=True), \
                patch.object(install.shutil, "which", return_value="/usr/bin/tool"), \
                patch.object(install, "available", return_value=True), patch.object(install, "command") as command, \
                patch.object(install.pwd, "getpwnam", return_value=argparse.Namespace(pw_uid=1111, pw_gid=2222)):
            install.install_linux("developer")
            self.assertNotIn("docker.io", command.call_args.args)
            self.assertNotIn("docker-compose", command.call_args.args)

    def test_apt_uses_native_plugins_and_rejects_legacy_compose(self):
        versions = {"docker.io": "28.0", "docker-compose": "1.29", "docker-buildx": "0.17"}

        def policy(*args, **kw):
            version = versions.get(args[-1], "(none)")
            return subprocess.CompletedProcess(args, 0, f"  Candidate: {version}\n")

        with patch.object(install, "command", side_effect=policy):
            self.assertIsNone(install.apt_candidate("docker-compose"))
            versions["docker-compose-v2"] = "2.40"
            self.assertEqual(install.docker_apt_packages(False, False, False),
                             ["docker.io", "docker-compose-v2", "docker-buildx"])

    def test_apt_fallback_is_scoped_to_fresh_installs_and_cleans_up_failed_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "apt/sources.list.d").mkdir(parents=True)
            (root / "os-release").write_text("ID=debian\nVERSION_CODENAME=bookworm\n")
            key = root / "apt/keyrings/fen-docker.asc"
            repo = root / "apt/sources.list.d/fen-docker.sources"

            def simulate(*args, **kw):
                if args[:2] == ("apt-get", "update"):
                    raise subprocess.CalledProcessError(1, args)
                return subprocess.CompletedProcess(args, 0, "arm64" if args[0] == "dpkg" else b"test key")

            with patch.object(install, "Path", side_effect=lambda path: root / Path(path).relative_to("/etc")), \
                    patch.object(install, "apt_candidate", return_value=None), \
                    patch.object(install, "command", side_effect=simulate) as run:
                with self.assertRaises(ValueError):
                    install.docker_apt_packages(True, False, False)
                run.assert_not_called()
                with self.assertRaises(subprocess.CalledProcessError):
                    install.docker_apt_packages(False, False, False)
                self.assertFalse(repo.exists())
                self.assertFalse(key.exists())
                run.side_effect = lambda *args, **kw: None if args[:2] == ("apt-get", "update") else simulate(*args)
                self.assertIn("docker-compose-plugin", install.docker_apt_packages(False, False, False))
                self.assertIn("Signed-By: " + str(key), repo.read_text())
                self.assertIn("Suites: bookworm", repo.read_text())
                self.assertIn("Architectures: arm64", repo.read_text())

    def test_macos_installs_missing_tools_and_starts_desktop(self):
        with patch.dict(os.environ), \
                patch.object(install.shutil, "which", side_effect=lambda tool: None if tool == "tmux" else tool), \
                patch.object(install, "available", side_effect=[False, True, True, True]), \
                patch.object(install, "command") as command:
            install.install_macos()
            command.assert_any_call("brew", "install", "tmux")
            command.assert_any_call("open", "-a", "Docker")


if __name__ == "__main__":
    unittest.main()
