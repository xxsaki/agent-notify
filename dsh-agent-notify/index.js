// @ts-check

/**
 * Optional DeepSeek Harness companion for Agent Notify.
 *
 * The plugin only watches Agent Notify's local project files. When a mapped
 * session is idle and the project has unclaimed, unexpired instructions, it
 * asks that session to call the existing wait_instruction MCP tool. It never
 * reads mail configuration, sends mail, or writes session/instruction data.
 */

import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import z from '@deepseek-ai/schemastery';

export const name = 'dsh-agent-notify';
export const inject = ['sessionController'];

/**
 * Settings schema rendered by DSH's plugin settings page. Every field is
 * volatile so a save is applied to the running plugin without restarting the
 * whole row; `apply` re-reads the live values via the field proxies.
 */
export const Config = z.object({
  enabled: z.boolean().default(false).volatile(),
  paused: z.boolean().default(false).volatile(),
  dataDir: z.string().default('').volatile(),
  projects: z.dict(z.object({ sessionId: z.string().required() })).default({}).volatile(),
});

export const POLL_INTERVAL_MS = 5_000;
export const COOL_DOWN_MS = 30_000;
export const RETRY_DELAY_MS = 120_000;
export const MAX_WAKE_ATTEMPTS = 2;
export const WAKE_WINDOW_MS = 10 * 60 * 1000;
export const MAX_WAKES_PER_WINDOW = 3;
export const WAKE_STATE_DIR = '.dsh-agent-notify';
export const WAKE_STATE_FILE = 'wake-state.json';

const NOTICE_RATE_LIMIT_MS = 60_000;

const PROJECT_PATTERN = /^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$/;
const INSTRUCTION_TYPES = new Set(['instruction', 'wait_user', 'stop']);
const MAX_INSTRUCTION_CHARS = 4000;
const ISO_WITH_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

/**
 * @typedef {object} ProjectMapping
 * @property {string} project
 * @property {string} sessionId
 */

/**
 * @typedef {object} NormalizedConfig
 * @property {boolean} active
 * @property {boolean} [paused]
 * @property {string} [dataDir]
 * @property {ProjectMapping[]} [projects]
 */

/**
 * @typedef {(level: 'info' | 'warn', message: string) => void} LogFunction
 */

/**
 * @typedef {object} ProjectState
 * @property {string | null} key
 * @property {number} attempts
 * @property {number | null} firstAttemptAt
 * @property {number | null} lastAttemptAt
 * @property {string | null} lastNotice
 */

/**
 * @typedef {object} ControlRecord
 * @property {string} id
 * @property {'stop' | 'wait_user'} type
 * @property {number} line
 */

/**
 * @typedef {object} BacklogRecord
 * @property {string[]} ids
 * @property {boolean} hinted
 */

/**
 * @typedef {object} WakeProjectState
 * @property {ControlRecord | null} control
 * @property {BacklogRecord | null} backlog
 * @property {number[]} wakes
 */

/**
 * @typedef {object} WakeState
 * @property {1} version
 * @property {Record<string, WakeProjectState>} projects
 */

/**
 * @param {unknown} value
 * @returns {value is Record<string, any>}
 */
function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/**
 * @param {any} ctx
 * @returns {LogFunction}
 */
function createLogger(ctx) {
  return (level, message) => {
    const text = `[dsh-agent-notify] ${message}`;
    try {
      const logger = ctx?.logger;
      if (logger && typeof logger[level] === 'function') {
        logger[level](text);
      } else if (level === 'warn') {
        console.warn(text);
      } else {
        console.info(text);
      }
    } catch {
      // Logging must never break the plugin or the host.
    }
  };
}

/**
 * Validate and normalize the Cordis config. Invalid global settings make the
 * plugin inactive; an invalid project entry only disables that entry.
 *
 * @param {any} raw
 * @param {LogFunction} [log]
 * @returns {NormalizedConfig}
 */
export function normalizeConfig(raw, log = () => {}) {
  if (raw === undefined) {
    return { active: false };
  }
  if (!isRecord(raw)) {
    log('warn', '配置无效：config 必须是对象；插件不激活。');
    return { active: false };
  }

  const enabled = raw.enabled ?? false;
  if (typeof enabled !== 'boolean') {
    log('warn', '配置无效：enabled 必须是布尔值；插件不激活。');
    return { active: false };
  }
  if (!enabled) {
    return { active: false };
  }

  const dataDir = raw.dataDir;
  if (
    typeof dataDir !== 'string' ||
    !dataDir.trim() ||
    dataDir.includes('\0') ||
    !path.isAbsolute(dataDir)
  ) {
    log('warn', '配置无效：enabled 为 true 时 dataDir 必须是必填的绝对路径；插件不激活。');
    return { active: false };
  }

  const rawProjects = raw.projects ?? {};
  if (!isRecord(rawProjects)) {
    log('warn', '配置无效：projects 必须是项目名到 { sessionId } 的对象；插件不激活。');
    return { active: false };
  }

  /** @type {ProjectMapping[]} */
  const candidates = [];
  for (const [project, mapping] of Object.entries(rawProjects)) {
    if (!PROJECT_PATTERN.test(project)) {
      log('warn', '配置无效：projects 中存在不合法的项目名，已禁用该项。');
      continue;
    }
    if (
      !isRecord(mapping) ||
      typeof mapping.sessionId !== 'string' ||
      !mapping.sessionId.trim() ||
      mapping.sessionId !== mapping.sessionId.trim() ||
      mapping.sessionId.length > 512 ||
      /[\0-\x1f\x7f]/.test(mapping.sessionId)
    ) {
      log('warn', `配置无效：项目 ${project} 缺少合法的 sessionId，已禁用该项。`);
      continue;
    }
    candidates.push({ project, sessionId: mapping.sessionId });
  }

  /** @type {Map<string, number>} */
  const sessionCounts = new Map();
  for (const item of candidates) {
    sessionCounts.set(item.sessionId, (sessionCounts.get(item.sessionId) ?? 0) + 1);
  }

  /** @type {ProjectMapping[]} */
  const projects = [];
  for (const item of candidates) {
    if ((sessionCounts.get(item.sessionId) ?? 0) > 1) {
      log('warn', `配置无效：项目 ${item.project} 与其他项目映射到同一会话，已禁用该冲突项。`);
      continue;
    }
    projects.push(item);
  }

  if (projects.length === 0) {
    log('warn', '已启用，但没有可用的项目与会话映射；不执行唤醒。');
  }

  return {
    active: true,
    dataDir: path.resolve(dataDir),
    projects,
  };
}

