"""Regression checks for pinned workspace handoff and foreground cancellation."""
import argparse
from contextlib import nullcontext
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('fen', Path(__file__).parents[1] / 'scripts/fen.py')
fen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fen)
RUN = '20261020-120000-01234567'


class WorkspaceTests(unittest.TestCase):
    def test_live_pin_survives_path_swap_and_manager_exit(self):
        if not shutil.which('sudo') or not shutil.which('unshare'):
            self.skipTest('requires sudo and mount namespaces')
        command = ['sudo', '-n', 'unshare', '--mount', '--propagation', 'private']
        if subprocess.run([*command, 'true'], capture_output=True).returncode:
            self.skipTest('host bind mounts are unavailable in this environment')
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'project/child').mkdir(parents=True)
            (base / 'project/child/sentinel').write_text('original directory')
            (base / 'outside').mkdir()
            (base / 'outside/sentinel').write_text('outside manager boundary')
            script = '''import importlib.util, pathlib, shutil, sys
from unittest.mock import patch
spec = importlib.util.spec_from_file_location('fen', sys.argv[1])
fen = importlib.util.module_from_spec(spec); spec.loader.exec_module(fen)
base = pathlib.Path(sys.argv[2]); project = base / 'project'
fen.STATE = base / 'state'; fen.STATE.mkdir(mode=0o700)
manager_id = '20261020-120000-aaaaaaaa'; worker_id = '20261020-120000-bbbbbbbb'
try:
    with fen.open_directory(project) as fd: fen.pin_workspace(fd, manager_id, project)
    fen.claim_workspace(manager_id)
    def detached(*args, **kwargs):
        (project / 'child').rename(project / 'moved')
        (project / 'child').symlink_to(base / 'outside', target_is_directory=True)
        fen.claim_workspace(worker_id)
        fen.release_workspace(manager_id)
        assert (fen.workspace_mount(worker_id) / 'sentinel').read_text() == 'original directory'
        return type('Result', (), {'stdout': worker_id + '\\n'})()
    with patch.object(fen, 'new_run_id', return_value=worker_id), patch.object(fen, 'operator_command', side_effect=detached):
        result = fen.management_request({'run_id': manager_id, 'workspace': str(project), 'workspace_pinned': True},
                                        {'action': 'run', 'tool': 'codex', 'workspace': '/workspace/child'})
    assert result['run_id'] == worker_id
finally:
    for run_id in (worker_id, manager_id): fen.release_workspace(run_id)
    shutil.rmtree(fen.STATE)
'''
            result = subprocess.run([*command, '/usr/bin/python3', '-c', script,
                                     str(fen.ROOT / 'scripts/fen.py'), tmp], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_bind_syscall_receives_open_inode_after_path_swap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'project'
            project.mkdir()
            expected = project.stat().st_ino
            with fen.open_directory(root, Path('project')) as fd:
                project.rename(root / 'moved')
                project.symlink_to('/etc', target_is_directory=True)
                with patch.object(fen.ctypes, 'CDLL') as libc:
                    def mount(source, target, filesystem, flags, data):
                        self.assertEqual(os.stat(source).st_ino, expected)
                        self.assertEqual(source, os.fsencode(f'/proc/self/fd/{fd}'))
                        return 0
                    libc.return_value.mount.side_effect = mount
                    fen.bind_directory(fd, root / 'mount')

    def test_claim_is_single_use_and_rejects_lost_mount(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen.os, 'chown'):
            mount = fen.workspace_mount(RUN)
            mount.mkdir(parents=True)
            info = mount.stat()
            pending = mount.parent / 'pending.json'
            record = {'workspace': '/original/project', 'created': time.time(),
                      'device': info.st_dev, 'inode': info.st_ino}
            pending.write_text(json.dumps(record | {'inode': -1}))
            with self.assertRaisesRegex(ValueError, 'pin was lost'):
                fen.claim_workspace(RUN)
            pending.write_text(json.dumps(record))
            self.assertEqual(fen.claim_workspace(RUN), Path('/original/project'))
            with self.assertRaisesRegex(ValueError, 'already claimed'):
                fen.claim_workspace(RUN)
            self.assertEqual(json.loads((mount.parent / 'active.json').read_text())['launcher_pid'], os.getpid())

    def test_worker_mounts_pin_without_resolving_display_path(self):
        args = argparse.Namespace(run_id=RUN, workspace_pin=RUN, workspace=None,
                                  action='run', tool='codex', backend='tmux', command=[])
        record = dict(run_id=RUN, tool='codex', agent_container='agent', browser_container='browser',
                      agent_ip='172.30.90.20', browser_ip='172.30.90.128')
        with patch.object(fen, 'CFG', {'home': '/home/operator'}), \
                patch.object(fen, 'claim_workspace', return_value=Path('/mutable/display/path')), \
                patch.object(fen, 'validate_workspace', side_effect=AssertionError('must not resolve display path')), \
                patch.object(fen, 'command'), patch.object(fen, 'compose', return_value=argparse.Namespace(stdout='gateway')), \
                patch.object(fen, 'inspect', return_value={'State': {'Health': {'Status': 'healthy'}}}), \
                patch.object(fen, 'prepare_login_dirs'), patch.object(fen, 'wait_healthy'), \
                patch.object(fen, 'register', return_value=record), \
                patch.object(fen, 'set_run_phase'), \
                patch.object(fen, 'capability_server', return_value=nullcontext()), \
                patch.object(fen, 'management_server', return_value=nullcontext()), \
                patch.object(fen.subprocess, 'run', return_value=argparse.Namespace(returncode=7)) as run, \
                patch.object(fen, 'unregister') as unregister:
            self.assertEqual(fen.run_agent(args), 7)
        self.assertEqual(run.call_args.kwargs['env']['FEN_WORKSPACE'], str(fen.workspace_mount(RUN)))
        unregister.assert_called_once_with(record)

    def test_pre_registration_failure_releases_claimed_workspace(self):
        args = argparse.Namespace(run_id=RUN, workspace_pin=RUN, workspace=None, action='run')
        with patch.object(fen, 'claim_workspace', return_value=Path('/project')), \
                patch.object(fen, 'command', side_effect=RuntimeError('firewall')), \
                patch.object(fen, 'release_workspace') as release:
            with self.assertRaisesRegex(RuntimeError, 'firewall'):
                fen.run_agent(args)
        release.assert_called_once_with(RUN)

    def test_gc_releases_expired_pending_pins_but_keeps_recent_ones(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)):
            pending = fen.workspace_mount(RUN).parent / 'pending.json'
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({'created': time.time()}))
            with patch.object(fen, 'release_workspace') as release:
                fen.gc_workspaces()
                release.assert_not_called()
                pending.write_text(json.dumps({'created': time.time() - 400}))
                fen.gc_workspaces()
                release.assert_called_once_with(RUN)


