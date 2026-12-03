import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("fen", ROOT / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
RUN = "20261020-120000-01234567"


def approver(path, reply):
    """A one-shot approver: records the request line and answers `reply`."""
    seen = {}
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path)); server.listen(1)

    def serve():
        connection, _ = server.accept()
        with connection, connection.makefile("rwb") as stream:
            seen["request"] = json.loads(stream.readline())
            stream.write((reply if isinstance(reply, bytes) else json.dumps(reply).encode()) + b"\n")
        server.close()
    threading.Thread(target=serve, daemon=True).start()
    return seen


class ApproverTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir="/tmp"))
        self.path = self.dir / "a.sock"
        self.record = dict(run_id=RUN, account="U1", workspace="/home/agent/w", approver=str(self.path))
        uid = patch.object(fen, "OPERATOR_UID", os.getuid()); uid.start(); self.addCleanup(uid.stop)

    def test_forwards_the_request_with_run_identity_and_returns_the_decision(self):
        seen = approver(self.path, {"behavior": "allow", "updatedInput": {"command": "ls"}, "message": "ignored"})
        decision = fen.approver_decision(self.record, {"tool_name": "Bash", "tool_input": {"command": "ls -la"}, "cwd": "/workspace"})
        self.assertEqual(decision, {"behavior": "allow", "updatedInput": {"command": "ls"}})
        self.assertEqual(seen["request"], {"type": "permission_request", "run_id": RUN, "account": "U1", "workspace": "/home/agent/w",
                                           "tool_name": "Bash", "tool_input": {"command": "ls -la"}, "cwd": "/workspace"})

    def test_deny_keeps_message_and_interrupt_only(self):
        approver(self.path, {"behavior": "deny", "message": "No", "interrupt": True, "updatedInput": {"x": 1}})
        self.assertEqual(fen.approver_decision(self.record, {"tool_name": "Write", "tool_input": {}}),
                         {"behavior": "deny", "message": "No", "interrupt": True})

    def test_rejects_permission_updates_bad_shapes_and_unexpected_fields(self):
        approver(self.path, {"behavior": "allow", "updatedPermissions": [{"type": "setMode", "mode": "bypassPermissions"}]})
        with self.assertRaises(ValueError):
            fen.approver_decision(self.record, {"tool_name": "Bash", "tool_input": {}})
        for request in ({"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": {}, "permission_suggestions": []}, []):
            with self.assertRaises(ValueError):
                fen.approver_decision(self.record, request)

    def test_missing_approver_socket_is_an_error(self):
        with self.assertRaises(OSError):
            fen.approver_decision(self.record, {"tool_name": "Bash", "tool_input": {}})


class EntrypointTests(unittest.TestCase):
    def command(self, config):
        directory = Path(tempfile.mkdtemp())
        (directory / "client.json").write_text(json.dumps(config))
        real = Path.read_text
        def read_text(path, *a, **k):
            return real(directory / "client.json") if str(path) == "/run/fen/client.json" else real(path, *a, **k)
        with patch.dict(os.environ, {"FEN_AGENT": "claude"}), patch.object(Path, "read_text", read_text), \
                patch.object(os, "execvp") as execvp, patch.object(sys, "argv", ["entrypoint", "-p", "hi"]):
            runpy.run_path(str(ROOT / "images/entrypoint.py"))
        return execvp.call_args.args[1]

    def test_auto_uses_auto_mode_and_the_hook_settings(self):
        argv = self.command({"auto": True})
        self.assertEqual(argv[1:5], ["--permission-mode", "auto", "--settings", "/usr/local/share/fen-auto-settings.json"])
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(argv[-2:], ["-p", "hi"])
        self.assertIn("--dangerously-skip-permissions", self.command({}))

    def test_settings_register_the_permission_hook(self):
        settings = json.loads((ROOT / "images/auto-settings.json").read_text())
        hook = settings["hooks"]["PermissionRequest"][0]["hooks"][0]
        self.assertEqual(hook["command"], "python3 /usr/local/lib/fen/permission.py")
        self.assertGreaterEqual(hook["timeout"], fen.APPROVAL_WAIT)


