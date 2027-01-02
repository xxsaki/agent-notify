import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PACKAGE_DIR = path.resolve(HERE, '..');

// The plugin's settings schema is provided by DSH at runtime
// (@deepseek-ai/schemastery). When the tests run outside a DSH installation,
// resolve that package from the local DSH install so index.js can be imported.
function locateSchemastery() {
  const candidates = [];
  if (process.env.DSH_INSTALL_DIR) {
    candidates.push(path.resolve(process.env.DSH_INSTALL_DIR, '..', 'schemastery', 'lib', 'index.mjs'));
  }
  if (process.versions.electron) {
    candidates.push(path.resolve(
      path.dirname(process.execPath),
      'resources', 'app.asar', 'dsh', 'node_modules', '@deepseek-ai', 'schemastery', 'lib', 'index.mjs',
    ));
  }
  candidates.push(path.resolve(path.dirname(process.execPath), 'node_modules', '@deepseek-ai', 'schemastery', 'lib', 'index.mjs'));
  return candidates.find((candidate) => fs.existsSync(candidate));
}

const SCHEMASTERY_URL = (() => {
  const located = locateSchemastery();
  return located ? pathToFileURL(located).href : null;
})();

function locateDshTools() {
  const candidates = [];
  if (process.env.DSH_INSTALL_DIR) {
    candidates.push(path.resolve(process.env.DSH_INSTALL_DIR, '..', 'dsh-tools', 'lib', 'index.js'));
  }
  if (process.versions.electron) {
    candidates.push(path.resolve(
      path.dirname(process.execPath),
      'resources', 'app.asar', 'dsh', 'node_modules', '@deepseek-ai', 'dsh-tools', 'lib', 'index.js',
    ));
  }
  candidates.push(path.resolve(path.dirname(process.execPath), 'node_modules', '@deepseek-ai', 'dsh-tools', 'lib', 'index.js'));
  return candidates.find((candidate) => fs.existsSync(candidate));
}

const DSH_TOOLS_URL = (() => {
  const located = locateDshTools();
  return located ? pathToFileURL(located).href : null;
})();

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '@deepseek-ai/schemastery' || specifier === '@deepseek-ai/dsh-tools') {
      try {
        return nextResolve(specifier, context);
      } catch (error) {
        const mapped = specifier === '@deepseek-ai/schemastery' ? SCHEMASTERY_URL : DSH_TOOLS_URL;
        if (mapped) return { url: mapped, shortCircuit: true };
        throw error;
      }
    }
    return nextResolve(specifier, context);
  },
});

const REAL_DEFINE_TOOL = DSH_TOOLS_URL ? (await import(DSH_TOOLS_URL)).defineTool : null;

const {
  buildNativeTools,
  buildBacklogHintMessage,
  buildWakeMessage,
  collectUnclaimed,
  COOL_DOWN_MS,
  Config,
  emptyWakeState,
  MAX_WAKES_PER_WINDOW,
  MAX_WAKE_ATTEMPTS,
  normalizeConfig,
  readClaimState,
  readRegisteredProjects,
  readWakeState,
  RETRY_DELAY_MS,
  scanProject,
  validateConfig,
  WAKE_STATE_DIR,
  WAKE_STATE_FILE,
  WAKE_WINDOW_MS,
  wakeStatePath,
  WakeMonitor,
  writeWakeState,
  apply,
  resolveCorePaths,
  runCoreCli,
  readNativeToolsSpec,
  nativeToolParameters,
  NATIVE_TOOL_NAMES,
  NATIVE_NOTIFY_TIMEOUT_MS,
  NATIVE_WAIT_MAX_TIMEOUT_MS,
  NATIVE_WAIT_MARGIN_MS,
  NATIVE_WAIT_DEFAULT_SECONDS,
  NATIVE_WAIT_MAX_SECONDS,
  readEmailSettings,
  saveEmailSettings,
  runEmailTestSend,
  createEmailHandler,
  createEmailTestHandler,
  EMAIL_ROUTE,
  EMAIL_TEST_ROUTE,
  EMAIL_BODY_LIMIT,
} = await import('../index.js');

const NOW = Date.parse('2027-01-02T03:00:00+09:00');
const HOUR = 60 * 60 * 1000;

function iso(ms) {
  return new Date(ms).toISOString();
}

function instruction(overrides = {}) {
  return {
    id: 'i-normal',
    type: 'instruction',
    text: 'do the work',
    ts: iso(NOW - HOUR),
    expires_at: iso(NOW + HOUR),
    ...overrides,
  };
}

function makeTemp(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-notify-wake-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dataDir = path.join(root, 'data');
  fs.mkdirSync(dataDir, { recursive: true });
  const projectDir = (name = 'demo') => {
    const directory = path.join(dataDir, name);
    fs.mkdirSync(directory, { recursive: true });
    return directory;
  };
  return { root, dataDir, projectDir };
}

function writeInstruction(projectDir, value, newline = '\n') {
  fs.appendFileSync(
    path.join(projectDir, 'instructions.jsonl'),
    `${JSON.stringify(value)}${newline}`,
    'utf8',
  );
}

function writeState(projectDir, state) {
  fs.writeFileSync(path.join(projectDir, 'state.json'), JSON.stringify(state), 'utf8');
}

function validState() {
  return {
    instructions_offset: 0,
    consumed_ids: [],
    seen_ids: [],
    pending: null,
    rate_limits: {},
  };
}

function fakeAgent(status) {
  const steered = [];
  const agent = {
    get status() {
      return status.value;
    },
    steer(message) {
      steered.push(message);
    },
  };
  return { agent, steered };
}

function fakeController(resolve) {
  const calls = [];
  return {
    calls,
    async resolveAgent(sessionId) {
      calls.push(sessionId);
      return resolve(sessionId, calls.length);
    },
  };
}

test('normalizeConfig keeps the default disabled and validates global settings', () => {
  const logs = [];
  const log = (_level, message) => logs.push(message);

  assert.deepEqual(normalizeConfig(undefined, log), { active: false });
  assert.deepEqual(normalizeConfig({}, log), { active: false });
  assert.deepEqual(normalizeConfig({ enabled: false }, log), { active: false });
  assert.equal(logs.length, 0);

  for (const raw of [
    null,
    [],
    { enabled: 'true' },
    { enabled: true },
    { enabled: true, dataDir: '' },
    { enabled: true, dataDir: 'relative/data' },
    { enabled: true, dataDir: 42 },
    { enabled: true, dataDir: 'C:/temp', nativeTools: 'yes' },
    { enabled: true, dataDir: 'C:/temp', nativeTools: 1 },
    { enabled: true, dataDir: 'C:/temp', projects: [] },
    { enabled: true, dataDir: 'C:/temp', projects: 'demo' },
  ]) {
    assert.equal(normalizeConfig(raw, log).active, false);
  }
  assert.ok(logs.length > 0);
});

test('normalizeConfig accepts an absolute path and ignores invalid or conflicting mappings', () => {
  const logs = [];
  const raw = {
    enabled: true,
    dataDir: 'C:/agent-notify-data',
    projects: {
      alpha: { sessionId: 'same-session' },
      beta: { sessionId: 'same-session' },
      gamma: { sessionId: 'other-session' },
      'Bad Name': { sessionId: 'bad-key' },
      missing: {},
      blank: { sessionId: '  ' },
      control: { sessionId: 'bad\nsession' },
    },
  };
  const result = normalizeConfig(raw, (_level, message) => logs.push(message));
  assert.equal(result.active, true);
  assert.equal(result.nativeTools, false);
  assert.equal(result.dataDir, path.resolve('C:/agent-notify-data'));
  assert.deepEqual(result.projects, [{ project: 'gamma', sessionId: 'other-session' }]);
  assert.equal(logs.some((line) => line.includes('alpha')), true);
  assert.equal(logs.some((line) => line.includes('same-session')), false);
});

test('normalizeConfig allows active with no mappings but warns', () => {
  const logs = [];
  const result = normalizeConfig(
    { enabled: true, dataDir: 'C:/agent-notify-data' },
    (_level, message) => logs.push(message),
  );
  assert.equal(result.active, true);
  assert.equal(result.nativeTools, false);
  assert.deepEqual(result.projects, []);
  assert.equal(logs.length, 1);
});

test('normalizeConfig carries nativeTools and rejects non-boolean values', () => {
  const logs = [];
  const enabled = normalizeConfig(
    { enabled: true, nativeTools: true, dataDir: 'C:/agent-notify-data' },
    (_level, message) => logs.push(message),
  );
  assert.equal(enabled.active, true);
  assert.equal(enabled.nativeTools, true);
  const disabled = normalizeConfig(
    { enabled: false, nativeTools: 'yes' },
    (_level, message) => logs.push(message),
  );
  assert.deepEqual(disabled, { active: false });
  assert.ok(logs.some((line) => line.includes('nativeTools 必须是布尔值')));
});

test('collectUnclaimed includes only unexpired, unclaimed, valid instructions', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  const pending = instruction({ id: 'i-pending' });
  writeState(dir, {
    instructions_offset: 0,
    seen_ids: ['i-seen'],
    consumed_ids: ['i-consumed'],
    pending,
    rate_limits: {},
  });

  writeInstruction(dir, instruction());
  writeInstruction(dir, instruction({ id: 'i-seen' }));
  writeInstruction(dir, instruction({ id: 'i-consumed' }));
  writeInstruction(dir, instruction({ id: 'i-pending' }));
  writeInstruction(dir, instruction({ id: 'i-wait_user', type: 'wait_user' }));
  writeInstruction(dir, instruction({ id: 'i-stop', type: 'stop' }));
  writeInstruction(dir, instruction({ id: 'i-expired', expires_at: iso(NOW - 1) }));
  writeInstruction(dir, instruction({
    id: 'i-expired-default',
    ts: iso(NOW - 25 * HOUR),
    expires_at: null,
  }));
  writeInstruction(dir, instruction({
    id: 'i-unexpired-default',
    ts: iso(NOW - 23 * HOUR),
    expires_at: null,
  }));
  writeInstruction(dir, instruction({ id: 'i-bad-type', type: 'bogus' }));
  writeInstruction(dir, instruction({ id: 'i-over-4000', text: 'x'.repeat(4001) }));
  writeInstruction(dir, instruction({ id: 'i-bad-ts', ts: '2027-01-01T10:00:00' }));
  writeInstruction(dir, instruction({ id: 'i-empty-reply', reply_to: '   ' }));
  writeInstruction(dir, instruction({ id: 'i-reply', reply_to: '20270102-abc' }));

  const result = collectUnclaimed(dataDir, 'demo', NOW);
  assert.deepEqual(result, {
    ok: true,
    ids: [
      'i-normal',
      'i-reply',
      'i-unexpired-default',
    ],
  });
});

test('collectUnclaimed tolerates CRLF and ignores a partial final line until it completes', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir('partial');
  writeInstruction(dir, instruction({ id: 'i-crlf' }), '\r\n');
  assert.deepEqual(collectUnclaimed(dataDir, 'partial', NOW).ids, ['i-crlf']);

  const log = path.join(dir, 'instructions.jsonl');
  const second = JSON.stringify(instruction({ id: 'i-partial' }));
  fs.appendFileSync(log, second, 'utf8');
  assert.deepEqual(collectUnclaimed(dataDir, 'partial', NOW).ids, ['i-crlf']);
  fs.appendFileSync(log, '\n', 'utf8');
  assert.deepEqual(collectUnclaimed(dataDir, 'partial', NOW).ids, ['i-crlf', 'i-partial']);
});

