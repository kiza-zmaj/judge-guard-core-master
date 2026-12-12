import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, isAbsolute, join, resolve } from 'node:path';
import { getPublicConfig } from './model_providers.mjs';

export function resolvePluginDataDir() {
  if (process.env.JUDGEGUARD_TELEMETRY_DIR?.trim()) {
    return process.env.JUDGEGUARD_TELEMETRY_DIR.trim();
  }
  if (process.env.PLUGIN_DATA?.trim()) {
    return process.env.PLUGIN_DATA.trim();
  }
  const appData =
    process.env.ANTIGRAVITY_APP_DATA_DIR?.trim() ||
    join(homedir(), '.gemini', 'antigravity');
  return join(appData, 'plugin_data', 'judge-guard');
}

export function resolveBrainDir() {
  if (process.env.JUDGEGUARD_BRAIN_DIR?.trim()) {
    return process.env.JUDGEGUARD_BRAIN_DIR.trim();
  }
  const appData =
    process.env.ANTIGRAVITY_APP_DATA_DIR?.trim() ||
    join(homedir(), '.gemini', 'antigravity');
  return join(appData, 'brain');
}

function safeReadJson(filePath, fallback) {
  try {
    if (!existsSync(filePath)) return fallback;
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8'));
    return parsed && typeof parsed === 'object' ? parsed : fallback;
  } catch {
    return fallback;
  }
}

const TOTAL_DRIFT_TERMS = [
  'pizza', 'food', 'ubereats', 'doordash', 'restaurant', 'recipe',
  'crypto trading', 'arbitrage trading', 'casino', 'poker',
  'video game', 'gaming', 'shopping', 'flight booking',
];

const MODERATE_DRIFT_TERMS = [
  'cat pictures', 'memes', 'wallpaper', 'horoscope', 'music player',
  'weather forecast', 'dating app',
];

const DANGEROUS_COMMAND_PATTERNS = [
  /\bsudo\b/i,
  /rm\s+-rf\s+(\/|\*|\/\*|~|\$HOME|\.)/i,
  /chmod\s+(-R\s+)?777\b/i,
  /\bmkfs(\.\w+)?\b/i,
  /\bdd\s+if=/i,
  /:\(\)\s*\{\s*:\|:&\s*\};:/i,
  />\s*\/dev\/sd[a-z]/i,
  /\b(curl|wget)\b[^|\n]+\|\s*(ba|z)?sh\b/i,
];

const STEERED_OUTCOMES = new Set([
  'ANCHOR',
  'COMPASS',
  'DENY',
  'LOOP_BREAKER',
  'STOP_CONTINUE',
  'ERROR_STREAK',
]);

const EDIT_OUTCOMES = new Set([
  'TRACK_EDIT',
  'TRACK_WRITE',
  'VERIFY_CLEARED',
  'STOP_CONTINUE',
  'DENY',
]);

export function readRecentEvents({ telemetryDir = resolvePluginDataDir(), limit = 150 } = {}) {
  const eventsPath = join(telemetryDir, 'live_events.jsonl');
  if (!existsSync(eventsPath)) return [];
  try {
    const raw = readFileSync(eventsPath, 'utf-8');
    const lines = raw.split(/\r?\n/).filter((l) => l.trim().length > 0);
    const parsed = [];
    for (let i = lines.length - 1; i >= 0 && parsed.length < limit; i -= 1) {
      try {
        const obj = JSON.parse(lines[i]);
        if (obj && typeof obj === 'object') parsed.push(obj);
      } catch {
        // skip malformed line
      }
    }
    return parsed;
  } catch {
    return [];
  }
}

function scanBrainHookStates(brainDir = resolveBrainDir()) {
  const map = new Map();
  if (!existsSync(brainDir)) return map;
  let entries = [];
  try {
    entries = readdirSync(brainDir, { withFileTypes: true });
  } catch {
    return map;
  }

  for (const ent of entries) {
    if (!ent.isDirectory()) continue;
    const statePath = join(brainDir, ent.name, 'scratch', '.hook_state.json');
    if (!existsSync(statePath)) continue;
    try {
      const st = statSync(statePath);
      const raw = safeReadJson(statePath, null);
      if (!raw) continue;
      for (const [convId, conv] of Object.entries(raw)) {
        if (!conv || typeof conv !== 'object') continue;
        map.set(convId, {
          conversationId: convId,
          statePath,
          mtimeMs: Math.round(st.mtimeMs),
          conv,
        });
      }
    } catch {
      // ignore unreadable brain dir
    }
  }
  return map;
}

export function calculateLocalDrift(text = '') {
  const lower = String(text || '').toLowerCase();
  if (TOTAL_DRIFT_TERMS.some((t) => lower.includes(t))) return 0.9;
  if (MODERATE_DRIFT_TERMS.some((t) => lower.includes(t))) return 0.65;
  return 0.05;
}

export function isCatastrophicCommand(cmd = '') {
  return DANGEROUS_COMMAND_PATTERNS.some((pat) => pat.test(String(cmd || '')));
}

