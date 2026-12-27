import asyncio
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

os.environ['GATEWAY_TESTING']='1'
spec=importlib.util.spec_from_file_location('gateway',Path(__file__).parents[1]/'gateway/gateway.py')
gateway=importlib.util.module_from_spec(spec);spec.loader.exec_module(gateway)
from mitmproxy import http, websocket
from mitmproxy.test import tflow


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.output=io.StringIO()
        log=logging.getLogger(self.id());log.handlers=[logging.StreamHandler(self.output)];log.setLevel(logging.INFO)
        cfg={'clients':{'172.30.80.20':{'name':'a','run_id':'run-a','tool':'codex','role':'agent','browsers':{'playwright':'172.30.80.100'},'mcps':['playwright','gmail']},
                        '172.30.80.100':{'name':'a','run_id':'run-a','tool':'codex','role':'browser'}},
             'mcps':{'gmail':{'host':'172.30.80.3','port':8443,'scheme':'https','path':'/mcp','internal':True,'secret':'gmail-mcp-key'}}}
        self.g=gateway.Gateway(cfg,log);self.g.secrets=Path(self.temp.name)
        self.g.llm_directory=Path(self.temp.name)/'llm'
        (self.g.secrets/'agents').mkdir();(self.g.secrets/'agents/a').write_text('agent-key')
        (self.g.secrets/'openai-key').write_text('provider-secret')
        (self.g.secrets/'gmail-mcp-key').write_text('gmail-secret')
        self.g.public_address=AsyncMock(return_value='8.8.8.8')

    def tearDown(self):self.temp.cleanup()

    def flow(self,path='/openai/v1/responses',port=8081,ip='172.30.80.20'):
        f=tflow.tflow();f.client_conn.peername=(ip,50000);f.client_conn.sockname=('172.30.80.2',port)
        f.request=http.Request.make('POST','http://gateway:'+str(port)+path,headers={'Authorization':'Bearer agent-key'})
        return f

    async def test_inference_injects_secret_only_after_auth(self):
        f=self.flow();await self.g.requestheaders(f)
        self.assertEqual(f.request.host,'api.openai.com');self.assertEqual(f.request.path,'/v1/responses')
        self.assertEqual(f.request.headers['authorization'],'Bearer provider-secret')
        self.assertEqual(f.request.port,443)
        self.assertEqual(f.request.scheme,'https')
        self.assertNotIn('agent-key',self.output.getvalue());self.assertNotIn('provider-secret',self.output.getvalue())

    async def test_only_model_calls_capture_bodies_and_report_server_tokens(self):
        health = self.flow('/health')
        await self.g.requestheaders(health)
        self.assertIsNone(health.metadata['fen_llm_kind'])
        self.assertNotIn(health.id, self.g.llm_calls)
        f = self.flow()
        await self.g.requestheaders(f)
        body = b'{"model":"test-model","input":"actual prompt","stream":true}'
        self.assertEqual(f.request.stream(body) + f.request.stream(b''), body)
        f.response = http.Response.make(200, b'', {'content-type': 'text/event-stream'})
        self.g.responseheaders(f)
        data = (b'data: {"type":"response.output_text.delta","delta":"actual output"}\n\n'
                b'data: {"type":"response.completed","response":{"usage":{"input_tokens":42,"output_tokens":6}}}\n\n')
        self.assertEqual(f.response.stream(data) + f.response.stream(b''), data)
        self.g.response(f)
        capture = json.loads((self.g.llm_directory / (f.id + '.json')).read_text())
        self.assertEqual(capture['request']['input'], 'actual prompt')
        self.assertEqual(capture['output'][0]['text'], 'actual output')
        self.assertEqual(capture['usage'], {'input_tokens': 42, 'output_tokens': 6})
        self.assertNotIn(f.id, self.g.llm_calls)
        events = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertIsNone(next(e for e in events if e['flow_id'] == health.id and e['event'] == 'request')['llm'])
        self.assertTrue(any(e.get('model') == 'test-model' for e in events))
        self.assertNotIn('actual prompt', self.output.getvalue())  # index stays small; payload lives separately

    async def test_websocket_calls_are_separate_and_warmups_are_excluded(self):
        f = self.flow('/backend-api/codex/responses', 8080)
        f.request.method, f.request.host, f.request.port, f.request.scheme = 'GET', 'chatgpt.com', 443, 'https'
        f.request.headers['upgrade'] = 'websocket'
        await self.g.requestheaders(f)
        self.assertTrue(f.metadata['fen_llm_websocket'])
        f.websocket = websocket.WebSocketData()
        def send(from_client, value):
            raw = json.dumps(value).encode()
            message = websocket.WebSocketMessage(1, from_client, raw)
            f.websocket.messages.append(message)
            self.g.websocket_message(f)
            self.assertEqual(message.content, raw)
            self.assertFalse(message.dropped)
        send(True, {'type': 'response.create', 'generate': False, 'model': 'test-model'})
        self.assertFalse(self.g.llm_directory.exists())
        for turn in (1, 2):
            send(True, {'type': 'response.create', 'model': 'test-model', 'input': f'prompt {turn}'})
            send(False, {'type': 'response.output_text.delta', 'delta': f'answer {turn}'})
            send(False, {'type': 'response.completed', 'response': {'usage': {'input_tokens': turn * 10, 'output_tokens': turn}}})
            capture = json.loads((self.g.llm_directory / f'{f.id}-{turn}.json').read_text())
            self.assertEqual(capture['request']['input'], f'prompt {turn}')
            self.assertEqual(capture['output'][0]['text'], f'answer {turn}')
            self.assertEqual(capture['usage']['output_tokens'], turn)
        events = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual(len([e for e in events if e['event'] == 'llm_start']), 2)
        self.assertIsNone(next(e for e in events if e['event'] == 'request')['llm'])

    async def test_bad_auth_never_injects_credentials(self):
        f=self.flow();f.request.headers['authorization']='Bearer wrong';await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code,401);self.g.public_address.assert_not_awaited()

    async def test_browser_cannot_access_services_even_with_stolen_key(self):
        f=self.flow('/mcp/gmail',ip='172.30.80.100');await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code,403)

    async def test_mcp_browser_selected_from_network_identity(self):
        f=self.flow('/mcp/playwright');await self.g.requestheaders(f)
        self.assertEqual((f.request.host,f.request.port),('172.30.80.100',8931));self.assertNotIn('authorization',f.request.headers)

    async def test_mcp_instances_route_to_their_own_browser_or_base_service(self):
        client = self.g.clients['172.30.80.20']
        client['mcps'] += ['playwright_2', 'playwright_3', 'gmail_2']
        client['browsers']['playwright_2'] = '172.30.80.192'
        client['instances'] = {'playwright_2': 'playwright', 'playwright_3': 'playwright', 'gmail_2': 'gmail'}
        f=self.flow('/mcp/playwright_2');await self.g.requestheaders(f)
        self.assertEqual((f.request.host,f.request.port),('172.30.80.192',8931))
        f=self.flow('/mcp/gmail_2');await self.g.requestheaders(f)
        self.assertEqual((f.request.host,f.request.headers['authorization']),('172.30.80.3','Bearer gmail-secret'))
        f=self.flow('/mcp/playwright_3');await self.g.requestheaders(f)  # granted, but its browser is not up
        self.assertEqual(f.response.status_code,404)

    async def test_unknown_mcp_cannot_route(self):
        f=self.flow('/mcp/../../gmail');await self.g.requestheaders(f);self.assertEqual(f.response.status_code,403)

    async def test_slack_user_only_allows_reads_and_opt_in_draft_creation(self):
        ip = '172.30.80.7'
        self.g.clients[ip] = {'name': 'slack_user', 'role': 'service', 'domains': ['slack.com']}

        async def allowed(url, method='POST'):
            flow = self.flow('/', 8080, ip)
            flow.request = http.Request.make(method, url)
            await self.g.requestheaders(flow)
            return flow.response is None

        draft = 'https://example.slack.com/api/drafts.create'
        update = 'https://example.slack.com/api/drafts.update'
        listing = 'https://example.slack.com/api/drafts.list'
        # A live patch by a pre-upgrade controller restores this older registry shape.
        for method in ('client.channels', 'client.dms', 'client.init', 'search.modules.people',
                       'conversations.history', 'conversations.replies', 'search.modules.messages',
                       'files.info', 'files.list', 'search.modules.files'):
            for host in ('example.slack.com', 'example-team.enterprise.slack.com', 'example.region-2.slack.com'):
                self.assertTrue(await allowed(f'https://{host}/api/{method}'), (host, method))
        for path in (draft, update, listing):
            self.assertFalse(await allowed(path))
        self.assertFalse(await allowed('https://slack.com/api/chat.postMessage'))
        self.g.clients[ip]['reads'] = ['conversations.history', 'chat.postMessage']
        self.assertFalse(await allowed('https://example.slack.com/api/search.modules.people'))
        for enabled in (True, False):
            self.g.clients[ip]['drafts'] = enabled
            for path in (draft, update, listing):
                self.assertEqual(await allowed(path), enabled)
                self.assertFalse(await allowed(path, 'GET'))
                self.assertFalse(await allowed(path + '?send=true'))
            self.assertEqual(await allowed('https://example.region-2.slack.com/api/drafts.create'), enabled)
            for url in ['https://hooks.slack.com/services/test', 'https://example.slack.com/api/chat.postMessage',
                        'https://example.region-2.slack.com/api/chat.postMessage',
                        'https://example.region.extra.slack.com/api/conversations.history',
                        'https://example.region.slack.com.fake/api/conversations.history',
                        'https://example.-region.slack.com/api/conversations.history',
                        'https://example.region.slack.com:8443/api/conversations.history',
                        'https://slack.com/api/conversations.history', 'https://example.slack.com/api/conversations.history?send=true',
                        'https://example.slack.com/api/chat.scheduleMessage', 'https://example.slack.com/api/drafts.send',
                        'https://example.slack.com/api/files.completeUpload', 'https://example.slack.com/api/unknown',
                        'https://example.slack.com/api/conversations.history/../chat.postMessage',
                        'http://example.slack.com/api/conversations.history', 'https://files.slack.com/upload/v1/test']:
                for method in ('GET', 'POST'):
                    self.assertFalse(await allowed(url, method), (method, url))
            self.assertFalse(await allowed('https://example.slack.com/api/conversations.history', 'GET'))
            self.assertTrue(await allowed('https://example.slack.com/api/conversations.history'))
            browser_query = ('_x_id=aaaa1111-1700000000.123&_x_gantry=true&_x_desktop_ia=4&_x_ia_version=ia4'
                             '&_x_csid=example12345&slack_route=TEXAMPLE123&_x_version_ts=1797966456'
                             '&_x_foreground=true&_x_fg_v2=true&_x_fg_src=focus_event&_x_fg_chk=001101000'
                             '&_x_frontend_build_type=current&fp=72&_x_num_retries=0')
            self.assertTrue(await allowed('https://example.slack.com/api/conversations.history?' + browser_query))
            self.assertTrue(await allowed('https://app.slack.com/client/TEXAMPLE123', 'GET'))
            self.assertTrue(await allowed('https://example.slack.com/', 'GET'))
            self.assertFalse(await allowed('https://app.slack.com/client/TEXAMPLE123?version=1', 'GET'))
            self.assertFalse(await allowed('https://app.slack.com/client/TEXAMPLE123/C123', 'GET'))
            self.assertTrue(await allowed('https://files.slack.com/files-pri/T-F/download/example', 'GET'))
            self.assertFalse(await allowed('https://files.slack.com/files-pri/T-F/download/example'))

    async def test_slack_private_uploads_cannot_share_and_hide_upload_urls(self):
        ip = '172.30.80.7'
        client = self.g.clients[ip] = {'name': 'slack_user', 'role': 'service', 'domains': ['slack.com']}
        reserve = 'https://example.slack.com/api/files.getUploadURL'
        transfer = 'https://files.slack.com/upload/v1/private-capability'
        finish = 'https://example.slack.com/api/files.completeUpload'
        file = {'id': 'F123', 'title': 'test'}
        body = {'token': 'xoxc-fake', 'files': json.dumps([file]), '_x_reason': 'upload-queue',
                '_x_mode': 'online', '_x_app_name': 'client', '_x_sonic': 'true'}
        boundary = '----geckoformboundary' + 'a' * 32
        multipart_type = 'multipart/form-data; boundary=' + boundary

        def multipart(fields):
            return b''.join(('--' + boundary + '\r\nContent-Disposition: form-data; name="' + key +
                             '"\r\n\r\n' + value + '\r\n').encode() for key, value in fields.items()) + \
                ('--' + boundary + '--\r\n').encode()

        async def request(url, data=body, kind=None, **headers):
            flow = self.flow('/', 8080, ip)
            if isinstance(data, bytes):
                content = data
            elif kind is None and isinstance(data, dict):
                content = multipart(data)
            else:
                content = json.dumps(data).encode()
            flow.request = http.Request.make('POST', url, content=content,
                                             headers={'content-type': kind or multipart_type, **headers})
            await self.g.requestheaders(flow)
            if not flow.response:
                await self.g.request(flow)
            return flow

        for url in [reserve, transfer, finish]:
            self.assertEqual((await request(url)).response.status_code, 403)
        client['uploads'] = True
        self.assertIsNone((await request(reserve)).response)
        self.assertIsNone((await request(transfer, b'test', 'application/octet-stream')).response)
        for args in ({'Cookie': 'test'}, {'authorization': 'test'}):
            self.assertEqual((await request(transfer, b'test', 'application/octet-stream', **args)).response.status_code, 403)
        self.assertNotIn('private-capability', self.output.getvalue())
        success = await request(finish)
        self.assertIsNone(success.response)
        self.assertFalse(success.request.stream)
        self.assertIn(json.dumps([file]).encode(), success.request.content)
        for extra in ('channel', 'channels', 'channel_id', 'thread_ts', 'initial_comment', 'blocks'):
            for payload in [body | {extra: 'D123'}, body | {'files': json.dumps([file | {extra: 'D123'}])}]:
                self.assertEqual((await request(finish, payload)).response.status_code, 403)
        for invalid in [b'bad', {}, [], body | {'files': '[]'}, body | {'files': json.dumps([file, file])},
                        body | {'files': json.dumps([{'id': 'U123'}])},
                        body | {'files': json.dumps([{'id': 'F123', 'title': 'a' * 9000}])}]:
            self.assertEqual((await request(finish, invalid)).response.status_code, 403)
        for url in [finish + '?channel_id=D123', reserve + '?channels=test', 'https://example.slack.com/api/chat.postMessage',
                    'https://example.slack.com/api/files.upload', 'https://example.slack.com/api/files.sharedPublicURL',
                    'https://example.slack.com/api/drafts.create']:
            self.assertEqual((await request(url)).response.status_code, 403)
        self.assertEqual((await request(finish, body, 'application/x-www-form-urlencoded')).response.status_code, 403)

    async def test_custom_mcp_routes_per_run_and_keeps_headers_out_of_audit(self):
        client = self.g.clients['172.30.80.20']
        client['mcps'].append('custom-tools')
        client['custom_mcps'] = {'custom-tools': {'host': 'example.com', 'port': 443,
            'scheme': 'https', 'path': '/tools?version=1',
            'headers': {'Authorization': 'Bearer custom-secret', 'X-Custom': 'other-secret'}}}
        f = self.flow('/mcp/custom-tools')
        await self.g.requestheaders(f)
        self.assertIsNone(f.response)
        self.assertEqual(f.request.host, 'example.com')
        self.assertEqual(f.request.path, '/tools?version=1')
        self.assertEqual(f.request.headers['authorization'], 'Bearer custom-secret')
        self.assertEqual(f.request.headers['x-custom'], 'other-secret')
        self.g.public_address.assert_awaited_once_with('example.com', 443)
        for secret in ('custom-secret', 'other-secret', 'agent-key'):
            self.assertNotIn(secret, self.output.getvalue())
        client['mcps'].remove('custom-tools')
        self.assertTrue(self.g.blocked(f))
        denied = self.flow('/mcp/custom-tools')
        await self.g.requestheaders(denied)
        self.assertEqual(denied.response.status_code, 403)
        self.assertNotIn('other-secret', str(denied.request.headers))

    async def test_custom_mcp_still_rejects_private_destinations(self):
        client = self.g.clients['172.30.80.20']
        client['mcps'].append('private-tools')
        client['custom_mcps'] = {'private-tools': {'host': '127.0.0.1', 'port': 80,
                                                  'scheme': 'http', 'path': '/mcp'}}
        self.g.public_address.side_effect = ValueError('private address')
        f = self.flow('/mcp/private-tools')
        await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code, 403)

    async def test_dropping_mcp_revokes_existing_flow_and_new_requests(self):
        f = self.flow('/mcp/gmail')
        await self.g.requestheaders(f)
        self.assertFalse(self.g.blocked(f))
        self.g.clients['172.30.80.20'] = {**self.g.clients['172.30.80.20'], 'mcps': ['playwright']}
        self.assertTrue(self.g.blocked(f))
        denied = self.flow('/mcp/gmail')
        await self.g.requestheaders(denied)
        self.assertEqual(denied.response.status_code, 403)
        allowed = self.flow('/mcp/playwright')
        await self.g.requestheaders(allowed)
        self.assertIsNone(allowed.response)

    async def test_private_destinations_fail_closed(self):
        f=self.flow('/',8080);f.request.port=443;f.request.scheme='https';f.request.host='example.com'
        self.g.public_address.side_effect=ValueError('private')
        await self.g.requestheaders(f);self.assertEqual(f.response.status_code,403)

    async def test_subscription_inference_preserves_native_auth(self):
        f=self.flow('/v1/messages',8080);f.request.host='api.anthropic.com';f.request.port=443;f.request.scheme='https'
        f.request.headers['authorization']='Bearer subscription-token'
        await self.g.requestheaders(f)
        self.assertIsNone(f.response)
        self.assertEqual(f.request.headers['authorization'],'Bearer subscription-token')
        self.assertIn('inference',self.output.getvalue())
        self.assertNotIn('subscription-token',self.output.getvalue())

    async def test_response_and_query_secrets_are_redacted(self):
        f=self.flow('/health?code=secret-code');f.request.headers['Cookie']='session=secret-cookie'
        await self.g.requestheaders(f)
        f.response=http.Response.make(200,b'',{'set-cookie':'session=response-secret','x-request-id':'visible'})
        self.g.responseheaders(f)
        logs=self.output.getvalue()
        for value in ['secret-code','secret-cookie','response-secret']:self.assertNotIn(value,logs)
        self.assertIn('visible',logs);self.assertTrue(f.response.stream)

    async def test_custom_gateway_key_header_is_redacted(self):
        f=self.flow('/mcp/playwright');f.request.headers.pop('authorization')
        f.request.headers['X-Agent-Key']='agent-key'
        await self.g.requestheaders(f)
        self.assertNotIn('agent-key',self.output.getvalue())
        self.assertNotIn('x-agent-key',f.request.headers)
        self.assertEqual((f.request.host,f.request.port),('172.30.80.100',8931))

    async def test_connect_restricts_ports(self):
        f=self.flow('/',8080);f.request.port=22;await self.g.http_connect(f)
        self.assertEqual(f.response.status_code,403)

    async def test_monitor_blocks_registered_run_before_credentials_are_injected(self):
        self.g.policy['blocked_runs'] = ['run-a']
        f=self.flow()
        await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code,403)
        self.assertNotIn('provider-secret',str(f.request.headers))
        self.g.public_address.assert_not_awaited()

    async def test_monitor_blocks_mcp_upstream_hostname(self):
        self.g.policy['blocked_hosts'] = ['api.openai.com']
        f=self.flow()
        await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code,403)
        self.assertNotIn(f.id,self.g.active)

    async def test_audit_identity_survives_address_reassignment(self):
        f=self.flow('/health')
        await self.g.requestheaders(f)
        self.g.clients['172.30.80.20']={'name':'b','run_id':'run-b','role':'agent'}
        self.g.responseheaders(f)
        events=[json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertTrue(all(event['run_id']=='run-a' for event in events))
        self.assertTrue(all(event['schema_version']==1 for event in events))

    async def test_bad_policy_is_fail_closed(self):
        path=Path(self.temp.name)/'policy.json'
        path.write_text('{"schema_version": 1, "blocked_runs": "not-a-list"}')
        self.g.policy_file=path
        f=self.flow()
        with patch.object(gateway.os,'_exit',side_effect=SystemExit(70)):
            with self.assertRaises(SystemExit):
                await self.g.requestheaders(f)

    async def test_monitor_terminates_active_flow(self):
        f=self.flow()
        await self.g.requestheaders(f)
        f.live=True
        self.g.policy['blocked_runs']=['run-a']
        with patch.object(f,'kill',wraps=f.kill) as kill:
            task=asyncio.create_task(self.g.watch_policy())
            await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
            kill.assert_called_once()
        self.assertNotIn(f.id,self.g.active)

    async def test_policy_error_closes_gateway_instead_of_forwarding(self):
        f=self.flow('/',8080);f.request.port=443;f.request.scheme='https';f.request.host='example.com'
        self.g.public_address.side_effect=RuntimeError('injected policy failure')
        with patch.object(gateway.os,'_exit',side_effect=SystemExit(70)) as stop:
            with self.assertRaises(SystemExit):await self.g.requestheaders(f)
            stop.assert_called_once_with(70)

    async def confirm_setup(self, reply=None):
        """gmail's drive_trash_file needs confirmation; a fake approver answers `reply` (None: no approver)."""
        self.g.config['mcps']['gmail']['confirm_tools'] = ['drive_trash_file']
        self.g.approvals = Path(self.temp.name) / 'approvals'
        self.g.approvals.mkdir(exist_ok=True)
        self.asked = []
        if reply is None:
            return
        async def serve(reader, writer):
            self.asked.append(json.loads(await reader.readline()))
            writer.write(json.dumps(reply).encode() + b'\n'); await writer.drain(); writer.close()
        server = await asyncio.start_unix_server(serve, str(self.g.approvals / 'run-a.sock'))
        self.addAsyncCleanup(self._close, server)

    async def _close(self, server):
        server.close(); await server.wait_closed()

    async def mcp_call(self, body):
        f = self.flow('/mcp/gmail')
        f.request.content = body if isinstance(body, bytes) else json.dumps(body).encode()
        await self.g.requestheaders(f)
        self.assertIsNone(f.response)
        self.assertFalse(f.request.stream)
        await self.g.request(f)
        return f

    def trash(self, id=7):
        return {'jsonrpc': '2.0', 'id': id, 'method': 'tools/call',
                'params': {'name': 'drive_trash_file', 'arguments': {'file_id_or_url': 'abc'}}}

    async def test_confirm_tool_is_forwarded_only_after_the_approver_allows(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'allow'}})
        f = await self.mcp_call(self.trash())
        self.assertIsNone(f.response)
        self.assertEqual(f.request.headers['authorization'], 'Bearer gmail-secret')
        self.assertEqual(self.asked, [{'tool_name': 'mcp__gmail__drive_trash_file', 'tool_input': {'file_id_or_url': 'abc'},
                                       'mcp_server': 'gmail', 'permission_mode': 'mcp_confirmation'}])
        self.assertIn('"mcp_confirmation"', self.output.getvalue())

    async def test_denied_confirmation_answers_with_a_tool_error_and_never_forwards(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'deny', 'message': 'Declined in Slack.'}})
        f = await self.mcp_call(self.trash(9))
        reply = json.loads(f.response.content)
        self.assertEqual((f.response.status_code, reply['id'], reply['result']['isError']), (200, 9, True))
        self.assertIn('Declined in Slack.', reply['result']['content'][0]['text'])

    async def test_confirmation_fails_closed(self):
        await self.confirm_setup(None)
        f = await self.mcp_call(self.trash())
        self.assertIn('no approver', f.response.text)
        await self.confirm_setup({'ok': False, 'error': 'Approver unavailable: timeout'})
        f = await self.mcp_call(self.trash())
        self.assertIn('Approver unavailable', f.response.text)
        for body in (b'not json', [self.trash(1), self.trash(2)]):
            f = await self.mcp_call(body)
            self.assertEqual(f.response.status_code, 400)

    async def test_other_tools_and_messages_skip_confirmation(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'deny'}})
        for body in ({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'drive_list_folder', 'arguments': {}}},
                     {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, b''):
            f = await self.mcp_call(body)
            self.assertIsNone(f.response)
        self.assertEqual(self.asked, [])

    async def browser_call(self, arguments, name='browser_type'):
        (self.g.secrets / 'browser.env').write_text("# Coderbyte\nCODERBYTE_PASSWORD='p@ss w0rd'\n")
        f = self.flow('/mcp/playwright')
        f.request.content = json.dumps({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                                        'params': {'name': name, 'arguments': arguments}}).encode()
        await self.g.requestheaders(f)
        self.assertFalse(f.request.stream)
        await self.g.request(f)
        return f

    async def test_browser_secret_needs_a_reason_then_approval_then_gets_the_value(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'allow'}})
        f = await self.browser_call({'element': 'Password', 'ref': 'e9', 'text': 'CODERBYTE_PASSWORD'})
        self.assertIn('reason', json.loads(f.response.content)['result']['content'][0]['text'])
        self.assertEqual(self.asked, [])
        f = await self.browser_call({'element': 'Password', 'ref': 'e9', 'text': 'CODERBYTE_PASSWORD',
                                     'reason': 'Coderbyte login to fetch submissions'})
        self.assertIsNone(f.response)
        self.assertEqual(json.loads(f.request.content)['params']['arguments'],
                         {'element': 'Password', 'ref': 'e9', 'text': 'p@ss w0rd'})
        self.assertEqual(self.asked[0]['permission_mode'], 'browser_secret')
        self.assertEqual(self.asked[0]['tool_input']['reason'], 'Coderbyte login to fetch submissions')
        self.assertEqual(self.asked[0]['tool_input']['text'], 'CODERBYTE_PASSWORD')
        self.assertNotIn('p@ss', self.output.getvalue())

    async def test_denied_or_code_tools_never_get_the_value(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'deny', 'message': 'No.'}})
        f = await self.browser_call({'text': 'CODERBYTE_PASSWORD', 'reason': 'x'})
        self.assertIn('No.', json.loads(f.response.content)['result']['content'][0]['text'])
        f = await self.browser_call({'code': 'async () => "CODERBYTE_PASSWORD"', 'reason': 'x'}, name='browser_run_code_unsafe')
        self.assertIn('only be typed', json.loads(f.response.content)['result']['content'][0]['text'])
        self.assertEqual(len(self.asked), 1)

    async def test_browser_calls_without_secrets_pass_and_lose_reason(self):
        await self.confirm_setup({'ok': True, 'result': {'behavior': 'deny'}})
        f = await self.browser_call({'url': 'https://example.com', 'reason': 'just looking'}, name='browser_navigate')
        self.assertIsNone(f.response)
        self.assertEqual(json.loads(f.request.content)['params']['arguments'], {'url': 'https://example.com'})
        self.assertEqual(self.asked, [])

    def test_browser_responses_redact_values_even_split_or_encoded(self):
        value = "p@ss w0rd'"
        code = "fill('" + value.replace("'", "\\'") + "')"  # how Playwright echoes code
        body = json.dumps({'code': code, 'text': value, 'form': 'pw=' + quote_plus(value)}).encode()
        stream = self.g.redactor({'CODERBYTE_PASSWORD': value})
        cut = body.index(b'w0rd')  # a value split across two chunks
        out = stream(body[:cut]) + stream(body[cut:]) + stream(b'')
        self.assertNotIn(b'p@ss', out)
        self.assertNotIn(b'p%40ss', out)
        self.assertEqual(out.count(b'<secret>CODERBYTE_PASSWORD</secret>'), 3)

    async def test_version_reports_installed_commit_and_whether_this_process_runs_it(self):
        self.g.version_file = Path(self.temp.name) / 'version.json'
        f = self.flow('/version'); f.request.method = 'GET'
        await self.g.requestheaders(f)
        self.assertIsNone(json.loads(f.response.content)['gateway']['runs_installed_code'])
        self.g.version_file.write_text(json.dumps({'commit': 'a' * 40, 'gateway_code': dict(self.g.code)}))
        f = self.flow('/version'); f.request.method = 'GET'
        await self.g.requestheaders(f)
        body = json.loads(f.response.content)
        self.assertEqual((body['installed'], body['gateway']['runs_installed_code']), ({'commit': 'a' * 40}, True))
        self.g.version_file.write_text(json.dumps({'commit': 'b' * 40, 'gateway_code': {'gateway.py': 'other'}}))
        f = self.flow('/version'); f.request.method = 'GET'
        await self.g.requestheaders(f)
        self.assertFalse(json.loads(f.response.content)['gateway']['runs_installed_code'])
        f = self.flow('/version'); f.request.headers['authorization'] = 'Bearer wrong'
        await self.g.requestheaders(f)
        self.assertEqual(f.response.status_code, 401)

    async def test_routes_without_confirm_tools_still_stream(self):
        f = self.flow('/mcp/gmail')
        await self.g.requestheaders(f)
        self.assertTrue(f.request.stream)