test('collectUnclaimed uses a missing state file as empty and a missing instruction file as none', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir('nostate');
  writeInstruction(dir, instruction({ id: 'i-fresh' }));
  assert.deepEqual(collectUnclaimed(dataDir, 'nostate', NOW), { ok: true, ids: ['i-fresh'] });

  projectDir('nofile');
  assert.deepEqual(collectUnclaimed(dataDir, 'nofile', NOW), { ok: true, ids: [] });
});

test('collectUnclaimed rejects missing data, corrupt state, and unreadable files', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  assert.deepEqual(collectUnclaimed(dataDir, 'absent', NOW), {
    ok: false,
    reason: 'project-unavailable',
  });

  const corrupt = [
    (dir) => fs.writeFileSync(path.join(dir, 'state.json'), '{bad json', 'utf8'),
    (dir) => writeState(dir, { pending: instruction({ id: 'i-p', type: 'wait_user' }) }),
    (dir) => writeState(dir, { seen_ids: [42] }),
    (dir) => writeState(dir, { consumed_ids: null }),
    (dir) => writeState(dir, { instructions_offset: -1 }),
    (dir) => writeState(dir, { instructions_offset: true }),
    (dir) => writeState(dir, { rate_limits: [] }),
    (dir) => writeState(dir, { rate_limits: { a: { at: 'soon' } } }),
    (dir) => writeState(dir, { pending: instruction({ id: 'i-p', text: '' }) }),
  ];
  corrupt.forEach((makeCorrupt, index) => {
    const name = `corrupt-${index}`;
    makeCorrupt(projectDir(name));
    assert.deepEqual(collectUnclaimed(dataDir, name, NOW), {
      ok: false,
      reason: 'state-corrupt',
    });
  });

  const stateAsDirectory = projectDir('state-dir');
  fs.mkdirSync(path.join(stateAsDirectory, 'state.json'));
  assert.deepEqual(collectUnclaimed(dataDir, 'state-dir', NOW), {
    ok: false,
    reason: 'state-unreadable',
  });

  const logAsDirectory = projectDir('log-dir');
  fs.mkdirSync(path.join(logAsDirectory, 'instructions.jsonl'));
  assert.deepEqual(collectUnclaimed(dataDir, 'log-dir', NOW), {
    ok: false,
    reason: 'instructions-unreadable',
  });
});

test('readClaimState accepts all state fields written by the core', (t) => {
  const { projectDir } = makeTemp(t);
  const dir = projectDir();
  const state = {
    instructions_offset: 123,
    consumed_ids: ['a'],
    seen_ids: ['b'],
    pending: instruction({ id: 'p', type: 'instruction' }),
    rate_limits: { demo: { at: 1.5, notification_id: 'n1' } },
  };
  writeState(dir, state);
  const parsed = readClaimState(dir);
  assert.deepEqual([...parsed.seen], ['b']);
  assert.deepEqual([...parsed.consumed], ['a']);
  assert.deepEqual([...parsed.pending], ['p']);
});

test('v2 state is accepted, consumed instructions stay claimed, and pruned controls stop suppressing', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  // state.json as written by core 0.10.0: no instructions_offset / seen_ids.
  writeState(dir, {
    instructions_scan_version: 2,
    consumed_ids: ['i-consumed', 'i-stop'],
    consumed_expires: {
      'i-consumed': iso(NOW + HOUR),
      'i-stop': iso(NOW + HOUR),
    },
    pending: null,
    rate_limits: {},
    warned_bad_lines: [],
  });
  writeInstruction(dir, instruction({ id: 'i-consumed' }));
  writeInstruction(dir, instruction({ id: 'i-open' }));
  writeInstruction(dir, instruction({ id: 'i-stop', type: 'stop' }));

  const parsed = readClaimState(dir);
  assert.deepEqual([...parsed.seen], []);
  assert.deepEqual([...parsed.consumed].sort(), ['i-consumed', 'i-stop']);
  assert.deepEqual([...parsed.pending], []);

  const scan = scanProject(dataDir, 'demo', NOW);
  assert.equal(scan.ok, true);
  assert.deepEqual(scan.unclaimedNormalIds, ['i-open']);
  assert.deepEqual(scan.claimedControls, [{ id: 'i-stop', type: 'stop', line: 2 }]);

  // After the core prunes the expired control from consumed_ids/consumed_expires,
  // the plugin no longer sees it as a claimed control and suppression is lifted.
  writeState(dir, {
    instructions_scan_version: 2,
    consumed_ids: ['i-consumed'],
    consumed_expires: { 'i-consumed': iso(NOW + HOUR) },
    pending: null,
    rate_limits: {},
    warned_bad_lines: [],
  });
  const afterPrune = scanProject(dataDir, 'demo', NOW);
  assert.equal(afterPrune.ok, true);
  assert.deepEqual(afterPrune.unclaimedNormalIds, ['i-open']);
  assert.deepEqual(afterPrune.claimedControls, []);
});

test('a wake message has an id, uses the project name only, and never contains instruction text', () => {
  const message = buildWakeMessage('demo');
  assert.match(message.id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(message.role, 'user');
  assert.equal(message.source.kind, 'user');
  assert.equal(Object.isFrozen(message), true);
  assert.equal(Object.isFrozen(message.content), true);
  assert.equal(Object.isFrozen(message.content[0]), true);
  const text = message.content[0].text;
  assert.equal(
    text,
    '[Agent Notify] demo 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。',
  );
  assert.equal(text.includes('timeout_seconds=0'), true);
  assert.equal(text.includes('ack_id'), false);
  assert.notEqual(buildWakeMessage('demo').id, message.id);
});

test('WakeMonitor wakes an idle mapped session, cools down, retries once, then stops', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController(() => ({ agent }));
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-a' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  writeInstruction(dir, instruction({ id: 'i1', text: 'TOP SECRET INSTRUCTION BODY' }));
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.deepEqual(controller.calls, ['session-a']);
  assert.equal(steered.length, 1);
  assert.equal(steered[0].content[0].text.includes('i1'), false);
  assert.equal(logs.some((line) => line.includes('TOP SECRET')), false);
  assert.equal(monitor.states.get('demo').attempts, 1);

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'cooldown');
  assert.equal(controller.calls.length, 1);
  assert.equal(steered.length, 1);

  clock += COOL_DOWN_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'retry-wait');
  assert.equal(steered.length, 1);

  clock = NOW + RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 2);
  assert.equal(monitor.states.get('demo').attempts, MAX_WAKE_ATTEMPTS);

  clock = NOW + RETRY_DELAY_MS + 5000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'limit');
  assert.equal(controller.calls.length, 2);
  assert.equal(steered.length, 2);
});

test('WakeMonitor leaves busy sessions alone without consuming attempts or cooldown', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction());
  const status = { value: 'running' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController(() => ({ agent }));
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-busy' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'waiting');
  assert.equal(steered.length, 0);
  assert.equal(monitor.states.get('demo').attempts, 0);
  clock += 10 * RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'waiting');
  assert.equal(monitor.states.get('demo').attempts, 0);

  status.value = 'idle';
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
  assert.equal(monitor.states.get('demo').attempts, 1);
  assert.equal(logs.filter((line) => line.includes('running')).length, 1);
  assert.equal(
    steered[0].content[0].text,
    '[Agent Notify] demo 启动时检测到 1 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。',
  );
});

test('WakeMonitor counts resolve failures, retries once after the delay, and never logs the error text', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction());
  const controller = fakeController(() => ({ error: new Error('sensitive token abc123') }));
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'missing' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'failed');
  assert.equal(controller.calls.length, 1);
  assert.equal(monitor.states.get('demo').attempts, 1);
  clock += COOL_DOWN_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'retry-wait');
  clock = NOW + RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'failed');
  assert.equal(controller.calls.length, 2);
  clock += RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'limit');
  assert.equal(controller.calls.length, 2);
  assert.equal(logs.some((line) => line.includes('sensitive token')), false);
});

test('WakeMonitor does not log a thrown resolve error and can succeed on its one retry', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction());
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController((_id, attempt) => {
    if (attempt === 1) throw new Error('sensitive thrown token xyz');
    return { agent };
  });
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'flaky' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'failed');
  clock = NOW + RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
  assert.equal(monitor.states.get('demo').attempts, 2);
  assert.equal(logs.some((line) => line.includes('sensitive thrown token')), false);
});

test('WakeMonitor resets attempts and cooldown when the unclaimed instruction set changes', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController(() => ({ agent }));
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-reset' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  writeInstruction(dir, instruction({ id: 'i1' }));
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(monitor.states.get('demo').attempts, 1);
  clock = NOW + 2 * RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(monitor.states.get('demo').attempts, 2);
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'limit');

  writeInstruction(dir, instruction({ id: 'i2' }));
  clock = NOW + WAKE_WINDOW_MS + 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 3);
  assert.equal(monitor.states.get('demo').attempts, 1);
});

test('WakeMonitor clears the active batch once the instruction is claimed', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController(() => ({ agent }));
  let clock = NOW;
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-claim' }],
    now: () => clock,
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  writeInstruction(dir, instruction({ id: 'i1' }));
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  writeState(dir, { seen_ids: ['i1'], consumed_ids: [], pending: null, rate_limits: {} });
  clock += 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  assert.equal(monitor.states.get('demo').attempts, 0);
  assert.equal(monitor.states.get('demo').key, null);
  assert.equal(steered.length, 1);
});

test('WakeMonitor isolates projects, logs data errors once, and keeps working after a bad project', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  projectDir('bad');
  fs.writeFileSync(path.join(dataDir, 'bad', 'state.json'), '{bad', 'utf8');
  const good = projectDir('good');
  writeInstruction(good, instruction({ id: 'i-good' }));
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  const controller = fakeController(() => ({ agent }));
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [
      { project: 'bad', sessionId: 'session-bad' },
      { project: 'good', sessionId: 'session-good' },
    ],
    now: () => NOW,
    log: (_level, message) => logs.push(message),
  });

  await monitor.tick();
  await monitor.tick();
  assert.deepEqual(controller.calls, ['session-good']);
  assert.equal(steered.length, 1);
  assert.equal(logs.filter((line) => line.startsWith('bad：')).length, 1);
  assert.equal(monitor.states.get('bad').attempts, 0);
});

test('WakeMonitor dispose stops scheduling and ticking', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  projectDir();
  const controller = fakeController(() => {
    throw new Error('must not resolve after dispose');
  });
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-disposed' }],
    now: () => NOW,
  });
  monitor.stop();
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'disposed');
  await monitor.tick();
  assert.equal(controller.calls.length, 0);
  monitor.start();
  assert.equal(monitor.timer, null);
});

test('apply registers one effect only for a valid active configuration and cleans it up', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  projectDir('demo');

  const inactiveEffects = [];
  const inactiveCtx = {
    logger: {
      info() {},
      warn() {},
    },
    effect(fn) {
      inactiveEffects.push(fn);
    },
  };
  apply(inactiveCtx, { enabled: false });
  apply(inactiveCtx, { enabled: true, dataDir: 'relative/path' });
  assert.equal(inactiveEffects.length, 0);

  const effects = [];
  const logs = [];
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: {
      info(message) {
        logs.push(message);
      },
      warn(message) {
        logs.push(message);
      },
    },
    effect(fn) {
      effects.push(fn);
    },
  };
  apply(ctx, {
    enabled: true,
    dataDir,
    projects: { demo: { sessionId: 'session-apply' } },
  });
  assert.equal(effects.length, 1);
  const cleanup = effects[0]();
  assert.equal(typeof cleanup, 'function');
  cleanup();
  await new Promise((resolve) => setImmediate(resolve));
  assert.ok(logs.some((line) => line.includes('已启用')));
  assert.equal(logs.some((line) => line.includes('not found')), false);
});