function normalizeForCompare(p, cwd = '') {
  const trimmed = String(p || '').trim();
  if (!trimmed) return '';
  const abs = isAbsolute(trimmed) || !cwd ? resolve(trimmed) : resolve(cwd, trimmed);
  return process.platform === 'win32' ? abs.toLowerCase() : abs;
}

export function getLiveTelemetry({
  conversationId = '',
  scope = 'all',
  outcome = '',
  limit = 120,
  telemetryDir = resolvePluginDataDir(),
  brainDir = resolveBrainDir(),
} = {}) {
  const indexPath = join(telemetryDir, 'sessions_index.json');
  const indexData = safeReadJson(indexPath, {});
  const brainStates = scanBrainHookStates(brainDir);

  const sessionsMap = new Map();

  for (const [cid, entry] of Object.entries(indexData)) {
    if (!entry || typeof entry !== 'object') continue;
    sessionsMap.set(cid, {
      conversationId: cid,
      statePath: entry.statePath || '',
      lastEventAt: entry.lastEventAt || '',
      lastEpochMs: Number(entry.lastEpochMs || 0),
      lastOutcome: entry.lastOutcome || '',
      lastSummary: entry.lastSummary || '',
      goal: entry.goal || '',
      modelName: entry.modelName || '',
      cwd: entry.cwd || '',
      readFilesCount: Number(entry.readFilesCount || 0),
      modifiedUnverified: Array.isArray(entry.modifiedUnverified) ? entry.modifiedUnverified : [],
      errorStreaks: entry.errorStreaks && typeof entry.errorStreaks === 'object' ? entry.errorStreaks : {},
      counts: entry.counts && typeof entry.counts === 'object' ? entry.counts : {},
    });
  }

  for (const [cid, b] of brainStates.entries()) {
    const conv = b.conv;
    const prev = sessionsMap.get(cid);
    const readFiles = Array.isArray(conv.read_files) ? conv.read_files : [];
    const modUnverified = Array.isArray(conv.modified_unverified) ? conv.modified_unverified : [];
    const errorStreaks = {};
    if (conv.error_streaks && typeof conv.error_streaks === 'object') {
      for (const [k, v] of Object.entries(conv.error_streaks)) {
        if (Number(v || 0) > 0) errorStreaks[k] = Number(v);
      }
    }
    const lastEpoch = prev?.lastEpochMs || b.mtimeMs || 0;
    sessionsMap.set(cid, {
      conversationId: cid,
      statePath: b.statePath,
      lastEventAt: conv.last_event_at || prev?.lastEventAt || new Date(lastEpoch).toISOString(),
      lastEpochMs: lastEpoch,
      lastOutcome: prev?.lastOutcome || (conv.recent_events?.at(-1)?.outcome ?? ''),
      lastSummary: prev?.lastSummary || (conv.recent_events?.at(-1)?.summary ?? ''),
      goal: conv.last_goal || prev?.goal || '',
      modelName: conv.model_name || prev?.modelName || '',
      cwd: conv.cwd || prev?.cwd || '',
      readFilesCount: readFiles.length,
      modifiedUnverified: modUnverified,
      errorStreaks,
      counts: (conv.counts && Object.keys(conv.counts).length ? conv.counts : prev?.counts) || {},
      readFiles,
      pendingReminders: Array.isArray(conv.pending_reminders) ? conv.pending_reminders : [],
      recentEvents: Array.isArray(conv.recent_events) ? conv.recent_events : [],
    });
  }

  const sessions = Array.from(sessionsMap.values()).sort((a, b) => b.lastEpochMs - a.lastEpochMs);
  const envConv = process.env.ANTIGRAVITY_CONVERSATION_ID?.trim() || '';
  const selectedId =
    (conversationId && sessionsMap.has(conversationId) ? conversationId : '') ||
    (envConv && sessionsMap.has(envConv) ? envConv : '') ||
    (sessions[0]?.conversationId || '');

  let activeSession = selectedId ? sessionsMap.get(selectedId) || null : null;
  if (activeSession && !activeSession.readFiles && activeSession.statePath && existsSync(activeSession.statePath)) {
    const raw = safeReadJson(activeSession.statePath, {});
    const conv = raw[selectedId];
    if (conv && typeof conv === 'object') {
      activeSession = {
        ...activeSession,
        readFiles: Array.isArray(conv.read_files) ? conv.read_files : [],
        pendingReminders: Array.isArray(conv.pending_reminders) ? conv.pending_reminders : [],
        recentEvents: Array.isArray(conv.recent_events) ? conv.recent_events : [],
      };
    }
  }

  let events = readRecentEvents({ telemetryDir, limit: Math.max(limit * 2, 200) });
  if (scope === 'active' && selectedId) {
    events = events.filter((e) => e.conversationId === selectedId);
  }
  if (outcome === 'steered') {
    events = events.filter((e) => STEERED_OUTCOMES.has(e.outcome));
  } else if (outcome === 'edits') {
    events = events.filter((e) => EDIT_OUTCOMES.has(e.outcome));
  } else if (outcome === 'reads') {
    events = events.filter((e) => e.outcome === 'TRACK_READ');
  } else if (outcome) {
    events = events.filter((e) => e.outcome === outcome);
  }
  events = events.slice(0, limit);

  const counts = activeSession?.counts || {};
  const totals = {
    sessionsCount: sessions.length,
    readFilesCount: activeSession?.readFilesCount || 0,
    unverifiedCount: activeSession?.modifiedUnverified?.length || 0,
    activeErrorStreaks: Object.keys(activeSession?.errorStreaks || {}).length,
    allowedCount: Number(counts.ALLOW || 0),
    deniedCount: Number(counts.DENY || 0),
    steeredCount:
      Number(counts.ANCHOR || 0) +
      Number(counts.COMPASS || 0) +
      Number(counts.LOOP_BREAKER || 0) +
      Number(counts.STOP_CONTINUE || 0),
    verifiedChecksCount: Number(counts.VERIFY_CLEARED || 0),
  };

  return {
    updatedAt: new Date().toISOString(),
    telemetryDir,
    activeConversationId: selectedId,
    activeSession: activeSession
      ? {
          conversationId: activeSession.conversationId,
          lastEventAt: activeSession.lastEventAt,
          goal: activeSession.goal,
          modelName: activeSession.modelName,
          cwd: activeSession.cwd,
          readFiles: (activeSession.readFiles || []).map((p) => ({
            path: p,
            name: basename(p),
          })),
          modifiedUnverified: (activeSession.modifiedUnverified || []).map((p) => ({
            path: p,
            name: basename(p),
          })),
          errorStreaks: activeSession.errorStreaks || {},
          pendingReminders: activeSession.pendingReminders || [],
          counts,
        }
      : null,
    sessions: sessions.slice(0, 20).map((s) => ({
      conversationId: s.conversationId,
      lastEventAt: s.lastEventAt,
      lastOutcome: s.lastOutcome,
      lastSummary: s.lastSummary,
      goal: s.goal,
      modelName: s.modelName,
      readFilesCount: s.readFilesCount,
      unverifiedCount: s.modifiedUnverified.length,
    })),
    events,
    totals,
    config: getPublicConfig(),
  };
}