class HookTests(unittest.TestCase):
    def run_hook(self, socket_path):
        module = runpy.run_path(str(ROOT / "images/permission.py"))
        out = io.StringIO()
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "rm x"}, "permission_suggestions": [], "cwd": "/workspace"}
        module["main"].__globals__["SOCKET_PATH"] = socket_path
        with patch.object(sys, "stdin", io.StringIO(json.dumps(event))), patch.object(sys, "stdout", out):
            module["main"]()
        return out.getvalue()

    def test_without_an_approver_it_stays_silent(self):
        self.assertEqual(self.run_hook(Path("/nonexistent/fen.sock")), "")

    def test_relays_the_host_answer_as_a_decision(self):
        path = Path(tempfile.mkdtemp(dir="/tmp")) / "s.sock"
        seen = approver(path, {"ok": True, "result": {"behavior": "deny", "message": "Not now"}})
        output = json.loads(self.run_hook(path))
        self.assertEqual(output, {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "deny", "message": "Not now"}}})
        self.assertNotIn("permission_suggestions", seen["request"])

    def test_host_errors_become_denials(self):
        path = Path(tempfile.mkdtemp(dir="/tmp")) / "s.sock"
        approver(path, {"ok": False, "error": "Approver unavailable: timed out"})
        decision = json.loads(self.run_hook(path))["hookSpecificOutput"]["decision"]
        self.assertEqual(decision, {"behavior": "deny", "message": "Approver unavailable: timed out"})


class FlagTests(unittest.TestCase):
    def test_detached_sessions_keep_auto_and_approver(self):
        args = argparse.Namespace(action="run", tool="claude", workspace=Path("/tmp/p"), command=[], detach=True,
                                  account=None, auto=True, approver=Path("/run/bot/approve.sock"))
        with patch.object(fen.shutil, "which", return_value="/bin/tool"), \
                patch.object(fen.subprocess, "run") as run, patch.object(fen, "new_run_id", return_value=RUN), \
                patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
            fen.start_session(args)
        child = shlex.split(run.call_args.args[0][-1])
        self.assertIn("--auto", child)
        self.assertEqual(child[child.index("--approver") + 1], "/run/bot/approve.sock")

    def test_approver_needs_auto_and_claude_or_antigravity(self):
        base = dict(action="run", account=None, changes=[], run_id=None, workspace_pin=None, workspace=None, command=[])
        with patch.dict(os.environ, {"SUDO_UID": "1000"}):
            with self.assertRaisesRegex(ValueError, "claude and antigravity only"):
                fen.run_agent(argparse.Namespace(tool="codex", auto=True, approver=None, **base))
            with self.assertRaisesRegex(ValueError, "requires --auto"):
                fen.run_agent(argparse.Namespace(tool="claude", auto=False, approver=Path("/tmp/x"), **base))