/**
 * Strict validation used by the running plugin and the settings page. Unlike
 * normalizeConfig (kept lenient for backwards compatibility), any invalid
 * field makes the whole configuration invalid so that a save can never
 * silently drop a mapping or disable the wake monitor.
 *
 * @param {any} raw
 * @returns {{ ok: true, active: boolean, paused: boolean, dataDir: string, projects: ProjectMapping[] } | { ok: false, error: string }}
 */
export function validateConfig(raw) {
  if (!isRecord(raw)) {
    return { ok: false, error: '配置无效：config 必须是对象。' };
  }
  const enabled = raw.enabled ?? false;
  if (typeof enabled !== 'boolean') {
    return { ok: false, error: '配置无效：enabled 必须是布尔值。' };
  }
  const paused = raw.paused ?? false;
  if (typeof paused !== 'boolean') {
    return { ok: false, error: '配置无效：paused 必须是布尔值。' };
  }
  if (!enabled) {
    return { ok: true, active: false, paused, dataDir: '', projects: [] };
  }

  const dataDir = raw.dataDir;
  if (
    typeof dataDir !== 'string' ||
    !dataDir.trim() ||
    dataDir.includes('\0') ||
    !path.isAbsolute(dataDir)
  ) {
    return { ok: false, error: '配置无效：启用时 dataDir 必须是必填的绝对路径。' };
  }

  const rawProjects = raw.projects ?? {};
  if (!isRecord(rawProjects)) {
    return { ok: false, error: '配置无效：projects 必须是项目名到 { sessionId } 的对象。' };
  }

  /** @type {ProjectMapping[]} */
  const projects = [];
  /** @type {Map<string, string>} */
  const seen = new Map();
  for (const [project, mapping] of Object.entries(rawProjects)) {
    if (!PROJECT_PATTERN.test(project)) {
      return { ok: false, error: `配置无效：项目名 ${JSON.stringify(project)} 不合法。` };
    }
    if (
      !isRecord(mapping) ||
      typeof mapping.sessionId !== 'string' ||
      !mapping.sessionId.trim() ||
      mapping.sessionId !== mapping.sessionId.trim() ||
      mapping.sessionId.length > 512 ||
      /[\0-\x1f\x7f]/.test(mapping.sessionId)
    ) {
      return { ok: false, error: `配置无效：项目 ${project} 缺少合法的 sessionId。` };
    }
    if (seen.has(mapping.sessionId)) {
      return {
        ok: false,
        error: `配置无效：项目 ${seen.get(mapping.sessionId)} 与 ${project} 映射到同一会话。`,
      };
    }
    seen.set(mapping.sessionId, project);
    projects.push({ project, sessionId: mapping.sessionId });
  }

  return { ok: true, active: true, paused, dataDir: path.resolve(dataDir), projects };
}

/**
 * Read one top-level config field, accepting both a plain value and a
 * Schemastery `.volatile()` field (whose live value is read via `.get()`).
 *
 * @param {any} config
 * @param {string} key
 */
function configField(config, key) {
  const value = config === null || config === undefined ? undefined : config[key];
  if (value !== null && typeof value === 'object' && typeof value.get === 'function') {
    try {
      return value.get();
    } catch {
      return undefined;
    }
  }
  return value;
}

/**
 * @param {any} config
 */
function readLiveConfig(config) {
  return {
    enabled: configField(config, 'enabled'),
    paused: configField(config, 'paused'),
    dataDir: configField(config, 'dataDir'),
    projects: configField(config, 'projects'),
  };
}

const ALLOWED_REGISTRY_KEYS = new Set(['project', 'path', 'registered_at']);

/**
 * Read the registered Agent Notify project names from `<dataDir>/projects.json`.
 * The file is only read, never written. The rules mirror the core registry
 * reader closely enough that a corrupt registry is reported instead of being
 * offered as selectable options.
 *
 * @param {unknown} dataDir
 * @returns {{ ok: true, projects: string[] } | { ok: false, error: string }}
 */