test('package manifest exports localized metadata, the icon, the patch, and the client entry', () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'package.json'), 'utf8'));
  assert.equal(pkg.name, 'dsh-muse-dispatch');
  assert.equal(pkg.version, '0.9.0');
  assert.equal(pkg.private, true);
  assert.equal(pkg.type, 'module');
  assert.equal(pkg.exports['.'], './index.js');
  assert.equal(pkg.exports['./client'], './client.js');
  assert.equal(pkg.exports['./locale/*.json'], './locale/*.json');
  assert.equal(pkg.exports['./icon'], './icon.svg');
  assert.equal(pkg.exports['./package.json'], './package.json');
  assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml');
  assert.deepEqual(pkg.dsh.client, {
    platform: 'web',
    immediately: true,
    inject: ['@deepseek-ai/dsh-client-ui-plugin-manager'],
  });
  assert.equal(pkg.dependencies, undefined);
  assert.equal(pkg.optionalDependencies, undefined);
  assert.deepEqual(pkg.peerDependencies, {
    '@deepseek-ai/schemastery': '~3.21.0',
    '@deepseek-ai/dsh-tools': '0.4.0-rc.2',
  });
  assert.equal(pkg.scripts, undefined);
  for (const file of ['index.js', 'client.js', 'native-tools.json', 'cordis.patch.yml', 'locale/*.json', 'icon.svg', 'README.md']) {
    assert.ok(pkg.files.includes(file), `files must include ${file}`);
  }
  for (const locale of ['en', 'zh']) {
    const meta = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'locale', `${locale}.json`), 'utf8')).meta;
    assert.equal(typeof meta.title, 'string');
    assert.equal(typeof meta.description, 'string');
    assert.ok(meta.title.length > 0);
    assert.ok(meta.description.length > 0);
    assert.equal(meta.title, 'Muse Dispatch');
  }
  const icon = fs.readFileSync(path.join(PACKAGE_DIR, 'icon.svg'));
  assert.ok(icon.length > 0 && icon.length <= 256 * 1024);
  assert.match(icon.toString('utf8'), /^<svg[\s>]/);
  const patch = fs.readFileSync(path.join(PACKAGE_DIR, 'cordis.patch.yml'), 'utf8');
  assert.ok(patch.includes('id: muse-dispatch'));
  assert.ok(patch.includes("name: 'dsh-muse-dispatch'"));
  assert.ok(patch.includes('enabled: false'));
  assert.ok(patch.includes('paused: false'));
  assert.ok(patch.includes('nativeTools: true'));
  const source = fs.readFileSync(path.join(PACKAGE_DIR, 'index.js'), 'utf8');
  assert.ok(source.includes('createEmailHandler'));
  assert.ok(source.includes('loader/volatile-update'));
  assert.ok(source.includes('native-tools.json'));
  assert.ok(source.includes("ctx.inject(['tools']"));
  const client = fs.readFileSync(path.join(PACKAGE_DIR, 'client.js'), 'utf8');
  assert.ok(client.includes("type: 'password'"));
  assert.ok(client.includes("id: 'dsh-muse-dispatch'"));
  assert.ok(client.includes("key: 'dsh-muse-dispatch#muse-dispatch'"));
  assert.ok(client.includes("ROW_ID = 'muse-dispatch'"));
  assert.ok(client.includes("ROUTE = '/muse-dispatch/projects'"));
  assert.ok(client.includes("EMAIL_ROUTE = '/muse-dispatch/email'"));
  assert.ok(client.includes("EMAIL_TEST_ROUTE = '/muse-dispatch/email/test'"));
  assert.equal(client.includes('探针'), false);
  // 旧标识不得残留在运行时代码、清单或语言包里。
  for (const file of ['index.js', 'client.js', 'package.json', 'cordis.patch.yml', 'locale/zh.json', 'locale/en.json']) {
    const text = fs.readFileSync(path.join(PACKAGE_DIR, file), 'utf8');
    assert.equal(text.includes('dsh-agent-notify'), false, `${file} must not contain the old package name`);
    assert.equal(text.includes('agent-notify-wake'), false, `${file} must not contain the old row id`);
    assert.equal(text.includes('/agent-notify/'), false, `${file} must not contain the old route prefix`);
  }
  assert.ok(source.includes("export const name = 'dsh-muse-dispatch'"));
  assert.ok(source.includes("WAKE_STATE_DIR = '.dsh-muse-dispatch'"));
  assert.ok(source.includes("EMAIL_ROUTE = '/muse-dispatch/email'"));
  assert.ok(source.includes("EMAIL_TEST_ROUTE = '/muse-dispatch/email/test'"));
});

test('validateConfig is strict about the whole configuration', () => {
  assert.equal(validateConfig(undefined).ok, false);
  assert.equal(validateConfig(null).ok, false);
  assert.deepEqual(validateConfig({ enabled: false }), { ok: true, active: false, paused: false, nativeTools: false, dataDir: '', projects: [] });
  assert.deepEqual(validateConfig({ enabled: false, paused: true }), { ok: true, active: false, paused: true, nativeTools: false, dataDir: '', projects: [] });
  assert.deepEqual(validateConfig({ enabled: false, nativeTools: true }), { ok: true, active: false, paused: false, nativeTools: true, dataDir: '', projects: [] });
  for (const raw of [
    { enabled: 'true' },
    { enabled: false, paused: 'true' },
    { enabled: true, paused: 1 },
    { enabled: false, nativeTools: 'true' },
    { enabled: true, nativeTools: 1 },
    { enabled: true },
    { enabled: true, dataDir: 'relative/dir' },
    { enabled: true, dataDir: 42 },
    { enabled: true, dataDir: 'C:/temp', projects: [] },
    { enabled: true, dataDir: 'C:/temp', projects: { 'Bad Name': { sessionId: 'session-1' } } },
    { enabled: true, dataDir: 'C:/temp', projects: { demo: {} } },
    { enabled: true, dataDir: 'C:/temp', projects: { demo: { sessionId: ' session-1' } } },
    { enabled: true, dataDir: 'C:/temp', projects: { demo: { sessionId: 'x'.repeat(513) } } },
    { enabled: true, dataDir: 'C:/temp', projects: { demo: { sessionId: 'session-1' }, other: { sessionId: 'session-1' } } },
  ]) {
    assert.equal(validateConfig(raw).ok, false, JSON.stringify(raw));
  }
  const ok = validateConfig({ enabled: true, dataDir: 'C:/temp/data', projects: { demo: { sessionId: 'session-1' } } });
  assert.equal(ok.ok, true);
  assert.equal(ok.active, true);
  assert.equal(ok.paused, false);
  assert.equal(ok.nativeTools, false);
  assert.equal(ok.dataDir, path.resolve('C:/temp/data'));
  assert.deepEqual(ok.projects, [{ project: 'demo', sessionId: 'session-1' }]);
  const pausedOk = validateConfig({ enabled: true, paused: true, dataDir: 'C:/temp/data', projects: {} });
  assert.equal(pausedOk.ok, true);
  assert.equal(pausedOk.paused, true);
  const nativeOk = validateConfig({ enabled: false, nativeTools: true });
  assert.equal(nativeOk.ok, true);
  assert.equal(nativeOk.nativeTools, true);
});

test('apply hot-applies volatile config updates and keeps the last valid configuration', (t) => {
  const { dataDir } = makeTemp(t);
  const config = Config({});
  const write = Symbol.for('cosmokit.volatile.write');
  const set = (key, value) => config[key][write](value);
  const effects = [];
  const logs = [];
  const listeners = [];
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: {
      info(message) { logs.push(message); },
      warn(message) { logs.push(message); },
    },
    effect(fn) { effects.push(fn); },
    on(event, listener) {
      if (event === 'loader/volatile-update') listeners.push(listener);
      return () => {};
    },
  };

  apply(ctx, config);
  assert.equal(effects.length, 0);

  set('enabled', true);
  set('dataDir', dataDir);
  set('projects', { demo: { sessionId: 'session-apply' } });
  for (const listener of listeners) listener([['enabled'], ['dataDir'], ['projects']]);
  assert.equal(effects.length, 1);
  assert.ok(logs.some((line) => line.includes('已启用，监控 1 个项目映射')));

  // Duplicate sessions make the whole candidate invalid: keep the previous monitor.
  set('projects', { alpha: { sessionId: 'session-dup' }, beta: { sessionId: 'session-dup' } });
  for (const listener of listeners) listener([['projects']]);
  assert.ok(logs.some((line) => line.includes('保留上一份有效配置')));
  assert.equal(effects.length, 1);

  set('enabled', false);
  for (const listener of listeners) listener([['enabled']]);
  assert.equal(effects.length, 1);

  const cleanup = effects[0]();
  assert.equal(typeof cleanup, 'function');
  cleanup();
});

test('apply registers a read-only route that reflects the live data directory', async (t) => {
  const { root, dataDir, projectDir } = makeTemp(t);
  projectDir('demo');
  fs.writeFileSync(
    path.join(dataDir, 'projects.json'),
    JSON.stringify({
      projects: [{ project: 'demo', path: path.join(dataDir, 'demo'), registered_at: '2027-01-02T03:00:00+09:00' }],
    }),
    'utf8',
  );

  const registered = [];
  const webCtx = {
    webServer: {
      register(route) {
        registered.push(route);
        return () => {};
      },
    },
    effect(fn) { return fn(); },
  };
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: { info() {}, warn() {} },
    effect() {},
    inject(deps, callback) {
      if (deps.includes('tools')) return;
      assert.deepEqual(deps, ['webServer']);
      callback(webCtx);
    },
  };
  const config = Config({ enabled: true, dataDir, projects: {} });
  apply(ctx, config);

  assert.equal(registered.length, 3);
  const projectsRoute = registered.find((route) => route.path === '/muse-dispatch/projects');
  assert.ok(projectsRoute, 'projects route registered');
  assert.equal(projectsRoute.kind, 'exact');
  assert.equal(projectsRoute.path, '/muse-dispatch/projects');
  const first = await projectsRoute.resource();
  assert.equal(first.status, 200);
  assert.equal(first.headers.get('cache-control'), 'no-store');
  assert.deepEqual(await first.json(), { ok: true, projects: ['demo'] });

  config.dataDir[Symbol.for('cosmokit.volatile.write')](path.join(root, 'other-data'));
  const second = await projectsRoute.resource();
  assert.deepEqual(await second.json(), { ok: true, projects: [] });
  assert.equal(registered.length, 3);
});

test('readRegisteredProjects mirrors the core registry rules and never offers corrupt registries', (t) => {
  const { dataDir } = makeTemp(t);
  assert.deepEqual(readRegisteredProjects(dataDir), { ok: true, projects: [] });
  assert.deepEqual(readRegisteredProjects(''), { ok: true, projects: [] });
  assert.equal(readRegisteredProjects('relative/dir').ok, false);

  const file = path.join(dataDir, 'projects.json');
  const entry = (project, extra = {}) => ({
    project,
    path: path.join(dataDir, project),
    registered_at: '2027-01-02T03:00:00+09:00',
    ...extra,
  });
  fs.writeFileSync(file, JSON.stringify({ projects: [entry('zeta'), entry('alpha')] }), 'utf8');
  assert.deepEqual(readRegisteredProjects(dataDir), { ok: true, projects: ['alpha', 'zeta'] });

  for (const bad of [
    '{not json',
    JSON.stringify({ projects: 'x' }),
    JSON.stringify({ projects: ['demo'] }),
    JSON.stringify({ projects: [entry('Bad Name')] }),
    JSON.stringify({ projects: [entry('demo'), entry('demo')] }),
    JSON.stringify({ projects: [entry('demo', { registered_at: '2027-01-02T03:00:00' })] }),
    JSON.stringify({ projects: [entry('demo', { extra: 1 })] }),
    JSON.stringify({ projects: [entry('demo', { path: '' })] }),
  ]) {
    fs.writeFileSync(file, bad, 'utf8');
    assert.equal(readRegisteredProjects(dataDir).ok, false, bad);
  }
});

