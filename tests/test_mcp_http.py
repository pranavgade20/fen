"""Agent-side HTTP MCP bridge: transport, save_to/read_from, and saving large results."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('mcp_http', ROOT / 'images/mcp_http.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

PNG = b'\x89PNG\r\n\x1a\nfake'
RECORDS = [{'id': f'rec{i}', 'fields': {'Name': f'Person {i}', 'Notes': 'x' * 200}} for i in range(200)]


class Server(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_DELETE(self):
        Server.seen.append(('DELETE', dict(self.headers)))
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        Server.seen.append((message, dict(self.headers)))
        if self.headers.get('X-Agent-Key') != 'agent-key':
            return self.reply(403, b'{"error":"bad key"}', 'application/json')
        if 'id' not in message:
            return self.reply(202, b'', 'application/json')
        method, params = message['method'], message.get('params', {})
        if method == 'initialize':
            result = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake'}}
            return self.reply(200, json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}).encode(),
                              'application/json', {'Mcp-Session-Id': 'session-1'})
        if method == 'tools/list':
            result = {'tools': [{'name': 'list_records', 'inputSchema': {'type': 'object', 'properties': {'table': {'type': 'string'}}},
                                 'outputSchema': {'type': 'object'}},
                                {'name': 'small', 'inputSchema': {'type': 'object', 'properties': {
                                    'body': {'type': 'string'}, 'records': {'type': 'array'}, 'table': {'type': 'string'},
                                    'content': {'type': 'string', 'contentEncoding': 'base64'}}}},
                                {'name': 'export', 'inputSchema': {'type': 'object', 'properties': {'save_to': {'type': 'string'}}}}]}
        else:
            name = params['name']
            if name == 'list_records':
                result = {'content': [{'type': 'text', 'text': json.dumps(RECORDS)}]}
            elif name == 'small':
                result = {'content': [{'type': 'text', 'text': 'ok ' + json.dumps(params['arguments'])}],
                          'structuredContent': {'ok': True}}
            elif name == 'screenshot':
                result = {'content': [{'type': 'text', 'text': 'shot'},
                                      {'type': 'image', 'mimeType': 'image/png', 'data': base64.b64encode(PNG).decode()}]}
            else:  # A Playwright-style result carrying files.
                result = {'content': [
                    {'type': 'text', 'text': '### Result\n- [Page as pdf](./page.pdf)'},
                    {'type': 'resource', 'resource': {'uri': 'file:///page.pdf', 'mimeType': 'application/pdf',
                                                      'blob': base64.b64encode(b'%PDF-1.7').decode()}},
                    {'type': 'resource', 'resource': {'uri': 'file:///snap.yml', 'mimeType': 'text/yaml',
                                                      'text': '- heading "hello"'}}]}
        # Streamed replies may carry server notifications before the response.
        events = [{'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progress': 1}},
                  {'jsonrpc': '2.0', 'id': message['id'], 'result': result}]
        body = ''.join(f'event: message\ndata: {json.dumps(event)}\n\n' for event in events).encode()
        self.reply(200, body, 'text/event-stream')

    def reply(self, status, body, kind, headers=None):
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class BridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Server.seen = []
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def run_bridge(self, *messages, token='agent-key', name='airtable'):
        out = []
        instance = bridge.Bridge(name, token, '127.0.0.1', self.server.server_port,
                                 output=self.workspace / '.fen/mcp-output',
                                 roots=(self.workspace, self.root / 'tmp'), write=out.append)
        start = [{'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {}},
                 {'jsonrpc': '2.0', 'method': 'notifications/initialized'}]
        instance.serve(io.BytesIO(b''.join(json.dumps(m).encode() + b'\n' for m in (*start, *messages))))
        return {m['id']: m for m in out if 'id' in m}, out

    def call(self, ident, name, **arguments):
        return {'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}

    def text(self, reply):
        return '\n'.join(item['text'] for item in reply['result']['content'] if item['type'] == 'text')

    def test_session_headers_and_tool_listing(self):
        replies, out = self.run_bridge({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        tool = replies[1]['result']['tools'][0]
        self.assertIn('save_to', tool['inputSchema']['properties'])
        self.assertIn('read_from', tool['inputSchema']['properties'])
        self.assertIn('table', tool['inputSchema']['properties'])
        self.assertNotIn('outputSchema', tool)
        posted = [headers for message, headers in Server.seen if message != 'DELETE']
        self.assertNotIn('Mcp-Session-Id', posted[0])
        self.assertEqual(posted[1]['Mcp-Session-Id'], 'session-1')
        self.assertEqual(posted[1]['MCP-Protocol-Version'], '2025-06-18')
        self.assertEqual(Server.seen[-1][0], 'DELETE')
        self.assertIn('notifications/progress', [m.get('method') for m in out])

    def test_only_browser_tools_gain_a_reason_and_it_is_forwarded(self):
        listing = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        replies, _ = self.run_bridge(listing)
        self.assertNotIn('reason', replies[1]['result']['tools'][0]['inputSchema']['properties'])
        Server.seen.clear()
        replies, _ = self.run_bridge(listing, self.call(2, 'small', body='X', reason='Log in to example.com'),
                                     name='playwright_2')
        self.assertIn('reason', replies[1]['result']['tools'][0]['inputSchema']['properties'])
        sent = [m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call']
        self.assertEqual(sent[0]['params']['arguments'].get('reason'), 'Log in to example.com')

    def test_large_result_is_saved_with_summary(self):
        replies, _ = self.run_bridge(self.call(1, 'list_records', table='People'))
        text = self.text(replies[1])
        self.assertLess(len(text), 3000)
        self.assertIn('JSON array of 200 items; item keys: fields, id', text)
        saved = list((self.workspace / '.fen/mcp-output/airtable').iterdir())
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0].name.endswith('-list_records.json'))
        self.assertEqual(json.loads(saved[0].read_text()), RECORDS)
        self.assertEqual((self.workspace / '.fen/mcp-output/.gitignore').read_text(), '*\n')

    def test_small_result_passes_through_and_save_to_is_stripped(self):
        replies, _ = self.run_bridge(self.call(1, 'small', save_to=None, a=1))
        self.assertEqual(replies[1]['result']['structuredContent'], {'ok': True})
        self.assertEqual(self.text(replies[1]), 'ok {"a": 1}')
        replies, _ = self.run_bridge(self.call(2, 'small', save_to='out/small.json', a=2))
        self.assertEqual(json.loads((self.workspace / 'out/small.json').read_text()), {'ok': True})
        self.assertNotIn('structuredContent', replies[2]['result'])
        forwarded = [m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call']
        self.assertEqual(forwarded[-1]['params']['arguments'], {'a': 2})

    def test_files_are_written_and_text_resources_inline(self):
        replies, _ = self.run_bridge(self.call(1, 'pdf'), self.call(2, 'screenshot'))
        pdf = next((self.workspace / '.fen/mcp-output/airtable').glob('*-page.pdf'))
        self.assertEqual(pdf.read_bytes(), b'%PDF-1.7')
        self.assertIn(str(pdf), self.text(replies[1]))
        self.assertIn('- heading "hello"', self.text(replies[1]))
        self.assertFalse(list((self.workspace / '.fen/mcp-output/airtable').glob('*snap*')))
        # Screenshots stay visible to the model unless saved explicitly.
        self.assertEqual(replies[2]['result']['content'][1]['type'], 'image')
        (self.workspace / 'shots').mkdir()
        replies, _ = self.run_bridge(self.call(4, 'screenshot', save_to='shots'))
        self.assertEqual((self.workspace / 'shots/screenshot-1.png').read_bytes(), PNG)
        self.assertEqual([item['type'] for item in replies[4]['result']['content']], ['text'])

    def test_responses_may_exceed_the_request_limit(self):
        # Downloads (e.g. Slack files up to 100 MB) come back as base64 blobs well over the 32 MiB request limit.
        limits = bridge.LIMIT, bridge.RESPONSE_LIMIT
        try:
            bridge.LIMIT = 1000
            replies, _ = self.run_bridge(self.call(1, 'list_records', table='People'))
            self.assertIn('JSON array of 200 items', self.text(replies[1]))
            bridge.RESPONSE_LIMIT = 1000
            replies, _ = self.run_bridge(self.call(2, 'list_records', table='People'))
            self.assertIn('exceeds 160 MiB', json.dumps(replies[2]))
        finally:
            bridge.LIMIT, bridge.RESPONSE_LIMIT = limits

    def test_read_from_fills_arguments_from_files(self):
        records = [{'fields': {'Name': f'Person {i}'}} for i in range(500)]
        (self.workspace / 'records.json').write_text(json.dumps(records))
        (self.workspace / 'draft.md').write_text('{"looks": "like json"}\nbut is a string argument')
        listing = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        replies, _ = self.run_bridge(listing, self.call(2, 'small', table='People', read_from={
            'records': 'records.json', 'body': str(self.workspace / 'draft.md')}))
        forwarded = [m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call'][-1]
        self.assertEqual(forwarded['params']['arguments'], {
            'table': 'People', 'records': records, 'body': '{"looks": "like json"}\nbut is a string argument'})
        self.assertFalse(replies[2]['result'].get('isError'))

    def test_read_from_base64_encodes_binary_files_for_base64_arguments(self):
        pdf = b'%PDF-1.7\n\xff\xfe\x00binary'
        (self.workspace / 'waiver.pdf').write_bytes(pdf)
        listing = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        replies, _ = self.run_bridge(listing, self.call(2, 'small', read_from={'content': 'waiver.pdf'}),
                                     self.call(3, 'small', read_from={'body': 'waiver.pdf'}))
        forwarded = [m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call']
        self.assertEqual(forwarded[0]['params']['arguments'], {'content': base64.b64encode(pdf).decode()})
        self.assertFalse(replies[2]['result'].get('isError'))
        self.assertEqual(len(forwarded), 1)  # A plain string argument still refuses binary data.
        self.assertTrue(replies[3]['result']['isError'])
        self.assertIn('not UTF-8 text', self.text(replies[3]))

    def test_read_from_errors_do_not_call_the_tool(self):
        (self.workspace / 'bad.json').write_text('not json')
        (self.workspace / 'records.json').write_text('[]')
        listing = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        replies, _ = self.run_bridge(
            listing,
            self.call(2, 'small', records=[], read_from={'records': 'records.json'}),
            self.call(3, 'small', read_from={'records': 'bad.json'}),
            self.call(4, 'small', read_from={'records': 'missing.json'}),
            self.call(5, 'small', read_from={'records': '/etc/hosts'}),
            self.call(6, 'small', read_from='records.json'))
        expected = {2: 'given both directly and in read_from', 3: 'not valid JSON for a array argument',
                    4: 'is not a file', 5: 'must be under', 6: 'must map argument names'}
        for ident, message in expected.items():
            self.assertTrue(replies[ident]['result']['isError'])
            self.assertIn(message, self.text(replies[ident]))
        self.assertFalse([m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call'])

    def test_tools_with_their_own_save_to_keep_it(self):
        listing = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        replies, _ = self.run_bridge(listing, self.call(2, 'export', save_to='/server/side.csv'))
        tool = next(t for t in replies[1]['result']['tools'] if t['name'] == 'export')
        self.assertEqual(tool['inputSchema']['properties']['save_to'], {'type': 'string'})
        self.assertIn('read_from', tool['inputSchema']['properties'])
        forwarded = [m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call'][-1]
        self.assertEqual(forwarded['params']['arguments'], {'save_to': '/server/side.csv'})

    def test_save_to_outside_allowed_roots_is_refused(self):
        replies, _ = self.run_bridge(self.call(1, 'small', save_to='../../etc/passwd'),
                                     self.call(2, 'small', save_to='/etc/fen.json'))
        for ident in (1, 2):
            self.assertTrue(replies[ident]['result']['isError'])
            self.assertIn('save_to must be under', self.text(replies[ident]))
        self.assertFalse([m for m, _ in Server.seen if isinstance(m, dict) and m.get('method') == 'tools/call'])

    def test_gateway_errors_become_jsonrpc_errors(self):
        replies, _ = self.run_bridge(self.call(1, 'small'), token='wrong')
        self.assertIn('HTTP 403', replies[1]['error']['message'])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class PlaywrightFilesTests(unittest.TestCase):
    def test_linked_files_become_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp).resolve()
            (out / 'page.pdf').write_bytes(b'%PDF-1.7')
            (out / 'snap.yml').write_text('- heading')
            (out / 'x.txt').write_text('abc')
            (out / 'shot.png').write_bytes(PNG)
            script = f'''
import {{attach}} from {json.dumps(str(ROOT / 'images/playwright-files.mjs'))};
const text = "- [Pdf](./page.pdf)\\n- [Snapshot](snap.yml)\\n- [Escape](../../etc/hostname)\\n" +
  'Downloaded file x.txt to "./x.txt"\\n- [Screenshot](./shot.png)';
const image = {{type: "image", mimeType: "image/png", data: {json.dumps(base64.b64encode(PNG).decode())}}};
const reply = attach({{jsonrpc: "2.0", id: 1, result: {{content: [{{type: "text", text}}, image]}}}},
                     {{params: {{arguments: {{}}}}}}, {json.dumps(str(Path(tmp).resolve()))});
console.log(JSON.stringify(reply));
'''
            result = subprocess.run(['node', '--input-type=module', '-e', script],
                                    capture_output=True, text=True, check=True)
            content = json.loads(result.stdout)['result']['content']
            resources = {item['resource']['uri']: item for item in content if item['type'] == 'resource'}
            self.assertEqual(set(resources), {'file:///page.pdf', 'file:///snap.yml', 'file:///x.txt'})
            self.assertEqual(base64.b64decode(resources['file:///page.pdf']['resource']['blob']), b'%PDF-1.7')
            self.assertEqual(resources['file:///snap.yml']['resource']['text'], '- heading')
            self.assertNotIn('_meta', resources['file:///snap.yml'])
            self.assertTrue(resources['file:///x.txt']['_meta']['fen/save'])


if __name__ == '__main__':
    unittest.main()
