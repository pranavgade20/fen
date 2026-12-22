import {randomUUID} from 'node:crypto';
import {lstatSync, readdirSync, readFileSync} from 'node:fs';
import {join} from 'node:path';

// The gateway enforces the same list independently.
const reads = new Set(JSON.parse(readFileSync(new URL('./slack-reads.json', import.meta.url), 'utf8')));
const maxFileBytes = 100 * 1024 * 1024;

// Only deliberate, non-sensitive errors may be returned to an MCP caller.
export class SlackError extends Error {}

// Keep Slack's reason for rejecting a session, without echoing the response body.
const sessionErrors = new Map([
  ['invalid_auth', 'Check whether Slack allows access from this host. Refresh the saved session with fen config slack_user --reauth WORKSPACE.'],
  ['not_authed', 'Slack did not receive authentication.'],
  ['token_expired', 'Refresh the session with fen config slack_user --reauth WORKSPACE.'],
  ['token_revoked', 'Replace the revoked session with fen config slack_user --reauth WORKSPACE.'],
  ['account_inactive', 'Check the account and workspace status in Slack.'],
]);

function checkSession(method, data) {
  if (data?.ok === false && sessionErrors.has(data.error)) {
    throw new SlackError(`Slack ${method} failed (${data.error}). ${sessionErrors.get(data.error)}`);
  }
}

function checked(method, data) {
  checkSession(method, data);
  if (data?.ok !== true) {
    const code = typeof data?.error === 'string' && /^[a-z_]{1,50}$/.test(data.error) ? data.error : 'unknown_error';
    throw new SlackError(`Slack ${method} failed (${code}).`);
  }
  return data;
}

function validSubdomain(value) {
  if (typeof value !== 'string') return false;
  const labels = value.split('.');
  return labels.length <= 2 && labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label));
}

export function loadSessions(directory) {
  const sessions = new Map();
  for (const name of readdirSync(directory).sort()) {
    if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(name)) continue;
    const path = join(directory, name);
    try {
      const file = lstatSync(path);
      if (!file.isFile() || (file.mode & 0o077)) throw new Error();
      const {subdomain, token, cookie} = JSON.parse(readFileSync(path, 'utf8'));
      if (!validSubdomain(subdomain)
          || typeof token !== 'string' || token === 'xoxc-placeholder' || !/^xoxc-[A-Za-z0-9_-]+$/.test(token)
          || typeof cookie !== 'string' || cookie === 'xoxd-placeholder'
          || !/^xoxd-(?:[A-Za-z0-9+/=_-]|%[0-9a-fA-F]{2})+$/.test(cookie)) {
        throw new Error();
      }
      sessions.set(name, new SlackSession(subdomain, token, cookie));
    } catch {
      // JSON parse errors can include the offending input.
      throw new Error(`Invalid Slack session file ${path}. Check its contents and permissions (0600).`);
    }
  }
  if (!sessions.size) throw new Error('Configure a workspace with fen config slack_user --login.');
  return sessions;
}

class SlackSession {
  #token;
  #cookie;

  constructor(subdomain, token, cookie) {
    this.origin = `https://${subdomain}.slack.com`;
    this.#token = token;
    // Some cookie viewers display decoded base64. Preserve existing % escapes.
    this.#cookie = 'd=' + cookie.replace(/[+/=]/g, encodeURIComponent);
  }

  async #post(method, fields) {
    const body = new FormData();
    for (const [key, value] of Object.entries(fields)) {
      if (value != null) body.set(key, String(value));
    }
    body.set('token', this.#token);
    const response = await fetch(`${this.origin}/api/${method}`, {
      method: 'POST', body, redirect: 'error', signal: AbortSignal.timeout(15_000),
      // Let fetch supply its own user agent and the matching multipart boundary.
      headers: {
        Accept: '*/*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Accept-Encoding': 'gzip, deflate, br, zstd',
        Origin: 'https://app.slack.com',
        'Cache-Control': 'no-cache',
        Pragma: 'no-cache',
        Cookie: this.#cookie,
      },
    });
    if (response.status === 429) throw new SlackError('Slack rate limit reached. Try again later.');
    if (!response.ok) throw new SlackError(`Slack ${method} returned HTTP ${response.status}.`);
    return response.json();
  }

  async read(method, fields = {}) {
    if (!reads.has(method)) throw new SlackError('Slack user API method is not allowed.');
    return checked(method, await this.#post(method, fields));
  }

  async createDraft({channel_id, thread_ts, text}) {
    const destination = thread_ts ? {channel_id, thread_ts, broadcast: false} : {channel_id};
    const section = {type: 'rich_text_section', elements: [{type: 'text', text}]};
    // A timeout may mean Slack already saved it. Never retry or overwrite a draft.
    const data = await this.#post('drafts.create', {
      client_msg_id: randomUUID(), destinations: JSON.stringify([destination]),
      blocks: JSON.stringify([{type: 'rich_text', elements: [section]}]),
      file_ids: '[]', is_from_composer: false,
    }).catch(() => null);
    checkSession('drafts.create', data);
    if (['attached_draft_exists', 'draft_already_exists'].includes(data?.error)) {
      throw new SlackError('A draft already exists. Review it in Slack.');
    }
    const id = data?.draft?.id ?? data?.draft_id;
    if (data?.ok !== true || typeof id !== 'string' || !id.length) {
      throw new SlackError('Slack did not confirm a draft. Check Drafts & sent before trying again.');
    }
    return {draft_id: id, channel_id, thread_ts, sent: false};
  }

  async download(file) {
    const url = new URL(file.url_private_download || file.url_private);
    if (url.origin !== 'https://files.slack.com' || url.username || url.password
        || !url.pathname.startsWith('/files-pri/') || /\.\.|%2e/i.test(url.pathname)) {
      throw new SlackError('Invalid private Slack file URL.');
    }
    const tooLarge = 'Slack file exceeds the 100 MB download limit.';
    if (file.size > maxFileBytes) throw new SlackError(tooLarge);
    const response = await fetch(url, {
      method: 'GET', redirect: 'error', signal: AbortSignal.timeout(60_000),
      headers: {Authorization: 'Bearer ' + this.#token, Cookie: this.#cookie},
    });
    if (!response.ok || !response.body) throw new SlackError('Slack file download failed.');
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      if (size > maxFileBytes) throw new SlackError(tooLarge);
      chunks.push(chunk);
    }
    if (file.size != null && size !== file.size) throw new SlackError('Slack file size mismatch.');
    return Buffer.concat(chunks).toString('base64');
  }
}
