import argparse
from contextlib import contextmanager, redirect_stdout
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
                    redirect_stdout(io.StringIO()):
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
                patch.object(fen, 'Browser'):
            base = Path(tmp)
            record = fen.register('codex', '/project', RUN)
            config = base / 'runs' / RUN / 'config'
            upstream = base / 'docker.sock'
            with echo_socket(upstream), patch.object(fen, 'DOCKER_SOCKET', upstream):
                with fen.capability_server(record):
                    self.assertFalse((config / 'docker.sock').exists())
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        result = fen.patch_agent('fen-' + RUN, [('add', 'docker'), ('add', 'github'), ('drop', 'mcp:gmail')])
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
                        result = fen.patch_agent(RUN, [('drop', 'docker'), ('drop', 'github'), ('add', 'mcp:gmail')])
                        self.assertEqual(connection.recv(1), b'')  # existing Docker streams are revoked too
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
                fen.patch_agent(RUN, [('drop', 'mcp:openaiDeveloperDocs')])
                browser.assert_called_once()  # unrelated patches keep the running browser
                fen.patch_agent(RUN, [('drop', 'mcp:playwright')])
                browser.return_value.close.assert_called_once()
                fen.patch_agent(RUN, [('add', 'mcp:playwright')])
                self.assertEqual(browser.call_count, 2)
            self.assertEqual(browser.return_value.close.call_count, 2)  # the run's exit removes it too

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
            self.assertEqual(clients[first['agent_ip']]['browser_ip'], '172.30.90.5')
            self.assertEqual(clients[second['agent_ip']]['browser_ip'], '172.30.90.5')
            self.assertEqual(clients[alone['agent_ip']]['browser_ip'], alone['browser_ip'])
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

    def test_slack_service_is_enabled_by_its_token_and_reads_only_configured_channels(self):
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
            with self.assertRaisesRegex(ValueError, 'channel IDs'):
                fen.configure('slack_channels', '#general')
            with patch.object(fen, 'ROOT', Path(tmp)), redirect_stdout(io.StringIO()):
                fen.configure('slack_channels', 'C0123, G0456,C0123')
            self.assertEqual(json.loads((Path(tmp) / 'host.json').read_text())['slack_channels'], 'C0123,G0456')
            fen.up()
            self.assertIn('slack', compose.call_args.args)
            self.assertEqual((Path(tmp) / 'services/slack/credentials/channels').read_text(), 'C0123,G0456\n')
            fen.render_registry()
            gateway = json.loads((Path(tmp) / 'config/gateway.json').read_text())
            self.assertEqual(gateway['clients']['172.30.90.6'], {'name': 'slack', 'role': 'service', 'domains': ['slack.com']})
            self.assertEqual(gateway['mcps']['slack']['host'], '172.30.90.6')
            self.assertEqual(gateway['mcps']['slack']['secret'], 'slack-mcp-key')
            with patch.dict(fen.CFG, egress_prefix='172.30.91'):
                self.assertIn('172.30.90.6', fen.firewall_text())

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


if __name__ == '__main__':
    unittest.main()
