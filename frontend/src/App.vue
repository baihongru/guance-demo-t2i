<script setup>
import { ref, computed, watch } from 'vue';
import { useStudio, labels, stages, working, profileLabels } from './useStudio.js';
const { username, booting, current, history, selected, loginError, generateError, historyError, deleteError, pollError, sessionError, loggingIn, submitting, deleting,
  allSelected, login, logout, submit, selectTask, refresh, toggleAll, deleteTasks, promptChanged, download } = useStudio();
const loginName = ref(''), password = ref(''), prompt = ref(''), profile = ref(false);
watch(prompt, promptChanged, { flush: 'sync' });
watch(username, () => promptChanged(prompt.value));
const presets = [
  ['水彩小屋', 'A small red house in a green meadow, watercolor painting'],
  ['午后橘猫', 'An orange cat by a window, oil painting'],
  ['落日灯塔', 'A lighthouse at sunset, watercolor illustration'],
];
const details = computed(() => current.value ? [
  ['任务', current.value.task_id], ['执行组', current.value.group_id],
  ...[['创建时间', current.value.created_ms], ['开始时间', current.value.started_ms], ['完成时间', current.value.finished_ms]]
    .filter(([, value]) => value).map(([label, value]) => [label, new Date(value).toLocaleString()]),
] : []);
const clock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit' });
function workTitle(task) {
  return presets.find(([, value]) => value === task.prompt)?.[0] || task.prompt;
}
function generate() {
  return submit(prompt.value, profile.value);
}
async function signIn() { const value = password.value; password.value = ''; await login(loginName.value, value); }
</script>

