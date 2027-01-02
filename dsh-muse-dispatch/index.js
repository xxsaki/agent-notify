// @ts-check

/**
 * Optional DeepSeek Harness companion for Agent Notify.
 *
 * The plugin watches Agent Notify's local project files. When a mapped
 * session is idle and the project has unclaimed, unexpired instructions, it
 * wakes that session, which claims the instruction text with the existing
 * wait_instruction MCP tool in non-blocking mode (timeout_seconds=0). The
 * settings page also edits the core's mail settings (config.json) and can ask
 * the core to send a test mail; the SMTP password is write-only and never
 * returned to the page or logged. It never writes session/instruction data.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn as spawnChild } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import z from '@deepseek-ai/schemastery';

export const name = 'dsh-muse-dispatch';
export const inject = ['sessionController'];

/**
 * Settings schema rendered by DSH's plugin settings page. Every field is
 * volatile so a save is applied to the running plugin without restarting the
 * whole row; `apply` re-reads the live values via the field proxies.
 */
export const Config = z.object({
  enabled: z.boolean().default(false).volatile(),
  paused: z.boolean().default(false).volatile(),
  nativeTools: z.boolean().default(false).volatile(),
  dataDir: z.string().default('').volatile(),
  projects: z.dict(z.object({ sessionId: z.string().required() })).default({}).volatile(),
  coreConfigPath: z.string().default('').volatile(),
  pythonPath: z.string().default('').volatile(),
});

export const POLL_INTERVAL_MS = 5_000;
export const COOL_DOWN_MS = 30_000;
export const RETRY_DELAY_MS = 120_000;
export const MAX_WAKE_ATTEMPTS = 2;
export const WAKE_WINDOW_MS = 10 * 60 * 1000;
export const MAX_WAKES_PER_WINDOW = 3;
export const WAKE_STATE_DIR = '.dsh-muse-dispatch';
export const WAKE_STATE_FILE = 'wake-state.json';
export const NATIVE_TOOL_NAMES = Object.freeze(['notify', 'wait_instruction']);
export const NATIVE_NOTIFY_TIMEOUT_MS = 120_000;
export const NATIVE_WAIT_MAX_TIMEOUT_MS = 610_000;
export const NATIVE_WAIT_MARGIN_MS = 10_000;
export const NATIVE_WAIT_DEFAULT_SECONDS = 20;
export const NATIVE_WAIT_MAX_SECONDS = 600;
const MAX_COMMAND_LINE_CHARS = 30_000;
const MAX_ERROR_TAIL_CHARS = 2000;
const NATIVE_TOOLS_SPEC = JSON.parse(
  fs.readFileSync(new URL('./native-tools.json', import.meta.url), 'utf8'),
);

const NOTICE_RATE_LIMIT_MS = 60_000;

const PROJECT_PATTERN = /^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$/;
const INSTRUCTION_TYPES = new Set(['instruction', 'wait_user', 'stop']);
const MAX_INSTRUCTION_CHARS = 4000;
const ISO_WITH_ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

export const EMAIL_ROUTE = '/muse-dispatch/email';
export const EMAIL_TEST_ROUTE = '/muse-dispatch/email/test';
export const EMAIL_BODY_LIMIT = 16 * 1024;
export const EMAIL_TEST_TIMEOUT_MS = 30_000;
const EMAIL_OUTPUT_LIMIT = 8 * 1024;
const EMAIL_RESULT_LIMIT = 2000;
const SMTP_DEFAULTS = Object.freeze({ host: 'smtp.gmail.com', port: 465, security: 'ssl' });
const EMAIL_SECURITY_VALUES = new Set(['ssl', 'starttls', 'none']);
const BASIC_EMAIL_RE = /^[^@\s]+@[^@\s]+$/;
const EMAIL_JSON_HEADERS = {
  'content-type': 'application/json; charset=utf-8',
  'cache-control': 'no-store',
};

/**
 * @typedef {object} ProjectMapping
 * @property {string} project
 * @property {string} sessionId
 */

/**
 * @typedef {object} NormalizedConfig
 * @property {boolean} active
 * @property {boolean} [paused]
 * @property {boolean} [nativeTools]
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
    const text = `[dsh-muse-dispatch] ${message}`;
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
  const nativeTools = raw.nativeTools ?? false;
  if (typeof nativeTools !== 'boolean') {
    log('warn', '配置无效：nativeTools 必须是布尔值；插件不激活。');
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
    nativeTools,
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
 * @returns {{ ok: true, active: boolean, paused: boolean, nativeTools: boolean, dataDir: string, projects: ProjectMapping[] } | { ok: false, error: string }}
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
  const nativeTools = raw.nativeTools ?? false;
  if (typeof nativeTools !== 'boolean') {
    return { ok: false, error: '配置无效：nativeTools 必须是布尔值。' };
  }
  if (!enabled) {
    return { ok: true, active: false, paused, nativeTools, dataDir: '', projects: [] };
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

  return { ok: true, active: true, paused, nativeTools, dataDir: path.resolve(dataDir), projects };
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
    nativeTools: configField(config, 'nativeTools'),
    dataDir: configField(config, 'dataDir'),
    projects: configField(config, 'projects'),
    coreConfigPath: configField(config, 'coreConfigPath'),
    pythonPath: configField(config, 'pythonPath'),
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

const EMAIL_ADDRESS_SEPARATORS = /[,，;\n]/;

function hasControlChars(value) {
  return /[\0-\x1f\x7f]/.test(value);
}

/**
 * Resolve the core Agent Notify config/script paths. The plugin directory is
 * `<core>/dsh-muse-dispatch/`, so by default the core config lives next to the
 * core script (`<core>/config.json`). `coreConfigPath` overrides the config
 * file; the script is looked for next to the plugin's parent directory first,
 * then next to the config file. A relative `AGENT_NOTIFY_CONFIG` is resolved
 * against the core directory, matching the core's own CLI behavior.
 *
 * @param {any} config
 * @param {Record<string, string | undefined>} [env]
 * @returns {{ ok: true, configPath: string, scriptPath: string } | { ok: false, error: string }}
 */
