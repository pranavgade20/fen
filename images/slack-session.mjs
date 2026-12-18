import {randomUUID} from 'node:crypto';
import {lstatSync, readdirSync, readFileSync} from 'node:fs';
import {join} from 'node:path';

// The gateway enforces the same list independently.
const reads = new Set(JSON.parse(readFileSync(new URL('./slack-reads.json', import.meta.url), 'utf8')));
const maxFileBytes = 100 * 1024 * 1024;

// Only deliberate, non-sensitive errors may be returned to an MCP caller.
export class SlackError extends Error {}

export function loadSessions(directory) {
  const sessions = new Map();
  for (const name of readdirSync(directory).sort()) {
    if (!/^[a-z][a-z0-9-]{0,31}$/.test(name)) continue;
    const path = join(directory, name);
    try {
      const file = lstatSync(path);
      if (!file.isFile() || (file.mode & 0o077)) throw new Error();
      const {subdomain, token, cookie} = JSON.parse(readFileSync(path, 'utf8'));
      if (typeof subdomain !== 'string' || !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(subdomain)
          || typeof token !== 'string' || !/^xoxc-[A-Za-z0-9_-]+$/.test(token)
          || typeof cookie !== 'string' || !/^xoxd-(?:[A-Za-z0-9+/=_-]|%[0-9a-fA-F]{2})+$/.test(cookie)) {
        throw new Error();
      }
      sessions.set(name, new SlackSession(subdomain, token, cookie));
    } catch {
      // JSON parse errors can include the offending input.
      throw new Error(`Invalid Slack session file ${path}. Check its contents and permissions (0600).`);
    }
  }
  if (!sessions.size) throw new Error('Configure a workspace with fen secret slack-user-session NAME.');
  return sessions;
}

class SlackSession {
  #token;
  #cookie;

  constructor(subdomain, token, cookie) {
    this.origin = `https://${subdomain}.slack.com`;
    this.#token = token;
    this.#cookie = 'd=' + cookie;
  }

  async #post(method, fields) {
    const body = new FormData();
    for (const [key, value] of Object.entries(fields)) {
      if (value != null) body.set(key, String(value));
    }
    body.set('token', this.#token);
    const response = await fetch(`${this.origin}/api/${method}`, {
      method: 'POST', body, redirect: 'error', signal: AbortSignal.timeout(15_000),
      headers: {Cookie: this.#cookie, Origin: 'https://app.slack.com'},
    });
    if (response.status === 429) throw new SlackError('Slack rate limit reached. Try again later.');
    if (!response.ok) throw new SlackError(`Slack returned HTTP ${response.status}.`);
    return response.json();
  }

  async read(method, fields = {}) {
    if (!reads.has(method)) throw new SlackError('Slack user API method is not allowed.');
    const data = await this.#post(method, fields);
    if (data.ok !== true) {
      if (['invalid_auth', 'not_authed', 'token_revoked', 'token_expired', 'account_inactive'].includes(data.error)) {
        throw new SlackError('Slack rejected the web session. Refresh it with fen secret slack-user-session.');
      }
      const code = /^[a-z_]{1,50}$/.test(data.error ?? '') ? data.error : 'unknown_error';
      throw new SlackError(`Slack ${method} failed (${code}).`);
    }
    return data;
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
