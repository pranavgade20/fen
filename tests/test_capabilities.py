import argparse
from contextlib import contextmanager, redirect_stdout
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
RUN = '20261022-120000-01234567'


# These exercise the root controller on a Linux host: /proc, openat2, mounts, sudo.
LINUX_ONLY = unittest.skipIf(sys.platform == "darwin", "Linux host controller behavior")

def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fen = module('fen_caps', 'scripts/fen.py')
bridge_module = module('mcp_bridge', 'images/mcp.py')
github = module('github_caps', 'images/github.py')
client = module('fen_client_caps', 'images/fen-client.py')


@contextmanager
def echo_socket(path):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            while data := self.request.recv(65536):
                self.request.sendall(data)
    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
    with Server(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


class CapabilityTests(unittest.TestCase):
    def test_defaults_order_and_unknown_or_unconfigured_grants(self):
        with patch.object(fen, 'enabled_mcps', return_value=['playwright', 'gmail']):
            self.assertEqual(fen.select_capabilities([]), ['mcp:gmail', 'mcp:playwright'])
            self.assertEqual(fen.select_capabilities([
                ('drop', 'mcp:gmail'), ('add', 'docker'), ('drop', 'docker'), ('add', 'github')]),
                ['github', 'mcp:playwright'])
            for changes in [[('add', 'mcp:airtable')], [('drop', 'mcp:typo')], [('exec', 'docker')], ['docker']]:
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    fen.select_capabilities(changes)
            with self.assertRaisesRegex(ValueError, 'Manager has not been granted'):
                fen.select_capabilities([('add', 'github')], [], ['mcp:gmail'])

    @LINUX_ONLY
    def test_run_short_flags_and_detached_handoff_preserve_order(self):
        with patch.object(fen.os, 'geteuid', return_value=1000), \
                patch.object(fen, 'start_session', return_value=0) as start:
            fen.main(['run', '--detach', '-a', 'docker', '-d', 'mcp:gmail', '-a', 'github', 'codex', 'hello'])
        args = start.call_args.args[0]
        self.assertTrue(args.detach)
        self.assertEqual(args.changes, [('add', 'docker'), ('drop', 'mcp:gmail'), ('add', 'github')])
        args.workspace = Path('/tmp')
        for backend in ('tmux', 'screen'):
            with patch.object(fen.shutil, 'which', side_effect=lambda name: name if name == backend else None), \
                    patch.object(fen.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                    patch.object(fen, 'validate_workspace'), redirect_stdout(io.StringIO()):
                fen.start_session(args)
            invocation = run.call_args.args[0]
            invocation = shlex.split(invocation[-1]) if backend == 'tmux' else invocation
            self.assertEqual(invocation[-8:], ['--add', 'docker', '--drop', 'mcp:gmail', '--add', 'github', 'codex', 'hello'])

    def test_manager_cannot_self_grant_host_capabilities_or_dropped_mcps(self):
        manager = {'run_id': RUN, 'mcps': ['playwright'], 'capabilities': ['mcp:playwright']}
        with patch.object(fen, 'pin_workspace') as pin, patch.object(fen, 'enabled_mcps', return_value=['playwright', 'gmail']):
            for name in ('github', 'docker', 'mcp:gmail'):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'limited to read and write'):
                    fen.management_request(manager, {'action': 'run', 'tool': 'codex', 'changes': [('add', name)]})
            pin.assert_not_called()

    def test_management_client_cannot_patch_capabilities(self):
        with patch.object(client, 'request') as request, patch.object(sys, 'stderr', io.StringIO()):
            with self.assertRaises(SystemExit):
                client.main(['patch', '-a', 'docker', RUN])
        request.assert_not_called()

    @LINUX_ONLY
    def test_missing_docker_socket_and_github_credentials_fail_clearly(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'DOCKER_SOCKET', Path(tmp) / 'absent'):
            with self.assertRaisesRegex(ValueError, 'Docker socket is unavailable'):
                fen.prepare_capabilities(['docker'])
        with patch.object(fen, 'CFG', {'user': 'operator'}), \
                patch.object(fen, 'operator_command', side_effect=subprocess.CalledProcessError(1, ['gh'])):
            with self.assertRaisesRegex(ValueError, 'gh auth login'):
                fen.prepare_capabilities(['github'])

    def test_github_reads_current_credential_per_invocation_without_persisting_env(self):
        with patch.object(sys, 'argv', ['gh', 'repo', 'view']), \
                patch.dict(os.environ, {'GH_TOKEN': 'caller-token'}), \
                patch.object(Path, 'read_text', side_effect=['first-token\n', 'second-token\n', FileNotFoundError()]), \
                patch.object(os, 'execve') as execute:
            for expected in ('first-token', 'second-token', 'caller-token'):
                github.main()
                binary, argv, env = execute.call_args.args
                self.assertEqual(binary, '/usr/bin/gh')
                self.assertEqual(argv, ['gh', 'repo', 'view'])
                self.assertEqual(env['GH_TOKEN'], expected)
                self.assertEqual(os.environ['GH_TOKEN'], 'caller-token')

    @unittest.skipUnless(shutil.which('gh') and shutil.which('git'), 'requires Git and GitHub CLI')
    @LINUX_ONLY
    def test_real_git_helper_observes_token_rotation_and_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            token, helper = base / 'github-token', base / 'helper.py'
            helper.write_text('''import pathlib, runpy, sys
module = runpy.run_path(sys.argv.pop(1))
token = pathlib.Path(sys.argv.pop(1))
module['main'].__globals__['Path'] = lambda name: token
module['main']()
''')
            command = '!' + shlex.join([sys.executable, str(helper), str(ROOT / 'images/github.py'),
                                        str(token), 'auth', 'git-credential'])
            argv = ['git', '-c', 'credential.helper=', '-c', 'credential.https://github.com.helper=' + command,
                    'credential', 'fill']
            env = {'PATH': os.environ['PATH'], 'HOME': tmp, 'GH_CONFIG_DIR': str(base / 'gh'),
                   'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TERMINAL_PROMPT': '0',
                   'GH_PROMPT_DISABLED': '1'}
            for value in ('test-token-one', 'test-token-two'):
                token.write_text(value + '\n')
                result = subprocess.run(argv, input='protocol=https\nhost=github.com\n\n',
                                        env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('password=' + value, result.stdout)
            token.unlink()
            result = subprocess.run(argv, input='protocol=https\nhost=github.com\n\n',
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('password=', result.stdout)

    @LINUX_ONLY
    def test_live_patch_updates_grants_configs_and_socket_without_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(os, 'chown'), patch.object(fen, 'enabled_mcps', return_value=['playwright', 'gmail']), \
                patch.object(fen, 'github_token', return_value='test-github-token'), \
                patch.object(fen, 'resolve_ssh', return_value={'host': 'box.example.com', 'port': 2222, 'user': 'root',
                                                               'keys': [], 'public_keys': []}) as resolve, \
                patch.object(fen, 'open_ssh_ports') as ports, patch.object(fen, 'Browser'):
            base = Path(tmp)
            record = fen.register('codex', '/project', RUN)
            config = base / 'runs' / RUN / 'config'
            upstream = base / 'docker.sock'
            with echo_socket(upstream), patch.object(fen, 'DOCKER_SOCKET', upstream):
                with fen.capability_server(record):
                    self.assertFalse((config / 'docker.sock').exists())
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        result = fen.patch_agent('fen-' + RUN, [('add', 'docker'), ('add', 'github'), ('drop', 'mcp:gmail'),
                                                                ('add', 'ssh:Box')])
                        resolve.assert_called_once_with('box')
                        ports.assert_called_with({2222})
                        self.assertIn('HostName box.example.com', (config / 'ssh_config').read_text())
                        self.assertTrue((config / 'ssh-agent.sock').is_socket())
                        keys = subprocess.run(['ssh-add', '-L'], env={**os.environ, 'SSH_AUTH_SOCK': str(config / 'ssh-agent.sock')},
                                              capture_output=True, text=True)
                        self.assertIn('ssh-ed25519', keys.stdout)
                        self.assertEqual(json.loads((base / 'config/gateway.json').read_text())['clients'][record['agent_ip']]['ssh'],
                                         ['box.example.com:2222'])
                        connection.settimeout(2)
                        connection.connect(str(config / 'docker.sock'))
                        payload = b'HTTP/1.1 101 UPGRADED\r\n\r\n\x00\xffbinary exec data'
                        connection.sendall(payload)
                        self.assertEqual(connection.recv(len(payload)), payload)
                        self.assertIn('docker', result['capabilities'])
                        self.assertEqual((config / 'github-token').stat().st_mode & 0o777, 0o600)
                        self.assertEqual((config / 'github-token').read_text(), 'test-github-token\n')
                        self.assertNotIn('test-github-token', json.dumps(result))
                        claude = json.loads((config / 'mcp.json').read_text())['mcpServers']
                        codex = tomllib.loads((config / 'mcp.toml').read_text())['mcp_servers']
                        self.assertNotIn('gmail', claude)
                        self.assertFalse(codex['gmail']['enabled'])
                        self.assertIn('fen', claude)
                        self.assertIn('fen', codex)
                        routed = json.loads((base / 'config/gateway.json').read_text())['clients'][record['agent_ip']]['mcps']
                        self.assertNotIn('gmail', routed)
                        result = fen.patch_agent(RUN, [('drop', 'docker'), ('drop', 'github'), ('add', 'mcp:gmail'),
                                                       ('drop', 'ssh:box')])
                        self.assertEqual(connection.recv(1), b'')  # existing Docker streams are revoked too
                        self.assertFalse((config / 'ssh-agent.sock').exists())
                        self.assertFalse((base / 'runs' / RUN / 'ssh-agent.sock').exists())
                        self.assertFalse((config / 'docker.sock').exists())
                        self.assertFalse((config / 'github-token').exists())
                        self.assertIn('mcp:gmail', result['capabilities'])
                    # Validation is atomic: a later bad grant does not apply earlier changes.
                    before = (base / 'registry.json').read_bytes()
                    with self.assertRaisesRegex(ValueError, 'Unknown capability'):
                        fen.patch_agent(RUN, [('add', 'docker'), ('add', 'bogus')])
                    self.assertEqual((base / 'registry.json').read_bytes(), before)
                    self.assertFalse((config / 'docker.sock').exists())
                    real_atomic = fen.atomic
                    failed = False
                    def fail_config_once(path, *args, **kwargs):
                        nonlocal failed
                        if Path(path).name == 'mcp.toml' and not failed:
                            failed = True
                            raise OSError('simulated config write failure')
                        return real_atomic(path, *args, **kwargs)
                    with patch.object(fen, 'atomic', side_effect=fail_config_once):
                        with self.assertRaisesRegex(ValueError, 'simulated config write failure'):
                            fen.patch_agent(RUN, [('add', 'docker'), ('add', 'github'), ('drop', 'mcp:gmail')])
                    self.assertEqual((base / 'registry.json').read_bytes(), before)
                    self.assertFalse((config / 'docker.sock').exists())
                    self.assertFalse((config / 'github-token').exists())
                    self.assertIn('gmail', json.loads((config / 'mcp.json').read_text())['mcpServers'])
                    manager = fen.register('claude', '/manager', '20261022-120000-abcdefab', manager=True,
                                           selected=['mcp:playwright'])
                    with self.assertRaisesRegex(ValueError, 'Manager has not been granted'):
                        fen.patch_agent(RUN, [('add', 'github')], manager['run_id'])
                self.assertFalse((base / 'runs' / RUN / 'control.sock').exists())

    def test_browser_runs_only_while_playwright_is_granted(self):
        # macOS per-user temp paths exceed its 104-byte Unix socket path limit.
        temp_root = '/tmp' if sys.platform == 'darwin' else None
        with tempfile.TemporaryDirectory(dir=temp_root) as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(os, 'chown'), patch.object(fen, 'enabled_mcps', return_value=['playwright']), \
                patch.object(fen, 'Browser') as browser:
            record = fen.register('codex', '/project', RUN, selected=[])
            with fen.capability_server(record):
                browser.assert_not_called()
                fen.patch_agent(RUN, [('add', 'mcp:playwright')])
                browser.assert_called_once()
                fen.patch_agent(RUN, [('drop', 'mcp:gmail')])
                browser.assert_called_once()  # unrelated patches keep the running browser
                fen.patch_agent(RUN, [('drop', 'mcp:playwright')])
                browser.return_value.close.assert_called_once()
                fen.patch_agent(RUN, [('add', 'mcp:playwright')])
                self.assertEqual(browser.call_count, 2)
            self.assertEqual(browser.return_value.close.call_count, 2)  # the run's exit removes it too

    def test_numbered_instances_need_their_base_mcp(self):
        with patch.object(fen, 'enabled_mcps', return_value=['playwright']), \
                patch.object(fen, 'custom_mcps', return_value={}):
            self.assertEqual(fen.select_capabilities([('add', 'mcp:playwright_2'), ('add', 'mcp:playwright_1')]),
                             ['mcp:playwright', 'mcp:playwright_1', 'mcp:playwright_2'])
            for name in ('mcp:playwright_0', 'mcp:playwright_10', 'mcp:bogus_2'):
                with self.assertRaisesRegex(ValueError, 'Unknown capability'):
                    fen.select_capabilities([('add', name)])
            with self.assertRaisesRegex(ValueError, 'not configured'):
                fen.select_capabilities([('add', 'mcp:gmail_2')])
            with self.assertRaisesRegex(ValueError, 'Manager has not been granted mcp:playwright'):
                fen.select_capabilities([('add', 'mcp:playwright_2')], [], ['mcp:gmail'])
            self.assertEqual(fen.select_capabilities([('add', 'mcp:playwright_2')], [], ['mcp:playwright']),
                             ['mcp:playwright_2'])

    def test_each_playwright_instance_gets_its_own_browser_and_address(self):
        temp_root = '/tmp' if sys.platform == 'darwin' else None
        other = '20261022-120000-89abcdef'
        with tempfile.TemporaryDirectory(dir=temp_root) as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(os, 'chown'), patch.object(fen, 'enabled_mcps', return_value=['playwright']), \
                patch.object(fen, 'Browser') as browser:
            record = fen.register('codex', '/project', RUN, selected=['mcp:playwright'])
            neighbour = fen.register('claude', '/project', other, selected=[])
            config = Path(tmp) / 'runs' / RUN / 'config'
            with fen.capability_server(record):
                fen.patch_agent(RUN, [('add', 'mcp:playwright_2'), ('add', 'mcp:playwright_3')])
                self.assertEqual(sorted(call.args[1:] for call in browser.call_args_list[1:]), [
                    ('fen-browser-' + RUN + '-playwright_2', '172.30.90.192'),
                    ('fen-browser-' + RUN + '-playwright_3', '172.30.90.193')])
                clients = json.loads((Path(tmp) / 'config/gateway.json').read_text())['clients']
                self.assertEqual(clients[record['agent_ip']]['browsers'], {
                    'playwright': record['browser_ip'], 'playwright_2': '172.30.90.192',
                    'playwright_3': '172.30.90.193'})
                self.assertEqual(clients[record['agent_ip']]['instances'],
                                 {'playwright_2': 'playwright', 'playwright_3': 'playwright'})
                self.assertEqual(clients['172.30.90.193']['role'], 'browser')
                servers = json.loads((config / 'mcp.json').read_text())['mcpServers']
                self.assertEqual(servers['playwright_2']['args'][-1], 'playwright_2')
                fen.patch_agent(RUN, [('drop', 'mcp:playwright_2')])
                self.assertEqual(browser.return_value.close.call_count, 1)
                self.assertNotIn('172.30.90.192', json.loads((Path(tmp) / 'config/gateway.json').read_text())['clients'])
                # A freed address goes to the next browser that needs one, from any run.
                self.assertEqual(fen.reserve_browser(neighbour, 'playwright_1')['ip'], '172.30.90.192')
            self.assertEqual(browser.return_value.close.call_count, 3)
            self.assertEqual(json.loads((Path(tmp) / 'registry.json').read_text())[RUN]['browsers'], {})

    def test_shared_browser_serves_every_user_and_stops_with_the_last(self):
        other = '20261022-120000-89abcdef'
        containers = {}
        def start(*args, **kwargs):
            containers[fen.SHARED_BROWSER] = {'State': {'Running': True}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'SETTINGS', Path(tmp) / 'host.json'), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'blocked_networks': [], 'home': tmp}), \
                patch.object(os, 'chown'), patch.object(fen, 'compose', side_effect=start) as compose, \
                patch.object(fen, 'inspect', side_effect=containers.get), patch.object(fen, 'wait_healthy'):
            (Path(tmp) / 'host.json').write_text(json.dumps(fen.CFG))
            alone = fen.register('codex', '/project', '20261022-120000-00000000', selected=['mcp:playwright'])
            with redirect_stdout(io.StringIO()):
                fen.configure('share_browser', 'true')
            self.assertTrue(json.loads((Path(tmp) / 'host.json').read_text())['share_browser'])
            first = fen.register('codex', '/project', RUN, selected=['mcp:playwright'])
            second = fen.register('claude', '/project', other, selected=['mcp:playwright'])
            self.assertFalse(alone['shared_browser'])
            self.assertTrue(first['shared_browser'])
            # Both agents reach the one browser; the run with its own browser is unchanged.
            clients = json.loads((Path(tmp) / 'config/gateway.json').read_text())['clients']
            self.assertEqual(clients[first['agent_ip']]['browsers']['playwright'], '172.30.90.5')
            self.assertEqual(clients[second['agent_ip']]['browsers']['playwright'], '172.30.90.5')
            self.assertEqual(clients[alone['agent_ip']]['browsers']['playwright'], alone['browser_ip'])
            self.assertNotIn(first['browser_ip'], clients)
            self.assertEqual(clients['172.30.90.5']['run_id'], 'shared-browser')
            self.assertEqual(fen.browser_container(other), 'fen-browser-shared')
            with patch.object(fen.subprocess, 'run') as run:
                browsers = [fen.SharedBrowser(first), fen.SharedBrowser(second)]
                compose.assert_called_once()
                self.assertEqual(compose.call_args.kwargs['env']['FEN_SHARED_BROWSER'], '1')
                self.assertEqual(compose.call_args.kwargs['env']['FEN_BROWSER_IP'], '172.30.90.5')
                run.reset_mock()
                browsers[0].close()
                run.assert_not_called()
                fen.release_shared_browser(other)  # As fen kill does through unregister.
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], ['docker', 'rm', '-f', 'fen-browser-shared'])

    def test_slack_service_needs_its_token_and_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'SETTINGS', Path(tmp) / 'host.json'), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'egress_prefix': '172.30.91', 'blocked_networks': [], 'home': tmp}), \
                patch.object(os, 'chown'), patch.object(fen, 'install_firewall'), \
                patch.object(fen, 'compose') as compose:
            (Path(tmp) / 'host.json').write_text(json.dumps(fen.CFG))
            self.assertNotIn('slack', fen.enabled_mcps())
            fen.atomic(Path(tmp) / 'services/slack/credentials/token', 'xoxb-test\n')
            self.assertNotIn('slack', fen.enabled_mcps())  # also needs its source
            with self.assertRaisesRegex(ValueError, 'absolute path'):
                fen.configure('slack_mcp_source', 'slack-mcp')
            (Path(tmp) / 'slack-mcp').mkdir()
            (Path(tmp) / 'slack-mcp/package.json').write_text('{}')
            with patch.object(fen, 'ROOT', Path(tmp)), redirect_stdout(io.StringIO()):
                fen.configure('slack_mcp_source', str(Path(tmp) / 'slack-mcp'))
            self.assertIn(f"FEN_SLACK_MCP={tmp}/slack-mcp\n", (Path(tmp) / '.env').read_text())
            self.assertIn('slack', fen.enabled_mcps())
            fen.up()
            self.assertIn('slack', compose.call_args.args)
            fen.render_registry()
            gateway = json.loads((Path(tmp) / 'config/gateway.json').read_text())
            self.assertEqual(gateway['clients']['172.30.90.6'], {'name': 'slack', 'role': 'service', 'domains': ['slack.com']})
            self.assertEqual(gateway['mcps']['slack']['host'], '172.30.90.6')
            self.assertEqual(gateway['mcps']['slack']['secret'], 'slack-mcp-key')
            # Every Slack write waits for the thread owner's Allow/Deny.
            self.assertTrue({'post_message', 'upload_file', 'add_reaction', 'add_reactions'} <= set(gateway['mcps']['slack']['confirm_tools']))
            with patch.dict(fen.CFG, egress_prefix='172.30.91'):
                self.assertIn('172.30.90.6', fen.firewall_text())

    def test_missive_label_creation_waits_for_confirmation(self):
        with patch.object(fen, 'CFG', {'prefix': '172.30.90'}), patch.object(fen, 'installed', lambda name: name == 'missive'):
            _, routes = fen.integration_routes()
        self.assertEqual(routes['missive']['confirm_tools'], ['create_shared_labels'])
        # The flag may only be on together with the confirmation above.
        self.assertIn('MISSIVE_ENABLE_LABEL_CREATION: "true"', (Path(fen.__file__).parents[1] / 'compose.yaml').read_text())

    def test_slack_user_build_without_bot_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'SETTINGS', Path(tmp) / 'host.json'), \
                patch.object(fen, 'CFG', {}), patch.object(fen, 'STATE', None), patch.object(os, 'umask'), \
                patch.object(os, 'geteuid', return_value=1000 if fen.MACOS else 0), \
                patch.object(fen, 'VERSION', Path(tmp) / 'version.json'), patch.object(fen, 'chown'), \
                patch.object(fen, 'image_ids', return_value={}) as images, \
                patch.object(fen, 'latest_cli_versions', return_value={}), patch.object(fen, 'compose') as compose:
            fen.SETTINGS.write_text(json.dumps({'state': tmp, 'components': ['codex', 'slack_user', 'slack']}))
            compose.return_value.stdout = 'fen-gateway:local\ncodex-sandbox:fen\nfen-slack-user:local\n'
            fen.main(['build'])
            build, listing = compose.call_args_list
            services = ['gateway', 'codex', *(['vm'] if fen.MACOS else []), 'slack-user']
            self.assertEqual(build.args, ('build', *services))
            self.assertEqual(listing.args, ('config', '--images', *services))
            images.assert_called_once_with(sorted(compose.return_value.stdout.split()))
            self.assertIn('built_at', json.loads((Path(tmp) / 'config/version.json').read_text()))

    def test_slack_user_needs_only_sessions_and_is_never_granted_by_default(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'egress_prefix': '172.30.91', 'blocked_networks': [],
                                          'home': tmp}), \
                patch.object(os, 'chown'), patch.object(fen, 'install_firewall'), \
                patch.object(fen, 'custom_mcps', return_value={}), patch.object(fen, 'compose') as compose:
            self.assertNotIn('slack_user', fen.enabled_mcps())
            with self.assertRaisesRegex(ValueError, 'Unknown capability|not configured'):
                fen.select_capabilities([('add', 'mcp:slack_user')], [])
            fen.atomic(Path(tmp) / 'services/slack-user/credentials/example-team', 'xoxp-person\n')
            self.assertNotIn('slack_user', fen.enabled_mcps())
            fen.up()
            compose.assert_any_call('stop', 'slack-user')
            self.assertNotIn('slack-user', compose.call_args.args)
            compose.reset_mock()
            fen.atomic(Path(tmp) / 'services/slack-user/sessions/example-team',
                       {'subdomain': 'example', 'token': 'xoxc-test', 'cookie': 'xoxd-test'})
            self.assertIn('slack_user', fen.enabled_mcps())
            self.assertNotIn('mcp:slack_user', fen.select_capabilities([]))
            self.assertIn('mcp:slack_user', fen.select_capabilities([('add', 'mcp:slack_user')]))
            self.assertIn('mcp:slack_user', fen.select_capabilities([('add', 'mcp:slack_user')], ['mcp:playwright']))
            fen.up()
            self.assertIn('slack-user', compose.call_args.args)
            compose.assert_called_once()
            fen.render_registry()
            gateway = json.loads((Path(tmp) / 'config/gateway.json').read_text())
            self.assertEqual(gateway['clients']['172.30.90.7'], {'name': 'slack_user', 'role': 'service',
                             'domains': ['slack.com'], 'reads': fen.SLACK_USER_READS, 'drafts': False, 'uploads': False})
            self.assertEqual(gateway['mcps']['slack_user'], {'host': '172.30.90.7', 'port': 8443, 'scheme': 'https', 'path': '/mcp',
                                                             'internal': True, 'secret': 'slack-user-mcp-key'})
            self.assertIn('{ 172.30.90.3,172.30.90.4,172.30.90.6,172.30.90.7 }', fen.firewall_text())

    def test_slack_user_drafts_flag_controls_compose_and_gateway_without_enabling_sends(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'ROOT', Path(tmp)), patch.object(fen, 'SETTINGS', Path(tmp) / 'host.json'), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'egress_prefix': '172.30.91', 'home': tmp,
                                          'blocked_networks': []}), \
                patch.object(os, 'chown'), redirect_stdout(io.StringIO()):
            fen.atomic(fen.SETTINGS, fen.CFG)
            with self.assertRaisesRegex(ValueError, 'true or false'):
                fen.configure('slack_user_drafts', 'yes')
            for value in (None, 'true', 'false'):
                if value is None:
                    fen.write_env()
                    fen.render_registry()
                else:
                    fen.configure('slack_user_drafts', value)
                self.assertIn(f"FEN_SLACK_USER_DRAFTS={value or 'false'}\n", (Path(tmp) / '.env').read_text())
                clients = json.loads((Path(tmp) / 'config/gateway.json').read_text())['clients']
                user = clients['172.30.90.7']
                self.assertEqual(user['drafts'], value == 'true')
                self.assertIn('conversations.history', user['reads'])
                self.assertTrue(set(user['reads']).isdisjoint({'chat.postMessage', 'chat.scheduleMessage', 'drafts.create'}))
                self.assertNotIn('drafts', clients['172.30.90.6'])
                self.assertFalse(user['uploads'])
                self.assertIn('FEN_SLACK_USER_UPLOADS=false', (Path(tmp) / '.env').read_text())
            fen.configure('slack_user_uploads', 'true')
            self.assertIn('FEN_SLACK_USER_UPLOADS=true', (Path(tmp) / '.env').read_text())
            user = json.loads((Path(tmp) / 'config/gateway.json').read_text())['clients']['172.30.90.7']
            self.assertTrue(user['uploads'])
            self.assertFalse(user['drafts'])
            self.assertNotIn('files.completeUpload', user['reads'])

    def test_slack_user_sessions_are_private_and_ignore_legacy_tokens(self):
        session = {'subdomain': 'example-team', 'token': 'xoxc-test', 'cookie': 'xoxd-test%2B%3D'}
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / 'settings.json'
            settings.write_text(json.dumps({'state': tmp}))
            folder = Path(tmp) / 'services/slack-user'
            with patch.object(fen, 'SETTINGS', settings), patch.object(fen, 'CFG', {}), patch.object(fen, 'STATE', None), \
                    patch.object(os, 'geteuid', return_value=1000 if fen.MACOS else 0), patch.object(os, 'umask'), patch.object(os, 'chown'), \
                    patch.object(fen, 'up') as up, patch.object(fen, 'compose') as compose, redirect_stdout(io.StringIO()) as out:
                def save(name, data):
                    with patch('sys.stdin', io.StringIO(json.dumps(data, indent=2))):
                        fen.main(['secret', 'slack-user-session', name])

                with self.assertRaisesRegex(ValueError, 'Only slack-user-session'):
                    fen.main(['secret', 'slack-token', 'example-team'])
                with self.assertRaisesRegex(ValueError, 'Name the workspace'):
                    fen.main(['secret', 'slack-user-session'])
                with self.assertRaisesRegex(ValueError, 'Workspace names'):
                    save('../example-team', session)
                save('example-team', session)
                path = folder / 'sessions/example-team'
                self.assertEqual(json.loads(path.read_text()), session)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertIn('slack_user', fen.enabled_mcps())
                self.assertNotIn('mcp:slack_user', fen.select_capabilities([]))
                up.assert_called_once()
                compose.assert_called_once_with('restart', 'slack-user')
                for invalid in [dict(subdomain='slack.com/path'), dict(token='xoxp-test'), dict(token=None),
                                dict(cookie=''), dict(cookie='xoxd-placeholder'), dict(token='xoxc-placeholder'),
                                dict(cookie='xoxd-test; other=value'), dict(cookie='xoxd-test\nextra'), dict(extra='b')]:
                    with self.assertRaisesRegex(ValueError, 'expects JSON') as ctx:
                        save('example-team', session | invalid)
                    self.assertNotIn('xoxc-test', str(ctx.exception))
                self.assertEqual(json.loads(path.read_text()), session)
                up.assert_called_once()
                compose.assert_called_once()
                fen.atomic(folder / 'credentials/example-team', 'xoxp-original\n')
                fen.atomic(folder / 'credentials/other', 'xoxp-other\n')
                save('example-team', session | {'token': 'xoxc-new'})
                self.assertEqual(json.loads(path.read_text())['token'], 'xoxc-new')
                self.assertEqual((folder / 'credentials/example-team').read_text(), 'xoxp-original\n')
                self.assertEqual(fen.slack_workspaces(), ['example-team'])
                save('other', session | {'subdomain': 'other'})
                self.assertEqual(fen.slack_workspaces(), ['example-team', 'other'])
                self.assertIn('slack_user reads example-team, other', out.getvalue())
                subdomain = '3' + 'a' * 62
                save(subdomain, session | {'subdomain': subdomain})
                self.assertEqual(fen.slack_workspaces(), [subdomain, 'example-team', 'other'])
                with self.assertRaisesRegex(ValueError, 'Workspace names'):
                    save(subdomain + 'a', session)
                self.assertNotIn('xox', out.getvalue())

    def test_old_runs_reject_patch_before_sending_commands(self):
        with patch.object(fen, 'active_run', return_value={'run_id': RUN}), \
                patch.object(fen.socket, 'socket') as sock:
            with self.assertRaisesRegex(ValueError, 'predates live capabilities'):
                fen.patch_agent(RUN, [('add', 'docker')])
        sock.assert_not_called()

    @unittest.skipUnless(shutil.which('codex'), 'requires Codex CLI')
    def test_native_codex_accepts_generated_mcp_overrides(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(os, 'chown'), patch.object(fen, 'custom_mcps', return_value={
                    'custom-tools': {'type': 'stdio', 'command': 'python3', 'args': ['/workspace/server.py']}}):
            fen.register('codex', '/project', RUN, manager=True, selected=['mcp:playwright', 'mcp:custom-tools'])
            config = Path(tmp) / 'runs' / RUN / 'config'
            read = Path.read_text
            def read_config(path, *args, **kwargs):
                if str(path).startswith('/run/fen/'):
                    return read(config / path.name)
                if str(path) == '/usr/local/share/fen-manager.txt':
                    return read(ROOT / 'images/manager-instructions.txt')
                return read(path, *args, **kwargs)
            with patch.object(Path, 'read_text', read_config), patch.dict(os.environ, {'FEN_AGENT': 'codex'}), \
                    patch.object(sys, 'argv', ['fen-entrypoint', 'mcp', 'list', '--json']), \
                    patch.object(os, 'execvp') as execute:
                runpy.run_path(str(ROOT / 'images/entrypoint.py'))
            env = dict(os.environ, CODEX_HOME=str(Path(tmp) / 'codex-home'))
            Path(env['CODEX_HOME']).mkdir()
            result = subprocess.run(execute.call_args.args[1], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            servers = {server['name']: server for server in json.loads(result.stdout)}
            self.assertTrue(servers['fen']['enabled'])
            self.assertTrue(servers['fen_agents']['enabled'])
            self.assertTrue(servers['custom-tools']['enabled'])
            self.assertTrue(servers['playwright']['enabled'])
            self.assertFalse(servers['gmail']['enabled'])
            self.assertFalse(servers['airtable']['enabled'])


class VersionTests(unittest.TestCase):
    def test_report_flags_containers_on_an_older_image_and_agents_get_no_paths(self):
        info = {"source": {"kind": "filesystem", "path": "/home/op/fen"}, "commit": "a" * 40, "branch": "main",
                "commit_date": "2026-12-21T10:00:00Z", "subject": "Merge", "dirty": False,
                "upstream": {"name": "origin/main", "head": "b" * 40, "state": "behind"},
                "submodules": {"vendor/gsuite-mcp": {"commit": "c" * 40, "matches_recorded": True}},
                "installed_at": "2026-12-21T10:01:00Z", "built_at": "2026-12-21T10:05:00Z"}
        current = {"fen-gateway:local": {"id": "sha256:" + "1" * 64, "created": "2026-12-21T10:04:00Z"},
                   "fen-browser:local": {"id": "sha256:" + "2" * 64, "created": "2026-12-21T10:04:30Z"}}
        containers = [{"name": "fen-gateway-1", "image": "fen-gateway:local", "image_id": "sha256:" + "9" * 64,
                       "started": "2026-12-18T09:00:00Z"},
                      {"name": "fen-browser-x", "image": "fen-browser:local", "image_id": "sha256:" + "2" * 64,
                       "started": "2026-12-21T11:00:00Z"}]
        text = "\n".join(fen.version_report(info, current, containers))
        self.assertIn("aaaaaaaaaaaa on main", text)
        self.assertIn("origin/main at bbbbbbbbbbbb: behind", text)
        self.assertIn("Warning: fen-gateway-1", text)
        self.assertNotIn("Warning: fen-browser-x", text)
        self.assertIn("not recorded", "\n".join(fen.version_report({}, {}, [])))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "version.json"
            path.write_text(json.dumps(info))
            with patch.object(fen, "VERSION", path):
                self.assertNotIn("source", fen.agent_version())
                self.assertEqual(fen.agent_version()["commit"], "a" * 40)
                root = Path(tmp) / "root"
                (root / "gateway").mkdir(parents=True)
                (root / "gateway/gateway.py").write_text("code")
                with patch.object(fen, "ROOT", root), patch.object(fen, "STATE", Path(tmp) / "state"), \
                        patch.object(fen, "chown"):
                    fen.publish_version()
                published = json.loads((Path(tmp) / "state/config/version.json").read_text())
                self.assertEqual(published["commit"], "a" * 40)
                self.assertNotIn("source", published)
                self.assertEqual(published["gateway_code"], {"gateway.py": hashlib.sha256(b"code").hexdigest()})


class ListingTests(unittest.TestCase):
    def test_listing_distinguishes_startup_stale_and_actual_docker_states(self):
        record = {'run_id': RUN, 'agent_container': 'fen-' + RUN, 'tool': 'codex'}
        for container_state, alive, expected in [(None, False, 'stale'), (None, True, 'starting'),
                                                  ('running', False, 'running'), ('exited', True, 'exited')]:
            containers = '' if container_state is None else json.dumps({'Names': 'fen-' + RUN, 'State': container_state})
            with self.subTest(state=expected), patch.object(fen, 'load', return_value={RUN: record}), \
                    patch.object(fen, 'launcher_alive', return_value=alive), \
                    patch.object(fen, 'command', return_value=argparse.Namespace(stdout=containers)):
                listed = fen.agent_list()[0]
                self.assertEqual(listed['state'], expected)
                self.assertEqual(listed['launcher_alive'], alive)

    def test_docker_failure_is_an_error_not_starting(self):
        error = subprocess.CalledProcessError(1, ['docker'], stderr='Cannot connect to Docker daemon')
        with patch.object(fen, 'load', return_value={RUN: {}}), patch.object(fen, 'command', side_effect=error):
            with self.assertRaisesRegex(RuntimeError, 'Cannot connect to Docker daemon'):
                fen.agent_list()

    def test_missing_container_during_cleanup_is_not_reported_as_starting(self):
        record = {'run_id': RUN, 'agent_container': 'fen-' + RUN, 'phase': 'stopping'}
        with patch.object(fen, 'load', return_value={RUN: record}), \
                patch.object(fen, 'launcher_alive', return_value=True), \
                patch.object(fen, 'command', return_value=argparse.Namespace(stdout='')):
            self.assertEqual(fen.agent_list()[0]['state'], 'stopping')


class BridgeTests(unittest.TestCase):
    def test_live_add_drop_and_streamable_http_with_real_local_upstream(self):
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, dict(self.headers), request))
                if 'id' not in request:
                    self.send_response(202)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if request['method'] == 'initialize':
                    result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}},
                              'serverInfo': {'name': 'test', 'version': '1'}}
                elif request['method'] == 'tools/list':
                    result = {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}], 'nextCursor': 'page-2'}
                else:
                    result = {'content': [{'type': 'text', 'text': request['params']['arguments']['text']}],
                              'structuredContent': {'unchanged': True}}
                value = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}
                streaming = request['method'] == 'tools/call'
                body = (b': keepalive\n\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n' +
                        b'data: ' + json.dumps(value).encode() + b'\n\n') if streaming else json.dumps(value).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream' if streaming else 'application/json')
                self.send_header('Mcp-Session-Id', 'test-session')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        with tempfile.TemporaryDirectory() as tmp, http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
            thread.start()
            try:
                config = Path(tmp) / 'client.json'
                config.write_text(json.dumps({'mcps': [], 'token': 'test-key'}))
                bridge = bridge_module.Bridge(config, *server.server_address)
                initial_tools = bridge.handle({'method': 'tools/list'})
                def call(tool, **arguments):
                    return bridge.handle({'method': 'tools/call', 'params': {'name': tool, 'arguments': arguments}})
                self.assertEqual(json.loads(call('list_tools')['content'][0]['text']), {'servers': []})
                with self.assertRaisesRegex(ValueError, 'not granted'):
                    call('call_tool', server='gmail', name='echo', arguments={})
                self.assertEqual(requests, [])
                config.write_text(json.dumps({'mcps': ['gmail'], 'token': 'test-key'}))
                result = json.loads(call('list_tools', server='gmail')['content'][0]['text'])
                self.assertEqual(result['tools'][0]['name'], 'echo')
                self.assertEqual(result['nextCursor'], 'page-2')
                result = call('call_tool', server='gmail', name='echo', arguments={'text': 'live result'})
                self.assertEqual(result['content'][0]['text'], 'live result')
                self.assertEqual(result['structuredContent'], {'unchanged': True})
                self.assertEqual(requests[-1][1]['Mcp-Session-Id'], 'test-session')
                self.assertEqual(requests[-1][1]['X-Agent-Key'], 'test-key')
                self.assertEqual(sum(item[2]['method'] == 'initialize' for item in requests), 1)
                config.write_text(json.dumps({'mcps': [], 'token': 'test-key'}))
                with self.assertRaisesRegex(ValueError, 'not granted'):
                    call('call_tool', server='gmail', name='echo', arguments={})
                self.assertEqual(bridge.handle({'method': 'tools/list'}), initial_tools)
            finally:
                server.shutdown()
                thread.join()


