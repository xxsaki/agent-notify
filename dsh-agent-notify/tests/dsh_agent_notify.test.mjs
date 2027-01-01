import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  buildWakeMessage,
  collectUnclaimed,
  COOL_DOWN_MS,
  MAX_WAKE_ATTEMPTS,
  normalizeConfig,
  readClaimState,
  RETRY_DELAY_MS,
  WakeMonitor,
  apply,
} from '../index.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PACKAGE_DIR = path.resolve(HERE, '..');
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
  assert.deepEqual(result.projects, []);
  assert.equal(logs.length, 1);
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
      'i-stop',
      'i-unexpired-default',
      'i-wait_user',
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

test('a wake message has an id, uses the project name only, and never contains instruction text', () => {
  const message = buildWakeMessage('demo');
  assert.match(message.id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(message.role, 'user');
  assert.equal(message.source.kind, 'user');
  assert.equal(Object.isFrozen(message), true);
  assert.equal(Object.isFrozen(message.content), true);
  assert.equal(Object.isFrozen(message.content[0]), true);
  const text = message.content[0].text;
  assert.ok(text.includes('demo'));
  assert.ok(text.includes('wait_instruction'));
  assert.ok(text.includes('timeout_seconds'));
  assert.ok(text.includes('ack_id'));
  assert.notEqual(buildWakeMessage('demo').id, message.id);
});

test('WakeMonitor wakes an idle mapped session, cools down, retries once, then stops', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1', text: 'TOP SECRET INSTRUCTION BODY' }));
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
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 1);
  assert.equal(monitor.states.get('demo').attempts, 1);
  assert.equal(logs.filter((line) => line.includes('running')).length, 1);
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
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 1);
  assert.equal(monitor.states.get('demo').attempts, 2);
  assert.equal(logs.some((line) => line.includes('sensitive thrown token')), false);
});

test('WakeMonitor resets attempts and cooldown when the unclaimed instruction set changes', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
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

  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(monitor.states.get('demo').attempts, 1);
  clock = NOW + 2 * RETRY_DELAY_MS;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(monitor.states.get('demo').attempts, 2);
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'limit');

  writeInstruction(dir, instruction({ id: 'i2' }));
  clock += 1;
  assert.equal(await monitor.evaluate(monitor.projects[0]), 'injected');
  assert.equal(steered.length, 3);
  assert.equal(monitor.states.get('demo').attempts, 1);
});

test('WakeMonitor clears the active batch once the instruction is claimed', async (t) => {
  const { dataDir, projectDir } = makeTemp(t);
  const dir = projectDir();
  writeInstruction(dir, instruction({ id: 'i1' }));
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

test('package manifest exports localized metadata, the icon, the patch, and no dependencies', () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'package.json'), 'utf8'));
  assert.equal(pkg.name, 'dsh-agent-notify');
  assert.equal(pkg.version, '0.4.0');
  assert.equal(pkg.private, true);
  assert.equal(pkg.type, 'module');
  assert.equal(pkg.exports['.'], './index.js');
  assert.equal(pkg.exports['./locale/*.json'], './locale/*.json');
  assert.equal(pkg.exports['./icon'], './icon.svg');
  assert.equal(pkg.exports['./package.json'], './package.json');
  assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml');
  assert.equal(pkg.dependencies, undefined);
  assert.equal(pkg.optionalDependencies, undefined);
  assert.equal(pkg.peerDependencies, undefined);
  assert.equal(pkg.scripts, undefined);
  for (const file of ['index.js', 'cordis.patch.yml', 'locale/*.json', 'icon.svg', 'README.md']) {
    assert.ok(pkg.files.includes(file), `files must include ${file}`);
  }
  for (const locale of ['en', 'zh']) {
    const meta = JSON.parse(fs.readFileSync(path.join(PACKAGE_DIR, 'locale', `${locale}.json`), 'utf8')).meta;
    assert.equal(typeof meta.title, 'string');
    assert.equal(typeof meta.description, 'string');
    assert.ok(meta.title.length > 0);
    assert.ok(meta.description.length > 0);
  }
  const icon = fs.readFileSync(path.join(PACKAGE_DIR, 'icon.svg'));
  assert.ok(icon.length > 0 && icon.length <= 256 * 1024);
  assert.match(icon.toString('utf8'), /^<svg[\s>]/);
  const patch = fs.readFileSync(path.join(PACKAGE_DIR, 'cordis.patch.yml'), 'utf8');
  assert.ok(patch.includes('id: agent-notify-wake'));
  assert.ok(patch.includes("name: 'dsh-agent-notify'"));
  assert.ok(patch.includes('enabled: false'));
  const source = fs.readFileSync(path.join(PACKAGE_DIR, 'index.js'), 'utf8');
  assert.equal(source.includes('config.json'), false);
});
