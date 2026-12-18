// Run on stdin in fen-slack:local with --network none. Exercise the actual
// external slack-mcp config, client and tool via the SDK, without credentials.
import assert from 'node:assert/strict';
import {mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {InMemoryTransport} from '@modelcontextprotocol/sdk/inMemory.js';
import {loadConfig} from './dist/src/config.js';
import {SlackClient} from './dist/src/client.js';
import {createServer, newCache} from './dist/src/server.js';
import {loadSlack, workspaceClient} from './slack-session.mjs';
import {registerDraftTool} from './slack-drafts.mjs';

const root = mkdtempSync('/tmp/slack-image-');
const env = {SLACK_TOKEN_TYPE: 'user', SLACK_READ_CHANNELS: '*',
  SLACK_TOKEN_DIR: root + '/tokens', SLACK_SESSION_DIR: root + '/sessions'};
mkdirSync(env.SLACK_TOKEN_DIR);
mkdirSync(env.SLACK_SESSION_DIR);
writeFileSync(env.SLACK_SESSION_DIR + '/example', JSON.stringify({
  subdomain: 'example-team', token: 'xoxc-fake', cookie: 'xoxd-fake%3D',
}), {mode: 0o600});

async function checkDrafts(client, log) {
  const requests = [];
  let response = {ok: true, draft: {id: 'Dr123'}};
  globalThis.fetch = async (...args) => {
    requests.push(new Request(...args));
    if (response instanceof Error) throw response;
    return Response.json(response);
  };
  const draft = {workspace: 'example', channel_id: 'C123', text: 'First line\nSecond line'};
  const create = args => client.callTool({name: 'create_draft', arguments: {...draft, ...args}});
  for (const invalid of [{send: true}, {method: 'chat.postMessage'}, {post_at: 123}, {broadcast: true},
      {workspace: 'other'}, {channel_id: 'U123'}, {text: '  '}, {thread_ts: 'invalid'}]) {
    assert.ok((await create(invalid)).isError);
  }
  assert.equal(requests.length, 0);
  for (const args of [{}, {channel_id: 'D123', thread_ts: '1720000000.123456'}]) {
    const result = await create(args);
    assert.ok(!result.isError, JSON.stringify(result.content));
    const saved = JSON.parse(result.content[0].text);
    assert.equal(saved.sent, false);
    assert.equal(saved.draft_id, 'Dr123');
    const req = requests.at(-1);
    assert.equal(req.url, 'https://example-team.slack.com/api/drafts.create');
    assert.equal(req.method, 'POST');
    assert.equal(req.redirect, 'error');
    assert.equal(req.headers.get('authorization'), null);
    assert.equal(req.headers.get('cookie'), 'd=xoxd-fake%3D');
    const fields = await req.formData();
    assert.deepEqual([...fields.keys()].sort(), ['blocks', 'client_msg_id', 'destinations', 'file_ids', 'is_from_composer', 'token']);
    assert.equal(fields.get('token'), 'xoxc-fake');
    assert.deepEqual(JSON.parse(fields.get('destinations')), [args.thread_ts ? {...args, broadcast: false} : {channel_id: 'C123'}]);
    assert.equal(JSON.parse(fields.get('blocks'))[0].elements[0].elements[0].text, draft.text);
  }
  assert.equal(requests.length, 2);
  for (response of [{ok: true}, {ok: false, error: 'attached_draft_exists'}, new Error('xoxc-fake')]) {
    const count = requests.length;
    const result = await create({});
    assert.ok(result.isError);
    assert.equal(requests.length, count + 1);
    assert.doesNotMatch(JSON.stringify([result, log]), /xox|First line/);
  }
}

async function check(oauth, drafts) {
  if (oauth) writeFileSync(env.SLACK_TOKEN_DIR + '/example', 'xoxp-fake', {mode: 0o600});
  const calls = [];
  globalThis.fetch = async (...args) => {
    const req = new Request(...args);
    const url = new URL(req.url);
    calls.push(url.host);
    if (url.host === 'slack.com') {
      assert.ok(oauth);
      assert.equal(req.headers.get('cookie'), null);
      return new Response(null, {status: 503});
    }
    assert.equal(url.origin, 'https://example-team.slack.com');
    assert.equal(req.headers.get('cookie'), 'd=xoxd-fake%3D');
    assert.equal(req.headers.get('authorization'), null);
    assert.equal((await req.formData()).get('token'), 'xoxc-fake');
    return Response.json({ok: true, channels: [], members: [], user_id: 'U01234567',
      team_id: 'T01234567', response_metadata: {next_cursor: ''}});
  };
  const {config, sessions} = await loadSlack(loadConfig, env);
  const example = workspaceClient(SlackClient, config.workspaces[0], [], sessions);
  const server = createServer({example}, config, {remote: true, cache: {example: newCache()}, log() {}});
  const log = [];
  registerDraftTool(server, sessions, event => log.push(event), {...env, FEN_SLACK_USER_DRAFTS: drafts});
  const client = new Client({name: 'fen-test', version: '1'});
  const [left, right] = InMemoryTransport.createLinkedPair();
  try {
    await server.connect(left);
    await client.connect(right);
    const names = (await client.listTools()).tools.map(tool => tool.name);
    assert.equal(names.includes('create_draft'), drafts === 'true');
    assert.ok(!names.some(name => ['post_message', 'schedule_message', 'upload_file', 'send_message'].includes(name)));
    const result = await client.callTool({name: 'list_channels', arguments: {workspace: 'example'}});
    assert.ok(!result.isError, JSON.stringify(result.content));
    assert.deepEqual(calls.slice(0, oauth ? 2 : 1), oauth
      ? ['slack.com', 'example-team.slack.com'] : ['example-team.slack.com']);
    if (drafts === 'true') await checkDrafts(client, log);
  } finally {
    await client.close();
    await server.close();
  }
}

try {
  await check(false);
  await check(false, 'true');
  await check(true, 'true');
  console.log('Slack MCP session, OAuth fallback and draft checks passed.');
} finally {
  rmSync(root, {recursive: true, force: true});
}
