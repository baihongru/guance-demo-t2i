'use strict';
// Browser acceptance only: observe the real bundled SDK, never a production debug global.
const assert = require('node:assert/strict');
const {inflateSync, gunzipSync} = require('node:zlib');

async function waitFor(check, label, timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await check()) return;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  throw new Error('RUM acceptance timeout: ' + label);
}

function replayText(body, contentType) {
  const boundary = contentType.match(/boundary=(?:"([^"]+)"|([^;]+))/)?.slice(1).find(Boolean);
  assert.ok(boundary, 'replay multipart boundary');
  const start = body.indexOf(Buffer.from('name="segment"'));
  assert.ok(start >= 0, 'replay segment');
  const dataStart = body.indexOf(Buffer.from('\r\n\r\n'), start) + 4;
  const end = body.indexOf(Buffer.from('\r\n--' + boundary), dataStart);
  const data = body.subarray(dataStart, end);
  for (const decode of [inflateSync, gunzipSync]) {
    try { return decode(data).toString(); } catch { /* SDK format may be identity. */ }
  }
  JSON.parse(data.toString());
  return data.toString();
}

function businessEvents(payloads) {
  // Only the fixed, scalar business schema is needed here; never expose arbitrary SDK context.
  const fields = ['action_name', 'session_id', 'funnel_schema', 'flow_id', 'flow_origin', 'flow_started_at_ms', 'attempt_id', 'task_id', 'result', 'attribution', 'occurred_at_ms', 'event_order', 'event_id'];
  return payloads.flatMap(payload => payload.split('\n').filter(line => line.startsWith('action,') && line.includes('action_type=custom ')).map(line => {
    const event = {};
    for (const key of fields) {
      const value = line.match(new RegExp('(?:,| )' + key + '=("(?:[^"\\\\]|\\\\.)*"|[^, ]+)'))?.[1];
      if (value !== undefined) event[key] = value.startsWith('"') ? JSON.parse(value) : /^\d+$/.test(value) ? Number(value) : value;
    }
    return event;
  }));
}

