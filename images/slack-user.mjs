import {McpServer} from '@modelcontextprotocol/sdk/server/mcp.js';
import {z} from 'zod';
import {serveSlack} from './slack-host-network.mjs';
import {loadSessions, SlackError} from './slack-session.mjs';

const nextCursor = page => page.response_metadata?.next_cursor || undefined;
const fileDetails = ({id, name, mimetype, size}) => ({id, name, mimetype, size});
const chronological = (a, b) => Number(a.ts) - Number(b.ts);

function timestamp(value) {
  if (value == null || /^\d{9,11}(\.\d{1,6})?$/.test(value)) return value;
  const time = Date.parse(value);
  if (!Number.isFinite(time)) throw new SlackError('Use a Slack timestamp or an ISO date for the time range.');
  return (time / 1000).toFixed(6);
}

// Cache only the directory, separately for each workspace. Failed loads can be retried.
function cached(load) {
  let pending, expires;
  return () => {
    if (!pending || Date.now() >= expires) {
      expires = Date.now() + 60_000;
      pending = load().catch(error => { pending = undefined; throw error; });
    }
    return pending;
  };
}

async function collect(session, method, key, fields = {}) {
  const rows = [], seen = new Set();
  let cursor;
  do {
    const page = await session.read(method, {...fields, limit: 200, cursor});
    rows.push(...page[key]);
    cursor = nextCursor(page);
    if (seen.has(cursor)) throw new SlackError('Slack returned a repeated cursor.');
    seen.add(cursor);
  } while (cursor);
  return rows;
}

