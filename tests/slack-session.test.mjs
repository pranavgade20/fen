import test from 'node:test';
import assert from 'node:assert/strict';
import {chmodSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {loadSlack, sessionFetch, workspaceClient} from '../images/slack-session.mjs';

const session = {subdomain: 'example-team', token: 'xoxc-fake', cookie: 'xoxd-fake%2B%2F%3D'};
const history = 'https://slack.com/api/conversations.history';
const oauth = {headers: {authorization: 'Bearer xoxp-test'}, redirect: 'error'};
const page = {ok: true, messages: [{text: 'sample'}], response_metadata: {next_cursor: 'next'}};

test('retries a failed OAuth read as a workspace multipart POST and returns its page unchanged', async () => {
  const calls = [];
  const send = sessionFetch(session, false, async (input, init) => {
    const request = new Request(input, init);
    calls.push(request);
    if (calls.length === 1) {
      assert.equal(request.headers.get('authorization'), 'Bearer xoxp-test');
      assert.equal(request.headers.get('cookie'), null);
      assert.equal((await request.formData()).get('channel'), 'C123');
      return Response.json({ok: false, error: 'internal_error'});
    }
    assert.equal(request.method, 'POST');
    assert.equal(request.url, 'https://example-team.slack.com/api/conversations.history');
    assert.equal(request.redirect, 'error');
    assert.equal(request.headers.get('authorization'), null);
    assert.equal(request.headers.get('cookie'), 'd=' + session.cookie);
    assert.match(request.headers.get('content-type'), /^multipart\/form-data; boundary=/);
    assert.deepEqual(Object.fromEntries(await request.formData()), {
      channel: 'C123', token: session.token, cursor: 'page/2=', inclusive: 'false', limit: '28', latest: '123.000001',
    });
    return Response.json(page);
  });
  const response = await send(history + '?cursor=page%2F2%3D', {...oauth, method: 'POST',
    body: new URLSearchParams({channel: 'C123', inclusive: 'false', latest: '123.000001', limit: 28})});
  assert.deepEqual(await response.json(), page);
  assert.equal(calls.length, 2);
});

test('success, authorization errors, invalid arguments and rate limits return the original response', async () => {
  for (const [status, body] of [[200, page], [403, {}], [429, {}],
    ...['ratelimited', 'request_timeout', 'missing_scope', 'invalid_auth', 'token_revoked', 'not_in_channel', 'invalid_cursor']
      .map(error => [200, {ok: false, error}])]) {
    const response = Response.json(body, {status, headers: {'retry-after': '60'}});
    let calls = 0;
    const send = sessionFetch(session, false, async () => { calls++; return response; });
    assert.equal(await send(history, oauth), response);
    assert.equal(calls, 1);
    assert.deepEqual(await response.json(), body);
  }
});

test('network and server errors allow one direct attempt, never retry a cancelled read', async () => {
  for (const failure of [() => { throw new TypeError('fetch failed'); }, () => new Response(null, {status: 503})]) {
    let calls = 0;
    const send = sessionFetch(session, false, async () => {
      if (++calls === 1) return failure();
      return Response.json({ok: false, error: 'invalid_auth'});
    });
    assert.equal((await (await send(history, oauth)).json()).error, 'invalid_auth');
    assert.equal(calls, 2);
  }
  const controller = new AbortController();
  let calls = 0;
  const send = sessionFetch(session, false, async () => {
    calls++;
    controller.abort();
    throw new TypeError('cancelled');
  });
  await assert.rejects(send(history, {...oauth, signal: controller.signal}), /cancelled/);
  assert.equal(calls, 1);
});

test('session-only reads preserve query and JSON values and replace any token', async () => {
  const send = sessionFetch(session, true, async (url, init) => {
    assert.equal(url, 'https://example-team.slack.com/api/conversations.replies');
    return Response.json(Object.fromEntries(init.body));
  });
  const url = 'https://slack.com/api/conversations.replies?channel=C1';
  assert.deepEqual(await (await send(url + '&ts=8.000001', oauth)).json(),
    {channel: 'C1', ts: '8.000001', token: session.token});
  assert.deepEqual(await (await send(url, {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({ts: '8.000001', token: 'xoxp-test', limit: 5, inclusive: true})})).json(),
    {channel: 'C1', ts: '8.000001', token: session.token, limit: '5', inclusive: 'true'});
});

test('no user client forwards writes, unknown API calls or untrusted destinations', async () => {
  const calls = [];
  for (const [credential, direct] of [[session, true], [session, false], [undefined, false]]) {
    const send = sessionFetch(credential, direct, req => calls.push(req));
    for (const url of ['https://slack.com/api/chat.postMessage', 'https://slack.com/api/chat.scheduleMessage',
      'https://slack.com/api/chat.postEphemeral', 'https://slack.com/api/chat.update', 'https://slack.com/api/files.upload',
      'https://slack.com/api/conversations.join', 'https://slack.com/api/drafts.create', 'https://slack.com/api/drafts.send',
      'https://hooks.slack.com/services/example', 'https://files.slack.com/upload/v1/test',
      'https://slack.com.evil.test/api/conversations.history', 'https://slack.com/api/unknown',
      'http://slack.com/api/conversations.history']) {
      for (const method of ['GET', 'POST']) {
        await assert.rejects(send(url, {...oauth, method}), /not allowed/);
      }
    }
    await assert.rejects(send(history, {...oauth, method: 'DELETE'}), /not allowed/);
  }
  assert.equal(calls.length, 0);
});

test('only OAuth GET requests may download private Slack files', async () => {
  const url = 'https://files.slack.com/files-pri/T-F/download/report.txt';
  const calls = [];
  const send = sessionFetch(session, false, req => calls.push(req));
  await assert.rejects(send(url, {...oauth, method: 'POST'}), /not allowed/);
  await assert.rejects(sessionFetch(session, true, req => calls.push(req))(url, oauth), /OAuth/);
  await send(url, oauth);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].headers.get('cookie'), null);
  assert.equal(calls[0].redirect, 'error');
});

