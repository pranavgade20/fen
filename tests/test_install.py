import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


# These exercise the root controller on a Linux host: /proc, openat2, mounts, sudo.
LINUX_ONLY = unittest.skipIf(sys.platform == "darwin", "Linux host controller behavior")

def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / "scripts" / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


installer = module("installer", "install.py")
fen = module("fen", "fen.py")


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()  # macOS temp dirs are behind a symlink
        self.source = self.base / "source with spaces"
        self.runtime = self.base / "runtime"
        self.source.mkdir()
        for name in ("install.sh", "scripts/install.py", "scripts/fen.py", "compose.yaml",
                     "scripts/components.py", "integrations/catalog.json",
                     *(f"{module}/package.json" for module in installer.SUBMODULES)):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("source\n")
        (self.source / "install.sh").chmod(0o777)
        self.addCleanup(patch.stopall)
        patch.object(installer, "ROOT", self.source).start()
        patch.object(installer, "INSTALL_ROOT", self.runtime).start()
        patch.object(installer.os, "chown").start()
        patch.dict(os.environ, {"SUDO_USER": ""}).start()
        patch.object(installer, "install_linux").start()
        patch.object(installer, "install_macos").start()
        patch.object(sys.stdin, "isatty", return_value=False).start()

    def args(self, **changes):
        values = dict(source=None, ref=None, update=False, user=None, state=None,
                      local=False, components=None, defaults=False, select=False,
                      prefix=None, egress_prefix=None, blocked_network=[])
        return argparse.Namespace(**(values | changes))

    def settings(self, **changes):
        return dict(user="operator", home="/home/operator", state=str(self.base / "private"),
                    prefix="172.22.50", egress_prefix="172.22.51",
                    blocked_networks=["8.8.8.8/32"], **changes)

    def save_settings(self, settings):
        self.runtime.mkdir(exist_ok=True)
        (self.runtime / "host.json").write_text(json.dumps(settings))

    def fake_host_command(self, *args, **kwargs):
        argv = list(map(str, args))
        if len(argv) > 3 and argv[3] == "init":
            flags = dict(zip(argv[4::2], argv[5::2]))
            settings = installer.read_settings()
            settings.update(user=flags["--user"], state=flags["--state"], prefix=flags["--prefix"],
                            egress_prefix=flags["--egress-prefix"])
            settings["components"] = flags["--components"].split(",")
            settings.setdefault("blocked_networks", [])
            self.save_settings(settings)
        return subprocess.CompletedProcess(argv, 0)

    def test_local_install_and_update_preserve_config_and_follow_original_directory(self):
        settings = self.settings()
        self.save_settings(settings)
        (self.runtime / ".env").write_text("private env")
        state = Path(settings["state"])
        state.mkdir()
        (state / "credential").write_text("private credential")
        (self.source / "removed.py").write_text("old code")
        with patch.object(installer, "command", side_effect=self.fake_host_command) as command, \
                patch.object(installer.pwd, "getpwnam", return_value=argparse.Namespace(pw_uid=1000)), \
                redirect_stdout(io.StringIO()):
            installer.install(self.args(local=True, components="codex"))
            self.assertEqual(installer.read_settings(), settings | {
                "source": {"kind": "filesystem", "path": str(self.source), "local": True}, "components": ["codex"]})
            (self.source / "removed.py").unlink()
            (self.source / "uncommitted.py").write_text("new code")
            (self.source / "scripts/fen.py").write_text("edited code")
            # Neither the current directory nor the installed runtime becomes the source.
            with patch.object(installer, "ROOT", self.runtime):
                installer.install(self.args(update=True))
            invocations = [list(map(str, call.args)) for call in command.call_args_list]
            self.assertTrue(any(argv[-1] == "build" for argv in invocations))
            self.assertTrue(any(argv[-1] == "up" for argv in invocations))
        self.assertFalse((self.runtime / "removed.py").exists())
        self.assertEqual(json.loads((self.runtime / "version.json").read_text())["source"],
                         {"kind": "filesystem", "path": str(self.source)})
        self.assertEqual((self.runtime / "uncommitted.py").read_text(), "new code")
        self.assertEqual((self.runtime / "scripts/fen.py").read_text(), "edited code")
        self.assertEqual((self.runtime / ".env").read_text(), "private env")
        self.assertEqual((state / "credential").read_text(), "private credential")
        self.assertEqual(installer.read_settings()["prefix"], settings["prefix"])
        self.assertEqual(installer.read_settings()["blocked_networks"], settings["blocked_networks"])
        self.assertEqual(installer.read_settings()["state"], settings["state"])

    def test_normal_install_updates_from_github_without_touching_checkout(self):
        # Stand in for GitHub with a local remote, then move main after install.
        self.init_git()
        upstream = self.base / "github.git"
        self.git("clone", "--bare", self.source, upstream)
        original_command = installer.command

        def command(*args, **kw):
            return original_command(*args, **kw) if args[0] == "git" else self.fake_host_command(*args, **kw)

        self.assertEqual(installer.GITHUB["url"], "https://github.com/pranavgade20/fen.git")
        self.assertEqual(installer.GITHUB["ref"], "main")
        with patch.dict(installer.GITHUB, url=upstream.as_uri()), \
                patch.object(installer, "command", side_effect=command), redirect_stdout(io.StringIO()):
            installer.install(self.args(components="codex,playwright", user="operator", state=str(self.base / "private")))
            self.assertEqual(installer.read_settings()["source"], installer.GITHUB)
            self.assertFalse((self.runtime / "vendor/gsuite-mcp").exists())
            self.assertFalse((self.runtime / "vendor/slack-user-mcp").exists())
            self.commit("second")
            self.git("push", upstream, "main")
            (self.source / "version").write_text("uncommitted")
            with patch.object(installer, "ROOT", self.runtime), patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.dict(installer.CATALOG, choose=lambda _: self.fail("Update should not prompt")):
                installer.install(self.args(update=True))
        self.assertEqual((self.runtime / "version").read_text(), "second")
        self.assertEqual((self.source / "version").read_text(), "uncommitted")
        self.assertEqual(installer.read_settings()["components"], ["codex", "playwright"])

    def test_only_selected_submodules_are_required_or_initialized(self):
        for directory in installer.SUBMODULES:
            shutil.rmtree(self.source / directory)
        with installer.fetch_source({"kind": "filesystem", "path": self.source}, ["codex"]) as path:
            installer.sync_source(path, {}, ["codex"])
        with self.assertRaisesRegex(ValueError, "Missing vendor/gsuite-mcp"):
            installer.prepare_source(self.source, ["codex", "gmail"])
        (self.source / ".git").mkdir()

        for component, directory in (("missive", "vendor/missive-mcp"), ("slack_user", "vendor/slack-user-mcp")):
            def populate(*args):
                self.assertEqual(args, ("-C", self.source, "submodule", "update", "--init", "--", directory))
                module = self.source / directory
                module.mkdir()
                (module / "package.json").write_text("{}")

            with patch.object(installer, "git_as_caller", side_effect=populate) as git:
                installer.prepare_source(self.source, ["claude", component])
                git.assert_called_once()
        self.assertFalse((self.source / "vendor/gsuite-mcp").exists())

    def test_older_installer_can_upgrade_bundled_slack_user(self):
        module = Path("vendor/slack-user-mcp")
        (self.runtime / module).mkdir(parents=True)
        (self.source / module / "node_modules").mkdir()
        session = self.runtime / "state/services/slack-user/sessions/demo"
        session.parent.mkdir(parents=True)
        session.write_text("preserved")
        self.init_git()
        source = {"kind": "filesystem", "path": str(self.source)}
        revision = installer.source_revision(self.source, source)
        with patch.object(installer, "fetch_source") as fetch:
            self.assertFalse(installer.complete_submodules(self.runtime, revision, ["codex"]))
            fetch.assert_not_called()
        selected = ["codex", "slack_user"]
        self.assertTrue(installer.complete_submodules(self.runtime, revision, selected))
        self.assertTrue((self.runtime / module / "package.json").is_file())
        self.assertFalse((self.runtime / module / "node_modules").exists())
        self.assertFalse((self.runtime / "vendor/gsuite-mcp").exists())
        self.assertEqual(session.read_text(), "preserved")
        self.assertFalse(installer.complete_submodules(self.runtime, revision, selected))

    def test_upgrade_does_not_mix_different_fen_commits(self):
        self.init_git()
        source = {"kind": "git", "url": str(self.source), "ref": "main"}
        revision = installer.source_revision(self.source, source)
        self.commit("second")
        with self.assertRaisesRegex(ValueError, "source changed"):
            installer.complete_submodules(self.runtime, revision, ["codex", "slack_user"])
        self.assertFalse((self.runtime / "vendor/slack-user-mcp").exists())

    def test_interactive_selection_and_legacy_defaults(self):
        defaults = [*installer.CATALOG["AGENTS"], "playwright", "gmail"]
        self.assertEqual(installer.selection(self.args(), {}), defaults)
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.dict(installer.CATALOG, choose=lambda selected: [n for n in selected if n != "gmail"]):
            self.assertEqual(installer.selection(self.args(), {}), defaults[:-1])
            self.assertEqual(installer.selection(self.args(defaults=True), {}), defaults)
            self.assertEqual(installer.selection(self.args(update=True, select=True), {"components": ["codex", "gmail"]}),
                             ["codex"])
        legacy = installer.selection(self.args(update=True), self.settings())
        self.assertIn("missive", legacy)
        self.assertIn("slack_user", legacy)
        for components in ("gmail", "", "codex,unknown", "codex,openaiDeveloperDocs"):
            with self.assertRaises(ValueError):
                installer.selection(self.args(components=components), {})

    def test_update_removes_retired_docs_without_changing_google_choice(self):
        for selected in (["codex", "playwright"], ["claude", "gmail"]):
            settings = self.settings(components=selected + ["openaiDeveloperDocs"])
            self.assertEqual(installer.selection(self.args(update=True), settings), selected)

    @LINUX_ONLY
    def test_operator_is_invoking_user_even_when_uid_is_not_1000(self):
        with patch.dict(os.environ, SUDO_USER="operator"):
            self.assertEqual(installer.operator_name(None, {}), "operator")
            self.assertEqual(installer.operator_name("other", {}), "other")
            self.assertEqual(installer.operator_name(None, {"user": "original"}), "original")

    def test_source_copy_excludes_secrets_git_caches_and_symlinks(self):
        for name in (".git/config", ".env", "host.json", "state/secret", "node_modules/cache",
                     "__pycache__/cache.pyc", "nested/.env", "temp/session.har", "trace.har",
                     ".fen/mcp-output/private", ".env.local", "browser.env", "events.jsonl", "token.json", "tls.key"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("do not install")
        (self.source / "link").symlink_to(self.base)
        self.save_settings(self.settings())
        state = self.runtime / "private-state"
        state.mkdir()
        (state / "secret").write_text("keep")
        installer.sync_source(self.source, {"state": str(state)})
        self.assertEqual((state / "secret").read_text(), "keep")
        for name in (".git", ".env", "state", "node_modules", "__pycache__", "nested/.env", "link",
                     "temp", "trace.har", ".fen", ".env.local", "browser.env", "events.jsonl", "token.json", "tls.key"):
            self.assertFalse((self.runtime / name).exists(), name)
        self.assertEqual((self.runtime / "install.sh").stat().st_mode & 0o7777, 0o755)
        self.assertEqual((self.runtime / "scripts/fen.py").stat().st_mode & 0o7777, 0o644)

    def test_missing_source_or_invalid_snapshot_keeps_installed_files(self):
        self.save_settings(self.settings(source={"kind": "filesystem", "path": str(self.base / "missing"), "local": True}))
        (self.runtime / "old.py").write_text("keep")
        original = (self.runtime / "host.json").read_bytes()
        with patch.object(installer, "command") as command:
            with self.assertRaisesRegex(ValueError, "source is unavailable"):
                installer.install(self.args(update=True))
        command.assert_not_called()
        (self.source / "scripts/fen.py").unlink()
        with self.assertRaisesRegex(ValueError, "Not a Fen source"):
            installer.sync_source(self.source, {})
        self.assertEqual((self.runtime / "old.py").read_text(), "keep")
        self.assertEqual((self.runtime / "host.json").read_bytes(), original)

    def test_custom_state_within_source_is_not_copied(self):
        state = self.source / "private-runtime"
        state.mkdir()
        (state / "secret").write_text("private")
        installer.sync_source(self.source, {"state": str(state)})
        self.assertFalse((self.runtime / "private-runtime").exists())
        self.assertEqual((state / "secret").read_text(), "private")

    def test_install_source_cannot_be_inside_runtime(self):
        nested = self.runtime / "checkout"
        nested.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "outside the installed runtime"):
            installer.source_for(self.args(source=str(nested)), {})

    def test_old_install_follows_github_and_cannot_change_host_identity(self):
        settings = self.settings()
        self.assertEqual(installer.source_for(self.args(update=True), settings), installer.GITHUB)
        settings["source"] = {"kind": "filesystem", "path": str(self.source)}
        self.assertEqual(installer.source_for(self.args(update=True), settings), installer.GITHUB)
        self.assertEqual(installer.source_for(self.args(), settings),
                         {"kind": "filesystem", "path": str(self.source), "local": False})
        for change in (dict(prefix="172.22.60"), dict(egress_prefix="172.22.61"), dict(state="/other")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Existing host settings differ"):
                installer.init_flags(self.args(**change), settings, "operator")
        with self.assertRaisesRegex(ValueError, "operator account"):
            installer.operator_name("other", settings)

    @LINUX_ONLY
    def test_operator_defaults_to_uid_1000_or_agent(self):
        with patch.object(installer.pwd, "getpwuid", return_value=argparse.Namespace(pw_name="myuser")):
            self.assertEqual(installer.operator_name(None, {}), "myuser")
        with patch.object(installer.pwd, "getpwuid", side_effect=KeyError):
            self.assertEqual(installer.operator_name(None, {}), "agent")

    def test_invalid_network_options_fail_before_host_changes(self):
        for change in (dict(prefix="8.8.8"), dict(prefix="172.30.91"),
                       dict(blocked_network=["::1/128"]), dict(blocked_network=["invalid"])):
            with self.subTest(change=change), patch.object(installer, "command") as command:
                with self.assertRaises(ValueError):
                    installer.install(self.args(**change))
                command.assert_not_called()

    @LINUX_ONLY
    def test_update_uses_normal_admin_sudo_and_propagates_failure(self):
        with patch.object(fen.os, "geteuid", return_value=1000), \
                patch.object(fen.os, "execvp", return_value=5) as execute:
            self.assertEqual(fen.main(["update"]), 5)
        execute.assert_called_once_with("sudo", ["sudo", *fen.controller_args(["update"])])
        with patch.object(fen.os, "geteuid", return_value=0), patch.object(fen.os, "umask"), \
                patch.object(fen, "load", return_value=self.settings()), \
                patch.object(fen, "command", return_value=subprocess.CompletedProcess([], 3)) as command:
            self.assertEqual(fen.main(["update"]), 3)
        self.assertEqual(command.call_args.args, ("/usr/bin/python3", "-I", fen.ROOT / "scripts/install.py", "--update"))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.source), *map(str, args)],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, content):
        (self.source / "version").write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", content)

    def init_git(self):
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Fen tests")
        self.git("config", "user.email", "fen@example.invalid")
        self.commit("first")

    def test_revision_only_lists_selected_submodules_and_keeps_the_full_commit(self):
        def git(argv, **kwargs):
            output = {"rev-parse": "1" * 40 if argv[-1] == "HEAD" else "",
                      "submodule": f" {'a' * 40} vendor/gsuite-mcp (main)\n+{'b' * 40} vendor/missive-mcp\n"}
            return subprocess.CompletedProcess(argv, 0, output.get(argv[3], ""))

        with patch.object(installer.subprocess, "run", side_effect=git):
            info = installer.source_revision(self.source, {"kind": "filesystem"}, ["codex", "gmail"])
        self.assertEqual(info["submodules"], {
            "vendor/gsuite-mcp": {"commit": "a" * 40, "matches_recorded": True}})

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_source_revision_records_commit_and_warns_when_the_checkout_was_not_pulled(self):
        self.init_git()
        remote = self.base / "remote.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.source), str(remote)], check=True)
        self.git("remote", "add", "origin", remote)
        self.git("fetch", "-q", "origin")
        self.git("branch", "-q", "--set-upstream-to=origin/main")
        source = {"kind": "filesystem", "path": str(self.source)}
        info = installer.source_revision(self.source, source)
        self.assertEqual(info["commit"], self.git("rev-parse", "HEAD"))
        self.assertEqual((info["branch"], info["dirty"], info["upstream"]["state"]), ("main", False, "up to date"))
        self.assertEqual(installer.describe_revision(info)[1:], [])
        # Someone else pushes; this checkout neither fetches nor pulls.
        other = self.base / "other"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        for args in (("config", "user.name", "x"), ("config", "user.email", "x@example.invalid"),
                     ("commit", "-q", "--allow-empty", "-m", "pushed elsewhere"), ("push", "-q")):
            subprocess.run(["git", "-C", str(other), *args], check=True)
        (self.source / "version").write_text("local edit")
        info = installer.source_revision(self.source, source)
        self.assertEqual((info["dirty"], info["upstream"]["state"]), (True, "behind"))
        lines = installer.describe_revision(info)
        self.assertIn("uncommitted changes", lines[0])
        self.assertIn("git pull", lines[1])
        self.assertNotIn("commit", installer.source_revision(self.base, source))  # not a checkout

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_failed_git_fetch_preserves_install_and_recorded_source(self):
        settings = self.settings(source={"kind": "git", "url": (self.base / "missing.git").as_uri(), "ref": "main"})
        self.save_settings(settings)
        (self.runtime / "old.py").write_text("keep")
        real_command = installer.command

        def command(*args, **kwargs):
            if args[0] == "git":
                return real_command(*args, **kwargs)
            return self.fake_host_command(*args, **kwargs)

        with patch.object(installer, "command", side_effect=command), \
                patch.object(installer.pwd, "getpwnam", return_value=argparse.Namespace(pw_uid=1000)), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.install(self.args(update=True))
        self.assertEqual((self.runtime / "old.py").read_text(), "keep")
        self.assertEqual(installer.read_settings(), settings)

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_git_update_fetches_latest_recorded_branch_and_removes_deleted_files(self):
        self.init_git()
        source = installer.source_for(self.args(source=self.source.as_uri()), {})
        with installer.fetch_source(source) as checkout:
            installer.sync_source(checkout, {})
        self.assertEqual(source["ref"], "main")
        (self.source / "obsolete").write_text("old")
        self.commit("second")
        with installer.fetch_source(source) as checkout:
            installer.sync_source(checkout, {})
        self.assertEqual((self.runtime / "version").read_text(), "second")
        (self.source / "obsolete").unlink()
        self.commit("third")
        self.git("checkout", "-qb", "new-default")
        self.commit("other branch")
        with installer.fetch_source(source) as checkout:
            installer.sync_source(checkout, {})
        self.assertEqual((self.runtime / "version").read_text(), "third")
        self.assertFalse((self.runtime / "obsolete").exists())
        self.assertFalse((self.runtime / ".git").exists())

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_git_tag_bare_repo_and_local_checkout_sources(self):
        self.init_git()
        self.git("tag", "v1")
        self.commit("second")
        source = installer.source_for(self.args(source=str(self.source), ref="v1"), {})
        with installer.fetch_source(source) as checkout:
            self.assertEqual((checkout / "version").read_text(), "first")
        self.assertEqual(source["ref"], "v1")
        self.assertEqual(installer.source_for(self.args(), {})["kind"], "filesystem")
        bare = self.base / "bare.git"
        self.git("clone", "-q", "--bare", self.source, bare)
        source = installer.source_for(self.args(source=str(bare)), {})
        self.assertEqual(source["kind"], "git")
        with installer.fetch_source(source) as checkout:
            self.assertEqual((checkout / "version").read_text(), "second")


if __name__ == "__main__":
    unittest.main()
