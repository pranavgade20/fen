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

function client(t, cookie = session.cookie) {
  const dir = directory(t);
  writeFileSync(join(dir, 'example'), JSON.stringify({...session, cookie}), {mode: 0o600});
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

test('two-label workspace requests keep both labels in the Slack host', async t => {
  const dir = directory(t);
  const origins = [];
  t.mock.method(globalThis, 'fetch', async url => {
    origins.push(url);
    return Response.json(page);
  });
  for (const subdomain of ['mats-research.enterprise', 'example.region-2']) {
    const name = subdomain.split('.')[0];
    writeFileSync(join(dir, name), JSON.stringify({...session, subdomain}), {mode: 0o600});
    await loadSessions(dir).get(name).read(history);
  }
  assert.deepEqual(origins, ['https://mats-research.enterprise.slack.com/api/conversations.history',
    'https://example.region-2.slack.com/api/conversations.history']);
});

test('session files reject invalid or extra host labels', t => {
  const dir = directory(t);
  for (const subdomain of ['.team', 'team.', 'team.-zone', 'team.zone-', 'team.zone.extra',
    'team.' + 'a'.repeat(64), 'team.zone/other', 'team.zone@other']) {
    writeFileSync(join(dir, 'team'), JSON.stringify({...session, subdomain}), {mode: 0o600});
    assert.throws(() => loadSessions(dir), /Invalid Slack session/);
  }
});

test('decoded and percent-encoded cookies produce the same request header', async t => {
  const cookies = [];
  t.mock.method(globalThis, 'fetch', async (...args) => {
    cookies.push(new Request(...args).headers.get('cookie'));
    return Response.json(page);
  });
  for (const value of [session.cookie, 'xoxd-fake+/=', 'xoxd-fake%2B/=']) {
    await client(t, value).read(history);
  }
  assert.deepEqual(cookies, Array(3).fill('d=' + session.cookie));
});

test('session errors identify the method and exact reason without leaking Slack response details', async t => {
  const api = client(t);
  for (const error of ['invalid_auth', 'not_authed', 'token_expired', 'token_revoked', 'account_inactive']) {
    const mock = t.mock.method(globalThis, 'fetch', async () => Response.json({
      ok: false, error, detail: session.token, response_metadata: {messages: [session.cookie]},
    }));
    await assert.rejects(api.read('users.list'), e => {
      assert.ok(e.message.includes(`users.list failed (${error})`));
      assert.doesNotMatch(e.message, /xox/);
      return true;
    });
    assert.equal(mock.mock.callCount(), 1);
    mock.mock.restore();
  }
});

test('rate limits and other Slack errors never trigger a fallback', async t => {
  const api = client(t);
  for (const [status, error, pattern] of [[503, '', /503/], [429, '', /rate limit/],
    [200, session.token, /unknown_error/], [200, 'not_in_channel', /not_in_channel/]]) {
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

test('automatic workspace names can use the full Slack subdomain', t => {
  const dir = directory(t);
  const subdomain = '3' + 'a'.repeat(62);
  writeFileSync(join(dir, subdomain), JSON.stringify({...session, subdomain}), {mode: 0o600});
  writeFileSync(join(dir, subdomain + 'a'), 'ignored');
  assert.deepEqual([...loadSessions(dir).keys()], [subdomain]);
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

test('sessions without a usable cookie fail before making any requests', t => {
  const dir = directory(t);
  const fetch = t.mock.method(globalThis, 'fetch', assert.fail);
  for (const cookie of [undefined, null, '', '...', 'xoxd-placeholder', 'xoxd-fake%2', 'xoxd-fake%ZZ']) {
    writeFileSync(join(dir, 'example'), JSON.stringify({...session, cookie}), {mode: 0o600});
    assert.throws(() => loadSessions(dir), e => /Invalid Slack session/.test(e.message) && !e.message.includes('xox'));
  }
  assert.equal(fetch.mock.callCount(), 0);
});

test('missing, malformed or public sessions fail without printing secrets', t => {
  const dir = directory(t);
  assert.throws(() => loadSessions(dir), /Configure a workspace/);
  const path = join(dir, 'test');
  for (const data of ['bad xoxc-fake', JSON.stringify({...session, subdomain: 'example.test/path'}),
    JSON.stringify({...session, token: 'xoxc-placeholder'}),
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
