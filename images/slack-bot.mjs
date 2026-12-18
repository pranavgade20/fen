import {loadConfig} from './dist/src/config.js';
import {SlackClient, WRITE_METHODS} from './dist/src/client.js';
import {createServer, newCache} from './dist/src/server.js';
import {serveSlack} from './slack-host-network.mjs';

const config = await loadConfig();
const writes = [...(config.enablePost ? WRITE_METHODS.post : []), ...(config.enableReact ? WRITE_METHODS.react : []),
  ...(config.enableUpload ? WRITE_METHODS.upload : []), ...(config.enableChannels ? WRITE_METHODS.channels ?? [] : [])];
const client = new SlackClient(config.token, {writes});
const cache = newCache();
// Remote mode hides dest_dir and path so agents cannot access service files.
serveSlack(log => createServer(client, config, {log, cache, remote: true}));
