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

    def test_approval_server_serves_the_agent_hook_and_the_gateway(self):
        state = Path(tempfile.mkdtemp(dir="/tmp"))
        (state / "runs" / RUN / "approval").mkdir(parents=True); (state / "approvals").mkdir()
        hook, gateway = state / "runs" / RUN / "approval/fen.sock", state / "approvals" / (RUN + ".sock")
        with patch.object(fen, "STATE", state), patch.object(fen, "chown"):
            with fen.approval_server(self.record):
                for path in (hook, gateway):
                    self.path.unlink(missing_ok=True)
                    seen = approver(self.path, {"behavior": "deny", "message": "No"})
                    with socket.socket(socket.AF_UNIX) as connection:
                        connection.connect(str(path))
                        with connection.makefile("rwb") as stream:
                            stream.write(json.dumps({"tool_name": "mcp__gmail__drive_trash_file", "tool_input": {"file_id_or_url": "x"},
                                                     "mcp_server": "gmail", "permission_mode": "mcp_confirmation"}).encode() + b"\n")
                            stream.flush()
                            self.assertEqual(json.loads(stream.readline()), {"ok": True, "result": {"behavior": "deny", "message": "No"}})
                    self.assertEqual(seen["request"]["tool_name"], "mcp__gmail__drive_trash_file")
                    self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertFalse(hook.exists() or gateway.exists())

    def test_missing_approver_socket_is_an_error(self):
        with self.assertRaises(OSError):
            fen.approver_decision(self.record, {"tool_name": "Bash", "tool_input": {}})


class EntrypointTests(unittest.TestCase):
    def command(self, config, agent="claude"):
        directory = Path(tempfile.mkdtemp())
        (directory / "client.json").write_text(json.dumps(config))
        real = Path.read_text
        def read_text(path, *a, **k):
            return real(directory / "client.json") if str(path) == "/run/fen/client.json" else real(path, *a, **k)
        with patch.dict(os.environ, {"FEN_AGENT": agent}), patch.object(Path, "read_text", read_text), \
                patch.object(os, "execvp", side_effect=lambda *a: setattr(self, "env", dict(os.environ))) as execvp, \
                patch.object(sys, "argv", ["entrypoint", "-p", "hi"]):
            runpy.run_path(str(ROOT / "images/entrypoint.py"))
        return execvp.call_args.args[1]

    def test_auto_uses_auto_mode_and_the_hook_settings(self):
        argv = self.command({"auto": True})
        self.assertEqual(argv[1:5], ["--permission-mode", "auto", "--settings", "/usr/local/share/fen-auto-settings.json"])
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(argv[-2:], ["-p", "hi"])
        self.assertIn("--dangerously-skip-permissions", self.command({}))

    def test_antigravity_auto_keeps_its_own_prompts(self):
        self.assertEqual(self.command({"auto": True}, "antigravity"), ["agy", "-p", "hi"])
        self.assertEqual(self.command({}, "antigravity"), ["agy", "--dangerously-skip-permissions", "-p", "hi"])

    def test_opencode_reads_the_run_config(self):
        self.assertEqual(self.command({"manager": True}, "opencode"), ["opencode", "-p", "hi"])
        self.assertEqual(self.env["OPENCODE_CONFIG"], "/run/fen/opencode.json")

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


