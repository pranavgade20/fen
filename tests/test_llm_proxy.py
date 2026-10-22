"""Exercise capture through a real local mitmproxy without calling a provider."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest


@unittest.skipUnless(shutil.which('mitmdump'), 'requires the gateway mitmproxy dependency')
class ProxyCaptureTests(unittest.TestCase):
    def test_original_request_and_streamed_response_reach_peer_before_completion(self):
        request = b'{"model":"local-test","input":"inspect this prompt","stream":true}'
        first = b'data: {"type":"response.output_text.delta","delta":"first token"}\n\n'
        final = b'data: {"type":"response.completed","response":{"usage":{"input_tokens":12,"output_tokens":2}}}\n\n'
        release = threading.Event()
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.rfile.read(int(self.headers['content-length'])))
                self.send_response(200)
                self.send_header('content-type', 'text/event-stream')
                self.send_header('content-length', str(len(first) + len(final)))
                self.end_headers()
                self.wfile.write(first)
                self.wfile.flush()
                release.wait(10)
                self.wfile.write(final)
                self.wfile.flush()

            def log_message(self, *args):
                pass

        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                addon = root / 'proxy.py'
                addon.write_text('''import importlib.util, logging, os, pathlib
os.environ['GATEWAY_TESTING'] = '1'
spec = importlib.util.spec_from_file_location('fen_gateway', %r)
gateway = importlib.util.module_from_spec(spec); spec.loader.exec_module(gateway)
class LocalGateway(gateway.Gateway):
    async def public_address(self, host, port): return '127.0.0.1'
    async def requestheaders(self, flow):
        await super().requestheaders(flow)
        if flow.response is None:
            flow.request.host = '127.0.0.1'
            flow.request.port = %d
            flow.request.scheme = 'http'
audit = logging.getLogger('local-audit')
audit.handlers = [logging.FileHandler(%r)]
audit.setLevel(logging.INFO)
config = {'clients': {'127.0.0.1': {'name': 'local', 'run_id': 'local-run', 'tool': 'codex', 'role': 'agent'}}, 'mcps': {}}
g = LocalGateway(config, audit)
g.llm_directory = pathlib.Path(%r)
addons = [g]
''' % (str(Path(__file__).parents[1] / 'gateway/gateway.py'), upstream.server_port,
                       str(root / 'events.jsonl'), str(root / 'llm')))
                with socket.socket() as available:
                    available.bind(('127.0.0.1', 0))
                    port = available.getsockname()[1]
                process = subprocess.Popen(['mitmdump', '--listen-host', '127.0.0.1', '--listen-port', str(port),
                    '--set', 'connection_strategy=lazy', '--set', 'flow_detail=0', '--set', 'termlog_verbosity=error',
                    '--set', 'confdir=' + str(root / 'ca'), '-s', str(addon)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    end = time.monotonic() + 8
                    while True:
                        try:
                            with socket.create_connection(('127.0.0.1', port), timeout=.1):
                                break
                        except OSError:
                            if process.poll() is not None or time.monotonic() > end:
                                self.fail('Local gateway did not start')
                            time.sleep(.05)
                    connection.request('POST', 'http://api.openai.com/v1/responses', request,
                                       {'content-type': 'application/json'})
                    response = connection.getresponse()
                    self.assertEqual(response.read(len(first)), first)
                    self.assertFalse(release.is_set())
                    self.assertEqual(received, [request])
                    captures = list((root / 'llm').glob('*.json'))
                    self.assertEqual(len(captures), 1)
                    self.assertEqual(json.loads(captures[0].read_text())['output'][0]['text'], 'first token')
                    release.set()
                    self.assertEqual(response.read(), final)
                    end = time.monotonic() + 3
                    while time.monotonic() < end:
                        payload = json.loads(captures[0].read_text())
                        if payload.get('result') == 'complete':
                            break
                        time.sleep(.02)
                    self.assertEqual(payload['usage'], {'input_tokens': 12, 'output_tokens': 2})
                    self.assertEqual(payload['request']['input'], 'inspect this prompt')
                finally:
                    release.set()
                    connection.close()
                    process.terminate()
                    process.communicate(timeout=5)
        finally:
            release.set()
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
