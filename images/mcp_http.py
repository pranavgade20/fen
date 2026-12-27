"""Bridge a stdio MCP client to a gateway HTTP MCP, saving large results to files.

Credentials, grants and auditing stay with the gateway. This process only
reshapes tool calls: oversized text and binary payloads are written inside
the agent and replaced by a short receipt, and every tool gains optional
save_to and read_from arguments so the agent can send a result straight to a
file, or fill arguments from files, without the data passing through its context.
"""
import base64
from datetime import datetime
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading

CONFIG = Path('/run/fen/client.json')
LIMIT = 32 * 1024 * 1024  # requests and read_from files
# Responses may carry a file as a base64 resource blob, which is saved to disk (e.g. Slack's 100 MB downloads).
RESPONSE_LIMIT = 160 * 1024 * 1024
INLINE_LIMIT = 20_000  # characters of text a result may return before it is saved
PREVIEW_LINES, PREVIEW_CHARS = 20, 2000
SAVE_TO = {
    'type': 'string',
    'description': ('Fen: write the full result to this path (under /workspace or /tmp) and return only '
                    'a summary. Several output files are written into it as a directory. Results over '
                    f'{INLINE_LIMIT} characters are saved automatically.'),
}
READ_FROM = {
    'type': 'object',
    'additionalProperties': {'type': 'string'},
    'description': ('Fen: fill arguments from files (under /workspace or /tmp), for example '
                    '{"records": "/workspace/records.json"}. A file for a string argument is used as text, '
                    'or base64-encoded when the argument is base64 (binary uploads); others are parsed as JSON. '
                    'Do not also pass those arguments directly.'),
}

# Browser tools only: the gateway asks a person before any call that uses a browser secret, and shows this.
REASON = {
    'type': 'string',
    'description': ('Fen: required when the call uses a browser secret (e.g. typing CODERBYTE_PASSWORD): '
                    'which site and task the login is for. A person sees it and chooses Allow or Deny.'),
}