<template>
  <header>
    <a class="brand" href="/" aria-label="t2i 图像工作室"><b>t2i</b><h1>图像工作室</h1></a>
    <div v-if="username" class="account">
      <span id="username" data-gc-privacy="hidden">{{ username }}</span>
      <button id="logout" data-guance-action-name="退出登录" @click="logout">退出登录</button>
    </div>
  </header>
  <p id="session-error" class="error" role="alert">{{ sessionError }}</p>
  <main v-if="booting" id="boot" class="boot">正在打开工作室…</main>
  <main v-else-if="!username" id="login-view">
    <form id="login-form" class="login panel" @submit.prevent="signIn">
      <h2>进入工作室</h2>
      <label for="login-user">用户名</label>
      <input id="login-user" v-model="loginName" data-gc-privacy="hidden" autocomplete="username" required>
      <label for="login-password">密码</label>
      <input id="login-password" v-model="password" data-gc-privacy="hidden" type="password" autocomplete="current-password" required>
      <p id="login-error" class="error" role="alert">{{ loginError }}</p>
      <button id="login-button" class="primary" data-guance-action-name="登录" :disabled="loggingIn">登录</button>
    </form>
  </main>
  <main v-else id="studio-view" class="workspace">
    <form id="generate-form" class="composer panel" @submit.prevent="generate">
      <div class="heading"><h2>创作设置</h2><span class="mono">256 × 256</span></div>
      <label for="prompt" class="fieldlabel">画面描述</label>
      <textarea id="prompt" v-model="prompt" data-gc-privacy="hidden" placeholder="描述主体、环境和画面风格" required></textarea>
      <div class="assist"><span>英文描述效果更稳定</span><span id="count" class="mono">{{ Array.from(prompt).length }} / 500</span></div>
      <div class="fieldlabel" id="presets-label">提示词预设</div>
      <div class="presets" role="group" aria-labelledby="presets-label">
        <button v-for="[label, value] in presets" :key="label" type="button" :data-prompt="value"
          :aria-pressed="prompt === value" @click="prompt = value">{{ label }}</button>
      </div>
      <div class="spec"><span>输出尺寸 <b>256 × 256</b></span><span>图片数量 <b>1 张</b></span></div>
      <label class="profile"><input id="capture-profile" v-model="profile" type="checkbox">生成时采集 Profile</label>
      <p id="generate-error" class="error" role="alert">{{ generateError }}</p>
      <button id="generate-button" class="primary" data-guance-action-name="生成图片" :disabled="submitting">
        生成图片 <span aria-hidden="true">↗</span>
      </button>
    </form>

    <section class="result panel">
      <div class="heading">
        <h2>生成结果</h2>
        <span v-if="current" id="status-badge" class="badge" :data-state="current.status">{{ labels[current.status] || current.status }}</span>
      </div>
      <p id="poll-error" class="error" role="alert">{{ pollError }}</p>
      <div class="canvas">
        <img v-if="current?.image_url && !working(current)" id="result-image" data-gc-privacy="hidden"
          :src="current.image_url" alt="根据文字描述生成的图片">
        <div v-else-if="working(current)" id="working-state" class="placeholder">
          <b id="stage">{{ stages[current.stage] || current.stage }}</b>
          <progress id="progress" aria-label="生成进度" max="100" :value="current.progress"></progress>
          <small id="elapsed">已等待 {{ Math.max(0, Math.floor((Date.now() - current.created_ms) / 1000)) }} 秒</small>
        </div>
        <div v-else-if="current?.status === 'failed'" class="placeholder">
          <b>生成失败</b><p id="task-error" class="error" data-gc-privacy="hidden" role="alert">{{ current.error || '请重新提交' }}</p>
        </div>
        <div v-else id="empty-state" class="placeholder"><b>暂无预览</b><span>选择历史作品，或生成一张新图。</span></div>
      </div>
      <div v-if="current" class="resultinfo">
        <div class="resultline">
          <h3 data-gc-privacy="hidden">{{ workTitle(current) }}</h3>
          <a v-if="current.image_url && !working(current)" id="download-image" data-guance-action-name="下载图片"
            :href="current.image_url" download="t2i-image.png" @click="download(current)">↓ 下载图片</a>
        </div>
        <p v-if="workTitle(current) !== current.prompt" id="result-prompt" class="prompttext" data-gc-privacy="hidden">{{ current.prompt }}</p>
        <div class="metas">
          <small v-if="current.duration_seconds != null" id="result-time">生成用时 {{ current.duration_seconds }} 秒</small>
          <small v-if="current.profile_status" id="profile-status">Profile · {{ profileLabels[current.profile_status] }}
            <span v-if="current.profile_error">({{ current.profile_error }})</span>
          </small>
        </div>
        <details id="execution-details" :key="current.task_id">
          <summary>任务详情</summary>
          <dl id="execution-fields"><template v-for="[label, value] in details" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></template></dl>
        </details>
      </div>
    </section>

    <section class="library panel">
      <div class="heading">
        <div class="booktitle"><h2>最近的创作</h2><small>{{ history.length }} 项</small></div>
        <button id="refresh" data-guance-action-name="刷新历史" @click="refresh">↻ 刷新</button>
      </div>
      <div class="toolbar">
        <label><input id="select-all" type="checkbox" :checked="allSelected" :indeterminate="selected.length > 0 && !allSelected"
          @change="toggleAll($event.target.checked)">全选可删除任务</label>
        <small id="selected-count">{{ selected.length }} 项已选</small>
        <button id="delete-selected" class="delete" data-guance-action-name="删除所选"
          :disabled="deleting || !selected.length" @click="deleteTasks([...selected])">删除所选</button>
      </div>
      <p id="history-error" class="error" role="alert">{{ historyError }}</p>
      <p id="delete-error" class="error" role="alert">{{ deleteError }}</p>
      <div v-if="history.length" id="history" class="entries">
        <article v-for="task in history" :key="task.task_id" :class="{ active: current?.task_id === task.task_id }" :data-task-id="task.task_id">
          <button type="button" class="history-open" data-gc-privacy="hidden" :aria-label="'查看作品：' + task.prompt" @click="selectTask(task)">
            <span class="thumb"><img v-if="task.image_url" :src="task.image_url" alt="" loading="lazy"><span v-else>{{ labels[task.status] }}</span></span>
            <span class="caption">
              <strong>{{ workTitle(task) }}</strong><small>{{ labels[task.status] }} · {{ clock.format(task.created_ms) }}</small>
              <small v-if="task.profile_status">Profile · {{ profileLabels[task.profile_status] }}</small>
            </span>
          </button>
          <div class="actions">
            <label><input v-model="selected" type="checkbox" :value="task.task_id" :disabled="task.status === 'running'"
              :aria-label="'选择任务 ' + task.task_id">选择</label>
            <button class="delete single" :disabled="task.status === 'running' || deleting"
              @click="deleteTasks([task.task_id])">{{ task.status === 'running' ? '执行中' : '删除' }}</button>
          </div>
        </article>
      </div>
      <p v-else class="empty">还没有作品。填写描述即可生成第一张图片。</p>
    </section>
  </main>
</template>
