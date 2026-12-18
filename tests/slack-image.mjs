// Run on stdin in fen-slack-user:local with --network none. Drive the real
// MCP server and SDK with simulated Slack responses and no live credentials.
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {InMemoryTransport} from '@modelcontextprotocol/sdk/inMemory.js';
import {loadSessions} from './slack-session.mjs';
import {userService} from './slack-user.mjs';

const root = mkdtempSync('/tmp/slack-image-');
writeFileSync(root + '/example', JSON.stringify({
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

const reads = ['list_channels', 'find_users', 'read_channel', 'read_thread', 'export_channels', 'download_file', 'search_messages'];

async function checkReads(client) {
  const calls = [];
  const parent = {user: 'U123', text: 'parent', ts: '1720000000.000001', reply_count: 1};
  const reply = {user: 'U123', text: 'reply', ts: '1720000001.000001', thread_ts: parent.ts};
  const older = {user: 'U123', text: 'older', ts: '1710000000.000001', files: [{id: 'F123', name: 'report.txt'}]};
  const page = (fields, next_cursor = '') => Response.json({ok: true, ...fields, response_metadata: {next_cursor}});
  globalThis.fetch = async (...args) => {
    const req = new Request(...args);
    const url = new URL(req.url);
    assert.equal(req.headers.get('cookie'), 'd=xoxd-fake%3D');
    assert.equal(req.redirect, 'error');
    if (url.host === 'files.slack.com') {
      calls.push({method: 'GET'});
      return new Response('report');
    }
    assert.equal(req.method, 'POST');
    assert.equal(url.origin, 'https://example-team.slack.com');
    const {token, ...fields} = Object.fromEntries(await req.formData());
    assert.equal(token, 'xoxc-fake');
    const method = url.pathname.slice(5);
    calls.push({method, fields});
    switch (method) {
      case 'users.list':
        return fields.cursor ? page({members: [{id: 'U123', name: 'ada', real_name: 'Ada Lovelace'}]})
          : page({members: []}, 'more-users');
      case 'users.conversations':
        return page({channels: [{id: 'D123', is_im: true, user: 'U123'}, {id: 'C123', name: 'ops'}]});
      case 'conversations.history':
        return fields.cursor ? page({messages: [older]}) : page({messages: [parent]}, 'older');
      case 'conversations.replies':
        assert.equal(fields.ts, parent.ts);
        return fields.cursor ? page({messages: [reply]}) : page({messages: [parent]}, 'replies');
      case 'search.messages':
        return page({messages: {total: 1, matches: [{...parent, channel: {id: 'C123', name: 'ops'}}]}});
      case 'files.info':
        return page({file: {id: fields.file, name: 'report.txt', size: 6, mimetype: 'text/plain',
          shares: {private: {[fields.file === 'F123' ? 'D123' : 'G999']: []}},
          url_private_download: 'https://files.slack.com/files-pri/T-F/download/report.txt'}});
      default: assert.fail(method);
    }
  };
  const call = (name, args) => client.callTool({name, arguments: {workspace: 'example', ...args}});
  async function read(name, args) {
    const result = await call(name, args);
    assert.ok(!result.isError, JSON.stringify(result.content));
    return JSON.parse(result.content[0].text);
  }
  assert.equal((await read('list_channels')).channels[0].name, '@Ada Lovelace');
  assert.equal((await read('find_users', {query: 'Lovelace ADA'})).users[0].mention, '<@U123>');
  const history = await read('read_channel', {channel: 'U123', limit: 28, latest: parent.ts, include_replies: true});
  assert.equal(history.channel.id, 'D123');
  assert.equal(history.next_cursor, 'older');
  assert.equal(history.messages[0].replies.length, 1);
  assert.equal(history.messages[0].replies[0].permalink,
    'https://example-team.slack.com/archives/D123/p1720000001000001?thread_ts=1720000000.000001&cid=D123');
  assert.deepEqual(calls.find(c => c.method === 'conversations.history').fields,
    {channel: 'D123', inclusive: 'true', limit: '28', latest: parent.ts});
  const thread = await read('read_thread', {channel: '@Ada Lovelace', ts: parent.ts});
  assert.deepEqual(thread.messages.map(m => m.text), ['parent', 'reply']);
  const exported = await read('export_channels', {channels: ['#ops', 'D123']});
  assert.deepEqual(exported.channels[0].messages.map(m => m.text), ['older', 'parent']);
  assert.equal(exported.channels[1].messages[0].files[0].id, 'F123');
  assert.equal(exported.channels[1].truncated, false);
  assert.equal((await read('export_channels', {channels: ['#ops'], max_messages: 1})).channels[0].truncated, true);
  assert.equal((await read('search_messages', {query: 'in:ops'})).matches[0].author, 'Ada Lovelace');
  const file = await call('download_file', {file_id: 'F123'});
  assert.equal(file.content[1].resource.blob, Buffer.from('report').toString('base64'));
  assert.ok((await call('download_file', {file_id: 'F999'})).isError);
  assert.equal(calls.filter(c => c.method === 'GET').length, 1);
  assert.equal(calls.filter(c => c.method === 'users.list').length, 2);
  const count = calls.length;
  assert.ok((await call('read_channel', {channel: 'C999'})).isError);
  assert.ok((await call('read_channel', {channel: 'C123', method: 'chat.postMessage'})).isError);
  assert.equal(calls.length, count);
}

async function check(drafts) {
  const log = [];
  const server = userService(loadSessions(root), drafts)(event => log.push(event));
  const client = new Client({name: 'fen-test', version: '1'});
  const [left, right] = InMemoryTransport.createLinkedPair();
  try {
    await server.connect(left);
    await client.connect(right);
    const names = (await client.listTools()).tools.map(tool => tool.name);
    assert.deepEqual(names, drafts ? [...reads, 'create_draft'] : reads);
    let requests = 0;
    globalThis.fetch = async () => { requests++; throw new Error('Unexpected request'); };
    const blocked = ['post_message', 'schedule_message', 'upload_file', 'send_message'];
    if (!drafts) blocked.push('create_draft');
    for (const name of blocked) {
      const result = await client.callTool({name, arguments: {workspace: 'example', channel_id: 'D123', text: 'test'}});
      assert.ok(result.isError, name);
    }
    assert.equal(requests, 0);
    await checkReads(client);
    if (drafts) await checkDrafts(client, log);
    assert.doesNotMatch(JSON.stringify(log), /xox|First line|Ada Lovelace|in:ops/);
  } finally {
    await client.close();
    await server.close();
  }
}

try {
  await check();
  await check(true);
  console.log('All Slack user MCP tools passed offline checks.');
} finally {
  rmSync(root, {recursive: true, force: true});
}
