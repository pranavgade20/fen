"""Run user-configured stdio MCPs inside the agent, while their grant exists."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid

LIMIT = 32 * 1024 * 1024
CONFIG = Path('/run/fen/client.json')


def definition(config, name):
    value = json.loads(Path(config).read_text())
    if name not in value.get('mcps', []) or name not in value.get('servers', {}):
        raise ValueError('MCP is not granted')
    return value['servers'][name]


def launch(entry, **kwargs):
    return subprocess.Popen([entry['command'], *entry.get('args', [])],
                            env={**os.environ, **entry.get('env', {})}, start_new_session=True, **kwargs)


def stop(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    # Also stop children if the direct parent exited first.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


class Session:
    """Small MCP client for discovery/calls through the stable Fen bridge."""
    def __init__(self, config, name, timeout=120):
        self.config, self.name, self.timeout = Path(config), name, timeout
        self.entry = definition(config, name)
        self.closed = threading.Event()
        self.close_lock = threading.Lock()
        self.deadline = None
        self.messages = queue.Queue(maxsize=16)
        self.process = launch(self.entry, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.watcher = threading.Thread(target=self.watch, daemon=True)
        self.reader.start()
        self.watcher.start()

    def read(self):
        try:
            while not self.closed.is_set():
                line = self.process.stdout.readline(LIMIT + 1)
                if not line or len(line) > LIMIT:
                    break
                value = json.loads(line)
                if not isinstance(value, dict):
                    break
                while not self.closed.is_set():
                    try:
                        self.messages.put(value, timeout=0.1)
                        break
                    except queue.Full:
                        pass
        except (ValueError, OSError):
            pass
        finally:
            self.close()
            self.process.stdout.close()

    def watch(self):
        while not self.closed.wait(0.1):
            try:
                if (definition(self.config, self.name) != self.entry or self.process.poll() is not None
                        or (self.deadline is not None and time.monotonic() >= self.deadline)):
                    break
            except (ValueError, OSError, KeyError):
                break
        self.close()

    def close(self):
        with self.close_lock:
            if self.closed.is_set():
                return
            self.closed.set()
            # Callers must wait for a watcher already stopping the process;
            # daemon threads alone cannot finish cleanup after bridge exit.
            stop(self.process)
            self.process.stdin.close()

    def send(self, message):
        data = json.dumps(message).encode() + b'\n'
        if len(data) > LIMIT:
            raise ValueError('MCP request exceeds 32 MiB')
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def exchange(self, method, params, notification=False):
        if self.closed.is_set() or definition(self.config, self.name) != self.entry:
            self.close()
            raise ValueError('MCP stopped or its grant changed')
        self.deadline = time.monotonic() + self.timeout
        ident = uuid.uuid4().hex
        message = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if not notification:
            message['id'] = ident
        try:
            self.send(message)
            if notification:
                return {}
            while not self.closed.is_set():
                try:
                    value = self.messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                if 'method' in value:
                    if 'id' in value:
                        # This discovery client advertises no sampling/roots capabilities.
                        self.send({'jsonrpc': '2.0', 'id': value['id'],
                                   'error': {'code': -32601, 'message': 'Client method unavailable'}})
                    continue
                if value.get('id') == ident:
                    if 'error' in value:
                        raise ValueError(str(value['error'].get('message', 'MCP request failed')))
                    return value['result']
            raise ValueError('MCP stopped, timed out, or its grant changed')
        except (BrokenPipeError, OSError):
            self.close()
            raise ValueError('MCP process disconnected') from None
        finally:
            self.deadline = None


def native(name, config=CONFIG):
    # Pass native MCP streams through unchanged, including server-initiated
    # requests. The stable bridge above only needs discovery/tool calls.
    entry = definition(config, name)
    process = launch(entry)
    try:
        while True:
            try:
                return process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                if definition(config, name) != entry:
                    raise ValueError('MCP grant changed')
    finally:
        stop(process)


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    try:
        sys.exit(native(sys.argv[1]))
    except (ValueError, OSError) as error:
        print('fen MCP: ' + str(error), file=sys.stderr)
        sys.exit(1)
