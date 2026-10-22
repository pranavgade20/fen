"""Bounded, observational capture of model requests and generated output."""
import io
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
import zlib

PAYLOAD_LIMIT = 1024 * 1024
DECODE_LIMIT = 64 * 1024 * 1024
CALL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')


def protocol(method, url):
    """Exact generation routes, excluding health, models, auth and token counting."""
    if not isinstance(method, str) or not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except (ValueError, TypeError):
        return None
    host, path = parts.hostname, parts.path.rstrip('/')
    if host == 'gateway':
        if path.startswith('/openai/'):
            host, path = 'api.openai.com', path[len('/openai'):]
        elif path.startswith('/anthropic/'):
            host, path = 'api.anthropic.com', path[len('/anthropic'):]
    if host == 'api.openai.com':
        if path == '/v1/responses' and method in ('POST', 'GET'):
            return 'responses'
        if method == 'POST' and path in ('/v1/chat/completions', '/v1/completions'):
            return 'chat'
    if host == 'chatgpt.com' and path == '/backend-api/codex/responses' and method in ('POST', 'GET'):
        return 'responses'
    if host == 'api.anthropic.com' and path == '/v1/messages' and method == 'POST':
        return 'messages'
    return None


def token_usage(value, depth=0):
    if not isinstance(value, dict) or depth > 4:
        return {}
    result = {}
    for key, count in list(value.items())[:100]:
        if type(count) is int and 0 <= count <= 10 ** 18:
            result[str(key)[:100]] = count
        elif isinstance(count, dict):
            result[str(key)[:100]] = token_usage(count, depth + 1)
    return result


def json_object(data):
    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError('Non-finite JSON number')
        return value

    def invalid_constant(text):
        raise ValueError('Invalid JSON constant')

    try:
        value = json.loads(data, parse_float=finite_float, parse_constant=invalid_constant)
        return value if isinstance(value, dict) else None
    except (ValueError, UnicodeError, RecursionError):
        return None


def decode_request(data, encoding):
    if encoding in ('', 'identity'):
        return data
    if encoding in ('gzip', 'deflate'):
        return zlib.decompressobj(31 if encoding == 'gzip' else 15).decompress(data, PAYLOAD_LIMIT + 1)
    if encoding == 'zstd':
        import zstandard
        with zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024).stream_reader(io.BytesIO(data)) as reader:
            return reader.read(PAYLOAD_LIMIT + 1)
    raise ValueError('unsupported content encoding: ' + encoding)


