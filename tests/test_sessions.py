import argparse
from contextlib import ExitStack, redirect_stdout
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import resource
import runpy
import shlex
import shutil
import signal
import socket
import subprocess
import struct
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

# These exercise the root controller on a Linux host: /proc, openat2, mounts, sudo.
LINUX_ONLY = unittest.skipIf(sys.platform == "darwin", "Linux host controller behavior")

spec = importlib.util.spec_from_file_location("fen", Path(__file__).parents[1] / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
client_spec = importlib.util.spec_from_file_location("fen_client", Path(__file__).parents[1] / "images/fen-client.py")
client = importlib.util.module_from_spec(client_spec)
client_spec.loader.exec_module(client)
RUN = "20261020-120000-01234567"


class SessionTests(unittest.TestCase):
    def setUp(self):
        # Keep the operator's real Codex login config out of these tests.
        for name in ("check_codex_config", "validate_workspace"):
            patcher = patch.object(fen, name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_home_is_refused_before_a_session_starts(self):
        # Inside tmux the error would vanish with the session, leaving only [exited].
        with patch.object(fen, "validate_workspace", side_effect=ValueError("cd into a project")), \
                patch.object(fen.shutil, "which", return_value="/bin/tool"), patch.object(fen.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "cd into a project"):
                fen.start_session(self.args(workspace=Path.home()))
        run.assert_not_called()

    def args(self, **changes):
        values = dict(action="run", tool="codex", workspace=Path("/tmp/a project"), command=[], detach=False)
        return argparse.Namespace(**(values | changes))

    @LINUX_ONLY
    def test_tmux_prefers_first_backend_and_preserves_arguments(self):
        prompt = "quote ' \" $(touch /tmp/not-created) ;\nsecond line"
        with patch.object(fen.shutil, "which", return_value="/bin/tool"), \
                patch.object(fen.subprocess, "run") as run, patch.object(fen, "new_run_id", return_value=RUN):
            fen.start_session(self.args(command=["exec", prompt, ";"]))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:10], ["tmux", "-L", "fen", "-f", "/dev/null",
                                     "set-option", "-g", "mouse", "off", ";"])
        self.assertEqual(argv[10], "new-session")
        child = shlex.split(argv[-1])
        self.assertEqual(child[:2], ["exec", "sudo"])
        self.assertEqual(child[-4:], ["codex", "exec", prompt, ";"])
        self.assertIn("--foreground", child)
        self.assertIn(RUN, child)

    @LINUX_ONLY
    def test_screen_fallback_and_detached_manager(self):
        with patch.object(fen.shutil, "which", side_effect=lambda name: name if name == "screen" else None), \
                patch.object(fen.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(fen, "new_run_id", return_value=RUN), redirect_stdout(io.StringIO()) as out:
            fen.start_session(self.args(action="manage", detach=True))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:6], ["screen", "-c", "/dev/null", "-dm", "-S", "fen-" + RUN])
        self.assertIn("manage", argv)
        self.assertEqual(out.getvalue().strip(), RUN)

    @LINUX_ONLY
    def test_missing_backend_fails_before_launching(self):
        with patch.object(fen.shutil, "which", return_value=None), patch.object(fen.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "Install tmux or screen"):
                fen.start_session(self.args())
        run.assert_not_called()

    @LINUX_ONLY
    def test_noninteractive_and_explicit_foreground_preserve_exit_status(self):
        for interactive, args in [(False, ["run", "codex", "exec", "hello"]),
                                  (True, ["run", "--foreground", "codex"])]:
            with self.subTest(interactive=interactive), patch.object(fen.os, "geteuid", return_value=1000), \
                    patch.object(fen.sys.stdin, "isatty", return_value=interactive), \
                    patch.object(fen.sys.stdout, "isatty", return_value=interactive), \
                    patch.object(fen, "start_session") as start, \
                    patch.object(fen.os, "execvp", return_value=23) as execute:
                self.assertEqual(fen.main(args), 23)
                execute.assert_called_once_with("sudo", ["sudo", *fen.controller_args(args)])
                start.assert_not_called()

    @LINUX_ONLY
    def test_root_drops_to_operator_before_starting_a_multiplexer(self):
        with patch.object(fen.os, "geteuid", return_value=0), \
                patch.object(fen, "load", return_value={"user": "operator"}), \
                patch.object(fen.pwd, "getpwnam", return_value=argparse.Namespace(pw_uid=1000)), \
                patch.object(fen.os, "execvp") as execute, patch.object(fen, "start_session") as start:
            fen.main(["manage", "--detach", "claude"])
        self.assertEqual(execute.call_args.args[1][:4], ["runuser", "-u", "operator", "--"])
        start.assert_not_called()

    @LINUX_ONLY
    def test_listing_both_backends_and_resuming_by_run_id(self):
        outputs = [
            subprocess.CompletedProcess([], 0, f"fen-{RUN}|1\npersonal|0\n"),
            subprocess.CompletedProcess([], 1, f"\t123.fen-{RUN} (Detached)\n\t9.unrelated (Attached)\n"),
        ]
        with patch.object(fen.shutil, "which", return_value="tool"), \
                patch.object(fen.subprocess, "run", side_effect=outputs):
            sessions = fen.list_sessions()
        self.assertEqual(len(sessions), 2)
        for number, (session, expected) in enumerate([
                (sessions[0], ["attach-session", "-d", "-t", "=" + "fen-" + RUN]),
                (sessions[1], ["screen", "-d", "-r", "123.fen-" + RUN])], 1):
            with patch.object(fen, "list_sessions", return_value=[session]), \
                    patch.object(fen.sys.stdin, "isatty", return_value=True), \
                    patch.object(fen.sys.stdout, "isatty", return_value=True), \
                    patch.object(fen.subprocess, "run") as run:
                fen.resume_session(RUN)
                with patch.object(fen, "list_sessions", return_value=sessions):
                    fen.resume_session(str(number))
            self.assertEqual(run.call_args.args[0][-len(expected):], expected)

    def test_resume_without_argument_lists_numbered_sessions(self):
        sessions = [{"name": "fen-one", "backend": "tmux", "target": "=fen-one", "attached": False},
                    {"name": "fen-two", "backend": "screen", "target": "12.fen-two", "attached": True}]
        with redirect_stdout(io.StringIO()) as out, patch.object(fen, "list_sessions", return_value=sessions), \
                patch.object(fen.subprocess, "run") as run:
            self.assertEqual(fen.resume_session(None), 0)
            for number in ("0", "3"):
                with self.assertRaisesRegex(ValueError, "No session numbered"):
                    fen.resume_session(number)
        self.assertIn("  1 fen-one", out.getvalue())
        self.assertIn("  2 fen-two", out.getvalue())
        self.assertIn("fen resume NUMBER", out.getvalue())
        run.assert_not_called()

    def test_control_characters_and_invalid_ids_are_rejected_before_execution(self):
        with patch.object(fen, "operator_command") as command:
            for value in ("bad\x1b[200~", "bad\x00", "bad\r", "a" * (fen.MAX_INPUT + 1)):
                with self.assertRaises(ValueError):
                    fen.write_agent(RUN, value)
            for value in ("../../etc/shadow", "=other:1", "prefix", None):
                with self.assertRaises(ValueError):
                    fen.active_run(value)
        command.assert_not_called()

    def test_manager_cannot_invoke_host_administration_or_mount_other_paths(self):
        manager = {"workspace": "/tmp/project"}
        with patch.object(fen, "operator_command") as command:
            for request in ({"action": "secret"}, {"action": "manage"},
                            {"action": "run", "tool": "sh"},
                            {"action": "run", "tool": "codex", "workspace": "/etc"},
                            {"action": "run", "tool": "codex", "workspace": "/workspace/../etc"}):
                with self.subTest(request=request), self.assertRaises(ValueError):
                    fen.management_request(manager, request)
        command.assert_not_called()

    def test_workspace_resolution_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            root.mkdir()
            (root / "escape").symlink_to(Path(tmp), target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlinks"):
                with fen.open_directory(root, Path('escape')):
                    self.fail('symlink was followed')

    def test_manager_cannot_start_workers_even_in_its_workspace(self):
        with patch.object(fen, 'pin_workspace') as pin, patch.object(fen, 'operator_command') as launch:
            with self.assertRaisesRegex(ValueError, 'limited to read and write'):
                fen.management_request({'workspace': '/project'},
                                       {'action': 'run', 'tool': 'codex', 'workspace': '/workspace'})
        pin.assert_not_called()
        launch.assert_not_called()

    def test_pinned_startup_never_resolves_original_workspace(self):
        with patch.object(fen.shutil, "which", return_value="tmux"), \
                patch.object(Path, "resolve", side_effect=AssertionError("must not resolve a user path")), \
                patch.object(fen.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                redirect_stdout(io.StringIO()):
            fen.start_session(self.args(workspace_pin=RUN, run_id=RUN, detach=True))
        child = shlex.split(run.call_args.args[0][-1])
        self.assertIn("--workspace-pin", child)
        self.assertNotIn("--workspace", child)
        self.assertEqual(run.call_args.kwargs["cwd"], Path("/"))

    @LINUX_ONLY
    def test_kill_never_signals_a_reused_pid(self):
        record = {"run_id": RUN, "launcher_pid": os.getpid(), "launcher_start": "not-this-process",
                  "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
        with patch.object(fen, "active_run", return_value=record), \
                patch.object(fen.os, "kill") as kill, patch.object(fen, "unregister") as unregister:
            fen.kill_agent(RUN)
        kill.assert_not_called()
        unregister.assert_called_once_with(record)

    @LINUX_ONLY
    def test_kill_requests_launcher_cleanup_and_waits_for_unregistration(self):
        record = {"run_id": RUN, "launcher_pid": os.getpid(),
                  "launcher_start": Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
                  "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
        with patch.object(fen, "active_run", return_value=record), \
                patch.object(fen.os, "getpid", return_value=-1), \
                patch.object(fen.os, "kill") as kill, patch.object(fen, "load", return_value={}), \
                patch.object(fen, "unregister") as unregister:
            fen.kill_agent(RUN)
        kill.assert_called_once_with(record["launcher_pid"], signal.SIGTERM)
        unregister.assert_not_called()

    def test_foreground_run_cannot_receive_terminal_input(self):
        with patch.object(fen, "active_run", return_value={"backend": None}), \
                patch.object(fen, "operator_command") as command:
            with self.assertRaisesRegex(ValueError, "no persistent terminal"):
                fen.write_agent(RUN, "hello")
        command.assert_not_called()

    def test_management_client_submits_argument_and_piped_text(self):
        with patch.object(client, "request", return_value={"delivered": True}) as request:
            client.main(["write", RUN, "quoted '$x';\nnext line"])
            self.assertEqual(request.call_args.args[0], {
                "action": "write", "run_id": RUN, "text": "quoted '$x';\nnext line"})
            with patch.object(client.sys, "stdin", io.StringIO("piped\ntext\n")):
                client.main(["write", RUN])
            self.assertEqual(request.call_args.args[0]["text"], "piped\ntext\n")

    def test_management_client_lists_agents_with_read(self):
        with patch.object(client, "request", return_value=[{"run_id": RUN}]) as request, \
                redirect_stdout(io.StringIO()) as out:
            client.main(["read"])
        self.assertEqual(json.loads(out.getvalue()), [{"run_id": RUN}])
        self.assertEqual(request.call_args.args[0], {'action': 'read', 'lines': 200})

    def test_entrypoint_gives_management_instructions_only_to_managers(self):
        entrypoint = Path(__file__).parents[1] / "images/entrypoint.py"
        for tool in ("codex", "claude"):
            for manager in (False, True):
                with self.subTest(tool=tool, manager=manager), \
                        patch.dict(os.environ, {"FEN_AGENT": tool}), \
                        patch.object(sys, "argv", ["fen-entrypoint", "hello"]), \
                        patch.object(Path, "read_text", side_effect=[
                            json.dumps({"token": "test", "mcps": [], "manager": manager}),
                            *(['[mcp_servers.fen]\ncommand="python3"'] if tool == 'codex' else []),
                            "manager instructions"]), \
                        patch.object(os, "execvp") as execute:
                    runpy.run_path(str(entrypoint))
                executable, args = execute.call_args.args
                self.assertEqual(executable, tool)
                self.assertEqual(args[-1], "hello")
                self.assertEqual(any("manager instructions" in arg for arg in args), manager)

    def test_ordinary_workers_get_no_management_socket(self):
        with patch.object(fen.socketserver, "UnixStreamServer") as server:
            with fen.management_server({"manager": False}):
                pass
        server.assert_not_called()

    @LINUX_ONLY
    def test_socket_dispatches_requests_and_closes_on_manager_exit(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, "STATE", Path(tmp)), \
                patch.object(fen.os, "chown"), patch.object(fen, "agent_list", return_value=[{"run_id": RUN}]):
            directory = Path(tmp) / "runs" / RUN / "management"
            directory.mkdir(parents=True)
            path = directory / "fen.sock"
            with fen.management_server({"manager": True, "run_id": RUN}):
                for action, ok in (("read", True), ("secret", False)):
                    with socket.socket(socket.AF_UNIX) as connection:
                        connection.connect(str(path))
                        connection.sendall(json.dumps({"action": action}).encode() + b"\n")
                        response = json.loads(connection.makefile("rb").readline())
                    self.assertEqual(response["ok"], ok)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(path.exists())


class TerminalIntegrationTests(unittest.TestCase):
    """Real PTYs and multiplexers, with a local echo job in place of Docker."""

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(message)

    def child(self, callback):
        pid, fd = pty.fork()
        if pid == 0:
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
                resource.setrlimit(resource.RLIMIT_NOFILE, (1024, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
                callback()
            finally:
                os._exit(0)
        self.children.append((pid, fd))
        return pid, fd

    def exercise(self, backend):
        if not shutil.which(backend):
            self.skipTest(backend + " is not installed")
        import readline
        if "libedit" in (readline.__doc__ or ""):
            self.skipTest("the stand-in agent needs GNU readline for bracketed paste")
        self.children = []
        # macOS per-user temp paths exceed its 104-byte Unix socket path limit.
        temp_root = "/tmp" if sys.platform == "darwin" else None
        with tempfile.TemporaryDirectory(prefix="fen-test-", dir=temp_root) as tmp, ExitStack() as stack:
            limits = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (1024, limits[1]))
            stack.callback(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
            root = Path(tmp)
            socket_name = "fen-test-" + root.name
            screen_dir = root / "screen"
            screen_dir.mkdir(mode=0o700)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
            (bin_dir / "sudo").chmod(0o755)
            stack.enter_context(patch.dict(os.environ, {
                "PATH": str(bin_dir) + ":" + os.environ["PATH"], "TERM": "xterm-256color",
                "SCREENDIR": str(screen_dir)}))
            original_env = fen.session_env
            stack.enter_context(patch.object(fen, "session_env",
                                            side_effect=lambda: original_env() | {"SCREENDIR": str(screen_dir)}))
            stack.enter_context(patch.object(fen, "tmux_args", side_effect=lambda *a: [
                "tmux", "-L", socket_name, "-f", "/dev/null", *a]))
            original_which = shutil.which
            stack.enter_context(patch.object(fen.shutil, "which",
                                            side_effect=lambda name: original_which(name) if name == backend else None))
            stack.enter_context(patch.object(fen, "new_run_id", return_value=RUN))
            stack.enter_context(patch.object(fen, "STATE", root))
            stack.enter_context(patch.object(fen.os, "chown"))
            stack.enter_context(patch.object(fen, "operator_command", side_effect=lambda *a, **kw:
                                            fen.command(*a, env=fen.session_env(), timeout=5, **kw)))
            directory = root / "runs" / RUN
            directory.mkdir(parents=True)
            (directory / "management").mkdir()
            record = {"run_id": RUN, "backend": backend}
            (root / "registry.json").write_text(json.dumps({RUN: record}))
            stack.enter_context(patch.object(client, "SOCKET_PATH", str(directory / "management/fen.sock")))
            # readline understands bracketed paste, as the agent editors do.
            job = """import json, os, pathlib, readline, sys
root=pathlib.Path(sys.argv[1])
readline.parse_and_bind('set enable-bracketed-paste on')
(root/'ready').write_text(json.dumps({'pid':os.getpid(),'cwd':os.getcwd(),'tty':os.isatty(0)}))
print('READY', flush=True)
while True:
    line=input('prompt> ')
    (root/'received').write_text(line)
    with (root/'received_all').open('a') as log: log.write(repr(line)+'\\n')
    print('ECHO: '+line, flush=True)
    if line=='exit': break
"""
            stack.enter_context(patch.object(fen, "controller_args",
                                            return_value=[sys.executable, "-c", job, str(root)]))
            # The launcher rejects a workspace that overlaps its private state.
            workspace = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="fen-project-", dir=temp_root)))
            args = argparse.Namespace(action="run", tool="codex", workspace=workspace, command=[], detach=False)
            try:
                _, fd = self.child(lambda: fen.start_session(args))
                self.wait_for(lambda: (root / "ready").exists(), "terminal job did not start")
                ready = json.loads((root / "ready").read_text())
                self.assertTrue(ready["tty"])
                self.assertEqual(ready["cwd"], str(workspace.resolve()))  # macOS temp dirs are symlinked
                self.wait_for(lambda: "READY" in fen.read_agent(RUN), "read missed initial output")
                # Losing the controlling PTY simulates the SSH connection ending.
                os.close(fd)
                self.children[0] = (self.children[0][0], None)
                self.wait_for(lambda: any(not s["attached"] for s in fen.list_sessions()),
                              "session did not detach on hangup")
                os.kill(ready["pid"], 0)
                prompt = "literal '$HOME' ; $(echo nope)\nsecond line ✓"
                # Exercise the terminal through the direct Unix-socket transport;
                # test_macos covers the Docker Desktop relay.
                with patch.object(fen, "MACOS", False), fen.management_server({**record, "manager": True}):
                    response = client.request({"action": "write", "run_id": RUN, "text": prompt})
                    self.assertTrue(response["delivered"])
                    self.wait_for(lambda: (root / "received").exists(), "write did not submit")
                    self.assertEqual((root / "received").read_text(), prompt,
                                     (root / "received_all").read_text() + fen.read_agent(RUN))
                    self.assertIn("second line", client.request({"action": "read", "run_id": RUN}))
                self.child(lambda: fen.resume_session(RUN))
                self.wait_for(lambda: any(s["attached"] for s in fen.list_sessions()), "resume did not attach")
                fen.write_agent(RUN, "exit")
                self.wait_for(lambda: not fen.list_sessions(), "session survived normal job exit")
                self.assertEqual(json.loads((root / "ready").read_text())["pid"], ready["pid"])
            finally:
                if backend == "tmux":
                    subprocess.run(fen.tmux_args("kill-server"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    subprocess.run(["screen", "-S", "fen-" + RUN, "-X", "quit"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for pid, fd in self.children:
                    if fd is not None:
                        os.close(fd)
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    os.waitpid(pid, 0)

    def test_tmux_disconnect_read_write_resume_exit(self):
        self.exercise("tmux")

    @LINUX_ONLY
    def test_screen_disconnect_read_write_resume_exit(self):
        self.exercise("screen")


if __name__ == "__main__":
    unittest.main()
