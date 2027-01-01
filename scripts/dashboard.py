"""Read-only terminal dashboard and bounded gateway event reader."""
from collections import OrderedDict
import curses
import json
import os
from pathlib import Path
import queue
import runpy
import sqlite3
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
    text = str(value or "")[:limit]
    if text.isprintable():
        return text
    return "".join(c if unicodedata.category(c)[0] != "C" else "?" for c in text)


class EventTail:
    def __init__(self, directory, full=False):
        self.directory = Path(directory)
        self.positions = {}
        self.skipped = 0
        self.full = full
        self.pending = []
        self.warning = ""

    def poll(self):
        # The live window starts near EOF. History advances from byte zero
        # through all days, resuming the same file on the next batch.
        if not self.pending:
            self.warning = ""
            paths = sorted(self.directory.glob("????-??-??.jsonl"))
            paths = paths if self.full else paths[-2:]
            self.positions = {p: self.positions[p] for p in paths if p in self.positions}
            self.pending = paths[::-1]
        budget = 2 * MAX_LINE if self.full else READ_BYTES
        while self.pending:
            path = self.pending.pop()
            try:
                # Most days are immutable. Avoid opening them again every second.
                if self.full and path in self.positions:
                    info = path.stat(follow_symlinks=False)
                    identity, offset, _ = self.positions[path]
                    if (info.st_dev, info.st_ino) == identity and info.st_size == offset:
                        continue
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
                    offset = 0 if self.full else max(0, info.st_size - READ_BYTES // 2)
                    discard = offset > 0
                stream.seek(offset)
                while stream.tell() < info.st_size:
                    if budget <= 0 or (self.full and budget < MAX_LINE + 1):
                        self.positions[path] = (identity, stream.tell(), discard)
                        self.pending.append(path)
                        return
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
                    event = LLM['json_object'](line)
                    if event is None:
                        self.skipped += 1
                        continue
                    yield event
                self.positions[path] = (identity, stream.tell(), discard)


class Flows:
    def __init__(self, limit=MAX_FLOWS, lookup=None):
        self.limit = limit
        self.lookup = lookup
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
        flow_id = clean(flow_id, 128)
        if flow_id not in self.rows:
            existing = self.lookup(flow_id) if self.lookup else None
            self.rows[flow_id] = existing or {"flow_id": flow_id, "time": timestamp, "state": "pending",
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


NETWORK_FIELDS = {"event", "flow_id", "time", "run_id", "tool", "role", "source", "url", "route",
                  "reason", "method", "lane", "host", "port", "status", "headers", "llm", "call_id",
                  "model", "usage", "transport", "result"}
NETWORK_EVENTS = ("request", "connect", "response_headers", "llm_update", *FINAL)


def history_batch(tail):
    # Never pass unrelated audit events or additional fields to the UI.
    events = []
    try:
        for event in tail.poll():
            if event.get("transport") != "websocket" and event.get("event") in NETWORK_EVENTS:
                events.append({k: v for k, v in event.items() if k in NETWORK_FIELDS})
    except (OSError, ValueError) as error:
        # Send records already consumed from earlier days even if a later
        # file is unreadable. Keep the warning until a clean pass.
        tail.warning = "Incomplete network history: " + clean(error)
    return {"history": events, "more": bool(tail.pending), "skipped": tail.skipped, "warning": tail.warning}


def stream(state, output, control=None):
    """Privileged, read-only collector. No Docker access or terminal handling."""
    state = Path(state)
    tail, flows = EventTail(state / "events"), Flows()
    history = None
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
                        if history is None and query.get('history') is True:
                            history = EventTail(state / "events", full=True)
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
        deadline = time.monotonic() + 1
        # Backfill between snapshots, then follow appends and new days.
        while history is not None and time.monotonic() < deadline:
            batch = history_batch(history)
            output.write(json.dumps(batch, allow_nan=False) + "\n")
            output.flush()
            if not batch["more"]:
                break
        time.sleep(max(0, deadline - time.monotonic()))


class Feed:
    def __init__(self, command):
        self.command = command
        self.messages = queue.Queue(maxsize=2)
        self.stopped = threading.Event()
        self.selection = (None, False)

    def select(self, call_id, history=False):
        history = history or self.selection[1]
        if (call_id, history) != self.selection:
            try:
                self.process.stdin.write(json.dumps({'call_id': call_id, 'history': history}) + '\n')
                self.process.stdin.flush()
                self.selection = (call_id, history)
            except (BrokenPipeError, OSError):
                pass

    def publish(self, value):
        # History batches are incremental. Apply backpressure instead of
        # discarding unread batches when the terminal is busy.
        while not self.stopped.is_set():
            try:
                self.messages.put(value, timeout=0.1)
                return
            except queue.Full:
                pass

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
        self.stopped.set()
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


def searchable(row):
    fields = [row.get(k) for k in ("flow_id", "run_id", "tool", "role", "source", "lane",
                                   "method", "url", "route", "reason", "model")]
    fields.extend([flow_status(row), time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(row["time"]))])
    for name in ("request_headers", "response_headers"):
        fields.extend(key + ": " + value for key, value in row.get(name, []))
    return "\n".join(filter(None, fields)).casefold()


class NetworkHistory:
    """One temporary SQLite database per UI. Only the current batch lives in RAM."""
    def __init__(self):
        self.db = sqlite3.connect("")  # private temporary file, removed on close
        self.db.execute("CREATE TABLE flows (id TEXT UNIQUE, run TEXT, search TEXT, data TEXT)")
        # Keep just the matching row numbers so paging never repeats a text scan.
        self.db.execute("CREATE TABLE matches (seq INTEGER PRIMARY KEY)")
        self.agent = None
        self.query = ""
        self.loading = True
        self.skipped = 0
        self.warning = ""

    def get(self, flow_id):
        record = self.db.execute("SELECT data FROM flows WHERE id = ?", (flow_id,)).fetchone()
        return json.loads(record[0]) if record else None

    def ingest(self, events):
        # A completion can arrive days (or many batches) after the request.
        batch = Flows(limit=len(events), lookup=self.get)
        for event in events:
            batch.add(event)
        # Keep hidden CONNECT records too, in case a later batch denies one.
        visible = {row["flow_id"] for row in batch.snapshot()}
        with self.db:
            for flow_id, row in batch.rows.items():
                search = searchable(row) if flow_id in visible else None
                seq, = self.db.execute(
                    """INSERT INTO flows VALUES (?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET run=excluded.run, search=excluded.search, data=excluded.data
                       RETURNING rowid""",
                    (flow_id, row.get("run_id"), search, json.dumps(row))).fetchone()
                if (search is not None and self.query in search
                        and (self.agent is None or self.agent == row.get("run_id"))):
                    self.db.execute("INSERT OR IGNORE INTO matches VALUES (?)", (seq,))
                else:
                    self.db.execute("DELETE FROM matches WHERE seq = ?", (seq,))

    def filter(self, agent, query):
        query = query.casefold()
        if (agent, query) != (self.agent, self.query):
            with self.db:
                self.db.execute("DELETE FROM matches")
                self.db.execute("""INSERT INTO matches SELECT rowid FROM flows
                                   WHERE (? IS NULL OR run = ?) AND instr(search, ?) > 0""",
                                (agent, agent, query))
            self.agent, self.query = agent, query
        return self

    def __len__(self):
        return self.db.execute("SELECT count(*) FROM matches").fetchone()[0]

    def position(self, flow_id):
        if flow_id is None:
            return 0
        return self.db.execute("""SELECT count(*) FROM matches WHERE seq >
                                  (SELECT seq FROM matches JOIN flows ON seq = flows.rowid WHERE id = ?)""",
                               (flow_id,)).fetchone()[0]

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, _ = key.indices(len(self))
            records = self.db.execute(
                """SELECT data FROM (SELECT seq FROM matches ORDER BY seq DESC LIMIT ? OFFSET ?)
                   JOIN flows ON flows.rowid = seq ORDER BY seq DESC""", (max(0, stop - start), start))
            return [json.loads(data) for data, in records]
        if key < 0:
            key += len(self)
        if key < 0:
            raise IndexError(key)
        return self[key:key + 1][0]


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
        self.history = None
        self.search = ""
        self.edit = None

    def update(self, value):
        if "history" in value:
            if self.history is None:
                self.history = NetworkHistory()
            self.history.ingest(value["history"])
            self.history.loading = self.history.loading and value["more"]
            self.history.skipped = value["skipped"]
            self.history.warning = value.get("warning", "")
            return
        self.error = clean(value.get("error", ""))
        if not self.error:
            self.snapshot = value

    def rows(self):
        if self.tab == 0:
            return sorted(self.snapshot["agents"], key=lambda r: r["run_id"])
        if self.tab == 2 and self.history is not None:
            self.history.filter(self.filter, self.search)
            # Keep recent traffic in view while loading older files. Searches
            # can already use the indexed portion of the history.
            if self.search or not self.history.loading:
                return self.history
        return [row for row in self.snapshot["flows"]
                if (bool(row.get('llm')) if self.tab == 1 else row.get('transport') != 'websocket')
                and (self.tab != 2 or not self.search or self.search.casefold() in searchable(row))
                and (self.filter is None or row.get("run_id") == self.filter)]

    def row_id(self, row):
        return row["run_id" if self.tab == 0 else "flow_id"]

    def selection(self, rows):
        if isinstance(rows, NetworkHistory):
            return rows.position(self.selected)
        return next((i for i, row in enumerate(rows) if self.row_id(row) == self.selected), 0)

    def key(self, key, page=10):
        if isinstance(key, str):
            if self.edit is not None and key.isprintable():
                self.edit += key
                return True
            key = ord(key)
        if self.edit is not None:
            if key in (10, 13, curses.KEY_ENTER):
                self.search, self.edit, self.selected = self.edit, None, None
            elif key == 27:
                self.edit = None
            elif key in (8, 127, curses.KEY_BACKSPACE):
                self.edit = self.edit[:-1]
            elif key == 21:  # Ctrl-U
                self.edit = ""
            elif key == 3:
                return False
            elif 32 <= key < 127:
                self.edit += chr(key)
            return True
        if key in (ord("q"), 3):
            return False
        if key in (ord("1"), ord("2"), ord("3"), 9, curses.KEY_BTAB, curses.KEY_LEFT, curses.KEY_RIGHT):
            if key in (ord("1"), ord("2"), ord("3")):
                self.tab = key - ord("1")
            else:
                self.tab = (self.tab + (-1 if key in (curses.KEY_BTAB, curses.KEY_LEFT) else 1)) % 3
            self.selected = self.detail = None
        elif self.tab == 2 and not self.detail and key == ord("/"):
            self.edit = self.search
        elif key == ord("a"):
            self.filter = self.selected = self.detail = None
        elif key in (27, curses.KEY_BACKSPACE):
            if self.detail:
                self.detail = None
            elif self.tab == 2:
                self.search, self.selected = "", None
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
                     curses.KEY_HOME: -DETAIL_LIMIT, curses.KEY_END: DETAIL_LIMIT}
            if key in moves:
                if self.detail:
                    self.detail_offset = max(0, self.detail_offset + moves[key])
                else:
                    rows = self.rows()
                    if rows:
                        if key in (curses.KEY_HOME, curses.KEY_END):
                            index = 0 if key == curses.KEY_HOME else len(rows) - 1
                        else:
                            index = max(0, min(len(rows) - 1, self.selection(rows) + moves[key]))
                        self.selected = self.row_id(rows[index]) if index else None
        return True

    def details(self, row, width):
        lines = []
        for label, value in [("Request", row.get("method", "") + " " + row.get("url", "")),
                             ("Flow", row.get("flow_id")),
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
        rows = self.rows()
        history = self.history if self.tab == 2 else None
        loading = self.tab == 2 and (history is None or history.loading)
        if self.edit is not None:
            help_text = " Enter search  Esc cancel  Ctrl-U erase"
        elif self.tab == 2 and not self.detail:
            help_text = " / search  Enter details  Home/End newest/oldest  a all agents  q quit"
        else:
            help_text = " Tab/1-3 tabs  Up/Down scroll  Enter details  a all agents  q quit"
        put(height - 1, help_text, curses.A_DIM)
        error = self.error or (history.warning if history is not None else "")
        if error:
            put(1, " " + error, curses.A_BOLD)
        else:
            age = max(0, now - self.snapshot.get("time", now))
            suffix = f"  STALE ({elapsed(age)})" if age > 5 else ""
            scope = f"Latest {len(self.snapshot['flows'])} retained requests"
            if self.tab == 2:
                if loading:
                    scope = "Indexing history..." + (f"  {len(history)} so far" if history is not None else "")
                else:
                    count = len(rows)
                    label = ("match" if count == 1 else "matches") if self.search else ("request" if count == 1 else "requests")
                    scope = f"Full network history  |  {count:,} {label}"
            put(1, " " + ("All agents" if self.filter is None or self.tab == 0 else "Agent " + self.filter)
                + "  |  " + scope + suffix)
        if self.detail:
            row = history.get(self.detail) if history is not None else None
            if row is None:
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
            elif self.tab == 1:
                put(3, " Model calls only | tokens = input/output | Enter to inspect request and output", curses.A_DIM)
                header = f" UTC       {'SOURCE':{id_width}}  {'STATUS':{status_width}} {'TOKENS':13} MODEL / ENDPOINT"
            else:
                if self.edit is not None:
                    put(3, " /" + self.edit[-(width - 4):] + "_", curses.A_BOLD)
                elif self.search:
                    put(3, " Esc clear  |  /" + self.search, curses.A_BOLD)
                else:
                    put(3, " / Search URLs, methods, status, agents, UTC dates and headers", curses.A_DIM)
                if width < 100:
                    header = " UTC          STATUS       METHOD  URL"
                else:
                    header = f" {'UTC':19}  {'SOURCE':{id_width}}  {'STATUS':{status_width}} DURATION METHOD  URL"
            put(5, header, curses.A_BOLD)
            selected = self.selection(rows)
            count = max(1, height - 9)
            start = max(0, selected - count + 1)
            for y, row in enumerate(rows[start:start + count], 6):
                if self.tab == 0:
                    text = (f" {clean(row['run_id'])[-id_width:]:{id_width}}  {clean(row.get('tool')):7} "
                            f"{'manager' if row.get('manager') else 'worker':8} "
                            f"{elapsed(now - row.get('started', now)):7} {clean(row.get('workspace'))}")
                elif self.tab == 2 and width < 100:
                    at = time.strftime("%m-%d %H:%M", time.gmtime(row["time"]))
                    text = f" {at}  {flow_status(row):12.12} {row['method']:7.7} {row['url']}"
                else:
                    at = time.strftime("%Y-%m-%d %H:%M:%S" if self.tab == 2 else "%H:%M:%S", time.gmtime(row["time"]))
                    source = row.get("run_id") or row.get("role") or "unknown"
                    duration = elapsed(row.get("ended", now) - row["time"])
                    prefix = f" {at}  {source[-id_width:]:{id_width}}  {flow_status(row):{status_width}.{status_width}} "
                    text = prefix + (f"{token_counts(row):13.13} {row.get('model', '?')}  {row['url']}" if self.tab == 1
                                     else f"{duration:8} {row['method']:7.7} {row['url']}")
                put(y, text, curses.A_REVERSE if y - 6 + start == selected else 0)
            total = len(rows)
            if not total:
                put(6, " No registered agents." if self.tab == 0 else
                    " Searching history..." if loading else " No matching requests in the retained logs.")
            skipped = history.skipped if history is not None else self.snapshot.get("skipped")
            put(height - 3, f" {selected + 1 if total else 0}/{total}"
                + (f"  |  {skipped} malformed/oversized log records skipped" if skipped else ""), curses.A_DIM)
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
        dashboard = Dashboard()
        try:
            while True:
                try:
                    dashboard.update(feed.messages.get_nowait())
                except queue.Empty:
                    pass
                dashboard.draw(screen)
                screen.timeout(5 if dashboard.history is not None and dashboard.history.loading else 100)
                try:
                    key = screen.get_wch()
                except curses.error:  # timeout
                    continue
                if not dashboard.key(key, max(1, screen.getmaxyx()[0] - 9)):
                    return 0
                feed.select(dashboard.detail, dashboard.tab == 2)
        finally:
            if dashboard.history is not None:
                dashboard.history.db.close()

    with Feed(command) as feed:
        try:
            return curses.wrapper(loop, feed)
        except sqlite3.Error as error:
            raise ValueError("Cannot index network history: " + clean(error)) from error
        except curses.error as error:
            raise ValueError("Cannot initialize dashboard terminal; check TERM and use ssh -t") from error