class Capture:
    def __init__(self, directory, call_id, kind, notify):
        if not CALL_ID.fullmatch(call_id):
            raise ValueError('Invalid model call ID')
        self.directory, self.call_id, self.kind, self.notify = Path(directory), call_id, kind, notify
        self.data = {'call_id': call_id, 'protocol': kind, 'request': None, 'output': [], 'usage': {},
                     'notes': [], 'updated': time.time()}
        self.parts = {}
        self.part_sizes = {}
        self.output_size = 0
        self.last_save = 0
        self.last_summary = None
        self.finished = False

    def note(self, message):
        if message not in self.data['notes']:
            self.data['notes'].append(message)

    def request(self, data, encoding='', truncated=False):
        try:
            raw = decode_request(data, encoding)
        except Exception as error:
            # Bad/unsupported provider payloads must not alter traffic. Never
            # include exception text: decoder errors can contain body bytes.
            self.note('Request could not be decoded (' + type(error).__name__ + ').')
            self.save(force=True)
            return
        if truncated or len(raw) > PAYLOAD_LIMIT:
            self.note('Request truncated at 1 MiB.')
        raw = raw[:PAYLOAD_LIMIT]
        value = json_object(raw)
        self.data['request'] = value if value is not None else raw.decode('utf-8', errors='replace')
        if value and isinstance(value.get('model'), str):
            self.data['model'] = value['model'][:256]
        self.save(force=True)

    def part(self, key, kind, text='', name=None, append=False):
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        if key not in self.parts:
            if len(self.parts) >= 256:
                self.note('Output has more than 256 content blocks; further blocks omitted.')
                return
            self.parts[key] = {'type': kind, 'text': ''}
        part = self.parts[key]
        if name:
            part['name'] = str(name)[:256]
        previous = part['text']
        previous_size = self.part_sizes.get(key, 0)
        available = max(0, PAYLOAD_LIMIT - self.output_size + (0 if append else previous_size))
        encoded = text.encode('utf-8', errors='replace')
        if len(encoded) > available:
            self.note('Generated output truncated at 1 MiB of text.')
        fragment = encoded[:available].decode('utf-8', errors='ignore')
        part['text'] = (previous if append else '') + fragment
        self.part_sizes[key] = (previous_size if append else 0) + len(fragment.encode('utf-8'))
        self.output_size += self.part_sizes[key] - previous_size

    def response(self, value):
        if not isinstance(value, dict):
            return
        had_output = bool(self.parts)
        kind = value.get('type', '')
        body = value.get('response') or value.get('message') or value
        if not isinstance(body, dict):
            body = value
        if isinstance(body.get('model'), str):
            self.data['model'] = body['model'][:256]
        for usage in (body.get('usage'), value.get('usage')):
            if isinstance(usage, dict):
                # Cumulative counters: replace fields, never add each delta.
                self.data['usage'].update(token_usage(usage))
        if kind == 'response.output_text.delta':
            self.part(f"o:{value.get('output_index', 0)}:{value.get('content_index', 0)}", 'text', value.get('delta', ''), append=True)
        elif kind in ('response.reasoning_summary_text.delta', 'response.reasoning_text.delta'):
            self.part(f"r:{value.get('output_index', 0)}:{value.get('summary_index', 0)}", 'reasoning', value.get('delta', ''), append=True)
        elif kind == 'response.function_call_arguments.delta':
            self.part('tool:' + str(value.get('output_index', 0)), 'tool_call', value.get('delta', ''), append=True)
        elif kind in ('response.output_item.added', 'response.output_item.done'):
            self.output_item(value.get('item'), value.get('output_index', 0))
        elif kind == 'content_block_start':
            block = value.get('content_block', {})
            if isinstance(block, dict):
                index = value.get('index', 0)
                if block.get('type') == 'tool_use':
                    self.part('a:' + str(index), 'tool_call', '' if not block.get('input') else block['input'], block.get('name'))
                else:
                    self.part('a:' + str(index), block.get('type', 'text'), block.get('text', block.get('thinking', '')))
        elif kind == 'content_block_delta':
            delta = value.get('delta', {})
            if isinstance(delta, dict):
                for field, category in (('text', 'text'), ('thinking', 'thinking'), ('partial_json', 'tool_call')):
                    if field in delta:
                        self.part('a:' + str(value.get('index', 0)), category, delta[field], append=True)
        # Full Responses objects, including the final SSE/WebSocket event.
        if isinstance(body.get('output'), list):
            for index, item in enumerate(body['output'][:256]):
                self.output_item(item, index)
        # Non-streaming Anthropic response.
        if kind == 'message' and isinstance(value.get('content'), list):
            for index, block in enumerate(value['content'][:256]):
                if isinstance(block, dict):
                    self.part('a:' + str(index), block.get('type', 'text'),
                              block.get('text', block.get('thinking', block.get('input', ''))), block.get('name'))
        # Chat Completions and legacy text completions, streamed or JSON.
        if isinstance(value.get('choices'), list):
            for choice in value['choices'][:256]:
                if not isinstance(choice, dict):
                    continue
                index = choice.get('index', 0)
                message = choice.get('delta') or choice.get('message') or {}
                if isinstance(message, dict):
                    self.part('c:' + str(index), 'text', message.get('content') or choice.get('text') or '', append='delta' in choice or 'text' in choice)
                    for tool in (message.get('tool_calls') or [])[:256]:
                        if not isinstance(tool, dict) or not isinstance(tool.get('function'), dict):
                            continue
                        fn = tool['function']
                        self.part(f"c:{index}:tool:{tool.get('index', tool.get('id', 0))}", 'tool_call',
                                  fn.get('arguments', ''), fn.get('name'), append='delta' in choice)
        if value.get('error') or body.get('error'):
            self.data['error'] = str(value.get('error') or body.get('error'))[:8192]
        if kind in ('response.completed', 'response.failed', 'response.incomplete', 'message_stop', 'error'):
            self.finished = True
            self.data['result'] = 'error' if kind in ('response.failed', 'error') else 'incomplete' if kind == 'response.incomplete' else 'complete'
        self.save(force=self.finished or (not had_output and bool(self.parts)))

    def output_item(self, item, index):
        if not isinstance(item, dict):
            return
        if item.get('type') == 'function_call':
            self.part('tool:' + str(index), 'tool_call', item.get('arguments', ''), item.get('name'))
        elif item.get('type') == 'message':
            for position, block in enumerate((item.get('content') or [])[:256]):
                if isinstance(block, dict) and block.get('type') in ('output_text', 'text', 'refusal'):
                    self.part(f'o:{index}:{position}', block.get('type'), block.get('text', block.get('refusal', '')))
        elif item.get('type') == 'reasoning':
            for position, block in enumerate((item.get('summary') or [])[:256]):
                if isinstance(block, dict):
                    self.part(f'r:{index}:{position}', 'reasoning', block.get('text', ''))

    def save(self, force=False):
        if not force and time.monotonic() - self.last_save < 0.5:
            return
        self.data['output'] = list(self.parts.values())
        self.data['updated'] = time.time()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.directory / (self.call_id + '.json')
        temporary = target.with_suffix('.tmp')
        # Files are created by the gateway in its private audit directory.
        with temporary.open('w', encoding='utf-8') as stream:
            os.chmod(temporary, 0o600)
            json.dump(self.data, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
        self.last_save = time.monotonic()
        summary = {key: self.data[key] for key in ('model', 'usage', 'result') if key in self.data}
        encoded = json.dumps(summary, sort_keys=True)
        if encoded != self.last_summary:
            self.notify(summary)
            self.last_summary = encoded


class BodyTap:
    """Return each original chunk immediately while inspecting a bounded copy."""
    def __init__(self, capture, direction, encoding='', sse=False):
        self.capture, self.direction, self.encoding, self.sse = capture, direction, encoding.lower(), sse
        self.buffer = bytearray()
        self.event = []
        self.event_size = 0
        self.discard = False
        self.total = 0
        self.truncated = False
        self.decoder = None
        self.disabled = False
        self.decode_errors = (ValueError, zlib.error)
        if direction == 'response':
            if self.encoding in ('gzip', 'deflate'):
                self.decoder = zlib.decompressobj(31 if self.encoding == 'gzip' else 15)
            elif self.encoding == 'zstd':
                import zstandard
                self.decoder = zstandard.ZstdDecompressor(max_window_size=8 * 1024 * 1024).stream_writer(self, write_size=65536, closefd=False)
                self.decode_errors += (zstandard.ZstdError,)
            elif self.encoding not in ('', 'identity'):
                self.disabled = True
                capture.note('Response content encoding is not supported: ' + self.encoding)

    def write(self, data):
        self.consume(data)
        return len(data)

    def flush(self):
        pass

    def consume(self, data):
        if self.total >= DECODE_LIMIT:
            self.capture.note('Response inspection stopped after 64 MiB of decoded data.')
            self.disabled = True
            return
        remaining = DECODE_LIMIT - self.total
        if len(data) > remaining:
            self.capture.note('Response inspection stopped after 64 MiB of decoded data.')
            self.disabled = True
        data = data[:remaining]
        self.total += len(data)
        if not self.sse:
            remaining = PAYLOAD_LIMIT - len(self.buffer)
            self.buffer.extend(data[:remaining])
            self.truncated |= len(data) > remaining
            return
        # SSE chunks can split UTF-8, lines and JSON events anywhere.
        for fragment in data.splitlines(keepends=True):
            if len(self.buffer) + len(fragment) > PAYLOAD_LIMIT:
                self.discard = True
                self.capture.note('Oversized response event omitted (limit 1 MiB).')
            if not self.discard:
                self.buffer.extend(fragment)
            if fragment.endswith(b'\n'):
                line = bytes(self.buffer).rstrip(b'\r\n')
                self.buffer.clear()
                if not line and not self.discard:
                    self.dispatch()
                elif line.startswith(b'data:') and not self.discard:
                    part = line[5:].lstrip(b' ')
                    self.event_size += len(part)
                    if self.event_size <= PAYLOAD_LIMIT:
                        self.event.append(part)
                    else:
                        self.capture.note('Oversized response event omitted (limit 1 MiB).')
                        self.discard = True
                if self.discard and not fragment.strip():
                    self.event.clear(); self.event_size = 0; self.discard = False

    def dispatch(self):
        if self.event:
            value = json_object(b'\n'.join(self.event))
            if value is not None:
                self.capture.response(value)
        self.event.clear()
        self.event_size = 0

    def __call__(self, data):
        if self.direction == 'request':
            remaining = PAYLOAD_LIMIT - len(self.buffer)
            self.buffer.extend(data[:remaining])
            self.truncated |= len(data) > remaining
            if not data:
                self.capture.request(bytes(self.buffer), self.encoding, self.truncated)
                self.buffer.clear()
            return data
        if data and not self.disabled:
            try:
                if self.encoding in ('gzip', 'deflate'):
                    pending = data
                    while pending and not self.disabled:
                        self.consume(self.decoder.decompress(pending, 65536))
                        pending = self.decoder.unconsumed_tail
                elif self.encoding == 'zstd':
                    self.decoder.write(data)
                else:
                    self.consume(data)
            except self.decode_errors:
                self.disabled = True
                self.capture.note('Malformed compressed response; inspection stopped.')
        if not data:
            if self.encoding == 'zstd' and self.decoder is not None:
                self.decoder.close()
                self.decoder = None
            if self.sse:
                self.dispatch()
            elif not self.disabled:
                value = json_object(bytes(self.buffer))
                if value is not None:
                    self.capture.response(value)
                else:
                    self.capture.note('Response is not a complete JSON object.')
                    self.capture.data['response_preview'] = self.buffer[:8192].decode('utf-8', errors='replace')
            if self.truncated:
                self.capture.note('Response JSON truncated at 1 MiB.')
            self.capture.save(force=True)
        return data
