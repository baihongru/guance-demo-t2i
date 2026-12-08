"use strict";

const page = new URL(location.href)
const task = page.searchParams.get("task_id")
const entryToken = page.searchParams.get("token")
const token = entryToken || (task && history.state?.task === task ? history.state.token : null)
if (page.searchParams.has("token")) {
  page.searchParams.delete("token")
  history.replaceState(task && token ? {task, token} : null, "", page)
}
const detailURL = "/profiles/tasks/" + encodeURIComponent(task) + "/detail"
const fileURL = "/profiles/tasks/" + encodeURIComponent(task) + "/file"
const options = {cache: "no-store", headers: token ? {Authorization: "Bearer " + token} : {}}
const element = id => document.getElementById(id)
const status = element("status"), download = element("download"), frame = element("perfetto")
let lifetime = new AbortController()
let timer, loading = false, opened = false, fileReady = false, cancelHandshake
let timelineTimer

element("task-id").textContent = task
element("task-short").textContent = task ? task.slice(0, 8) + "…" + task.slice(-6) : "地址无效"
element("task-short").title = task || ""

function setFocus(active) {
  element("app").classList.toggle("focus", active)
  element("focus").setAttribute("aria-pressed", String(active))
  element("focus").querySelector("span").textContent = active ? "退出专注" : "专注分析"
  if (active) setDrawer(false)
}
function setDrawer(open, restoreFocus = false) {
  element("task-info").hidden = !open
  element("toggle-info").setAttribute("aria-expanded", String(open))
  if (open) {
    setFocus(false)
    element("close-info").focus()
  } else if (restoreFocus) element("toggle-info").focus()
}
element("toggle-info").onclick = () => setDrawer(element("task-info").hidden)
element("close-info").onclick = () => setDrawer(false, true)
element("focus").onclick = () => setFocus(!element("app").classList.contains("focus"))
addEventListener("keydown", event => {
  if (event.key === "Escape") {
    if (!element("task-info").hidden) setDrawer(false, true)
    else setFocus(false)
  }
})
const tabs = [element("overview-tab"), element("spans-tab")]
function selectTab(tab) {
  for (const item of tabs) {
    const selected = item === tab
    item.setAttribute("aria-selected", String(selected))
    item.tabIndex = selected ? 0 : -1
    element(item.getAttribute("aria-controls")).hidden = !selected
  }
}
for (const tab of tabs) {
  tab.onclick = () => selectTab(tab)
  tab.onkeydown = event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return
    event.preventDefault()
    const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs[1] : tabs[1 - tabs.indexOf(tab)]
    selectTab(next)
    next.focus()
  }
}

async function request(url) {
  const response = await fetch(url, {...options, signal: AbortSignal.any([lifetime.signal, AbortSignal.timeout(30000)])})
  if (!response.ok) {
    const error = new Error(response.status === 404 ? "任务不存在或已删除" : "读取失败（HTTP " + response.status + "）")
    error.status = response.status
    throw error
  }
  return response
}
function showError(error, retry) {
  element("analyze").onclick = retry
  element("error").textContent = error.message
  element("notice").hidden = false
}
function showMetadata(meta) {
  element("metadata").querySelector("pre").textContent = JSON.stringify(meta, null, 2)
  element("metadata").hidden = false
  element("metadata-pending").hidden = true
  element("group").textContent = meta.group_id || ""
  const captured = new Date(meta.capture_start_unix_ns / 1e6)
  if (!Number.isNaN(captured.getTime())) {
    element("capture-time").dateTime = captured.toISOString()
    element("capture-time").textContent = captured.toLocaleString()
  }
  const identity = element("identity")
  identity.replaceChildren()
  for (const [label, value] of [
    ["任务 ID", meta.task_id], ["执行组 · 进程", [meta.group_id, meta.process_id].filter(v => v != null).join(" · ")],
    ["实际执行参数", `${meta.width} × ${meta.height} · ${meta.steps} 步 · ${meta.threads} 线程`],
    ["Trace ID", meta.trace_id], ["Pipeline Span ID", meta.pipeline_span_id],
    ["进程实例", meta["service.instance.id"]],
  ]) {
    const term = document.createElement("dt"), valueElement = document.createElement("dd")
    term.textContent = label
    valueElement.textContent = value || "未记录"
    if (label.includes("ID") || label === "进程实例") valueElement.className = "code"
    identity.append(term, valueElement)
  }
  element("scope").hidden = false
  element("scope-description").textContent = meta.scope || "未记录"
  element("scope-limits").textContent = "每种边界最多采集前 " + meta.max_calls_per_boundary + " 次调用，进入采集窗口为 " + meta.admission_window_seconds + " 秒。"
  const counts = element("boundary-counts"), rows = element("spans")
  counts.replaceChildren()
  rows.replaceChildren()
  for (const [name, boundary] of Object.entries(meta.boundaries || {})) {
    const count = document.createElement("li")
    count.textContent = name + "：调用 " + boundary.calls + " 次，采集 " + boundary.recorded.length + " 次"
    counts.append(count)
    for (const record of boundary.recorded) {
      const row = document.createElement("div"), label = document.createElement("strong"), span = document.createElement("code")
      row.className = "span-row"
      label.textContent = name + " #" + record.call
      span.textContent = record.span_id || "未记录 Span ID"
      row.append(label, span)
      if (record.failed) {
        const failure = document.createElement("span")
        failure.className = "failure"
        failure.textContent = "本次调用失败"
        row.append(failure)
      }
      rows.append(row)
    }
  }
}

