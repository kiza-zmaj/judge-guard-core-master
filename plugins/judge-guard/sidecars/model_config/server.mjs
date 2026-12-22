import { existsSync, mkdirSync, readFileSync, statSync, watch } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  fetchModelsForProvider,
  getPublicConfig,
  saveModelConfig,
} from '../../scripts/model_providers.mjs';
import {
  evaluateActionLocal,
  getLiveTelemetry,
  resolvePluginDataDir,
} from '../../scripts/telemetry_store.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PORT = Number.parseInt(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '0', 10) || 0;
const UI_TOKEN = (process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '').trim();
const HOST = '127.0.0.1';

function readPreloadJs() {
  const candidates = [];
  if (process.env.ANTIGRAVITY_APP_DATA_DIR) {
    candidates.push(join(process.env.ANTIGRAVITY_APP_DATA_DIR, 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'));
  }
  candidates.push(join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'));
  for (const p of candidates) {
    try {
      if (existsSync(p)) return readFileSync(p, 'utf-8');
    } catch {
      // fallback to stub
    }
  }
  return '// preload stub\n';
}

function isAuthorized(req, urlObj) {
  if (!UI_TOKEN) return true;
  const headerToken = String(req.headers['x-sidecar-token'] || '').trim();
  const queryToken = String(urlObj.searchParams.get('token') || '').trim();
  return headerToken === UI_TOKEN || queryToken === UI_TOKEN;
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > 1024 * 1024) {
        reject(new Error('Payload too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf-8').trim();
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('Invalid JSON body'));
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res, status, data) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(data));
}

export function createSidecarServer() {
  const htmlPath = join(__dirname, 'index.html');
  const preload = readPreloadJs();
  const sseClients = new Map(); // res -> { conversationId, scope, outcome, limit }
  let watcher = null;
  let pollTimer = null;
  let keepaliveTimer = null;
  let lastSignature = '';

  function getWatchSignature() {
    const dir = resolvePluginDataDir();
    const files = ['live_events.jsonl', 'sessions_index.json', 'model_config.json'];
    return files
      .map((name) => {
        const p = join(dir, name);
        try {
          if (!existsSync(p)) return `${name}:0`;
          const st = statSync(p);
          return `${name}:${st.mtimeMs}:${st.size}`;
        } catch {
          return `${name}:err`;
        }
      })
      .join('|');
  }

  function broadcastUpdate(force = false) {
    if (sseClients.size === 0) return;
    const sig = getWatchSignature();
    if (!force && sig === lastSignature) return;
    lastSignature = sig;

    for (const [clientRes, params] of sseClients.entries()) {
      try {
        const payload = getLiveTelemetry(params);
        clientRes.write(`event: update\ndata: ${JSON.stringify(payload)}\n\n`);
      } catch {
        sseClients.delete(clientRes);
      }
    }
  }

  function ensureWatching() {
    if (sseClients.size === 0) return;
    const dir = resolvePluginDataDir();
    try {
      mkdirSync(dir, { recursive: true });
    } catch {
      // ignore
    }
    if (!watcher && existsSync(dir)) {
      try {
        watcher = watch(dir, { persistent: false }, () => {
          broadcastUpdate(false);
        });
        watcher.on('error', () => {
          // ignore watcher errors; polling remains active
        });
      } catch {
        watcher = null;
      }
    }
    if (!pollTimer) {
      lastSignature = getWatchSignature();
      pollTimer = setInterval(() => broadcastUpdate(false), 750);
    }
    if (!keepaliveTimer) {
      keepaliveTimer = setInterval(() => {
        for (const clientRes of sseClients.keys()) {
          try {
            clientRes.write(': ping\n\n');
          } catch {
            sseClients.delete(clientRes);
          }
        }
      }, 15000);
    }
  }

  function stopWatchingIfIdle() {
    if (sseClients.size > 0) return;
    if (watcher) {
      try { watcher.close(); } catch { /* ignore */ }
      watcher = null;
    }
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (keepaliveTimer) {
      clearInterval(keepaliveTimer);
      keepaliveTimer = null;
    }
  }

  const server = createServer(async (req, res) => {
    res.setHeader('Access-Control-Allow-Origin', '*');
    res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
    res.setHeader('Access-Control-Allow-Headers', 'Content-Type, X-Sidecar-Token');

    const method = (req.method || 'GET').toUpperCase();
    if (method === 'OPTIONS') {
      res.writeHead(204);
      res.end();
      return;
    }

    const urlObj = new URL(req.url || '/', `http://${HOST}`);
    const pathname = urlObj.pathname;

    if (method === 'GET' && (pathname === '/' || pathname === '/index.html')) {
      const html = readFileSync(htmlPath, 'utf-8');
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(html);
      return;
    }

    if (method === 'GET' && pathname === '/preload.js') {
      res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8' });
      res.end(preload);
      return;
    }

    if (method !== 'GET' && !isAuthorized(req, urlObj)) {
      sendJson(res, 401, { error: 'Unauthorized' });
      return;
    }

    if (method === 'GET' && pathname === '/api/config') {
      sendJson(res, 200, getPublicConfig());
      return;
    }

    if (method === 'GET' && pathname === '/api/telemetry') {
      const params = {
        conversationId: urlObj.searchParams.get('conversationId') || '',
        scope: urlObj.searchParams.get('scope') || 'all',
        outcome: urlObj.searchParams.get('outcome') || '',
        limit: Math.min(Math.max(Number(urlObj.searchParams.get('limit') || 120), 1), 300),
      };
      sendJson(res, 200, getLiveTelemetry(params));
      return;
    }

    if (method === 'GET' && pathname === '/api/events') {
      const params = {
        conversationId: urlObj.searchParams.get('conversationId') || '',
        scope: urlObj.searchParams.get('scope') || 'all',
        outcome: urlObj.searchParams.get('outcome') || '',
        limit: Math.min(Math.max(Number(urlObj.searchParams.get('limit') || 120), 1), 300),
      };
      res.writeHead(200, {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      sseClients.set(res, params);
      ensureWatching();

      try {
        const snapshot = getLiveTelemetry(params);
        res.write(`event: snapshot\ndata: ${JSON.stringify(snapshot)}\n\n`);
      } catch (err) {
        res.write(`event: error\ndata: ${JSON.stringify({ error: String(err) })}\n\n`);
      }

      req.on('close', () => {
        sseClients.delete(res);
        stopWatchingIfIdle();
      });
      return;
    }

    if (method === 'POST' && pathname === '/api/evaluate') {
      try {
        const body = await readJsonBody(req);
        const result = evaluateActionLocal({
          action: body.action || '',
          targetPath: body.targetPath || '',
          context: body.context || '',
          conversationId: body.conversationId || '',
        });
        sendJson(res, 200, result);
      } catch (err) {
        sendJson(res, 400, { error: err instanceof Error ? err.message : String(err) });
      }
      return;
    }

    if (method === 'POST' && pathname === '/api/models') {
      try {
        const body = await readJsonBody(req);
        const result = await fetchModelsForProvider({
          provider: body.provider,
          apiKey: body.apiKey,
          baseUrl: body.baseUrl,
        });
        sendJson(res, 200, result);
      } catch (err) {
        sendJson(res, 400, { error: err instanceof Error ? err.message : String(err) });
      }
      return;
    }

    if (method === 'POST' && pathname === '/api/config') {
      try {
        const body = await readJsonBody(req);
        const updated = saveModelConfig({
          provider: body.provider,
          model: body.model,
          baseUrl: body.baseUrl,
          apiKey: body.apiKey,
          clearKey: Boolean(body.clearKey),
        });
        broadcastUpdate(true);
        sendJson(res, 200, updated);
      } catch (err) {
        sendJson(res, 400, { error: err instanceof Error ? err.message : String(err) });
      }
      return;
    }

    res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Not Found');
  });

  server.on('close', () => {
    for (const clientRes of sseClients.keys()) {
      try { clientRes.end(); } catch { /* ignore */ }
    }
    sseClients.clear();
    stopWatchingIfIdle();
  });

  return server;
}

const isMain =
  process.argv[1] &&
  resolve(fileURLToPath(import.meta.url)).toLowerCase() === resolve(process.argv[1]).toLowerCase();
if (isMain) {
  const server = createSidecarServer();
  server.listen(PORT, HOST, () => {
    const addr = server.address();
    console.log(`[judge-guard-model-config] Listening on http://${HOST}:${addr?.port ?? PORT}`);
  });
}
