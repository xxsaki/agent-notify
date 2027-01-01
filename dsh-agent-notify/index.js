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

export const name = 'dsh-agent-notify';
export const inject = ['sessionController'];

export const POLL_INTERVAL_MS = 5_000;
export const COOL_DOWN_MS = 30_000;
export const RETRY_DELAY_MS = 120_000;
export const MAX_WAKE_ATTEMPTS = 2;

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
 * @returns {{ id: string, expiresAt: number } | null}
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
  return { id, expiresAt };
}

/**
 * Return IDs of unexpired instructions that wait_instruction has not yet
 * delivered. An instruction in seen_ids, consumed_ids, or pending has already
 * been claimed and must not trigger another wake.
 *
 * @param {string} dataDir
 * @param {string} project
 * @param {number} nowMs
 * @returns {{ ok: true, ids: string[] } | { ok: false, reason: string }}
 */
export function collectUnclaimed(dataDir, project, nowMs) {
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
      return { ok: true, ids: [] };
    }
    return { ok: false, reason: 'instructions-unreadable' };
  }

  // Only complete lines are considered. The final unterminated line may be in
  // the middle of a concurrent append and will be read on the next pass.
  const lastNewline = content.lastIndexOf('\n');
  if (lastNewline < 0) {
    return { ok: true, ids: [] };
  }

  const ids = new Set();
  for (const rawLine of content.slice(0, lastNewline).split('\n')) {
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (!line.trim()) continue;
    let parsed;
    try {
      parsed = parseInstruction(JSON.parse(line));
    } catch {
      continue;
    }
    if (parsed === null) continue;
    if (claimState.seen.has(parsed.id)) continue;
    if (claimState.consumed.has(parsed.id)) continue;
    if (claimState.pending.has(parsed.id)) continue;
    if (nowMs >= parsed.expiresAt) continue;
    ids.add(parsed.id);
  }

  return { ok: true, ids: [...ids].sort() };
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
    text: `[Agent Notify] 项目 ${project} 有未领取的指令。请调用 wait_instruction 工具，参数 project 为 "${project}"、timeout_seconds 为 0，领取并执行指令；需要确认的指令完成后用返回的 ack_id 确认。`,
  })]);
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content,
    source: Object.freeze({ kind: 'user' }),
  });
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
   */
  constructor({ sessionController, dataDir, projects, log = () => {}, now = () => Date.now(), intervalMs = POLL_INTERVAL_MS }) {
    this.sessionController = sessionController;
    this.dataDir = dataDir;
    this.projects = projects;
    this.log = log;
    this.now = now;
    this.intervalMs = intervalMs;
    /** @type {Map<string, ProjectState>} */
    this.states = new Map();
    /** @type {ReturnType<typeof setInterval> | null} */
    this.timer = null;
    this.running = false;
    this.disposed = false;
  }

  start() {
    if (this.timer !== null || this.disposed) return;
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
    if (this.running || this.disposed) return;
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
   * @returns {Promise<'none' | 'unavailable' | 'cooldown' | 'retry-wait' | 'limit' | 'waiting' | 'injected' | 'failed' | 'disposed'>}
   */
  async evaluate(entry) {
    const { project, sessionId } = entry;
    if (this.disposed) return 'disposed';
    const now = this.now();
    const result = collectUnclaimed(this.dataDir, project, now);
    const state = this.stateFor(project);
    if (!result.ok) {
      this.notice(project, `data:${result.reason}`, `${reasonText(result.reason)}，跳过。`);
      return 'unavailable';
    }

    if (result.ids.length === 0) {
      state.key = null;
      state.attempts = 0;
      state.firstAttemptAt = null;
      state.lastNotice = null;
      return 'none';
    }

    const key = JSON.stringify(result.ids);
    if (state.key !== key) {
      state.key = key;
      state.attempts = 0;
      state.firstAttemptAt = null;
      state.lastAttemptAt = null;
      state.lastNotice = null;
    }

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

    let resolved;
    try {
      resolved = await this.sessionController.resolveAgent(sessionId);
    } catch {
      this.countAttempt(state, now);
      this.notice(project, `failed:${state.attempts}`, `会话状态恢复失败（第 ${state.attempts} 次尝试），不作额外重试。`);
      return 'failed';
    }

    if (!resolved || !resolved.agent || resolved.error) {
      this.countAttempt(state, now);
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

    this.countAttempt(state, now);
    const message = buildWakeMessage(project);
    try {
      const accepted = agent.steer(message);
      if (accepted && typeof accepted.then === 'function') {
        await accepted;
      }
      if (accepted === false) {
        this.notice(project, `failed:${state.attempts}`, `第 ${state.attempts} 次唤醒未被会话接受。`);
        return 'failed';
      }
      state.lastNotice = null;
      this.log('info', `${project}：已向空闲会话提交第 ${state.attempts} 次唤醒。`);
      return 'injected';
    } catch {
      this.notice(project, `failed:${state.attempts}`, `第 ${state.attempts} 次唤醒提交时出错。`);
      return 'failed';
    }
  }

  /**
   * @param {ProjectState} state
   * @param {number} now
   */
  countAttempt(state, now) {
    state.attempts += 1;
    if (state.firstAttemptAt === null) state.firstAttemptAt = now;
    state.lastAttemptAt = now;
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
  const normalized = normalizeConfig(config, log);
  if (!normalized.active || !normalized.dataDir || !normalized.projects) return;

  const monitor = new WakeMonitor({
    sessionController: ctx.sessionController,
    dataDir: normalized.dataDir,
    projects: normalized.projects,
    log,
  });

  ctx.effect(() => {
    monitor.start();
    return () => monitor.stop();
  });
  log('info', `已启用，监控 ${normalized.projects.length} 个项目映射。`);
}