// ---------------------------------------------------------------------------
// v0.4.1 wake suppression: control suppression, startup backlog, window
// budget, runtime wake state, and the pause switch.
// ---------------------------------------------------------------------------

test('stop and wait_user are never wake candidates, and only a consumed control suppresses', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'c1', type: 'stop', text: 'stop now' }));
  writeInstruction(dir, instruction({ id: 'w1', type: 'wait_user', text: 'wait for me' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const monitor = new WakeMonitor({
    sessionController: fakeController(() => ({ agent })),
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW,
  });

  // Unclaimed controls are neither wake candidates nor suppression records.
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  assert.equal(steered.length, 0);
  assert.equal(readWakeState(dataDir).state.projects.demo, undefined);

  writeState(dir, { ...validState(), consumed_ids: ['c1'] });
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'control');
  assert.equal(steered.length, 0);
  assert.deepEqual(readWakeState(dataDir).state.projects.demo.control, { id: 'c1', type: 'stop', line: 0 });
});

test('a new normal instruction after a control lifts suppression and wakes again', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'c1', type: 'wait_user', text: 'wait for me' }));
  writeState(dir, { ...validState(), consumed_ids: ['c1'] });
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  let clock = NOW;
  const monitor = new WakeMonitor({
    sessionController: fakeController(() => ({ agent })),
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => clock,
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'control');
  writeInstruction(dir, instruction({ id: 'n1', text: 'new work' }));
  clock += 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 1);
  assert.equal(
    steered[0].content[0].text,
    '[Agent Notify] demo 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。',
  );
  let saved = readWakeState(dataDir).state.projects.demo;
  assert.equal(saved.control, null);
  assert.deepEqual(saved.wakes, [NOW + 1]);

  // A control claimed later suppresses again...
  writeInstruction(dir, instruction({ id: 'c2', type: 'stop', text: 'stop again' }));
  writeState(dir, { ...validState(), consumed_ids: ['c1', 'c2'] });
  clock += 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'control');
  // ...and a claimed normal instruction after it still lifts the control; with
  // nothing unclaimed left, no further wake is sent.
  writeInstruction(dir, instruction({ id: 'n2', text: 'already claimed' }));
  writeState(dir, { ...validState(), consumed_ids: ['c1', 'c2', 'n1', 'n2'] });
  clock += 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  assert.equal(steered.length, 1);
  saved = readWakeState(dataDir).state.projects.demo;
  assert.equal(saved.control, null);
});

test('startup backlog hints once, blocks wakes until cleared, then wakes for new instructions', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'n1' }));
  writeInstruction(dir, instruction({ id: 'n2' }));
  writeInstruction(dir, instruction({ id: 'e1', ts: iso(NOW - 2 * 24 * HOUR), expires_at: iso(NOW - HOUR) }));
  writeInstruction(dir, instruction({ id: 'seen1' }));
  writeInstruction(dir, instruction({ id: 'gone1' }));
  writeState(dir, { ...validState(), seen_ids: ['seen1'], consumed_ids: ['gone1'] });
  const status = { value: 'idle' };
  const { agent, steered } = fakeAgent(status);
  let clock = NOW;
  const monitor = new WakeMonitor({
    sessionController: fakeController(() => ({ agent })),
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => clock,
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
  assert.equal(
    steered[0].content[0].text,
    '[Agent Notify] demo 启动时检测到 2 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。',
  );
  let saved = readWakeState(dataDir).state.projects.demo;
  assert.deepEqual(saved.backlog, { ids: ['n1', 'n2'], hinted: true });
  assert.deepEqual(saved.wakes, [NOW]);

  clock += 5000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'backlog');
  assert.equal(steered.length, 1);

  writeInstruction(dir, instruction({ id: 'n3' }));
  clock += 5000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'backlog');
  assert.equal(steered.length, 1);

  writeState(dir, { ...validState(), seen_ids: ['n1'] });
  clock += 5000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'backlog');
  assert.equal(steered.length, 1);

  writeState(dir, { ...validState(), seen_ids: ['n1', 'n2'] });
  clock += 5000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 2);
  saved = readWakeState(dataDir).state.projects.demo;
  assert.equal(saved.backlog, null);
  assert.deepEqual(saved.wakes, [NOW, clock]);
});

test('a failed startup hint counts toward the wake budget and is retried once after the delay', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'n1' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const controller = fakeController((_id, attempt) => (attempt === 1 ? { error: new Error('sensitive token') } : { agent }));
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'failed');
  assert.equal(steered.length, 0);
  let saved = readWakeState(dataDir).state.projects.demo;
  assert.deepEqual(saved.backlog, { ids: ['n1'], hinted: false });
  assert.deepEqual(saved.wakes, [NOW]);

  clock += COOL_DOWN_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'retry-wait');
  clock = NOW + RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
  assert.equal(
    steered[0].content[0].text,
    '[Agent Notify] demo 启动时检测到 1 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。',
  );
  saved = readWakeState(dataDir).state.projects.demo;
  assert.deepEqual(saved.backlog, { ids: ['n1'], hinted: true });
  assert.deepEqual(saved.wakes, [NOW, NOW + RETRY_DELAY_MS]);

  clock += 10 * RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'backlog');
  assert.equal(steered.length, 1);
  assert.equal(logs.some((line) => line.includes('sensitive token')), false);
});

test('WakeMonitor allows at most three wake attempts per project in ten minutes and prunes the window', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  const { agent, steered } = fakeAgent({ value: 'idle' });
  let clock = NOW;
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: fakeController(() => ({ agent })),
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => clock,
    log: (_level, message) => logs.push(message),
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'none');
  writeInstruction(dir, instruction({ id: 'i1' }));
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  clock = NOW + RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'limit');
  assert.equal(steered.length, 2);

  clock = NOW + 2 * RETRY_DELAY_MS;
  writeInstruction(dir, instruction({ id: 'i2' }));
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 3);
  assert.deepEqual(readWakeState(dataDir).state.projects.demo.wakes, [
    NOW,
    NOW + RETRY_DELAY_MS,
    NOW + 2 * RETRY_DELAY_MS,
  ]);

  writeInstruction(dir, instruction({ id: 'i3' }));
  clock += 1000;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'budget');
  assert.equal(steered.length, 3);
  assert.ok(logs.some((line) => line.includes('10 分钟内唤醒尝试已达 3 次')));

  // The cutoff is exclusive: once the oldest timestamps fall out of the
  // window they are pruned and a wake is allowed again.
  clock = NOW + WAKE_WINDOW_MS + 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 4);
  assert.deepEqual(readWakeState(dataDir).state.projects.demo.wakes, [
    NOW + RETRY_DELAY_MS,
    NOW + 2 * RETRY_DELAY_MS,
    NOW + WAKE_WINDOW_MS + 1,
  ]);
});

test('a fresh monitor honors the persisted wake window and never exceeds three attempts', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'n1' }));
  writeWakeState(dataDir, {
    version: 1,
    projects: { demo: { control: null, backlog: null, wakes: [NOW, NOW + 1000, NOW + 2000] } },
  });
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const controller = fakeController(() => ({ agent }));
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW + 3000,
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'budget');
  assert.equal(steered.length, 0);
  assert.equal(controller.calls.length, 0);
  const saved = readWakeState(dataDir).state.projects.demo;
  assert.deepEqual(saved.wakes, [NOW, NOW + 1000, NOW + 2000]);
  assert.deepEqual(saved.backlog, { ids: ['n1'], hinted: false });
});

test('a corrupt wake-state fails closed without overwriting it, and recovers once fixed', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const controller = fakeController(() => ({ agent }));
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW,
    log: (_level, message) => logs.push(message),
  });
  const file = wakeStatePath(dataDir);
  fs.mkdirSync(path.dirname(file), { recursive: true });

  for (const bad of [
    '{bad',
    JSON.stringify({ version: 2, projects: {} }),
    JSON.stringify({ version: 1, projects: { demo: { backlog: { ids: [], hinted: false } } } }),
  ]) {
    fs.writeFileSync(file, bad, 'utf8');
    assert.equal(await monitor.evaluate(monitor.projects[0]), 'unavailable');
    assert.equal(fs.readFileSync(file, 'utf8'), bad);
    assert.equal(steered.length, 0);
    assert.equal(controller.calls.length, 0);
  }
  assert.ok(logs.some((line) => line.includes('唤醒状态文件')));
  assert.ok(logs.some((line) => line.includes('wake-state.json')));

  // Fixing the file lets the monitor recover without a restart.
  writeWakeState(dataDir, emptyWakeState());
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
});

test('an unreadable wake-state is reported and never overwritten', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const file = wakeStatePath(dataDir);
  fs.mkdirSync(file, { recursive: true });
  const monitor = new WakeMonitor({
    sessionController: fakeController(() => ({ agent })),
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW,
  });

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'unavailable');
  assert.equal(steered.length, 0);
  assert.equal(fs.statSync(file).isDirectory(), true);
});

test('a failed wake-state write aborts the attempt before steering and leaves no temp file', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const controller = fakeController(() => ({ agent }));
  const logs = [];
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW,
    log: (_level, message) => logs.push(message),
  });

  const originalRename = fs.renameSync;
  fs.renameSync = () => {
    throw new Error('disk full');
  };
  try {
    assert.equal(await monitor.evaluate(monitor.projects[0]), 'write-failed');
  } finally {
    fs.renameSync = originalRename;
  }
  assert.equal(steered.length, 0);
  assert.equal(controller.calls.length, 0);
  assert.ok(logs.some((line) => line.includes('写入唤醒状态文件失败')));
  assert.deepEqual(fs.readdirSync(path.dirname(wakeStatePath(dataDir))), []);

  // The failed first evaluation did not count as initialized: once writing
  // works again the startup backlog is still recorded and hinted.
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'hint');
  assert.equal(steered.length, 1);
  assert.deepEqual(readWakeState(dataDir).state.projects.demo.backlog, { ids: ['i1'], hinted: true });
});

