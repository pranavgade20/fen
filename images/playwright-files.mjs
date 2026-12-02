// Attach the files Playwright MCP writes (screenshots, PDFs, downloads, saved
// snapshots) to its tool results, so agents receive them through MCP instead of
// a mount shared with the browser. Agent-side, Fen's MCP bridge writes them out.
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';

const FILE_LIMIT = 25 * 1024 * 1024;
const TEXT = new Set(['.yml', '.yaml', '.md', '.txt', '.json', '.log', '.csv', '.html', '.xml', '.js']);
const MIME = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.pdf': 'application/pdf',
  '.yml': 'text/yaml', '.yaml': 'text/yaml', '.md': 'text/markdown', '.txt': 'text/plain',
  '.json': 'application/json', '.log': 'text/plain', '.csv': 'text/csv', '.html': 'text/html',
  '.xml': 'application/xml', '.js': 'text/javascript',
};

// Playwright reports files as Markdown links, and downloads as a quoted path.
function links(text) {
  const found = [...text.matchAll(/\]\(([^)\s]+)\)/g)].map(m => ({link: m[1], download: false}));
  return found.concat([...text.matchAll(/Downloaded file .+? to "([^"]+)"/g)].map(m => ({link: m[1], download: true})));
}

function utf8(data) {
  try {
    return new TextDecoder('utf-8', {fatal: true}).decode(data);
  } catch {
    return null;
  }
}

export function attach(message, request, outputDir) {
  const result = message.result;
  if (!result || !Array.isArray(result.content))
    return message;
  const named = typeof request.params?.arguments?.filename === 'string';
  const inline = new Set(result.content.filter(item => item.type === 'image').map(item => item.data));
  const seen = new Set();
  const added = [];
  for (const item of result.content) {
    if (item.type !== 'text')
      continue;
    for (const {link, download} of links(item.text)) {
      let file;
      try {
        file = fs.realpathSync(path.resolve(outputDir, link));
      } catch {
        continue;
      }
      if (!file.startsWith(outputDir + path.sep) || seen.has(file) || !fs.statSync(file).isFile())
        continue;
      seen.add(file);
      const name = path.basename(file);
      const size = fs.statSync(file).size;
      if (size > FILE_LIMIT) {
        added.push({type: 'text', text: `${name} is ${size} bytes, over Fen's ${FILE_LIMIT}-byte transfer limit; it stays in the browser.`});
        continue;
      }
      const data = fs.readFileSync(file);
      if (inline.has(data.toString('base64')))
        continue;  // Already returned as an image.
      const extension = path.extname(name).toLowerCase();
      const resource = {uri: 'file:///' + name, mimeType: MIME[extension] || 'application/octet-stream'};
      const text = TEXT.has(extension) ? utf8(data) : null;
      if (text === null)
        resource.blob = data.toString('base64');
      else
        resource.text = text;
      // Files the agent asked for are always saved; incidental snapshots may stay inline.
      added.push({type: 'resource', resource, ...(named || download ? {_meta: {'fen/save': true}} : {})});
    }
  }
  return added.length ? {...message, result: {...result, content: [...result.content, ...added]}} : message;
}

function rewrite(text, request, outputDir) {
  try {
    const value = JSON.parse(text);
    return JSON.stringify(value?.id === request.id ? attach(value, request, outputDir) : value);
  } catch {
    return text;
  }
}

function serve(upstream, outputDir, req, res) {
  const chunks = [];
  req.on('data', chunk => chunks.push(chunk));
  req.on('end', () => {
    const body = Buffer.concat(chunks);
    let request = null;
    try {
      const value = req.method === 'POST' ? JSON.parse(body) : null;
      request = value?.method === 'tools/call' && 'id' in value ? value : null;
    } catch {}
    const forward = http.request({host: '127.0.0.1', port: upstream, method: req.method, path: req.url, headers: req.headers}, reply => {
      if (!request) {
        res.writeHead(reply.statusCode, reply.headers);
        reply.pipe(res);
        return;
      }
      const parts = [];
      reply.on('data', chunk => parts.push(chunk));
      reply.on('end', () => {
        let text = Buffer.concat(parts).toString();
        if ((reply.headers['content-type'] || '').includes('text/event-stream'))
          text = text.replace(/^data: ?(.*)$/gm, (_, data) => 'data: ' + rewrite(data, request, outputDir));
        else if ((reply.headers['content-type'] || '').includes('json'))
          text = rewrite(text, request, outputDir);
        const headers = {...reply.headers};
        delete headers['content-length'];
        delete headers['transfer-encoding'];
        res.writeHead(reply.statusCode, headers);
        res.end(text);
      });
    });
    forward.on('error', error => {
      res.writeHead(502, {'content-type': 'text/plain'});
      res.end(String(error));
    });
    forward.end(body);
  });
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const [listen, upstream] = process.argv.slice(2, 4).map(Number);
  const outputDir = fs.realpathSync(process.argv[4]);
  http.createServer((req, res) => serve(upstream, outputDir, req, res)).listen(listen, '0.0.0.0');
}