export function resolveCorePaths(config, env = process.env) {
  const pluginDir = path.dirname(fileURLToPath(import.meta.url));
  const defaultCoreDir = path.dirname(pluginDir);
  const overrideRaw = configField(config, 'coreConfigPath');
  const override = typeof overrideRaw === 'string' ? overrideRaw.trim() : '';
  const envRaw = env && typeof env.AGENT_NOTIFY_CONFIG === 'string' ? env.AGENT_NOTIFY_CONFIG.trim() : '';

  let configPath;
  let scriptPath = path.join(defaultCoreDir, 'agent_notify.py');
  if (override) {
    if (override.includes('\0')) {
      return { ok: false, error: '核心配置文件路径不合法。' };
    }
    configPath = path.resolve(override);
    if (!fs.existsSync(scriptPath)) {
      const candidate = path.join(path.dirname(configPath), 'agent_notify.py');
      if (fs.existsSync(candidate)) scriptPath = candidate;
    }
  } else if (envRaw) {
    if (envRaw.includes('\0')) {
      return { ok: false, error: '核心配置文件路径不合法。' };
    }
    configPath = path.resolve(defaultCoreDir, envRaw);
  } else {
    configPath = path.join(defaultCoreDir, 'config.json');
  }
  return { ok: true, configPath, scriptPath };
}

/**
 * Read the mail settings that are safe to show in the settings page. The
 * password is never returned: only whether a password is already stored.
 * Unknown keys in config.json are ignored here and preserved on save.
 *
 * @param {any} config
 * @param {Record<string, string | undefined>} [env]
 */
export function readEmailSettings(config, env = process.env) {
  const paths = resolveCorePaths(config, env);
  if (!paths.ok) return { ok: false, error: paths.error };
  const base = {
    ok: true,
    path: paths.configPath,
    exists: false,
    configured: false,
    from: '',
    to: [],
    smtpHost: SMTP_DEFAULTS.host,
    smtpPort: SMTP_DEFAULTS.port,
    smtpSecurity: SMTP_DEFAULTS.security,
    passwordSet: false,
    dataDir: '',
    dataDirMatchesPlugin: true,
    usernameMatchesFrom: true,
    warning: null,
    error: null,
  };
  let text;
  try {
    text = fs.readFileSync(paths.configPath, 'utf8');
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code === 'ENOENT') return base;
    return { ok: false, path: paths.configPath, error: '无法读取核心配置文件 config.json。' };
  }
  let raw;
  try {
    raw = JSON.parse(text);
  } catch {
    return { ok: false, path: paths.configPath, error: '核心配置文件 config.json 不是合法 JSON。' };
  }
  if (!isRecord(raw)) {
    return { ok: false, path: paths.configPath, error: '核心配置文件 config.json 顶层必须是对象。' };
  }
  const channel = typeof raw.channel === 'string' ? raw.channel : 'email';
  if (channel !== 'email') {
    return { ok: false, path: paths.configPath, error: '核心配置的 channel 不是 email，本页只支持 email 通道。' };
  }
  const from = typeof raw.from === 'string' ? raw.from : '';
  const username = typeof raw.username === 'string' ? raw.username : '';
  const to = Array.isArray(raw.to) ? raw.to.filter((item) => typeof item === 'string') : [];
  const passwordSet = typeof raw.password === 'string' && raw.password.length > 0;

  const pluginDataDirRaw = configField(config, 'dataDir');
  const pluginDataDir =
    typeof pluginDataDirRaw === 'string' && pluginDataDirRaw.trim() && path.isAbsolute(pluginDataDirRaw.trim())
      ? path.resolve(pluginDataDirRaw.trim())
      : '';
  const dataDirRaw = typeof raw.data_dir === 'string' ? raw.data_dir.trim() : '';
  const envDataDir =
    env && typeof env.AGENT_NOTIFY_DATA_DIR === 'string' ? env.AGENT_NOTIFY_DATA_DIR.trim() : '';
  let coreDataDir;
  if (envDataDir) coreDataDir = path.resolve(envDataDir);
  else if (dataDirRaw) coreDataDir = path.resolve(path.dirname(paths.configPath), dataDirRaw);
  else coreDataDir = path.join(os.homedir(), 'agent-notify-data');
  const normalize = (value) => (process.platform === 'win32' ? value.toLowerCase() : value);

  return {
    ok: true,
    path: paths.configPath,
    exists: true,
    configured: Boolean(from && username && passwordSet && to.length > 0),
    from: from || username,
    to,
    smtpHost: typeof raw.smtp_host === 'string' && raw.smtp_host.trim() ? raw.smtp_host : SMTP_DEFAULTS.host,
    smtpPort: Number.isInteger(raw.smtp_port) ? raw.smtp_port : SMTP_DEFAULTS.port,
    smtpSecurity: EMAIL_SECURITY_VALUES.has(raw.smtp_security) ? raw.smtp_security : SMTP_DEFAULTS.security,
    passwordSet,
    dataDir: dataDirRaw,
    dataDirMatchesPlugin: !pluginDataDir || normalize(path.resolve(coreDataDir)) === normalize(pluginDataDir),
    usernameMatchesFrom: !username || !from || username === from,
    warning: null,
    error: null,
  };
}

/**
 * Merge and save the mail settings into the core's config.json.
 *
 * - The password is write-only: an omitted/empty password keeps the stored one.
 * - Unknown keys from the existing file are preserved; a corrupt or non-email
 *   existing config is never overwritten.
 * - A new config gets `channel: 'email'`, the plugin's dataDir (when valid) and
 *   an empty `wake_command`; an existing data_dir is left untouched.
 * - The file is written atomically (temp file in the same directory + rename).
 *
 * @param {any} config
 * @param {any} input
 * @param {Record<string, string | undefined>} [env]
 */