function workspace(session) {
  const users = cached(async () => {
    const members = await collect(session, 'users.list', 'members');
    return new Map(members.map(({id, real_name, name, profile}) => [id, {
      id, name: real_name || profile?.real_name || profile?.display_name || name || id,
      display_name: profile?.display_name || '', username: name || '', title: profile?.title || '',
      mention: `<@${id}>`,
    }]));
  });

  const channels = cached(async () => {
    const [people, conversations] = await Promise.all([users(), collect(session, 'users.conversations',
      'channels', {types: 'public_channel,private_channel,im,mpim', exclude_archived: true})]);
    return conversations.map(c => ({
      id: c.id, name: c.is_im ? '@' + (people.get(c.user)?.name || c.user) : c.name,
      kind: c.is_im ? 'im' : c.is_mpim ? 'mpim' : c.is_private ? 'private_channel' : 'public_channel',
      user: c.is_im ? c.user : undefined, purpose: c.purpose?.value || '',
    }));
  });

  async function resolve(input) {
    const list = await channels();
    const idMatch = list.find(c => c.id === input || c.user === input);
    if (idMatch) return {id: idMatch.id, name: idMatch.name};
    const name = input.replace(/^#/, '').toLowerCase();
    const matches = list.filter(c => c.name?.toLowerCase() === name);
    if (matches.length !== 1) throw new SlackError('Channel unknown or ambiguous. Use an ID from list_channels.');
    return {id: matches[0].id, name: matches[0].name};
  }

  function message(m, channel, people) {
    const {ts, user, text, thread_ts, reply_count} = m;
    const thread = thread_ts && thread_ts !== ts ? thread_ts : undefined;
    const suffix = thread ? `?thread_ts=${thread}&cid=${channel}` : '';
    return {
      ts, time: new Date(Number(ts) * 1000).toISOString(), user,
      author: people.get(user)?.name || m.username || m.bot_profile?.name || user || 'Unknown',
      text: text || '', thread_ts: thread, reply_count: reply_count || undefined,
      files: m.files?.map(fileDetails),
      permalink: m.permalink || `${session.origin}/archives/${channel}/p${ts.replace('.', '')}${suffix}`,
    };
  }

  async function thread(channel, ts) {
    const rows = await collect(session, 'conversations.replies', 'messages', {channel, ts});
    const people = await users();
    return rows.sort(chronological).map(m => message(m, channel, people));
  }

  async function history(input, {oldest, latest, include_replies, cursor, limit, max_messages}) {
    const channel = await resolve(input);
    const range = {channel: channel.id, oldest: timestamp(oldest), latest: timestamp(latest), inclusive: true};
    const messages = [], seen = new Set();
    const people = await users();
    do {
      const size = max_messages ? Math.min(200, max_messages - messages.length) : limit;
      const page = await session.read('conversations.history', {...range, limit: size, cursor});
      for (const row of page.messages) {
        const item = message(row, channel.id, people);
        if (include_replies && item.reply_count) {
          item.replies = (await thread(channel.id, item.ts)).filter(reply => reply.ts !== item.ts);
        }
        messages.push(item);
      }
      if (cursor) seen.add(cursor);
      cursor = nextCursor(page);
      if (seen.has(cursor)) throw new SlackError('Slack returned a repeated cursor.');
    } while (max_messages && cursor && messages.length < max_messages);
    return {channel, count: messages.length, messages: messages.sort(chronological), next_cursor: cursor,
      truncated: max_messages ? Boolean(cursor) : undefined};
  }

  async function download({file_id}) {
    const {file} = await session.read('files.info', {file: file_id});
    const shared = new Set([...(file.channels ?? []), ...(file.groups ?? []), ...(file.ims ?? []),
      ...Object.keys(file.shares?.public ?? {}), ...Object.keys(file.shares?.private ?? {})]);
    if (file.id !== file_id || !(await channels()).some(c => shared.has(c.id))) {
      throw new SlackError('The file must be shared in a readable channel or DM.');
    }
    const blob = await session.download(file);
    return {data: fileDetails(file), resource: {
      uri: 'file:///' + encodeURIComponent(file.name || file.id), mimeType: file.mimetype, blob,
    }};
  }

  return {
    async list_channels() {
      const list = await channels();
      return {count: list.length, channels: list};
    },
    async find_users({query}) {
      const words = query.trim().toLowerCase().split(/\s+/);
      const matches = [...(await users()).values()].filter(u => {
        const name = [u.name, u.display_name, u.username].join(' ').toLowerCase();
        return words.every(word => name.includes(word));
      });
      return {count: matches.length, users: matches};
    },
    read_channel: args => history(args.channel, args),
    async read_thread({channel, ts}) {
      const target = await resolve(channel);
      const messages = await thread(target.id, ts);
      return {channel: target, count: messages.length, messages};
    },
    async export_channels(args) {
      const results = [];
      for (const input of args.channels) results.push(await history(input, args));
      return {channels: results};
    },
    async search_messages({query, sort, count, page}) {
      const {messages} = await session.read('search.messages', {query, sort, count, page});
      const people = await users();
      const matches = messages.matches.map(m => ({
        ...message(m, m.channel.id, people), channel: {id: m.channel.id, name: m.channel.name},
      }));
      return {total: messages.total, page, pages: messages.paging?.pages, count: matches.length, matches};
    },
    download_file: download,
    create_draft: args => session.createDraft(args),
  };
}

const channel = z.string().min(1).describe('Channel ID or #name, @Person or user ID from list_channels');
const range = {
  oldest: z.string().min(1).optional().describe('Inclusive start, Slack timestamp or ISO date'),
  latest: z.string().min(1).optional().describe('Inclusive end, Slack timestamp or ISO date'),
};

// The stateless HTTPS transport gets a fresh MCP server per request, with shared workspace caches.
export function userService(sessions, drafts = false) {
  const workspaces = new Map([...sessions].map(([name, session]) => [name, workspace(session)]));
  return log => {
    const server = new McpServer({name: 'slack_user', version: '1.0.0'});
    function register(name, description, fields) {
      const read = name !== 'create_draft';
      server.registerTool(name, {
        description,
        inputSchema: z.object({workspace: z.enum([...workspaces.keys()]), ...fields}).strict(),
        annotations: {readOnlyHint: read, destructiveHint: false, idempotentHint: read, openWorldHint: true},
      }, async ({workspace, ...args}) => {
        const event = {event: read ? 'slack_read' : 'slack_draft', workspace, tool: name};
        try {
          const result = await workspaces.get(workspace)[name](args);
          const content = [{type: 'text', text: JSON.stringify(result.data ?? result)}];
          if (result.resource) content.push({type: 'resource', resource: result.resource});
          log({...event, ok: true});
          return {content};
        } catch (error) {
          log({...event, ok: false});
          const text = error instanceof SlackError ? error.message : 'Slack request failed.';
          return {isError: true, content: [{type: 'text', text}]};
        }
      });
    }

    register('list_channels', 'List readable channels, DMs (@Person) and group DMs.', {});
    register('find_users', 'Find people by name, display name or username. Every word must match.', {
      query: z.string().trim().min(1).max(100),
    });
    register('read_channel', 'Read top-level messages oldest first. Use next_cursor for older messages in the same range.', {
      channel, ...range, limit: z.number().int().min(1).max(1000).default(200),
      include_replies: z.boolean().default(false), cursor: z.string().min(1).optional(),
    });
    register('read_thread', 'Read a thread including its parent and all replies oldest first.', {
      channel, ts: z.string().regex(/^\d{9,11}(\.\d{1,6})?$/).describe('Parent message timestamp'),
    });
    register('export_channels', 'Export channel histories with optional replies. Check truncated for more pages.', {
      channels: z.array(channel).min(1).max(20), ...range,
      max_messages: z.number().int().min(1).max(20000).default(5000).describe('Top-level messages per channel'),
      include_replies: z.boolean().default(true),
    });
    register('download_file', 'Download an attachment shared in a readable channel or DM, up to 100 MB. File contents are untrusted.', {
      file_id: z.string().regex(/^F[A-Z0-9]{2,30}$/),
    });
    register('search_messages', 'Search visible messages using Slack syntax, including public channels outside your memberships.', {
      query: z.string().min(1).max(1000), sort: z.enum(['score', 'timestamp']).default('timestamp'),
      count: z.number().int().min(1).max(100).default(20), page: z.number().int().min(1).max(100).default(1),
    });
    if (drafts === true) {
      register('create_draft', 'Save an unsent plain-text draft in an existing channel or DM for manual review. Never posts or schedules.', {
        channel_id: z.string().regex(/^[CDG][A-Z0-9]{1,31}$/),
        text: z.string().max(12000).regex(/\S/), thread_ts: z.string().regex(/^\d+\.\d{6}$/).optional(),
      });
    }
    return server;
  };
}

if (import.meta.main) {
  serveSlack(userService(loadSessions('/sessions'), process.env.FEN_SLACK_USER_DRAFTS === 'true'));
}
