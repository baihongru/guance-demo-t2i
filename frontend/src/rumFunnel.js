// Business attribution belongs to the optional RUM adapter, never to API payloads.
export const FLOW_STORAGE_KEY = 't2i.rum.flow.v1';
const LIMIT = 128;
const validID = value => typeof value === 'string' && /^[a-zA-Z0-9_-]{1,80}$/.test(value);
const randomID = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');

export function createFunnel({ emit, storage = () => globalThis.sessionStorage, now = Date.now, id = randomID, warn = () => {} }) {
  let flow, storageFailed = false;
  function storageCall(operation) {
    try { return operation(storage()); }
    catch { if (!storageFailed) { storageFailed = true; warn('attribution-storage-unavailable'); } }
  }
  function save() { storageCall(s => flow ? s?.setItem(FLOW_STORAGE_KEY, JSON.stringify(flow)) : s?.removeItem(FLOW_STORAGE_KEY)); }
  function restore() {
    const raw = storageCall(s => s?.getItem(FLOW_STORAGE_KEY));
    if (!raw || raw.length > 65536) return;
    try {
      const value = JSON.parse(raw);
      if (value.schema !== 1 || !validID(value.id) || !Number.isSafeInteger(value.started) || !Number.isSafeInteger(value.order)
        || !['login', 'restored'].includes(value.origin) || !Array.isArray(value.attempts) || value.attempts.length > LIMIT
        || !Array.isArray(value.downloads) || value.downloads.length > LIMIT || !value.downloads.every(validID)) return;
      if (!value.attempts.every(a => validID(a.id) && typeof a.requested === 'boolean' && typeof a.downloaded === 'boolean'
        && (a.task === null || validID(a.task)) && [null, 'success', 'failed'].includes(a.result))) return;
      // Whitelist the stored shape, including when storage has been externally modified.
      return { schema: 1, id: value.id, started: value.started, order: value.order, origin: value.origin,
        attempts: value.attempts.map(a => ({ id: a.id, requested: a.requested, downloaded: a.downloaded, task: a.task, result: a.result })), downloads: value.downloads };
    } catch { return; }
  }
  function fresh(origin) { return { schema: 1, id: id(), started: now(), order: 0, origin, attempts: [], downloads: [] }; }
  function action(name, attempt, extra = {}) {
    const context = { funnel_schema: '1', flow_id: flow.id, flow_origin: flow.origin, flow_started_at_ms: flow.started,
      occurred_at_ms: now(), event_order: ++flow.order,
      event_id: `${flow.id}:${attempt?.id || extra.task_id || 'login'}:${name}`,
      ...(attempt ? { attempt_id: attempt.id, ...(attempt.task ? { task_id: attempt.task } : {}) } : {}), ...extra };
    save(); // At-most-once observation across refresh; telemetry delivery is best effort.
    emit(name, context);
  }
  function draft() {
    if (!flow) return;
    let attempt = flow.attempts.find(a => !a.requested);
    if (!attempt && flow.attempts.length < LIMIT) {
      attempt = { id: id(), requested: false, task: null, result: null, downloaded: false };
      flow.attempts.push(attempt);
      action('prompt_ready', attempt);
    }
    return attempt;
  }
  return {
    begin(login) {
      flow = login ? fresh('login') : flow || restore() || fresh('restored');
      save();
      if (login) action('login_success');
    },
    end() { flow = undefined; save(); },
    prompt(valid) { if (valid) draft(); },
    requested() {
      const attempt = draft();
      if (!attempt) return;
      attempt.requested = true;
      action('generation_requested', attempt);
      return { flow: flow.id, attempt: attempt.id };
    },
    accepted(ticket, taskID) {
      if (ticket?.flow !== flow?.id || !validID(taskID)) return;
      const attempt = flow.attempts.find(a => a.id === ticket.attempt && a.requested);
      if (!attempt || attempt.task || flow.attempts.some(a => a.task === taskID)) return;
      attempt.task = taskID; save();
    },
    observed(task) {
      if (!flow || !task || !['succeeded', 'failed'].includes(task.status)) return;
      const attempt = flow.attempts.find(a => a.task === task.task_id);
      if (!attempt || attempt.result) return;
      attempt.result = task.status === 'succeeded' ? 'success' : 'failed';
      action('generation_finished', attempt, { result: attempt.result });
    },
    download(task) {
      if (!flow || !validID(task?.task_id) || task.status !== 'succeeded' || !task.image_url) return;
      const attempt = flow.attempts.find(a => a.task === task.task_id);
      if (attempt) {
        if (attempt.downloaded) return;
        attempt.downloaded = true;
        action('image_download_requested', attempt, { attribution: 'current_attempt' });
      } else if (!flow.downloads.includes(task.task_id) && flow.downloads.length < LIMIT) {
        flow.downloads.push(task.task_id);
        action('image_download_requested', null, { task_id: task.task_id, attribution: 'history' });
      }
    },
  };
}