class ScheduleToolTests(unittest.TestCase):
    """The fen MCP's schedule tool (images/mcp.py) asks the approver over the hook's socket."""
    def bridge(self, reply=None):
        directory = Path(tempfile.mkdtemp(dir="/tmp"))
        (directory / "client.json").write_text(json.dumps({"mcps": [], "token": "t"}))
        path = directory / "s.sock"
        seen = approver(path, reply) if reply is not None else None
        return runpy.run_path(str(ROOT / "images/mcp.py"))["Bridge"](directory / "client.json", approval=path), seen

    def call(self, bridge, **arguments):
        return bridge.handle({"method": "tools/call", "params": {"name": "schedule", "arguments": arguments}})

    def test_only_runs_with_an_approver_get_the_tool(self):
        bridge, _ = self.bridge()
        self.assertEqual([tool["name"] for tool in bridge.handle({"method": "tools/list"})["tools"]], ["list_tools", "call_tool"])
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            self.call(bridge, prompt="x", at="2026-12-22T15:00:00+00:00")
        bridge, _ = self.bridge({"ok": True, "result": {"behavior": "deny"}})
        self.assertEqual(bridge.handle({"method": "tools/list"})["tools"][-1]["name"], "schedule")

    def test_reports_the_schedule_the_approver_saved(self):
        saved = {"id": 7, "prompt": "Check the PR", "at": "2026-12-22T15:00:00+00:00", "next_run": "2026-12-22T15:00:00.000Z"}
        bridge, seen = self.bridge({"ok": True, "result": {"behavior": "allow", "updatedInput": saved}})
        result = self.call(bridge, prompt="Check the PR", at="2026-12-22T15:00:00+00:00")
        self.assertEqual(json.loads(result["content"][0]["text"].removeprefix("Scheduled: ")), saved)
        self.assertEqual(seen["request"], {"tool_name": "mcp__fen__schedule", "mcp_server": "fen", "permission_mode": "schedule",
                                           "tool_input": {"prompt": "Check the PR", "at": "2026-12-22T15:00:00+00:00"}})
        # The host accepts exactly these fields from the container (approver_decision).
        self.assertFalse(set(seen["request"]) - {"tool_name", "tool_input", "mcp_server", "session_id", "cwd", "permission_mode"})

    def test_a_repeating_task_can_say_when_it_ends(self):
        bridge, _ = self.bridge({"ok": True, "result": {"behavior": "deny"}})
        schema = bridge.handle({"method": "tools/list"})["tools"][-1]["inputSchema"]["properties"]
        self.assertEqual(schema["until"]["type"], "string")
        self.assertEqual((schema["times"]["type"], schema["times"]["minimum"], schema["times"]["maximum"]), ("integer", 1, 366))
        saved = {"id": 8, "prompt": "Grade", "every": "daily", "time": "10:00", "timezone": "UTC", "last": "2026-12-28T10:00:00.000Z"}
        bridge, seen = self.bridge({"ok": True, "result": {"behavior": "allow", "updatedInput": saved}})
        self.call(bridge, prompt="Grade", every="daily", time="10:00", timezone="UTC", times=7)
        self.assertEqual(seen["request"]["tool_input"], {"prompt": "Grade", "every": "daily", "time": "10:00", "timezone": "UTC", "times": 7})

    def test_denials_errors_and_approvers_without_scheduling_schedule_nothing(self):
        for reply, message in (({"ok": True, "result": {"behavior": "deny", "message": "Too often"}}, "Not scheduled: Too often"),
                               ({"ok": False, "error": "Approver unavailable: timed out"}, "Not scheduled: Approver unavailable"),
                               ({"ok": True, "result": {"behavior": "allow"}}, "does not keep schedules")):
            bridge, _ = self.bridge(reply)
            with self.assertRaisesRegex(ValueError, message):
                self.call(bridge, prompt="x", every="daily", time="09:00", timezone="Europe/London")


class FlagTests(unittest.TestCase):
    def test_detached_sessions_keep_auto_and_approver(self):
        args = argparse.Namespace(action="run", tool="claude", workspace=Path("/tmp/p"), command=[], detach=True,
                                  account=None, auto=True, approver=Path("/run/bot/approve.sock"))
        with patch.object(fen.shutil, "which", return_value="/bin/tool"), patch.object(fen, "validate_workspace"), \
                patch.object(fen.subprocess, "run") as run, patch.object(fen, "new_run_id", return_value=RUN), \
                patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", io.StringIO()):
            fen.start_session(args)
        child = shlex.split(run.call_args.args[0][-1])
        self.assertIn("--auto", child)
        self.assertEqual(child[child.index("--approver") + 1], "/run/bot/approve.sock")

    def test_approver_needs_auto_and_claude(self):
        base = dict(action="run", account=None, changes=[], run_id=None, workspace_pin=None, workspace=None, command=[])
        with patch.dict(os.environ, {"SUDO_UID": "1000"}):
            with self.assertRaisesRegex(ValueError, "claude and antigravity only"):
                fen.run_agent(argparse.Namespace(tool="codex", auto=True, approver=None, **base))
            with self.assertRaisesRegex(ValueError, "--approver is supported for claude only"):
                fen.run_agent(argparse.Namespace(tool="antigravity", auto=True, approver=Path("/tmp/x"), **base))
            with self.assertRaisesRegex(ValueError, "requires --auto"):
                fen.run_agent(argparse.Namespace(tool="claude", auto=False, approver=Path("/tmp/x"), **base))


if __name__ == "__main__":
    unittest.main()
