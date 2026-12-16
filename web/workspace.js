"use strict";
const $ = (id) => document.getElementById(id);
const platformName = { qq: "QQ", wechat: "微信" };
function applyTheme(theme) {
  const light = theme === "light";
  document.documentElement.dataset.theme = light ? "light" : "dark";
  document.querySelector('meta[name="theme-color"]').content = light ? "#f4f4f6" : "#101114";
  const toggle = $("themeToggle");
  toggle.title = light ? "切换到深色主题" : "切换到浅色主题";
  toggle.setAttribute("aria-label", toggle.title);
  toggle.querySelector("use").setAttribute("href", light ? "#i-sun" : "#i-moon");
}
applyTheme(document.documentElement.dataset.theme);
$("themeToggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  applyTheme(next);
  localStorage.setItem("workbench.theme", next);
});
const modeName = {
  auto: "自动回复",
  preview: "草稿审批",
  review: "草稿审批",
  paused: "暂停 AI",
  inherit: "跟随全局",
};
const statusName = {
  idle: "空闲",
  buffering: "聚合中",
  manual_wait: "等待本人接话",
  draft_wait: "输入框已有草稿",
  editor_unverified: "输入框待读取",
  waiting_image: "等待 QQ 缓存图片",
  thinking: "构思中",
  generating: "构思中",
  review: "待审批",
  preview: "待审批",
  scheduled: "待发送",
  deferred: "稍后复查",
  concluded: "已收尾",
  ignored: "已收尾",
  closed: "已收尾",
  paused: "已暂停",
  error: "异常",
  failed: "失败",
  unknown: "待核对",
  sent_confirmed: "已确认发送",
  sent: "已发送",
  sending: "发送中",
  observed: "已读回",
  completed: "已完成",
  cancelled: "已取消",
  interrupted: "已中断",
  pending: "待发送",
  ready: "已就绪",
  blocked_before_send: "发送前受阻",
  waiting: "等待中",
  skipped: "已跳过",
  defer: "稍后复查",
  ignore: "已收尾",
};
const actionName = { reply: "回复计划", ignore: "结束本轮", defer: "稍后复查" };
let state = { config: { contacts: [] }, sessions: [], events: [], jobs: [] };
let selected = "",
  filterPlatform = "all",
  view = "all",
  detail = { messages: [], jobs: [] };
let version = 0,
  detailRequest = 0,
  refreshPending = null,
  stopped = false;
let contactStamp = null,
  streamStamp = null,
  policyStamp = null,
  stickyError = "",
  dismissedError = "";