class AgyGateTests(unittest.TestCase):
    """images/agy_gate.py: Antigravity's PreToolUse hook for --auto runs."""
    def setUp(self):
        self.module = runpy.run_path(str(ROOT / "images/agy_gate.py"))
        self.dir = Path(tempfile.mkdtemp(dir="/tmp"))
        self.config = self.dir / "client.json"
        self.config.write_text(json.dumps({"auto": True}))
        self.module["gate"].__globals__["CLIENT_CONFIG"] = self.config
        self.permission = self.module["permission"]
        self.socket = self.dir / "fen.sock"
        patcher = patch.object(self.permission, "SOCKET_PATH", self.socket); patcher.start(); self.addCleanup(patcher.stop)

    def run_hook(self, name, args):
        out = io.StringIO()
        event = {"hookEventName": "PreToolUse", "toolCall": {"id": "t1", "name": name, "args": args},
                 "conversationId": "c1", "cwd": "/workspace", "stepIdx": 3}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(event))), patch.object(sys, "stdout", out):
            self.module["main"]()
        return json.loads(out.getvalue())

    def why(self, name, args):
        return self.module["classify"](name, args)

    def test_routine_calls_are_allowed(self):
        for name, args in [("view_file", {"AbsolutePath": "/etc/passwd"}), ("list_dir", {"DirectoryPath": "/"}),
                           ("write_to_file", {"TargetFile": "/workspace/notes.md", "CodeContent": "/etc/x"}),
                           ("replace_file_content", {"TargetFile": "/tmp/a.py"}),
                           ("mcp_tool", {"ServerName": "gmail", "ToolName": "gmail_create_draft"}),
                           ("mcp_tool", {"ServerName": "airtable", "ToolName": "list_records_for_table"}),
                           ("browser_click_element", {"Index": 3})]:
            self.assertIsNone(self.why(name, args), name)
        for command in ["git status", "git pull --ff-only", "git push -u origin agy-auto", "git push origin HEAD:feature-x",
                        "git push origin main-fix", "npm test && rm -rf /tmp/build", "rm notes.txt", "gh pr create --fill",
                        "curl -s https://aisb.dev", "gh api repos/a/b/pulls", "sudo apt-get install -y jq", "ls /run/user"]:
            self.assertIsNone(self.why("run_command", {"CommandLine": command}), command)

    def test_risky_calls_need_approval(self):
        for command in ["git push", "git push origin", "git push -u origin", "git push origin main", "git push --force origin x",
                        "git push origin :old", "git push origin HEAD:master", "cd r && git push origin +x",
                        "git reset --hard HEAD~1", "git rebase main", "git clean -fdx", "git branch -D x",
                        "gh pr merge 3", "gh repo delete a/b", "gh api -X DELETE repos/a/b", "gh api repos/a/b/issues -f title=x",
                        "curl -X POST https://x", "curl -d @data.json https://x", "curl -F f=@a https://x",
                        "wget --post-data=a https://x", "rm -rf build", "rm -r /tmp/a docs", "sudo rm -rf /",
                        "pkill node", "npm publish", "dd if=/dev/zero of=/dev/sda",
                        "rm ~/.gemini/config/hooks.json", "cat /run/fen/client.json"]:
            self.assertIsNotNone(self.why("run_command", {"CommandLine": command}), command)
        for name, args in [("delete_directory", {"DirectoryPath": "/workspace/x"}),
                           ("write_to_file", {"TargetFile": "/home/antigravity/.bashrc"}),
                           ("write_to_file", {"TargetFile": "/home/antigravity/.gemini/config/hooks.json"}),
                           ("mcp_tool", {"ServerName": "airtable", "ToolName": "update_records_for_table"}),
                           ("mcp_gmail_gmail_delete_draft", {}), ("mcp_tool", {"ServerName": "fireflies", "ToolName": "fireflies_share_meeting"})]:
            self.assertIsNotNone(self.why(name, args), name)

    def test_routine_calls_skip_the_approver(self):
        self.assertEqual(self.run_hook("run_command", {"CommandLine": "ls"}), {"decision": "allow"})

    def test_risky_calls_go_to_the_approver_in_claude_shape(self):
        seen = approver(self.socket, {"ok": True, "result": {"behavior": "allow"}})
        self.assertEqual(self.run_hook("run_command", {"CommandLine": "git push origin main"}), {"decision": "allow"})
        self.assertEqual(seen["request"], {"tool_name": "run_command", "tool_input": {"CommandLine": "git push origin main"},
                                           "session_id": "c1", "cwd": "/workspace", "permission_mode": "auto"})

    def test_denials_and_errors_block_with_a_reason(self):
        approver(self.socket, {"ok": True, "result": {"behavior": "deny", "message": "Not now"}})
        self.assertEqual(self.run_hook("run_command", {"CommandLine": "rm -rf build"}), {"decision": "deny", "reason": "Not now"})
        self.socket.unlink()
        approver(self.socket, {"ok": False, "error": "Approver unavailable: timed out"})
        self.assertEqual(self.run_hook("run_command", {"CommandLine": "rm -rf build"}),
                         {"decision": "deny", "reason": "Approver unavailable: timed out"})

    def test_without_an_approver_risky_calls_are_denied(self):
        result = self.run_hook("run_command", {"CommandLine": "git push origin main"})
        self.assertEqual(result["decision"], "deny")
        self.assertIn("no approver", result["reason"])

    def test_without_auto_everything_is_allowed(self):
        self.config.write_text(json.dumps({}))
        self.assertEqual(self.run_hook("run_command", {"CommandLine": "git push --force"}), {"decision": "allow"})

    def test_hooks_file_registers_the_gate_with_the_approval_timeout(self):
        hooks = json.loads((ROOT / "images/agy-hooks.json").read_text())
        group = hooks["fen-approval"]["PreToolUse"][0]
        self.assertEqual(group["matcher"], "*")
        self.assertEqual(group["hooks"][0]["command"], "python3 /usr/local/lib/fen/agy_gate.py")
        self.assertGreaterEqual(group["hooks"][0]["timeout"], fen.APPROVAL_WAIT)


if __name__ == "__main__":
    unittest.main()