test('wake state is validated strictly and written atomically', (t) => {
  const { dataDir } = makeTemp(t);
  const file = wakeStatePath(dataDir);
  assert.equal(file, path.join(dataDir, '.dsh-muse-dispatch', 'wake-state.json'));
  assert.deepEqual(readWakeState(dataDir), { ok: true, state: { version: 1, projects: {} } });

  writeWakeState(dataDir, {
    version: 1,
    projects: {
      demo: {
        control: { id: 'c1', type: 'stop', line: 3 },
        backlog: { ids: ['b2', 'b1'], hinted: true },
        wakes: [NOW, NOW + 1],
      },
    },
  });
  assert.deepEqual(fs.readdirSync(path.dirname(file)), ['wake-state.json']);
  assert.deepEqual(readWakeState(dataDir), {
    ok: true,
    state: {
      version: 1,
      projects: {
        demo: {
          control: { id: 'c1', type: 'stop', line: 3 },
          backlog: { ids: ['b1', 'b2'], hinted: true },
          wakes: [NOW, NOW + 1],
        },
      },
    },
  });

  // Omitted per-project fields default to empty rather than corrupt.
  fs.writeFileSync(file, JSON.stringify({ version: 1, projects: { demo: {} } }), 'utf8');
  assert.deepEqual(readWakeState(dataDir), {
    ok: true,
    state: { version: 1, projects: { demo: { control: null, backlog: null, wakes: [] } } },
  });

  const badStates = [
    [],
    { version: 1, projects: {}, extra: true },
    { version: 2, projects: {} },
    { version: 1, projects: [] },
    { version: 1, projects: { 'Bad Name': {} } },
    { version: 1, projects: { demo: { extra: true } } },
    { version: 1, projects: { demo: { control: { id: '', type: 'stop', line: 0 } } } },
    { version: 1, projects: { demo: { control: { id: 'c', type: 'instruction', line: 0 } } } },
    { version: 1, projects: { demo: { control: { id: 'c', type: 'stop', line: -1 } } } },
    { version: 1, projects: { demo: { control: { id: 'c', type: 'stop', line: 1.5 } } } },
    { version: 1, projects: { demo: { backlog: { ids: [], hinted: false } } } },
    { version: 1, projects: { demo: { backlog: { ids: ['a', 'a'], hinted: false } } } },
    { version: 1, projects: { demo: { backlog: { ids: ['a'], hinted: 'no' } } } },
    { version: 1, projects: { demo: { backlog: { ids: [''], hinted: false } } } },
    { version: 1, projects: { demo: { wakes: [1, 2, 3, 4] } } },
    { version: 1, projects: { demo: { wakes: ['x'] } } },
    { version: 1, projects: { demo: { wakes: [null] } } },
  ];
  for (const bad of badStates) {
    fs.writeFileSync(file, JSON.stringify(bad), 'utf8');
    assert.deepEqual(readWakeState(dataDir), { ok: false, reason: 'wake-state-corrupt' }, JSON.stringify(bad));
  }
  fs.writeFileSync(file, '{not json', 'utf8');
  assert.deepEqual(readWakeState(dataDir), { ok: false, reason: 'wake-state-corrupt' });

  fs.rmSync(file);
  fs.mkdirSync(file);
  assert.deepEqual(readWakeState(dataDir), { ok: false, reason: 'wake-state-unreadable' });
  fs.rmSync(file, { recursive: true });
  writeWakeState(dataDir, emptyWakeState());
  assert.deepEqual(readWakeState(dataDir), { ok: true, state: { version: 1, projects: {} } });
});

test('a paused monitor never polls, steers, or writes wake state', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
  const { agent, steered } = fakeAgent({ value: 'idle' });
  const controller = fakeController(() => ({ agent }));
  const monitor = new WakeMonitor({
    sessionController: controller,
    dataDir,
    projects: [{ project: 'demo', sessionId: 'session-demo' }],
    now: () => NOW,
    paused: true,
  });

  monitor.start();
  assert.equal(monitor.timer, null);
  await monitor.tick();
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'paused');
  assert.equal(controller.calls.length, 0);
  assert.equal(steered.length, 0);
  assert.equal(fs.existsSync(path.join(dataDir, WAKE_STATE_DIR)), false);
});

test('apply pauses without touching state and clears control, backlog, and budget when resumed', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  projectDir('demo');
  const config = Config({ enabled: true, paused: true, dataDir, projects: { demo: { sessionId: 'session-paused' } } });
  const write = Symbol.for('cosmokit.volatile.write');
  const set = (key, value) => config[key][write](value);
  const effects = [];
  const logs = [];
  const listeners = [];
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: {
      info(message) { logs.push(message); },
      warn(message) { logs.push(message); },
    },
    effect(fn) { effects.push(fn); },
    on(event, listener) {
      if (event === 'loader/volatile-update') listeners.push(listener);
      return () => {};
    },
  };
  const fire = (paths) => {
    for (const listener of listeners) listener(paths);
  };

  writeWakeState(dataDir, {
    version: 1,
    projects: {
      demo: {
        control: { id: 'c1', type: 'stop', line: 2 },
        backlog: { ids: ['n1'], hinted: true },
        wakes: [NOW - 1000, NOW - 2000, NOW - 3000],
      },
    },
  });
  const before = fs.readFileSync(wakeStatePath(dataDir), 'utf8');

  apply(ctx, config);
  assert.equal(effects.length, 0);
  assert.equal(fs.readFileSync(wakeStatePath(dataDir), 'utf8'), before);
  assert.ok(logs.some((line) => line.includes('已暂停自动唤醒：不轮询、不唤醒、不计次、不写状态文件')));
  assert.equal(logs.some((line) => line.includes('已启用，监控')), false);

  set('paused', false);
  fire([['paused']]);
  assert.equal(effects.length, 1);
  assert.deepEqual(readWakeState(dataDir).state, { version: 1, projects: {} });
  assert.ok(logs.some((line) => line.includes('已恢复自动唤醒：已清除控制抑制、启动积压与窗口预算')));
  assert.ok(logs.some((line) => line.includes('已启用，监控 1 个项目映射')));
  await new Promise((resolve) => setImmediate(resolve));

  set('paused', true);
  fire([['paused']]);
  assert.ok(logs.some((line) => line.includes('已暂停自动唤醒：不轮询、不唤醒、不计次、不写状态文件')));
  const snapshot = fs.readFileSync(wakeStatePath(dataDir), 'utf8');
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fs.readFileSync(wakeStatePath(dataDir), 'utf8'), snapshot);

  const cleanup = effects[0]();
  assert.equal(typeof cleanup, 'function');
  cleanup();
});

test('apply does not start monitoring when clearing the wake state on resume fails', (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  projectDir('demo');
  fs.writeFileSync(path.join(dataDir, WAKE_STATE_DIR), 'blocker', 'utf8');
  const config = Config({ enabled: true, paused: true, dataDir, projects: { demo: { sessionId: 'session-paused' } } });
  const write = Symbol.for('cosmokit.volatile.write');
  const effects = [];
  const logs = [];
  const listeners = [];
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: {
      info(message) { logs.push(message); },
      warn(message) { logs.push(message); },
    },
    effect(fn) { effects.push(fn); },
    on(event, listener) {
      if (event === 'loader/volatile-update') listeners.push(listener);
      return () => {};
    },
  };

  apply(ctx, config);
  config.paused[write](false);
  for (const listener of listeners) listener([['paused']]);
  assert.equal(effects.length, 0);
  assert.ok(logs.some((line) => line.includes('恢复自动唤醒时清除唤醒状态失败，暂不启动监控')));
  assert.equal(logs.some((line) => line.includes('已启用，监控')), false);
  assert.equal(fs.readFileSync(path.join(dataDir, WAKE_STATE_DIR), 'utf8'), 'blocker');
});

test('the settings page exposes a pause switch next to enable', () => {
  const client = fs.readFileSync(path.join(PACKAGE_DIR, 'client.js'), 'utf8');
  assert.ok(client.includes("path: ['paused']"));
  assert.ok(client.includes('已暂停自动唤醒 — 点击恢复'));
  assert.ok(client.includes('未暂停自动唤醒 — 点击暂停'));
  assert.ok(client.includes('已恢复自动唤醒（已清除抑制、积压与预算）'));
  assert.ok(client.includes("type: 'password'"));
  assert.ok(client.includes('邮件通知（核心 config.json）'));
  assert.ok(client.includes(EMAIL_ROUTE));
  assert.ok(client.includes(EMAIL_TEST_ROUTE));
});

function makeReqRes({ method = 'GET', headers = {}, body, rawBody } = {}) {
  const req = new EventEmitter();
  req.method = method;
  req.url = '/';
  req.headers = {};
  for (const [key, value] of Object.entries(headers)) req.headers[key.toLowerCase()] = value;
  req.destroy = () => {};
  req.resume = () => {};
  const res = {
    statusCode: 0,
    headers: {},
    chunks: [],
    ended: false,
    writeHead(status, values) {
      this.statusCode = status;
      Object.assign(this.headers, values || {});
    },
    setHeader(key, value) {
      this.headers[key.toLowerCase()] = value;
    },
    end(chunk) {
      if (chunk !== undefined) this.chunks.push(String(chunk));
      this.ended = true;
    },
  };
  const payload = rawBody !== undefined ? rawBody : body !== undefined ? JSON.stringify(body) : undefined;
  queueMicrotask(() => {
    if (payload !== undefined) req.emit('data', Buffer.from(payload, 'utf8'));
    req.emit('end');
  });
  return { req, res };
}

async function callHandler(handler, options = {}) {
  const { req, res } = makeReqRes(options);
  await handler(req, res);
  const text = res.chunks.join('');
  let json = null;
  try {
    json = JSON.parse(text);
  } catch {
    // Leave json as null for non-JSON bodies.
  }
  return { status: res.statusCode, headers: res.headers, text, json };
}

function fakeChild() {
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.killed = false;
  child.kill = () => {
    child.killed = true;
  };
  return child;
}

test('resolveCorePaths honors overrides and AGENT_NOTIFY_CONFIG', (t) => {
  const { root } = makeTemp(t);
  const defaults = resolveCorePaths({}, {});
  assert.equal(defaults.ok, true);
  assert.equal(defaults.configPath, path.resolve(PACKAGE_DIR, '..', 'config.json'));
  assert.equal(defaults.scriptPath, path.resolve(PACKAGE_DIR, '..', 'agent_notify.py'));

  const override = path.join(root, 'cfg', 'custom.json');
  const resolved = resolveCorePaths({ coreConfigPath: override }, {});
  assert.equal(resolved.ok, true);
  assert.equal(resolved.configPath, override);
  assert.equal(resolved.scriptPath, path.resolve(PACKAGE_DIR, '..', 'agent_notify.py'));

  const envConfig = path.join(root, 'env.json');
  const fromEnv = resolveCorePaths({}, { AGENT_NOTIFY_CONFIG: envConfig });
  assert.equal(fromEnv.ok, true);
  assert.equal(fromEnv.configPath, envConfig);

  const invalid = resolveCorePaths({ coreConfigPath: 'bad\u0000path' }, {});
  assert.equal(invalid.ok, false);
});

test('readEmailSettings never returns the stored SMTP password', (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };

  const missing = readEmailSettings(config, {});
  assert.equal(missing.ok, true);
  assert.equal(missing.exists, false);
  assert.equal(missing.configured, false);
  assert.equal(missing.passwordSet, false);
  assert.equal(missing.smtpHost, 'smtp.gmail.com');
  assert.equal(missing.smtpPort, 465);
  assert.equal(missing.smtpSecurity, 'ssl');

  fs.writeFileSync(
    configPath,
    JSON.stringify({
      channel: 'email',
      username: 'a@example.com',
      from: 'a@example.com',
      to: ['b@example.com'],
      password: 'Stored-SECRET-Password',
      smtp_host: 'smtp.example.com',
      smtp_port: 587,
      smtp_security: 'starttls',
      data_dir: 'other-data',
    }),
    'utf8',
  );
  const settings = readEmailSettings(config, {});
  assert.equal(settings.ok, true);
  assert.equal(settings.exists, true);
  assert.equal(settings.configured, true);
  assert.equal(settings.passwordSet, true);
  assert.equal(settings.from, 'a@example.com');
  assert.deepEqual(settings.to, ['b@example.com']);
  assert.equal(settings.smtpHost, 'smtp.example.com');
  assert.equal(settings.smtpPort, 587);
  assert.equal(settings.smtpSecurity, 'starttls');
  assert.equal(settings.usernameMatchesFrom, true);
  assert.equal(settings.dataDirMatchesPlugin, false);
  assert.equal('password' in settings, false);
  assert.equal(JSON.stringify(settings).includes('Stored-SECRET-Password'), false);

  fs.writeFileSync(configPath, '{broken', 'utf8');
  const broken = readEmailSettings(config, {});
  assert.equal(broken.ok, false);
  assert.equal(JSON.stringify(broken).includes('Stored-SECRET-Password'), false);

  fs.writeFileSync(configPath, JSON.stringify({ channel: 'sms', password: 'x' }), 'utf8');
  const wrongChannel = readEmailSettings(config, {});
  assert.equal(wrongChannel.ok, false);
  assert.ok(wrongChannel.error.includes('channel'));
});

