import {randomUUID} from 'node:crypto';
import {z} from 'zod';

const uncertain = 'Slack did not confirm a draft. Check Drafts & sent before trying again.';

async function saveDraft(session, {channel_id, thread_ts, text}) {
  // Only this fixed endpoint accepts a write. Never retry an ambiguous result.
  const destination = thread_ts ? {channel_id, thread_ts, broadcast: false} : {channel_id};
  const section = {type: 'rich_text_section', elements: [{type: 'text', text}]};
  const body = new FormData();
  body.set('token', session.token);
  body.set('client_msg_id', randomUUID());
  body.set('destinations', JSON.stringify([destination]));
  body.set('blocks', JSON.stringify([{type: 'rich_text', elements: [section]}]));
  body.set('file_ids', '[]');
  body.set('is_from_composer', 'false');

  try {
    const result = await fetch(`https://${session.subdomain}.slack.com/api/drafts.create`, {
      method: 'POST', body, redirect: 'error', signal: AbortSignal.timeout(15_000),
      headers: {Cookie: 'd=' + session.cookie, Origin: 'https://app.slack.com'},
    });
    const data = await result.json();
    if (data.error === 'attached_draft_exists' || data.error === 'draft_already_exists') {
      return {error: 'A draft already exists. Review it in Slack.'};
    }
    const id = data.draft?.id ?? data.draft_id;
    if (result.ok && data.ok === true && typeof id === 'string' && id.length) {
      return {draft_id: id, channel_id, thread_ts, sent: false};
    }
  } catch {
    // Do not expose Slack response bodies, session credentials or draft text.
  }
  return {error: uncertain};
}

export function registerDraftTool(server, sessions, log, env = process.env) {
  if (env.SLACK_TOKEN_TYPE !== 'user' || env.FEN_SLACK_USER_DRAFTS !== 'true' || !sessions.size) return;
  server.registerTool('create_draft', {
    description: 'Save an unsent plain-text draft in Slack for manual review. Use an existing channel or DM ID and optionally a parent message timestamp. Never posts or schedules.',
    inputSchema: z.object({
      workspace: z.enum([...sessions.keys()]),
      channel_id: z.string().regex(/^[CDG][A-Z0-9]{1,31}$/),
      text: z.string().max(12000).regex(/\S/),
      thread_ts: z.string().regex(/^\d+\.\d{6}$/).optional(),
    }).strict(),
    annotations: {readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: true},
  }, async args => {
    const result = await saveDraft(sessions.get(args.workspace), args);
    log({event: 'slack_draft', workspace: args.workspace, ok: !result.error});
    return {isError: !!result.error, content: [{type: 'text', text: result.error ?? JSON.stringify(result)}]};
  });
}
