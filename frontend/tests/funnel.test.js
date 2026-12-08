import test from 'node:test';
import assert from 'node:assert/strict';
import { createFunnel, FLOW_STORAGE_KEY } from '../src/rumFunnel.js';
import { createRum } from '../src/rum.js';
import { validPrompt } from '../src/prompt.js';

function harness() {
  const data = new Map(), events = [];
  let sequence = 0;
  const options = { storage: () => ({ getItem: key => data.get(key), setItem: (k, v) => data.set(k, v), removeItem: k => data.delete(k) }),
    id: () => `id_${++sequence}`, now: () => 1000 + sequence, emit: (name, context) => events.push({ name, ...context }) };
  return { data, events, options, funnel: createFunnel(options) };
}
const done = id => ({ task_id: id, status: 'succeeded', image_url: '/image.png', prompt: 'never collect', token: 'secret' });

test('editing and repeated observations deduplicate; reload retains the task and flow across RUM sessions', () => {
  const h = harness(); h.funnel.begin(true);
  h.funnel.prompt(false); h.funnel.prompt(true); h.funnel.prompt(false); h.funnel.prompt(true);
  const ticket = h.funnel.requested(); h.funnel.accepted(ticket, 'task_1');
  const restored = createFunnel(h.options); restored.begin(false);
  restored.observed({ task_id: 'task_1', status: 'running' });
  restored.observed(done('task_1')); restored.observed(done('task_1'));
  restored.download(done('task_1')); restored.download(done('task_1'));
  assert.deepEqual(h.events.map(x => x.name), ['login_success', 'prompt_ready', 'generation_requested', 'generation_finished', 'image_download_requested']);
  assert.equal(new Set(h.events.map(x => x.flow_id)).size, 1);
  assert.equal(new Set(h.events.slice(1).map(x => x.attempt_id)).size, 1);
  assert.equal(h.events[3].task_id, 'task_1'); assert.equal(h.events[4].task_id, 'task_1');
  assert.equal(h.events[3].result, 'success');
  assert.ok(!JSON.stringify([...h.events, ...h.data.values()]).match(/never collect|secret|image.png/));
});

test('uncertain submission never becomes failure; retries and multiple generations have different attempts', () => {
  const h = harness(); h.funnel.begin(true);
  const uncertain = h.funnel.requested(); // No response: server may have created a task.
  h.funnel.observed(done('unknown')); h.funnel.download(done('unknown'));
  const retry = h.funnel.requested(); h.funnel.accepted(retry, 'retry');
  h.funnel.observed({ task_id: 'retry', status: 'failed' }); h.funnel.observed(done('retry'));
  const next = h.funnel.requested(); h.funnel.accepted(next, 'next'); h.funnel.observed(done('next'));
  assert.equal(new Set([uncertain.attempt, retry.attempt, next.attempt]).size, 3);
  assert.deepEqual(h.events.filter(x => x.name === 'generation_finished').map(x => x.result), ['failed', 'success']);
  const historic = h.events.find(x => x.attribution === 'history');
  assert.equal(historic.attempt_id, undefined); assert.equal(historic.task_id, 'unknown');
});

test('logout ends attribution; restored sessions do not invent login, and old responses cannot bind to a new flow', () => {
  const h = harness(); h.funnel.begin(true); const old = h.funnel.requested();
  h.funnel.end(); assert.ok(!h.data.has(FLOW_STORAGE_KEY));
  h.funnel.begin(true); h.funnel.accepted(old, 'old_task'); h.funnel.download(done('old_task'));
  assert.equal(h.events.at(-1).attribution, 'history');
  h.funnel.end(); h.funnel.begin(false); h.funnel.prompt(true);
  assert.equal(h.events.at(-1).flow_origin, 'restored');
  assert.equal(h.events.filter(x => x.name === 'login_success').length, 2);
});