let noteTimer;
function node(tag, cls, content) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (content != null) el.textContent = content;
  return el;
}
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("class", "ico " + name);
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}
function clearNode(id) {
  $(id).replaceChildren();
}
function platformFor(c) {
  return (
    c.platform || (String(c.contact_id).startsWith("wechat:") ? "wechat" : "qq")
  );
}
function sessions() {
  return Array.isArray(state.sessions)
    ? state.sessions
    : Object.values(state.sessions || {});
}
function sessionFor(id) {
  return sessions().find((c) => c.contact_id === id) || {};
}
function qqScope(config = state.config) {
  if (config.qq_all_private) return "private";
  return config.qq_all_friends ? "friends" : "selected";
}
function contacts() {
  return qqScope() !== "selected" ? sessions() : state.config.contacts || [];
}
function contactFor(id) {
  return contacts().find((c) => c.contact_id === id);
}
function when(value) {
  const n = Number(value);
  if (value == null || !Number.isFinite(n)) return "";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(n * 1000));
}
function phaseLabel(phase, due) {
  const left = Number(due) - Date.now() / 1000;
  if (phase === "manual_wait")
    return left > 0 ? "留给你回复 · 剩 " + Math.ceil(left) + " 秒" : "林眠正在接手";
  if (left > 0 && ["scheduled", "deferred"].includes(phase)) {
    return (
      (phase === "scheduled" ? "等待发送 " : "稍后复查 ") +
      Math.ceil(left) +
      " 秒"
    );
  }
  return statusName[phase] || phase || "空闲";
}
function notify(msg) {
  clearTimeout(noteTimer);
  $("notice").textContent = msg;
  const dialog = document.querySelector("dialog[open]");
  document.querySelector(".dialogNotice")?.remove();
  if (dialog) {
    const inline = node("p", "dialogNotice", msg);
    inline.setAttribute("role", "status");
    dialog.querySelector(".dialogHead").after(inline);
  }
  noteTimer = setTimeout(() => {
    $("notice").textContent = "";
    document.querySelector(".dialogNotice")?.remove();
  }, 3000);
}
function alertError(msg) {
  stickyError = String(msg);
  $("errorText").textContent = stickyError;
  $("error").hidden = !stickyError;
  const dlg = document.querySelector("dialog[open]");
  if (dlg && stickyError) {
    let inline = dlg.querySelector(".dialogError");
    if (!inline) {
      inline = node("p", "dialogError alertText");
      inline.setAttribute("role", "alert");
      dlg.querySelector(".dialogHead").after(inline);
    }
    inline.textContent = stickyError;
  }
}
function openDialog(id) {
  const dlg = $(id);
  dlg.querySelector(".dialogError")?.remove();
  if (id === "settingsDialog") fillSettings();
  if (id === "channelsDialog") drawChannels();
  if (id === "eventDialog") drawEvents();
  if (id === "addDialog") {
    clearNode("searchResults");
    $("query").value = "";
    const automatic = qqScope() !== "selected";
    $("searchForm").hidden = automatic;
    $("addAutoScope").hidden = !automatic;
    $("addScopeHint").textContent = qqScope() === "friends"
      ? "当前接待所有 QQ 好友。新好友来信后会自动出现在列表里。"
      : "当前接待全部 QQ 私聊。新好友和临时会话来信后都会自动出现在列表里。";
  }
  if (!dlg.open) dlg.showModal();
  if (id === "detailDialog" && selected)
    loadDetail(selected, version).catch((error) => alertError(error.message));
}
async function api(path, data) {
  const options = { cache: "no-store" };
  if (data !== undefined)
    Object.assign(options, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Workbench": "1" },
      body: JSON.stringify(data),
    });
  const r = await fetch("/api/" + path, options);
  const res = await r.json();
  if (!r.ok || res.error) throw new Error(res.error || "请求失败");
  return res;
}
async function perform(btn, action) {
  if (btn.dataset.busy) return;
  btn.dataset.busy = "1";
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  document.querySelector("dialog[open] .dialogError")?.remove();
  try {
    await action();
  } catch (err) {
    alertError(err.message || String(err));
  } finally {
    delete btn.dataset.busy;
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
  }
}
function actionButton(text, cls, handler) {
  const b = node("button", cls, text);
  b.type = "button";
  b.addEventListener("click", () => perform(b, handler));
  return b;
}
async function runJob(path, id) {
  await api(path, { id });
  await refresh();
  await loadDetail(selected, version);
  notify(
    {
      approve: "计划已获批准",
      "retry-before-send": "已按原编号请求重试",
      cancel: "已取消未执行的计划",
      reconcile: "已完成结果核对",
    }[path],
  );
}
function setSelection(id) {
  if (selected === id) return;
  selected = id;
  version++;
  detail = { messages: [], jobs: [] };
  streamStamp = null;
  policyStamp = null;
  renderConversation();
  if (id && $("detailDialog").open) loadDetail(id, version).catch((e) => alertError(e.message));
}
function drawContacts() {
  const term = $("filter").value.trim().toLowerCase();
  const visible = contacts().filter(
    (c) =>
      (filterPlatform === "all" || platformFor(c) === filterPlatform) &&
      [c.display_name, c.contact_id].some((v) =>
        String(v || "")
          .toLowerCase()
          .includes(term),
      ),
  );
  if (!visible.some((c) => c.contact_id === selected))
    setSelection(visible[0]?.contact_id || "");
  const byId = new Map(sessions().map((s) => [s.contact_id, s]));
  const rows = visible.map((c) => {
    const session = byId.get(c.contact_id) || {};
    return [c, phaseLabel(session.phase, session.due_at), session.phase || "idle"];
  });
  const scope = qqScope();
  const stamp = JSON.stringify([rows, selected, term, filterPlatform, scope]);
  if (stamp === contactStamp) return;
  contactStamp = stamp;
  const list = $("contactList");
  list.replaceChildren();
  if (!visible.length)
    list.append(
      node(
        "p",
        "emptySmall",
        scope !== "selected" && filterPlatform === "wechat" && !state.config.include_selected_wechat ? "当前监听范围仅包含 QQ 私聊。"
          : contacts().length ? "没有匹配的会话。"
          : scope === "private" ? "收到新私信后，会话会显示在这里。"
          : scope === "friends" ? "好友发来新消息后，会话会显示在这里。" : "尚未添加会话",
      ),
    );
  for (const [c, phase, raw] of rows) {
    const b = node("button", "contact");
    b.type = "button";
    b.setAttribute("aria-current", String(c.contact_id === selected));
    const platform = platformFor(c),
      name = c.display_name || c.contact_id;
    const avatar = node("span", "avatar", [...name][0] || "·");
    avatar.setAttribute("aria-hidden", "true");
    b.append(avatar);
    const content = node("span", "truncate");
    const channel = node("small");
    channel.append(icon(platform), platformName[platform] || platform);
    content.append(node("strong", "", name), channel);
    const tone = ["preview", "review", "draft_wait", "editor_unverified"].includes(raw) ? "review"
      : ["failed", "error", "unknown"].includes(raw) ? "issue"
      : activePhases.has(raw) ? "active" : "";
    const label = node("span", "rowPhase " + tone, phase);
    label.title = phase;
    b.append(content, label);
    b.addEventListener("click", () => {
      setSelection(c.contact_id);
      drawContacts();
      openDialog("detailDialog");
    });
    list.append(b);
  }
}
function renderConversation() {
  const c = contactFor(selected),
    s = sessionFor(selected);
  $("conversationTitle").textContent = c
    ? c.display_name || c.contact_id
    : "会话记录";
  $("conversationMeta").textContent = c
    ? platformName[platformFor(c)] +
      " / " +
      (c.kind === "group" ? "群聊" : "私聊")
    : "对话空间";
  $("views").hidden = !c;
  $("phase").hidden = !c;
  $("phase").textContent = phaseLabel(s.phase, s.due_at);
  $("policyEmpty").hidden = Boolean(c);
  $("policyForm").hidden = !c;
  renderMemory(c);
  $("removeContact").closest("details").hidden = qqScope() !== "selected";
  const stamp = JSON.stringify(
    c && [c.contact_id, c.mode, c.persona, c.relationship],
  );
  if (stamp !== policyStamp) {
    policyStamp = stamp;
    if (c) {
      $("policyMode").value =
        c.mode === "preview" ? "review" : c.mode || "inherit";
      $("policyPersona").value = c.persona || "";
      $("relationship").value = c.relationship || "";
    }
  }
  $("takeover").hidden = c?.mode === "paused";
  const qqPrivate = c
    ? platformFor(c) === "qq" && c.kind === "private"
    : qqScope() !== "selected";
  $("modelScope").textContent = qqPrivate ? "QQ 私聊模型" : "全局模型";
  $("modelName").textContent =
    qqPrivate && state.config.qq_private_provider === "glm-5.3-flash"
      ? "glm-5.3-flash" : state.config.model || "待设置";
  $("defaultMode").textContent =
    "默认" + (modeName[state.config.mode] || "草稿审批");
  drawStream();
}
function welcome(hasContacts) {
  const box = node("div", "welcome"),
    mark = node("span", "emptyMark");
  const scope = qqScope();
  const autoDiscover = scope !== "selected";
  mark.setAttribute("aria-hidden", "true");
  box.append(
    mark,
    node("h3", "", hasContacts ? "选择一个会话" : scope === "private" ? "等待 QQ 私信"
      : autoDiscover ? "等待好友私信" : "添加第一个会话"),
    node(
      "p",
      "",
      hasContacts
        ? "从左侧选择联系人，查看消息与回复计划。"
        : autoDiscover ? "开启监听后，可在这里查看来信与回复计划。"
          : "从微信或 QQ 选择联系人，在这里查看消息、审批草稿与接管对话。",
    ),
  );
  if (!hasContacts && !autoDiscover)
    box.append(
      actionButton("添加会话", "primary", () => openDialog("addDialog")),
    );
  return box;
}
function makePlan(job) {
  const el = node("article", "entry planCard"),
    line = node("div", "line");
  line.append(
    node("h3", "", actionName[job.action] || "回复计划"),
    node("span", "tag", phaseLabel(job.blocked_phase || job.status, job.due_at)),
  );
  el.append(node("div", "stamp", "工作台 · " + when(job.created)), line);
  if (job.reason) el.append(node("p", "planBody", job.reason));
  if (job.action === "reply" && job.initial_delay_sec != null) {
    el.append(
      node("p", "stamp timing", "首条等待 " + job.initial_delay_sec + " 秒"),
    );
  }
  const bubbles = Array.isArray(job.bubbles) ? job.bubbles : [];
  if (bubbles.length) {
    const ol = node("ol", "planBubbles");
    for (const [i, b] of bubbles.entries()) {
      const li = node("li", "", b.text);
      const labels = [];
      if (b.status) labels.push(phaseLabel(b.status));
      if (i > 0 && b.gap_sec != null) labels.push("间隔 " + b.gap_sec + " 秒");
      li.append(node("small", "", labels.join(" · ")));
      ol.append(li);
    }
    el.append(ol);
  } else if (job.reply) el.append(node("p", "planBody", job.reply));
  if (job.status === "deferred" && job.due_at)
    el.append(node("p", "planBody", "复查时间 " + when(job.due_at)));
  if (job.error)
    el.append(
      node(
        "p",
        "planBody " +
          (!job.blocked_phase && ["unknown", "failed", "blocked_before_send"].includes(job.status)
            ? "alertText"
            : ""),
        job.error,
      ),
    );
  const actions = node("div", "actions");
  if (["preview", "review"].includes(job.status))
    actions.append(
      actionButton("批准发送", "primary", () => runJob("approve", job.id)),
    );
  if (
    [
      "preview",
      "review",
      "scheduled",
      "waiting_image",
      "deferred",
      "generating",
      "ready",
    ].includes(job.status)
  )
    actions.append(
      actionButton("取消计划", "", () => runJob("cancel", job.id)),
    );
  if (job.status === "unknown")
    actions.append(
      actionButton("核对发送结果", "", () => runJob("reconcile", job.id)),
    );
  if (job.status === "blocked_before_send")
    actions.append(
      actionButton("按原编号重试", "", () => runJob("retry-before-send", job.id)),
    );
  if (actions.childElementCount) el.append(actions);
  return el;
}
function drawStream() {
  const stamp = JSON.stringify([
    selected,
    view,
    detail,
    Boolean(contacts().length),
    qqScope(),
  ]);
  if (stamp === streamStamp) return;
  const initial = streamStamp === null,
    stream = $("stream");
  const nearBottom =
    stream.scrollHeight - stream.scrollTop - stream.clientHeight < 35;
  streamStamp = stamp;
  if (!selected) {
    stream.replaceChildren(welcome(Boolean(contacts().length)));
    return;
  }
  const timeline = [];
  if (view !== "plans")
    for (const m of detail.messages || [])
      timeline.push({ at: m.timestamp || 0, msg: m });
  if (view !== "chat")
    for (const j of detail.jobs || [])
      timeline.push({ at: j.created || 0, job: j });
  timeline.sort((a, b) => a.at - b.at);
  const fragment = document.createDocumentFragment();
  if (!timeline.length)
    fragment.append(
      node(
        "p",
        "emptySmall",
        view === "plans"
          ? "该会话暂无回复计划。"
          : "该会话暂无记录。开始监听后，新消息会显示在这里。",
      ),
    );
  for (const item of timeline) {
    if (item.job) {
      fragment.append(makePlan(item.job));
      continue;
    }
    const m = item.msg,
      self = m.role === "assistant" || m.role === "self";
    const row = node("article", "entry msg" + (self ? " self" : ""));
    row.append(
      node(
        "div",
        "stamp",
        (self ? "我方" : contactFor(selected)?.display_name || "对方") +
          " · " +
          (m.timestamp ? when(m.timestamp) : "时间未提供"),
      ),
      node("p", "", m.content),
    );
    fragment.append(row);
  }
  stream.replaceChildren(fragment);
  if (initial || nearBottom) stream.scrollTop = stream.scrollHeight;
}
async function loadDetail(id, token) {
  if (!id) return;
  const ticket = ++detailRequest;
  const result = await api("conversation?contact_id=" + encodeURIComponent(id));
  if (id !== selected || token !== version || ticket !== detailRequest) return;
  detail = result;
  renderMemory(contactFor(id));
  drawStream();
}
function renderMemory(contact) {
  const visible = contact && platformFor(contact) === "qq" && contact.kind === "private";
  $("contactMemory").hidden = !visible;
  const memory = visible ? detail.memory : null;
  $("memoryText").textContent = memory?.summary || "有新的私聊来信时，会从你们最近的对话整理记忆。";
  $("memoryUpdated").textContent = memory?.updated_at
    ? "上次整理 " + when(memory.updated_at)
    : "";
}
$("prepareMemory").addEventListener("click", () => {
  const id = selected, token = version;
  perform($("prepareMemory"), async () => {
    await api("contact-memory", { contact_id: id });
    if (id === selected && token === version) await loadDetail(id, token);
  });
});
const activePhases = new Set(["buffering","manual_wait","thinking","generating","scheduled","deferred","sending","waiting_image"]);
let lastScope = null;
function setMonitor(status, label, kind) {
  $("runtime").textContent = status;
  $("modeLabel").textContent = label;
  $("modeLabel").parentElement.dataset.state = kind;
}
function updateState() {
  const config = state.config;
  const roster = state.qq_friend_scope;
  const scope = qqScope(config);
  const scopeName = {selected: "微信与 QQ", friends: "全部 QQ 好友私聊", private: "全部 QQ 私聊"}[scope];
  const count = scope === "friends" && state.running && Number.isInteger(roster?.friend_count)
    ? `（${roster.friend_count} 位好友）` : "";
  const character = config.qq_private_persona === "linmian" ? " · 林眠（AI 角色）" : "";
  const withWechat = scope !== "selected" && config.include_selected_wechat && config.contacts.some(c => platformFor(c) === "wechat" && c.kind === "private");
  $("workbenchContext").textContent = scopeName + count + (withWechat ? " + 已选微信私聊" : "") + character;
  $("modeLabel").title = $("workbenchContext").textContent;
  const model = scope !== "selected" && config.qq_private_provider === "glm-5.3-flash"
    ? "glm-5.3-flash" : config.model || "";
  $("heroModel").textContent = ({"deepseek-flash":"DeepSeek Flash", "glm-5.3-flash":"GLM-5.3-Flash"})[model] || model;
  $("heroModel").title = model;
  const sessionRows = sessions();
  $("countContacts").textContent = String(contacts().length);
  $("countActive").textContent = String(sessionRows.filter((row) => activePhases.has(row.phase)).length);
  $("countReview").textContent = String(sessionRows.filter((row) => ["preview", "review"].includes(row.phase)).length);
  $("signInEntry").hidden = !state.waiting_for_qq_login;
  if (scope !== lastScope && filterPlatform !== "all") {
    filterPlatform = "all";
    for (const button of $("platformFilter").querySelectorAll("[data-filter]"))
      button.setAttribute("aria-pressed", String(button.dataset.filter === "all"));
  }
  lastScope = scope;
  const status = state.phase === "已暂停" || state.phase === "未启用"
    ? "监听已暂停" : state.phase || (state.running ? "监听中" : "监听已暂停");
  const normal = state.running && status === "监听中";
  setMonitor(status, normal ? (config.mode === "auto" ? "自动托管中" : "草稿审批中") : status,
    state.running ? "live" : state.waiting_for_qq_login || status === "监听已暂停" ? "idle" : "error");
  $("listenLabel").textContent = state.waiting_for_qq_login ? "取消等待登录"
    : state.running ? "监听中" : "开始监听";
  const listenButton = $("listen");
  listenButton.title = state.running ? "暂停监听" : $("listenLabel").textContent;
  listenButton.setAttribute("aria-label", listenButton.title);
  listenButton.setAttribute("aria-pressed", String(Boolean(state.running)));
  drawChannelLights();
  drawContacts();
  renderConversation();
  const error = (state.events || []).find((row) =>
    row.level === "error" && row.time >= (state.service_started_at || 0));
  if (error) {
    const id = String(error.time) + error.message;
    if (!stickyError && dismissedError !== id) alertError(error.message);
  }
  if ($("eventDialog").open) drawEvents();
}
async function refresh() {
  if (stopped) return;
  if (refreshPending) await refreshPending;
  if (stopped || refreshPending) return;
  refreshPending = fetchState().finally(() => {
    refreshPending = null;
  });
  return refreshPending;
}
async function fetchState() {
  try {
    state = await api("state");
    updateState();
    if ($("detailDialog").open) await loadDetail(selected, version);
  } catch (e) {
    setMonitor("工作台连接中断", "连接中断", "error");
    drawChannelLights(true);
    alertError(e.message || "工作台连接中断");
  }
}
function fillSettings() {
  const c = state.config;
  $("baseUrl").value = c.base_url || "";
  $("model").value = c.model || "";
  $("deepseekEffort").value = c.deepseek_chat_effort || "off";
  $("key").value = "";
  $("keyState").textContent = c.api_key_set
    ? "密钥已保存，可留空沿用。"
    : "本机模型可留空，远程接口按服务要求填写。";
  $("debounce").value = c.debounce_seconds ?? 2;
  $("chars").value = c.max_reply_chars ?? 300;
  $("persona").value = c.persona || "";
  $("rules").value = c.reply_rules || "";
  $("globalMode").value = c.mode || "preview";
  $("settingsForm").elements.qqScope.value = qqScope(c);
  $("includeSelectedWechat").checked = Boolean(c.include_selected_wechat);
  updateWechatScopeOption();
  $("qqPrivateProvider").value = c.qq_private_provider || "default";
  $("qqPrivateKeyState").textContent = c.qq_private_api_key_set
    ? "本机已配置 GLM 专用密钥。" : "本机尚未配置 GLM 专用密钥。";
  $("qqCharacter").value = c.qq_private_persona || "";
}
function updateWechatScopeOption() {
  $("wechatScopeOption").hidden = $("selectedChats").checked;
}
for (const input of document.querySelectorAll('input[name="qqScope"]')) {
  input.addEventListener("change", updateWechatScopeOption);
}
function drawEvents() {
  const el = $("events");
  el.replaceChildren();
  if (!(state.events || []).length)
    el.append(node("p", "emptySmall", "暂无运行记录。"));
  for (const j of (state.jobs || []).filter((j) => j.status === "unknown")) {
    const row = node("div", "resultRow", j.display_name + " · 发送待核对");
    row.append(actionButton("核对结果", "", () => runJob("reconcile", j.id)));
    el.append(row);
  }
  for (const e of state.events || []) {
    const row = node("div", "logRow " + (e.level === "error" ? "error" : ""));
    row.append(node("div", "stamp", when(e.time)), node("p", "", e.message));
    el.append(row);
  }
}
const channelStates = {};
function channelStatus(p) {
  const raw = channelStates[p] || state.platform_status?.[p] || (p === "qq" ? state.qq_status : null);
  return raw?.status && typeof raw.status === "object" ? raw.status : raw;
}
function drawChannelLights(disconnected = false) {
  for (const p of ["wechat", "qq"]) {
    const x = disconnected ? null : channelStatus(p);
    const connected = x?.isolated_logged_in === true && (x.database_ready === true || x.receiver_ready === true);
    const label = !x ? "待检查" : connected ? "已连接" : "未就绪";
    const lamp = $("light-" + p);
    lamp.dataset.state = !x ? "unknown" : connected ? "live" : "idle";
    lamp.textContent = platformName[p] + " " + label;
    lamp.title = platformName[p] + "收发连接" + label;
  }
}
function drawChannels() {
  const list = $("channels");
  list.replaceChildren();
  for (const p of ["wechat", "qq"]) {
    const raw =
      channelStates[p] ||
      state.platform_status?.[p] ||
      (p === "qq" ? state.qq_status : null);
    const x = raw?.status && typeof raw.status === "object" ? raw.status : raw;
    const box = node("section", "channel"),
      line = node("div", "line"),
      actions = node("div", "actions");
    const label = !raw
      ? "尚未检查"
      : x.isolated_logged_in === true
        ? "隔离端已登录"
        : x.isolated_logged_in === false
          ? "等待隔离端登录"
          : "已获取状态";
    line.append(node("h3", "", platformName[p]), node("span", "tag", label));
    box.append(line);
    for (const [path, txt] of [
      ["platform-status", "检查连接"],
      ["platform-start", "启动隔离端"],
    ]) {
      actions.append(
        actionButton(txt, "", async () => {
          channelStates[p] = await api(path, { platform: p });
          drawChannels();
          document.dispatchEvent(new CustomEvent("channel-updated", {detail:p}));
        }),
      );
    }
    let panel = x?.isolation_panel_url || x?.action_required?.url;
    if (!panel && p === "qq") panel = "http://127.0.0.1:14960/";
    if (panel) {
      let url;
      try {
        url = new URL(panel);
      } catch {}
      if (
        url &&
        url.protocol === "http:" &&
        ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
      ) {
        const anchor = node("a", "", "打开登录面板 ↗");
        anchor.href = url.href;
        anchor.target = "_blank";
        anchor.rel = "noopener";
        actions.append(anchor);
      }
    }
    box.append(actions);
    if (x?.action_required?.message)
      box.append(node("p", "planBody", x.action_required.message));
    if (raw) {
      const details = node("details");
      details.append(
        node("summary", "", "连接详情"),
        node("pre", "", JSON.stringify(raw, null, 2)),
      );
      box.append(details);
    }
    list.append(box);
  }
}
document
  .querySelectorAll("[data-open]")
  .forEach((b) =>
    b.addEventListener("click", () => openDialog(b.dataset.open)),
  );
