"""User-owned MCP catalog, using the standard mcpServers JSON shape."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from urllib.parse import urlsplit

NAME = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
RESERVED = {'fen', 'fen_agents', 'playwright', 'openaiDeveloperDocs',
            'airtable', 'fireflies', 'gmail', 'missive', 'slack', 'slack_user'}
LIMIT = 1024 * 1024


def validate(name, entry):
    if (not isinstance(name, str) or not NAME.fullmatch(name) or name in RESERVED
            or re.fullmatch(r'(.+)_[1-9]', name) and name.rsplit('_', 1)[0] in RESERVED):
        raise ValueError('Use a unique MCP name (letters, digits, underscores or hyphens; start with a letter)')
    if not isinstance(entry, dict):
        raise ValueError(f'{name}: expected an MCP configuration object')
    kind = entry.get('type', 'http' if 'url' in entry else 'stdio')
    if kind == 'streamable-http':
        kind = 'http'
    fields = {'type', 'url', 'headers'} if kind == 'http' else {'type', 'command', 'args', 'env'}
    if kind not in ('http', 'stdio') or set(entry) - fields:
        raise ValueError(f'{name}: use an HTTP url/headers or stdio command/args/env configuration')
    result = {**entry, 'type': kind}
    mapping = result.get('headers' if kind == 'http' else 'env', {})
    if not isinstance(mapping, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and '\0' not in k + v for k, v in mapping.items()):
        raise ValueError(f'{name}: headers and env must map strings to strings')
    if kind == 'http':
        url = result.get('url')
        if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError(f'{name}: expected an HTTP(S) URL')
        parts = urlsplit(url)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.fragment or parts.port not in (None, 80, 443)):
            raise ValueError(f'{name}: use an HTTP(S) URL on port 80 or 443 without user information or a fragment')
        reserved_headers = {'host', 'content-length', 'transfer-encoding', 'connection', 'proxy-authorization',
                            'x-agent-key', 'upgrade', 'te', 'trailer', 'keep-alive'}
        for key, value in mapping.items():
            if (not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                    or key.lower() in reserved_headers or any(c in value for c in '\r\n')):
                raise ValueError(f'{name}: invalid or reserved HTTP header')
    else:
        command, args = result.get('command'), result.get('args', [])
        if (not isinstance(command, str) or not command or '\0' in command or not isinstance(args, list)
                or not all(isinstance(arg, str) and '\0' not in arg for arg in args)):
            raise ValueError(f'{name}: expected a command and a list of string arguments')
        if any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) for key in mapping):
            raise ValueError(f'{name}: invalid environment variable name')
    return result


def read(path):
    path = Path(path)
    try:
        with path.open() as stream:
            text = stream.read(LIMIT + 1)
    except FileNotFoundError:
        return {}
    if len(text) > LIMIT:
        raise ValueError('MCP configuration exceeds 1 MiB')
    value = json.loads(text)
    if not isinstance(value, dict) or set(value) != {'mcpServers'} or not isinstance(value['mcpServers'], dict):
        raise ValueError('MCP configuration must contain an mcpServers object')
    return {name: validate(name, entry) for name, entry in value['mcpServers'].items()}


def update(path, name, entry=None):
    """Serialize catalog changes without replacing unrelated definitions."""
    directory = path.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / '.mcp.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        servers = read(path)
        if entry is None:
            if name not in servers:
                raise ValueError(f'No MCP named {name!r} is saved in {path}')
            del servers[name]
        else:
            servers[name] = entry
        content = json.dumps({'mcpServers': servers}, indent=2) + '\n'
        if len(content) > LIMIT:
            raise ValueError('MCP configuration exceeds 1 MiB')
        fd, temporary = tempfile.mkstemp(prefix='.mcp-', dir=directory)
        try:
            with os.fdopen(fd, 'w') as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def add_entry(args, command):
    sources = (args.endpoint is not None, args.url is not None, command is not None)
    if sum(sources) != 1 or command == []:
        raise ValueError('Use fen mcp add --transport http NAME URL, '
                         'fen mcp add NAME --url URL, or fen mcp add NAME -- COMMAND [ARGS...]')
    url = args.url if args.url is not None else args.endpoint
    kind = 'stdio' if command is not None else 'http'
    if args.transport is not None and args.transport != kind:
        raise ValueError('HTTP transport requires a URL; stdio transport requires -- COMMAND [ARGS...]')
    entry = {'type': 'http', 'url': url} if kind == 'http' else {
        'type': 'stdio', 'command': command[0], 'args': command[1:]}
    for values, key, separator in ((args.env, 'env', '='), (args.header, 'headers', ':')):
        if not values:
            continue
        if (key == 'env') != (kind == 'stdio'):
            raise ValueError('--env is for stdio commands; --header is for HTTP endpoints')
        mapping = {}
        for value in values:
            name, found, content = value.partition(separator)
            if not found or not name:
                raise ValueError(f'Expected {"KEY=VALUE" if key == "env" else "NAME:VALUE"}')
            mapping[name.strip()] = content.strip() if key == 'headers' else content
        entry[key] = mapping
    return validate(args.name, entry)


def describe(name, entry):
    print(name)
    print('  Transport: ' + entry['type'])
    if entry['type'] == 'http':
        print('  URL: ' + entry['url'])
    else:
        print('  Command: ' + shlex.join([entry['command'], *entry.get('args', [])]))
    for key in ('env', 'headers'):
        if entry.get(key):
            print('  ' + key.capitalize() + ': ' + ', '.join(name + '=*****' for name in sorted(entry[key])))
    print('  Enable: --add mcp:' + name)


def main(argv, home=None):
    parser = argparse.ArgumentParser(prog='fen mcp', description='Manage MCP definitions in ~/.fen/mcp.json')
    sub = parser.add_subparsers(dest='action', required=True)
    listing = sub.add_parser('list', help='List saved MCP definitions')
    listing.add_argument('--json', action='store_true', help='Output the mcpServers configuration as JSON')
    get = sub.add_parser('get', help='Show an MCP definition')
    get.add_argument('name')
    get.add_argument('--json', action='store_true', help='Output the full entry, including configured credentials')
    add = sub.add_parser('add', help='Register or replace an MCP; enable it with --add mcp:NAME')
    add.add_argument('name')
    add.add_argument('endpoint', nargs='?', metavar='URL', help='HTTP endpoint')
    add.add_argument('-t', '--transport', choices=('http', 'stdio'), help='Infer from URL or command when omitted')
    add.add_argument('--url', metavar='URL', help='Streamable HTTP endpoint (Codex syntax)')
    add.add_argument('-e', '--env', action='append', default=[], metavar='KEY=VALUE')
    add.add_argument('-H', '--header', action='append', default=[], metavar='NAME:VALUE')
    add_json = sub.add_parser('add-json', help='Register an MCP from a Claude-style JSON entry')
    add_json.add_argument('name')
    add_json.add_argument('json', metavar='JSON')
    remove = sub.add_parser('remove', help='Remove a saved definition; running agents keep their current grants')
    remove.add_argument('name')
    command = None
    if argv and argv[0] == 'add' and '--' in argv:
        index = argv.index('--')
        argv, command = argv[:index], argv[index + 1:]
    args = parser.parse_args(argv)
    path = (Path.home() if home is None else Path(home)) / '.fen/mcp.json'
    if args.action in ('list', 'get'):
        servers = read(path)
        if args.action == 'list':
            if args.json:
                print(json.dumps({'mcpServers': servers}, indent=2))
            elif servers:
                for name, entry in sorted(servers.items()):
                    describe(name, entry)
            else:
                print('No saved MCPs. Add one with fen mcp add.')
        else:
            if args.name not in servers:
                raise ValueError(f'No MCP named {args.name!r} is saved in {path}')
            if args.json:
                print(json.dumps(servers[args.name], indent=2))
            else:
                describe(args.name, servers[args.name])
        return 0
    if args.action == 'remove':
        update(path, args.name)
        print(f'Removed {args.name} from {path}')
        return 0
    entry = (validate(args.name, json.loads(args.json)) if args.action == 'add-json'
             else add_entry(args, command))
    update(path, args.name, entry)
    print(f'Saved {args.name} in {path}; enable with --add mcp:{args.name}')
    return 0


if __name__ == '__main__':
    # Internal reader invoked as the operator by the privileged controller.
    try:
        print(json.dumps(read(sys.argv[1])))
    except (ValueError, OSError):
        print('Cannot read MCP catalog; check ~/.fen/mcp.json and its permissions', file=sys.stderr)
        sys.exit(1)