class Bridge:
    def __init__(self, name, token, host='gateway', port=8081, output=Path('/workspace/.fen/mcp-output'),
                 roots=(Path('/workspace'), Path('/tmp')), write=None):
        self.name, self.token, self.host, self.port = name, token, host, port
        self.slack_user = bool(re.fullmatch(r'slack_user(?:_[1-9])?', name))
        self.output, self.roots = output, tuple(root.resolve() for root in roots)
        self.session = self.protocol = None
        self.tools = {}  # name -> (original input properties, arguments this bridge added)
        self.lock = threading.Lock()
        self.write = write or self.stdout
        self.workers = []

    def stdout(self, message):
        data = json.dumps(message, separators=(',', ':')) + '\n'
        with self.lock:
            sys.stdout.write(data)
            sys.stdout.flush()

    def serve(self, lines):
        for line in lines:
            if len(line) > LIMIT:
                raise ValueError('MCP message exceeds 32 MiB')
            if not line.strip():
                continue
            message = json.loads(line)
            # Calls run concurrently. Initialization, tool listing (which records the
            # schemas later calls rely on) and notifications keep their order.
            if isinstance(message, dict) and 'id' in message and \
                    message.get('method') not in (None, 'initialize', 'tools/list'):
                worker = threading.Thread(target=self.handle, args=(message,), daemon=True)
                worker.start()
                self.workers.append(worker)
                self.workers = [w for w in self.workers if w.is_alive()]
            else:
                self.handle(message)
        for worker in self.workers:
            worker.join()
        self.close()

    def handle(self, message):
        method = message.get('method') if isinstance(message, dict) else None
        save_to = tool = None
        if method == 'tools/call':
            params = message.get('params') or {}
            tool = params.get('name', 'result')
            properties, added = self.tools.get(tool, ({}, {'save_to', 'read_from'}))
            if self.slack_user and tool == 'upload_file' and not properties:
                # A client can call a known tool without first fetching the schema.
                properties = {'content_base64': {'contentEncoding': 'base64'}, 'text': {'type': 'string'}}
            arguments = dict(params.get('arguments') or {})
            save_to = arguments.pop('save_to', None) if 'save_to' in added else None
            read_from = arguments.pop('read_from', None) if 'read_from' in added else None
            try:
                if save_to is not None:
                    save_to = self.resolve(save_to, 'save_to')
                if read_from is not None:
                    arguments |= self.read(read_from, arguments, properties)
            except ValueError as error:
                self.write({'jsonrpc': '2.0', 'id': message['id'],
                            'result': {'isError': True, 'content': [{'type': 'text', 'text': str(error)}]}})
                return
            message = {**message, 'params': {**params, 'arguments': arguments}}
        try:
            for reply in self.post(message):
                if isinstance(reply, dict) and 'method' not in reply and reply.get('id') == message.get('id'):
                    reply = self.reshape(method, reply, tool, save_to)
                self.write(reply)
        except (OSError, http.client.HTTPException, ValueError) as error:
            if isinstance(message, dict) and 'id' in message and method:
                self.write({'jsonrpc': '2.0', 'id': message['id'],
                            'error': {'code': -32000, 'message': f'Fen MCP bridge: {error}'}})

    def headers(self):
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                   'X-Agent-Key': self.token}
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        if self.protocol:
            headers['MCP-Protocol-Version'] = self.protocol
        return headers

    def post(self, message):
        connection = http.client.HTTPConnection(self.host, self.port)
        try:
            connection.request('POST', '/mcp/' + self.name, json.dumps(message).encode(), self.headers())
            response = connection.getresponse()
            if message.get('method') == 'initialize' and response.getheader('Mcp-Session-Id'):
                self.session = response.getheader('Mcp-Session-Id')
            if response.status >= 400:
                detail = response.read(2000).decode(errors='replace').strip()
                raise ValueError(f'HTTP {response.status} from gateway: {detail}')
            kind = response.getheader('Content-Type', '')
            if 'text/event-stream' in kind:
                yield from events(response)
            elif response.status not in (202, 204):
                body = response.read(RESPONSE_LIMIT + 1)
                if len(body) > RESPONSE_LIMIT:
                    raise ValueError('MCP response exceeds 160 MiB')
                if body.strip():
                    value = json.loads(body)
                    yield from value if isinstance(value, list) else [value]
        finally:
            connection.close()

    def close(self):
        if not self.session:
            return
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request('DELETE', '/mcp/' + self.name, headers=self.headers())
            connection.getresponse().read()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()

    def reshape(self, method, reply, tool, save_to):
        result = reply.get('result')
        if not isinstance(result, dict):
            return reply
        if method == 'initialize':
            self.protocol = result.get('protocolVersion')
        elif method == 'tools/list':
            tools = []
            for entry in result.get('tools', []):
                schema = entry.get('inputSchema') or {'type': 'object'}
                properties = schema.get('properties') or {}
                # A tool's own argument of the same name is left to the tool.
                extra = (('reason', REASON),) if re.fullmatch(r'playwright(_\d+)?', self.name or '') else ()
                added = {name: value for name, value in (('save_to', SAVE_TO), ('read_from', READ_FROM), *extra)
                         if name not in properties}
                self.tools[entry.get('name')] = (properties, set(added))
                schema = {**schema, 'properties': {**properties, **added}}
                # Saved results drop structuredContent, so clients must not require it.
                tools.append({k: v for k, v in entry.items() if k != 'outputSchema'} | {'inputSchema': schema})
            result = {**result, 'tools': tools}
        elif method == 'tools/call':
            result = self.present(result, tool, save_to)
        return {**reply, 'result': result}

    def resolve(self, value, label):
        if not isinstance(value, str) or not value.strip() or '\0' in value:
            raise ValueError(f'{label} must be a file path')
        path = Path(value)
        path = (path if path.is_absolute() else self.roots[0] / path).resolve()
        if not any(path == root or root in path.parents for root in self.roots):
            raise ValueError(f'{label} must be under ' + ' or '.join(map(str, self.roots)))
        return path

    def read(self, sources, arguments, properties):
        if not isinstance(sources, dict) or not sources:
            raise ValueError('read_from must map argument names to file paths')
        values, total = {}, 0
        for name, value in sources.items():
            if name in arguments:
                raise ValueError(f'{name} is given both directly and in read_from')
            path = self.resolve(value, f'read_from.{name}')
            try:
                data = None
                if path.is_file():
                    with path.open('rb') as source:
                        data = source.read(LIMIT - total + 1)
            except OSError as error:
                raise ValueError(f'read_from.{name}: cannot read {path}: {error.strerror}') from None
            if data is None:
                raise ValueError(f'read_from.{name}: {path} is not a file')
            total += len(data)
            if total > LIMIT:
                raise ValueError('read_from files exceed 32 MiB')
            if (properties.get(name) or {}).get('contentEncoding') == 'base64':
                values[name] = base64.b64encode(data).decode()  # Binary upload: send the file's bytes.
                continue
            try:
                text = data.decode()
            except UnicodeDecodeError:
                raise ValueError(f'read_from.{name}: {path} is not UTF-8 text') from None
            kind = (properties.get(name) or {}).get('type')
            if kind == 'string' or isinstance(kind, list) and 'string' in kind:
                values[name] = text
                continue
            try:
                values[name] = json.loads(text)
            except ValueError:
                if kind is not None:
                    raise ValueError(f'read_from.{name}: {path} is not valid JSON for a {kind} argument') from None
                values[name] = text  # Schema gives no type; treat as text.
        return values

    def present(self, result, tool, save_to):
        if self.slack_user and result.get('isError'):
            return result  # A failed download must never overwrite the target.
        texts, files, kept = [], [], []
        for item in result.get('content') or []:
            kind = item.get('type')
            if kind == 'text':
                texts.append(item.get('text', ''))
            elif kind in ('image', 'audio') and (save_to or kind == 'audio'):
                files.append((None, base64.b64decode(item.get('data', '')), item.get('mimeType')))
            elif kind == 'resource' and isinstance(item.get('resource'), dict):
                resource = item['resource']
                name = Path(resource.get('uri', '')).name or None
                marked = (item.get('_meta') or {}).get('fen/save') or (resource.get('_meta') or {}).get('fen/save')
                if 'blob' in resource:
                    data = base64.b64decode(resource['blob'])
                    if self.slack_user and tool == 'read_file' and not save_to:
                        page = (item.get('_meta') or {}).get('fen/document', {})
                        extracted = document_text(data, page)
                        if extracted is not None:
                            if len(texts) == 1:
                                extracted['file'] = json.loads(texts.pop())
                            texts.append(json.dumps(extracted, ensure_ascii=False))
                            continue
                    files.append((name, data, resource.get('mimeType')))
                elif marked:
                    files.append((name, resource.get('text', '').encode(), resource.get('mimeType')))
                else:
                    texts.append(f'[{name or "resource"}]\n' + resource.get('text', ''))
            else:
                kept.append(item)
        structured = result.get('structuredContent')
        body = '\n\n'.join(texts)
        spill = bool(save_to) or len(body) > INLINE_LIMIT
        if not files and not spill:
            if not any(item.get('type') == 'resource' for item in result.get('content') or []):
                return result
            return {**result, 'content': [{'type': 'text', 'text': body}, *kept] if texts else kept}
        # Slack file details are a receipt. Keep them inline so save_to names the actual file.
        if spill and (texts or structured is not None) and not (self.slack_user and files):
            data, suffix = (json.dumps(structured, indent=2, ensure_ascii=False), '.json') \
                if structured is not None else pretty(body)
            files.insert(0, (tool + suffix, data.encode(), None))
            texts = []
        paths = self.store(files, tool, save_to)
        if self.slack_user and tool in ('download_file', 'download_files'):
            # A download may be a very large text file. Only read_file should preview its contents.
            receipts = [f'Saved {len(data)} bytes to {path}' for (_, data, _), path in zip(files, paths)]
        else:
            receipts = [receipt(path, data) for (_, data, _), path in zip(files, paths)]
        content = [{'type': 'text', 'text': text} for text in texts]
        content.append({'type': 'text', 'text': '\n\n'.join(receipts)})
        reshaped = {k: v for k, v in result.items() if k != 'structuredContent'}
        return {**reshaped, 'content': [*content, *kept]}

    def store(self, files, tool, save_to):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        names, unnamed = [], 0
        for name, _, mime in files:
            if not safe(name):
                unnamed += 1
                name = f'{tool}-{unnamed}' + (mimetypes.guess_extension(mime or '') or '.bin')
            names.append(safe(name))
        batch = self.slack_user and tool == 'download_files'
        if save_to is not None and len(files) == 1 and not save_to.is_dir() and not batch:
            targets = [save_to]
        elif save_to is not None:
            targets = [save_to / name for name in names]
        else:
            output = self.resolve(str(self.output), 'download directory') if self.slack_user else self.output
            directory = output / safe(self.name)
            if not (output / '.gitignore').exists():
                # Keep saved results out of the project's version control.
                output.mkdir(parents=True, exist_ok=True)
                try:
                    with (output / '.gitignore').open('x') as ignore:
                        ignore.write('*\n')
                except FileExistsError:
                    pass
            targets = [directory / f'{stamp}-{name}' for name in names]
        if self.slack_user:
            targets = [self.resolve(str(target), 'download target') for target in targets]
        paths = []
        for target, (_, data, _) in zip(targets, files):
            target.parent.mkdir(parents=True, exist_ok=True)
            if save_to is None:
                target = unique(target)
            target.write_bytes(data)
            paths.append(target)
        return paths


