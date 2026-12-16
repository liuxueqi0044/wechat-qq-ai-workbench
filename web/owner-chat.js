"use strict";

(() => {
  const dialog = $("ownerDialog");
  const input = $("ownerText");
  const scope = $("ownerScope");
  const send = $("ownerSend");
  const feed = $("ownerFeed");
  const scopeLabels = { all: "微信和 QQ", qq: "QQ 私聊", wechat: "微信私聊" };
  const draftKey = "workbench.owner-chat.draft";
  const stamp = new Intl.DateTimeFormat("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  });
  let current = null;
  let pending = null;
  let busy = false;
  let expiryTimer = null;

  const saved = JSON.parse(sessionStorage.getItem(draftKey) || "null");
  if (saved && typeof saved.text === "string" && Object.hasOwn(scopeLabels, saved.scope)) {
    input.value = saved.text;
    scope.value = saved.scope;
    if (typeof saved.request_id === "string" && saved.request_id)
      pending = { text: input.value.trim(), default_scope: scope.value, request_id: saved.request_id };
  }

  function saveDraft() {
    if (pending && (pending.text !== input.value.trim() || pending.default_scope !== scope.value))
      pending = null;
    sessionStorage.setItem(draftKey, JSON.stringify({
      text: input.value, scope: scope.value, request_id: pending?.request_id || null,
    }));
  }

  function controls() {
    input.readOnly = busy;
    scope.disabled = busy;
    send.disabled = busy || !current || !input.value.trim();
    $("ownerRefresh").disabled = busy;
    dialog.querySelectorAll(".ownerRuleRemove, [data-example]").forEach(button => {
      button.disabled = busy;
    });
  }

  function showView(view) {
    $("ownerLayout").dataset.view = view;
    dialog.querySelectorAll("[data-owner-view]").forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.ownerView === view));
    });
  }

  function ruleMeta(rule) {
    const meta = node("div", "ownerRuleMeta");
    meta.append(node("span", "ownerRuleScope", scopeLabels[rule.scope]),
      node("span", "", rule.expires_at ? stamp.format(rule.expires_at * 1000) + " 到期" : "长期"));
    return meta;
  }

  function renderRules() {
    clearTimeout(expiryTimer);
    if (!current) return;
    const now = Date.now() / 1000;
    const rules = current.rules.filter(rule => !rule.expires_at || rule.expires_at > now);
    const items = rules.map(rule => {
      const item = node("li");
      const remove = node("button", "ownerRuleRemove", "移除");
      remove.type = "button";
      remove.setAttribute("aria-label", "移除设定 " + rule.text);
      remove.disabled = busy;
      remove.addEventListener("click", () => run("正在移除设定…",
        () => api("owner-rule-remove", { id: rule.id }), { done: "设定已移除。" }));
      item.append(ruleMeta(rule), node("p", "", rule.text), remove);
      return item;
    });
    $("ownerRules").replaceChildren(...items);
    $("ownerRuleCount").textContent = String(rules.length);
    $("ownerRulesEmpty").hidden = rules.length > 0;
    const nextExpiry = Math.min(...rules.filter(rule => rule.expires_at).map(rule => rule.expires_at));
    if (dialog.open && Number.isFinite(nextExpiry))
      expiryTimer = setTimeout(renderRules, Math.min(2147483647, Math.ceil((nextExpiry - now) * 1000) + 20));
  }

  function renderTurn(message) {
    const turn = node("div", "ownerTurn " + (message.role === "user" ? "user" : "assistant"));
    const meta = node("div", "ownerTurnMeta");
    meta.append(node("strong", "", message.role === "user" ? "你" : "模型"));
    if (message.timestamp) {
      const time = node("time", "", stamp.format(message.timestamp * 1000));
      time.dateTime = new Date(message.timestamp * 1000).toISOString();
      meta.append(time);
    }
    turn.append(meta, node("p", "ownerBubble", message.text));
    if (message.changes?.length) {
      const details = node("details", "ownerTurnChange");
      details.append(node("summary", "", "已变更 " + message.changes.length + " 项设定"));
      for (const { before, after } of message.changes) {
        const group = node("div", "ownerChangeGroup");
        const versions = before && after ? [["修改前", before], ["修改后", after]] :
          before ? [["已移除", before]] : [["已新增", after]];
        for (const [label, rule] of versions) {
          const meta = ruleMeta(rule);
          meta.prepend(node("strong", "", label));
          group.append(meta, node("p", "", rule.text));
        }
        details.append(group);
      }
      turn.append(details);
    }
    return turn;
  }

  function render(state, scroll) {
    const atEnd = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 40;
    current = state;
    if (pending && state.messages.some(message => message.request_id === pending.request_id && message.role === "assistant")) {
      pending = null;
      input.value = "";
      saveDraft();
    }
    $("ownerIntro").hidden = Boolean(state.messages.length);
    $("ownerMessages").replaceChildren(...state.messages.map(renderTurn));
    renderRules();
    if (scroll || atEnd) feed.scrollTop = feed.scrollHeight;
  }

  async function run(label, action, { scroll = false, read = false, done = "" } = {}) {
    if (busy) return;
    busy = true;
    controls();
    $("ownerStatus").textContent = label;
    $("ownerError").replaceChildren();
    try {
      const state = await action();
      render(state, scroll);
      $("ownerStatus").textContent = done;
    } catch (error) {
      $("ownerStatus").textContent = "";
      $("ownerError").textContent = (read ? "加载失败。 " : "操作未确认。 ") + error.message;
      if (read) {
        const retry = node("button", "ownerRetry", "重新加载");
        retry.type = "button";
        retry.addEventListener("click", load);
        $("ownerError").append(" ", retry);
      }
    } finally {
      busy = false;
      controls();
    }
  }

  function load() {
    return run("正在读取沟通记录…", () => api("owner-chat"), { read: true, scroll: !current });
  }

  function open() {
    if (!dialog.open) {
      showView("chat");
      openDialog("ownerDialog");
    }
    load();
  }

  $("openOwnerChat").addEventListener("click", () => {
    if (!location.hash) history.replaceState(null, "", "#owner-chat");
    open();
  });
  $("ownerRefresh").addEventListener("click", load);
  function clearDialogHash() {
    if (location.hash === "#owner-chat") history.replaceState(null, "", location.pathname + location.search);
  }
  dialog.querySelector("[data-close]").addEventListener("click", clearDialogHash, { capture: true });
  dialog.addEventListener("cancel", clearDialogHash);
  dialog.addEventListener("close", () => { if (!dialog.open) clearTimeout(expiryTimer); });
  window.addEventListener("hashchange", () => { if (location.hash === "#owner-chat") open(); });
  dialog.querySelectorAll("[data-owner-view]").forEach(button => {
    button.addEventListener("click", () => showView(button.dataset.ownerView));
  });
  dialog.querySelectorAll("[data-example]").forEach(button => {
    button.addEventListener("click", () => {
      if (input.value.trim()) return input.focus();
      input.value = button.dataset.example;
      saveDraft();
      controls();
      input.focus();
    });
  });
  input.addEventListener("input", () => { saveDraft(); controls(); });
  scope.addEventListener("change", saveDraft);
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing && !send.disabled) {
      event.preventDefault();
      $("ownerForm").requestSubmit();
    }
  });
  $("ownerForm").addEventListener("submit", event => {
    event.preventDefault();
    if (busy || !current || !input.value.trim()) return;
    if (!pending) {
      pending = { text: input.value.trim(), default_scope: scope.value, request_id: crypto.randomUUID() };
      saveDraft();
    }
    run("模型正在阅读你的要求…", () => api("owner-chat", pending), { scroll: true });
  });
  if (location.hash === "#owner-chat") open();
})();
