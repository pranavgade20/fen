from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fen", Path(__file__).parents[1] / "scripts/fen.py")
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)


class PresetTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        for patcher in (patch.object(fen.Path, 'home', return_value=Path(self.home.name)),
                        patch.object(fen.os, 'geteuid', return_value=1000)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fen(self, *argv):
        with redirect_stdout(io.StringIO()) as out:
            result = fen.main(list(argv))
        return result, out.getvalue()

    def test_presets_save_list_replace_and_remove_fen_run_command_lines(self):
        self.fen('preset', 'add', 'good-morning', '-a', 'mcp:slack_user', 'codex', '$good-morning')
        path = Path(self.home.name) / '.fen/presets.json'
        self.assertEqual(json.loads(path.read_text()),
                         {'good-morning': ['-a', 'mcp:slack_user', 'codex', '$good-morning']})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.fen('preset', 'list')[1],
                         "good-morning: fen run -a mcp:slack_user codex '$good-morning'\n")
        self.fen('preset', 'add', 'good-morning', '--', 'claude', '-p', 'hi')
        self.assertEqual(fen.load_presets(), {'good-morning': ['claude', '-p', 'hi']})
        self.fen('preset', 'remove', 'good-morning')
        self.assertEqual(fen.load_presets(), {})
        with self.assertRaisesRegex(ValueError, 'No preset'):
            self.fen('preset', 'remove', 'good-morning')

    def test_preset_names_and_command_lines_are_checked_when_saved(self):
        for name in ('run', 'ls', 'Good', 'a b'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'preset name'):
                self.fen('preset', 'add', name, 'codex')
        with self.assertRaisesRegex(ValueError, 'internal options'):
            self.fen('preset', 'add', 'x', '--run-id', 'y', 'codex')
        with redirect_stdout(io.StringIO()), patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit):
            self.fen('preset', 'add', 'x', '--bogus', 'codex')
        self.assertEqual(fen.load_presets(), {})

    def test_fen_name_runs_the_preset_with_extra_run_options_first(self):
        self.fen('preset', 'add', 'good-morning', '-a', 'mcp:slack_user', 'codex', '$good-morning')
        with patch.object(fen, 'start_session', return_value=0) as start:
            self.assertEqual(fen.main(['good-morning', '--detach']), 0)
        args = start.call_args.args[0]
        self.assertTrue(args.detach)
        self.assertEqual((args.tool, args.command, args.changes), ('codex', ['$good-morning'], [('add', 'mcp:slack_user')]))
        args.workspace = Path(self.home.name)
        with patch.object(fen.shutil, 'which', side_effect=lambda name: name if name == 'tmux' else None), \
                patch.object(fen.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(fen, 'validate_workspace'), patch('sys.stderr', io.StringIO()):
            fen.start_session(args)
        invocation = shlex.split(run.call_args.args[0][-1])
        self.assertEqual(invocation[-4:], ['--add', 'mcp:slack_user', 'codex', '$good-morning'])


if __name__ == '__main__':
    unittest.main()
