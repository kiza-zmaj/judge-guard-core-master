import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';

export const PROVIDERS = {
  gemini: {
    label: 'Google Gemini',
    envVar: 'GEMINI_API_KEY',
    defaultBaseUrl: 'https://generativelanguage.googleapis.com/v1beta',
    docsUrl: 'https://aistudio.google.com/apikey',
  },
  openai: {
    label: 'OpenAI',
    envVar: 'OPENAI_API_KEY',
    defaultBaseUrl: 'https://api.openai.com/v1',
    docsUrl: 'https://platform.openai.com/api-keys',
  },
  openrouter: {
    label: 'OpenRouter',
    envVar: 'OPENROUTER_API_KEY',
    defaultBaseUrl: 'https://openrouter.ai/api/v1',
    docsUrl: 'https://openrouter.ai/keys',
  },
  anthropic: {
    label: 'Anthropic',
    envVar: 'ANTHROPIC_API_KEY',
    defaultBaseUrl: 'https://api.anthropic.com/v1',
    docsUrl: 'https://console.anthropic.com/settings/keys',
  },
  custom: {
    label: 'Custom (OpenAI-compatible)',
    envVar: 'CUSTOM_API_KEY',
    defaultBaseUrl: '',
    docsUrl: '',
  },
};

export function resolveConfigPath() {
  if (process.env.JUDGEGUARD_MODEL_CONFIG?.trim()) {
    return process.env.JUDGEGUARD_MODEL_CONFIG.trim();
  }
  const pluginData = process.env.PLUGIN_DATA?.trim();
  if (pluginData) {
    return join(pluginData, 'model_config.json');
  }
  const appData =
    process.env.ANTIGRAVITY_APP_DATA_DIR?.trim() ||
    join(homedir(), '.gemini', 'antigravity');
  return join(appData, 'plugin_data', 'judge-guard', 'model_config.json');
}

export function maskApiKey(key) {
  if (!key || typeof key !== 'string') return '';
  const trimmed = key.trim();
  if (trimmed.length <= 8) return '****';
  return `${trimmed.slice(0, 4)}...${trimmed.slice(-4)}`;
}

export function loadRawConfig(configPath = resolveConfigPath()) {
  try {
    if (!existsSync(configPath)) return {};
    const parsed = JSON.parse(readFileSync(configPath, 'utf-8'));
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function getPublicConfig(configPath = resolveConfigPath()) {
  const cfg = loadRawConfig(configPath);
  const provider = PROVIDERS[cfg.provider] ? cfg.provider : 'gemini';
  const keys = cfg.keys && typeof cfg.keys === 'object' ? cfg.keys : {};
  const savedKey = typeof keys[provider] === 'string' ? keys[provider] : '';
  const envVar = PROVIDERS[provider]?.envVar;
  const envKey = envVar ? (process.env[envVar] || '').trim() : '';

  const providerStatus = {};
  for (const [id, meta] of Object.entries(PROVIDERS)) {
    const k = typeof keys[id] === 'string' ? keys[id] : '';
    const ek = meta.envVar ? (process.env[meta.envVar] || '').trim() : '';
    providerStatus[id] = {
      label: meta.label,
      docsUrl: meta.docsUrl,
      defaultBaseUrl: meta.defaultBaseUrl,
      hasSavedKey: Boolean(k),
      hasEnvKey: Boolean(ek),
      maskedKey: k ? maskApiKey(k) : (ek ? `${maskApiKey(ek)} (env)` : ''),
    };
  }

  return {
    provider,
    model: typeof cfg.model === 'string' ? cfg.model : '',
    baseUrl: typeof cfg.baseUrl === 'string' ? cfg.baseUrl : '',
    keyPresent: Boolean(savedKey || envKey),
    maskedKey: savedKey ? maskApiKey(savedKey) : (envKey ? `${maskApiKey(envKey)} (env)` : ''),
    updatedAt: cfg.updatedAt || null,
    providers: providerStatus,
  };
}

export function resolveEffectiveKey(provider, explicitKey = '', configPath = resolveConfigPath()) {
  const trimmed = typeof explicitKey === 'string' ? explicitKey.trim() : '';
  if (trimmed) return trimmed;
  const cfg = loadRawConfig(configPath);
  const saved = cfg.keys && typeof cfg.keys[provider] === 'string' ? cfg.keys[provider].trim() : '';
  if (saved) return saved;
  const envVar = PROVIDERS[provider]?.envVar;
  return envVar ? (process.env[envVar] || '').trim() : '';
}

export function saveModelConfig(
  { provider = 'gemini', model = '', baseUrl = '', apiKey = '', clearKey = false },
  configPath = resolveConfigPath(),
) {
  const safeProvider = PROVIDERS[provider] ? provider : 'gemini';
  const existing = loadRawConfig(configPath);
  const keys = existing.keys && typeof existing.keys === 'object' ? { ...existing.keys } : {};

  if (clearKey) {
    delete keys[safeProvider];
  } else if (typeof apiKey === 'string' && apiKey.trim()) {
    keys[safeProvider] = apiKey.trim();
  }

  const next = {
    provider: safeProvider,
    model: typeof model === 'string' ? model.trim() : '',
    baseUrl: typeof baseUrl === 'string' ? baseUrl.trim() : '',
    keys,
    updatedAt: new Date().toISOString(),
  };

  mkdirSync(dirname(configPath), { recursive: true });
  writeFileSync(configPath, JSON.stringify(next, null, 2), { encoding: 'utf-8', mode: 0o600 });
  return getPublicConfig(configPath);
}

function validateBaseUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error('Invalid custom Base URL.');
  }
  const isLocal = parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost';
  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLocal)) {
    throw new Error('Custom Base URL must use https:// (or http://localhost).');
  }
  return parsed.href.replace(/\/+$/, '');
}