export function saveEmailSettings(config, input, env = process.env) {
  const paths = resolveCorePaths(config, env);
  if (!paths.ok) return { ok: false, error: paths.error };
  if (!isRecord(input)) return { ok: false, error: '请求内容必须是对象。' };
  const errors = [];

  const from = typeof input.from === 'string' ? input.from.trim() : '';
  if (!from) errors.push('请填写发信邮箱');
  else if (hasControlChars(from) || !BASIC_EMAIL_RE.test(from)) errors.push('发信邮箱格式不正确');

  let toItems;
  if (Array.isArray(input.to)) toItems = input.to;
  else if (typeof input.to === 'string') toItems = input.to.split(EMAIL_ADDRESS_SEPARATORS);
  else toItems = [];
  const to = [];
  const seenTo = new Set();
  let toInvalid = false;
  for (const item of toItems) {
    if (typeof item !== 'string') {
      toInvalid = true;
      continue;
    }
    const address = item.trim();
    if (!address) {
      if (Array.isArray(input.to)) toInvalid = true;
      continue;
    }
    if (hasControlChars(address) || !BASIC_EMAIL_RE.test(address)) {
      toInvalid = true;
      continue;
    }
    const key = address.toLowerCase();
    if (seenTo.has(key)) continue;
    seenTo.add(key);
    to.push(address);
  }
  if (toInvalid) errors.push('收件邮箱格式不正确');
  if (to.length === 0 && !toInvalid) errors.push('请至少填写一个收件邮箱');

  let smtpHost;
  if (input.smtpHost !== undefined) {
    const host = typeof input.smtpHost === 'string' ? input.smtpHost.trim() : '';
    if (!host || /[\s\0-\x1f\x7f]/.test(host)) errors.push('SMTP 服务器不能为空且不能包含空白或控制字符');
    else smtpHost = host;
  }
  let smtpPort;
  if (input.smtpPort !== undefined) {
    const rawPort =
      typeof input.smtpPort === 'string' && /^\d+$/.test(input.smtpPort.trim())
        ? Number(input.smtpPort.trim())
        : input.smtpPort;
    if (!Number.isInteger(rawPort) || rawPort < 1 || rawPort > 65535) errors.push('SMTP 端口必须是 1–65535 的整数');
    else smtpPort = rawPort;
  }
  let smtpSecurity;
  if (input.smtpSecurity !== undefined) {
    if (!EMAIL_SECURITY_VALUES.has(input.smtpSecurity)) errors.push('SMTP 加密方式只能是 ssl、starttls 或 none');
    else smtpSecurity = input.smtpSecurity;
  }
  let password;
  if (input.password !== undefined && input.password !== null) {
    if (typeof input.password !== 'string') {
      errors.push('SMTP 授权码格式不正确');
    } else if (input.password.length > 0) {
      if (input.password.length > 4096 || hasControlChars(input.password)) errors.push('SMTP 授权码不能包含控制字符');
      else password = input.password;
    }
  }

  let existed = false;
  let existing = null;
  let text;
  try {
    text = fs.readFileSync(paths.configPath, 'utf8');
    existed = true;
  } catch (error) {
    if (/** @type {NodeJS.ErrnoException} */ (error).code !== 'ENOENT') {
      return { ok: false, error: '无法读取现有核心配置文件，未做任何修改。' };
    }
  }
  if (existed) {
    try {
      existing = JSON.parse(text);
    } catch {
      return { ok: false, error: '现有核心配置文件 config.json 不是合法 JSON，未做任何修改。' };
    }
    if (!isRecord(existing)) {
      return { ok: false, error: '现有核心配置文件 config.json 顶层必须是对象，未做任何修改。' };
    }
    if (existing.channel !== undefined && existing.channel !== 'email') {
      return { ok: false, error: '现有核心配置的 channel 不是 email，未做任何修改。' };
    }
  }
  const existingPassword = existing && typeof existing.password === 'string' ? existing.password : '';
  if (!password && !existingPassword) errors.push('请填写 SMTP 授权码（应用专用密码）');
  if (errors.length > 0) return { ok: false, error: `${errors.join('；')}。` };

  const next = existing ? { ...existing } : {};
  if (next.channel === undefined) next.channel = 'email';
  if (smtpHost !== undefined) next.smtp_host = smtpHost;
  else if (typeof next.smtp_host !== 'string' || !next.smtp_host.trim()) next.smtp_host = SMTP_DEFAULTS.host;
  if (smtpPort !== undefined) next.smtp_port = smtpPort;
  else if (!Number.isInteger(next.smtp_port) || next.smtp_port < 1 || next.smtp_port > 65535) {
    next.smtp_port = SMTP_DEFAULTS.port;
  }
  if (smtpSecurity !== undefined) next.smtp_security = smtpSecurity;
  else if (!EMAIL_SECURITY_VALUES.has(next.smtp_security)) next.smtp_security = SMTP_DEFAULTS.security;
  next.username = from;
  next.from = from;
  next.to = to;
  if (password !== undefined) next.password = password;
  if (!existed) {
    const pluginDataDirRaw = configField(config, 'dataDir');
    if (
      typeof pluginDataDirRaw === 'string' &&
      pluginDataDirRaw.trim() &&
      path.isAbsolute(pluginDataDirRaw.trim())
    ) {
      next.data_dir = path.resolve(pluginDataDirRaw.trim());
    }
    if (next.wake_command === undefined) next.wake_command = [];
  }

  const dir = path.dirname(paths.configPath);
  if (!fs.existsSync(dir)) {
    return { ok: false, error: '核心配置文件所在目录不存在，未做任何修改。' };
  }
  const tmp = path.join(dir, `.${path.basename(paths.configPath)}.${process.pid}.${randomUUID()}.tmp`);
  let fd;
  try {
    fd = fs.openSync(tmp, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(next, null, 2)}\n`, 'utf8');
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    try {
      fs.chmodSync(tmp, 0o600);
    } catch {
      // Best effort: chmod is not meaningful on every platform.
    }
    fs.renameSync(tmp, paths.configPath);
  } catch {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // Ignore close failures while reporting the write failure.
      }
    }
    try {
      fs.unlinkSync(tmp);
    } catch {
      // Ignore cleanup failures.
    }
    return { ok: false, error: '保存邮件设置失败，未改动现有配置。' };
  }
  return { ok: true, path: paths.configPath, passwordSet: Boolean(next.password) };
}

/**
 * Ask the core to send a real test mail (`agent_notify.py test-mail`). The
 * password stays in config.json: it is never put on the command line or in
 * the child environment. Output is redacted against the stored password as
 * defense in depth and truncated before being returned to the page.
 *
 * @param {any} config
 * @param {Record<string, string | undefined>} [env]
 * @param {{ spawnImpl?: Function, timeoutMs?: number }} [options]
 * @returns {Promise<{ ok: true, message: string } | { ok: false, error: string }>}
 */
export function runEmailTestSend(config, env = process.env, options = {}) {
  const paths = resolveCorePaths(config, env);
  if (!paths.ok) return Promise.resolve({ ok: false, error: paths.error });
  if (!fs.existsSync(paths.scriptPath)) {
    return Promise.resolve({ ok: false, error: '找不到核心脚本 agent_notify.py，请在高级设置填写核心配置文件路径。' });
  }
  if (!fs.existsSync(paths.configPath)) {
    return Promise.resolve({ ok: false, error: '尚未配置核心配置文件 config.json，请先保存邮件设置。' });
  }
  const pythonRaw = configField(config, 'pythonPath');
  const python = typeof pythonRaw === 'string' && pythonRaw.trim() ? pythonRaw.trim() : 'python';
  if (python.includes('\0')) return Promise.resolve({ ok: false, error: 'Python 路径不合法。' });

  let secret = '';
  try {
    const raw = JSON.parse(fs.readFileSync(paths.configPath, 'utf8'));
    if (isRecord(raw) && typeof raw.password === 'string') secret = raw.password;
  } catch {
    // The core reports config problems itself; no secret to redact.
  }
  const scrub = (value) => (secret ? value.split(secret).join('***') : value);

  const spawnImpl = typeof options.spawnImpl === 'function' ? options.spawnImpl : spawnChild;
  const timeoutMs =
    Number.isInteger(options.timeoutMs) && options.timeoutMs > 0 ? options.timeoutMs : EMAIL_TEST_TIMEOUT_MS;
  return new Promise((resolve) => {
    let settled = false;
    let stdout = '';
    let stderr = '';
    let timer = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve(value);
    };
    let child;
    try {
      child = spawnImpl(python, [paths.scriptPath, 'test-mail'], {
        env: { ...(env || {}), AGENT_NOTIFY_CONFIG: paths.configPath, PYTHONIOENCODING: 'utf-8' },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        shell: false,
      });
    } catch {
      finish({ ok: false, error: '无法启动测试发信进程，请检查 Python 路径与核心脚本。' });
      return;
    }
    const collect = (current, chunk) => {
      if (current.length >= EMAIL_OUTPUT_LIMIT) return current;
      const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
      return (current + text).slice(0, EMAIL_OUTPUT_LIMIT);
    };
    if (child.stdout && typeof child.stdout.on === 'function') {
      child.stdout.on('data', (chunk) => {
        stdout = collect(stdout, chunk);
      });
    }
    if (child.stderr && typeof child.stderr.on === 'function') {
      child.stderr.on('data', (chunk) => {
        stderr = collect(stderr, chunk);
      });
    }
    timer = setTimeout(() => {
      try {
        if (typeof child.kill === 'function') child.kill();
      } catch {
        // The process may have exited already.
      }
      finish({ ok: false, error: `测试发信超时（${Math.round(timeoutMs / 1000)} 秒），请检查 SMTP 服务器与网络。` });
    }, timeoutMs);
    if (typeof timer.unref === 'function') timer.unref();
    child.on('error', () =>
      finish({ ok: false, error: '找不到 Python 解释器，请检查 PATH 或在高级设置填写 Python 路径。' }),
    );
    child.on('close', (code, signal) => {
      if (settled) return;
      const lines = `${stdout}`.trim().split(/\r?\n/).filter((line) => line.trim());
      const errorLines = `${stderr}`.trim().split(/\r?\n/).filter((line) => line.trim());
      const lastLine = (list) => (list.length > 0 ? scrub(list[list.length - 1].trim()).slice(0, EMAIL_RESULT_LIMIT) : '');
      if (code === 0) {
        finish({ ok: true, message: lastLine(lines) || '测试邮件已发送。' });
      } else if (signal) {
        finish({ ok: false, error: `测试发信被中断（${signal}）。` });
      } else {
        finish({ ok: false, error: lastLine(errorLines) || lastLine(lines) || `测试发信失败（退出码 ${code}）。` });
      }
    });
  });
}

function sameOrigin(req) {
  const origin = req && req.headers ? req.headers.origin : undefined;
  if (origin === undefined || origin === null || origin === '') return true;
  const host = req.headers.host;
  if (typeof origin !== 'string' || typeof host !== 'string') return false;
  try {
    return new URL(origin).host.toLowerCase() === host.toLowerCase();
  } catch {
    return false;
  }
}

function isJsonContentType(req) {
  const header = req && req.headers ? req.headers['content-type'] : undefined;
  return typeof header === 'string' && header.split(';')[0].trim().toLowerCase() === 'application/json';
}

function readJsonBody(req) {
  return new Promise((resolve) => {
    let settled = false;
    let size = 0;
    let tooLarge = false;
    const chunks = [];
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    req.on('data', (chunk) => {
      if (settled) return;
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk));
      size += buf.length;
      if (size > EMAIL_BODY_LIMIT) {
        tooLarge = true;
        chunks.length = 0;
        return;
      }
      if (!tooLarge) chunks.push(buf);
    });
    req.on('end', () => {
      if (settled) return;
      if (tooLarge) {
        finish({ ok: false, status: 413, error: '请求内容过大。' });
        return;
      }
      const text = Buffer.concat(chunks).toString('utf8');
      if (!text.trim()) {
        finish({ ok: false, status: 400, error: '请求内容不能为空。' });
        return;
      }
      try {
        finish({ ok: true, value: JSON.parse(text) });
      } catch {
        finish({ ok: false, status: 400, error: '请求内容不是合法 JSON。' });
      }
    });
    req.on('error', () => finish({ ok: false, status: 400, error: '读取请求内容失败。' }));
    req.on('aborted', () => finish({ ok: false, status: 400, error: '读取请求内容失败。' }));
  });
}

function sendJson(res, status, payload, extraHeaders) {
  try {
    const headers = { ...EMAIL_JSON_HEADERS, ...(extraHeaders || {}) };
    if (typeof res.writeHead === 'function') res.writeHead(status, headers);
    else if (typeof res.setHeader === 'function') {
      for (const [key, value] of Object.entries(headers)) res.setHeader(key, value);
      res.statusCode = status;
    }
    res.end(JSON.stringify(payload));
  } catch {
    // The response may already be closed.
  }
}

/**
 * HTTP handler for `/muse-dispatch/email`: GET returns the redacted mail
 * settings; POST validates and saves them into the core's config.json.
 * The webserver requires an authenticated Peer; POST additionally rejects
 * cross-origin requests and non-JSON bodies.
 *
 * @param {any} config
 * @param {{ env?: Record<string, string | undefined>, log?: Function }} [deps]
 */
export function createEmailHandler(config, deps = {}) {
  const env = deps.env || process.env;
  const log = typeof deps.log === 'function' ? deps.log : () => {};
  return async (req, res) => {
    try {
      const method = typeof req?.method === 'string' ? req.method.toUpperCase() : 'GET';
      if (method === 'GET' || method === 'HEAD') {
        const result = readEmailSettings(config, env);
        sendJson(res, result.ok ? 200 : 500, result);
        return;
      }
      if (method !== 'POST') {
        sendJson(res, 405, { ok: false, error: '不支持的请求方法。' }, { allow: 'GET, POST' });
        return;
      }
      if (!sameOrigin(req)) {
        sendJson(res, 403, { ok: false, error: '拒绝跨源请求。' });
        return;
      }
      if (!isJsonContentType(req)) {
        sendJson(res, 415, { ok: false, error: '请求必须是 application/json。' });
        return;
      }
      const body = await readJsonBody(req);
      if (!body.ok) {
        sendJson(res, body.status, { ok: false, error: body.error });
        return;
      }
      if (!isRecord(body.value)) {
        sendJson(res, 400, { ok: false, error: '请求内容必须是 JSON 对象。' });
        return;
      }
      const result = saveEmailSettings(config, body.value, env);
      if (result.ok) log('info', '邮件设置已保存到核心配置。');
      sendJson(res, result.ok ? 200 : 400, result);
    } catch {
      sendJson(res, 500, { ok: false, error: '处理邮件设置请求失败。' });
    }
  };
}

/**
 * HTTP handler for `/muse-dispatch/email/test`: POST asks the core to send a
 * real test mail. Same guards as the save route; no mail settings are accepted
 * from the request body.
 *
 * @param {any} config
 * @param {{ env?: Record<string, string | undefined>, log?: Function, spawnImpl?: Function }} [deps]
 */
export function createEmailTestHandler(config, deps = {}) {
  const env = deps.env || process.env;
  const log = typeof deps.log === 'function' ? deps.log : () => {};
  const spawnImpl = deps.spawnImpl;
  return async (req, res) => {
    try {
      const method = typeof req?.method === 'string' ? req.method.toUpperCase() : 'POST';
      if (method !== 'POST') {
        sendJson(res, 405, { ok: false, error: '仅支持 POST。' }, { allow: 'POST' });
        return;
      }
      if (!sameOrigin(req)) {
        sendJson(res, 403, { ok: false, error: '拒绝跨源请求。' });
        return;
      }
      if (!isJsonContentType(req)) {
        sendJson(res, 415, { ok: false, error: '请求必须是 application/json。' });
        return;
      }
      const body = await readJsonBody(req);
      if (!body.ok) {
        sendJson(res, body.status, { ok: false, error: body.error });
        return;
      }
      const result = await runEmailTestSend(config, env, { spawnImpl });
      if (result.ok) log('info', '测试邮件已发送。');
      else log('warn', '测试邮件发送失败。');
      sendJson(res, result.ok ? 200 : 502, result);
    } catch {
      sendJson(res, 500, { ok: false, error: '处理测试发信请求失败。' });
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
 * contains only the project name and a pointer to wait_instruction
 * (timeout_seconds=0); the instruction body never enters this plugin's
 * message or logs.
 *
 * @param {string} project
 */
export function buildWakeMessage(project) {
  const content = Object.freeze([Object.freeze({
    type: 'text',
    text: `[Agent Notify] ${project} 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。`,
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
    text: `[Agent Notify] ${project} 启动时检测到 ${n} 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。`,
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
 * Read `<dataDir>/.dsh-muse-dispatch/wake-state.json`. A missing file is an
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
 * Native tool descriptions and parameters are kept in native-tools.json so
 * that the plugin and the core share one list. The Python test suite compares
 * this list with the core's TOOL_DEFINITION / WAIT_TOOL_DEFINITION.
 *
 * @returns {{ version: number, tools: Array<{ name: string, description: string, inputSchema: any }> }}
 */
export function readNativeToolsSpec() {
  return NATIVE_TOOLS_SPEC;
}

/**
 * Convert the core's JSON Schema inputSchema into the parameter DSL accepted
 * by defineTool. defineTool supports type, description, default, enum and
 * required; constraints such as pattern/minimum/maximum are enforced by the
 * core CLI and are intentionally omitted here.
 *
 * @param {any} inputSchema
 */
export function nativeToolParameters(inputSchema) {
  /** @type {Record<string, any>} */
  const parameters = {};
  const required = new Set(Array.isArray(inputSchema?.required) ? inputSchema.required : []);
  const properties = isRecord(inputSchema?.properties) ? inputSchema.properties : {};
  for (const [key, spec] of Object.entries(properties)) {
    if (!isRecord(spec)) continue;
    /** @type {Record<string, any>} */
    const parameter = { type: spec.type };
    if (spec.description !== undefined) parameter.description = spec.description;
    if (spec.default !== undefined) parameter.default = spec.default;
    if (Array.isArray(spec.enum)) parameter.enum = [...spec.enum];
    if (required.has(key)) parameter.required = true;
    parameters[key] = parameter;
  }
  return parameters;
}

/**
 * @param {any} signal
 */
function createAbortError(signal) {
  const reason = signal?.reason;
  const error = new Error(typeof reason === 'string' ? reason : '操作已取消。');
  error.name = 'AbortError';
  if (reason !== undefined) error.cause = reason;
  return error;
}

/**
 * Spawn the core CLI and collect its stdout. Resolves with stdout text when
 * the core exits with code 0; rejects with an Error otherwise (missing Python,
 * non-zero exit with the stderr tail, timeout, or AbortError).
 *
 * @param {{
 *   config: any,
 *   args: string[],
 *   timeoutMs: number,
 *   signal?: AbortSignal,
 *   env?: Record<string, string | undefined>,
 *   spawnImpl?: Function,
 *   activeChildren?: Set<any>,
 * }} options
 * @returns {Promise<string>}
 */
export function runCoreCli(options) {
  const {
    config,
    args,
    timeoutMs,
    signal,
    env = process.env,
    spawnImpl = spawnChild,
    activeChildren,
  } = options;
  return new Promise((resolve, reject) => {
    if (signal && signal.aborted) {
      reject(createAbortError(signal));
      return;
    }
    const paths = resolveCorePaths(config, env);
    if (!paths.ok) {
      reject(new Error(paths.error));
      return;
    }
    if (!fs.existsSync(paths.scriptPath)) {
      reject(new Error('找不到核心脚本 agent_notify.py，请在高级设置填写核心配置文件路径。'));
      return;
    }
    const pythonRaw = configField(config, 'pythonPath');
    const python = typeof pythonRaw === 'string' && pythonRaw.trim() ? pythonRaw.trim() : 'python';
    if (python.includes('\0')) {
      reject(new Error('Python 路径不合法。'));
      return;
    }
    const argv = [paths.scriptPath, ...args.map((item) => String(item))];
    const commandLineLength = python.length + 1 + argv.reduce((total, item) => total + item.length + 3, 0);
    if (commandLineLength > MAX_COMMAND_LINE_CHARS) {
      reject(new Error(`命令参数过长（约 ${commandLineLength} 字符，超过 Windows 命令行上限）；请缩短 details 等字段后重试。`));
      return;
    }
    const childEnv = { ...(env || {}), AGENT_NOTIFY_CONFIG: paths.configPath, PYTHONIOENCODING: 'utf-8' };
    const dataDirRaw = configField(config, 'dataDir');
    const dataDir = typeof dataDirRaw === 'string' ? dataDirRaw.trim() : '';
    if (dataDir) childEnv.AGENT_NOTIFY_DATA_DIR = dataDir;

    let settled = false;
    let stdout = '';
    let stderr = '';
    let timer = null;
    /** @type {any} */
    let child = null;
    const onAbort = () => {
      try {
        if (child && typeof child.kill === 'function' && !child.killed) child.kill();
      } catch {
        // The process may have exited already.
      }
      settle(reject, createAbortError(signal));
    };
    const cleanup = () => {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (signal && typeof signal.removeEventListener === 'function') {
        signal.removeEventListener('abort', onAbort);
      }
      if (child && activeChildren && typeof activeChildren.delete === 'function') {
        activeChildren.delete(child);
      }
    };
    /**
     * @param {(value: any) => void} fn
     * @param {any} value
     */
    const settle = (fn, value) => {
      if (settled) return;
      settled = true;
      cleanup();
      fn(value);
    };

    try {
      child = spawnImpl(python, argv, {
        env: childEnv,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        shell: false,
      });
    } catch {
      settle(reject, new Error('无法启动核心进程，请检查 Python 路径与核心脚本。'));
      return;
    }
    if (activeChildren && typeof activeChildren.add === 'function') activeChildren.add(child);
    if (child.stdout && typeof child.stdout.on === 'function') {
      child.stdout.on('data', (chunk) => {
        stdout += Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
      });
    }
    if (child.stderr && typeof child.stderr.on === 'function') {
      child.stderr.on('data', (chunk) => {
        stderr += Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk);
        if (stderr.length > MAX_ERROR_TAIL_CHARS * 4) stderr = stderr.slice(-MAX_ERROR_TAIL_CHARS * 4);
      });
    }
    if (signal && typeof signal.addEventListener === 'function') {
      signal.addEventListener('abort', onAbort, { once: true });
    }
    timer = setTimeout(() => {
      try {
        if (child && typeof child.kill === 'function') child.kill();
      } catch {
        // The process may have exited already.
      }
      settle(reject, new Error(`核心命令执行超时（${Math.round(timeoutMs / 1000)} 秒），已终止。`));
    }, timeoutMs);
    if (typeof timer.unref === 'function') timer.unref();
    if (child && typeof child.on === 'function') {
      child.on('error', () => {
        settle(reject, new Error('找不到 Python 解释器，请检查 PATH 或在高级设置填写 Python 路径。'));
      });
      child.on('close', (code, closeSignal) => {
        if (settled) return;
        if (code === 0) {
          settle(resolve, stdout);
        } else if (closeSignal) {
          settle(reject, new Error(`核心命令被中断（${closeSignal}）。`));
        } else {
          const tail = `${stderr}`.trim().slice(-MAX_ERROR_TAIL_CHARS);
          const fallback = `${stdout}`.trim().slice(-MAX_ERROR_TAIL_CHARS);
          settle(reject, new Error(tail || fallback || `核心命令失败（退出码 ${code}）。`));
        }
      });
    }
  });
}

/**
 * Build the native notify / wait_instruction tools from native-tools.json.
 * Each tool spawns the core CLI (shell:false, --option=value) and returns the
 * core's stdout text unchanged.
 *
 * @param {Function} defineTool
 * @param {{ config?: any, env?: Record<string, string | undefined>, spawnImpl?: Function, activeChildren?: Set<any> }} [options]
 */
export function buildNativeTools(defineTool, options = {}) {
  const {
    config = {},
    env = process.env,
    spawnImpl = spawnChild,
    activeChildren,
  } = options;
  if (typeof defineTool !== 'function') {
    throw new Error('defineTool 不可用。');
  }
  const spec = readNativeToolsSpec();
  const toolsByName = new Map((spec.tools ?? []).map((tool) => [tool.name, tool]));
  const notifySpec = toolsByName.get('notify');
  const waitSpec = toolsByName.get('wait_instruction');
  if (!notifySpec || !waitSpec) {
    throw new Error('原生工具清单缺少 notify 或 wait_instruction 定义。');
  }
  /**
   * @param {any} toolSpec
   * @param {(args: any, exec: any) => Promise<string>} execute
   * @param {number} timeoutMs
   */
  const makeTool = (toolSpec, execute, timeoutMs) => defineTool({
    name: toolSpec.name,
    description: toolSpec.description,
    parameters: nativeToolParameters(toolSpec.inputSchema),
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : String(value ?? '') }],
    },
    timeoutMs,
    host: 'independent',
    isConcurrencySafe: () => false,
    execute,
  });

  const notifyTool = makeTool(notifySpec, async (args, exec) => {
    const argv = ['notify'];
    for (const key of ['task', 'status', 'summary', 'source', 'details', 'risk', 'next', 'project']) {
      if (args && args[key] !== undefined && args[key] !== null) {
        argv.push(`--${key}=${String(args[key])}`);
      }
    }
    return runCoreCli({
      config,
      args: argv,
      timeoutMs: NATIVE_NOTIFY_TIMEOUT_MS,
      signal: exec?.signal,
      env,
      spawnImpl,
      activeChildren,
    });
  }, NATIVE_NOTIFY_TIMEOUT_MS);

  const waitTool = makeTool(waitSpec, async (args, exec) => {
    const requested = args && args.timeout_seconds !== undefined
      ? args.timeout_seconds
      : NATIVE_WAIT_DEFAULT_SECONDS;
    if (!Number.isInteger(requested) || requested < 0) {
      throw new Error('timeout_seconds 必须是不小于 0 的整数。');
    }
    const seconds = Math.min(requested, NATIVE_WAIT_MAX_SECONDS);
    const argv = ['wait', String(args.project), `--timeout=${seconds}`];
    if (args.ack_id !== undefined && args.ack_id !== null) {
      argv.push(`--ack-id=${String(args.ack_id)}`);
    }
    return runCoreCli({
      config,
      args: argv,
      timeoutMs: seconds * 1000 + NATIVE_WAIT_MARGIN_MS,
      signal: exec?.signal,
      env,
      spawnImpl,
      activeChildren,
    });
  }, NATIVE_WAIT_MAX_TIMEOUT_MS);

  return [notifyTool, waitTool];
}

/**
 * Cordis entry point.
 *
 * @param {any} ctx
 * @param {any} config
 * @param {{ importTools?: Function, spawnImpl?: Function, env?: Record<string, string | undefined> }} [options]
 */
export function apply(ctx, config, options = {}) {
  const log = createLogger(ctx);
  /** @type {WakeMonitor | null} */
  let monitor = null;
  /** @type {{ active: boolean, paused: boolean, dataDir: string, projects: ProjectMapping[] } | null} */
  let lastValid = null;
  let monitorEffectInstalled = false;
  /** @type {boolean | null} */
  let wasPaused = null;
  /** @type {{ register: Function, get?: Function } | null} */
  let toolsService = null;
  let nativeGeneration = 0;
  let nativeDisposed = false;
  /** @type {(() => void) | null} */
  let nativeRegistrationDisposer = null;
  /** @type {Set<any>} */
  const activeNativeChildren = new Set();
  const nativeImportTools = typeof options?.importTools === 'function' ? options.importTools : null;
  const nativeSpawnImpl = typeof options?.spawnImpl === 'function' ? options.spawnImpl : spawnChild;
  const nativeEnv = options && options.env && typeof options.env === 'object' ? options.env : process.env;

  const stopMonitor = () => {
    if (monitor !== null) {
      monitor.stop();
      monitor = null;
    }
  };

  const disposeNativeRegistration = () => {
    if (nativeRegistrationDisposer !== null) {
      const disposer = nativeRegistrationDisposer;
      nativeRegistrationDisposer = null;
      try {
        disposer();
      } catch {
        // Ignore disposal failures.
      }
    }
  };

  const killActiveNativeChildren = () => {
    for (const child of activeNativeChildren) {
      try {
        if (child && typeof child.kill === 'function' && !child.killed) child.kill();
      } catch {
        // The process may have exited already.
      }
    }
    activeNativeChildren.clear();
  };

  const nativeToolsEnabled = () => {
    const raw = configField(config, 'nativeTools');
    if (raw === undefined || raw === null) return false;
    if (typeof raw !== 'boolean') {
      log('warn', '配置无效：nativeTools 必须是布尔值；原生工具不注册。');
      return false;
    }
    return raw;
  };

  const truncateNativeError = (error) => {
    const text = error && typeof error.message === 'string' ? error.message : String(error ?? '未知错误');
    return text.length > 300 ? `${text.slice(0, 300)}…` : text;
  };

  const syncNativeTools = async () => {
    const generation = ++nativeGeneration;
    disposeNativeRegistration();
    if (nativeDisposed) return;
    if (!nativeToolsEnabled()) {
      killActiveNativeChildren();
      return;
    }
    const tools = toolsService;
    if (!tools || typeof tools.register !== 'function') return;
    let defineTool;
    try {
      const module = nativeImportTools !== null
        ? await nativeImportTools()
        : await import('@deepseek-ai/dsh-tools');
      defineTool = module && module.defineTool;
    } catch {
      if (generation !== nativeGeneration || nativeDisposed) return;
      log('warn', 'nativeTools 已开启，但当前 DSH 版本不提供兼容的 tools API；原生工具未注册。');
      return;
    }
    if (generation !== nativeGeneration || nativeDisposed) return;
    if (typeof defineTool !== 'function') {
      log('warn', 'nativeTools 已开启，但当前 DSH 版本不提供兼容的 tools API；原生工具未注册。');
      return;
    }
    let built;
    try {
      built = buildNativeTools(defineTool, {
        config,
        env: nativeEnv,
        spawnImpl: nativeSpawnImpl,
        activeChildren: activeNativeChildren,
      });
    } catch (error) {
      if (generation !== nativeGeneration || nativeDisposed) return;
      log('warn', `生成原生工具定义失败（${truncateNativeError(error)}）；原生工具未注册。`);
      return;
    }
    if (generation !== nativeGeneration || nativeDisposed) return;
    const disposers = [];
    try {
      for (const tool of built) {
        const dispose = tools.register(tool);
        disposers.push(typeof dispose === 'function' ? dispose : () => {});
      }
    } catch (error) {
      for (const dispose of disposers.reverse()) {
        try {
          dispose();
        } catch {
          // Ignore rollback failures.
        }
      }
      if (generation !== nativeGeneration || nativeDisposed) return;
      log('warn', `注册原生工具失败（${truncateNativeError(error)}）；已跳过原生工具，插件其余功能继续。`);
      return;
    }
    if (generation !== nativeGeneration || nativeDisposed) {
      for (const dispose of disposers.reverse()) {
        try {
          dispose();
        } catch {
          // Ignore rollback failures.
        }
      }
      return;
    }
    nativeRegistrationDisposer = () => {
      for (const dispose of disposers.reverse()) {
        try {
          dispose();
        } catch {
          // Ignore disposal failures.
        }
      }
    };
    log('info', `已注册原生工具：${NATIVE_TOOL_NAMES.join('、')}。`);
    try {
      if (typeof tools.get === 'function' && tools.get('mcp__agent-notify__notify') !== undefined) {
        log('warn', '检测到 agent-notify MCP 连接器仍在提供同名工具；建议停用它以免重复。');
      }
    } catch {
      // The duplicate warning is best effort only.
    }
  };

  const applyConfig = () => {
    void syncNativeTools();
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
        const disposers = [];
        try {
          disposers.push(
            webCtx.webServer.register(
              {
                kind: 'exact',
                path: '/muse-dispatch/projects',
                resource: createProjectsResource(config),
              },
              'dsh-muse-dispatch: registered projects route',
            ),
          );
          disposers.push(
            webCtx.webServer.register(
              {
                kind: 'exact',
                path: EMAIL_ROUTE,
                auth: 'required',
                handler: createEmailHandler(config, { log }),
              },
              'dsh-muse-dispatch: email settings route',
            ),
          );
          disposers.push(
            webCtx.webServer.register(
              {
                kind: 'exact',
                path: EMAIL_TEST_ROUTE,
                auth: 'required',
                handler: createEmailTestHandler(config, { log }),
              },
              'dsh-muse-dispatch: email test route',
            ),
          );
        } catch (error) {
          for (const dispose of disposers) {
            try {
              if (typeof dispose === 'function') dispose();
            } catch {
              // Ignore cleanup failures while reporting the registration error.
            }
          }
          throw error;
        }
        return () => {
          for (const dispose of disposers) {
            try {
              if (typeof dispose === 'function') dispose();
            } catch {
              // Ignore disposal failures.
            }
          }
        };
      }, 'dsh-muse-dispatch: local routes');
    });
  }

  if (typeof ctx.inject === 'function') {
    ctx.inject(['tools'], (toolsCtx) => {
      if (!toolsCtx) return;
      const activate = () => {
        toolsService = toolsCtx.tools || null;
        nativeDisposed = false;
        void syncNativeTools();
      };
      if (typeof toolsCtx.effect === 'function') {
        toolsCtx.effect(() => {
          activate();
          return () => {
            nativeDisposed = true;
            nativeGeneration += 1;
            disposeNativeRegistration();
            killActiveNativeChildren();
            toolsService = null;
          };
        }, 'dsh-muse-dispatch: native tools');
      } else {
        activate();
      }
    });
  }
}