document
  .querySelectorAll("[data-close]")
  .forEach((b) =>
    b.addEventListener("click", () => b.closest("dialog").close()),
  );
for (const b of document.querySelectorAll("[data-filter]"))
  b.addEventListener("click", () => {
    filterPlatform = b.dataset.filter;
    for (const t of document.querySelectorAll("[data-filter]"))
      t.setAttribute("aria-pressed", String(t === b));
    drawContacts();
  });
for (const b of document.querySelectorAll("[data-view]"))
  b.addEventListener("click", () => {
    view = b.dataset.view;
    for (const t of document.querySelectorAll("[data-view]"))
      t.setAttribute("aria-pressed", String(t === b));
    drawStream();
  });
$("filter").addEventListener("input", drawContacts);
$("manageScope").onclick = () => {
  $("addDialog").close();
  openDialog("settingsDialog");
  $("settingsForm").querySelector('[name="qqScope"]:checked')?.focus();
};
$("clearError").onclick = () => {
  const e = (state.events || []).find((row) => row.level === "error");
  dismissedError = e ? String(e.time) + e.message : "";
  alertError("");
};
$("listen").onclick = () =>
  perform($("listen"), async () => {
    await api(state.running || state.waiting_for_qq_login ? "stop" : "start", {});
    await refresh();
  });