test('bounded attribution stops tracking new attempts instead of evicting dedupe state or blocking business', () => {
  const h = harness(); h.funnel.begin(true);
  for (let i = 0; i < 150; i++) h.funnel.requested();
  assert.equal(h.events.filter(x => x.name === 'generation_requested').length, 128);
  assert.equal(h.funnel.requested(), undefined);
  assert.ok(h.data.get(FLOW_STORAGE_KEY).length < 65536);
});

test('prompt readiness matches trimmed Unicode code points, including non-BMP and Go whitespace', () => {
  for (const text of ['', '  a  ', 'ab', ' '.repeat(5), '\u0085ab\u0085', 'a'.repeat(501)]) assert.equal(validPrompt(text), false);
  for (const text of [' abc ', '😀😀😀', '😀'.repeat(500), '\uFEFFab', '\u0085abc\u0085']) assert.equal(validPrompt(text), true);
});

test('delayed SDK drains business events after identity and session rotation; failures cannot escape', async () => {
  const h = harness(), calls = []; let resolve;
  const sdk = { init: config => config.onInitSuccess(), setUser() { calls.push('user'); }, clearUser() {}, startSession() { calls.push('session'); },
    addAction: (name, context) => calls.push({ name, context }) };
  const rum = createRum({ attribution: { ...h.options, now: Date.now }, report() {}, loadConfig: () => new Promise(r => resolve = r),
    loadSdk: async () => ({ datafluxRum: sdk, vuePlugin() {} }) });
  const start = rum.start({}); rum.identify('demo', true); rum.prompt(true); rum.requested();
  resolve({ enabled: true }); await start;
  assert.deepEqual(calls.slice(0, 3), ['user', 'user', 'session']);
  assert.deepEqual(calls.slice(3).map(x => x.name), ['login_success', 'prompt_ready', 'generation_requested']);
  const active = createRum({ attribution: h.options, report() { throw Error('logger'); }, loadConfig: async () => ({ enabled: true }),
    loadSdk: async () => ({ datafluxRum: { ...sdk, addAction() { throw Error('offline'); } }, vuePlugin() {} }) });
  await active.start({});
  assert.doesNotThrow(() => { active.identify('demo', true); active.prompt(true); const ticket = active.requested(); active.accepted(ticket, 'x'); active.observed(done('x')); active.download(done('x')); });
});

test('startup buffer is bounded, discards obsolete flow, and disabled RUM never calls addAction', async () => {
  for (const enabled of [true, false]) {
    const h = harness(), calls = []; let resolve;
    const rum = createRum({ attribution: { ...h.options, now: Date.now }, report() {}, loadConfig: () => new Promise(r => resolve = r),
      loadSdk: async () => ({ datafluxRum: { init: c => c.onInitSuccess(), clearUser() {}, setUser() {}, startSession() {}, addAction: (name, context) => calls.push({ name, context }) }, vuePlugin() {} }) });
    const start = rum.start({}); rum.identify('old', true); rum.prompt(true); rum.identify('', true); rum.identify('new', true);
    for (let i = 0; i < 50; i++) rum.requested();
    resolve({ enabled }); await start;
    assert.equal(calls.length, enabled ? 32 : 0);
    if (enabled) { assert.equal(calls[0].name, 'login_success'); assert.ok(calls.every(x => x.context.flow_id === calls[0].context.flow_id)); }
  }
});

test('blocked storage and corrupt stored state degrade safely without storing inputs', () => {
  const h = harness(); const warnings = [];
  const funnel = createFunnel({ ...h.options, storage: () => { throw Error('blocked'); }, warn: message => warnings.push(message) });
  assert.doesNotThrow(() => { funnel.begin(false); funnel.prompt(true); funnel.requested(); });
  assert.equal(warnings.length, 1);
  h.data.set(FLOW_STORAGE_KEY, '{broken'); h.funnel.begin(false); h.funnel.prompt(true);
  assert.equal(h.events.at(-1).flow_origin, 'restored');
});