test('saveEmailSettings creates config.json with defaults and keeps the password write-only', (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  const result = saveEmailSettings(
    config,
    {
      from: 'sender@example.com',
      to: 'one@example.com, two@example.com，ONE@example.com',
      password: 'App-SECRET-Password',
    },
    {},
  );
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(result.passwordSet, true);
  assert.equal(JSON.stringify(result).includes('App-SECRET-Password'), false);
  const saved = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  assert.equal(saved.channel, 'email');
  assert.equal(saved.username, 'sender@example.com');
  assert.equal(saved.from, 'sender@example.com');
  assert.deepEqual(saved.to, ['one@example.com', 'two@example.com']);
  assert.equal(saved.password, 'App-SECRET-Password');
  assert.equal(saved.smtp_host, 'smtp.gmail.com');
  assert.equal(saved.smtp_port, 465);
  assert.equal(saved.smtp_security, 'ssl');
  assert.equal(saved.data_dir, dataDir);
  assert.deepEqual(saved.wake_command, []);
});

test('saveEmailSettings updates an existing config while preserving unknown keys and the stored password', (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  const original = {
    channel: 'email',
    smtp_host: 'smtp.example.com',
    smtp_port: 587,
    smtp_security: 'starttls',
    username: 'old@example.com',
    from: 'old@example.com',
    to: ['old@example.com'],
    password: 'Old-SECRET-Password',
    data_dir: path.join(root, 'core-data'),
    wake_command: ['python', 'wake.py'],
    custom_flag: true,
  };
  fs.writeFileSync(configPath, JSON.stringify(original, null, 2), 'utf8');
  const result = saveEmailSettings(
    config,
    { from: 'new@example.com', to: ['a@example.com', 'b@example.com'] },
    {},
  );
  assert.equal(result.ok, true, JSON.stringify(result));
  const saved = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  assert.equal(saved.password, 'Old-SECRET-Password');
  assert.equal(saved.username, 'new@example.com');
  assert.equal(saved.from, 'new@example.com');
  assert.deepEqual(saved.to, ['a@example.com', 'b@example.com']);
  assert.equal(saved.smtp_host, 'smtp.example.com');
  assert.equal(saved.smtp_port, 587);
  assert.equal(saved.smtp_security, 'starttls');
  assert.equal(saved.data_dir, path.join(root, 'core-data'));
  assert.deepEqual(saved.wake_command, ['python', 'wake.py']);
  assert.equal(saved.custom_flag, true);
  assert.equal(result.passwordSet, true);
  assert.equal(JSON.stringify(result).includes('Old-SECRET-Password'), false);

  const updated = saveEmailSettings(
    config,
    { from: 'new@example.com', to: ['a@example.com'], password: 'New-SECRET-Password' },
    {},
  );
  assert.equal(updated.ok, true, JSON.stringify(updated));
  assert.equal(JSON.parse(fs.readFileSync(configPath, 'utf8')).password, 'New-SECRET-Password');
});

test('saveEmailSettings refuses invalid input and corrupt files without modifying config.json', (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  const cases = [
    [{ from: '', to: ['a@example.com'], password: 'x' }, '发信邮箱'],
    [{ from: 'bad', to: ['a@example.com'], password: 'x' }, '发信邮箱格式不正确'],
    [{ from: 'a@example.com', to: [], password: 'x' }, '请至少填写一个收件邮箱'],
    [{ from: 'a@example.com', to: ['bad'], password: 'x' }, '收件邮箱格式不正确'],
    [{ from: 'a@example.com', to: ['a@example.com'] }, '请填写 SMTP 授权码'],
    [{ from: 'a@example.com', to: ['a@example.com'], password: 'x', smtpPort: 0 }, 'SMTP 端口'],
    [{ from: 'a@example.com', to: ['a@example.com'], password: 'x', smtpPort: 70000 }, 'SMTP 端口'],
    [{ from: 'a@example.com', to: ['a@example.com'], password: 'x', smtpSecurity: 'tls' }, 'SMTP 加密方式'],
    [{ from: 'a@example.com', to: ['a@example.com'], password: 'x', smtpHost: 'bad host' }, 'SMTP 服务器'],
    [{ from: 'a@example.com', to: ['a@example.com'], password: 'bad\npass' }, 'SMTP 授权码'],
  ];
  for (const [input, needle] of cases) {
    const result = saveEmailSettings(config, input, {});
    assert.equal(result.ok, false);
    assert.ok(result.error.includes(needle), result.error);
    assert.equal(fs.existsSync(configPath), false);
  }
  fs.writeFileSync(configPath, '{broken', 'utf8');
  const corrupt = saveEmailSettings(
    config,
    { from: 'a@example.com', to: ['a@example.com'], password: 'x' },
    {},
  );
  assert.equal(corrupt.ok, false);
  assert.ok(corrupt.error.includes('不是合法 JSON'));
  assert.equal(fs.readFileSync(configPath, 'utf8'), '{broken');
  fs.writeFileSync(configPath, JSON.stringify({ channel: 'sms', password: 'x' }), 'utf8');
  const wrongChannel = saveEmailSettings(
    config,
    { from: 'a@example.com', to: ['a@example.com'], password: 'x' },
    {},
  );
  assert.equal(wrongChannel.ok, false);
  assert.ok(wrongChannel.error.includes('channel'));
  assert.equal(JSON.parse(fs.readFileSync(configPath, 'utf8')).channel, 'sms');
  const leftovers = fs.readdirSync(root).filter((name) => name.endsWith('.tmp'));
  assert.deepEqual(leftovers, []);
});

test('the email settings handler serves redacted settings and enforces same-origin JSON POST', async (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  const logs = [];
  const handler = createEmailHandler(config, {
    env: {},
    log: (level, message) => logs.push(`${level}:${message}`),
  });
  const empty = await callHandler(handler, { method: 'GET' });
  assert.equal(empty.status, 200);
  assert.equal(empty.json.ok, true);
  assert.equal(empty.json.exists, false);

  const save = await callHandler(handler, {
    method: 'POST',
    headers: {
      'content-type': 'application/json; charset=utf-8',
      host: '127.0.0.1:56359',
      origin: 'http://127.0.0.1:56359',
    },
    body: {
      from: 'sender@example.com',
      to: 'recv@example.com',
      password: 'App-SECRET-Password',
      smtpHost: 'smtp.example.com',
      smtpPort: '587',
      smtpSecurity: 'starttls',
    },
  });
  assert.equal(save.status, 200, save.text);
  assert.equal(save.json.ok, true);
  assert.equal(save.text.includes('App-SECRET-Password'), false);
  assert.equal(logs.some((line) => line.includes('App-SECRET-Password')), false);
  const saved = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  assert.equal(saved.password, 'App-SECRET-Password');
  assert.equal(saved.smtp_port, 587);

  const read = await callHandler(handler, { method: 'GET' });
  assert.equal(read.status, 200);
  assert.equal(read.json.passwordSet, true);
  assert.equal(read.text.includes('App-SECRET-Password'), false);

  const cross = await callHandler(handler, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      host: '127.0.0.1:56359',
      origin: 'http://evil.example',
    },
    body: { from: 'evil@example.com', to: 'x@example.com', password: 'y' },
  });
  assert.equal(cross.status, 403);
  assert.equal(JSON.parse(fs.readFileSync(configPath, 'utf8')).from, 'sender@example.com');

  const plain = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'text/plain', host: '127.0.0.1:56359' },
    body: { from: 'a@example.com' },
  });
  assert.equal(plain.status, 415);

  const tooBig = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'application/json', host: '127.0.0.1:56359' },
    rawBody: JSON.stringify({ pad: 'x'.repeat(EMAIL_BODY_LIMIT + 10) }),
  });
  assert.equal(tooBig.status, 413);

  const badJson = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'application/json', host: '127.0.0.1:56359' },
    rawBody: '{not json',
  });
  assert.equal(badJson.status, 400);

  const notObject = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'application/json', host: '127.0.0.1:56359' },
    body: ['a'],
  });
  assert.equal(notObject.status, 400);

  const invalid = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'application/json', host: '127.0.0.1:56359' },
    body: { from: 'bad', to: 'a@example.com', password: 'x' },
  });
  assert.equal(invalid.status, 400);
  assert.equal(invalid.json.ok, false);

  const wrongMethod = await callHandler(handler, { method: 'DELETE' });
  assert.equal(wrongMethod.status, 405);
});

test('the email test handler runs the core test-mail command without secrets in argv or env', async (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  fs.writeFileSync(
    configPath,
    JSON.stringify({ channel: 'email', password: 'App-SECRET-Password' }),
    'utf8',
  );
  const spawns = [];
  const child = fakeChild();
  const spawnImpl = (command, args, options) => {
    spawns.push({ command, args, options });
    setImmediate(() => {
      child.stdout.emit(
        'data',
        '测试邮件已发送。收件人：a@example.com；标题：[question] Agent Notify 邮箱配置测试\n',
      );
      child.emit('close', 0, null);
    });
    return child;
  };
  const logs = [];
  const handler = createEmailTestHandler(config, {
    env: { PATH: 'C:\\Python' },
    log: (level, message) => logs.push(`${level}:${message}`),
    spawnImpl,
  });
  const response = await callHandler(handler, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      host: '127.0.0.1:56359',
      origin: 'http://127.0.0.1:56359',
    },
    body: {},
  });
  assert.equal(response.status, 200, response.text);
  assert.equal(response.json.ok, true);
  assert.ok(response.json.message.includes('测试邮件已发送'));
  assert.equal(spawns.length, 1);
  assert.equal(spawns[0].command, 'python');
  assert.deepEqual(spawns[0].args, [
    path.resolve(PACKAGE_DIR, '..', 'agent_notify.py'),
    'test-mail',
  ]);
  assert.equal(spawns[0].options.env.AGENT_NOTIFY_CONFIG, configPath);
  assert.equal(spawns[0].options.env.PYTHONIOENCODING, 'utf-8');
  assert.equal(spawns[0].options.shell, false);
  assert.equal(JSON.stringify(spawns[0]).includes('App-SECRET-Password'), false);
  assert.equal(response.text.includes('App-SECRET-Password'), false);
  assert.ok(logs.includes('info:测试邮件已发送。'));

  const wrong = await callHandler(handler, { method: 'GET' });
  assert.equal(wrong.status, 405);
  const cross = await callHandler(handler, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      host: '127.0.0.1:56359',
      origin: 'http://evil.example',
    },
    body: {},
  });
  assert.equal(cross.status, 403);
  const plain = await callHandler(handler, {
    method: 'POST',
    headers: { 'content-type': 'text/plain', host: '127.0.0.1:56359' },
    body: {},
  });
  assert.equal(plain.status, 415);
  assert.equal(spawns.length, 1);
});

