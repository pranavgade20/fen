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
        cfg={'clients':{'172.30.80.20':{'name':'a','run_id':'run-a','tool':'codex','role':'agent','browser_ip':'172.30.80.100','mcps':['playwright','gmail']},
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

    async def test_unknown_mcp_cannot_route(self):
        f=self.flow('/mcp/../../gmail');await self.g.requestheaders(f);self.assertEqual(f.response.status_code,403)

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

    async def test_routes_without_confirm_tools_still_stream(self):
        f = self.flow('/mcp/gmail')
        await self.g.requestheaders(f)
        self.assertTrue(f.request.stream)

if __name__=='__main__':unittest.main()