async function refresh() {
  const {signal} = lifetime
  clearTimeout(timer)
  if (!token || !task) {
    promptForLink()
    return
  }
  element("analyze").disabled = true
  element("notice").hidden = true
  try {
    const detail = await (await request(detailURL)).json()
    if (signal.aborted) return
    const labels = {queued: "等待采集", capturing: "正在采集", exporting: "正在导出或上传", ready: "文件已就绪", failed: "采集未完成"}
    const state = detail.profile_status
    status.textContent = labels[state] || "无 Profile"
    status.dataset.state = state
    fileReady = state === "ready"
    download.disabled = !fileReady
    if (detail.profile_metadata) showMetadata(detail.profile_metadata)
    if (!fileReady) setOverlay(status.textContent, detail.profile_error || (state === "failed" ? "本次采集未生成可分析的文件。" : "文件就绪后自动打开分析器。"))
    if (["queued", "capturing", "exporting"].includes(state)) timer = setTimeout(refresh, 2000)
    if (fileReady && !opened) await openPerfetto()
    else if (fileReady && !element("empty").hidden) watchTimeline()
  } catch (error) {
    if (signal.aborted) return
    fileReady = false
    download.disabled = true
    element("download-notice").hidden = true
    if (error.status === 401) {
      history.replaceState(null, "")
      promptForLink()
      return
    }
    status.textContent = error.status === 404 ? error.message : "状态读取失败"
    delete status.dataset.state
    if (error.status === 404) {
      // A deleted task can no longer be opened from this page.
      frame.removeAttribute("src")
      frame.hidden = true
      opened = false
      clearTimeout(timelineTimer)
      setOverlay(error.message, "")
      for (const id of ["group", "capture-time", "identity", "spans", "boundary-counts"]) element(id).replaceChildren()
      element("metadata").querySelector("pre").textContent = ""
      element("metadata").hidden = element("scope").hidden = true
    }
    showError(error, refresh)
  } finally {
    if (!signal.aborted) element("analyze").disabled = false
  }
}

async function downloadFile() {
  if (download.disabled) return
  const {signal} = lifetime
  element("download-notice").hidden = true
  download.disabled = true
  try {
    const blob = await (await request(fileURL)).blob()
    if (signal.aborted) return
    const object = URL.createObjectURL(blob)
    const link = document.createElement("a")
    link.href = object
    link.download = task + ".json.gz"
    link.click()
    setTimeout(() => URL.revokeObjectURL(object), 10000)
  } catch (error) {
    if (signal.aborted) return
    element("download-error").textContent = error.message
    element("download-notice").hidden = false
  } finally {
    if (!signal.aborted) download.disabled = !fileReady
  }
}

