import test from 'node:test';
import assert from 'node:assert/strict';
import { createRum } from '../src/rum.js';

function harness(options = {}) {
  const calls = [], states = [];
  let settings;
  const sdk = {
    init(value) { settings = value; calls.push('init'); value.onInitSuccess(); },
    setUser(value) { calls.push(['user', value]); },
    clearUser() { calls.push('clear'); },
    startSession() { calls.push('session'); },
    addAction(name, context) { calls.push({name, context}); },
    startSessionReplayRecording() { calls.push('replay'); },
  };
  const rum = createRum({
    loadConfig: async () => ({ enabled: true, sessionSampleRate: 100, sessionReplaySampleRate: 100, traceType: 'w3c_traceparent' }),
    loadSdk: async () => ({ datafluxRum: sdk, vuePlugin: ({ app }) => ({ name: 'vue', app }) }),
    origin: 'https://studio.test', report: (...args) => states.push(args), ...options,
  });
  return { rum, sdk, calls, states, get settings() { return settings; } };
}

test('disabled RUM never loads or initializes the SDK', async () => {
  const h = harness({ loadConfig: async () => ({ enabled: false }), loadSdk: () => { throw new Error('must not load'); } });
  h.rum.identify('demo', true); await h.rum.start({});
  assert.deepEqual(h.calls, []); assert.deepEqual(h.states, [['disabled']]);
});

test('load failures, throwing init and optional identity operations do not reject the business caller', async () => {
  for (const options of [
    { loadConfig: async () => { throw new Error('offline'); } },
    { loadSdk: async () => { throw new Error('chunk unavailable'); } },
  ]) {
    const h = harness(options); await h.rum.start({}); h.rum.identify('demo', true);
    assert.deepEqual(h.states, [['unavailable']]);
  }
  const h = harness(); h.sdk.init = () => { throw new Error('SDK init failed'); };
  await h.rum.start({}); assert.deepEqual(h.states, [['unavailable']]);
  const active = harness(); await active.rum.start({});
  active.sdk.setUser = () => { throw new Error('optional failure'); };
  assert.doesNotThrow(() => active.rum.identify('demo', true));
});

test('single initialization uses latest identity after delayed loading, with explicit session boundaries', async () => {
  let resolve;
  const h = harness({ loadConfig: () => new Promise(r => { resolve = r; }) });
  const first = h.rum.start({}); assert.equal(h.rum.start({}), first);
  h.rum.identify('old', true); h.rum.identify('', true); h.rum.identify('current', true);
  resolve({ enabled: true, sessionSampleRate: 100, sessionReplaySampleRate: 100 }); await first;
  assert.equal(h.calls.filter(x => x === 'init').length, 1);
  assert.ok(!JSON.stringify(h.calls).includes('old'));
  assert.deepEqual(h.calls.filter(Array.isArray), [['user', { id: 'current' }], ['user', { id: 'current' }]]);
  assert.equal(h.calls.filter(x => x === 'session').length, 1);
  h.rum.identify('current'); // /api/me restore must preserve the existing session.
  assert.equal(h.calls.filter(x => x === 'session').length, 1);
  h.rum.identify('', true); assert.deepEqual(h.calls.slice(-2), ['clear', 'session']);
});

test('only same-origin API receives trace headers; privacy remains mandatory; zero replay is honored', async () => {
  const h = harness({ loadConfig: async () => ({ enabled: true, sessionSampleRate: 0, sessionReplaySampleRate: 0 }) });
  await h.rum.start({});
  const matches = h.settings.allowedTracingUrls[0];
  assert.equal(matches('https://studio.test/api/tasks'), true);
  for (const url of ['https://studio.test.evil/api/tasks', 'https://other.test/api/tasks', 'https://studio.test/assets/a.js', 'https://studio.test/api-other']) assert.equal(matches(url), false);
  assert.equal(h.settings.sessionSampleRate, 0);
  assert.equal(h.settings.defaultPrivacyLevel, 'mask');
  assert.equal(h.settings.enablePrivacyForActionName, true);
  assert.equal(h.settings.storeContextsToLocal, false);
  assert.equal(h.settings.remoteConfiguration, false);
  assert.ok(!h.calls.includes('replay'));
});

test('switching identity while initialization is pending renews the bounded queue expiry', async t => {
  let now = 100000;
  const timers = new Set();
  t.mock.method(Date, 'now', () => now);
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => {
    const timer = { callback, at: now + delay, unref() {} }; timers.add(timer); return timer;
  });
  t.mock.method(globalThis, 'clearTimeout', timer => timers.delete(timer));
  const h = harness();
  h.sdk.init = () => {}; // SDK never reports success or failure; business must remain usable.
  await h.rum.start({});
  h.rum.identify('old', true); assert.equal(timers.size, 1);
  h.rum.identify('', true); assert.equal(timers.size, 0);
  now += 1000;
  h.rum.identify('new', true); h.rum.prompt(true);
  assert.equal(timers.size, 1, 'new flow still has an expiry after old timer cancellation');
  const timer = [...timers][0];
  assert.equal(timer.at, 105000, 'identity changes do not extend the startup retention limit');
  now = timer.at; timer.callback();
  assert.equal(timers.size, 0);
  h.rum.requested(); assert.equal(timers.size, 0, 'expired initialization cannot retain new events');
  assert.equal(h.calls.filter(call => call?.name).length, 0);
});
