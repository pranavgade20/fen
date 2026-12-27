import argparse
import importlib.util
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fen", Path(__file__).parents[1] / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
RUN = "20261020-120000-01234567"


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        patcher = patch.dict(fen.CFG, {"home": str(self.home), "user": "agent"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_login_mounts_default_to_the_shared_login_and_switch_per_account(self):
        self.assertEqual(fen.claude_login_env(None), dict(FEN_CLAUDE_DIR=str(self.home / ".claude-docker"),
                                                          FEN_CLAUDE_JSON=str(self.home / ".claude-docker.json")))
        self.assertEqual(fen.claude_login_env("U123"), dict(FEN_CLAUDE_DIR=str(self.home / ".fen-accounts/U123/.claude-docker"),
                                                            FEN_CLAUDE_JSON=str(self.home / ".fen-accounts/U123/.claude-docker.json")))
        for bad in ("", "../x", ".hidden", "a/b", "x" * 65, "a b"):
            with self.assertRaises(ValueError):
                fen.account_dir(bad)

    def test_account_directory_shares_everything_but_credentials(self):
        shared = self.home / ".claude-docker"
        (shared / "projects").mkdir(parents=True)
        (shared / ".credentials.json").write_text("{}")
        (shared / "settings.json").write_text("{}")
        (shared / "CLAUDE.md").write_text("notes")
        script = None
        def capture(*argv, **kw):
            nonlocal script
            script = argv
        with patch.object(fen, "command", side_effect=capture):
            fen.prepare_account_dir("U123")
        # Run the same script directly (as the current user) against the temporary home.
        code = script[script.index("-c") + 1]
        os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", code, str(self.home), "U123", fen.SHARED_CLAUDE])
        mine = self.home / ".fen-accounts/U123/.claude-docker"
        self.assertFalse(os.path.lexists(mine / ".credentials.json"))
        for name in ("projects", "settings.json", "CLAUDE.md", "skills"):
            self.assertEqual(os.readlink(mine / name), fen.SHARED_CLAUDE + "/" + name)
        self.assertEqual((self.home / ".fen-accounts/U123/.claude-docker.json").read_text(), "{}\n")
        self.assertEqual((mine.stat().st_mode & 0o777), 0o700)

    def test_login_dirs_include_a_persistent_home_with_mount_points(self):
        script = None
        def capture(*argv, **kw):
            nonlocal script
            script = argv
        with patch.object(fen, "command", side_effect=capture):
            fen.prepare_login_dirs()
        code = script[script.index("-c") + 1]
        for _ in range(2):  # idempotent
            self.assertEqual(os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", code, str(self.home)]), 0)
        home = self.home / ".fen-home"
        self.assertEqual(home.stat().st_mode & 0o777, 0o700)
        for name in (".claude", ".claude-shared", ".codex", ".npm", ".gemini", ".local/share/opencode"):
            self.assertTrue((home / name).is_dir())
        self.assertTrue((self.home / ".opencode-docker").is_dir())
        self.assertTrue((home / ".claude.json").is_file())
        with self.assertRaises(ValueError):
            fen.validate_workspace(home, self.home, os.getuid())
        # Antigravity's MCP config is a link to the run's own grants, and a replaced one is refused.
        link = self.home / ".antigravity-docker/config/mcp_config.json"
        self.assertEqual(os.readlink(link), "/run/fen/mcp.json")
        with self.assertRaises(ValueError):
            fen.validate_workspace(self.home / ".antigravity-docker", self.home, os.getuid())
        link.unlink()
        link.write_text("{}")
        self.assertNotEqual(os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", code, str(self.home)]), 0)

    def test_antigravity_runs_but_does_not_manage(self):
        with patch.object(fen.os, "geteuid", return_value=1000), \
                patch.object(fen, "start_session", return_value=0) as start:
            fen.main(["run", "--detach", "antigravity", "-p", "hi"])
            self.assertEqual((start.call_args.args[0].tool, start.call_args.args[0].command), ("antigravity", ["-p", "hi"]))
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                fen.main(["manage", "--detach", "antigravity"])
        args = argparse.Namespace(action="run", tool="antigravity", account="U123", changes=[], run_id=None,
                                  workspace_pin=None, workspace=None, command=[])
        with self.assertRaises(ValueError):
            fen.run_agent(args)

    def test_opencode_runs_and_manages(self):
        with patch.object(fen.os, "geteuid", return_value=1000), \
                patch.object(fen, "start_session", return_value=0) as start:
            fen.main(["run", "--detach", "opencode", "run", "hi"])
            self.assertEqual((start.call_args.args[0].tool, start.call_args.args[0].command), ("opencode", ["run", "hi"]))
            fen.main(["manage", "--detach", "opencode"])
            self.assertEqual(start.call_args.args[0].tool, "opencode")
        (self.home / ".opencode-docker").mkdir(exist_ok=True)
        with self.assertRaises(ValueError):
            fen.validate_workspace(self.home / ".opencode-docker", self.home, os.getuid())

    def test_detached_sessions_keep_the_account(self):
        args = argparse.Namespace(action="run", tool="claude", workspace=Path("/tmp/a project"), command=[], detach=True, account="U123")
        with patch.object(fen.shutil, "which", return_value="/bin/tool"), patch.object(fen, "validate_workspace"), \
                patch.object(fen.subprocess, "run") as run, patch.object(fen, "new_run_id", return_value=RUN):
            fen.start_session(args)
        child = shlex.split(run.call_args.args[0][-1])
        self.assertEqual(child[child.index("--account") + 1], "U123")
        self.assertLess(child.index("--account"), child.index("claude"))

    def test_account_is_claude_only(self):
        args = argparse.Namespace(action="run", tool="codex", account="U123", changes=[], run_id=None, workspace_pin=None, workspace=None, command=[])
        with patch.object(fen.os, "geteuid", return_value=0), patch.dict(os.environ, {"SUDO_UID": "1000"}):
            with self.assertRaisesRegex(ValueError, "claude only"):
                fen.run_agent(args)


if __name__ == "__main__":
    unittest.main()