test('runEmailTestSend redacts secrets and reports failures', async (t) => {
  const { root, dataDir } = makeTemp(t);
  const configPath = path.join(root, 'config.json');
  const config = { coreConfigPath: configPath, dataDir };
  const missing = await runEmailTestSend(config, {}, {});
  assert.equal(missing.ok, false);
  assert.ok(missing.error.includes('尚未配置'));

  fs.writeFileSync(
    configPath,
    JSON.stringify({ channel: 'email', password: 'App-SECRET-Password' }),
    'utf8',
  );

  const failedChild = fakeChild();
  const failing = await runEmailTestSend(config, {}, {
    spawnImpl: () => {
      setImmediate(() => {
        failedChild.stderr.emit('data', '登录失败：App-SECRET-Password 被拒绝\n');
        failedChild.emit('close', 1, null);
      });
      return failedChild;
    },
  });
  assert.equal(failing.ok, false);
  assert.ok(failing.error.includes('登录失败'));
  assert.equal(failing.error.includes('App-SECRET-Password'), false);
  assert.ok(failing.error.includes('***'));

  const missingChild = fakeChild();
  const notFound = await runEmailTestSend(config, {}, {
    spawnImpl: () => {
      setImmediate(() => {
        missingChild.emit('error', Object.assign(new Error('spawn python ENOENT'), { code: 'ENOENT' }));
      });
      return missingChild;
    },
  });
  assert.equal(notFound.ok, false);
  assert.ok(notFound.error.includes('找不到 Python 解释器'));

  const slowChild = fakeChild();
  const timedOut = await runEmailTestSend(config, {}, { timeoutMs: 25, spawnImpl: () => slowChild });
  assert.equal(timedOut.ok, false);
  assert.ok(timedOut.error.includes('超时'));
  assert.equal(slowChild.killed, true);
});

test('apply registers the email routes behind authentication', () => {
  const routes = [];
  const config = Config({ enabled: false });
  const ctx = {
    sessionController: fakeController(() => ({ error: new Error('not found') })),
    logger: {
      info() {},
      warn() {},
    },
    effect() {},
    on() {
      return () => {};
    },
    inject(names, callback) {
      const webCtx = {
        effect(fn) {
          const dispose = fn();
          return () => {
            if (typeof dispose === 'function') dispose();
          };
        },
        webServer: {
          register(route) {
            routes.push(route);
            return () => {};
          },
        },
      };
      callback(webCtx);
    },
  };
  apply(ctx, config);
  const email = routes.find((route) => route.path === EMAIL_ROUTE);
  const testRoute = routes.find((route) => route.path === EMAIL_TEST_ROUTE);
  assert.ok(email, 'email route registered');
  assert.ok(testRoute, 'email test route registered');
  assert.equal(email.kind, 'exact');
  assert.equal(email.auth, 'required');
  assert.equal(typeof email.handler, 'function');
  assert.equal(testRoute.kind, 'exact');
  assert.equal(testRoute.auth, 'required');
  assert.equal(typeof testRoute.handler, 'function');
  const projects = routes.find((route) => route.path === '/muse-dispatch/projects');
  assert.ok(projects);
  assert.equal('auth' in projects, false);
});

test('native-tools.json is the single source for native tool metadata', () => {
  const spec = readNativeToolsSpec();
  assert.equal(spec.version, 1);
  assert.deepEqual(spec.tools.map((tool) => tool.name), [...NATIVE_TOOL_NAMES]);
  const notifyParams = nativeToolParameters(spec.tools[0].inputSchema);
  assert.deepEqual(Object.keys(notifyParams), ['task', 'status', 'summary', 'source', 'details', 'risk', 'next', 'project']);
  assert.equal(notifyParams.task.required, true);
  assert.equal(notifyParams.status.required, true);
  assert.equal(notifyParams.summary.required, true);
  assert.equal(notifyParams.source.required, undefined);
  assert.deepEqual(notifyParams.status.enum, ['done', 'blocked', 'failed', 'question']);
  assert.equal('pattern' in notifyParams.project, false);
  const waitParams = nativeToolParameters(spec.tools[1].inputSchema);
  assert.deepEqual(Object.keys(waitParams), ['project', 'timeout_seconds', 'ack_id']);
  assert.equal(waitParams.project.required, true);
  assert.equal(waitParams.timeout_seconds.type, 'integer');
  assert.equal(waitParams.timeout_seconds.default, 20);
  assert.equal(waitParams.timeout_seconds.required, undefined);
  assert.equal('minimum' in waitParams.timeout_seconds, false);
  assert.equal('maximum' in waitParams.timeout_seconds, false);
});

test('buildNativeTools builds both tools with the expected metadata', () => {
  const calls = [];
  const tools = buildNativeTools((options) => {
    calls.push(options);
    return options;
  }, { config: {} });
  assert.deepEqual(tools.map((tool) => tool.name), ['notify', 'wait_instruction']);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].timeoutMs, NATIVE_NOTIFY_TIMEOUT_MS);
  assert.equal(calls[1].timeoutMs, NATIVE_WAIT_MAX_TIMEOUT_MS);
  assert.equal(NATIVE_NOTIFY_TIMEOUT_MS, 120000);
  assert.equal(NATIVE_WAIT_MAX_TIMEOUT_MS, 610000);
  assert.equal(calls[0].host, 'independent');
  assert.equal(calls[0].isConcurrencySafe({ task: 't', status: 'done', summary: 's' }), false);
  assert.equal(calls[1].isConcurrencySafe({ project: 'demo' }), false);
  assert.deepEqual(calls[0].output.schema, { type: 'string' });
  assert.deepEqual(calls[0].output.render({}, 'hello'), [{ type: 'text', text: 'hello' }]);
  assert.deepEqual(calls[1].output.render({}, ''), [{ type: 'text', text: '' }]);
  assert.equal(calls[0].parameters.task.required, true);
  assert.equal(calls[1].parameters.timeout_seconds.default, 20);
});

test('native tools build with the real DSH defineTool', { skip: REAL_DEFINE_TOOL ? false : 'dsh-tools not found' }, async () => {
  const tools = buildNativeTools(REAL_DEFINE_TOOL, { config: {} });
  assert.deepEqual(tools.map((tool) => tool.name), ['notify', 'wait_instruction']);
  assert.equal(tools[0].parameters.type, 'object');
  assert.deepEqual(tools[0].parameters.required, ['task', 'status', 'summary']);
  assert.equal(tools[0].parameters.properties.status.enum.length, 4);
  assert.equal(tools[1].parameters.properties.timeout_seconds.default, 20);
  assert.equal(tools[0].timeoutMs, 120000);
  assert.equal(tools[1].timeoutMs, 610000);
  assert.equal(tools[0].host, 'independent');
  assert.equal(tools[0].isConcurrencySafe({ task: 't', status: 'done', summary: 's' }), false);
  assert.equal(tools[1].isConcurrencySafe({ project: 'demo' }), false);
  await assert.rejects(() => tools[0].execute({ task: 't' }, {}), /invalid arguments/);
  await assert.rejects(() => tools[0].execute({ task: 't', status: 'bogus', summary: 's' }, {}), /invalid arguments/);
  await assert.rejects(() => tools[1].execute({ project: 'demo', timeout_seconds: 1.5 }, {}), /invalid arguments/);
  await assert.rejects(() => tools[1].execute({ project: 'demo', timeout_seconds: -5 }, {}), /不小于 0 的整数/);

  const child = fakeChild();
  let captured;
  const executableTools = buildNativeTools(REAL_DEFINE_TOOL, {
    config: {},
    env: { PATH: 'x' },
    spawnImpl: (command, argv) => {
      captured = { command, argv };
      return child;
    },
  });
  const waiting = executableTools[1].execute({ project: 'demo', timeout_seconds: 0, ack_id: 'ack-1' }, {});
  setImmediate(() => {
    child.stdout.emit('data', 'done');
    child.emit('close', 0, null);
  });
  assert.equal(await waiting, 'done');
  assert.deepEqual(captured.argv.slice(1), ['wait', 'demo', '--timeout=0', '--ack-id=ack-1']);
});

test('runCoreCli runs notify with safe argv, env, and returns stdout', async (t) => {
  const { dataDir, root } = makeTemp(t);
  const child = fakeChild();
  const calls = [];
  const promise = runCoreCli({
    config: { dataDir, coreConfigPath: path.join(root, 'config.json'), pythonPath: 'C:/py/python.exe' },
    args: ['notify', '--task=t1', '--status=done', '--summary=s1', '--details=d1', '--project=demo'],
    timeoutMs: 120000,
    env: { PATH: 'x' },
    spawnImpl: (command, argv, options) => {
      calls.push({ command, argv, options });
      return child;
    },
  });
  setImmediate(() => {
    child.stdout.emit('data', Buffer.from('发送成功\n', 'utf8'));
    child.emit('close', 0, null);
  });
  const stdout = await promise;
  assert.equal(stdout, '发送成功\n');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].command, 'C:/py/python.exe');
  assert.equal(calls[0].argv[0], resolveCorePaths({}, {}).scriptPath);
  assert.deepEqual(calls[0].argv.slice(1), ['notify', '--task=t1', '--status=done', '--summary=s1', '--details=d1', '--project=demo']);
  assert.equal(calls[0].options.shell, false);
  assert.equal(calls[0].options.windowsHide, true);
  assert.deepEqual(calls[0].options.stdio, ['ignore', 'pipe', 'pipe']);
  assert.equal(calls[0].options.env.AGENT_NOTIFY_CONFIG, path.join(root, 'config.json'));
  assert.equal(calls[0].options.env.PYTHONIOENCODING, 'utf-8');
  assert.equal(calls[0].options.env.AGENT_NOTIFY_DATA_DIR, dataDir);
  assert.deepEqual(Object.keys(calls[0].options.env).sort(), ['AGENT_NOTIFY_CONFIG', 'AGENT_NOTIFY_DATA_DIR', 'PATH', 'PYTHONIOENCODING']);
});

test('runCoreCli omits AGENT_NOTIFY_DATA_DIR when dataDir is empty', async () => {
  const child = fakeChild();
  let seenEnv;
  const promise = runCoreCli({
    config: {},
    args: ['wait', 'demo', '--timeout=0'],
    timeoutMs: 10000,
    env: { PATH: 'x' },
    spawnImpl: (_command, _argv, options) => {
      seenEnv = options.env;
      return child;
    },
  });
  setImmediate(() => child.emit('close', 0, null));
  assert.equal(await promise, '');
  assert.equal('AGENT_NOTIFY_DATA_DIR' in seenEnv, false);
  assert.equal(seenEnv.PYTHONIOENCODING, 'utf-8');
});

test('native notify tool forwards only defined fields and returns stdout', async (t) => {
  const { dataDir, root } = makeTemp(t);
  const calls = [];
  const child = fakeChild();
  const tools = buildNativeTools((options) => options, {
    config: { dataDir, coreConfigPath: path.join(root, 'config.json') },
    env: { PATH: 'x' },
    spawnImpl: (command, argv, spawnOptions) => {
      calls.push({ command, argv, spawnOptions });
      return child;
    },
  });
  const notify = tools[0];
  const promise = notify.execute({ task: 'T', status: 'done', summary: 'S', details: 'D', project: 'demo' }, {});
  setImmediate(() => {
    child.stdout.emit('data', 'OK');
    child.emit('close', 0, null);
  });
  assert.equal(await promise, 'OK');
  assert.equal(calls[0].command, 'python');
  assert.deepEqual(calls[0].argv.slice(1), ['notify', '--task=T', '--status=done', '--summary=S', '--details=D', '--project=demo']);
  assert.equal(calls[0].spawnOptions.env.PYTHONIOENCODING, 'utf-8');
});

