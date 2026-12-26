import argparse
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import runpy
import select
import subprocess
import sys
import tempfile
import termios
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fen", ROOT / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
SLACK = ROOT / "integrations/slack_user/config"
SESSION = {"subdomain": "example", "token": "xoxc-fake", "cookie": "xoxd-fake%3D"}


class ConfigHelpers(unittest.TestCase):
    def test_only_installed_executables_and_no_setting_collisions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, "ROOT", Path(tmp)):
            root = Path(tmp) / "integrations"
            for name in ("example", "share_browser", "ssh_networks", "bad name", "disabled"):
                script = root / name / "config"
                script.parent.mkdir(parents=True)
                script.write_text("#!/bin/sh\nexit 42\n")
                if name != "disabled":
                    script.chmod(0o755)
            (root / "alias").symlink_to(root / "example")
            (root / "linked").mkdir()
            (root / "linked/config").symlink_to(root / "example/config")
            self.assertEqual(fen.config_helpers(), {"example": root / "example/config"})
            with redirect_stdout(io.StringIO()) as out:
                fen.configure()
            self.assertIn("fen config example", out.getvalue())
            self.assertIn("share_browser =", out.getvalue())
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                fen.main(["config", "../example"])

    def test_dispatch_preserves_arguments_without_sudo_or_a_shell(self):
        args = ["--help", "--domain", "two words", "$(echo test)", "--", "-q"]
        with patch.object(os, "geteuid", return_value=1000), patch.object(os, "umask"), \
                patch.object(os, "execvpe", return_value=17) as execute:
            self.assertEqual(fen.main(["config", "slack_user", *args]), 17)
        program, command, env = execute.call_args.args
        self.assertEqual(program, str(SLACK))
        self.assertEqual(command, [str(SLACK), *args])
        self.assertTrue(Path(env["FEN_BIN"]).is_absolute())

    def test_sudo_drops_privileges_before_execution(self):
        with patch.object(fen, "MACOS", False), patch.object(os, "geteuid", return_value=0), \
                patch.dict(os.environ, {"SUDO_UID": "1002"}), patch.object(os, "umask"), \
                patch.object(fen.pwd, "getpwuid", return_value=argparse.Namespace(pw_name="operator")) as user, \
                patch.object(os, "execvpe") as execute:
            fen.main(["config", "slack_user", "--stdin"])
        user.assert_called_once_with(1002)
        self.assertEqual(execute.call_args.args[1], ["runuser", "-u", "operator", "--", str(SLACK), "--stdin"])


class SlackSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.guide = runpy.run_path(str(SLACK))

    def test_curl_only_cli(self):
        def call(*args, data=""):
            return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fen.py"), "config", *args],
                                  text=True, input=data, capture_output=True, timeout=5)

        self.assertIn("fen config slack_user", call("--help").stdout)
        help_text = call("slack_user", "--help").stdout
        self.assertIn("cURL", help_text)
        self.assertIn("--login", help_text)
        self.assertIn("--stdin", help_text)
        self.assertNotIn("JSON", help_text)
        self.assertNotIn("--check", help_text)
        named = call("slack_user", "example-team1")
        self.assertEqual(named.returncode, 2)
        self.assertIn("fen config slack_user --login", named.stderr)
        self.assertNotIn("example-team1", named.stderr)
        result = call("slack_user", "--stdin", data="curl 'https://Example-Team.slack.com/api/test'")
        self.assertEqual(result.returncode, 1)
        self.assertIn('"subdomain": "example-team"', result.stdout)
        self.assertIn("No session saved", result.stderr)
        self.assertIn("exceeds 1 MiB", call("slack_user", "--stdin", data="x" * (1024 * 1024 + 1)).stderr)
        self.assertIn("interactive terminal", call("slack_user").stderr)

    def terminal_check(self, value, status, *args):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        initial = termios.tcgetattr(slave)
        process = subprocess.Popen([str(SLACK), *args], start_new_session=True,
                                   stdin=slave, stdout=slave, stderr=slave)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.kill)
        output = bytearray()
        while b"press Enter > " not in output:
            self.assertTrue(select.select([master], [], [], 5)[0], "Missing paste prompt")
            output.extend(os.read(master, 4096))
        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
        os.write(master, value + b"\n")
        self.assertEqual(process.wait(5), status)
        self.assertEqual(termios.tcgetattr(slave), initial)
        while select.select([master], [], [], 0)[0]:
            output.extend(os.read(master, 4096))
        self.assertNotIn(b"fake", output)
        self.assertEqual(output.count(b"press Enter > "), 1)
        self.assertIn(b"\x1b[?2004l", output)
        return output

    def test_login_hidden_paste_uses_subdomain_and_only_forwards_session_on_stdin(self):
        data = (b"curl 'https://Example-Team.slack.com/api/test?key=fake' \\\n"
                b"  -H 'X-Test: $(echo fake)' -b 'other=fake; d=xoxd-fake%3D; more=fake' \\\n"
                br"""  --data-raw $'------boundary\r\nContent-Disposition: form-data; name="token"\r\n\r\nxoxc-fake\r\n------boundary--\r\n'""")
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "fen"
            launcher.write_text("#!/usr/bin/env python3\n"
                                "import json, sys\n"
                                "assert sys.argv[1:] == ['secret', 'slack-user-session', 'example-team']\n"
                                f"assert json.load(sys.stdin) == {SESSION | {'subdomain': 'example-team'}!r}\n"
                                "print('Saved example-team')\n")
            launcher.chmod(0o700)
            with patch.dict(os.environ, {"FEN_BIN": str(launcher)}):
                output = self.terminal_check(b"\x1b[200~" + data + b"\x1b[201~", 0, "--login")
        self.assertIn(b"complete Slack cURL", output)
        self.assertIn(b"Saved example-team", output)
        self.assertNotIn(b"No session saved", output)

    def test_login_stdin_and_save_status(self):
        for options in ("-H 'Cookie: d=xoxd-fake%3D' --data 'other=1&token=xoxc-fake'",
                        "--cookie='d=xoxd-fake%3D' -H 'Authorization: Bearer xoxc-fake'",
                        "-b 'd=xoxd-fake%3D' -F 'token=xoxc-fake' --compressed"):
            data = f"curl --url 'https://example.slack.com/api/test' {options}".encode()
            with self.subTest(options=options), patch.dict(os.environ, {"FEN_BIN": "/test/fen"}), \
                    patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 17)) as run:
                self.assertEqual(self.guide["main"](["--login", "--stdin"]), 17)
                run.assert_called_once_with(["/test/fen", "secret", "slack-user-session", "example"],
                                            input=json.dumps(SESSION), text=True)
                self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_login_preserves_browser_route_and_build_metadata(self):
        data = (b"curl 'https://example.slack.com/api/search.modules.people?slack_route=TEXAMPLE123&_x_version_ts=1797966456' "
                b"-b 'd=xoxd-fake%3D' -F 'token=xoxc-fake'")
        expected = SESSION | {"route": "TEXAMPLE123", "version_ts": "1797966456"}
        with patch.dict(os.environ, {"FEN_BIN": "/test/fen"}), \
                patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.guide["main"](["--login", "--stdin"]), 0)
            run.assert_called_once_with(["/test/fen", "secret", "slack-user-session", "example"],
                                        input=json.dumps(expected), text=True)

    def test_login_rejects_incomplete_ambiguous_or_invalid_requests_without_saving(self):
        for options in ("-b 'd=xoxd-fake' --data 'other=xoxc-fake'",
                        "-H 'Cookie: other=xoxd-fake' --data 'token=xoxc-fake'",
                        "-b 'd=xoxd-fake%2' -d 'token=xoxc-fake'",
                        "-b 'd=xoxd-fake' -d 'token=xoxc-fake&token=xoxc-other'",
                        "-b 'd=xoxd-fake; d=xoxd-other' -d 'token=xoxc-fake'",
                        "-b 'd=xoxd-fake' -d 'token=xoxc-fake' --url https://other.slack.com",
                        "-b 'd=xoxd-fake' -d 'token=xoxc-fake"):
            data = f"curl 'https://example.slack.com/api/test' {options}".encode()
            with self.subTest(options=options), patch.dict(os.environ, {"FEN_BIN": "/test/fen"}), \
                    patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), \
                    patch.object(subprocess, "run") as run, self.assertRaises(ValueError) as error:
                self.guide["main"](["--login", "--stdin"])
            self.assertNotIn("fake", str(error.exception))
            run.assert_not_called()
        self.assertIn(b"complete Slack request", self.terminal_check(
            b"curl 'https://example.slack.com/api/test' -b 'd=xoxd-fake'", 1, "--login"))

    def test_rejects_json_from_prompt_and_stdin(self):
        for indent in (None, 2):
            data = json.dumps(SESSION, indent=indent).encode()
            self.assertIn(b"Expected cURL", self.terminal_check(data, 1))
            result = subprocess.run([str(SLACK), "--stdin"], input=data, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(result.stdout)
            self.assertIn(b"Expected cURL", result.stderr)
            self.assertNotIn(b"fake", result.stderr)

    def test_curl_in_normal_prompt_only_prints_incomplete_template(self):
        data = (b"curl 'https://Example-Team.slack.com/api/conversations.history?key=fake' \\\n"
                b"  -H 'X-Test: fake' --data 'fake'")
        output = self.terminal_check(b"\x1b[200~" + data + b"\x1b[201~", 1)
        self.assertIn(b'{"subdomain": "example-team", "token": ..., "cookie": ...}', output)
        self.assertIn(b"No session saved", output)

    def test_curl_is_not_executed_echoed_or_saved(self):
        for header in ("-H 'Cookie: d=xoxd-fake%3D; other=fake'", "--cookie 'd=xoxd-fake'"):
            data = f"curl --url 'https://example.slack.com/api/test?fake' {header} $(echo fake)".encode()
            with self.subTest(header=header), patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                    patch.object(subprocess, "run") as run:
                self.assertEqual(self.guide["main"](["--stdin"]), 1)
                self.assertEqual(out.getvalue().strip(), '{"subdomain": "example", "token": ..., "cookie": ...}')
                self.assertNotIn("fake", err.getvalue())
                with self.assertRaisesRegex(ValueError, "expects JSON"):
                    fen.slack_session(out.getvalue())
                run.assert_not_called()

    def test_curl_requires_an_unambiguous_workspace_origin(self):
        for url in ("http://example.slack.com", "https://example.slack.com.fake",
                    "https://example.slack.com@fake", "https://app.slack.com/client",
                    "https://example.zone.slack.com.fake", "https://example.zone.slack.com@fake",
                    "https://example.zone.extra.slack.com", "https://example..slack.com",
                    "https://example.-zone.slack.com", "https://example.zone-.slack.com",
                    "https://example." + "a" * 64 + ".slack.com",
                    "https://files.slack.com/file", "https://fake.test/?url=https://example.slack.com"):
            result = subprocess.run([str(SLACK), "--stdin"], text=True, capture_output=True,
                                    input=f"curl '{url}' -H 'https://example.slack.com/api/fake'", timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(result.stdout)
            self.assertNotIn("fake", result.stderr)

    def test_long_lines_blank_lines_and_bracketed_paste(self):
        long_line = b"curl 'https://example.slack.com/api/test?fake=" + b"a" * 7200 + b"'"
        spaced = b"curl 'https://example.slack.com/api/test' \\\n\n  -H 'X-Test: fake'"
        for value in (long_line, spaced, b"\x1b[200~" + spaced + b"\n\x1b[201~"):
            self.assertIn(b'"subdomain": "example"', self.terminal_check(value, 1))

    def test_cancel_and_bad_input_restore_echo_without_leaks(self):
        self.terminal_check(b"", 130)
        self.terminal_check(b"\x04", 130)
        self.assertIn(b"Expected cURL", self.terminal_check(b"invalid-fake", 1))


class SlackWorkspaceCommands(unittest.TestCase):
    """Exercise both command parsers against an isolated host state directory."""

    def setUp(self):
        self.guide = runpy.run_path(str(SLACK))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sessions = self.root / "services/slack-user/sessions"
        settings = self.root / "host.json"
        settings.write_text(json.dumps({"state": str(self.root)}))
        self.enterContext(patch.multiple(fen, SETTINGS=settings, CFG={}, STATE=None))
        self.enterContext(patch.object(os, "geteuid", return_value=1000 if fen.MACOS else 0))
        self.enterContext(patch.object(os, "umask"))
        self.enterContext(patch.object(os, "chown"))
        self.enterContext(patch.dict(os.environ, {"FEN_BIN": "/test/fen"}))
        self.up = self.enterContext(patch.object(fen, "up"))
        self.compose = self.enterContext(patch.object(fen, "compose"))
        self.launch = self.enterContext(patch.object(subprocess, "run", side_effect=self.host))

    def host(self, command, *, input, text):
        self.assertEqual(command[:3], ["/test/fen", "secret", "slack-user-session"])
        self.assertNotIn("xox", str(command))
        with patch("sys.stdin", io.StringIO(input or "")):
            return subprocess.CompletedProcess(command, fen.main(command[1:]))

    def cli(self, *args, domain=None, token="xoxc-fake"):
        data = b""
        if domain is not None:
            args = [*args, "--stdin"]
            data = f"curl 'https://{domain}.slack.com/api/test' -b 'd=xoxd-fake%3D' -d 'token={token}'".encode()
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.guide["main"](args), 0)
        self.assertNotIn("xox", out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_add_list_refresh_and_remove(self):
        self.assertIn("No Slack workspaces", self.cli("--list"))
        self.up.assert_not_called()
        self.compose.assert_not_called()
        self.cli("--add", domain="Example")
        path = self.sessions / "example"
        self.assertEqual(json.loads(path.read_text()), SESSION)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.cli("--login", domain="another")
        self.assertEqual(self.cli("--list").splitlines(),
                         ["another\tanother.slack.com", "example\texample.slack.com"])
        self.cli("--reauth", domain="example", token="xoxc-new")
        self.assertEqual(json.loads(path.read_text()), SESSION | {"token": "xoxc-new"})
        self.assertEqual(self.up.call_count, 3)
        self.assertEqual(self.compose.call_count, 3)
        self.compose.reset_mock()
        self.cli("--remove", "another")
        self.compose.assert_called_once_with("restart", "slack-user")
        self.assertEqual(fen.slack_workspaces(), ["example"])
        self.compose.reset_mock()
        self.cli("--logout", "example")
        self.compose.assert_called_once_with("stop", "slack-user")
        self.assertFalse(path.exists())
        self.assertNotIn("slack_user", fen.enabled_mcps())
        self.assertEqual(self.up.call_count, 3)

    def test_alias_refresh_checks_saved_domain_and_never_adds_or_overwrites_by_mistake(self):
        path = self.sessions / "old-name"
        fen.atomic(path, SESSION)
        self.assertEqual(self.cli("--list"), "old-name\texample.slack.com\n")
        for args, domain, reason in [(("--add",), "old-name", "already exists"),
                                     (("--login",), "old-name", "Cannot match"),
                                     (("--reauth", "old-name"), "wrong", "Cannot match"),
                                     (("--reauth",), "unknown", "No saved"),
                                     (("--remove", "unknown"), None, "No saved")]:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, reason):
                self.cli(*args, domain=domain)
        self.up.assert_not_called()
        self.compose.assert_not_called()
        self.assertEqual(json.loads(path.read_text()), SESSION)
        self.cli("--reauth", "old-name", domain="example", token="xoxc-new")
        self.assertEqual(json.loads(path.read_text()), SESSION | {"token": "xoxc-new"})
        self.assertEqual(fen.slack_workspaces(), ["old-name"])

    def test_two_label_hosts_keep_the_full_domain_and_use_the_first_label_locally(self):
        self.cli("--login", domain="Example-Team.Enterprise")
        self.cli("--add", domain="example.region-2")
        self.assertEqual(self.cli("--list").splitlines(), [
            "example\texample.region-2.slack.com",
            "example-team\texample-team.enterprise.slack.com",
        ])
        self.cli("--reauth", domain="example-team.enterprise", token="xoxc-new")
        path = self.sessions / "example-team"
        expected = SESSION | {"subdomain": "example-team.enterprise", "token": "xoxc-new"}
        self.assertEqual(json.loads(path.read_text()), expected)
        for other in ("example-team", "example-team.region-2"):
            with self.assertRaisesRegex(ValueError, "Cannot match"):
                self.cli("--login", domain=other)
            with self.assertRaisesRegex(ValueError, "Cannot match"):
                self.cli("--reauth", "example-team", domain=other)
        self.assertEqual(json.loads(path.read_text()), expected)
        self.cli("--remove", "example-team")
        self.assertEqual(fen.slack_workspaces(), ["example"])

    def test_invalid_flags_names_and_non_slack_operations_are_rejected(self):
        for args in (("--list", "--stdin"), ("--remove", "example", "--stdin"),
                     ("--remove", "../example"), ("--remove", ""), ("--remove",),
                     ("--reauth", "/tmp/name"), ("--login", "--add"), ("--remove", "example", "--list")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as result:
                self.cli(*args)
            self.assertEqual(result.exception.code, 2)
        self.launch.assert_not_called()
        for args in (["slack-user-session", "../test", "--remove"], ["slack-user-session", "test", "--list"],
                     ["slack-token", "--remove"], ["slack-token", "--list"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                fen.main(["secret", *args])
        self.compose.assert_not_called()

    def test_list_and_remove_do_not_follow_links_or_print_invalid_session_contents(self):
        target = self.root / "outside"
        fen.atomic(target, SESSION)
        fen.atomic(self.sessions / "broken", "bad xoxc-fake")
        (self.sessions / "link").symlink_to(target)
        self.assertEqual(self.cli("--list"), "broken\t(invalid session file)\n")
        with self.assertRaisesRegex(ValueError, "regular"):
            self.cli("--remove", "link")
        self.cli("--remove", "broken")
        self.assertTrue((self.sessions / "link").is_symlink())
        self.assertEqual(json.loads(target.read_text()), SESSION)
        self.compose.assert_called_once_with("stop", "slack-user")

    def test_reload_failure_reports_disk_change_and_cached_session_risk(self):
        path = self.sessions / "example"
        fen.atomic(path, SESSION)
        self.compose.side_effect = subprocess.CalledProcessError(1, ["docker"])
        with self.assertRaisesRegex(RuntimeError, "Removed example.*Cached sessions.*stop slack-user"):
            self.cli("--remove", "example")
        self.assertFalse(path.exists())


class StoredSlackSession(unittest.TestCase):
    def test_missing_or_invalid_cookie_blocks_import(self):
        missing = {key: value for key, value in SESSION.items() if key != "cookie"}
        records = [missing, *(SESSION | {"cookie": value} for value in
                              (None, "", "...", "xoxd-placeholder", "xoxd-fake%2", "xoxd-fake%ZZ"))]
        for record in records:
            with self.assertRaisesRegex(ValueError, "Missing cookie|Invalid cookie") as ctx:
                fen.slack_session(json.dumps(record))
            self.assertNotIn("fake", str(ctx.exception))

    def test_validation_names_only_expected_fields(self):
        for change, hint in [({"fake-secret": "private"}, "extra fields"),
                             ({"subdomain": "fake.extra.example"}, "Invalid subdomain"),
                             ({"token": "fake-token"}, "Invalid token"),
                             ({"cookie": "fake-cookie"}, "Invalid cookie"),
                             ({"route": "invalid"}, "Invalid route"),
                             ({"version_ts": "latest"}, "Invalid version_ts")]:
            with self.assertRaisesRegex(ValueError, hint) as ctx:
                fen.slack_session(json.dumps(SESSION | change))
            self.assertNotIn("fake", str(ctx.exception))
