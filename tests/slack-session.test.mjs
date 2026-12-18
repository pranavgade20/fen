import test from 'node:test';
import assert from 'node:assert/strict';
import {chmodSync, mkdtempSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {loadSessions} from '../images/slack-session.mjs';

const session = {subdomain: 'example-team', token: 'xoxc-fake', cookie: 'xoxd-fake%2B%2F%3D'};
const history = 'conversations.history';
const page = {ok: true, messages: [{text: 'sample'}], response_metadata: {next_cursor: 'next'}};

function directory(t) {
  const dir = mkdtempSync(join(tmpdir(), 'fen-test-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  return dir;
}

function client(t) {
  const dir = directory(t);
  writeFileSync(join(dir, 'example'), JSON.stringify(session), {mode: 0o600});
  return loadSessions(dir).get('example');
}

test('reads go straight to a workspace as a single multipart POST', async t => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (...args) => {
    calls.push(new Request(...args));
    return Response.json(page);
  });
  const result = await client(t).read(history, {
    channel: 'C123', cursor: 'page/2=', inclusive: false, limit: 28, latest: '123.000001', oldest: undefined,
  });
  assert.deepEqual(result, page);
  assert.equal(calls.length, 1);
  const [request] = calls;
  assert.equal(request.method, 'POST');
  assert.equal(request.url, 'https://example-team.slack.com/api/conversations.history');
  assert.equal(request.redirect, 'error');
  assert.equal(request.headers.get('authorization'), null);
  assert.equal(request.headers.get('cookie'), 'd=' + session.cookie);
  assert.equal(request.headers.get('origin'), 'https://app.slack.com');
  assert.match(request.headers.get('content-type'), /^multipart\/form-data; boundary=/);
  assert.deepEqual(Object.fromEntries(await request.formData()), {
    channel: 'C123', token: session.token, cursor: 'page/2=', inclusive: 'false', limit: '28', latest: '123.000001',
  });
});

test('rate limits, server errors and expired sessions never trigger a fallback', async t => {
  const api = client(t);
  for (const [status, error, pattern] of [[503, '', /503/], [429, '', /rate limit/],
    [200, 'invalid_auth', /Refresh/], [200, 'not_in_channel', /not_in_channel/]]) {
    const mock = t.mock.method(globalThis, 'fetch', async () => Response.json({ok: false, error}, {status}));
    await assert.rejects(api.read(history), pattern);
    assert.equal(mock.mock.callCount(), 1);
    mock.mock.restore();
  }
});

test('the read client rejects all other API methods and destinations', async t => {
  const api = client(t);
  const mock = t.mock.method(globalThis, 'fetch', assert.fail);
  for (const method of ['chat.postMessage', 'chat.scheduleMessage', 'chat.postEphemeral', 'chat.update',
    'files.upload', 'conversations.join', 'drafts.create', 'drafts.send', 'unknown', 'conversations.history?x=1',
    'https://hooks.slack.com/services/example', '../chat.postMessage']) {
    await assert.rejects(api.read(method), /not allowed/);
  }
  assert.equal(mock.mock.callCount(), 0);
});

test('only private Slack files get session credentials, with no redirects and a size limit', async t => {
  const api = client(t);
  const url = 'https://files.slack.com/files-pri/T-F/download/report.txt';
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (...args) => {
    calls.push(new Request(...args));
    return new Response('report');
  });
  for (const bad of ['http://files.slack.com/files-pri/T-F/test', 'https://files.slack.com/upload/v1/test',
    'https://files.slack.com.evil.test/files-pri/test', url + '/../../../../send']) {
    await assert.rejects(api.download({url_private: bad}), /Invalid/);
  }
  await assert.rejects(api.download({url_private: url, size: 104857601}), /100 MB/);
  assert.equal(calls.length, 0);
  assert.equal(await api.download({url_private: url, size: 6}), Buffer.from('report').toString('base64'));
  assert.equal(calls[0].url, url);
  assert.equal(calls[0].method, 'GET');
  assert.equal(calls[0].headers.get('authorization'), 'Bearer ' + session.token);
  assert.equal(calls[0].headers.get('cookie'), 'd=' + session.cookie);
  assert.equal(calls[0].redirect, 'error');
  await assert.rejects(api.download({url_private: url, size: 99}), /size mismatch/);
});

test('each workspace uses its own session and no secret fields are enumerable', async t => {
  const dir = directory(t);
  writeFileSync(join(dir, 'one'), JSON.stringify(session), {mode: 0o600});
  writeFileSync(join(dir, 'two'), JSON.stringify({
    subdomain: 'other', token: 'xoxc-other', cookie: 'xoxd-other',
  }), {mode: 0o600});
  writeFileSync(join(dir, '.tmp'), 'ignored');
  const sessions = loadSessions(dir);
  assert.deepEqual([...sessions.keys()], ['one', 'two']);
  assert.doesNotMatch(JSON.stringify([...sessions]), /xox/);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (...args) => {
    const request = new Request(...args);
    calls.push([new URL(request.url).host, request.headers.get('cookie'), (await request.formData()).get('token')]);
    return Response.json(page);
  });
  await sessions.get('one').read(history);
  await sessions.get('two').read(history);
  assert.deepEqual(calls, [['example-team.slack.com', 'd=' + session.cookie, session.token],
    ['other.slack.com', 'd=xoxd-other', 'xoxc-other']]);
});

test('missing, malformed or public sessions fail without printing secrets', t => {
  const dir = directory(t);
  assert.throws(() => loadSessions(dir), /Configure a workspace/);
  const path = join(dir, 'test');
  for (const data of ['bad xoxc-fake', JSON.stringify({...session, subdomain: 'example.test/path'}),
    JSON.stringify({...session, cookie: 'xoxd-bad; other=value'}), JSON.stringify({...session, token: 'xoxp-test'})]) {
    writeFileSync(path, data, {mode: 0o600});
    assert.throws(() => loadSessions(dir), e => /Invalid Slack session/.test(e.message) && !e.message.includes('xox'));
  }
  writeFileSync(path, JSON.stringify(session));
  chmodSync(path, 0o644);
  assert.throws(() => loadSessions(dir), /Invalid Slack session/);
  chmodSync(path, 0o600);
  symlinkSync(path, join(dir, 'link'));
  assert.throws(() => loadSessions(dir), /Invalid Slack session/);
});
