// Optional application-level integration. No SDK code is loaded on the business path.
import { createFunnel } from './rumFunnel.js';
export const rumKey = Symbol('rum');
export const noRum = Object.freeze({ identify() {}, prompt() {}, requested() {}, accepted() {}, observed() {}, download() {} });

export function createRum({
  loadConfig = async () => {
    const response = await fetch('/rum-config.json', { cache: 'no-store', credentials: 'omit', signal: AbortSignal.timeout(5000) });
    if (!response.ok) throw new Error('Public RUM configuration unavailable');
    return response.json();
  },
  loadSdk = () => import('./rumSdk.js'),
  origin = globalThis.location?.origin,
  report = (state, code = '') => console.info('[t2i-rum]', state, code),
  attribution = {},
} = {}) {
  let started, sdk, ready = false, user = '', rotate = false;
  let pending = [], pendingTimer, off = false;
  const deadline = Date.now() + 5000;
  const notify = (...args) => { try { report(...args); } catch { /* diagnostics are optional too */ } };
  const safely = operation => {
    try { return operation(); } catch { notify('operation-failed'); }
  };
  function discard() { pending = []; clearTimeout(pendingTimer); pendingTimer = undefined; }
  function emit(name, context) {
    if (off) return;
    if (ready) { safely(() => sdk.addAction(name, context)); return; }
    if (Date.now() >= deadline || pending.length >= 32) return;
    pending.push([name, context]);
    if (!pendingTimer) {
      pendingTimer = setTimeout(discard, Math.max(0, deadline - Date.now()));
      pendingTimer.unref?.();
    }
  }
  const funnel = createFunnel({ ...attribution, emit, warn: notify });
  function applyIdentity() {
    if (user) sdk.setUser({ id: user });
    else sdk.clearUser();
    if (ready && rotate) { sdk.startSession(); rotate = false; }
  }
  return {
    identify(name, newSession = false) {
      user = name || ''; rotate = rotate || newSession;
      if (newSession || !name) discard();
      if (ready) safely(applyIdentity);
      safely(() => name ? funnel.begin(newSession) : funnel.end());
    },
    ...Object.fromEntries(['prompt', 'requested', 'accepted', 'observed', 'download'].map(method =>
      [method, (...args) => safely(() => funnel[method](...args))])),
    start(app) {
      if (started) return started;
      started = (async () => {
        try {
          const config = await loadConfig();
          if (config.enabled !== true) { off = true; discard(); notify('disabled'); return; }
          let timer;
          const module = await Promise.race([
            loadSdk(),
            new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('SDK load timeout')), 5000); }),
          ]).finally(() => clearTimeout(timer));
          sdk = module.datafluxRum;
          applyIdentity();
          const { enabled, ...options } = config;
          sdk.init({
            ...options,
            // This application has no router; retain the SDK's automatic View.
            plugins: [module.vuePlugin({ app })],
            allowedTracingUrls: [url => {
              try { const target = new URL(url, origin); return target.origin === origin && target.pathname.startsWith('/api/'); }
              catch { return false; }
            }],
            defaultPrivacyLevel: 'mask',
            enablePrivacyForActionName: true,
            storeContextsToLocal: false,
            remoteConfiguration: false,
            compressIntakeRequests: false,
            replayCanvasEnabled: false,
            onInitSuccess() {
              ready = true;
              off = false;
              safely(applyIdentity);
              const buffered = pending; discard();
              for (const [name, context] of buffered) if (Date.now() - context.occurred_at_ms < 5000) emit(name, context);
              if (options.sessionReplaySampleRate > 0) safely(() => sdk.startSessionReplayRecording());
              notify('initialized');
            },
            onInitError(error) { off = true; discard(); notify('initialization-failed', error.code); },
          });
        } catch { off = true; discard(); notify('unavailable'); }
      })();
      return started;
    },
  };
}