async function setupRum(context, page, base, mode, password, report) {
  assert.ok(['enabled', 'disabled', 'init-failure', 'report-failure', 'live'].includes(mode));
  const expected = JSON.parse(process.env.T2I_RUM_CONFIG);
  const gateway = new URL(expected.site).origin;
  const writes = [], events = [], replays = [], failures = [], states = [], traces = [];
  const sessions = {};
  let moduleUrl, initialized = 0;
  report.rum = {mode, started_at: Date.now(), gateway, sessions, states, requests: writes, traces};
  page.on('console', message => {
    if (message.text().startsWith('[t2i-rum]')) states.push(message.text());
  });
  context.on('request', request => {
    const url = new URL(request.url());
    if (/\/assets\/rumSdk-[^/]+\.js$/.test(url.pathname)) moduleUrl = request.url();
    if (url.origin === new URL(base).origin && url.pathname.startsWith('/api/')) {
      const traceparent = request.headers().traceparent;
      if (traceparent) traces.push({path: url.pathname, method: request.method(), traceparent});
    }
  });
  context.on('response', response => {
    const item = writes.find(x => x.request === response.request());
    if (item) item.status = response.status();
  });
  await context.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    if (url.origin !== new URL(base).origin && request.headers().traceparent) failures.push('trace header sent outside application origin');
    if (url.origin === new URL(base).origin) {
      if (url.pathname === '/rum-config.json') {
        const response = await route.fetch();
        const actual = await response.json();
        assert.deepEqual(actual, expected, 'deployed public runtime configuration');
        assert.match(response.headers()['cache-control'], /no-store/);
        if (mode === 'disabled') actual.enabled = false;
        if (mode === 'init-failure') actual.applicationId = '';
        return route.fulfill({response, json: actual});
      }
      return route.continue();
    }
    if (url.origin !== gateway || !url.pathname.startsWith('/v1/write/rum')) return route.abort();
    const body = request.postDataBuffer();
    const item = {path: url.pathname, method: request.method(), bytes: body?.length || 0, at: Date.now()};
    Object.defineProperty(item, 'request', {value: request}); // never serialize headers/token/body
    writes.push(item);
    if (body?.length) {
      try {
        const text = url.pathname.includes('/replay') ? replayText(body, request.headers()['content-type'] || '') : body.toString();
        assert.ok(!text.includes(password), 'password leaked into telemetry');
        assert.ok(!text.includes('private-rum-input-'), 'user prompt leaked into telemetry');
        assert.ok(!text.includes('batch response check'), 'history prompt leaked into telemetry');
        if (url.pathname.includes('/replay')) replays.push(JSON.parse(text));
        else events.push(text);
      } catch (error) { failures.push(error.message); }
    }
    if (mode === 'live') return route.continue();
    if (mode === 'report-failure') { item.aborted = true; return route.abort('failed'); }
    item.intercepted = true;
    return route.fulfill({status: 200, headers: {'Access-Control-Allow-Origin': new URL(base).origin}, body: '{}'});
  });

  async function snapshot() {
    return page.evaluate(async url => {
      const {datafluxRum: sdk} = await import(url);
      return {context: sdk.getInternalContext(), user: sdk.getUser(), recording: sdk.isRecording(), config: sdk.getInitConfiguration()};
    }, moduleUrl);
  }
  return {
    async ready() {
      const state = mode === 'disabled' ? 'disabled' : mode === 'init-failure' ? 'initialization-failed' : 'initialized';
      await waitFor(() => states.filter(x => x.includes('] ' + state)).length > initialized, state);
      initialized++;
      if (mode === 'disabled') { assert.equal(moduleUrl, undefined); return; }
      if (mode === 'init-failure') return;
      const data = await snapshot();
      assert.equal(data.config.traceType, 'w3c_traceparent');
      assert.equal(data.config.defaultPrivacyLevel, 'mask');
      assert.equal(data.config.sessionSampleRate, 100);
      assert.equal(data.config.sessionReplaySampleRate, 100);
      await waitFor(async () => (await snapshot()).recording, 'session replay recording');
      if (!sessions.anonymous) sessions.anonymous = data.context.session.id;
    },
    async identity(phase, username) {
      if (['disabled', 'init-failure'].includes(mode)) return;
      const data = await snapshot();
      assert.deepEqual(data.user, username ? {id: username} : {});
      sessions[phase] = data.context.session.id;
      if (phase === 'login') assert.notEqual(sessions.login, sessions.anonymous);
      if (phase === 'restore') assert.equal(sessions.restore, sessions.login);
      if (phase === 'logout') assert.notEqual(sessions.logout, sessions.restore);
    },
    async rotate() {
      if (['disabled', 'init-failure'].includes(mode)) return;
      await page.evaluate(async url => { const {datafluxRum: sdk} = await import(url); sdk.startSession(); }, moduleUrl);
      sessions.before_download = (await snapshot()).context.session.id;
      assert.notEqual(sessions.before_download, sessions.restore);
    },
    async finish() {
      if (['disabled', 'init-failure'].includes(mode)) {
        assert.equal(writes.length, 0); assert.equal(traces.length, 0);
      } else {
        // Real SDK lifecycle flush: hiding the document triggers bounded transport flush.
        await page.goto('about:blank');
        await waitFor(() => events.length && replays.length, 'RUM events and replay uploads', 35000);
        const counts = {};
        for (const payload of events) {
          const kinds = payload.startsWith('[') ? JSON.parse(payload).map(x => x.measurement) : payload.split('\n').map(line => line.match(/^([a-z_]+),/)?.[1]);
          for (const kind of kinds.filter(Boolean)) counts[kind] = (counts[kind] || 0) + 1;
        }
        report.rum.event_counts = counts;
        // Failed transport may discard later batches under SDK backpressure. Its
        // contract here is business continuity and actual failed send attempts.
        const required = mode === 'report-failure' ? ['view'] : ['view', 'resource', 'action'];
        for (const kind of required) assert.ok(counts[kind] > 0, 'missing event ' + kind);
        if (mode === 'report-failure') assert.ok(writes.every(x => x.aborted && !x.status));
        assert.ok(traces.some(x => x.path === '/api/tasks' && x.method === 'POST'));
        for (const item of traces) assert.match(item.traceparent, /^00-[a-f0-9]{32}-[a-f0-9]{16}-01$/);
        if (mode === 'live') await waitFor(() => writes.some(x => x.path.includes('/replay') && x.status >= 200 && x.status < 300) && writes.some(x => !x.path.includes('/replay') && x.status >= 200 && x.status < 300), 'successful intake HTTP responses');
        report.rum.events = events.map(text => { try { return JSON.parse(text); } catch { return text; } });
        const business = businessEvents(events);
        report.rum.business_events = business;
        if (mode !== 'report-failure') {
          const names = ['login_success', 'prompt_ready', 'generation_requested', 'generation_finished', 'image_download_requested'];
          assert.ok(business.every(x => names.includes(x.action_name)));
          const unique = [...new Map(business.map(x => [x.event_id, x])).values()];
          const finished = unique.find(x => x.action_name === 'generation_finished' && x.task_id === report.task_id);
          assert.ok(finished, 'accepted task terminal event');
          const chain = names.map(name => unique.filter(x => x.action_name === name && x.flow_id === finished.flow_id &&
            (name === 'login_success' || x.attempt_id === finished.attempt_id)));
          for (const events of chain) assert.equal(events.length, 1, 'one event per flow/attempt stage despite refresh/repeated actions');
          const steps = chain.map(events => events[0]);
          assert.equal(steps[3].result, 'success');
          assert.equal(steps[4].task_id, report.task_id);
          assert.equal(steps[4].attribution, 'current_attempt');
          assert.equal(steps[0].session_id, sessions.login);
          assert.equal(steps[4].session_id, sessions.before_download);
          for (let i = 1; i < steps.length; i++) {
            assert.ok(steps[i].event_order > steps[i - 1].event_order);
            assert.ok(steps[i].occurred_at_ms >= steps[i - 1].occurred_at_ms);
          }
          assert.equal(unique.filter(x => x.action_name === 'login_success').length, 2, 'restore is not another login');
          report.rum.funnel = {flow_id: finished.flow_id, attempt_id: finished.attempt_id, task_id: report.task_id, ordered_steps: steps, cross_session_verified: true};
          if (process.env.T2I_TEST_FIXTURE === '1') {
            const history = unique.filter(x => x.attribution === 'history');
            assert.equal(history.length, 1); assert.equal(history[0].attempt_id, undefined);
          }
        }
        report.rum.replay_segments = replays.length;
        report.rum.replay_record_count = replays.reduce((sum, x) => sum + (x.records?.length || 0), 0);
        assert.ok(report.rum.replay_record_count > 0, 'replay contains actual records');
      }
      assert.deepEqual(failures, []);
      report.rum.privacy_checked = !['disabled', 'init-failure'].includes(mode);
      report.rum.finished_at = Date.now();
      report.rum.browser_checks_passed = true;
      report.rum.collector_received = 'not verified by browser; requires backend query';
    },
  };
}
module.exports = {setupRum, businessEvents};