export function readRegisteredProjects(dataDir) {
  if (typeof dataDir !== 'string' || !dataDir.trim()) {
    return { ok: true, projects: [] };
  }
  if (dataDir.includes('\0') || !path.isAbsolute(dataDir)) {
    return { ok: false, error: 'dataDir 必须是绝对路径。' };
  }

  let text;
  try {
    text = fs.readFileSync(path.join(dataDir, 'projects.json'), 'utf8');
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code === 'ENOENT') {
      return { ok: true, projects: [] };
    }
    return { ok: false, error: '无法读取项目登记表 projects.json。' };
  }

  let raw;
  try {
    raw = JSON.parse(text);
  } catch {
    return { ok: false, error: '项目登记表 projects.json 不是有效 JSON。' };
  }
  if (!isRecord(raw) || !Array.isArray(raw.projects)) {
    return { ok: false, error: '项目登记表 projects.json 顶层必须是含 projects 数组的对象。' };
  }

  const names = new Set();
  for (const item of raw.projects) {
    if (!isRecord(item)) {
      return { ok: false, error: '项目登记表 projects.json 损坏：项目条目不是对象。' };
    }
    const project = item.project;
    if (typeof project !== 'string' || !PROJECT_PATTERN.test(project)) {
      return { ok: false, error: '项目登记表 projects.json 损坏：存在不合法的项目名。' };
    }
    if (Object.keys(item).some((key) => !ALLOWED_REGISTRY_KEYS.has(key))) {
      return { ok: false, error: `项目登记表 projects.json 损坏：项目 ${project} 含不支持的字段。` };
    }
    if (names.has(project)) {
      return { ok: false, error: `项目登记表 projects.json 损坏：项目 ${project} 重复登记。` };
    }
    const projectPath = item.path;
    if (
      projectPath !== undefined &&
      projectPath !== null &&
      (typeof projectPath !== 'string' || !projectPath.trim())
    ) {
      return { ok: false, error: `项目登记表 projects.json 损坏：项目 ${project} 的 path 必须是非空字符串或 null。` };
    }
    if (parseAwareIso(item.registered_at) === null) {
      return { ok: false, error: `项目登记表 projects.json 损坏：项目 ${project} 的 registered_at 必须是带时区的 ISO 8601 时间。` };
    }
    names.add(project);
  }
  return { ok: true, projects: [...names].sort() };
}

/**
 * Read-only HTTP resource behind the settings page: returns the registered
 * project names as JSON. The dataDir is read live on every request, so a
 * saved change is reflected without re-registering the route.
 *
 * @param {any} config
 */
function createProjectsResource(config) {
  const headers = {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
  };
  return async () => {
    try {
      const live = readLiveConfig(config);
      const result = readRegisteredProjects(live.dataDir);
      if (!result.ok) {
        return new Response(JSON.stringify({ ok: false, error: result.error }), { status: 500, headers });
      }
      return new Response(JSON.stringify({ ok: true, projects: result.projects }), { status: 200, headers });
    } catch {
      return new Response(
        JSON.stringify({ ok: false, error: '无法读取项目登记表 projects.json。' }),
        { status: 500, headers },
      );
    }
  };
}

/**
 * Read the fields from state.json that decide whether an instruction is still
 * unclaimed. A malformed state is treated as unavailable, never as empty.
 *
 * @param {string} projectDir
 * @returns {{ seen: Set<string>, consumed: Set<string>, pending: Set<string> }}
 */
export function readClaimState(projectDir) {
  const file = path.join(projectDir, 'state.json');
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code === 'ENOENT') {
      return { seen: new Set(), consumed: new Set(), pending: new Set() };
    }
    throw new Error('state-unreadable');
  }

  let raw;
  try {
    raw = JSON.parse(text);
  } catch {
    throw new Error('state-corrupt');
  }
  if (!isRecord(raw)) {
    throw new Error('state-corrupt');
  }

  /** @param {unknown} value @returns {Set<string>} */
  const stringSet = (value) => {
    if (value === undefined) return new Set();
    if (!Array.isArray(value) || value.some((item) => typeof item !== 'string')) {
      throw new Error('state-corrupt');
    }
    return new Set(value);
  };

  const offset = raw.instructions_offset === undefined ? 0 : raw.instructions_offset;
  if (typeof offset !== 'number' || !Number.isInteger(offset) || offset < 0) {
    throw new Error('state-corrupt');
  }

  const seen = stringSet(raw.seen_ids);
  const consumed = stringSet(raw.consumed_ids);
  const pending = new Set();
  if (raw.pending !== undefined && raw.pending !== null) {
    const parsedPending = parseInstruction(raw.pending);
    if (parsedPending === null || raw.pending.type !== 'instruction') {
      throw new Error('state-corrupt');
    }
    pending.add(parsedPending.id);
  }

  const rateLimits = raw.rate_limits === undefined ? {} : raw.rate_limits;
  if (!isRecord(rateLimits)) {
    throw new Error('state-corrupt');
  }
  for (const entry of Object.values(rateLimits)) {
    if (
      !isRecord(entry) ||
      typeof entry.at !== 'number' ||
      !Number.isFinite(entry.at) ||
      (entry.notification_id !== undefined &&
        entry.notification_id !== null &&
        typeof entry.notification_id !== 'string')
    ) {
      throw new Error('state-corrupt');
    }
  }
  return { seen, consumed, pending };
}

/**
 * @param {unknown} value
 * @returns {number | null}
 */