class SignalTests(unittest.TestCase):
    def test_subprocess_termination_reaches_real_sudo_controller_cleanup(self):
        if os.geteuid() == 0 or not shutil.which('sudo'):
            self.skipTest('requires a non-root operator with sudo')
        if subprocess.run(['sudo', '-n', 'true'], capture_output=True).returncode:
            self.skipTest('passwordless sudo unavailable')
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                controller = root / 'controller.py'
                controller.write_text('''import os, pathlib, signal, sys, time
root = pathlib.Path(sys.argv[1])
def stop(*args): raise KeyboardInterrupt()
for sig in (signal.SIGTERM, signal.SIGHUP): signal.signal(sig, stop)
try:
    (root / 'ready').write_text(str(os.getpid()))
    while True: time.sleep(1)
except KeyboardInterrupt:
    pass
finally:
    (root / 'cleaned').write_text('controller cleanup completed')
''')
                wrapper = '''import importlib.util, signal, sys
spec = importlib.util.spec_from_file_location('fen', sys.argv[1])
fen = importlib.util.module_from_spec(spec); spec.loader.exec_module(fen)
for sig in (signal.SIGTERM, signal.SIGHUP): signal.signal(sig, fen.interrupted)
fen.controller_args = lambda args: ['/usr/bin/python3', sys.argv[2], sys.argv[3]]
sys.exit(fen.main(['run', '--foreground', 'codex']))
'''
                process = subprocess.Popen([sys.executable, '-c', wrapper, str(fen.ROOT / 'scripts/fen.py'),
                                            str(controller), tmp], stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    deadline = time.monotonic() + 5
                    while not (root / 'ready').exists() and time.monotonic() < deadline:
                        if process.poll() is not None:
                            self.fail(process.communicate()[1].decode())
                        time.sleep(0.02)
                    self.assertTrue((root / 'ready').exists())
                    process.send_signal(sig)
                    process.communicate(timeout=8)
                    self.assertEqual((root / 'cleaned').read_text(), 'controller cleanup completed')
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()
                    if (root / 'ready').exists() and not (root / 'cleaned').exists():
                        subprocess.run(['sudo', '-n', 'kill', '-TERM', (root / 'ready').read_text()], capture_output=True)


if __name__ == '__main__':
    unittest.main()
