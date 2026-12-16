
"use strict";

(() => {
  const pane = $("accountPane"), scroll = $("windowScroll");
  const image = $("accountImage"), picker = $("sourcePicker");
  const savedTab = sessionStorage.getItem("workbench.account");
  let platform = savedTab === "qq" ? "qq" : "wechat";
  let chosen = null, windows = [], listAt = 0, generation = 0, timer, aborter, objectUrl = "";
  let zoomed = false, expanded = false, posting = false;
  const preferred = {}, probes = {}, checked = {}, statusErrors = {};

  function statusFor(p) {
    return channelStatus(p) || {};
  }
  function status(text, kind) {
    const indicator = $("accountStatus");
    if (indicator.textContent !== text) {
      if (kind === "live") indicator.replaceChildren("实时", node("span", "sr-only", "画面"));
      else indicator.textContent = text;
    }
    indicator.dataset.state = kind || "";
    $("stageNote").hidden = kind !== "live";
    if (kind === "live") $("stageNote").textContent = chosen?.kind === "panel"
      ? "隔离客户端 · 可点击操作" : "桌面客户端 · 实时预览";
  }
  function availableOnScreen() {
    return !stopped && !document.hidden && pane.getClientRects().length > 0;
  }
  function clearImage() {
    image.removeAttribute("src");
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = "";
    scroll.hidden = true;
    $("stageNote").hidden = true;
    $("zoomWindow").hidden = true;
  }
  function empty(title, hint = "", connect = false) {
    clearImage();
    $("windowEmpty").hidden = false;
    $("windowMessage").textContent = title;
    $("windowHint").textContent = hint;
    $("connectAccount").hidden = !connect;
    $("connectAccount").textContent = "连接" + platformName[platform];
    const panel = statusFor(platform);
    let link = null;
    if (connect && (panel.online || panel.isolation_panel_online)) {
      try {
        const url = new URL(panel.isolation_panel_url || panel.panel_url);
        if (["http:", "https:"].includes(url.protocol) && ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname))
          link = url.href;
      } catch { /* A connector can be offline before it has a panel URL. */ }
    }
    $("panelLink").hidden = !link;
    if (link) $("panelLink").href = link;
    else $("panelLink").removeAttribute("href");
  }
  function setSource(next) {
    if (chosen?.id === next?.id && chosen?.minimized === next?.minimized) return;
    chosen = next || null;
    clearImage();
    $("focusWindow").hidden = chosen?.kind !== "desktop";
    scroll.scrollTo(0, 0);
  }
  function paintSources(rows) {
    windows = rows;
    const wanted = preferred[platform] || chosen?.id;
    const next = rows.find((w) => w.id === wanted) || rows[0];
    if (picker.dataset.rows !== JSON.stringify(rows)) {
      picker.replaceChildren(...rows.map((w) => new Option(w.label + (w.minimized ? " · 已最小化" : ""), w.id)));
      picker.dataset.rows = JSON.stringify(rows);
    }
    picker.hidden = rows.length < 2;
    setSource(next);
    if (chosen) picker.value = chosen.id;
    $("sourceLabel").textContent = chosen?.label || "本机客户端";
  }
  function schedule(token, delay) {
    if (token === generation && availableOnScreen()) timer = setTimeout(() => tick(token), delay);
  }
  async function tick(token) {
    if (token !== generation || !availableOnScreen()) return;
    const controller = new AbortController();
    aborter = controller;
    let delay = 1850;
    try {
      if (!listAt || Date.now() - listAt > 12500) {
        const found = await api("windows?platform=" + platform);
        if (token !== generation) return;
        paintSources(found.windows);
        listAt = Date.now();
      }
      if (!chosen) {
        if (!probes[platform] && Date.now() - (checked[platform] || 0) > 30000) probe(platform);
        status(probes[platform] ? "正在检查" : "未连接", "waiting");
        const panel = statusFor(platform);
        empty(probes[platform] ? "正在查找" + platformName[platform] + "窗口" : "未找到" + platformName[platform] + "窗口",
          panel.action_required?.message || statusErrors[platform] || "打开桌面客户端，或连接本机隔离客户端。", !probes[platform]);
        listAt = 0;
        delay = 5500;
        return;
      }
      if (chosen.minimized) {
        status("已最小化", "waiting");
        empty("窗口已最小化", "点下方「在桌面打开」恢复画面。");
        listAt = 0;
        return;
      }
      const query = new URLSearchParams({platform, source:chosen.id});
      const response = await fetch("/api/account-frame?" + query, {cache:"no-store", signal:controller.signal});
      if (!response.ok) {
        const err = await response.json();
        throw new Error(err.error || "读取账号画面失败");
      }
      const blob = await response.blob();
      if (token !== generation) return;
      const next = URL.createObjectURL(blob), ready = new Image();
      ready.src = next;
      try { await ready.decode(); } catch (error) { URL.revokeObjectURL(next); throw error; }
      if (token !== generation) { URL.revokeObjectURL(next); return; }
      const previous = objectUrl;
      objectUrl = next;
      image.src = next;
      const portrait = ready.naturalWidth / ready.naturalHeight < 0.68;
      if (scroll.classList.contains("portrait") !== portrait) {
        scroll.classList.toggle("portrait", portrait);
        setZoom(false);
      }
      image.alt = platformName[platform] + "实时窗口";
      image.classList.toggle("interactive", chosen.kind === "panel");
      image.title = chosen.kind === "panel" ? "点击画面可操作隔离客户端" : "实时画面，可在下方打开桌面客户端";
      if (previous) URL.revokeObjectURL(previous);
      $("windowEmpty").hidden = true;
      scroll.hidden = false;
      $("zoomWindow").hidden = false;
      status("实时画面", "live");
    } catch (error) {
      if (token !== generation || controller.signal.aborted) return;
      status("画面中断", "error");
      empty("未能读取账号画面", error.message);
      if (chosen?.kind === "panel" && Date.now() - (checked[platform] || 0) > 30000) probe(platform);
      listAt = 0;
      delay = 5500;
    } finally {
      if (aborter === controller) aborter = null;
      schedule(token, delay);
    }
  }
  function restart({reset = false} = {}) {
    generation++;
    clearTimeout(timer);
    aborter?.abort();
    listAt = 0;
    if (reset) {
      chosen = null;
      windows = [];
      picker.hidden = $("focusWindow").hidden = true;
      $("sourceLabel").textContent = "本机客户端";
      status("正在检查");
      empty("正在查找" + platformName[platform] + "窗口");
    }
    if (availableOnScreen()) tick(generation);
  }
  async function probe(p, force = false) {
    if (probes[p]) return probes[p];
    if (Date.now() - (checked[p] || 0) < 30000 && !force) return;
    checked[p] = Date.now();
    const task = api("platform-status", {platform:p})
      .then((raw) => { channelStates[p] = raw; delete statusErrors[p]; drawChannelLights(); })
      .catch((error) => { statusErrors[p] = error.message; })
      .finally(() => {
        delete probes[p];
        if (p === platform && availableOnScreen()) restart();
      });
    probes[p] = task;
    return task;
  }
  function setZoom(value) {
    zoomed = value;
    scroll.classList.toggle("zoomed", value);
    $("zoomWindow").setAttribute("aria-pressed", String(value));
    $("zoomWindow").querySelector("span").textContent = scroll.classList.contains("portrait")
      ? (value ? "阅读尺寸" : "完整画面") : (value ? "适应窗口" : "原始尺寸");
    scroll.scrollTo(0, 0);
  }
  function tab(p) {
    platform = p;
    sessionStorage.setItem("workbench.account", p);
    setZoom(false);
    document.querySelectorAll("[data-account]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.account === p)));
    restart({reset:true});
    if (availableOnScreen()) probe(p);
  }
  document.querySelectorAll("[data-account]").forEach((b) => b.addEventListener("click", () => tab(b.dataset.account)));
  picker.onchange = () => {
    preferred[platform] = picker.value;
    setSource(windows.find((w) => w.id === picker.value));
    setZoom(false);
    restart();
  };
  $("refreshWindow").onclick = () => { restart(); probe(platform, true); };
  $("zoomWindow").onclick = () => setZoom(!zoomed);
  $("focusWindow").onclick = () => perform($("focusWindow"), async () => {
    const result = await api("window-focus", {platform, source:chosen?.id});
    notify(result.message);
    restart();
  });
  image.onclick = async (event) => {
    if (chosen?.kind !== "panel" || posting || !objectUrl || !image.naturalWidth) return;
    const box = image.getBoundingClientRect();
    const x = Math.floor((event.clientX - box.left) / box.width * image.naturalWidth);
    const y = Math.floor((event.clientY - box.top) / box.height * image.naturalHeight);
    const p = platform;
    posting = true;
    try { await api("window-click", {platform:p, source:"panel", x, y}); }
    catch (error) { alertError(error.message); }
    finally { posting = false; if (p === platform) restart(); }
  };
  $("connectAccount").onclick = () => perform($("connectAccount"), async () => {
    const p = platform;
    channelStates[p] = await api("platform-start", {platform:p});
    if (p === platform) { restart(); await probe(p, true); }
  });
  function expand(value) {
    expanded = value;
    pane.classList.toggle("expanded", value);
    document.body.classList.toggle("hasExpanded", value);
    for (const el of document.querySelectorAll(".operatorPane,.bar,.mobileNav")) el.inert = value;
    $("expandAccount").setAttribute("aria-pressed", String(value));
    $("expandAccount").ariaLabel = $("expandAccount").title = value ? "收起账号窗口" : "展开账号窗口";
    $("expandAccount").focus();
  }
  $("expandAccount").onclick = () => expand(!expanded);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && expanded) expand(false); });
  function visibleChanged() {
    restart();
    if (availableOnScreen()) probe(platform);
  }
  document.querySelectorAll("[data-pane]").forEach((b) => b.addEventListener("click", () => {
    $("desk").dataset.mobile = b.dataset.pane;
    document.querySelectorAll("[data-pane]").forEach((t) => t.setAttribute("aria-pressed", String(t === b)));
    visibleChanged();
  }));
  document.addEventListener("visibilitychange", visibleChanged);
  document.addEventListener("channel-updated", (event) => { if (event.detail === platform) restart(); });
  document.addEventListener("workbench-stopped", () => {
    restart({reset:true});
    status("服务已退出");
    empty("工作台服务已退出", "重新打开工作台即可查看账号窗口。");
  });
  matchMedia("(max-width:790px)").addEventListener("change", visibleChanged);
  window.addEventListener("pagehide", () => { generation++; clearTimeout(timer); aborter?.abort(); clearImage(); });
  window.addEventListener("pageshow", (event) => { if (event.persisted) visibleChanged(); });
  tab(platform);
})();