function parseAwareIso(value) {
  if (typeof value !== 'string' || !value.trim()) return null;
  const text = value.trim();
  if (!ISO_WITH_ZONE.test(text)) return null;
  const parsed = Date.parse(text);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * Mirror the core's validity rules closely enough that malformed lines cannot
 * produce a wake. Only metadata is returned; instruction text is never logged.
 *
 * @param {unknown} value
 * @returns {{ id: string, type: string, expiresAt: number } | null}
 */
function parseInstruction(value) {
  if (!isRecord(value)) return null;
  const { id, type, text, ts, expires_at: expiresRaw, reply_to: replyTo } = value;
  if (typeof id !== 'string' || !id.trim()) return null;
  if (!INSTRUCTION_TYPES.has(type)) return null;
  if (typeof text !== 'string' || !text.trim() || Array.from(text).length > MAX_INSTRUCTION_CHARS) {
    return null;
  }
  const issuedAt = parseAwareIso(ts);
  if (issuedAt === null) return null;
  let expiresAt;
  if (expiresRaw === undefined || expiresRaw === null) {
    expiresAt = issuedAt + 24 * 60 * 60 * 1000;
  } else {
    const parsedExpiry = parseAwareIso(expiresRaw);
    if (parsedExpiry === null) return null;
    expiresAt = parsedExpiry;
  }
  if (replyTo !== undefined && replyTo !== null) {
    if (typeof replyTo !== 'string' || !replyTo.trim()) return null;
  }
  return { id, type, expiresAt };
}

/**
 * @typedef {object} ScannedInstruction
 * @property {number} line 0-based index among the complete lines of instructions.jsonl
 * @property {string} id
 * @property {string} type
 * @property {number} expiresAt
 */

/**
 * Scan one project's Agent Notify files and derive the wake-relevant facts.
 * Only complete lines are considered; the final unterminated line may be in
 * the middle of a concurrent append and will be read on the next pass.
 *
 * @param {string} dataDir
 * @param {string} project
 * @param {number} nowMs
 * @returns {{ ok: true, items: ScannedInstruction[], unclaimedNormalIds: string[], claimedControls: {id: string, type: 'stop' | 'wait_user', line: number}[], controlFirstLineById: Map<string, number> } | { ok: false, reason: string }}
 */
export function scanProject(dataDir, project, nowMs) {
  const projectDir = path.join(dataDir, project);
  let stat;
  try {
    stat = fs.statSync(projectDir);
  } catch {
    return { ok: false, reason: 'project-unavailable' };
  }
  if (!stat.isDirectory()) {
    return { ok: false, reason: 'project-unavailable' };
  }

  let claimState;
  try {
    claimState = readClaimState(projectDir);
  } catch (error) {
    return {
      ok: false,
      reason: /** @type {Error} */ (error).message === 'state-corrupt'
        ? 'state-corrupt'
        : 'state-unreadable',
    };
  }

  let content;
  try {
    content = fs.readFileSync(path.join(projectDir, 'instructions.jsonl'), 'utf8');
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code === 'ENOENT') {
      return { ok: true, items: [], unclaimedNormalIds: [], claimedControls: [], controlFirstLineById: new Map() };
    }
    return { ok: false, reason: 'instructions-unreadable' };
  }

  const lastNewline = content.lastIndexOf('\n');
  if (lastNewline < 0) {
    return { ok: true, items: [], unclaimedNormalIds: [], claimedControls: [], controlFirstLineById: new Map() };
  }

  /** @type {ScannedInstruction[]} */
  const items = [];
  const lines = content.slice(0, lastNewline).split('\n');
  for (let line = 0; line < lines.length; line += 1) {
    const rawLine = lines[line];
    const text = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (!text.trim()) continue;
    let parsed;
    try {
      parsed = parseInstruction(JSON.parse(text));
    } catch {
      continue;
    }
    if (parsed === null) continue;
    items.push({ line, id: parsed.id, type: parsed.type, expiresAt: parsed.expiresAt });
  }

  const unclaimedNormalIds = new Set();
  const controlFirstLineById = new Map();
  for (const item of items) {
    if (item.type === 'instruction') {
      if (claimState.seen.has(item.id)) continue;
      if (claimState.consumed.has(item.id)) continue;
      if (claimState.pending.has(item.id)) continue;
      if (nowMs >= item.expiresAt) continue;
      unclaimedNormalIds.add(item.id);
    } else if (item.type === 'stop' || item.type === 'wait_user') {
      if (!controlFirstLineById.has(item.id)) controlFirstLineById.set(item.id, item.line);
    }
  }

  /** @type {{id: string, type: 'stop' | 'wait_user', line: number}[]} */
  const claimedControls = [];
  const seenControlIds = new Set();
  for (const item of items) {
    if (item.type !== 'stop' && item.type !== 'wait_user') continue;
    if (seenControlIds.has(item.id)) continue;
    if (!claimState.consumed.has(item.id)) continue;
    seenControlIds.add(item.id);
    claimedControls.push({ id: item.id, type: item.type, line: item.line });
  }

  return {
    ok: true,
    items,
    unclaimedNormalIds: [...unclaimedNormalIds].sort(),
    claimedControls,
    controlFirstLineById,
  };
}

/**
 * Return IDs of unexpired normal instructions (`type === 'instruction'`) that
 * wait_instruction has not yet delivered. An instruction in seen_ids,
 * consumed_ids, or pending has already been claimed and must not trigger
 * another wake. `stop` and `wait_user` are never wake candidates.
 *
 * @param {string} dataDir
 * @param {string} project
 * @param {number} nowMs
 * @returns {{ ok: true, ids: string[] } | { ok: false, reason: string }}
 */
export function collectUnclaimed(dataDir, project, nowMs) {
  const scan = scanProject(dataDir, project, nowMs);
  if (!scan.ok) return { ok: false, reason: scan.reason };
  return { ok: true, ids: scan.unclaimedNormalIds };
}