$("policyForm").onsubmit = (e) => {
  e.preventDefault();
  const id = selected;
  perform($("policySave"), async () => {
    await api("contact-policy", {
      contact_id: id,
      mode: $("policyMode").value,
      persona: $("policyPersona").value,
      relationship: $("relationship").value,
    });
    policyStamp = null;
    await refresh();
    notify("已保存会话策略");
  });
};
$("takeover").onclick = () =>
  perform($("takeover"), async () => {
    await api("contact-policy", { contact_id: selected, mode: "paused" });
    policyStamp = null;
    await refresh();
    notify("已接管此会话");
  });
$("removeContact").onclick = () =>
  perform($("removeContact"), async () => {
    await api("contact-remove", { contact_id: selected });
    await refresh();
    notify("会话已移出工作台");
  });
$("settingsForm").onsubmit = (e) => {
  e.preventDefault();
  perform($("saveSettings"), async () => {
    await api("config", {
      base_url: $("baseUrl").value,
      model: $("model").value,
      deepseek_chat_effort: $("deepseekEffort").value,
      api_key: $("key").value,
      mode: $("globalMode").value,
      qq_all_friends: $("allFriends").checked,
      qq_all_private: $("allPrivate").checked,
      include_selected_wechat: $("includeSelectedWechat").checked,
      qq_private_provider: $("qqPrivateProvider").value,
      qq_private_persona: $("qqCharacter").value,
      debounce_seconds: Number($("debounce").value),
      max_reply_chars: Number($("chars").value),
      persona: $("persona").value,
      reply_rules: $("rules").value,
    });
    $("key").value = "";
    await refresh();
    $("settingsDialog").close();
    notify("工作台设置已保存");
  });
};
$("trialForm").onsubmit = (e) => {
  e.preventDefault();
  perform($("trialRun"), async () => {
    const res = await api("model-test", {
        platform: $("trialPlatform").value,
        text: $("trialText").value,
      }),
      p = res.plan;
    $("trialResult").textContent = [
      actionName[p.action],
      p.reason,
      ...(p.bubbles || []).map((b) => "· " + b.text),
    ]
      .filter(Boolean)
      .join("\n");
  });
};
$("searchForm").onsubmit = (e) => {
  e.preventDefault();
  perform($("searchSubmit"), async () => {
    clearNode("searchResults");
    const p = $("searchPlatform").value,
      q = $("query").value;
    const res = await api("search", { platform: p, query: q }),
      list = Array.isArray(res) ? res : res.contacts || res.results || [];
    const issue = res.ui_issue || res.ui_search_issue;
    if (issue)
      $("searchResults").append(
        node(
          "p",
          "alertText",
          typeof issue === "string" ? issue : JSON.stringify(issue),
        ),
      );
    if (!list.length)
      $("searchResults").append(
        node("p", "emptySmall", "没有找到匹配对象。可用完整名称再试。"),
      );
    for (const c of list) {
      const row = node("div", "resultRow"),
        text = node("div", "truncate");
      text.append(
        node("strong", "", c.display_name || c.name || c.contact_id),
        node(
          "small",
          "",
          (c.kind === "group" ? "群聊" : "私聊") + " · " + c.contact_id,
        ),
      );
      const add = actionButton("添加", "", async () => {
        const result = await api("contact-add", {
          platform: p,
          contact_id: c.contact_id,
          kind: c.kind || "private",
          display_name: c.display_name || c.name,
        });
        filterPlatform = "all";
        $("filter").value = "";
        document
          .querySelectorAll("[data-filter]")
          .forEach((t) =>
            t.setAttribute("aria-pressed", String(t.dataset.filter === "all")),
          );
        await refresh();
        setSelection(result.contact?.contact_id || c.contact_id);
        drawContacts();
        $("addDialog").close();
        notify("已添加会话");
      });
      add.disabled = !c.contact_id;
      row.append(text, add);
      $("searchResults").append(row);
    }
  });
};
$("shutdown").onclick = () =>
  perform($("shutdown"), async () => {
    await api("shutdown", {});
    stopped = true;
    document.dispatchEvent(new Event("workbench-stopped"));
    $("settingsDialog").close();
    $("listen").disabled = true;
    setMonitor("服务已退出", "服务已退出", "idle");
    drawChannelLights(true);
    notify("后台服务已退出");
  });
refresh();
setInterval(() => {
  if (!document.hidden) refresh();
}, 1800);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