def document_text(data, page):
    """Read documents in a bounded agent process. Fall back to the original on any parser failure."""
    if data.startswith(b'%PDF-'):
        kind = 'pdf'
    elif data.startswith(b'PK\x03\x04'):
        kind = 'office'
    else:
        return None
    helper = Path(__file__).with_name('slack_documents.py')
    try:
        with tempfile.TemporaryFile() as output:
            subprocess.run([sys.executable, '-I', str(helper), kind], input=data,
                           stdout=output, stderr=subprocess.DEVNULL, timeout=12, check=True)
            output.seek(0)
            text = output.read().decode('utf-8')
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if not text.strip():
        return None
    offset, limit = page.get('offset', 0), page.get('limit', 12000)
    end = offset + limit
    return {'text': text[offset:end], 'offset': offset, 'length': len(text),
            'next_offset': end if end < len(text) else None, 'preview_only': False}


def events(response):
    data = []
    while True:
        line = response.readline(RESPONSE_LIMIT + 1)
        if len(line) > RESPONSE_LIMIT:
            raise ValueError('MCP event exceeds 160 MiB')
        line = line.decode().rstrip('\r\n') if line else None
        if line is None or line == '':
            if data:
                yield json.loads('\n'.join(data))
                data = []
            if line is None:
                return
        elif line.startswith('data:'):
            data.append(line[5:].removeprefix(' '))