/**
 * Build the follow-up message injected into a mapped session. It deliberately
 * contains only the project name and a pointer to wait_instruction; the
 * instruction body never enters this plugin's message or logs.
 *
 * @param {string} project
 */
export function buildWakeMessage(project) {
  const content = Object.freeze([Object.freeze({
    type: 'text',
    text: `[Agent Notify] ${project} 有新指令，请用 wait_instruction 领取执行。`,
  })]);
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content,
    source: Object.freeze({ kind: 'user' }),
  });
}

/**
 * Build the one-time startup-backlog hint injected into a mapped session.
 * It tells the session to ask the user first and not to claim or execute
 * anything yet; the instruction body never enters this message.
 *
 * @param {string} project
 * @param {number} count
 */
export function buildBacklogHintMessage(project, count) {
  const n = Number.isInteger(count) && count > 0 ? count : 1;
  const content = Object.freeze([Object.freeze({
    type: 'text',
    text: `[Agent Notify] ${project} 启动时检测到 ${n} 条未领取指令，请先提示用户并等待确认，不要调用 wait_instruction 或直接执行。`,
  })]);
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content,
    source: Object.freeze({ kind: 'user' }),
  });
}

/**
 * @returns {WakeState}
 */
export function emptyWakeState() {
  return { version: 1, projects: {} };
}

/**
 * @param {string} dataDir
 */
export function wakeStatePath(dataDir) {
  return path.join(dataDir, WAKE_STATE_DIR, WAKE_STATE_FILE);
}

const WAKE_STATE_TOP_KEYS = new Set(['version', 'projects']);
const WAKE_STATE_PROJECT_KEYS = new Set(['control', 'backlog', 'wakes']);
const WAKE_STATE_CONTROL_KEYS = new Set(['id', 'type', 'line']);
const WAKE_STATE_BACKLOG_KEYS = new Set(['ids', 'hinted']);

/**
 * @param {Record<string, any>} value
 * @param {Set<string>} allowed
 */
function hasOnlyKeys(value, allowed) {
  return Object.keys(value).every((key) => allowed.has(key));
}

/**
 * Strictly validate and canonicalize the runtime wake state. Returns null on
 * any mismatch so that a damaged file is never treated as an empty state.
 *
 * @param {unknown} raw
 * @returns {WakeState | null}
 */
function validateWakeState(raw) {
  if (!isRecord(raw) || !hasOnlyKeys(raw, WAKE_STATE_TOP_KEYS)) return null;
  if (raw.version !== 1) return null;
  if (!isRecord(raw.projects)) return null;

  /** @type {Record<string, WakeProjectState>} */
  const projects = {};
  for (const [project, entryRaw] of Object.entries(raw.projects)) {
    if (!PROJECT_PATTERN.test(project)) return null;
    if (!isRecord(entryRaw) || !hasOnlyKeys(entryRaw, WAKE_STATE_PROJECT_KEYS)) return null;
    /** @type {WakeProjectState} */
    const entry = { control: null, backlog: null, wakes: [] };

    const control = entryRaw.control ?? null;
    if (control !== null) {
      if (!isRecord(control) || !hasOnlyKeys(control, WAKE_STATE_CONTROL_KEYS)) return null;
      if (typeof control.id !== 'string' || !control.id.trim()) return null;
      if (control.type !== 'stop' && control.type !== 'wait_user') return null;
      if (typeof control.line !== 'number' || !Number.isInteger(control.line) || control.line < 0) return null;
      entry.control = { id: control.id, type: control.type, line: control.line };
    }

    const backlog = entryRaw.backlog ?? null;
    if (backlog !== null) {
      if (!isRecord(backlog) || !hasOnlyKeys(backlog, WAKE_STATE_BACKLOG_KEYS)) return null;
      if (!Array.isArray(backlog.ids) || typeof backlog.hinted !== 'boolean') return null;
      if (backlog.ids.length === 0) return null;
      const seen = new Set();
      for (const id of backlog.ids) {
        if (typeof id !== 'string' || !id.trim() || seen.has(id)) return null;
        seen.add(id);
      }
      entry.backlog = { ids: [...backlog.ids].sort(), hinted: backlog.hinted };
    }

    const wakesRaw = entryRaw.wakes ?? [];
    if (!Array.isArray(wakesRaw) || wakesRaw.length > MAX_WAKES_PER_WINDOW) return null;
    for (const timestamp of wakesRaw) {
      if (typeof timestamp !== 'number' || !Number.isFinite(timestamp)) return null;
    }
    entry.wakes = [...wakesRaw];
    projects[project] = entry;
  }
  return { version: 1, projects };
}

/**
 * Read `<dataDir>/.dsh-agent-notify/wake-state.json`. A missing file is an
 * empty state; an unreadable or malformed file is reported as an error so the
 * monitor can fail closed without overwriting it.
 *
 * @param {string} dataDir
 * @returns {{ ok: true, state: WakeState } | { ok: false, reason: 'wake-state-unreadable' | 'wake-state-corrupt' }}
 */
export function readWakeState(dataDir) {
  let text;
  try {
    text = fs.readFileSync(wakeStatePath(dataDir), 'utf8');
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code === 'ENOENT') {
      return { ok: true, state: emptyWakeState() };
    }
    return { ok: false, reason: 'wake-state-unreadable' };
  }
  let raw;
  try {
    raw = JSON.parse(text);
  } catch {
    return { ok: false, reason: 'wake-state-corrupt' };
  }
  const state = validateWakeState(raw);
  if (state === null) return { ok: false, reason: 'wake-state-corrupt' };
  return { ok: true, state };
}