download.onclick = downloadFile
element("retry-download").onclick = downloadFile

function setOverlay(title, message, phase) {
  const overlay = element("empty")
  if (phase) overlay.dataset.phase = phase
  else delete overlay.dataset.phase
  element("empty-title").textContent = title
  element("empty-message").textContent = message
  overlay.hidden = false
  element("slow-actions").hidden = true
  frame.inert = true
}

function promptForLink() {
  clearTimeout(timelineTimer)
  status.textContent = "需要联动链接"
  delete status.dataset.state
  setOverlay("请从原始 Profile 联动链接打开", "联动链接可在链路查看器中打开。")
}

function revealTimeline() {
  clearTimeout(timelineTimer)
  element("empty").hidden = true
  frame.inert = false
}

function watchTimeline() {
  clearTimeout(timelineTimer)
  const started = performance.now()
  function check() {
    // Visibility marker in the pinned Perfetto v59.1 timeline.
    const marker = frame.contentDocument?.querySelector(".pf-minimap__drag-handle")
    const bounds = marker?.getBoundingClientRect()
    if (bounds?.width && bounds.height && frame.contentWindow.getComputedStyle(marker).visibility === "visible") {
      revealTimeline()
      return
    }
    const slow = performance.now() - started >= 15000
    if (slow && element("slow-actions").hidden) {
      element("empty-title").textContent = "解析耗时较长"
      element("empty-message").textContent = "可继续等待、查看分析器，或重新加载此文件。"
      element("slow-actions").hidden = false
    }
    timelineTimer = setTimeout(check, slow ? 1000 : 250)
  }
  check()
}
element("view-native").onclick = revealTimeline
element("retry-analysis").onclick = () => {
  clearTimeout(timelineTimer)
  opened = false
  openPerfetto()
}

function connectPerfetto() {
  frame.hidden = false
  frame.src = "/profiles/perfetto/"
  return new Promise((resolve, reject) => {
    const ping = setInterval(() => {
      if (frame.contentDocument?.readyState === "complete") frame.contentWindow.postMessage("PING", location.origin)
    }, 250)
    function finish(error) {
      clearInterval(ping)
      clearTimeout(timeout)
      removeEventListener("message", message)
      cancelHandshake = null
      if (error) reject(error)
      else resolve()
    }
    function message(event) {
      if (event.origin === location.origin && event.source === frame.contentWindow && event.data === "PONG") finish()
    }
    const timeout = setTimeout(() => finish(new Error("Perfetto 加载超时，可重试或下载文件")), 30000)
    cancelHandshake = () => finish(new Error("分析器加载已取消"))
    addEventListener("message", message)
  })
}

async function openPerfetto() {
  if (loading || opened) return
  const {signal} = lifetime
  loading = true
  setOverlay("正在准备 Profile…", "正在读取文件并启动分析器。", "prepare")
  element("analyze").disabled = true
  element("notice").hidden = true
  try {
    const response = await request(fileURL)
    if (signal.aborted) return
    const body = response.body.pipeThrough(new DecompressionStream("gzip"))
    const [buffer] = await Promise.all([new Response(body).arrayBuffer(), connectPerfetto()])
    if (signal.aborted) return
    frame.contentWindow.postMessage({perfetto: {buffer, title: task}}, location.origin, [buffer])
    opened = true
    setOverlay("正在解析 Profile…", "时间线就绪后会自动显示。", "parse")
    watchTimeline()
  } catch (error) {
    if (signal.aborted) return
    if (cancelHandshake) cancelHandshake()
    frame.hidden = true
    setOverlay("暂时无法打开分析器", "可重试，或下载原始文件。")
    showError(error, openPerfetto)
  } finally {
    if (!signal.aborted) {
      element("analyze").disabled = false
      loading = false
    }
  }
}
addEventListener("pagehide", () => {
  clearTimeout(timer)
  clearTimeout(timelineTimer)
  lifetime.abort()
  loading = false
  if (cancelHandshake) cancelHandshake()
})
addEventListener("pageshow", event => {
  if (event.persisted) {
    lifetime = new AbortController()
    refresh()
  }
})
refresh()
