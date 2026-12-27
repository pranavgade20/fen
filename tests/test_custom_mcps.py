"""Custom MCP registration, real stdio transport, and restricted manager RPC."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
RUN = '20261022-120000-01234567'


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fen = module('fen_custom', 'scripts/fen.py')
mcp = module('mcp_custom', 'images/mcp.py')
stdio = module('stdio_custom', 'images/mcp_stdio.py')
client = module('client_custom', 'images/fen-client.py')

ECHO = '''import json, os, sys
for line in sys.stdin:
    r = json.loads(line)
    if 'id' not in r: continue
    if r['method'] == 'initialize':
        result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'echo', 'version': '1'}}
    elif r['method'] == 'tools/list':
        result = {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]}
    else:
        result = {'content': [{'type': 'text', 'text': r['params']['arguments']['text']}],
                  'structuredContent': {'env': os.environ.get('ECHO_VALUE'), 'pid': os.getpid()}}
    print(json.dumps({'jsonrpc': '2.0', 'id': r['id'], 'result': result}), flush=True)
'''


class CatalogTests(unittest.TestCase):
    def test_claude_and_codex_add_syntax_preserve_http_and_stdio_definitions(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            run = lambda args: fen.MCP_CONFIG['main'](args, home=tmp)
            run(['add', '--transport', 'http', 'claude-style', 'https://example.com/mcp',
                 '-H', 'Authorization: Bearer fixture-token'])
            run(['add', 'codex-style', '--url', 'https://example.com/mcp',
                 '--header', 'Authorization: Bearer fixture-token'])
            run(['add', '-t', 'stdio', '-e', 'KEY=literal value', 'local-tools', '--',
                 'python3', '/workspace/server.py', '--url', 'literal', '--transport', 'literal'])
            catalog = json.loads((Path(tmp) / '.fen/mcp.json').read_text())['mcpServers']
            self.assertEqual(catalog['claude-style'], catalog['codex-style'])
            self.assertEqual(catalog['local-tools']['env'], {'KEY': 'literal value'})
            self.assertEqual(catalog['local-tools']['args'],
                             ['/workspace/server.py', '--url', 'literal', '--transport', 'literal'])

    def test_list_get_add_json_and_remove_round_trip_without_affecting_other_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(args):
                with redirect_stdout(io.StringIO()) as output:
                    fen.MCP_CONFIG['main'](args, home=tmp)
                return output.getvalue()
            self.assertIn('No saved MCPs', run(['list']))
            self.assertFalse((Path(tmp) / '.fen').exists())
            run(['add-json', 'issues', '{"type":"http","url":"https://example.com/mcp",'
                 '"headers":{"Authorization":"Bearer fixture-token"}}'])
            run(['add-json', 'local-tools', '{"command":"python3","args":["server.py"],"env":{"KEY":"fixture-env"}}'])
            listing = json.loads(run(['list', '--json']))['mcpServers']
            details = json.loads(run(['get', 'issues', '--json']))
            self.assertEqual(details, listing['issues'])
            run(['add-json', 'issues-copy', json.dumps(details)])
            self.assertNotIn('fixture-token', run(['list']))
            self.assertNotIn('fixture-env', run(['get', 'local-tools']))
            run(['remove', 'issues'])
            catalog = json.loads(run(['list', '--json']))['mcpServers']
            self.assertEqual(set(catalog), {'local-tools', 'issues-copy'})
            self.assertEqual(catalog['issues-copy'], details)
            path = Path(tmp) / '.fen/mcp.json'
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            before = path.read_bytes()
            for args in (['remove', 'missing'], ['get', 'missing'],
                         ['add-json', 'bad', '{"command":"python3","url":"https://example.com"}'],
                         ['add-json', 'bad', 'invalid-json']):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    run(args)
                self.assertEqual(path.read_bytes(), before)

    def test_conflicting_transport_options_do_not_change_catalog(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            run = lambda args: fen.MCP_CONFIG['main'](['add', *args], home=tmp)
            run(['valid', '--url', 'https://example.com/mcp'])
            path = Path(tmp) / '.fen/mcp.json'
            before = path.read_bytes()
            for args in (['bad', '--url', 'https://example.com', '--', 'python3'],
                         ['bad', 'https://example.com', '--url', 'https://other.example'],
                         ['--transport', 'stdio', 'bad', '--url', 'https://example.com'],
                         ['--transport', 'http', 'bad', '--', 'python3'],
                         ['--transport', 'http', 'bad']):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    run(args)
                self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(os.geteuid() != 0 and shutil.which('sudo'), 'requires non-root operator with sudo')
    def test_privileged_launcher_reads_catalog_with_operator_permissions(self):
        if subprocess.run(['sudo', '-n', 'true'], capture_output=True).returncode:
            self.skipTest('passwordless sudo unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / '.fen'
            directory.mkdir()
            (directory / 'mcp.json').write_text('{"mcpServers":{"normal":{"command":"true"}}}')
            script = '''import importlib.util,json,pathlib,sys
spec = importlib.util.spec_from_file_location('fen', sys.argv[1])
fen = importlib.util.module_from_spec(spec); spec.loader.exec_module(fen)
fen.CFG = {'home': sys.argv[2], 'user': sys.argv[3]}
assert 'normal' in fen.custom_mcps()
secret = pathlib.Path(sys.argv[2]) / 'root-secret.json'
secret.write_text('{"mcpServers":{"private":{"command":"true","env":{"TOKEN":"private-test-value"}}}}')
secret.chmod(0o600)
catalog = pathlib.Path(sys.argv[2]) / '.fen/mcp.json'
catalog.unlink(); catalog.symlink_to(secret)
try:
    fen.custom_mcps()
except ValueError as error:
    assert 'Cannot read MCP catalog' in str(error)
else:
    raise AssertionError('operator obtained a root-only catalog')
'''
            result = subprocess.run(['sudo', '-n', sys.executable, '-c', script, str(ROOT / 'scripts/fen.py'),
                                     tmp, pwd.getpwuid(os.getuid()).pw_name], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_add_is_unprivileged_standard_json_and_does_not_execute_commands(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)), \
                patch.object(fen.os, 'execvp') as execute, patch.object(fen, 'command') as command, \
                redirect_stdout(io.StringIO()):
            fen.main(['mcp', 'add', 'issues', 'https://example.com/mcp', '--header', 'Authorization: Bearer secret'])
            fen.main(['mcp', 'add', '--env', 'KEY=literal $(echo secret)', 'local-tools', '--',
                      'npx', '-y', 'example-mcp', '--some-flag'])
            path = Path(tmp) / '.fen/mcp.json'
            servers = json.loads(path.read_text())['mcpServers']
            self.assertEqual(servers['issues'], {'type': 'http', 'url': 'https://example.com/mcp',
                                                'headers': {'Authorization': 'Bearer secret'}})
            self.assertEqual(servers['local-tools']['args'], ['-y', 'example-mcp', '--some-flag'])
            self.assertEqual(servers['local-tools']['env']['KEY'], 'literal $(echo secret)')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            fen.main(['mcp', 'add', 'issues', 'https://other.example/mcp'])
            self.assertEqual(set(json.loads(path.read_text())['mcpServers']), {'issues', 'local-tools'})
            execute.assert_not_called()
            command.assert_not_called()

    def test_invalid_entries_leave_catalog_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            add = lambda args: fen.MCP_CONFIG['main'](['add', *args], home=tmp)
            add(['valid', 'https://example.com/mcp'])
            path = Path(tmp) / '.fen/mcp.json'
            before = path.read_bytes()
            for args in (['fen_agents', 'https://example.com'], ['../escape', 'https://example.com'],
                         ['gmail', 'https://example.com'], ['bad', 'https://user:pass@example.com/mcp'],
                         ['bad', 'https://example.com:22/mcp'], ['bad', '--'],
                         ['bad', 'https://example.com', '--header', 'Host: evil'],
                         ['bad', 'https://example.com', '--header', 'X-Key: a\r\nb'],
                         ['bad', 'https://example.com', '--env', 'KEY=value']):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    add(args)
                self.assertEqual(path.read_bytes(), before)

    def test_custom_grants_are_opt_in_and_support_live_patch_and_rollback(self):
        # macOS per-user temp paths exceed its 104-byte Unix socket path limit.
        temp_root = '/tmp' if sys.platform == 'darwin' else None
        with tempfile.TemporaryDirectory(dir=temp_root) as tmp, patch.object(fen, 'STATE', Path(tmp) / 'state'), \
                patch.object(fen, 'CFG', {'home': tmp, 'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(fen.os, 'chown'), redirect_stdout(io.StringIO()):
            fen.STATE.mkdir()
            add = lambda args: fen.MCP_CONFIG['main'](['add', *args], home=tmp)
            add(['issues', 'https://example.com/mcp?version=1', '--header', 'X-Custom: top-secret'])
            add(['local-tools', '--', 'python3', '/workspace/server.py'])
            self.assertNotIn('mcp:issues', fen.select_capabilities([]))
            self.assertIn('mcp:issues', fen.select_capabilities([('add', 'mcp:issues')]))
            record = fen.register('codex', '/workspace', RUN, selected=[])
            directory = fen.STATE / 'runs' / RUN
            with fen.capability_server(record):
                result = fen.patch_agent(RUN, [('add', 'mcp:issues'), ('add', 'mcp:local-tools')])
                self.assertEqual(result['capabilities'], ['mcp:issues', 'mcp:local-tools'])
                claude = json.loads((directory / 'config/mcp.json').read_text())['mcpServers']
                codex = tomllib.loads((directory / 'config/mcp.toml').read_text())['mcp_servers']
                self.assertEqual(claude['local-tools']['args'][-1], 'local-tools')
                # HTTP MCPs reach the gateway through the bridge that saves large results.
                bridged = ['/usr/local/lib/fen/mcp_http.py', 'issues']
                self.assertEqual((claude['issues']['args'], codex['issues']['args']), (bridged, bridged))
                self.assertNotIn('url', claude['issues'])
                self.assertTrue(codex['local-tools']['enabled'])
                self.assertNotIn('fen_agents', claude)
                self.assertNotIn('top-secret', json.dumps(result))
                self.assertNotIn('top-secret', (fen.STATE / 'registry.json').read_text())
                self.assertNotIn('top-secret', (directory / 'config/client.json').read_text())
                route = json.loads((fen.STATE / 'config/gateway.json').read_text())['clients'][record['agent_ip']]['custom_mcps']['issues']
                self.assertEqual(route['path'], '/mcp?version=1')
                self.assertEqual(route['headers']['X-Custom'], 'top-secret')
                before = (directory / 'custom-mcps.json').read_bytes()
                with patch.object(fen, 'render_registry', side_effect=OSError('failed write')):
                    with self.assertRaisesRegex(ValueError, 'failed write'):
                        fen.patch_agent(RUN, [('drop', 'mcp:issues')])
                self.assertEqual((directory / 'custom-mcps.json').read_bytes(), before)
                # Catalog removal affects future selection, not already-granted
                # snapshots or unrelated live patches on existing runs.
                fen.MCP_CONFIG['main'](['remove', 'issues'], home=tmp)
                with self.assertRaises(ValueError):
                    fen.select_capabilities([('add', 'mcp:issues')])
                fen.patch_agent(RUN, [('drop', 'mcp:playwright')])
                self.assertEqual((directory / 'custom-mcps.json').read_bytes(), before)
                fen.patch_agent(RUN, [('drop', 'mcp:issues'), ('drop', 'mcp:local-tools')])
                self.assertEqual(json.loads((directory / 'custom-mcps.json').read_text()), {})
                self.assertFalse(tomllib.loads((directory / 'config/mcp.toml').read_text())['mcp_servers']['local-tools']['enabled'])


class StdioTests(unittest.TestCase):
    def config(self, path, granted=True):
        value = {'token': 'test-key', 'mcps': ['local-tools'] if granted else [], 'servers': {
            'local-tools': {'type': 'stdio', 'command': sys.executable, 'args': ['-u', '-c', ECHO],
                            'env': {'ECHO_VALUE': 'from-config'}}} if granted else {}}
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(value))
        temporary.replace(path)

    def test_real_stdio_discovery_calls_drop_and_readd_without_restarting_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'client.json'
            self.config(path)
            bridge = mcp.Bridge(path)
            def call(tool, **args):
                return bridge.handle({'method': 'tools/call', 'params': {'name': tool, 'arguments': args}})
            try:
                tools = call('list_tools', server='local-tools')
                self.assertEqual(json.loads(tools['content'][0]['text'])['tools'][0]['name'], 'echo')
                output = call('call_tool', server='local-tools', name='echo', arguments={'text': 'literal\ntext'})
                self.assertEqual(output['content'][0]['text'], 'literal\ntext')
                self.assertEqual(output['structuredContent']['env'], 'from-config')
                first = bridge.processes['local-tools']
                self.config(path, False)
                first.process.wait(timeout=3)
                with self.assertRaisesRegex(ValueError, 'not granted'):
                    call('list_tools', server='local-tools')
                self.config(path)
                call('list_tools', server='local-tools')
                self.assertNotEqual(bridge.processes['local-tools'].process.pid, first.process.pid)
            finally:
                bridge.close()

    def test_native_stdio_forwards_protocol_and_exits_when_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'client.json'
            self.config(path)
            invocation = [sys.executable, '-c', 'import runpy,sys; sys.exit(runpy.run_path(sys.argv[1])["native"]("local-tools", sys.argv[2]))',
                          str(ROOT / 'images/mcp_stdio.py'), str(path)]
            process = subprocess.Popen(invocation, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
                process.stdin.flush()
                import select
                self.assertTrue(select.select([process.stdout], [], [], 3)[0], 'no MCP response')
                self.assertEqual(json.loads(process.stdout.readline())['id'], 1)
                self.config(path, False)
                process.wait(timeout=3)
                self.assertNotEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=3)

    def test_nonresponsive_stdio_has_a_bounded_call_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'client.json'
            path.write_text(json.dumps({'mcps': ['sleepy'], 'servers': {'sleepy': {
                'command': sys.executable, 'args': ['-c',
                    'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']}}}))
            session = stdio.Session(path, 'sleepy', timeout=0.2)
            try:
                with self.assertRaisesRegex(ValueError, 'timed out'):
                    session.exchange('initialize', {})
            finally:
                session.close()
            self.assertIsNotNone(session.process.poll())


class ManagerTests(unittest.TestCase):
    def test_manager_mcp_and_socket_allow_only_read_write(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen.os, 'chown'), \
                patch.object(client, 'SOCKET_PATH', str(Path(tmp) / 'manager.sock')), \
                patch.object(fen, 'agent_list', return_value=[{'run_id': RUN}]), \
                patch.object(fen, 'read_agent', return_value='terminal text\n') as read, \
                patch.object(fen, 'write_agent') as write, \
                patch.object(fen, 'patch_agent') as patch_agent, \
                patch.object(fen, 'run_agent') as run_agent:
            with fen.request_server(Path(client.SOCKET_PATH), lambda req: fen.management_request({}, req)):
                bridge = mcp.ManagerBridge(client.request)
                self.assertEqual([tool['name'] for tool in bridge.handle({'method': 'tools/list'})['tools']], ['read', 'write'])
                def call(name, **args):
                    return bridge.handle({'method': 'tools/call', 'params': {'name': name, 'arguments': args}})
                self.assertEqual(json.loads(call('read')['content'][0]['text']), [{'run_id': RUN}])
                self.assertEqual(call('read', run_id=RUN)['content'][0]['text'], 'terminal text\n')
                call('write', run_id=RUN, text='please test')
                write.assert_called_once_with(RUN, 'please test')
                for action in ('run', 'kill', 'patch', 'secret', 'manage', 'mcp', 'ls'):
                    with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'limited to read and write'):
                        client.request({'action': action, 'run_id': RUN, 'changes': [['add', 'docker']]})
                with self.assertRaises(ValueError):
                    call('write', action='patch', run_id=RUN, changes=[['add', 'docker']])
                with self.assertRaises(ValueError):
                    call('patch', run_id=RUN)
                patch_agent.assert_not_called()
                run_agent.assert_not_called()

    def test_management_mcp_is_configured_only_for_managers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fen, 'STATE', Path(tmp)), \
                patch.object(fen, 'CFG', {'home': tmp, 'prefix': '172.30.90', 'blocked_networks': []}), \
                patch.object(fen.os, 'chown'):
            record = fen.register('codex', '/workspace', RUN, manager=True, selected=[])
            directory = Path(tmp) / 'runs' / RUN / 'config'
            for file in ('mcp.json', 'mcp.toml'):
                servers = (json.loads((directory / file).read_text())['mcpServers'] if file.endswith('json')
                           else tomllib.loads((directory / file).read_text())['mcp_servers'])
                self.assertEqual(servers['fen_agents']['args'][-1], '--manage')
            opencode = json.loads((directory / 'opencode.json').read_text())
            self.assertEqual(opencode['mcp']['fen_agents']['command'][-1], '--manage')
            self.assertEqual(opencode['instructions'], ['/usr/local/share/fen-manager.txt'])
            self.assertEqual(opencode['permission'], 'allow')
            record['manager'] = False
            fen.write_client_config(record)
            self.assertNotIn('fen_agents', json.loads((directory / 'mcp.json').read_text())['mcpServers'])
            opencode = json.loads((directory / 'opencode.json').read_text())
            self.assertNotIn('fen_agents', opencode['mcp'])
            self.assertNotIn('instructions', opencode)
            # Ungranted MCPs stay listed but disabled, as in mcp.toml.
            self.assertEqual(opencode['mcp']['gmail'], {'type': 'local', 'enabled': False,
                                                        'command': ['python3', '/usr/local/lib/fen/mcp_http.py', 'gmail']})


if __name__ == '__main__':
    unittest.main()