function directories(t) {
  const dir = mkdtempSync(join(tmpdir(), 'fen-test-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const env = {SLACK_TOKEN_TYPE: 'user', SLACK_TOKEN_DIR: join(dir, 'tokens'), SLACK_SESSION_DIR: join(dir, 'sessions')};
  mkdirSync(env.SLACK_SESSION_DIR);
  mkdirSync(env.SLACK_TOKEN_DIR);
  return env;
}

function loadConfig(env) {
  const workspaces = readdirSync(env.SLACK_TOKEN_DIR).map(name => ({
    name, token: readFileSync(join(env.SLACK_TOKEN_DIR, name), 'utf8').trim(),
  }));
  assert.ok(workspaces.length && workspaces.every(w => w.token.startsWith('xoxp-')));
  return {workspaces};
}

test('session-only and mixed workspaces stay isolated and OAuth-only reads use no session', async t => {
  const env = directories(t);
  writeFileSync(join(env.SLACK_SESSION_DIR, 'one'), JSON.stringify(session), {mode: 0o600});
  const only = await loadSlack(loadConfig, env);
  assert.deepEqual(only.config.workspaces.map(w => w.name), ['one']);
  assert.deepEqual(readdirSync(env.SLACK_TOKEN_DIR), []);
  writeFileSync(join(env.SLACK_TOKEN_DIR, 'two'), 'xoxp-two');
  writeFileSync(join(env.SLACK_TOKEN_DIR, 'three'), 'xoxp-three');
  writeFileSync(join(env.SLACK_SESSION_DIR, 'two'), JSON.stringify({
    subdomain: 'other', token: 'xoxc-other', cookie: 'xoxd-other',
  }), {mode: 0o600});
  const {config, sessions} = await loadSlack(loadConfig, env);
  class Client {
    constructor(token, options) { this.token = token; this.fetch = options.fetch; }
  }
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (input, init) => {
    const req = new Request(input, init);
    calls.push([new URL(req.url).host, req.headers.get('cookie')]);
    return new Response(null, {status: 502});
  });
  const clients = Object.fromEntries(config.workspaces.map(w => [w.name, workspaceClient(Client, w, [], sessions)]));
  await clients.three.fetch(history);
  assert.equal(clients.two.token, 'xoxp-two');
  await clients.one.fetch(history);
  await clients.two.fetch(history);
  assert.deepEqual(calls, [['slack.com', null], ['example-team.slack.com', 'd=' + session.cookie], ['slack.com', null], ['other.slack.com', 'd=xoxd-other']]);
  assert.throws(() => workspaceClient(Client, {name: 'one'}, ['chat.postMessage'], sessions), /read-only/);
  assert.throws(() => workspaceClient(class {}, {name: 'one'}, [], sessions), /fetch option/);
});

test('malformed or public session files fail without printing secrets and are ignored by bot mode', async t => {
  const env = directories(t);
  const file = join(env.SLACK_SESSION_DIR, 'test');
  for (const data of ['bad xoxc-fake', JSON.stringify({...session, subdomain: 'example.test/path'}),
    JSON.stringify({...session, cookie: 'xoxd-bad; other=value'})]) {
    writeFileSync(file, data, {mode: 0o600});
    await assert.rejects(loadSlack(loadConfig, env), e => /Invalid Slack session/.test(e.message) && !e.message.includes('xox'));
  }
  writeFileSync(file, JSON.stringify(session));
  chmodSync(file, 0o644);
  await assert.rejects(loadSlack(loadConfig, env), /Invalid Slack session/);
  const bot = await loadSlack(() => ({token: 'xoxb-test'}), {...env, SLACK_TOKEN_TYPE: 'bot'});
  assert.equal(bot.sessions.size, 0);
  assert.equal(bot.config.token, 'xoxb-test');
});