export async function fetchModelsForProvider({
  provider = 'gemini',
  apiKey = '',
  baseUrl = '',
  fetchImpl = globalThis.fetch,
  configPath = resolveConfigPath(),
}) {
  const safeProvider = PROVIDERS[provider] ? provider : 'gemini';
  const key = resolveEffectiveKey(safeProvider, apiKey, configPath);
  if (!key) {
    throw new Error(`API key is required for ${PROVIDERS[safeProvider].label}.`);
  }

  let url = '';
  let headers = { Accept: 'application/json' };

  if (safeProvider === 'gemini') {
    url = 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=200';
    headers['x-goog-api-key'] = key;
  } else if (safeProvider === 'openai') {
    url = 'https://api.openai.com/v1/models';
    headers.Authorization = `Bearer ${key}`;
  } else if (safeProvider === 'openrouter') {
    url = 'https://openrouter.ai/api/v1/models';
    headers.Authorization = `Bearer ${key}`;
  } else if (safeProvider === 'anthropic') {
    url = 'https://api.anthropic.com/v1/models';
    headers['x-api-key'] = key;
    headers['anthropic-version'] = '2023-06-01';
  } else {
    const cleanBase = validateBaseUrl(baseUrl);
    url = `${cleanBase}/models`;
    headers.Authorization = `Bearer ${key}`;
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15000);
  let res;
  try {
    res = await fetchImpl(url, { method: 'GET', headers, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }

  if (!res.ok) {
    const errText = await res.text().catch(() => '');
    let msg = `Provider returned HTTP ${res.status}`;
    try {
      const parsedErr = JSON.parse(errText);
      msg = parsedErr?.error?.message || parsedErr?.message || msg;
    } catch {
      if (errText) msg = `${msg}: ${errText.slice(0, 180)}`;
    }
    throw new Error(msg);
  }

  const data = await res.json();
  let models = [];

  if (safeProvider === 'gemini') {
    const rawList = Array.isArray(data.models) ? data.models : [];
    models = rawList
      .filter((m) => {
        const methods = Array.isArray(m.supportedGenerationMethods) ? m.supportedGenerationMethods : [];
        return methods.length === 0 || methods.includes('generateContent');
      })
      .map((m) => ({
        id: String(m.name || '').replace(/^models\//, ''),
        displayName: String(m.displayName || m.name || '').replace(/^models\//, ''),
        description: String(m.description || '').slice(0, 140),
        inputTokenLimit: m.inputTokenLimit ?? null,
        outputTokenLimit: m.outputTokenLimit ?? null,
      }));
  } else {
    const rawList = Array.isArray(data.data) ? data.data : (Array.isArray(data.models) ? data.models : []);
    models = rawList.map((m) => ({
      id: String(m.id || m.name || ''),
      displayName: String(m.display_name || m.name || m.id || ''),
      description: String(m.description || '').slice(0, 140),
      inputTokenLimit: m.context_length ?? m.context_window ?? null,
      outputTokenLimit: m.max_output_tokens ?? null,
    }));
  }

  models = models.filter((m) => m.id).sort((a, b) => a.id.localeCompare(b.id));
  return { provider: safeProvider, count: models.length, models };
}