def pretty(text):
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False), '.json'
    except ValueError:
        return text, '.md' if text.lstrip().startswith('#') else '.txt'


def safe(name):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', name).strip('._')[:120] if name else None


def unique(path):
    candidate, number = path, 1
    while candidate.exists():
        number += 1
        candidate = path.with_name(f'{path.stem}-{number}{path.suffix}')
    return candidate


def shape(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, list):
        keys = sorted({key for item in value[:100] if isinstance(item, dict) for key in item})
        return f'JSON array of {len(value)} items' + (f'; item keys: {", ".join(keys[:30])}' if keys else '')
    if isinstance(value, dict):
        parts = []
        for key, item in list(value.items())[:30]:
            parts.append(f'{key} ({len(item)} items)' if isinstance(item, (list, dict)) else key)
        return f'JSON object with keys: {", ".join(parts)}'
    return None


def receipt(path, data):
    try:
        text = data.decode()
    except UnicodeDecodeError:
        text = None
    if text is None or any(ch < ' ' and ch not in '\t\n\r' for ch in text[:PREVIEW_CHARS]):
        return f'Saved {len(data)} bytes to {path}'
    lines = text.splitlines()
    summary = [f'Saved {len(data)} bytes ({len(lines)} lines) to {path}']
    if description := shape(text):
        summary.append(description)
    preview = '\n'.join(lines[:PREVIEW_LINES])[:PREVIEW_CHARS]
    if preview and len(text) > len(preview):
        summary.append('Preview:\n' + preview + '\n…')
    elif preview:
        summary.append('Content:\n' + preview)
    return '\n'.join(summary)


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        token = json.loads(CONFIG.read_text())['token']
        output = Path('/workspace/.fen/mcp-output')
        if not os.access('/workspace', os.W_OK):
            output = Path('/tmp/fen-mcp-output')
        Bridge(sys.argv[1], token, output=output).serve(sys.stdin.buffer)
    except (ValueError, OSError, KeyError) as error:
        print('fen MCP: ' + str(error), file=sys.stderr)
        sys.exit(1)
