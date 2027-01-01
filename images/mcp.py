"""Stable MCP discovery/call tools for providers granted during a conversation."""
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import signal
import socket
import sys
import uuid

LIMIT = 32 * 1024 * 1024
TOOLS = [
    {"name": "list_tools", "description":
     "Discover the current Fen MCP grants. Without server, list enabled providers. "
     "With server, list its tools and their schemas. Use this after the operator adds an MCP to this running session.",
     "inputSchema": {"type": "object", "properties": {
         "server": {"type": "string"}, "cursor": {"type": "string"}}, "additionalProperties": False}},
    {"name": "call_tool", "description":
     "Call a tool from a currently granted Fen MCP provider, including providers added during this session. "
     "Use list_tools first to discover the tool's schema.",
     "inputSchema": {"type": "object", "properties": {
         "server": {"type": "string"}, "name": {"type": "string"}, "arguments": {"type": "object"}},
         "required": ["server", "name", "arguments"], "additionalProperties": False}},
]
# Offered only to runs with an approver (fen run --approver), which decides and keeps the schedule.
SCHEDULE = {
    "name": "schedule", "description":
    "Propose a task for an agent to run later, once or repeating. A person must approve it, so this call can wait "
    "up to an hour; if they decline or don't answer, nothing is scheduled. The later run may start without this "
    "conversation, so write prompt as complete instructions: what to do, where things are, what to report. "
    "Give either at, or every with time and timezone; add until or times to a repeating task that should stop.",
    "inputSchema": {"type": "object", "properties": {
        "prompt": {"type": "string", "description": "Self-contained instructions for the later run."},
        "at": {"type": "string", "description": "One run: ISO 8601 date-time with a UTC offset, e.g. 2026-12-22T15:00:00+00:00."},
        "every": {"type": "string", "enum": ["daily", "weekdays", "weekly"], "description": "Repeating runs, instead of at."},
        "time": {"type": "string", "description": "With every: local time as HH:MM, 24-hour."},
        "weekday": {"type": "string", "enum": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
                    "description": "With every=weekly."},
        "timezone": {"type": "string", "description": "With every: IANA time zone, e.g. Europe/London."},
        "until": {"type": "string", "description": "With every, optional: the last date to run, YYYY-MM-DD in timezone (inclusive). "
                  "The task then ends by itself; without until or times it repeats until a person cancels it."},
        "times": {"type": "integer", "minimum": 1, "maximum": 366,
                  "description": "With every, optional, instead of until: how many runs in all, counting from the first."}},
        "required": ["prompt"], "additionalProperties": False}}
MANAGER_TOOLS = [
    {'name': 'read', 'description': 'Read an agent terminal. Omit run_id to list agents for this operator.',
     'inputSchema': {'type': 'object', 'properties': {
         'run_id': {'type': 'string'}, 'lines': {'type': 'integer', 'minimum': 1, 'maximum': 10000}},
         'additionalProperties': False}},
    {'name': 'write', 'description': 'Paste literal text into an agent terminal and submit Enter. '
     'Confirms terminal delivery, not task completion; read before retrying uncertain delivery.',
     'inputSchema': {'type': 'object', 'properties': {'run_id': {'type': 'string'}, 'text': {'type': 'string'}},
                     'required': ['run_id', 'text'], 'additionalProperties': False}},
]


class ManagerBridge:
    def __init__(self, request=None):
        source = Path(__file__).with_name('fen-client.py')
        self.request = request or runpy.run_path(str(source if source.exists() else '/usr/local/bin/fen'))['request']

    def handle(self, request):
        method, params = request.get('method'), request.get('params', {})
        if method == 'initialize':
            return {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'fen_agents', 'version': '1'}}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            return {'tools': MANAGER_TOOLS}
        if method != 'tools/call' or not isinstance(params, dict) or params.get('name') not in ('read', 'write'):
            raise ValueError('Manager tools are limited to read and write')
        args = params.get('arguments', {})
        fields = {'run_id', 'lines'} if params['name'] == 'read' else {'run_id', 'text'}
        if not isinstance(args, dict) or set(args) - fields:
            raise ValueError('Invalid manager tool arguments')
        value = self.request({'action': params['name'], **args})
        return {'content': [{'type': 'text', 'text': value if isinstance(value, str) else json.dumps(value)}]}

    def close(self):
        pass