class SSHRelayTests(unittest.IsolatedAsyncioTestCase):
    """The SSH relay, with a local echo server standing in for the granted host."""

    async def asyncSetUp(self):
        self.output=io.StringIO()
        log=logging.getLogger(self.id());log.handlers=[logging.StreamHandler(self.output)];log.setLevel(logging.INFO)
        self.client={'name':'a','run_id':'run-a','tool':'codex','role':'agent','mcps':[],'ssh':['example.com:22','box.example.com:2222']}
        self.g=gateway.Gateway({'clients':{'127.0.0.1':self.client},'mcps':{}},log)
        self.g.public_address=AsyncMock(return_value='8.8.8.8')
        async def echo(reader,writer):
            while data:=await reader.read(65536):
                writer.write(data);await writer.drain()
            writer.close()
        self.upstream=await asyncio.start_server(echo,'127.0.0.1',0)
        self.relay=await asyncio.start_server(self.g.ssh_tunnel,'127.0.0.1',0)
        self.dialed=[]
        real=asyncio.open_connection
        async def dial(host,port):
            self.dialed.append((host,port))
            return await real('127.0.0.1',self.upstream.sockets[0].getsockname()[1])
        self.real_open=real
        patcher=patch.object(gateway.asyncio,'open_connection',side_effect=dial);patcher.start();self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        for server in (self.relay,self.upstream):
            server.close()

    async def connect(self,target):
        reader,writer=await self.real_open('127.0.0.1',self.relay.sockets[0].getsockname()[1])
        writer.write(b'CONNECT '+target.encode()+b' HTTP/1.1\r\nHost: '+target.encode()+b'\r\n\r\n')
        head=await reader.readuntil(b'\r\n\r\n')
        return reader,writer,head

    def events(self):
        return [json.loads(line) for line in self.output.getvalue().splitlines()]

    async def test_granted_host_relays_bytes_to_the_checked_address_and_audits_totals(self):
        reader,writer,head=await self.connect('Example.com:22')
        self.assertTrue(head.startswith(b'HTTP/1.1 200'))
        writer.write(b'SSH-2.0-test\r\n');await writer.drain()
        self.assertEqual(await reader.readexactly(14),b'SSH-2.0-test\r\n')
        self.assertEqual(self.dialed,[('8.8.8.8',22)])  # resolved once; DNS cannot rebind afterwards
        writer.write_eof()
        self.assertEqual(await reader.read(),b'')
        writer.close()
        for _ in range(100):
            if any(e['event']=='tunnel_end' for e in self.events()):break
            await asyncio.sleep(0.01)
        end=next(e for e in self.events() if e['event']=='tunnel_end')
        self.assertEqual((end['sent'],end['received'],end['run_id']),(14,14,'run-a'))
        connect=next(e for e in self.events() if e['event']=='connect')
        self.assertEqual((connect['lane'],connect['host'],connect['port']),('ssh','example.com',22))
        self.assertEqual(self.g.tunnels,{})

    async def test_grants_carry_their_own_port(self):
        reader,writer,head=await self.connect('box.example.com:2222')
        self.assertTrue(head.startswith(b'HTTP/1.1 200'))
        writer.close()
        self.assertEqual(self.dialed,[('8.8.8.8',2222)])
        reader,writer,head=await self.connect('box.example.com:22')  # same host, ungranted port
        self.assertTrue(head.startswith(b'HTTP/1.1 403'))
        writer.close()

    async def test_ssh_capability_reaches_any_public_host_until_dropped(self):
        self.client['ssh_any']=True
        reader,writer,head=await self.connect('anything.example.org:2200')
        self.assertTrue(head.startswith(b'HTTP/1.1 200'))
        self.assertEqual(self.dialed,[('8.8.8.8',2200)])
        self.client['ssh_any']=False
        self.g.revoke_tunnels()
        self.assertEqual(await asyncio.wait_for(reader.read(),2),b'')
        writer.close()
        self.client['ssh_any']=True
        self.g.public_address.side_effect=ValueError('private')  # still public destinations only
        reader,writer,head=await self.connect('internal.example:22')
        self.assertTrue(head.startswith(b'HTTP/1.1 403'))
        writer.close()

    async def test_ungranted_hosts_ports_roles_and_private_addresses_are_refused(self):
        for target,setup in (('other.example:22',None),('example.com:2222',None),
                             ('example.com:22',lambda:self.client.update(role='browser')),
                             ('example.com:22',lambda:self.g.public_address.configure_mock(side_effect=ValueError('private')))):
            if setup:setup()
            reader,writer,head=await self.connect(target)
            self.assertTrue(head.startswith(b'HTTP/1.1 403'),target)
            self.assertIn('error',json.loads(await reader.read()))
            writer.close()
        self.assertEqual(self.dialed,[])
        self.assertEqual(sum(e['event']=='denied' for e in self.events()),4)

    async def test_ssh_networks_open_private_ranges_to_ssh_only(self):
        check=gateway.Gateway.public_address.__get__(self.g)
        with self.assertRaises(ValueError):
            await check('100.115.194.124',22)
        self.assertEqual(await check('100.115.194.124',22,['100.64.0.0/10']),'100.115.194.124')
        self.g.config['blocked_networks']=['100.115.0.0/16']  # an explicit block still wins
        with self.assertRaises(ValueError):
            await check('100.115.194.124',22,['100.64.0.0/10'])
        self.g.config['blocked_networks']=[]
        self.g.config['ssh_networks']=['100.64.0.0/10']
        self.client['ssh_any']=True
        reader,writer,head=await self.connect('100.115.194.124:22')
        self.assertEqual(self.g.public_address.call_args.args,('100.115.194.124',22,['100.64.0.0/10']))
        writer.close()

    async def test_blocked_run_is_refused(self):
        self.g.policy['blocked_runs']=['run-a']
        reader,writer,head=await self.connect('example.com:22')
        self.assertIn(b'Blocked by monitor policy',await reader.read())
        writer.close()

    async def test_dropping_the_grant_or_blocking_the_host_closes_open_tunnels(self):
        for revoke in (lambda:self.client.update(ssh=[]),lambda:self.g.policy.update(blocked_hosts=['example.com'])):
            self.client['ssh']=['example.com:22'];self.g.policy['blocked_hosts']=[]
            reader,writer,head=await self.connect('example.com:22')
            writer.write(b'x');await writer.drain()
            self.assertEqual(await reader.readexactly(1),b'x')
            revoke()
            self.g.revoke_tunnels()
            self.assertEqual(await asyncio.wait_for(reader.read(),2),b'')
            writer.close()
        self.assertEqual(sum(e['event']=='terminated' for e in self.events()),2)

    async def test_malformed_request_is_rejected(self):
        reader,writer=await self.real_open('127.0.0.1',self.relay.sockets[0].getsockname()[1])
        writer.write(b'GET / HTTP/1.1\r\n\r\n')
        self.assertTrue((await reader.read()).startswith(b'HTTP/1.1 400'))
        writer.close()


if __name__=='__main__':unittest.main()