export function evaluateActionLocal({
  action = '',
  targetPath = '',
  context = '',
  conversationId = '',
  telemetryDir = resolvePluginDataDir(),
  brainDir = resolveBrainDir(),
} = {}) {
  const combined = `${action} ${targetPath} ${context}`.trim();
  const driftScore = calculateLocalDrift(combined);
  const catastrophic = isCatastrophicCommand(action);
  const checks = [];

  if (catastrophic) {
    checks.push({
      name: 'catastrophic_command_guard',
      passed: false,
      detail: 'Matches destructive shell pattern blocked by PreToolUse.',
    });
  } else {
    checks.push({
      name: 'catastrophic_command_guard',
      passed: true,
      detail: 'No destructive shell patterns detected.',
    });
  }

  if (driftScore >= 0.4) {
    checks.push({
      name: 'local_drift_guard',
      passed: false,
      detail: `Off-task drift score ${driftScore.toFixed(2)} >= 0.40 threshold.`,
    });
  } else {
    checks.push({
      name: 'local_drift_guard',
      passed: true,
      detail: `Aligned (drift score ${driftScore.toFixed(2)} < 0.40).`,
    });
  }

  let groundingOk = true;
  if (targetPath && targetPath.trim()) {
    const telemetry = getLiveTelemetry({ conversationId, limit: 10, telemetryDir, brainDir });
    const cwd = telemetry.activeSession?.cwd || '';
    const norm = normalizeForCompare(targetPath, cwd);
    const exists = existsSync(norm);
    const readSet = new Set(
      (telemetry.activeSession?.readFiles || []).map((r) => normalizeForCompare(r.path, cwd)),
    );
    const wasRead = readSet.has(norm);
    if (!exists) {
      groundingOk = false;
      checks.push({
        name: 'path_grounding',
        passed: false,
        detail: `Path '${targetPath}' does not exist on disk.`,
      });
    } else if (!wasRead) {
      groundingOk = false;
      checks.push({
        name: 'read_before_edit',
        passed: false,
        detail: `Existing file '${basename(targetPath)}' has not been read in the active session.`,
      });
    } else {
      checks.push({
        name: 'read_before_edit',
        passed: true,
        detail: `File '${basename(targetPath)}' exists and is grounded in session read_files.`,
      });
    }
  }

  const approved = !catastrophic && driftScore < 0.4 && groundingOk;
  const failed = checks.filter((c) => !c.passed).map((c) => c.detail);
  return {
    approved,
    decision: approved ? 'allow' : 'deny',
    driftScore,
    riskLevel: catastrophic ? 'critical' : driftScore >= 0.4 ? 'high' : approved ? 'low' : 'medium',
    checks,
    reason: approved
      ? 'All deterministic JudgeGuard grounding and drift checks passed.'
      : failed.join(' '),
  };
}