class Bridge:
    def __init__(self, config=Path('/run/fen/client.json'), host='gateway', port=8081,
                 approval=Path('/run/fen-approval/fen.sock')):
        self.config, self.host, self.port, self.approval = Path(config), host, port, Path(approval)
        self.sessions = {}
        self.processes = {}
        self.file_bridges = {}

    def close(self):
        for process in self.processes.values():
            process.close()
        self.processes.clear()
        for bridge in self.file_bridges.values():
            bridge.close()
        self.file_bridges.clear()

    def exchange(self, server, method, params, config, notification=False):
        if server in config.get('servers', {}):
            if server not in self.processes:
                Session = runpy.run_path(str(Path(__file__).with_name('mcp_stdio.py')))['Session']
                self.processes[server] = Session(self.config, server)
            return self.processes[server].exchange(method, params, notification)
        ident = uuid.uuid4().hex
        message = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if not notification:
            message['id'] = ident
        # Live grants need the same path restrictions, binary conversion and
        # response size limit as the dedicated Slack user bridge.
        if re.fullmatch(r'slack_user(?:_[1-9])?', server):
            if server not in self.file_bridges:
                adapter = runpy.run_path(str(Path(__file__).with_name('mcp_http.py')))['Bridge']
                output = Path('/workspace/.fen/mcp-output') if os.access('/workspace', os.W_OK) else Path('/tmp/fen-mcp-output')
                self.file_bridges[server] = adapter(server, config['token'], self.host, self.port, output=output)
            bridge = self.file_bridges[server]
            bridge.token = config['token']
            replies = []
            bridge.write = replies.append
            bridge.handle(message)
            if notification:
                return {}
            reply = next((r for r in replies if r.get('id') == ident), None)
            if not reply or 'error' in reply:
                self.sessions.pop(server, None)
                raise ValueError('Missing Slack MCP response' if not reply else reply['error']['message'])
            self.sessions[server] = (bridge.session, bridge.protocol)
            return reply['result']
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                   'X-Agent-Key': config['token']}
        session, version = self.sessions.get(server, (None, None))
        if session:
            headers['Mcp-Session-Id'] = session
        if version:
            headers['MCP-Protocol-Version'] = version
        connection = http.client.HTTPConnection(self.host, self.port, timeout=120)
        try:
            connection.request('POST', '/mcp/' + server, json.dumps(message).encode(), headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                self.sessions.pop(server, None)
                raise ValueError(f'{server}: MCP request failed (HTTP {response.status})')
            if notification:
                return {}
            session = response.getheader('Mcp-Session-Id') or session
            if 'text/event-stream' in response.getheader('Content-Type', ''):
                size, data = 0, []
                while True:
                    line = response.readline(LIMIT - size + 1)
                    size += len(line)
                    if size > LIMIT:
                        raise ValueError('MCP response exceeds 32 MiB')
                    if not line:
                        raise ValueError('MCP stream ended without a response')
                    if line.strip() == b'' and data:
                        value = json.loads(b'\n'.join(data))
                        data = []
                        if value.get('id') == ident:
                            break
                    elif line.startswith(b'data:'):
                        data.append(line[5:].lstrip(b' ').rstrip(b'\r\n'))
            else:
                data = response.read(LIMIT + 1)
                if len(data) > LIMIT:
                    raise ValueError('MCP response exceeds 32 MiB')
                value = json.loads(data)
            if value.get('id') != ident:
                raise ValueError('Unexpected MCP response ID')
            if 'error' in value:
                raise ValueError(str(value['error'].get('message', 'MCP request failed')))
            result = value['result']
            self.sessions[server] = (session, result.get('protocolVersion', version))
            return result
        finally:
            connection.close()

    def remote(self, server, method, params, config):
        if not isinstance(server, str) or server not in config['mcps']:
            raise ValueError('MCP is not granted; use list_tools to see current grants')
        # Never permit a path supplied by the caller, even with a malformed config.
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', server):
            raise ValueError('Invalid MCP name')
        if server not in self.sessions:
            result = self.exchange(server, 'initialize', {
                'protocolVersion': '2025-03-26', 'capabilities': {},
                'clientInfo': {'name': 'fen-live-capabilities', 'version': '1'}}, config)
            self.exchange(server, 'notifications/initialized', {}, config, notification=True)
            if server in self.processes:
                self.sessions[server] = (None, result.get('protocolVersion'))
        return self.exchange(server, method, params, config)

    def schedule(self, arguments):
        """Ask the run's approver to schedule a later run, over the socket the permission hook uses.

        Fen keeps no schedule: an approver that takes one on answers allow with the saved schedule as
        updatedInput. A bare allow comes from an approver without scheduling, so it is not a success.
        """
        request = {'tool_name': 'mcp__fen__schedule', 'tool_input': arguments, 'mcp_server': 'fen',
                   'permission_mode': 'schedule'}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3700)
            connection.connect(str(self.approval))
            with connection.makefile('rwb') as stream:
                stream.write(json.dumps(request).encode() + b'\n')
                stream.flush()
                response = json.loads(stream.readline(4 * 1024 * 1024))
        if not response.get('ok'):
            raise ValueError('Not scheduled: ' + str(response.get('error', 'the approver gave no decision')))
        decision = response['result']
        if decision.get('behavior') != 'allow':
            raise ValueError('Not scheduled: ' + (decision.get('message') or 'declined'))
        if not isinstance(decision.get('updatedInput'), dict):
            raise ValueError("Not scheduled: this run's approver does not keep schedules")
        return {'content': [{'type': 'text', 'text': 'Scheduled: ' + json.dumps(decision['updatedInput'])}]}

    def handle(self, request):
        method, params = request.get('method'), request.get('params', {})
        if not isinstance(params, dict):
            raise ValueError('Expected an object for params')
        if method == 'initialize':
            return {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'fen', 'version': '1'}}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            return {'tools': TOOLS + [SCHEDULE] if self.approval.exists() else TOOLS}
        if method != 'tools/call':
            raise ValueError('Unsupported method')
        config = json.loads(self.config.read_text())
        for name, process in list(self.processes.items()):
            if (process.closed.is_set() or name not in config['mcps']
                    or config.get('servers', {}).get(name) != process.entry):
                process.close()
                del self.processes[name]
                self.sessions.pop(name, None)
        self.sessions = {name: value for name, value in self.sessions.items() if name in config['mcps']}
        for name in list(self.file_bridges):
            if name not in config['mcps']:
                self.file_bridges.pop(name).close()
        args = params.get('arguments', {})
        if not isinstance(args, dict):
            raise ValueError('Expected an arguments object')
        if params.get('name') == 'list_tools':
            server = args.get('server')
            value = {'servers': config['mcps']} if server is None else self.remote(
                server, 'tools/list', {k: args[k] for k in ('cursor',) if k in args}, config)
            return {'content': [{'type': 'text', 'text': json.dumps(value)}]}
        if params.get('name') == 'schedule' and self.approval.exists():
            return self.schedule(args)
        if params.get('name') == 'call_tool':
            if not isinstance(args.get('name'), str) or not isinstance(args.get('arguments'), dict):
                raise ValueError('Expected a tool name and arguments object')
            return self.remote(args.get('server'), 'tools/call',
                               {'name': args['name'], 'arguments': args['arguments']}, config)
        raise ValueError('Unknown tool')


def main():
    bridge = ManagerBridge() if sys.argv[1:] == ['--manage'] else Bridge()
    try:
        serve(bridge)
    finally:
        bridge.close()


def serve(bridge):
    while line := sys.stdin.buffer.readline(LIMIT + 1):
        if len(line) > LIMIT:
            raise ValueError('MCP input exceeds 32 MiB')
        request = json.loads(line)
        if 'id' not in request:
            continue
        response = {'jsonrpc': '2.0', 'id': request['id']}
        try:
            response['result'] = bridge.handle(request)
        except (ValueError, OSError, KeyError, TypeError, http.client.HTTPException) as error:
            if request.get('method') == 'tools/call':
                response['result'] = {'isError': True, 'content': [{'type': 'text', 'text': str(error)}]}
            else:
                response['error'] = {'code': -32602, 'message': str(error)}
        print(json.dumps(response), flush=True)


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    main()
