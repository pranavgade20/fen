import curses
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

# These exercise the root controller on a Linux host: /proc, openat2, mounts, sudo.
LINUX_ONLY = unittest.skipIf(sys.platform == "darwin", "Linux host controller behavior")

spec = importlib.util.spec_from_file_location('dashboard', Path(__file__).parents[1] / 'scripts/dashboard.py')
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)
fen_spec = importlib.util.spec_from_file_location('fen', Path(__file__).parents[1] / 'scripts/fen.py')
fen = importlib.util.module_from_spec(fen_spec)
fen_spec.loader.exec_module(fen)
RUN = '20261020-120000-01234567'


def event(kind='request', flow_id='one', **values):
    return dict(event=kind, flow_id=flow_id, time=1700000000.0, run_id=RUN, tool='codex', role='agent',
                method='POST', url='https://api.openai.com/v1/responses', lane='inference', **{}) | values


def append(path, value):
    with path.open('a') as stream:
        stream.write(json.dumps(value) + '\n')


class EventTests(unittest.TestCase):
    def test_partial_append_rotation_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '2026-10-20.jsonl'
            tail = dashboard.EventTail(tmp)
            self.assertEqual(list(tail.poll()), [])
            encoded = json.dumps(event()).encode()
            path.write_bytes(encoded[:20])
            self.assertEqual(list(tail.poll()), [])
            with path.open('ab') as stream:
                stream.write(encoded[20:] + b'\n')
            self.assertEqual(list(tail.poll()), [event()])
            self.assertEqual(list(tail.poll()), [])
            path.rename(path.with_suffix('.old'))
            append(path, event(flow_id='rotated'))
            self.assertEqual(list(tail.poll())[0]['flow_id'], 'rotated')
            path.write_text('{}\n')
            self.assertEqual(list(tail.poll()), [{}])
            next_day = Path(tmp) / '2026-10-21.jsonl'
            append(next_day, event(flow_id='tomorrow'))
            self.assertEqual(list(tail.poll())[0]['flow_id'], 'tomorrow')

    def test_bounded_read_skips_bad_lines_and_never_follows_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '2026-10-20.jsonl'
            path.write_bytes(b'bad json\n[]\n' + b'x' * (dashboard.MAX_LINE + 20) + b'\n')
            append(path, event())
            tail = dashboard.EventTail(tmp)
            self.assertEqual(list(tail.poll()), [event()])
            self.assertEqual(tail.skipped, 3)
            secret = Path(tmp) / 'private'
            secret.write_text(json.dumps(event(flow_id='secret')) + '\n')
            (Path(tmp) / '2026-10-21.jsonl').symlink_to(secret)
            with self.assertRaises(OSError):
                list(tail.poll())

    def test_recent_window_does_not_scan_entire_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '2026-10-20.jsonl'
            line = json.dumps(event()).encode() + b'\n'
            path.write_bytes(line * 2000)
            with patch.object(dashboard, 'READ_BYTES', 4096):
                rows = list(dashboard.EventTail(tmp).poll())
            self.assertLess(len(rows), 20)
            self.assertGreater(len(rows), 0)

    def test_joins_streaming_completion_and_preserves_denial(self):
        flows = dashboard.Flows()
        flows.add(event(headers=[['authorization', '[REDACTED]']]))
        flows.add(event('response_headers', time=1700000000.5, status=200))
        row = flows.snapshot()[0]
        self.assertEqual(row['state'], 'streaming')
        self.assertNotIn('ended', row)
        flows.add(event('complete', time=1700000004, status=200))
        self.assertEqual(len(flows.snapshot()), 1)
        self.assertEqual(flows.snapshot()[0]['ended'] - row['time'], 4)
        flows.add(event('denied', flow_id='denied', reason='Blocked by policy'))
        flows.add(event('complete', flow_id='denied', status=403))
        self.assertEqual(flows.snapshot()[0]['state'], 'denied')

    def test_health_excluded_and_websocket_calls_join_usage_separately(self):
        flows = dashboard.Flows()
        flows.add(event(flow_id='health', url='http://gateway:8081/health'))
        flows.add(event(flow_id='models', url='https://api.openai.com/v1/models'))
        flows.add(event(flow_id='call'))
        flows.add(event('llm_update', flow_id='call', call_id='call', llm='responses', model='test-model',
                        usage={'input_tokens': 20, 'output_tokens': 4}))
        for number in (1, 2):
            flows.add(event('llm_start', flow_id='connection', call_id=f'connection-{number}',
                            llm='responses', transport='websocket', method='WS'))
            flows.add(event('llm_update', flow_id='connection', call_id=f'connection-{number}',
                            llm='responses', transport='websocket', usage={'output_tokens': number}, result='complete'))
        view = dashboard.Dashboard()
        view.update({'agents': [], 'flows': flows.snapshot()})
        view.key(ord('2'))
        self.assertEqual({row['flow_id'] for row in view.rows()}, {'call', 'connection-1', 'connection-2'})
        self.assertEqual(dashboard.token_counts(next(r for r in view.rows() if r['flow_id'] == 'call')), '20/4')
        view.key(ord('3'))
        self.assertEqual({row['flow_id'] for row in view.rows()}, {'health', 'models', 'call'})

    def test_detail_lookup_rejects_path_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / 'events/llm'
            directory.mkdir(parents=True)
            payload = {'call_id': 'call-1', 'request': {'input': 'prompt'}}
            (directory / 'call-1.json').write_text(json.dumps(payload))
            self.assertEqual(dashboard.load_detail(root, 'call-1')['payload'], payload)
            self.assertIn('error', dashboard.load_detail(root, '../../private'))
            (directory / 'link.json').symlink_to(directory / 'call-1.json')
            self.assertIn('error', dashboard.load_detail(root, 'link'))

    def test_connects_shared_services_malformed_timestamps_and_bounded_memory(self):
        flows = dashboard.Flows(limit=3)
        flows.add(event('connect', host='example.com', port=443))
        self.assertEqual(flows.snapshot(), [])
        flows.add(event('denied', reason='blocked'))
        self.assertEqual(flows.snapshot()[0]['method'], 'CONNECT')
        flows.add(event(flow_id='shared', run_id=None, role='service', lane='network'))
        self.assertNotIn('run_id', flows.snapshot()[0])
        for number in range(5):
            flows.add(event(flow_id=str(number)))
        self.assertEqual(len(flows.rows), 3)
        for timestamp in ('invalid', float('nan'), float('inf'), -1, 1e100, 10 ** 1000):
            flows.add(event(flow_id='bad-time', time=timestamp))
        self.assertNotIn('bad-time', flows.rows)
        flows.add(event(kind=['not', 'an', 'event'], flow_id='bad-kind'))
        self.assertNotIn('bad-kind', flows.rows)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tail = dashboard.EventTail(self.root, full=True)
        self.view = dashboard.Dashboard()
        self.view.key(ord('3'))

    def tearDown(self):
        if self.view.history is not None:
            self.view.history.db.close()

    def refresh(self):
        batches = 0
        while True:
            batch = dashboard.history_batch(self.tail)
            self.view.update(batch)
            batches += 1
            if not batch['more']:
                return batches
            self.assertLess(batches, 100)

    def search(self, query):
        for key in ['/', '\x15', *query, '\n']:
            self.assertTrue(self.view.key(key))
        return [r['flow_id'] for r in self.view.rows()[:20]]

    def test_entire_history_in_batches_across_days_and_live_appends(self):
        first = self.root / '2026-10-17.jsonl'
        append(first, event(flow_id='oldest', url='https://first.example/', headers=[['x-history', 'earliest']]))
        append(self.root / '2026-10-18.jsonl', event(flow_id='second'))
        log = self.root / '2026-10-19.jsonl'
        with log.open('w') as stream:
            for number in range(1200):
                stream.write(json.dumps(event(flow_id=str(number), url=f'https://example.com/{number}',
                                              headers=[['long', 'x' * 1800]])) + '\n')
        self.assertGreater(log.stat().st_size, dashboard.READ_BYTES // 2)
        append(log, event('response_headers', 'oldest', status=201, time=1700000100, url='https://first.example/'))
        append(log, event('complete', 'oldest', status=201, time=1700000200, url='https://first.example/'))
        self.assertGreater(self.refresh(), 1)
        rows = self.view.rows()
        self.assertEqual(len(rows), 1202)
        self.assertEqual([r['flow_id'] for r in rows[:2]], ['1199', '1198'])
        self.view.key(curses.KEY_END)
        self.assertEqual(self.view.selected, 'oldest')
        self.view.key(10)
        self.assertEqual(self.view.detail, 'oldest')
        oldest = self.view.history.get(self.view.detail)
        self.assertEqual(dashboard.flow_status(oldest), '201 complete')
        self.assertEqual(oldest['ended'] - oldest['time'], 200)
        self.assertEqual(oldest['request_headers'], [['x-history', 'earliest']])
        self.view.key(27)
        self.assertEqual(dashboard.history_batch(self.tail)['history'], [])
        append(self.root / '2026-10-20.jsonl', event(flow_id='live'))
        self.refresh()
        self.assertEqual(self.view.selection(rows), 1202)
        self.view.key(curses.KEY_HOME)
        self.assertEqual(self.view.rows()[0]['flow_id'], 'live')
        self.assertEqual(self.search('EARLIEST'), ['oldest'])
        self.assertEqual(self.search('example.com/0'), ['0'])

    def test_search_combines_agent_and_text_and_updates_matches(self):
        log = self.root / '2026-10-19.jsonl'
        append(log, event(flow_id='old', url='https://host/QuÉry_%', headers=[['X-Token', '[REDACTED]']]))
        append(log, event(flow_id='shared', url='https://host/quéryAB', run_id=None, role='service'))
        self.refresh()
        self.view.filter = RUN
        self.assertEqual(self.search('quéry'), ['old'])
        self.view.key(ord('a'))
        self.assertEqual(len(self.view.rows()), 2)
        self.assertEqual(self.search('_%'), ['old'])
        self.assertEqual(self.search('REDACTED'), ['old'])
        self.assertEqual(self.search('service'), ['shared'])
        self.assertEqual(self.search('POST'), ['shared', 'old'])
        self.assertEqual(self.search('2023-11-14'), ['shared', 'old'])
        self.assertEqual(self.search('404 complete'), [])
        append(log, event('complete', 'old', status=404))
        self.refresh()
        self.assertEqual(self.view.rows()[0]['flow_id'], 'old')
        self.view.key(ord('/'))
        self.view.key(curses.KEY_BACKSPACE)
        self.view.key(ord('q'))
        self.assertEqual(self.view.edit, '404 completq')
        self.view.key(27)
        self.assertEqual(self.view.search, '404 complete')
        self.view.key(27)
        self.assertEqual(self.view.search, '')
        self.assertEqual(len(self.view.rows()), 2)

    def test_history_skips_invalid_records_retries_appends_and_preserves_visibility(self):
        log = self.root / '2026-10-19.jsonl'
        log.write_bytes(b'bad json\n' + b'x' * (dashboard.MAX_LINE * 3) + b'\n')
        append(log, event('connect', 'tls', host='example.com', port=443))
        append(log, event('connect', 'blocked', host='blocked.example', port=443))
        append(log, event('llm_start', 'ws', transport='websocket', call_id='turn'))
        append(log, event('llm_update', 'ws', transport='websocket', call_id='turn'))
        append(log, event('unrelated', 'other'))
        with log.open('a') as stream:
            stream.write(json.dumps(event(flow_id='partial', payload='private extra field')))
        self.refresh()
        self.assertEqual(self.view.history.skipped, 2)
        self.assertEqual(len(self.view.rows()), 0)
        with log.open('a') as stream:
            stream.write('\n')
        append(log, event('denied', 'blocked', reason='policy'))
        append(log, event('complete', 'blocked', status=403))
        batch = dashboard.history_batch(self.tail)
        self.assertNotIn('payload', batch['history'][0])
        self.view.update(batch)
        self.assertEqual([r['flow_id'] for r in self.view.rows()[:]], ['partial', 'blocked'])
        self.assertEqual(self.search('denied'), ['blocked'])
        link = self.root / '2026-10-20.jsonl'
        link.symlink_to(log)
        append(log, event(flow_id='before-error'))
        append(self.root / '2026-10-21.jsonl', event(flow_id='after-error'))
        self.refresh()
        self.assertIn('Incomplete network history', self.view.history.warning)
        self.assertEqual(self.search('-error'), ['after-error', 'before-error'])
        link.unlink()
        self.refresh()
        self.assertEqual(self.view.history.warning, '')


class InterfaceTests(unittest.TestCase):
    def view(self):
        view = dashboard.Dashboard()
        flows = dashboard.Flows()
        flows.add(event(flow_id='other', run_id='other', lane='network', url='https://example.com/'))
        flows.add(event(flow_id='call', headers=[['x-test', '\x1b[2J\u202eevil']]))
        view.update({'time': time.time(), 'agents': [{'run_id': RUN, 'tool': 'codex', 'started': time.time()}],
                     'flows': flows.snapshot()})
        return view

    def test_tabs_agent_filter_details_and_quit(self):
        view = self.view()
        self.assertEqual(len(view.rows()), 1)
        view.key(10)
        self.assertEqual((view.tab, view.filter), (1, RUN))
        self.assertEqual(view.rows()[0]['flow_id'], 'call')
        view.key(10)
        self.assertEqual(view.detail, 'call')
        view.key(27)
        self.assertIsNone(view.detail)
        view.key(ord('3'))
        self.assertEqual(len(view.rows()), 1)
        view.key(ord('a'))
        self.assertEqual(len(view.rows()), 2)
        view.key(9)
        self.assertEqual(view.tab, 0)
        self.assertFalse(view.key(ord('q')))

    def test_selection_stays_on_same_request_as_new_data_arrives(self):
        view = self.view()
        view.key(ord('3'))
        view.key(curses.KEY_DOWN)
        self.assertEqual(view.selected, 'other')
        view.snapshot['flows'].insert(0, dict(view.snapshot['flows'][0], flow_id='new'))
        self.assertEqual(view.selection(view.rows()), 2)
        view.key(curses.KEY_HOME)
        self.assertIsNone(view.selected)

    def test_terminal_control_text_is_sanitized_and_stale_data_preserved_on_error(self):
        view = self.view()
        details = '\n'.join(view.details(view.snapshot['flows'][0], 90))
        self.assertNotIn('\x1b', details)
        self.assertNotIn('\u202e', details)
        view.update({'error': 'Permission denied'})
        self.assertEqual(view.error, 'Permission denied')
        self.assertEqual(len(view.snapshot['agents']), 1)
        self.assertEqual(dashboard.clip('漢字abc', 5), '漢字a')

    def test_noninteractive_command_fails_before_sudo(self):
        with patch.object(fen.sys.stdin, 'isatty', return_value=False), patch.object(fen.os, 'execvp') as execute:
            with self.assertRaisesRegex(ValueError, 'interactive terminal'):
                fen.main(['dashboard'])
        execute.assert_not_called()

    @LINUX_ONLY
    def test_frontend_stays_unprivileged_and_uses_exact_read_only_collector(self):
        with patch.object(fen.sys.stdin, 'isatty', return_value=True), \
                patch.object(fen.sys.stdout, 'isatty', return_value=True), \
                patch.object(fen.os, 'geteuid', return_value=1000), \
                patch.object(fen.runpy, 'run_path') as module:
            module.return_value = {'run': lambda command: command}
            self.assertEqual(fen.main(['dashboard']), ['sudo', '-n', *fen.controller_args(['dashboard', '--stream'])])

    @unittest.skipUnless(shutil.which('tmux'), 'tmux required for live terminal exercise')
    def test_live_dashboard_tabs_refresh_resize_details_and_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events = root / 'events'
            events.mkdir()
            (root / 'registry.json').write_text(json.dumps({RUN: dict(run_id=RUN, tool='codex',
                workspace='/projects/example', started=time.time(), manager=True, backend='tmux')}))
            log = events / '2026-10-20.jsonl'
            append(events / '2026-10-01.jsonl', event(flow_id='old', method='GET', lane='network',
                   url='https://example.com/archived', headers=[['x-history', 'earliest']]))
            append(events / '2026-10-02.jsonl', event(flow_id='other', method='GET', url='https://other.example/'))
            append(log, event(time=time.time(), headers=[['authorization', '[REDACTED]']]))
            captures = events / 'llm'
            captures.mkdir()
            (captures / 'one.json').write_text(json.dumps({'call_id': 'one', 'updated': time.time(),
                'request': {'model': 'test-model', 'input': 'fixture prompt'},
                'output': [{'type': 'text', 'text': 'fixture generated output'}],
                'usage': {'input_tokens': 10, 'output_tokens': 3}, 'notes': []}))
            module = str(fen.ROOT / 'scripts/dashboard.py')
            fixture = root / 'fixture.py'
            fixture.write_text('''import os, pathlib, runpy, sys
module = runpy.run_path(sys.argv[1])
if sys.argv[2] == 'stream':
    pathlib.Path(sys.argv[3], 'collector.pid').write_text(str(os.getpid()))
    module['stream'](sys.argv[3], sys.stdout, sys.stdin)
else:
    module['run']([sys.executable, __file__, sys.argv[1], 'stream', sys.argv[3]])
''')
            socket = 'fen-dashboard-test-' + root.name
            base = ['tmux', '-L', socket, '-f', '/dev/null']
            invocation = [sys.executable, str(fixture), module, 'ui', tmp]
            def tmux(*args):
                return subprocess.run([*base, *args], check=True, capture_output=True, text=True).stdout
            def expect(text):
                end = time.monotonic() + 8
                while time.monotonic() < end:
                    output = tmux('capture-pane', '-p', '-t', 'dashboard')
                    if text in output:
                        return output
                    time.sleep(0.05)
                self.fail(f'Missing {text!r} in terminal:\n{output}')
            try:
                tmux('new-session', '-d', '-x', '150', '-y', '28', '-s', 'dashboard', 'exec ' + shlex.join(invocation))
                expect('1 registered agents')
                tmux('send-keys', '-t', 'dashboard', '2')
                expect('/v1/responses')
                tmux('send-keys', '-t', 'dashboard', 'Enter')
                expect('LLM CALL')
                expect('fixture generated output')
                expect('"output_tokens": 3')
                tmux('send-keys', '-t', 'dashboard', 'r')
                expect('fixture prompt')
                expect('[REDACTED]')
                append(log, event('complete', time=time.time(), status=201))
                expect('201 complete')
                tmux('send-keys', '-t', 'dashboard', 'Escape', '3')
                append(log, event(flow_id='network', time=time.time(), lane='network', method='GET',
                                  url='https://example.com/live-refresh'))
                expect('Full network history')
                expect('live-refresh')
                tmux('send-keys', '-t', 'dashboard', '/', 'ARCHIVED', 'Enter')
                output = expect('1/1')
                self.assertIn('example.com/archived', output)
                self.assertNotIn('live-refresh', output)
                tmux('send-keys', '-t', 'dashboard', 'Enter')
                expect('x-history: earliest')
                tmux('send-keys', '-t', 'dashboard', 'Escape', 'Escape')
                expect('1/4')
                tmux('resize-window', '-t', 'dashboard', '-x', '40', '-y', '8')
                expect('enlarge terminal')
                tmux('resize-window', '-t', 'dashboard', '-x', '150', '-y', '28')
                expect('live-refresh')
                tmux('send-keys', '-t', 'dashboard', 'q')
                end = time.monotonic() + 5
                while subprocess.run([*base, 'has-session', '-t', 'dashboard'], capture_output=True).returncode == 0:
                    if time.monotonic() > end:
                        self.fail('dashboard did not quit')
                    time.sleep(0.05)
                pid = int((root / 'collector.pid').read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                self.assertTrue((root / 'registry.json').exists())
            finally:
                subprocess.run([*base, 'kill-server'], capture_output=True)


if __name__ == '__main__':
    unittest.main()
