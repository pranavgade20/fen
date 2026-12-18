import {lstatSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

const workspace = /^[a-z][a-z0-9-]{0,31}$/;
const sessionHandle = name => 'xoxp-fen-session-' + name;
// Fen also gives the gateway this allowlist for all slack_user egress.
const reads = new Set(JSON.parse(readFileSync(new URL('./slack-reads.json', import.meta.url), 'utf8')));

function readSession(path) {
  try {
    const file = lstatSync(path);
    if (!file.isFile() || (file.mode & 0o077)) throw new Error();
    const {subdomain, token, cookie} = JSON.parse(readFileSync(path, 'utf8'));
    if (typeof subdomain !== 'string' || !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(subdomain)
        || typeof token !== 'string' || !/^xoxc-[A-Za-z0-9_-]+$/.test(token)
        || typeof cookie !== 'string' || !/^xoxd-(?:[A-Za-z0-9+/=_-]|%[0-9a-fA-F]{2})+$/.test(cookie)) {
      throw new Error();
    }
    return {subdomain, token, cookie};
  } catch {
    // JSON parse errors can include the offending input.
    throw new Error(`Invalid Slack session file ${path}. Check its contents and permissions (0600).`);
  }
}

// Keep slack-mcp's config validation, including the ban on user-mode writes.
// Its token directory also defines the workspaces offered by the MCP. When
// there's no OAuth at all, give it private, local handles for those names.
async function sessionConfig(loadConfig, names, env) {
  const dir = mkdtempSync(join(tmpdir(), 'slack-workspaces-'));
  try {
    for (const name of names) writeFileSync(join(dir, name), sessionHandle(name), {mode: 0o600});
    return await loadConfig({...env, SLACK_TOKEN_DIR: dir});
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
}

export async function loadSlack(loadConfig, env = process.env) {
  const sessions = new Map();
  if (env.SLACK_TOKEN_TYPE !== 'user' || !env.SLACK_SESSION_DIR) return {config: await loadConfig(env), sessions};
  for (const name of readdirSync(env.SLACK_SESSION_DIR).filter(name => workspace.test(name))) {
    sessions.set(name, readSession(join(env.SLACK_SESSION_DIR, name)));
  }
  const hasTokens = readdirSync(env.SLACK_TOKEN_DIR, {withFileTypes: true})
    .some(entry => entry.isFile() && workspace.test(entry.name));
  if (!sessions.size || hasTokens) {
    const config = await loadConfig(env);
    for (const name of sessions.keys()) {
      if (!config.workspaces.some(w => w.name === name)) {
        config.workspaces.push({name, token: sessionHandle(name)});
      }
    }
    return {config, sessions};
  }
  return {config: await sessionConfig(loadConfig, sessions.keys(), env), sessions};
}

export function workspaceClient(SlackClient, {name, token}, writes, sessions) {
  const session = sessions.get(name);
  if (writes.length) throw new Error('Slack user clients require read-only mode.');
  const transport = sessionFetch(session, token === sessionHandle(name));
  // Older checkouts must not silently ignore the session transport.
  let used = false;
  const client = new SlackClient(token, {writes, get fetch() { used = true; return transport; }});
  if (session && !used) throw new Error('slack-mcp must support the SlackClient fetch option to use web sessions.');
  return client;
}

async function shouldRetry(response) {
  if (response.status >= 500) return true;
  if (!response.ok) return false;
  const data = await response.clone().json().catch(() => null);
  return data?.ok === false && ['internal_error', 'service_unavailable'].includes(data.error);
}

async function parameters(request, url) {
  const fields = new FormData();
  for (const [key, value] of url.searchParams) fields.set(key, value);
  if (request.body) {
    const type = request.headers.get('content-type')?.split(';')[0];
    if (type === 'application/json') {
      for (const [key, value] of Object.entries(await request.json())) {
        if (value != null) fields.set(key, typeof value === 'object' ? JSON.stringify(value) : String(value));
      }
    } else {
      for (const [key, value] of await request.formData()) fields.set(key, value);
    }
  }
  return fields;
}

// The general client is always read-only, even when the separate draft tool is enabled.
export function sessionFetch(session, directOnly, send = fetch) {
  return async (input, init) => {
    const request = new Request(input, {...init, redirect: 'error'});
    const url = new URL(request.url);
    const method = url.pathname.slice('/api/'.length);
    if (request.method === 'GET' && url.origin === 'https://files.slack.com' && url.pathname.startsWith('/files-pri/')) {
      if (directOnly) throw new Error('Slack file downloads require OAuth.');
      return send(request);
    }
    if (url.origin !== 'https://slack.com' || !url.pathname.startsWith('/api/') || !reads.has(method)
        || !['GET', 'POST'].includes(request.method)) {
      throw new Error('Slack user API method is not allowed.');
    }
    if (!session) return send(request);

    if (!directOnly) {
      try {
        const result = await send(request.clone());
        if (!await shouldRetry(result)) return result;
        await result.body?.cancel();
      } catch (error) {
        if (request.signal.aborted || !(error instanceof TypeError)) throw error;
      }
    }

    request.signal.throwIfAborted();
    const fields = await parameters(request, url);
    fields.set('token', session.token);
    return send(`https://${session.subdomain}.slack.com/api/${method}`, {
      method: 'POST', body: fields, redirect: 'error', signal: request.signal,
      headers: {Cookie: 'd=' + session.cookie, Origin: 'https://app.slack.com'},
    });
  };
}