/**
 * Atomically persist the wake state: write a temp file in the same directory,
 * fsync it, then rename it over the target. Throws on failure.
 *
 * @param {string} dataDir
 * @param {WakeState} state
 */
export function writeWakeState(dataDir, state) {
  const dir = path.join(dataDir, WAKE_STATE_DIR);
  const file = path.join(dir, WAKE_STATE_FILE);
  const tmp = path.join(dir, `.${WAKE_STATE_FILE}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`);
  const text = `${JSON.stringify(state, null, 2)}\n`;
  fs.mkdirSync(dir, { recursive: true });
  /** @type {number | null} */
  let fd = null;
  try {
    fd = fs.openSync(tmp, 'w', 0o600);
    fs.writeFileSync(fd, text, 'utf8');
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;
    fs.renameSync(tmp, file);
  } catch (error) {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore cleanup failure
      }
    }
    try {
      fs.unlinkSync(tmp);
    } catch {
      // ignore cleanup failure
    }
    throw error;
  }
}

/**
 * @param {string} reason
 */
function reasonText(reason) {
  switch (reason) {
    case 'project-unavailable':
      return '项目数据目录不可用';
    case 'state-corrupt':
      return 'state.json 损坏或格式无效';
    case 'state-unreadable':
      return '无法读取 state.json';
    case 'instructions-unreadable':
      return '无法读取 instructions.jsonl';
    default:
      return '数据不可用';
  }
}

/**
 * Per-project polling monitor. It owns no timers until start() is called.
 */
export class WakeMonitor {
  /**
   * @param {object} options
   * @param {any} options.sessionController
   * @param {string} options.dataDir
   * @param {ProjectMapping[]} options.projects
   * @param {LogFunction} [options.log]
   * @param {() => number} [options.now]
   * @param {number} [options.intervalMs]
   * @param {boolean} [options.paused]
   */
  constructor({ sessionController, dataDir, projects, log = () => {}, now = () => Date.now(), intervalMs = POLL_INTERVAL_MS, paused = false }) {
    this.sessionController = sessionController;
    this.dataDir = dataDir;
    this.projects = projects;
    this.log = log;
    this.now = now;
    this.intervalMs = intervalMs;
    this.paused = paused === true;
    /** @type {Map<string, ProjectState>} */
    this.states = new Map();
    /** @type {Set<string>} */
    this.initialized = new Set();
    /** @type {Map<string, number>} */
    this.lastWarnAt = new Map();
    /** @type {ReturnType<typeof setInterval> | null} */
    this.timer = null;
    this.running = false;
    this.disposed = false;
  }

  start() {
    if (this.timer !== null || this.disposed || this.paused) return;
    if (this.projects.length === 0) return;
    this.timer = setInterval(() => {
      void this.tick();
    }, this.intervalMs);
    this.timer.unref?.();
    void this.tick();
  }