def ssh_g(**options):
    """Fake `ssh -G` output, with the defaults OpenSSH prints for a host absent from the config."""
    values = {'hostname': None, 'port': '22', 'user': 'operator',
              'identityfile': ['~/.ssh/id_rsa', '~/.ssh/id_ed25519'],
              'userknownhostsfile': '~/.ssh/known_hosts ~/.ssh/known_hosts2', **options}
    lines = [f'{key} {item}' for key, value in values.items() for item in (value if isinstance(value, list) else [value])]
    return lambda argv0, flag, alias, **kwargs: subprocess.CompletedProcess(
        [argv0, flag, alias], 0, stdout='\n'.join(line.replace('None', alias) for line in lines) + '\n')


class SSHCapabilityTests(unittest.TestCase):
    def setUp(self):
        # Short path: macOS per-user temp paths exceed the Unix socket path limit.
        self.temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.state, self.home = Path(self.temp.name) / 'state', Path(self.temp.name) / 'home'
        (self.home / '.ssh').mkdir(parents=True)
        self.state.mkdir()
        for patcher in (patch.object(fen, 'STATE', self.state), patch.object(os, 'chown'),
                        patch.object(fen, 'CFG', {'prefix': '172.30.90', 'egress_prefix': '172.30.91', 'home': str(self.home),
                                                 'blocked_networks': ['93.184.0.0/16']})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def keygen(self, path, passphrase=''):
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', passphrase, '-f', str(path)], check=True)
        return ' '.join(Path(str(path) + '.pub').read_text().split()[:2])

    def test_grants_name_ssh_config_hosts(self):
        with patch.object(fen, 'enabled_mcps', return_value=['playwright']):
            self.assertEqual(fen.select_capabilities([('add', 'ssh:Demo-Box')], []), ['ssh:demo-box'])
            self.assertEqual(fen.select_capabilities([('add', 'ssh:build_box.example.com.')], []), ['ssh:build_box.example.com'])
            self.assertEqual(fen.select_capabilities([('drop', 'ssh:demo-BOX')], ['ssh:demo-box']), [])
            for name in ('ssh:', 'ssh:-bad', 'ssh:host:2222', 'ssh:*.example.com', 'ssh:a b', 'ssh:user@host'):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Unknown capability'):
                    fen.select_capabilities([('add', name)], [])
            with self.assertRaisesRegex(ValueError, 'Manager has not been granted'):
                fen.select_capabilities([('add', 'ssh:other')], [], ['ssh:demo-box'])

    def test_aliases_resolve_like_the_operators_ssh_with_their_port_user_key_and_known_host(self):
        box = self.keygen(self.home / 'box-key')
        self.keygen(self.home / '.ssh/id_ed25519', 'secret')  # a default key the operator unlocks interactively: skipped
        host_key = self.keygen(Path(self.temp.name) / 'host-key')
        known = self.home / '.ssh/known_hosts'
        known.write_text(f'[8.8.4.4]:2222 {host_key}\nother.example {host_key}\n')
        subprocess.run(['ssh-keygen', '-q', '-H', '-f', str(known)], check=True, capture_output=True)  # hashed, as many hosts keep it
        scans, run = [], subprocess.run
        def no_scan(argv, **kwargs):
            scans.append(argv)
            return run(argv, **kwargs)
        with patch.object(fen, 'operator_command', side_effect=ssh_g(
                    hostname='8.8.4.4', port='2222', user='root', identitiesonly='yes',
                    identityfile=['~/box-key', '~/.ssh/id_ed25519', '~/.ssh/id_rsa'])) as ssh, \
                patch.object(fen.subprocess, 'run', side_effect=no_scan):
            grants = fen.ssh_grants(['mcp:playwright', 'ssh:demo-box'], {})
        ssh.assert_called_once_with('ssh', '-G', 'demo-box', capture_output=True, text=True)
        self.assertFalse([argv for argv in scans if argv[0] == 'ssh-keyscan'])
        self.assertEqual(grants, {'demo-box': {'host': '8.8.4.4', 'port': 2222, 'user': 'root',
                                                'keys': [str(self.home / 'box-key')], 'public_keys': [box]}})
        self.assertEqual(fen.known_host_lines(['[8.8.4.4]:2222']), [f'[8.8.4.4]:2222 {host_key}'])
        # Reused afterwards; adding the grant again re-reads the operator's config.
        self.assertIs(fen.ssh_grants(['ssh:demo-box'], grants)['demo-box'], grants['demo-box'])

        record = fen.register('codex', '/project', RUN, selected=['ssh:demo-box'])
        fen.atomic(self.state / 'runs' / RUN / 'run.json', record)
        record['ssh'] = grants
        fen.write_client_config(record)
        config = self.state / 'runs' / RUN / 'config'
        fen_key = ' '.join((self.state / 'ssh/id_ed25519.pub').read_text().split()[:2])
        self.assertEqual((config / 'ssh_config').read_text(),
                         'Host demo-box\n    HostName 8.8.4.4\n    Port 2222\n    User root\n'
                         f'    IdentityFile /run/fen/{fen.ssh_key_file(box)}\n'
                         f'    IdentityFile /run/fen/{fen.ssh_key_file(fen_key)}\n    IdentitiesOnly yes\n')
        self.assertEqual((config / fen.ssh_key_file(box)).read_text(), box + '\n')
        self.assertEqual((config / 'known_hosts').read_text(), f'[8.8.4.4]:2222 {host_key}\n')
        self.assertNotIn('PRIVATE', ''.join(p.read_text() for p in config.iterdir() if p.is_file()))

        registry = fen.load(self.state / 'registry.json')
        registry[RUN]['ssh'] = grants
        fen.atomic(self.state / 'registry.json', registry)
        fen.render_registry()
        client = json.loads((self.state / 'config/gateway.json').read_text())['clients']['172.30.90.20']
        self.assertEqual(client['ssh'], ['8.8.4.4:2222'])
        rules = fen.firewall_text()
        self.assertIn('set ssh_ports { type inet_service; flags interval; auto-merge; elements = { 22, 2222 } }', rules)
        self.assertIn('ip saddr 172.30.91.2 tcp dport @ssh_ports accept', rules)
        self.assertIn('ip daddr 172.30.90.2 tcp dport { 8080,8081,8082 } accept', rules)

    def test_ssh_capability_opens_any_host_with_trust_on_first_use(self):
        with patch.object(fen, 'enabled_mcps', return_value=['playwright']):
            self.assertEqual(fen.select_capabilities([('add', 'ssh')], []), ['ssh'])
            with self.assertRaisesRegex(ValueError, 'Manager has not been granted'):
                fen.select_capabilities([('add', 'ssh')], [], ['ssh:demo-box'])
        record = fen.register('codex', '/project', RUN, selected=['ssh'])
        fen.write_client_config(record)
        ssh_config = (self.state / 'runs' / RUN / 'config/ssh_config').read_text()
        self.assertEqual(ssh_config, 'Host *\n    UserKnownHostsFile ~/.ssh/known_hosts /run/fen/known_hosts\n'
                                     '    StrictHostKeyChecking accept-new\n')
        client = json.loads((self.state / 'config/gateway.json').read_text())['clients']['172.30.90.20']
        self.assertEqual((client['ssh_any'], client['ssh']), (True, []))
        self.assertIn('set ssh_ports { type inet_service; flags interval; auto-merge; elements = { 1-65535 } }',
                      fen.firewall_text())

    def test_unknown_host_keys_are_scanned_on_the_configured_port(self):
        scans, run = [], subprocess.run
        def keyscan(argv, **kwargs):
            if argv[0] != 'ssh-keyscan':
                return run(argv, **kwargs)
            scans.append(argv[1:])
            return subprocess.CompletedProcess(argv, 0, stdout='[8.8.8.8]:2222 ssh-ed25519 AAAAkey\n', stderr='')
        with patch.object(fen, 'operator_command', side_effect=ssh_g(hostname='8.8.8.8', port='2222')), \
                patch.object(fen.subprocess, 'run', side_effect=keyscan):
            grant = fen.resolve_ssh('plain')
        self.assertEqual(scans, [['-T', '10', '-p', '2222', '8.8.8.8']])
        self.assertEqual((grant['user'], grant['keys']), ('operator', []))  # Fen's own key only
        self.assertEqual(fen.known_host_lines(['[8.8.8.8]:2222']), ['[8.8.8.8]:2222 ssh-ed25519 AAAAkey'])

    def test_encrypted_configured_keys_jumps_and_private_hosts_are_refused(self):
        self.keygen(self.home / 'locked', 'secret')
        for options, message in (({'hostname': '8.8.8.8', 'identityfile': ['~/locked']}, 'passphrase-protected'),
                                 ({'hostname': '8.8.8.8', 'proxyjump': 'bastion'}, 'ProxyJump'),
                                 ({'hostname': '10.0.0.5'}, 'non-public'),
                                 ({'hostname': '93.184.215.14'}, 'non-public')):  # in CFG blocked_networks
            with self.subTest(message=message), patch.object(fen, 'operator_command', side_effect=ssh_g(**options)), \
                    self.assertRaisesRegex(ValueError, message):
                fen.resolve_ssh('box')
        self.assertFalse((self.state / 'ssh/known_hosts').exists())

    def test_ssh_networks_let_ssh_reach_chosen_private_ranges(self):
        for value, message in (('10.0.0.0/8, nonsense', 'not an IPv4 network'), ('172.30.0.0/16', 'overlaps 172.30.90.0/24'),
                               ('169.254.169.254/32', 'overlaps'), ('127.0.0.0/8', 'overlaps'), ('93.184.1.0/24', 'overlaps')):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                fen.check_ssh_networks(value)
        fen.CFG['ssh_networks'] = fen.check_ssh_networks(' 100.64.0.0/10 ,192.168.7.0/24')
        self.assertEqual(fen.CFG['ssh_networks'], '100.64.0.0/10,192.168.7.0/24')
        tailnet = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('100.115.194.124', 22))]
        with patch.object(fen.socket, 'getaddrinfo', return_value=tailnet):
            fen.public_ssh_host('box.ts.net', 22)
        rules = fen.firewall_text()
        allow = 'ip saddr 172.30.91.2 ip daddr { 100.64.0.0/10, 192.168.7.0/24 } tcp dport @ssh_ports accept'
        self.assertIn(allow, rules)
        self.assertLess(rules.index(allow), rules.index('ip daddr @private4 counter drop'))
        fen.render_registry()
        self.assertEqual(json.loads((self.state / 'config/gateway.json').read_text())['ssh_networks'],
                         ['100.64.0.0/10', '192.168.7.0/24'])
        fen.CFG['ssh_networks'] = ''
        self.assertNotIn('ip daddr { ', fen.firewall_text().split('@private4 counter drop')[0].split('chain forward')[1])

    def test_run_ssh_agent_holds_exactly_the_granted_keys_and_closes(self):
        (self.state / 'runs' / RUN / 'config').mkdir(parents=True)
        other = self.keygen(self.home / 'box-key')
        self.enterContext(patch.object(fen, 'MACOS', False))  # the host agent; the macOS VM helper needs Docker
        agent = fen.SSHAgent({'run_id': RUN})
        socket_path = self.state / 'runs' / RUN / 'config/ssh-agent.sock'
        env = {**os.environ, 'SSH_AUTH_SOCK': str(socket_path)}
        listed = lambda: sorted(' '.join(line.split()[:2]) for line in subprocess.run(
            ['ssh-add', '-L'], env=env, capture_output=True, text=True).stdout.splitlines())
        try:
            fen_key = str(fen.ssh_key())
            agent.load((fen_key, str(self.home / 'box-key')))
            self.assertEqual(listed(), sorted([other, ' '.join(Path(fen_key + '.pub').read_text().split()[:2])]))
            agent.load((fen_key,))
            self.assertNotIn(other, listed())
            self.assertEqual(len(listed()), 1)
        finally:
            agent.close()
        self.assertFalse(socket_path.exists())
        self.assertNotEqual(subprocess.run(['ssh-add', '-L'], env=env, capture_output=True).returncode, 0)

    def test_proxy_command_tunnels_or_reports_the_refusal(self):
        def serve(reply):
            listener = socket.create_server(('127.0.0.1', 0))
            def handle():
                with listener, listener.accept()[0] as connection:
                    request = b''
                    while b'\r\n\r\n' not in request:
                        request += connection.recv(4096)
                    received.append(request)
                    connection.sendall(reply)
                    if reply.startswith(b'HTTP/1.1 200'):
                        while data := connection.recv(4096):
                            connection.sendall(data)
            threading.Thread(target=handle, daemon=True).start()
            return listener.getsockname()[1]
        script = ('import importlib.util,sys;s=importlib.util.spec_from_file_location("p",sys.argv[1]);'
                  'm=importlib.util.module_from_spec(s);s.loader.exec_module(m);'
                  'm.GATEWAY=("127.0.0.1",int(sys.argv[2]));m.main(sys.argv[3:])')
        received = []
        port = serve(b'HTTP/1.1 200 Connection established\r\n\r\nSSH-2.0-server\r\n')
        result = subprocess.run([sys.executable, '-c', script, str(ROOT / 'images/ssh_proxy.py'), str(port), 'h.example', '22'],
                                input=b'SSH-2.0-client\r\n', capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'SSH-2.0-server\r\nSSH-2.0-client\r\n')
        self.assertTrue(received[0].startswith(b'CONNECT h.example:22 HTTP/1.1\r\n'))
        body = b'{"error": "SSH to this host and port is not granted to this agent"}'
        port = serve(b'HTTP/1.1 403 Forbidden\r\ncontent-length: %d\r\n\r\n%s' % (len(body), body))
        result = subprocess.run([sys.executable, '-c', script, str(ROOT / 'images/ssh_proxy.py'), str(port), 'h.example', '22'],
                                input=b'', capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'not granted to this agent', result.stderr)


if __name__ == '__main__':
    unittest.main()
