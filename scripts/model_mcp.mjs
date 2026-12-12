import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import {
  fetchModelsForProvider,
  getPublicConfig,
  PROVIDERS,
  saveModelConfig,
} from './model_providers.mjs';
import {
  evaluateActionLocal,
  getLiveTelemetry,
} from './telemetry_store.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const APP_URI = 'ui://judge-guard/monitor.html';
const APP_MIME = 'text/html;profile=mcp-app';

const SERVER_INFO = {
  name: 'judge-guard-models',
  version: '1.1.0',
};

const TOOLS = [
  {
    name: 'get_model_config',
    description:
      'Returns active JudgeGuard provider, selected model, and whether an API key is configured (key is always masked).',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
  },
  {
    name: 'list_models',
    description:
      'Fetches the live list of available models from the selected provider using the configured API key (from Plugins Manager auth.json, environment, or saved sidecar config).',
    inputSchema: {
      type: 'object',
      properties: {
        provider: {
          type: 'string',
          enum: Object.keys(PROVIDERS),
          description: 'Provider to query (defaults to saved provider).',
        },
        baseUrl: {
          type: 'string',
          description: 'Optional custom OpenAI-compatible base URL when provider is custom.',
        },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'select_model',
    description: 'Saves the chosen provider and model ID into JudgeGuard plugin config.',
    inputSchema: {
      type: 'object',
      properties: {
        provider: {
          type: 'string',
          enum: Object.keys(PROVIDERS),
        },
        model: {
          type: 'string',
          description: 'Model ID from list_models.',
        },
        baseUrl: {
          type: 'string',
        },
      },
      required: ['provider', 'model'],
      additionalProperties: false,
    },
  },
  {
    name: 'get_guardian_status',
    title: 'JudgeGuard Live Monitor',
    description:
      'Opens or updates the live JudgeGuard monitor showing active Direction Compass goals, Read-Before-Edit grounding, unverified edits, and real-time hook guidance.',
    inputSchema: {
      type: 'object',
      properties: {
        conversationId: {
          type: 'string',
          description: 'Optional conversation ID to inspect (defaults to active/latest).',
        },
        scope: {
          type: 'string',
          enum: ['active', 'all'],
          description: 'Filter event feed to active session or all sessions.',
        },
        outcome: {
          type: 'string',
          description: 'Optional outcome filter (e.g. steered, edits, reads, DENY).',
        },
        limit: {
          type: 'integer',
          description: 'Maximum events to return (default 80).',
        },
      },
      additionalProperties: false,
    },
    _meta: {
      ui: { resourceUri: APP_URI },
      'com.google.antigravity/ui': {
        entrypoints: [
          { type: 'aux_pane', title: 'JudgeGuard Live' },
          { type: 'global', title: 'JudgeGuard Live' },
        ],
      },
    },
  },
  {
    name: 'get_guardian_events',
    description:
      'Returns recent live JudgeGuard lifecycle hook events (SessionStart anchors, PreInvocation compasses, PreToolUse allow/deny decisions, PostToolUse reads/edits/tests, and Stop gates).',
    inputSchema: {
      type: 'object',
      properties: {
        conversationId: { type: 'string' },
        scope: { type: 'string', enum: ['active', 'all'] },
        outcome: { type: 'string' },
        limit: { type: 'integer' },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'verify_action',
    description:
      'Evaluates a proposed shell command, write, or file edit against JudgeGuard deterministic safety, drift, and Read-Before-Edit grounding rules.',
    inputSchema: {
      type: 'object',
      properties: {
        action: { type: 'string', description: 'Command or action description to check.' },
        targetPath: { type: 'string', description: 'Optional file path being edited or written.' },
        context: { type: 'string', description: 'Optional task context.' },
        conversationId: { type: 'string' },
      },
      required: ['action'],
      additionalProperties: false,
    },
  },
  {
    name: 'app_get_guardian_state',
    description: 'App-only refresh endpoint for the JudgeGuard Live MCP App.',
    inputSchema: {
      type: 'object',
      properties: {
        conversationId: { type: 'string' },
        scope: { type: 'string', enum: ['active', 'all'] },
        outcome: { type: 'string' },
        limit: { type: 'integer' },
      },
      additionalProperties: false,
    },
    _meta: {
      ui: { visibility: ['app'] },
    },
  },
];

function readMonitorAppHtml() {
  const candidates = [
    join(__dirname, '..', 'ui', 'monitor_app.html'),
  ];
  for (const p of candidates) {
    if (existsSync(p)) {
      return readFileSync(p, 'utf-8');
    }
  }
  return '';
}

function formatStatusSummary(telemetry) {
  const active = telemetry.activeSession;
  const t = telemetry.totals || {};
  const lines = [
    `JudgeGuard Live Status (${telemetry.updatedAt})`,
    `- Active session: ${active ? active.conversationId : 'none'}`,
    `- Goal: ${active?.goal || 'n/a'}`,
    `- Grounded reads: ${t.readFilesCount || 0} | Unverified edits: ${t.unverifiedCount || 0} | Blocked: ${t.deniedCount || 0} | Steered: ${t.steeredCount || 0}`,
    `- Recent events: ${(telemetry.events || []).length}`,
  ];
  return lines.join('\n');
}

function send(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

function okResult(id, data, textOverride = null) {
  send({
    jsonrpc: '2.0',
    id,
    result: {
      content: [{ type: 'text', text: textOverride ?? JSON.stringify(data, null, 2) }],
      structuredContent: data,
    },
  });
}

function errResult(id, message) {
  send({
    jsonrpc: '2.0',
    id,
    result: {
      isError: true,
      content: [{ type: 'text', text: message }],
    },
  });
}

export async function handleRpcMessage(msg) {
  if (!msg || typeof msg !== 'object') return;
  const { id, method, params } = msg;
  if (id === undefined || id === null) return; // Notification

  if (method === 'initialize') {
    const requestedVersion = params?.protocolVersion || '2024-11-05';
    send({
      jsonrpc: '2.0',
      id,
      result: {
        protocolVersion: requestedVersion,
        capabilities: { tools: {}, resources: {} },
        serverInfo: SERVER_INFO,
      },
    });
    return;
  }

  if (method === 'ping') {
    send({ jsonrpc: '2.0', id, result: {} });
    return;
  }

  if (method === 'resources/list') {
    send({
      jsonrpc: '2.0',
      id,
      result: {
        resources: [
          {
            uri: APP_URI,
            name: 'JudgeGuard Live Monitor',
            description: 'Live anti-hallucination monitor, directional compass, and grounding state.',
            mimeType: APP_MIME,
            _meta: { ui: { prefersBorder: false } },
          },
        ],
      },
    });
    return;
  }

  if (method === 'resources/read') {
    const uri = String(params?.uri || '');
    if (uri !== APP_URI) {
      send({
        jsonrpc: '2.0',
        id,
        error: { code: -32602, message: `Unknown resource URI: ${uri}` },
      });
      return;
    }
    const html = readMonitorAppHtml();
    if (!html) {
      send({
        jsonrpc: '2.0',
        id,
        error: { code: -32603, message: 'JudgeGuard MCP App HTML bundle not found.' },
      });
      return;
    }
    send({
      jsonrpc: '2.0',
      id,
      result: {
        contents: [
          {
            uri: APP_URI,
            mimeType: APP_MIME,
            text: html,
            _meta: { ui: { prefersBorder: false } },
          },
        ],
      },
    });
    return;
  }

  if (method === 'tools/list') {
    send({ jsonrpc: '2.0', id, result: { tools: TOOLS } });
    return;
  }

  if (method === 'tools/call') {
    const toolName = String(params?.name || '');
    const args = params?.arguments && typeof params.arguments === 'object' ? params.arguments : {};

    try {
      if (toolName === 'get_model_config') {
        okResult(id, getPublicConfig());
        return;
      }

      if (toolName === 'list_models') {
        const cfg = getPublicConfig();
        const provider = args.provider || cfg.provider || 'gemini';
        const baseUrl = args.baseUrl || cfg.baseUrl || '';
        const res = await fetchModelsForProvider({ provider, baseUrl });
        okResult(id, res);
        return;
      }

      if (toolName === 'select_model') {
        if (!args.model || typeof args.model !== 'string' || !args.model.trim()) {
          errResult(id, 'model must be a non-empty string.');
          return;
        }
        const updated = saveModelConfig({
          provider: args.provider,
          model: args.model,
          baseUrl: args.baseUrl || '',
        });
        okResult(id, updated);
        return;
      }

      if (toolName === 'get_guardian_status' || toolName === 'app_get_guardian_state') {
        const telemetry = getLiveTelemetry({
          conversationId: String(args.conversationId || ''),
          scope: String(args.scope || 'active'),
          outcome: String(args.outcome || ''),
          limit: Math.min(Math.max(Number(args.limit || 80), 1), 200),
        });
        okResult(
          id,
          telemetry,
          toolName === 'get_guardian_status' ? formatStatusSummary(telemetry) : null,
        );
        return;
      }

      if (toolName === 'get_guardian_events') {
        const telemetry = getLiveTelemetry({
          conversationId: String(args.conversationId || ''),
          scope: String(args.scope || 'all'),
          outcome: String(args.outcome || ''),
          limit: Math.min(Math.max(Number(args.limit || 50), 1), 200),
        });
        okResult(id, {
          activeConversationId: telemetry.activeConversationId,
          count: telemetry.events.length,
          events: telemetry.events,
        });
        return;
      }

      if (toolName === 'verify_action') {
        const res = evaluateActionLocal({
          action: String(args.action || ''),
          targetPath: String(args.targetPath || ''),
          context: String(args.context || ''),
          conversationId: String(args.conversationId || ''),
        });
        okResult(id, res);
        return;
      }

      send({
        jsonrpc: '2.0',
        id,
        error: { code: -32601, message: `Unknown tool: ${toolName}` },
      });
    } catch (err) {
      errResult(id, err instanceof Error ? err.message : String(err));
    }
    return;
  }

  send({
    jsonrpc: '2.0',
    id,
    error: { code: -32601, message: `Method not found: ${method}` },
  });
}

const isMain = process.argv[1] && new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1').toLowerCase() === process.argv[1].replace(/\\/g, '/').toLowerCase();
if (isMain) {
  const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on('line', (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    try {
      const parsed = JSON.parse(trimmed);
      handleRpcMessage(parsed).catch((err) => {
        if (parsed?.id !== undefined) {
          errResult(parsed.id, err instanceof Error ? err.message : String(err));
        }
      });
    } catch {
      send({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } });
    }
  });
}