test('native wait tool maps default, zero, clamped timeouts, ack_id, and hard timeout', async () => {
  const cases = [
    [{ project: 'demo' }, ['wait', 'demo', '--timeout=20'], 20000 + NATIVE_WAIT_MARGIN_MS],
    [{ project: 'demo', timeout_seconds: 0 }, ['wait', 'demo', '--timeout=0'], 0 + NATIVE_WAIT_MARGIN_MS],
    [{ project: 'demo', timeout_seconds: 700 }, ['wait', 'demo', '--timeout=600'], 600000 + NATIVE_WAIT_MARGIN_MS],
    [{ project: 'demo', timeout_seconds: 5, ack_id: 'abc' }, ['wait', 'demo', '--timeout=5', '--ack-id=abc'], 5000 + NATIVE_WAIT_MARGIN_MS],
  ];
  for (const [args, expectedArgs, expectedDelay] of cases) {
    const calls = [];
    const delays = [];
    const child = fakeChild();
    const tools = buildNativeTools((options) => options, {
      config: {},
      env: { PATH: 'x' },
      spawnImpl: (_command, argv) => {
        calls.push(argv);
        return child;
      },
    });
    const wait = tools[1];
    const realSetTimeout = globalThis.setTimeout;
    const realClearTimeout = globalThis.clearTimeout;
    globalThis.setTimeout = (_fn, delay) => {
      delays.push(delay);
      return { fakeTimer: true };
    };
    globalThis.clearTimeout = () => {};
    let promise;
    try {
      promise = wait.execute(args, {});
    } finally {
      globalThis.setTimeout = realSetTimeout;
      globalThis.clearTimeout = realClearTimeout;
    }
    setImmediate(() => child.emit('close', 0, null));
    assert.equal(await promise, '');
    assert.deepEqual(calls[0].slice(1), expectedArgs);
    assert.equal(delays[0], expectedDelay);
  }
  assert.equal(NATIVE_WAIT_DEFAULT_SECONDS, 20);
  assert.equal(NATIVE_WAIT_MAX_SECONDS, 600);
  assert.equal(NATIVE_WAIT_MARGIN_MS, 10000);
  const tools = buildNativeTools((options) => options, { config: {} });
  await assert.rejects(() => tools[1].execute({ project: 'demo', timeout_seconds: -1 }, {}), /不小于 0 的整数/);
});

test('runCoreCli reports stderr tail, missing python, timeout, and abort', async () => {
  const base = { config: {}, args: ['wait', 'demo', '--timeout=0'], timeoutMs: 10000, env: { PATH: 'x' } };

  const child = fakeChild();
  const stderrText = `${'A'.repeat(3000)}${'B'.repeat(3000)}`;
  const failed = runCoreCli({ ...base, spawnImpl: () => child });
  setImmediate(() => {
    child.stderr.emit('data', stderrText);
    child.emit('close', 2, null);
  });
  await assert.rejects(() => failed, (error) => {
    assert.equal(error.message.length, 2000);
    assert.ok(error.message.startsWith('B'));
    assert.equal(error.message.includes('A'), false);
    return true;
  });

  const missing = fakeChild();
  const notFound = runCoreCli({ ...base, spawnImpl: () => missing });
  setImmediate(() => missing.emit('error', Object.assign(new Error('spawn python ENOENT'), { code: 'ENOENT' })));
  await assert.rejects(() => notFound, /找不到 Python 解释器/);

  const slow = fakeChild();
  const timedOut = runCoreCli({ ...base, timeoutMs: 25, spawnImpl: () => slow });
  await assert.rejects(() => timedOut, /超时/);
  assert.equal(slow.killed, true);

  const controller = new AbortController();
  controller.abort();
  let spawned = false;
  await assert.rejects(
    () => runCoreCli({ ...base, signal: controller.signal, spawnImpl: () => { spawned = true; return fakeChild(); } }),
    (error) => error.name === 'AbortError',
  );
  assert.equal(spawned, false);

  const controller2 = new AbortController();
  const running = fakeChild();
  const promise = runCoreCli({ ...base, signal: controller2.signal, spawnImpl: () => running });
  controller2.abort();
  await assert.rejects(() => promise, (error) => error.name === 'AbortError');
  assert.equal(running.killed, true);
  running.emit('close', 0, null);
  await new Promise((resolve) => setImmediate(resolve));
});

test('runCoreCli rejects an oversized command line before spawning', async () => {
  let spawned = false;
  await assert.rejects(
    () => runCoreCli({
      config: {},
      args: ['notify', '--task=t', '--status=done', '--summary=s', `--details=${'x'.repeat(40000)}`],
      timeoutMs: 1000,
      env: { PATH: 'x' },
      spawnImpl: () => {
        spawned = true;
        return fakeChild();
      },
    }),
    /命令参数过长.*缩短 details/,
  );
  assert.equal(spawned, false);
});

test('apply registers native tools only when nativeTools is on and disposes on unload', async () => {
  const registered = [];
  const logs = [];
  let nativeCleanup = null;
  const tools = {
    register(tool) {
      registered.push(tool.name);
      return () => {
        const index = registered.indexOf(tool.name);
        if (index >= 0) registered.splice(index, 1);
      };
    },
    get() { return undefined; },
  };
  const ctx = {
    logger: { info(message) { logs.push(message); }, warn(message) { logs.push(message); } },
    effect() {},
    on() { return () => {}; },
    inject(names, callback) {
      if (!names.includes('tools')) return;
      callback({
        tools,
        effect(fn) {
          nativeCleanup = fn();
          return () => {};
        },
      });
    },
  };
  apply(ctx, Config({ enabled: false, nativeTools: true }), { importTools: async () => ({ defineTool: (options) => options }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered, ['notify', 'wait_instruction']);
  assert.ok(logs.some((line) => line.includes('已注册原生工具')));
  assert.equal(typeof nativeCleanup, 'function');
  nativeCleanup();
  assert.deepEqual(registered, []);
});

test('apply hot-toggles native tools and ignores stale async imports', async () => {
  const registered = [];
  const logs = [];
  const listeners = [];
  let nativeCleanup = null;
  const tools = {
    register(tool) {
      registered.push(tool.name);
      return () => {
        const index = registered.indexOf(tool.name);
        if (index >= 0) registered.splice(index, 1);
      };
    },
    get() { return undefined; },
  };
  const ctx = {
    logger: { info(message) { logs.push(message); }, warn(message) { logs.push(message); } },
    effect() {},
    on(event, listener) {
      if (event === 'loader/volatile-update') listeners.push(listener);
      return () => {};
    },
    inject(names, callback) {
      if (!names.includes('tools')) return;
      callback({ tools, effect(fn) { nativeCleanup = fn(); return () => {}; } });
    },
  };
  const config = Config({ enabled: false, nativeTools: true });
  const write = Symbol.for('cosmokit.volatile.write');
  let resolveImport;
  let importCalls = 0;
  const importTools = () => {
    importCalls += 1;
    if (importCalls === 1) {
      return new Promise((resolve) => {
        resolveImport = resolve;
      });
    }
    return Promise.resolve({ defineTool: (options) => options });
  };
  apply(ctx, config, { importTools });
  assert.deepEqual(registered, []);
  config.nativeTools[write](false);
  for (const listener of listeners) listener([['nativeTools']]);
  resolveImport({ defineTool: (options) => options });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered, []);
  assert.equal(logs.some((line) => line.includes('已注册原生工具')), false);
  config.nativeTools[write](true);
  for (const listener of listeners) listener([['nativeTools']]);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered, ['notify', 'wait_instruction']);
  config.nativeTools[write](false);
  for (const listener of listeners) listener([['nativeTools']]);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered, []);
  if (typeof nativeCleanup === 'function') nativeCleanup();
});

test('apply rolls back a partial native tool registration', async () => {
  const disposed = [];
  const logs = [];
  let attempts = 0;
  const tools = {
    register(tool) {
      attempts += 1;
      if (attempts === 2) throw new Error('duplicate tool name');
      return () => disposed.push(tool.name);
    },
    get() { return undefined; },
  };
  const ctx = {
    logger: { info(message) { logs.push(message); }, warn(message) { logs.push(message); } },
    effect() {},
    on() { return () => {}; },
    inject(names, callback) {
      if (names.includes('tools')) callback({ tools, effect(fn) { fn(); return () => {}; } });
    },
  };
  apply(ctx, Config({ enabled: false, nativeTools: true }), { importTools: async () => ({ defineTool: (options) => options }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(disposed, ['notify']);
  assert.ok(logs.some((line) => line.includes('注册原生工具失败') && line.includes('已跳过原生工具')));
});

test('apply warns about an MCP duplicate and about a missing tools API', async () => {
  const logs = [];
  const registered = [];
  const tools = {
    register(tool) {
      registered.push(tool.name);
      return () => {};
    },
    get(name) {
      return name === 'mcp__agent-notify__notify' ? {} : undefined;
    },
  };
  const ctx = {
    logger: { info(message) { logs.push(message); }, warn(message) { logs.push(message); } },
    effect() {},
    on() { return () => {}; },
    inject(names, callback) {
      if (names.includes('tools')) callback({ tools, effect(fn) { fn(); return () => {}; } });
    },
  };
  apply(ctx, Config({ enabled: false, nativeTools: true }), { importTools: async () => ({ defineTool: (options) => options }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered, ['notify', 'wait_instruction']);
  assert.ok(logs.some((line) => line.includes('检测到 agent-notify MCP 连接器仍在提供同名工具')));

  const logs2 = [];
  const registered2 = [];
  const ctx2 = {
    logger: { info(message) { logs2.push(message); }, warn(message) { logs2.push(message); } },
    effect() {},
    on() { return () => {}; },
    inject(names, callback) {
      if (names.includes('tools')) {
        callback({
          tools: {
            register(tool) {
              registered2.push(tool.name);
              return () => {};
            },
          },
          effect(fn) { fn(); return () => {}; },
        });
      }
    },
  };
  apply(ctx2, Config({ enabled: false, nativeTools: true }), { importTools: async () => ({}) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(registered2, []);
  assert.ok(logs2.some((line) => line.includes('不提供兼容的 tools API')));
});

test('apply does not register native tools when nativeTools is off or tools service is missing', async () => {
  let imported = 0;
  const registered = [];
  const ctx = {
    logger: { info() {}, warn() {} },
    effect() {},
    on() { return () => {}; },
    inject(names, callback) {
      if (names.includes('tools')) {
        callback({
          tools: {
            register(tool) {
              registered.push(tool.name);
              return () => {};
            },
          },
          effect(fn) { fn(); return () => {}; },
        });
      }
    },
  };
  apply(ctx, Config({ enabled: false, nativeTools: false }), {
    importTools: async () => {
      imported += 1;
      return { defineTool: (options) => options };
    },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(imported, 0);
  assert.deepEqual(registered, []);

  let imported2 = 0;
  const ctx2 = {
    logger: { info() {}, warn() {} },
    effect() {},
    on() { return () => {}; },
    inject() {},
  };
  apply(ctx2, Config({ enabled: false, nativeTools: true }), {
    importTools: async () => {
      imported2 += 1;
      return { defineTool: (options) => options };
    },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(imported2, 0);
});
