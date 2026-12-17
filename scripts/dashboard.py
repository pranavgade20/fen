"""Read-only terminal dashboard and bounded gateway event reader."""
from collections import OrderedDict
import curses
import json
import os
from pathlib import Path
import queue
import runpy
import stat
import subprocess
import threading
import time
import unicodedata
import textwrap

MAX_FLOWS = 1000
READ_BYTES = 4 * 1024 * 1024
MAX_LINE = 256 * 1024
FINAL = {"complete", "denied", "terminated", "error", "websocket_end", "tunnel_end"}
LLM = runpy.run_path(str(Path(__file__).parents[1] / 'gateway/llm.py'))
DETAIL_LIMIT = 32 * 1024 * 1024


def clean(value, limit=8192):
    """Treat event strings as text, never as terminal escape sequences."""
    return "".join(c if unicodedata.category(c)[0] != "C" else "?"
                   for c in str(value or "")[:limit])


class EventTail:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.positions = {}
        self.skipped = 0

    def poll(self):
        paths = sorted(self.directory.glob("????-??-??.jsonl"))[-2:]
        self.positions = {p: v for p, v in self.positions.items() if p in paths}
        budget = READ_BYTES
        for path in paths:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Audit log is not a regular file")
                identity = (info.st_dev, info.st_ino)
                previous, offset, discard = self.positions.get(path, (None, 0, False))
                if previous != identity or info.st_size < offset:
                    offset = max(0, info.st_size - READ_BYTES // 2)
                    discard = offset > 0
                stream.seek(offset)
                while budget > 0:
                    start = stream.tell()
                    line = stream.readline(min(MAX_LINE + 1, budget))
                    if not line:
                        break
                    budget -= len(line)
                    if discard:
                        discard = not line.endswith(b"\n")
                        continue
                    if len(line) > MAX_LINE:
                        self.skipped += 1
                        discard = not line.endswith(b"\n")
                        continue
                    if not line.endswith(b"\n"):
                        stream.seek(start)  # retry an in-progress append next time
                        break
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValueError("Expected object")
                    except (ValueError, UnicodeError):
                        self.skipped += 1
                        continue
                    yield event
                self.positions[path] = (identity, stream.tell(), discard)


class Flows:
    def __init__(self, limit=MAX_FLOWS):
        self.limit = limit
        self.rows = OrderedDict()

    def add(self, event):
        kind, flow_id, timestamp = event.get("event"), event.get("flow_id"), event.get("time")
        if (not isinstance(kind, str) or kind not in {"request", "connect", "response_headers", "llm_start", "llm_update", *FINAL}
                or not isinstance(flow_id, str) or not isinstance(timestamp, (int, float))
                or not 0 <= timestamp <= 32503680000):
            return
        if kind in ('llm_start', 'llm_update'):
            flow_id = event.get('call_id', flow_id)
            if not isinstance(flow_id, str):
                return
        if flow_id not in self.rows:
            self.rows[flow_id] = {"flow_id": clean(flow_id, 128), "time": timestamp, "state": "pending",
                                  "lane": "network", "method": "?", "url": "(request outside retained log window)"}
        row = self.rows[flow_id]
        if kind in ('request', 'llm_start', 'llm_update'):
            # Older logs have no explicit classification. Apply the same exact
            # route allowlist, never the broad provider/inference lane.
            row['llm'] = event.get('llm') if 'llm' in event else (
                LLM['protocol'](event.get('method'), event.get('url', '')) if event.get('method') == 'POST' else None)
            if event.get('transport') == 'websocket':
                row['transport'] = 'websocket'
            if isinstance(event.get('model'), str):
                row['model'] = clean(event['model'], 256)
            if isinstance(event.get('usage'), dict):
                row['usage'] = LLM['token_usage'](event['usage'])
            if kind == 'llm_update' and row['method'] == '?':
                row.update(method=clean(event.get('method'), 16), lane='inference')
            if event.get('result') in ('complete', 'incomplete', 'interrupted', 'terminated', 'error'):
                row.update(state=event['result'], ended=timestamp)
        for key in ("run_id", "tool", "role", "source", "url", "route", "reason"):
            if event.get(key) is not None:
                row[key] = clean(event[key])
        if kind in ("request", "llm_start"):
            row.update(time=timestamp, method=clean(event.get("method"), 16),
                       lane=event.get("lane") if event.get("lane") in ("network", "inference", "mcp") else "network")
        elif kind == "connect":
            row.update(method="CONNECT", url=clean(event.get("host")) + ":" + clean(event.get("port")))
            if event.get("lane") == "ssh":
                row.update(time=timestamp, lane="ssh")
        if type(event.get("status")) is int:
            row["status"] = event["status"]
        if kind in ("request", "response_headers"):
            headers = event.get("headers", [])
            if isinstance(headers, list):
                row["request_headers" if kind == "request" else "response_headers"] = [
                    [clean(pair[0], 256), clean(pair[1], 2048)] for pair in headers[:100]
                    if isinstance(pair, list) and len(pair) == 2]
        if kind == "response_headers":
            row["headers_time"] = timestamp
            if row["state"] == "pending":
                row["state"] = "streaming"
        if kind in FINAL:
            # A policy rejection can be followed by an HTTP completion event.
            if row["state"] not in ("denied", "terminated", "error"):
                row["state"] = kind
            row["ended"] = timestamp
        while len(self.rows) > self.limit:
            self.rows.popitem(last=False)

    def snapshot(self):
        # Successful TLS setup is not a second HTTP request. Show rejected
        # CONNECTs, which otherwise have no inner HTTP request to display,
        # and SSH tunnels, whose bytes are never inspected.
        return [row.copy() for row in reversed(self.rows.values())
                if row["method"] != "CONNECT" or row["lane"] == "ssh" or row["state"] in ("denied", "terminated", "error")]


def load_detail(state, call_id):
    if not isinstance(call_id, str) or not LLM['CALL_ID'].fullmatch(call_id):
        return {'error': 'Invalid call ID'}
    try:
        directory = os.open(Path(state) / 'events/llm', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(call_id + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > DETAIL_LIMIT:
                raise ValueError('Invalid call capture file')
            raw = source.read(DETAIL_LIMIT + 1)
            if len(raw) > DETAIL_LIMIT:
                raise ValueError('Call capture is too large')
            payload = LLM['json_object'](raw)
            if not isinstance(payload, dict) or payload.get('call_id') != call_id:
                raise ValueError('Invalid call capture')
        return {'call_id': call_id, 'payload': payload}
    except FileNotFoundError:
        return {'call_id': call_id, 'error': 'Payload unavailable. Capture begins after the gateway is updated.'}
    except (OSError, ValueError) as error:
        return {'call_id': call_id, 'error': 'Cannot read call capture: ' + clean(error)}


def stream(state, output, control=None):
    """Privileged, read-only collector. No Docker access or terminal handling."""
    state = Path(state)
    tail, flows = EventTail(state / "events"), Flows()
    selected, pending = None, b''
    if control is not None:
        os.set_blocking(control.fileno(), False)
    while True:
        try:
            if control is not None:
                try:
                    incoming = os.read(control.fileno(), 4096)
                except BlockingIOError:
                    incoming = b''
                pending += incoming
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    query = LLM['json_object'](line)
                    if query is not None:
                        candidate = query.get('call_id')
                        selected = candidate if isinstance(candidate, str) and LLM['CALL_ID'].fullmatch(candidate) else None
                if len(pending) > 1024:
                    pending = b''
            for event in tail.poll():
                flows.add(event)
            registry = state / "registry.json"
            records = json.loads(registry.read_text()) if registry.exists() else {}
            agents = [{k: r.get(k) for k in ("run_id", "tool", "manager", "workspace", "started", "backend")}
                      for r in records.values()]
            snapshot = {"time": time.time(), "agents": agents, "flows": flows.snapshot(), "skipped": tail.skipped}
            if selected:
                snapshot['detail'] = load_detail(state, selected)
        except (OSError, ValueError, TypeError, AttributeError) as error:
            snapshot = {"error": "Cannot read Fen state: " + clean(error)}
        output.write(json.dumps(snapshot, allow_nan=False) + "\n")
        output.flush()
        time.sleep(1)


class Feed:
    def __init__(self, command):
        self.command = command
        self.latest = queue.Queue(maxsize=1)
        self.selection = None

    def select(self, call_id):
        if call_id != self.selection:
            try:
                self.process.stdin.write(json.dumps({'call_id': call_id}) + '\n')
                self.process.stdin.flush()
                self.selection = call_id
            except (BrokenPipeError, OSError):
                pass

    def publish(self, value):
        try:
            self.latest.get_nowait()
        except queue.Empty:
            pass
        self.latest.put_nowait(value)

    def receive(self):
        try:
            for line in self.process.stdout:
                self.publish(json.loads(line))
            message = self.process.stderr.read().strip()
            self.publish({"error": message or "Dashboard collector stopped"})
        except (OSError, ValueError) as error:
            self.publish({"error": str(error)})

    def __enter__(self):
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, bufsize=1)
        self.thread = threading.Thread(target=self.receive, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.process.wait()
        self.thread.join(timeout=2)
        self.process.stdout.close()
        self.process.stderr.close()
        self.process.stdin.close()


def elapsed(seconds):
    seconds = max(0, seconds)
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m{int(seconds % 60):02}s"
    return f"{int(seconds // 3600)}h{int(seconds % 3600 // 60):02}m"


def flow_status(row):
    status = str(row.get("status", ""))
    return (status + " " + row["state"]).strip()


def token_counts(row):
    usage = row.get('usage', {})
    return str(usage.get('input_tokens', usage.get('prompt_tokens', '?'))) + '/' + str(
        usage.get('output_tokens', usage.get('completion_tokens', '?')))


def clip(text, width):
    result, used = [], 0
    for char in clean(text):
        size = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used + size > width:
            break
        result.append(char)
        used += size
    return "".join(result)


class Dashboard:
    def __init__(self):
        self.snapshot = {"agents": [], "flows": []}
        self.error = "Connecting to Fen..."
        self.tab = 0
        self.filter = None
        self.selected = None
        self.detail = None
        self.detail_offset = 0
        self.detail_view = 'response'
        self.detail_cache = None

    def update(self, value):
        self.error = clean(value.get("error", ""))
        if not self.error:
            self.snapshot = value

    def rows(self):
        if self.tab == 0:
            return sorted(self.snapshot["agents"], key=lambda r: r["run_id"])
        return [row for row in self.snapshot["flows"]
                if (bool(row.get('llm')) if self.tab == 1 else row.get('transport') != 'websocket')
                and (self.filter is None or row.get("run_id") == self.filter)]

    def row_id(self, row):
        return row["run_id" if self.tab == 0 else "flow_id"]

    def selection(self, rows):
        return next((i for i, row in enumerate(rows) if self.row_id(row) == self.selected), 0)

    def key(self, key, page=10):
        if key in (ord("q"), 3):
            return False
        if key in (ord("1"), ord("2"), ord("3"), 9, curses.KEY_BTAB, curses.KEY_LEFT, curses.KEY_RIGHT):
            if key in (ord("1"), ord("2"), ord("3")):
                self.tab = key - ord("1")
            else:
                self.tab = (self.tab + (-1 if key in (curses.KEY_BTAB, curses.KEY_LEFT) else 1)) % 3
            self.selected = self.detail = None
        elif key == ord("a"):
            self.filter = self.selected = self.detail = None
        elif key in (27, curses.KEY_BACKSPACE):
            self.detail = None
        elif self.detail and key in (ord('r'), ord('o')):
            self.detail_view = 'request' if key == ord('r') else 'response'
            self.detail_offset = 0
        elif key in (10, 13, curses.KEY_ENTER):
            rows = self.rows()
            if rows:
                row = rows[self.selection(rows)]
                if self.tab == 0:
                    self.filter, self.tab, self.selected = row["run_id"], 1, None
                else:
                    self.detail, self.detail_offset = row["flow_id"], 0
                    self.detail_view = 'response'
        else:
            moves = {curses.KEY_DOWN: 1, ord("j"): 1, curses.KEY_UP: -1, ord("k"): -1,
                     curses.KEY_NPAGE: page, curses.KEY_PPAGE: -page,
                     curses.KEY_HOME: -MAX_FLOWS, curses.KEY_END: MAX_FLOWS}
            if key in moves:
                if self.detail:
                    self.detail_offset = max(0, self.detail_offset + moves[key])
                else:
                    rows = self.rows()
                    if rows:
                        index = max(0, min(len(rows) - 1, self.selection(rows) + moves[key]))
                        self.selected = self.row_id(rows[index]) if index else None
        return True

    def details(self, row, width):
        lines = []
        for label, value in [("Request", row.get("method", "") + " " + row.get("url", "")),
                             ("Run", row.get("run_id") or "Shared service / unknown"),
                             ("Source", f"{row.get('tool', '')} {row.get('role', '')} {row.get('source', '')}"),
                             ("Status", flow_status(row)), ("Lane", row.get("lane")),
                             ("Model", row.get('model')), ("Tokens (input/output)", token_counts(row) if row.get('llm') else None),
                             ("Started (UTC)", time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(row["time"]))),
                             ("Duration", elapsed(row.get("ended", time.time()) - row["time"])),
                             ("Route", row.get("route")), ("Reason", row.get("reason"))]:
            if value:
                lines.extend(textwrap.wrap(label + ": " + clean(value), width=max(10, width)))
        if row.get('llm'):
            detail = self.snapshot.get('detail', {})
            if detail.get('call_id') != row['flow_id']:
                return lines + ['', 'Loading call payload...']
            if detail.get('error'):
                return lines + ['', clean(detail['error'])]
            payload = detail['payload']
            lines.extend(['', 'REQUEST PAYLOAD' if self.detail_view == 'request' else 'SERVER OUTPUT'])
            if self.detail_view == 'request':
                content = payload.get('request')
                content = json.dumps(content, indent=2, ensure_ascii=False) if not isinstance(content, str) else content
            else:
                sections = []
                for part in payload.get('output', []):
                    sections.append('[' + clean(part.get('type')) + (' ' + clean(part['name']) if part.get('name') else '') + ']\n' + part.get('text', ''))
                content = '\n\n'.join(sections) or payload.get('response_preview') or '(No generated output captured yet.)'
                if payload.get('error'):
                    content += '\n\nServer error: ' + str(payload['error'])
                content += '\n\nSERVER TOKEN USAGE\n' + (json.dumps(payload.get('usage'), indent=2) if payload.get('usage') else 'Not reported by the server.')
            for line in content.splitlines():
                lines.extend(textwrap.wrap(clean(line, DETAIL_LIMIT), width=max(10, width)) or [''])
            if self.detail_view == 'request':
                lines.extend(['', 'REQUEST HEADERS'])
                for key, value in row.get('request_headers', []):
                    lines.extend(textwrap.wrap(key + ': ' + value, width=max(10, width)))
            lines.extend([''] + [clean(note) for note in payload.get('notes', [])])
            return lines
        for name in ("request_headers", "response_headers"):
            lines.extend(["", name.replace("_", " ").title()])
            for key, value in row.get(name, []):
                lines.extend(textwrap.wrap(key + ": " + value, width=max(10, width)))
        lines.extend(["", "Network metadata. Model payloads are available in LLM Calls."])
        return lines

    def draw(self, screen):
        screen.erase()
        height, width = screen.getmaxyx()
        accent = curses.color_pair(1) if curses.has_colors() else curses.A_REVERSE

        def put(y, text, style=0):
            if 0 <= y < height:
                try:
                    screen.addstr(y, 0, clip(text, max(0, width - 1)), style)
                except curses.error:
                    pass  # terminal can resize between getmaxyx and addstr

        if height < 10 or width < 50:
            put(0, "Fen dashboard: enlarge terminal (50x10). q quit")
            screen.refresh()
            return
        now = time.time()
        put(0, " FEN DASHBOARD".ljust(max(15, width - 21)) + time.strftime("%H:%M:%S UTC", time.gmtime(now)), accent)
        tabs = ["1 Summary", "2 LLM Calls", "3 Network"]
        put(height - 2, " " + "   ".join("[" + tab + "]" if i == self.tab else " " + tab + " "
                                        for i, tab in enumerate(tabs)), accent)
        put(height - 1, " Tab/1-3 tabs  Up/Down scroll  Enter details  a all agents  q quit", curses.A_DIM)
        if self.error:
            put(1, " " + self.error, curses.A_BOLD)
        else:
            age = max(0, now - self.snapshot.get("time", now))
            suffix = f"  STALE ({elapsed(age)})" if age > 5 else ""
            put(1, " " + ("All agents" if self.filter is None or self.tab == 0 else "Agent " + self.filter)
                + f"  |  Latest {len(self.snapshot['flows'])} retained requests" + suffix)
        if self.detail:
            row = next((r for r in self.snapshot["flows"] if r["flow_id"] == self.detail), None)
            payload = self.snapshot.get('detail', {})
            cache_key = (self.detail, self.detail_view, width, payload.get('payload', {}).get('updated'),
                         payload.get('call_id'), payload.get('error'), int(now))
            if self.detail_cache is None or self.detail_cache[0] != cache_key:
                self.detail_cache = (cache_key, self.details(row, width - 2) if row else ['Request has left the retained window.'])
            lines = self.detail_cache[1]
            put(3, " LLM CALL  r request  o output  Esc back" if row and row.get('llm') else " REQUEST DETAILS  (Esc to return)", curses.A_BOLD)
            self.detail_offset = min(self.detail_offset, max(0, len(lines) - (height - 7)))
            for y, line in enumerate(lines[self.detail_offset:self.detail_offset + height - 7], 4):
                put(y, " " + line)
        else:
            flows = self.snapshot["flows"]
            id_width = 25 if width >= 120 else 8
            status_width = 15 if width >= 100 else 12
            if self.tab == 0:
                failures = sum(r["state"] in ("denied", "terminated", "error") or r.get("status", 0) >= 400 for r in flows)
                put(3, f" {len(self.snapshot['agents'])} registered agents   "
                    f"{sum(bool(r.get('llm')) for r in flows)} LLM calls   {failures} failed/denied")
                put(4, " Counts cover the retained window. Enter an agent to filter its calls.", curses.A_DIM)
                header = f" {'RUN ID':{id_width}}  TOOL    ROLE     AGE     WORKSPACE"
            else:
                put(3, " Model calls only | tokens = input/output | Enter to inspect request and output" if self.tab == 1
                    else " All HTTP(S), inference, MCP and denied connections | metadata only", curses.A_DIM)
                header = (f" UTC       {'SOURCE':{id_width}}  {'STATUS':{status_width}} {'TOKENS':13} MODEL / ENDPOINT" if self.tab == 1
                          else f" UTC       {'SOURCE':{id_width}}  {'STATUS':{status_width}} DURATION METHOD  URL")
            put(5, header, curses.A_BOLD)
            rows = self.rows()
            selected = self.selection(rows)
            count = max(1, height - 9)
            start = max(0, selected - count + 1)
            for y, row in enumerate(rows[start:start + count], 6):
                if self.tab == 0:
                    text = (f" {clean(row['run_id'])[-id_width:]:{id_width}}  {clean(row.get('tool')):7} "
                            f"{'manager' if row.get('manager') else 'worker':8} "
                            f"{elapsed(now - row.get('started', now)):7} {clean(row.get('workspace'))}")
                else:
                    at = time.strftime("%H:%M:%S", time.gmtime(row["time"]))
                    source = row.get("run_id") or row.get("role") or "unknown"
                    duration = elapsed(row.get("ended", now) - row["time"])
                    prefix = f" {at}  {source[-id_width:]:{id_width}}  {flow_status(row):{status_width}.{status_width}} "
                    text = prefix + (f"{token_counts(row):13.13} {row.get('model', '?')}  {row['url']}" if self.tab == 1
                                     else f"{duration:8} {row['method']:7.7} {row['url']}")
                put(y, text, curses.A_REVERSE if y - 6 + start == selected else 0)
            if not rows:
                put(7, " No registered agents." if self.tab == 0 else " No matching requests in the retained logs.")
            put(height - 3, f" {selected + 1 if rows else 0}/{len(rows)}"
                + (f"  |  {self.snapshot.get('skipped')} malformed/oversized log records skipped" if self.snapshot.get("skipped") else ""), curses.A_DIM)
        screen.refresh()


def run(command):
    def loop(screen, feed):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            curses.start_color()
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_GREEN)
        screen.timeout(100)
        dashboard = Dashboard()
        while True:
            try:
                dashboard.update(feed.latest.get_nowait())
            except queue.Empty:
                pass
            dashboard.draw(screen)
            if not dashboard.key(screen.getch(), max(1, screen.getmaxyx()[0] - 9)):
                return 0
            feed.select(dashboard.detail)

    with Feed(command) as feed:
        try:
            return curses.wrapper(loop, feed)
        except curses.error as error:
            raise ValueError("Cannot initialize dashboard terminal; check TERM and use ssh -t") from error
