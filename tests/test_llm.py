import gzip
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('llm', Path(__file__).parents[1] / 'gateway/llm.py')
llm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(llm)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.summaries = []
        self.capture = llm.Capture(self.tmp.name, 'call-1', 'responses', self.summaries.append)

    def saved(self):
        return json.loads((Path(self.tmp.name) / 'call-1.json').read_text())

    def sse(self, values, compression='', chunk=7):
        body = ''.join('event: ignored\r\ndata: ' + json.dumps(value, ensure_ascii=False) + '\r\n\r\n' for value in values).encode()
        if compression == 'gzip':
            body = gzip.compress(body)
        tap = llm.BodyTap(self.capture, 'response', compression, sse=True)
        forwarded = b''.join(tap(body[i:i+chunk]) for i in range(0, len(body), chunk)) + tap(b'')
        self.assertEqual(forwarded, body)
        return self.saved()

    def test_exact_model_routes_exclude_health_models_auth_count_tokens_and_warmup_gets(self):
        for url, expected in [
            ('https://api.openai.com/v1/responses?stream=true', 'responses'),
            ('http://gateway:8081/openai/v1/chat/completions', 'chat'),
            ('http://gateway:8081/anthropic/v1/messages?beta=true', 'messages'),
            ('https://chatgpt.com/backend-api/codex/responses', 'responses'),
            ('http://gateway:8081/health', None),
            ('https://api.anthropic.com/v1/messages/count_tokens', None),
            ('https://api.openai.com/v1/models', None),
            ('https://chatgpt.com/backend-api/codex/models', None),
            ('https://example.com/v1/responses', None),
        ]:
            with self.subTest(url=url):
                self.assertEqual(llm.protocol('POST', url), expected)
        self.assertIsNone(llm.protocol('GET', 'https://api.anthropic.com/v1/messages'))

    def test_request_payload_and_headers_are_not_modified(self):
        value = {'model': 'test-model', 'input': [{'role': 'user', 'content': 'say hello ✓'}], 'stream': True}
        body = gzip.compress(json.dumps(value).encode())
        tap = llm.BodyTap(self.capture, 'request', 'gzip')
        self.assertEqual(tap(body[:9]) + tap(body[9:]) + tap(b''), body)
        self.assertEqual(self.saved()['request'], value)
        self.assertEqual(self.saved()['model'], 'test-model')
        self.assertEqual((Path(self.tmp.name) / 'call-1.json').stat().st_mode & 0o777, 0o600)

    def test_openai_text_tools_and_final_usage_do_not_duplicate_output(self):
        result = self.sse([
            {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'delta': 'Hello '},
            {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'delta': '✓'},
            {'type': 'response.output_item.added', 'output_index': 1, 'item': {'type': 'function_call', 'name': 'shell', 'arguments': ''}},
            {'type': 'response.function_call_arguments.delta', 'output_index': 1, 'delta': '{"cmd":"ls"}'},
            {'type': 'response.completed', 'response': {'model': 'test-model', 'usage': {'input_tokens': 123, 'output_tokens': 8,
                'input_tokens_details': {'cached_tokens': 50}}, 'output': [
                    {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Hello ✓'}]},
                    {'type': 'function_call', 'name': 'shell', 'arguments': '{"cmd":"ls"}'}]}},
        ], 'gzip', chunk=3)
        self.assertEqual([p['text'] for p in result['output']], ['Hello ✓', '{"cmd":"ls"}'])
        self.assertEqual(result['usage']['output_tokens'], 8)
        self.assertEqual(result['usage']['input_tokens_details']['cached_tokens'], 50)
        self.assertEqual(result['result'], 'complete')

    def test_anthropic_cumulative_usage_and_multibyte_chunk_splits(self):
        result = self.sse([
            {'type': 'message_start', 'message': {'model': 'claude-test', 'usage': {'input_tokens': 20, 'output_tokens': 1, 'cache_read_input_tokens': 10}}},
            {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': '漢字 hello'}},
            {'type': 'message_delta', 'usage': {'output_tokens': 7}},
            {'type': 'message_delta', 'usage': {'output_tokens': 9}},
            {'type': 'message_stop'},
        ], chunk=1)
        self.assertEqual(result['output'][0]['text'], '漢字 hello')
        self.assertEqual(result['usage'], {'input_tokens': 20, 'output_tokens': 9, 'cache_read_input_tokens': 10})

    def test_nonstreaming_chat_and_missing_usage_stays_unknown(self):
        value = {'model': 'chat-model', 'choices': [{'index': 0, 'message': {'content': 'Hello', 'role': 'assistant'}}]}
        data = json.dumps(value).encode()
        tap = llm.BodyTap(self.capture, 'response')
        self.assertEqual(tap(data) + tap(b''), data)
        self.assertEqual(self.saved()['output'][0]['text'], 'Hello')
        self.assertEqual(self.saved()['usage'], {})

    def test_request_and_output_limits_are_explicit(self):
        data = b'x' * (llm.PAYLOAD_LIMIT + 100)
        tap = llm.BodyTap(self.capture, 'request')
        self.assertEqual(tap(data), data)
        tap(b'')
        self.capture.response({'type': 'response.output_text.delta', 'delta': 'z' * (llm.PAYLOAD_LIMIT + 100)})
        self.capture.save(force=True)
        result = self.saved()
        self.assertEqual(len(result['request']), llm.PAYLOAD_LIMIT)
        self.assertEqual(len(result['output'][0]['text']), llm.PAYLOAD_LIMIT)
        self.assertTrue(any('Request truncated' in note for note in result['notes']))
        self.assertTrue(any('Generated output truncated' in note for note in result['notes']))

    def test_zstd_request_and_response(self):
        try:
            import zstandard
        except ImportError:
            self.skipTest('zstandard is provided by the gateway image')
        body = zstandard.ZstdCompressor().compress(b'{"model":"zstd-test","input":"hello"}')
        tap = llm.BodyTap(self.capture, 'request', 'zstd')
        self.assertEqual(tap(body) + tap(b''), body)
        self.assertEqual(self.saved()['request']['input'], 'hello')
        data = zstandard.ZstdCompressor().compress(b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n')
        tap = llm.BodyTap(self.capture, 'response', 'zstd', sse=True)
        self.assertEqual(tap(data) + tap(b''), data)
        self.assertEqual(self.saved()['output'][0]['text'], 'hello')

    def test_unsupported_encoding_and_invalid_json_keep_forwarding_with_notes(self):
        body = b'opaque response bytes'
        tap = llm.BodyTap(self.capture, 'response', 'unknown-encoding')
        self.assertEqual(tap(body) + tap(b''), body)
        self.assertTrue(any('not supported' in note for note in self.saved()['notes']))
        for body in (b'{"model":"test","value":NaN}', b'{"value":1e10000}'):
            tap = llm.BodyTap(self.capture, 'request')
            self.assertEqual(tap(body) + tap(b''), body)
            self.assertIsInstance(self.saved()['request'], str)


if __name__ == '__main__':
    unittest.main()
