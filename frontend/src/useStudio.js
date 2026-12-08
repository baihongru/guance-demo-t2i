import { ref, computed, onMounted, onUnmounted, inject } from 'vue';
import { rumKey, noRum } from './rum.js';
import { validPrompt, normalizePrompt } from './prompt.js';

export const labels = { queued: '排队中', running: '生成中', succeeded: '已完成', failed: '失败' };
export const stages = { ...labels, starting: '准备执行', loading: '加载模型', preprocess: '准备输入', inference: '模型推理', encode: '处理图片', save: '保存图片' };
export const working = task => task && ['queued', 'running'].includes(task.status);
export const profileLabels = { queued: '等待采集', capturing: '正在采集', exporting: '正在导出或上传', ready: '可分析', failed: '采集未完成' };
const profilePending = task => task && ['queued', 'capturing', 'exporting'].includes(task.profile_status);
const reasons = { 404: '任务不存在或已删除', 409: '正在执行，结束后可删除', 503: '服务暂不可用，请重试', 400: '任务标识无效' };

export function useStudio() {
  const rum = inject(rumKey, noRum);
  const username = ref(''), booting = ref(true), current = ref(null), history = ref([]), selected = ref([]);
  const loginError = ref(''), generateError = ref(''), historyError = ref(''), deleteError = ref(''), pollError = ref(''), sessionError = ref('');
  const loggingIn = ref(false), submitting = ref(false), deleting = ref(false);
  let epoch = 0, historySequence = 0, selection = 0, pollTimer, historyTimer;
  const selectable = computed(() => history.value.filter(task => task.status !== 'running'));
  const allSelected = computed(() => selectable.value.length > 0 && selectable.value.every(task => selected.value.includes(task.task_id)));

  function clearTimers() { clearTimeout(pollTimer); clearInterval(historyTimer); }
  function resetSession() {
    rum.identify('', true);
    epoch++; clearTimers(); username.value = ''; current.value = null; history.value = []; selected.value = [];
    loginError.value = ''; generateError.value = ''; historyError.value = ''; deleteError.value = ''; pollError.value = ''; sessionError.value = '';
  }
  async function request(path, options = {}) {
    const startedEpoch = epoch;
    const response = await fetch(path, { credentials: 'same-origin', signal: AbortSignal.timeout(15000), ...options,
      headers: { 'Content-Type': 'application/json', ...options.headers } });
    const text = await response.text();
    let data;
    try { data = text ? JSON.parse(text) : null; } catch { throw new Error('服务返回了无效响应'); }
    if (!response.ok) {
      if (response.status === 401 && path !== '/api/login' && epoch === startedEpoch) resetSession();
      const error = new Error(data?.error || '请求失败，请稍后重试'); error.status = response.status; throw error;
    }
    return data;
  }
  function selectTask(task, readDetails = true) {
    rum.observed(task);
    selection++; clearTimeout(pollTimer); current.value = task; pollError.value = '';
    if (task?.profile_status && readDetails) pollTimer = setTimeout(poll, 0);
    else if (working(task) || profilePending(task)) pollTimer = setTimeout(poll, 2000);
  }
  async function refreshHistory(restore = false) {
    const session = epoch, sequence = ++historySequence;
    let tasks;
    try { tasks = await request('/api/tasks'); }
    catch (error) {
      if (session === epoch && sequence === historySequence && username.value) historyError.value = '历史刷新失败：' + error.message;
      return;
    }
    if (session !== epoch || sequence !== historySequence || !username.value) return;
    history.value = tasks;
    tasks.forEach(task => rum.observed(task));
    historyError.value = '';
    selected.value = selected.value.filter(id => tasks.some(task => task.task_id === id && task.status !== 'running'));
    if (restore && !current.value && tasks.length) selectTask(tasks[0]);
  }
  async function refresh() {
    await refreshHistory();
  }
  async function poll() {
    if (!current.value) return;
    const id = current.value.task_id, session = epoch, chosen = selection;
    try {
      const task = await request('/api/tasks/' + id);
      if (session !== epoch || selection !== chosen || current.value?.task_id !== id) return;
      selectTask(task, false);
      if (!working(task) && !profilePending(task)) await refreshHistory();
    } catch (error) {
      if (session !== epoch || selection !== chosen || current.value?.task_id !== id) return;
      pollError.value = error.message;
      if (error.status === 404) { selectTask(null); pollError.value = error.message; await refresh(); }
      else if (username.value) pollTimer = setTimeout(poll, 5000);
    }
  }
  async function enterStudio(name, newSession = false) {
    epoch++; clearTimers(); username.value = name;
    rum.identify(name, newSession);
    await refreshHistory(true);
    if (username.value) historyTimer = setInterval(refresh, 12000);
  }
  async function login(name, password) {
    if (loggingIn.value) return;
    loggingIn.value = true; loginError.value = '';
    try { const user = await request('/api/login', { method: 'POST', body: JSON.stringify({ username: name, password }) }); await enterStudio(user.username, true); }
    catch (error) { loginError.value = error.message; }
    finally { loggingIn.value = false; }
  }
  async function logout() {
    const session = epoch; sessionError.value = '';
    try { await request('/api/logout', { method: 'POST' }); if (session === epoch) resetSession(); }
    catch (error) { if (session === epoch) sessionError.value = error.message; }
  }
  async function submit(prompt, profile = false) {
    if (submitting.value || !username.value) return;
    if (!validPrompt(prompt)) { generateError.value = '请填写 3–500 字的图片描述'; return; }
    const session = epoch; submitting.value = true; generateError.value = '';
    const attempt = rum.requested();
    try {
      const task = await request('/api/tasks', { method: 'POST', body: JSON.stringify({ prompt: normalizePrompt(prompt), ...(profile ? { profile: true } : {}) }) });
      if (session !== epoch) return;
      rum.accepted(attempt, task.task_id);
      selectTask(task); await refreshHistory();
    } catch (error) { if (session === epoch) generateError.value = error.status ? error.message : '提交结果暂无法确认，请先刷新历史记录，勿直接重复提交'; }
    finally { submitting.value = false; }
  }
  async function deleteTasks(ids) {
    if (deleting.value || !ids.length || !window.confirm(`删除 ${ids.length} 个任务及图片？此操作无法撤销。`)) return;
    const session = epoch; deleting.value = true; deleteError.value = '';
    try {
      let accepted, failed = [];
      if (ids.length === 1) { await request('/api/tasks/' + ids[0], { method: 'DELETE' }); accepted = ids; }
      else ({ accepted, failed } = await request('/api/tasks/delete', { method: 'POST', body: JSON.stringify({ task_ids: ids }) }));
      if (session !== epoch) return;
      selected.value = selected.value.filter(id => !accepted.includes(id) && !failed.some(item => item.task_id === id && item.status === 404));
      if (current.value && accepted.includes(current.value.task_id)) selectTask(null);
      history.value = history.value.filter(task => !accepted.includes(task.task_id));
      deleteError.value = failed.map(item => `${item.task_id}：${reasons[item.status] || `删除失败（${item.status}）`}`).join('；');
      await refreshHistory();
    } catch (error) { if (session === epoch) deleteError.value = error.message; }
    finally { deleting.value = false; }
  }
  function toggleAll(checked) { selected.value = checked ? selectable.value.map(task => task.task_id) : []; }
  function promptChanged(value) { if (username.value) rum.prompt(validPrompt(value)); }
  function download(task) { rum.download(task); }
  onMounted(async () => {
    try { const user = await request('/api/me'); await enterStudio(user.username); }
    catch (error) { if (error.status !== 401) loginError.value = error.message; }
    finally { booting.value = false; }
  });
  onUnmounted(() => { epoch++; clearTimers(); });
  return { username, booting, current, history, selected, loginError, generateError, historyError, deleteError, pollError, sessionError, loggingIn, submitting, deleting,
    allSelected, login, logout, submit, selectTask, refresh, toggleAll, deleteTasks, promptChanged, download };
}