  stop() {
    if (this.disposed) return;
    this.disposed = true;
    if (this.timer !== null) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  async tick() {
    if (this.running || this.disposed || this.paused) return;
    this.running = true;
    try {
      for (const entry of this.projects) {
        if (this.disposed) break;
        await this.evaluate(entry);
      }
    } finally {
      this.running = false;
    }
  }

  /**
   * @param {string} project
   * @param {string | null} notice
   * @param {string} message
   */
  notice(project, notice, message) {
    const state = this.stateFor(project);
    if (state.lastNotice === notice) return;
    state.lastNotice = notice;
    this.log('warn', `${project}：${message}`);
  }

  /**
   * Rate-limited warning for conditions that can repeat on every poll.
   *
   * @param {string} key
   * @param {string} message
   */
  warnLimited(key, message) {
    const now = this.now();
    const last = this.lastWarnAt.get(key);
    if (last !== undefined && now - last < NOTICE_RATE_LIMIT_MS) return;
    this.lastWarnAt.set(key, now);
    this.log('warn', message);
  }

  /**
   * @param {string} project
   * @returns {ProjectState}
   */
  stateFor(project) {
    let state = this.states.get(project);
    if (!state) {
      state = {
        key: null,
        attempts: 0,
        firstAttemptAt: null,
        lastAttemptAt: null,
        lastNotice: null,
      };
      this.states.set(project, state);
    }
    return state;
  }

  /**
   * @param {ProjectMapping} entry
   * @returns {Promise<'none' | 'unavailable' | 'paused' | 'control' | 'backlog' | 'budget' | 'cooldown' | 'retry-wait' | 'limit' | 'waiting' | 'injected' | 'hint' | 'failed' | 'write-failed' | 'disposed'>}
   */
  async evaluate(entry) {
    const { project, sessionId } = entry;
    if (this.disposed) return 'disposed';
    if (this.paused) return 'paused';
    const now = this.now();
    const state = this.stateFor(project);

    const loaded = readWakeState(this.dataDir);
    if (!loaded.ok) {
      this.warnLimited(
        'wake-state',
        `唤醒状态文件 ${wakeStatePath(this.dataDir)} 不可用（${loaded.reason === 'wake-state-corrupt' ? '损坏或格式无效' : '无法读取'}），已暂停全部自动唤醒且不覆盖该文件。`,
      );
      return 'unavailable';
    }
    const wakeState = loaded.state;
    /** @type {WakeProjectState} */
    const ps = wakeState.projects[project] ?? { control: null, backlog: null, wakes: [] };

    /**
     * Persist the current project entry. Removes the entry when it is empty.
     * @returns {boolean}
     */
    const saveProjectState = () => {
      if (ps.control === null && ps.backlog === null && ps.wakes.length === 0) {
        delete wakeState.projects[project];
      } else {
        wakeState.projects[project] = ps;
      }
      try {
        writeWakeState(this.dataDir, wakeState);
        return true;
      } catch {
        this.warnLimited(`write:${project}`, `写入唤醒状态文件失败，暂不唤醒项目 ${project}。`);
        return false;
      }
    };

    const scan = scanProject(this.dataDir, project, now);
    if (!scan.ok) {
      this.notice(project, `data:${scan.reason}`, `${reasonText(scan.reason)}，跳过。`);
      return 'unavailable';
    }

    let dirty = false;

    // --- control suppression -------------------------------------------------
    if (scan.claimedControls.length > 0) {
      let newest = scan.claimedControls[0];
      for (const item of scan.claimedControls) {
        if (item.line > newest.line) newest = item;
      }
      if (ps.control === null || newest.line > ps.control.line) {
        ps.control = { id: newest.id, type: newest.type, line: newest.line };
        dirty = true;
      }
    }
    if (ps.control !== null) {
      const found = scan.controlFirstLineById.get(ps.control.id);
      if (found === undefined) {
        this.warnLimited(`control-missing:${project}`, `项目 ${project} 的控制抑制指令在当前指令日志中已找不到，保守保留抑制。`);
      } else if (found !== ps.control.line) {
        ps.control = { ...ps.control, line: found };
        dirty = true;
      }
    }
    if (ps.control !== null && scan.items.some((item) => item.type === 'instruction' && item.line > ps.control.line)) {
      ps.control = null;
      dirty = true;
      this.log('info', `项目 ${project}：检测到新的正常指令，已解除控制抑制。`);
    }

    // --- startup backlog ------------------------------------------------------
    const unclaimedIds = scan.unclaimedNormalIds;
    const firstEvaluation = !this.initialized.has(project);
    if (firstEvaluation) {
      if (ps.backlog === null && unclaimedIds.length > 0) {
        ps.backlog = { ids: [...unclaimedIds].sort(), hinted: false };
        dirty = true;
      }
    }
    if (ps.backlog !== null) {
      const remaining = ps.backlog.ids.filter((id) => unclaimedIds.includes(id));
      if (remaining.length === 0) {
        ps.backlog = null;
        dirty = true;
      }
    }

    if (dirty && !saveProjectState()) return 'write-failed';
    // Only a persisted (or unchanged) first evaluation counts as initialized;
    // a failed write must not lose the startup-backlog decision.
    if (firstEvaluation) this.initialized.add(project);

    // --- control gate ---------------------------------------------------------
    if (ps.control !== null) {
      this.notice(project, `control:${ps.control.id}`, `控制指令 ${ps.control.type} 之后尚未出现新的正常指令，暂停唤醒。`);
      return 'control';
    }

    // --- backlog gate ---------------------------------------------------------
    /** @type {'wake' | 'hint'} */
    let mode = 'wake';
    let hintCount = 0;
    let batchKey;
    if (ps.backlog !== null) {
      hintCount = ps.backlog.ids.filter((id) => unclaimedIds.includes(id)).length;
      if (ps.backlog.hinted) {
        this.notice(project, 'backlog:hinted', '启动积压尚未清空，已提示过会话，不再唤醒。');
        return 'backlog';
      }
      mode = 'hint';
      batchKey = `backlog:${JSON.stringify(ps.backlog.ids)}`;
    } else {
      if (unclaimedIds.length === 0) {
        state.key = null;
        state.attempts = 0;
        state.firstAttemptAt = null;
        state.lastAttemptAt = null;
        state.lastNotice = null;
        return 'none';
      }
      batchKey = JSON.stringify(unclaimedIds);
    }

    if (state.key !== batchKey) {
      state.key = batchKey;
      state.attempts = 0;
      state.firstAttemptAt = null;
      state.lastAttemptAt = null;
      state.lastNotice = null;
    }

    // --- window budget --------------------------------------------------------
    const cutoff = now - WAKE_WINDOW_MS;
    const pruned = ps.wakes.filter((timestamp) => timestamp > cutoff);
    if (pruned.length !== ps.wakes.length) {
      ps.wakes = pruned;
      if (!saveProjectState()) return 'write-failed';
    }
    if (ps.wakes.length >= MAX_WAKES_PER_WINDOW) {
      this.notice(project, 'budget', `10 分钟内唤醒尝试已达 ${MAX_WAKES_PER_WINDOW} 次，跳过本次。`);
      return 'budget';
    }

    // --- same-batch limits ----------------------------------------------------
    if (state.attempts >= MAX_WAKE_ATTEMPTS) {
      this.notice(project, 'limit', `同一批未领取指令已尝试唤醒 ${state.attempts} 次，不再重试。`);
      return 'limit';
    }
    if (state.lastAttemptAt !== null && now - state.lastAttemptAt < COOL_DOWN_MS) {
      return 'cooldown';
    }
    if (state.attempts > 0 && state.firstAttemptAt !== null && now - state.firstAttemptAt < RETRY_DELAY_MS) {
      return 'retry-wait';
    }

    // Reserve one attempt: persist the window timestamp before any steer, then
    // update the in-memory batch counters.
    const reserveAttempt = () => {
      const previous = ps.wakes;
      ps.wakes = [...previous, now];
      if (!saveProjectState()) {
        ps.wakes = previous;
        return false;
      }
      state.attempts += 1;
      if (state.firstAttemptAt === null) state.firstAttemptAt = now;
      state.lastAttemptAt = now;
      return true;
    };

    const attemptText = mode === 'hint' ? '启动积压提示' : '唤醒';

    let resolved;
    try {
      resolved = await this.sessionController.resolveAgent(sessionId);
    } catch {
      if (!reserveAttempt()) return 'write-failed';
      this.notice(project, `failed:${state.attempts}`, `会话状态恢复失败（第 ${state.attempts} 次尝试），不作额外重试。`);
      return 'failed';
    }

    if (!resolved || !resolved.agent || resolved.error) {
      if (!reserveAttempt()) return 'write-failed';
      this.notice(project, `failed:${state.attempts}`, `映射的会话不存在或不可用（第 ${state.attempts} 次尝试），不新建会话。`);
      return 'failed';
    }

    const agent = resolved.agent;
    let status;
    try {
      status = agent.status;
    } catch {
      this.notice(project, 'status-unreadable', '无法读取会话状态，跳过，不计次数。');
      return 'waiting';
    }
    if (status !== 'idle') {
      this.notice(project, `busy:${String(status)}`, `会话当前为 ${String(status)}，跳过本次，不计次数。`);
      return 'waiting';
    }

    if (!reserveAttempt()) return 'write-failed';
    const message = mode === 'hint' ? buildBacklogHintMessage(project, hintCount) : buildWakeMessage(project);
    try {
      const accepted = agent.steer(message);
      if (accepted && typeof accepted.then === 'function') {
        await accepted;
      }
      if (accepted === false) {
        this.notice(project, `failed:${state.attempts}`, `第 ${state.attempts} 次${attemptText}未被会话接受。`);
        return 'failed';
      }
      if (mode === 'hint' && ps.backlog !== null) {
        ps.backlog = { ids: ps.backlog.ids, hinted: true };
        if (!saveProjectState()) return 'failed';
      }
      state.lastNotice = null;
      this.log('info', mode === 'hint'
        ? `${project}：已向空闲会话提交启动积压提示。`
        : `${project}：已向空闲会话提交第 ${state.attempts} 次唤醒。`);
      return mode === 'hint' ? 'hint' : 'injected';
    } catch {
      this.notice(project, `failed:${state.attempts}`, `第 ${state.attempts} 次${attemptText}提交时出错。`);
      return 'failed';
    }
  }
}

/**
 * Cordis entry point.
 *
 * @param {any} ctx
 * @param {any} config
 */
export function apply(ctx, config) {
  const log = createLogger(ctx);
  /** @type {WakeMonitor | null} */
  let monitor = null;
  /** @type {{ active: boolean, paused: boolean, dataDir: string, projects: ProjectMapping[] } | null} */
  let lastValid = null;
  let monitorEffectInstalled = false;
  /** @type {boolean | null} */
  let wasPaused = null;

  const stopMonitor = () => {
    if (monitor !== null) {
      monitor.stop();
      monitor = null;
    }
  };

  const applyConfig = () => {
    const validation = validateConfig(readLiveConfig(config));
    if (!validation.ok) {
      if (lastValid !== null) {
        log('warn', `${validation.error}保留上一份有效配置，继续使用上次有效设置。`);
      } else {
        log('warn', `${validation.error}插件不激活。`);
      }
      return;
    }

    lastValid = validation;
    stopMonitor();
    const paused = validation.paused === true;
    if (!validation.active) {
      wasPaused = paused;
      return;
    }
    if (paused) {
      if (wasPaused !== true) {
        log('info', '已暂停自动唤醒：不轮询、不唤醒、不计次、不写状态文件。');
      }
      wasPaused = true;
      return;
    }
    const resumed = wasPaused === true;
    wasPaused = false;
    if (!validation.dataDir) return;
    if (resumed) {
      try {
        writeWakeState(validation.dataDir, emptyWakeState());
      } catch {
        log('warn', '恢复自动唤醒时清除唤醒状态失败，暂不启动监控。');
        return;
      }
      log('info', '已恢复自动唤醒：已清除控制抑制、启动积压与窗口预算。');
    }

    const projects = validation.projects ?? [];
    monitor = new WakeMonitor({
      sessionController: ctx.sessionController,
      dataDir: validation.dataDir,
      projects,
      log,
    });
    if (!monitorEffectInstalled) {
      monitorEffectInstalled = true;
      ctx.effect(() => () => stopMonitor());
    }
    if (projects.length === 0) {
      log('warn', '已启用，但没有可用的项目与会话映射；不执行唤醒。');
      return;
    }
    monitor.start();
    log('info', `已启用，监控 ${projects.length} 个项目映射。`);
  };

  applyConfig();

  if (typeof ctx.on === 'function') {
    ctx.on('loader/volatile-update', () => {
      applyConfig();
    });
  }

  if (typeof ctx.inject === 'function') {
    ctx.inject(['webServer'], (webCtx) => {
      if (!webCtx || typeof webCtx.effect !== 'function') return;
      webCtx.effect(() => {
        if (!webCtx.webServer || typeof webCtx.webServer.register !== 'function') return undefined;
        return webCtx.webServer.register({
          kind: 'exact',
          path: '/agent-notify/projects',
          resource: createProjectsResource(config),
        });
      }, 'dsh-agent-notify: registered projects route');
    });
  }
}
