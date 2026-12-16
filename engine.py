"""Coordinate model plans and keep all real desktop I/O on one serialized path."""

# Worker and adapter boundaries surface unexpected failures in the workbench.
# In particular, any exception after a send intent must preserve its unknown outcome.
# ruff: noqa: BLE001

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import provider
from config import QQ_GLM_BASE_URL, QQ_GLM_MODEL, contact_policy
from mcp_transport import MessagingClient, QQError
from owner_chat import OwnerChat
from provider import ModelError, generate_plan
from storage import QQ_EDITOR_BLOCKS, QQ_RETRYABLE_WINDOW_ERRORS, QQ_SEND_BUSY, QQ_SUPERSEDED, SUPERSEDED_LABEL


IMAGE_CACHE_RETRY_SECONDS = (2, 4, 8)
IMAGE_CACHE_RECHECK_SECONDS = 60
IMAGE_CACHE_TIMEOUT_SECONDS = 30 * 60
IMAGE_READ_ERRORS = {
    "image_reference_unavailable": "这条消息缺少可核对的图片信息",
    "image_unreadable": "图片损坏、过大或格式无法读取",
    "image_not_in_message": "在原来信中找不到这张图片",
}


class ImageUnavailable(ModelError):
    """An attachment could not be read, but the rest of the message is usable."""


class CachedImagePending(ImageUnavailable):
    """QQ knows the attachment identity but hasn't supplied the file yet."""


def _has_incoming_text(entry):
    # storage.message_content appends this label even to a photo with no caption.
    text = entry.get("text") or ""
    count = entry.get("image_count", 0)
    if count > 0:
        text = text.removesuffix(f"［图片 {count} 张］")
    return bool(text.strip()) and text.strip() != "［非文字消息，内容无法读取］"


def platform_of(contact):
    return contact.get("platform") or contact["contact_id"].split(":", 1)[0]


def qq_feed_scope(config):
    if config.get("qq_all_private"):
        return "private"
    if config.get("qq_all_friends"):
        return "friends"
    return None


def selected_wechat(config):
    if not config.get("include_selected_wechat"):
        return []
    return [c for c in config["contacts"] if platform_of(c) == "wechat" and c["kind"] == "private"]


def model_provider(config, platform, kind):
    if platform == "qq" and kind == "private":
        return config.get("qq_private_provider", "default")
    return "default"


def target_args(contact):
    cid = contact["contact_id"]
    if platform_of(contact) == "wechat":
        cid = cid.removeprefix("wechat:" + contact["kind"] + ":")
    return {"contact_id": cid, "kind": contact["kind"]}


class Engine:
    def __init__(self, config, store, client=None, model=None, summarizer=None):
        self.config, self.store = config, store
        self.owner_chat = OwnerChat(store)
        self.client = client or MessagingClient()
        self.model = model or generate_plan
        self.summarizer = summarizer or provider.summarize_contact
        self.memory_account = None
        self._memory_locks = {}
        self.lock = threading.RLock()
        self.worker_lock = threading.Lock()
        self.workers = {}
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.threads = []
        self.running = False
        self.phase = "未启用"
        self.qq_status = None
        self.platform_status = {}
        self.blocked = set()
        self.wechat_receipts = {}
        self.qq_receipts = {}
        self.baselined = set()
        self.active = None
        self.since = 0
        self.contact_since = {}
        self.qq_peers = {c["contact_id"]: c for c in self.store.qq_sessions("private")}
        self.feed_cursor = None
        self.friend_count = None
        self.feed_retry_at = 0

    def state(self):
        cfg = self.config.public()
        sessions = []
        scope = qq_feed_scope(cfg)
        if scope:
            overrides = {c["contact_id"]: c for c in cfg["contacts"]}
            rows = [dict(c, **overrides.get(c["contact_id"], {}))
                    for c in self.store.qq_sessions(scope)]
            if scope == "private":
                seen = {c["contact_id"] for c in rows}
                rows.extend(dict(c, **self.store.session(c["contact_id"]))
                            for c in cfg["contacts"] if platform_of(c) == "qq" and c["kind"] == "private"
                            and c["contact_id"] not in seen)
            qq_count = len(rows)
            rows.extend(dict(c, **self.store.session(c["contact_id"])) for c in selected_wechat(cfg))
        else:
            rows = [dict(c, **self.store.session(c["contact_id"])) for c in cfg["contacts"]]
        for c in rows:
            session = dict(c)
            session["platform"] = platform_of(c)
            if self._mode(c, cfg) == "paused":
                session["phase"] = "paused"
            if c["contact_id"] in self.qq_receipts and session["phase"] != "paused":
                session["phase"] = "unknown"
            elif c["contact_id"] in self.wechat_receipts and session["phase"] != "paused":
                session["phase"] = "unknown"
            elif c["contact_id"] in self.blocked and c["contact_id"] not in self.wechat_receipts:
                session["phase"] = "error"
            sessions.append(session)
        return {
            "config": cfg,
            "running": self.running,
            "phase": self.phase,
            "events": self.store.events(),
            "jobs": self.store.jobs(),
            "sessions": sessions,
            "qq_status": self.qq_status,
            "platform_status": dict(self.platform_status),
            "qq_friend_scope": {"enabled": scope == "friends",
                                "friend_count": self.friend_count if scope == "friends" else None,
                                "active_sessions": qq_count if scope == "friends" else 0},
            "qq_private_scope": {"enabled": scope == "private",
                                 "active_sessions": qq_count if scope == "private" else 0},
        }

    @staticmethod
    def _mode(c, cfg):
        mode = c.get("mode", "inherit")
        if mode == "inherit":
            mode = cfg.get("mode", "review")
        return "review" if mode == "preview" else mode

    def _model_key(self, route):
        if route == "default":
            return self.config.key()
        if route == QQ_GLM_MODEL:
            return self.config.qq_private_key()
        raise ValueError("QQ 私聊模型选择无效。")

    def model_settings(self, cfg):
        route = model_provider(cfg, cfg["platform"], cfg["kind"])
        if route == QQ_GLM_MODEL:
            cfg = dict(cfg, base_url=QQ_GLM_BASE_URL, model=QQ_GLM_MODEL)
        return cfg, self._model_key(route)

    def with_owner_rules(self, cfg):
        if cfg["kind"] != "private":
            return cfg
        rules = self.owner_chat.active_rules(cfg["platform"])
        return dict(cfg, owner_rules=rules) if rules else cfg

    def _call(self, platform, name, args):
        if platform not in ("qq", "wechat"):
            raise ValueError("未知聊天平台")
        return self.client.call(platform + "_" + name, args)

    def status_platform(self, platform):
        with self.lock:
            status = self._call(platform, "status", {})
            self.platform_status[platform] = status
            if platform == "qq":
                self.qq_status = status
                account = status.get("memory_account")
                if status.get("database_ready") and status.get("isolated_logged_in"):
                    if isinstance(account, str) and account:
                        if self.running and self.memory_account and self.memory_account != account:
                            self._fail("QQ 账号已切换，监听已暂停", ValueError("请为当前账号重新开始监听"))
                        self.store.set_memory_account(account)
                        self.memory_account = account
            return status

    def start_platform(self, platform):
        with self.lock:
            if self.running:
                raise ValueError("请先暂停监听，再重新连接客户端")
            self.platform_status[platform] = self._call(platform, "start", {})
            if platform == "qq":
                self.qq_status = self.platform_status[platform]
            return self.platform_status[platform]

    def status_qq(self):
        return self.status_platform("qq")

    def start_qq(self):
        return self.start_platform("qq")

    def search(self, platform, query, kind="all"):
        query = str(query).strip()
        if not query:
            raise ValueError("请输入联系人或群的名称")
        with self.lock:
            result = self._call(
                platform, "find_contacts", {"query": query, "kind": kind, "limit": 20}
            )
            contacts = []
            for item in result.get("contacts", []):
                c = dict(item, platform=platform)
                if platform == "wechat":
                    c["contact_id"] = f"wechat:{c['kind']}:{c['contact_id']}"
                contacts.append(c)
            return dict(result, contacts=contacts)

    def add_contact(self, values):
        with self.lock:
            if self.running:
                raise ValueError("请先暂停监听，再添加聊天对象")
            platform = values.get("platform", "qq")
            cid = str(values.get("contact_id", ""))
            kind = values.get("kind") or (
                cid.split(":")[1] if cid.count(":") >= 2 else "private"
            )
            if kind not in ("private", "group") or not cid:
                raise ValueError("请选择明确的联系人或群聊")
            if platform == "wechat" and not cid.startswith("wechat:" + kind + ":"):
                cid = f"wechat:{kind}:{cid}"
            entry = {"contact_id": cid, "kind": kind, "platform": platform}
            args = target_args(entry)
            if platform == "qq":
                args.pop("kind")
            bound = self._call(platform, "bind_target", args)
            if not bound.get("bound"):
                raise ValueError("插件未能核验所选对象")
            item = bound["contact"]
            entry["display_name"] = item.get("display_name") or item.get("name") or cid
            self.config.add_contact(entry)
            self.store.event("info", "已添加 " + entry["display_name"])
            return {"contact": entry}

    def update_contact(self, cid, values):
        with self.lock:
            cfg = self.config.get()
            if (self._known_qq_peer(cid, qq_feed_scope(cfg))
                    and all(c["contact_id"] != cid for c in cfg["contacts"])):
                entry = dict(self.qq_peers[cid], **contact_policy(values))
                self.store.set_qq_peer_policy(cid, entry)
                self.qq_peers[cid] = entry
            else:
                entry = self.config.update_contact(cid, values)
                cfg = self.config.get()
            if self.active is not None:
                self.active = cfg
            mode = self._mode(entry, cfg)
            self.store.invalidate(
                cid, "联系人设置已更新", "paused" if mode == "paused" else "idle", discard_held=True
            )
            return {"contact": entry}

    def _contact(self, cid):
        cfg = self.active or self.config.get()
        scope = qq_feed_scope(cfg)
        peer = self._known_qq_peer(cid, scope)
        for c in cfg["contacts"]:
            if c["contact_id"] == cid:
                if peer:
                    return dict(c, scope_source="qq_" + scope)
                return c
        if peer:
            return dict(peer, scope_source="qq_" + scope)
        # A removed target may still have an unconfirmed historical receipt.
        parts = cid.split(":", 2)
        if (
            len(parts) == 3
            and parts[0] in ("qq", "wechat")
            and parts[1] in ("private", "group")
        ):
            return {
                "contact_id": cid,
                "kind": parts[1],
                "platform": parts[0],
                "display_name": cid,
            }
        raise ValueError("找不到会话")

    def start(self, *, maintenance_cursor=None, maintenance_account=None, maintenance_wechat_since=None):
        with self.lock:
            resume = any(v is not None for v in (maintenance_cursor, maintenance_account, maintenance_wechat_since))
            if self.running:
                if resume:
                    raise ValueError("监听已经运行，无法重新应用维护游标。")
                return {"running": True}
            with self.worker_lock:
                busy = bool(self.workers)
            if any(t.is_alive() for t in self.threads) or busy:
                raise ValueError("上一轮监听正在结束，请稍后再次启动")
            cfg = self.config.get()
            scope = qq_feed_scope(cfg)
            if resume:
                if scope != "private":
                    raise ValueError("维护接续仅适用于全部 QQ 私聊监听。")
                if not all(isinstance(v, str) and v.strip() for v in (maintenance_cursor, maintenance_account)):
                    raise ValueError("维护接续需要同时提供原监听游标和 QQ 账号标识。")
                if maintenance_wechat_since is not None and (
                    type(maintenance_wechat_since) is not int or not 0 < maintenance_wechat_since <= time.time()
                ):
                    raise ValueError("微信维护接续时间无效。")
            if not cfg["contacts"] and not scope:
                raise ValueError("请先添加聊天对象")
            self.stop_event = threading.Event()
            self.active = cfg
            self.phase = "正在接续维护前的私聊监听" if resume else "正在建立新消息基线"
            try:
                self.store.discard_pending()
                self.baselined.clear()
                self.contact_since.clear()
                self.blocked = self.store.uncertain_contacts()
                self.qq_receipts.clear()
                self.wechat_receipts = {cid: (0, 2, "") for cid in self.blocked if cid.startswith("wechat:")}
                self.feed_cursor = None
                self.friend_count = None
                self.feed_retry_at = 0
                if scope:
                    self._model_key(model_provider(cfg, "qq", "private"))
                    self._check_platform("qq")
                    if resume:
                        if self.qq_status.get("memory_account") != maintenance_account:
                            raise ValueError("当前登录 QQ 账号与维护前不同，无法接续原监听。")
                        self.feed_cursor = maintenance_cursor
                    for cid in tuple(self.blocked):
                        if self._known_qq_peer(cid, scope):
                            # A deliberate stop/start establishes a new baseline. Only a
                            # continuous handover may restore the preceding listening gap.
                            self.qq_receipts[cid] = (0, 2, 0 if resume else time.time())
                            self._release_superseded_qq_send(self._contact(cid))
                    if scope == "private" and self.memory_account:
                        self._retire_qq_notices()
                    self._read_qq_feed()
                    ready = self.friend_count
                    faults = []
                    if any(self._known_qq_peer(cid, scope) for cid in self.blocked):
                        faults.append("部分会话有不确定的发送结果，已单独暂停")
                    notice = ("已监听全部 QQ 私聊，收到新消息时自动建立会话"
                              if scope == "private" else f"已监听全部 QQ 好友私聊，当前 {ready} 位好友")
                    wechat = selected_wechat(cfg)
                    if wechat:
                        wx_ready, wx_faults = self._prepare_selected(dict(cfg, contacts=wechat), maintenance_wechat_since)
                        faults.extend(wx_faults)
                        notice += f"；同时监听 {wx_ready} 个已选微信私聊"
                else:
                    ready, faults = self._prepare_selected(cfg)
                    notice = f"已启动监听，共 {ready} 个会话"
                if self.stop_event.is_set():
                    return {"running": False}
                if not ready and not scope:
                    raise ValueError(
                        "；".join(dict.fromkeys(faults)) or "没有可监听的会话"
                    )
                self.running = True
                self.phase = "监听中"
                self.threads = [
                    threading.Thread(target=self._poll, daemon=True, name="inbox"),
                    threading.Thread(
                        target=self._respond,
                        args=(True,),
                        daemon=True,
                        name="scheduler",
                    ),
                ]
                if scope and selected_wechat(cfg):
                    self.threads.append(threading.Thread(target=self._poll, args=(True,),
                                                         daemon=True, name="wechat-inbox"))
                for t in self.threads:
                    t.start()
                if resume:
                    notice += "。已从维护前的游标接续。"
                self.store.event("info", notice)
                return {
                    "running": True,
                    "ready_contacts": ready,
                    "warnings": list(dict.fromkeys(faults)),
                    **({"maintenance_resumed": True} if resume else {}),
                }
            except Exception as exc:
                self._fail("启用失败", exc)
                raise

    def _check_platform(self, platform):
        status = self.status_platform(platform)
        if not all(status.get(k) for k in ("database_ready", "isolation_mode", "isolated_logged_in")):
            label = "微信" if platform == "wechat" else "QQ"
            raise ValueError(label + " 隔离客户端未就绪，请检查连接和登录")

    def _prepare_selected(self, cfg, resume_since=None):
        faults = []
        if any(c["contact_id"] in self.blocked and c["contact_id"] not in self.wechat_receipts for c in cfg["contacts"]):
            faults.append("存在不确定的发送结果，请先核对原记录")
            self.store.event("error", faults[-1])
        available = [c for c in cfg["contacts"] if
                     c["contact_id"] not in self.blocked or c["contact_id"] in self.wechat_receipts]
        by_provider = {}
        for c in available:
            if self._mode(c, cfg) != "paused":
                route = model_provider(cfg, platform_of(c), c["kind"])
                by_provider.setdefault(route, []).append(c)
        for route, contacts in by_provider.items():
            try:
                self._model_key(route)
            except (ValueError, OSError) as exc:
                faults.append(self._error(exc))
                for c in contacts:
                    self._block(c, exc)
        available = [c for c in available if
                     c["contact_id"] not in self.blocked or c["contact_id"] in self.wechat_receipts]
        for platform in dict.fromkeys(platform_of(c) for c in available):
            try:
                self._check_platform(platform)
            except Exception as exc:
                faults.append(self._error(exc))
                self.platform_status[platform] = dict(
                    self.platform_status.get(platform, {}), error=self._error(exc))
                for c in available:
                    if platform_of(c) == platform:
                        self._block(c, exc)
        self.since = int(time.time())
        ready = 0
        for contact in available:
            if self.stop_event.is_set():
                break
            if contact["contact_id"] in self.blocked and contact["contact_id"] not in self.wechat_receipts:
                continue
            try:
                cid = contact["contact_id"]
                if resume_since is not None and self.store.cursor(cid) is not None:
                    self.contact_since[cid] = resume_since
                    while self._refresh(contact) and not self.stop_event.is_set():
                        pass
                    self.baselined.add(cid)
                else:
                    self._baseline(contact)
                ready += 1
            except Exception as exc:
                faults.append(self._error(exc))
                self._block(contact, exc)
        return ready, faults

    def stop(self):
        self.stop_event.set()
        with self.lock:
            self.stop_event.set()
            self.running = False
            self.phase = "已暂停"
            self.store.discard_pending(discard_held=True)
            self.store.event("info", "监听已暂停，未提交的发送计划已取消")
            return {"running": False}

    def _wait(self, c):
        args = dict(target_args(c), timeout=0)
        cursor = self.store.cursor(c["contact_id"])
        if cursor is not None:
            args["cursor"] = cursor
        return self._call(platform_of(c), "wait_messages", args)

    def _history(self, c, *, scope=None, count=100):
        args = dict(target_args(c), count=count)
        scope = scope or self._feed_scope()
        if scope and platform_of(c) == "qq" and c["kind"] == "private":
            args["scope"] = scope
        packet = self._call(platform_of(c), "history", args)
        self._check_memory_source(c, packet)
        return [m for m in packet["messages"] if not m.get("qq_event_kind")]

    def _retire_qq_notices(self):
        """Old builds fed empty QQ records to the model as unreadable messages."""
        for job in self.store.pending_notice_checks():
            cid = job["contact_id"]
            ids = json.loads(job["message_ids"])
            if not ids or not self._known_qq_peer(cid, "private"):
                continue
            try:
                packet = self._call("qq", "history", {
                    "contact_id": cid, "kind": "private", "scope": "private", "count": 100,
                })
            except QQError as exc:
                self.store.event("warning", "旧计划的 QQ 消息类型暂未核实：" + self._error(exc))
                continue
            if (packet.get("contact_id") != cid or packet.get("kind") != "private"
                    or packet.get("scope") != "private" or packet.get("memory_account") != self.memory_account):
                continue
            notices = {str(m["message_id"]) for m in packet["messages"]
                       if m.get("is_self") is False and not m.get("text") and not m.get("attachments")
                       and m.get("qq_event_kind") in ("empty_record", "game_center_card")}
            if all(str(mid) in notices for mid in ids):
                self.store.retire_notice_plan(job["id"])

    def _check_memory_source(self, c, packet):
        if (self.memory_account and platform_of(c) == "qq" and c["kind"] == "private"
                and packet.get("memory_account") != self.memory_account):
            exc = ValueError("QQ 会话返回的账号与当前记忆账号不匹配，请重新开始监听")
            self._fail("QQ 账号需要重新确认", exc)
            raise exc

    def _feed_scope(self):
        return qq_feed_scope(self.active or {})

    def _uses_qq_feed(self, c):
        return bool(self._feed_scope() and platform_of(c) == "qq" and c["kind"] == "private")

    def _known_qq_peer(self, cid, scope):
        peer = self.qq_peers.get(cid)
        if peer and (scope == "private" or (scope == "friends" and peer.get("is_friend"))):
            return peer
        return None

    def _read_qq_feed(self):
        """Advance one shared duplex cursor, only after recording all its observations."""
        scope = self._feed_scope()
        args = {"scope": scope, "timeout": 0}
        if self.feed_cursor is not None:
            args["cursor"] = self.feed_cursor
        packet = self._call("qq", "wait_messages", args)
        count, cursor = packet.get("friend_count"), packet.get("cursor")
        rows, more = packet.get("messages"), packet.get("has_more")
        if (packet.get("scope") != scope or (scope == "friends" and (type(count) is not int or count < 0))
                or not isinstance(cursor, str) or not cursor or type(more) is not bool
                or not isinstance(rows, list) or (self.feed_cursor is None and rows)
                or (more and cursor == self.feed_cursor)):
            raise ValueError("QQ 私聊事件流返回无效，请检查插件版本")
        ambiguous = packet.get("ambiguous_private_peers", 0)
        if scope == "private" and type(ambiguous) is int and ambiguous > 0:
            self.store.event("error", f"本批有 {ambiguous} 个私聊的账号信息冲突，未向这些会话发送回复。")
        by_contact = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = row.get("contact_id")
            if ((scope == "friends" and row.get("is_friend") is not True)
                    or row.get("kind") != "private" or row.get("is_self_chat") is True
                    or not isinstance(cid, str) or not re.fullmatch(r"qq:private:[A-Za-z0-9_-]{1,128}", cid)
                    or type(row.get("is_self")) is not bool or not row.get("message_id")):
                continue
            by_contact.setdefault(cid, []).append(row)
        for cid, messages in by_contact.items():
            entry = self.qq_peers.get(cid)
            last = messages[-1]
            name = last.get("display_name") or (entry or {}).get("display_name") or cid
            is_friend = last.get("is_friend")
            if type(is_friend) is not bool:
                is_friend = None
            if entry is None or entry["display_name"] != name or entry["is_friend"] != is_friend:
                entry = dict(entry or {"contact_id": cid, "platform": "qq", "kind": "private",
                                      "mode": "inherit", "persona": "", "relationship": ""},
                             display_name=name, is_friend=is_friend)
                self.store.remember_qq_peer(cid, name, is_friend)
                self.qq_peers[cid] = entry
            c = self._contact(cid)
            if cid in self.blocked:
                self._release_superseded_qq_send(c, messages)
                if cid in self.blocked:
                    continue
            if cid not in self.baselined:
                # Import prior context once per active conversation. Only the cursor
                # stream can enqueue a reply, even when old and new share a second.
                try:
                    before = []
                    for prior in self._history(c, count=min(100, 20 + len(messages)) if self.memory_account else 100):
                        if str(prior.get("message_id")) == str(messages[0]["message_id"]):
                            self.store.reset_memory(cid, before[-20:] if self.memory_account else before)
                            break
                        before.append(prior)
                except QQError as exc:
                    self.store.event("warning", name + " 近期上下文暂不可用：" + self._error(exc))
                self.baselined.add(cid)
            self.store.observe(cid, messages, None, 0, self._mode(c, self.active) == "paused")
        self.friend_count = count if scope == "friends" else None
        self.feed_cursor = cursor
        return more

    def _baseline(self, c):
        cid = c["contact_id"]
        blocked_job = self.store.latest_blocked_job(cid)
        if blocked_job:
            anchor = self.store.retry_anchor(blocked_job)
            self.contact_since[cid] = int((anchor or {}).get("timestamp") or blocked_job["created"])
            self._refresh(c)
            self.baselined.add(cid)
            return
        self.contact_since[cid] = int(time.time())
        # IDs in this first snapshot define the pre-listening history. A new ID
        # between history and obtaining the platform cursor belongs to this run.
        keep = 20 if self.memory_account and platform_of(c) == "qq" and c["kind"] == "private" else 100
        snapshot = self._history(c, count=keep)
        if platform_of(c) == "wechat":
            held_since = self.store.held_wechat_since(cid)
            if held_since is not None:
                # The person may have answered a held turn while the workbench process was down.
                self.store.observe(cid, [r for r in snapshot if r.get("is_self")], None, held_since,
                                   self._mode(c, self.active) == "paused", hold_wechat=True)
        self.store.reset_memory(cid, snapshot)
        self._refresh(c)
        self.baselined.add(cid)

    def _refresh(self, c, observed_ids=None):
        """Read both directions: wait APIs report inbound only; history also sees the user's replies."""
        if self._uses_qq_feed(c):
            return self._read_qq_feed()
        cid = c["contact_id"]
        if cid in self.wechat_receipts:
            self._poll_wechat_receipts(c)
        incoming = self._wait(c)
        history = self._history(c)
        rows = {str(r["message_id"]): r for r in history if r.get("message_id")}
        if not (self.memory_account and platform_of(c) == "qq" and c["kind"] == "private") or incoming.get("memory_account"):
            self._check_memory_source(c, incoming)
            for row in incoming["messages"]:
                if row.get("message_id"):
                    rows.setdefault(str(row["message_id"]), row)
        if observed_ids is not None:
            observed_ids.update(rows)
        ordered = sorted(rows.values(), key=lambda r: r.get("timestamp") or 0)
        self.store.observe(
            cid,
            ordered,
            incoming.get("cursor"),
            self.contact_since.get(cid, self.since),
            self._mode(c, self.active) == "paused",
            hold_wechat=cid in self.wechat_receipts,
        )
        return len(incoming["messages"]) >= 100

    def _block(self, c, exc):
        cid = c["contact_id"]
        self.wechat_receipts.pop(cid, None)
        self.blocked.add(cid)
        self.store.invalidate(cid, "会话处理失败", "error", expire_blocked=False)
        self.store.event("error", f"{c['display_name']} 已暂停：{self._error(exc)}")

    def _source_fingerprint(self):
        """Inspect file metadata only. Without a usable file hint, poll the official local plugin."""
        home = getattr(self.client, "home", None)
        if not home:
            return None
        try:
            conf = Path(home) / "data/config.json"
            database = Path(json.loads(conf.read_text(encoding="utf-8-sig"))["db_file"])
            stat = database.stat()
            wal = Path(str(database) + "-wal")
            try:
                changes = wal.stat()
                wal_sig = (changes.st_size, changes.st_mtime_ns)
            except FileNotFoundError:
                wal_sig = None
            return (str(database), stat.st_size, stat.st_mtime_ns, wal_sig)
        except (OSError, KeyError, ValueError, TypeError):
            return None

    def _poll(self, wechat_only=False):
        try:
            if self._feed_scope() and not wechat_only:
                self._poll_qq_feed()
                return
            previous = {}
            next_scan = {}
            held_read_errors = {}
            drain = set()
            while not self.stop_event.is_set():
                contacts = selected_wechat(self.active) if wechat_only else self.active["contacts"]
                signature = (
                    self._source_fingerprint()
                    if any(platform_of(c) == "qq" for c in contacts)
                    else None
                )
                for c in contacts:
                    cid = c["contact_id"]
                    hint = signature if platform_of(c) == "qq" else None
                    if cid not in drain:
                        if (
                            hint is not None
                            and previous.get(cid) == hint
                            and time.monotonic() < next_scan.get(cid, 0)
                        ):
                            continue
                        if hint is None and time.monotonic() < next_scan.get(cid, 0):
                            continue
                    with self.lock:
                        if self.stop_event.is_set():
                            return
                        if cid in self.blocked and cid not in self.wechat_receipts:
                            continue
                        try:
                            if self._refresh(self._contact(cid)):
                                drain.add(cid)
                            else:
                                drain.discard(cid)
                            held_read_errors.pop(cid, None)
                            previous[cid] = hint
                            next_scan[cid] = time.monotonic() + (
                                30.0 if hint is not None else 2.0
                            )
                        except Exception as exc:
                            if cid not in self.wechat_receipts or not isinstance(exc, (QQError, OSError)):
                                self._block(c, exc)
                                continue
                            issue = self._error(exc)
                            previous_issue, pause = held_read_errors.get(cid, ("", 2))
                            if issue != previous_issue:
                                self.store.event("warning", c["display_name"] + " 的微信来信暂时无法读取：" + issue)
                            held_read_errors[cid] = (issue, min(60, 2 * pause))
                            drain.discard(cid)
                            next_scan[cid] = time.monotonic() + pause
                self.stop_event.wait(0.5)
        except Exception as exc:
            self._fail("消息监听已暂停", exc)

    def _poll_qq_feed(self):
        backoff = 1
        while not self.stop_event.is_set():
            try:
                with self.lock:
                    if self.stop_event.is_set():
                        return
                    more = self._read_qq_feed()
                    self._poll_qq_receipts()
                    if self.feed_retry_at:
                        self.store.event("info", "QQ 私聊事件流已重新连接")
                    self.feed_retry_at = 0
                    self.phase = "监听中"
                backoff = 1
                self.stop_event.wait(0 if more else 1.5)
            except QQError as exc:
                if "cursor" in exc.code:  # Changed account or unusable baseline.
                    raise
                with self.lock:
                    if not self.feed_retry_at:
                        self.store.event("error", "QQ 私聊事件流暂不可用，正在重连：" + self._error(exc))
                    self.feed_retry_at = time.monotonic() + backoff
                    self.phase = "正在重新连接 QQ"
                self.stop_event.wait(backoff)
                backoff = min(30, backoff * 2)

    def _respond(self, concurrent=False):
        try:
            while not self.stop_event.is_set():
                ready = self.store.ready_contacts()
                if self._feed_scope():
                    candidates = (self._contact(cid) for cid in ready if self._contact_managed(cid))
                else:
                    candidates = self.active["contacts"]
                for c in candidates:
                    if self.stop_event.is_set():
                        return
                    cid = c["contact_id"]
                    if (
                        cid not in ready
                        or cid in self.blocked
                        or self._mode(c, self.active) == "paused"
                    ):
                        continue
                    with self.worker_lock:
                        free = len(self.workers.get(cid, ())) < 2
                        if self._feed_scope():
                            free = free and sum(map(len, self.workers.values())) < 6
                    if free:
                        job = self._next_job(c)
                        if job:
                            if concurrent:
                                self._launch(c, job)
                            else:
                                self._reply(c, job)
                    due = self.store.due_job(cid)
                    if due:
                        self._dispatch(c, due)
                self.stop_event.wait(0.1)
        except Exception as exc:
            self._fail("回复处理已暂停", exc)

    def _next_job(self, c):
        cid = c["contact_id"]
        with self.lock:
            if self.stop_event.is_set() or cid in self.blocked or self._mode(c, self.active) == "paused":
                return None
            phase = self.store.session(cid)["phase"]
            if phase in ("manual_wait", "waiting_image"):
                # A human may have answered while the last feed poll was idle.
                if not self._sync_current(c, lambda: self.store.session(cid)["phase"] == phase):
                    return None
                if phase == "waiting_image":
                    return self.store.resume_image(cid)
            return self.store.batch(c, self.active["debounce_seconds"])

    def _launch(self, c, job):
        cid = c["contact_id"]

        def run():
            try:
                self._reply(c, job)
            except Exception as exc:
                self._block(c, exc)
            finally:
                with self.worker_lock:
                    group = self.workers[cid]
                    group.discard(threading.current_thread())
                    if not group:
                        del self.workers[cid]

        worker = threading.Thread(target=run, daemon=True, name="planner")
        with self.worker_lock:
            self.workers.setdefault(cid, set()).add(worker)
        worker.start()

    def _read_incoming_image(self, c, job_id, message_id, index, retries):
        args = {"contact_id": c["contact_id"], "message_id": message_id, "index": index}
        while not self.stop_event.is_set() and self.store.job(job_id)["status"] == "generating":
            try:
                image = self._call("qq", "read_message_image", args)
            except QQError as exc:
                # Never bypass identity or protocol validation failures.
                transient = exc.code in ("adapter_timeout", "adapter_disconnected", "adapter_write_failed")
                error = ImageUnavailable if transient else ModelError
                raise error(f"无法从 QQ 读取这条来信的第 {index + 1} 张图片，请检查 QQ 连接和图片缓存。") from None
            if image["status"] == "available":
                return image
            reason = image.get("reason")
            if reason != "image_not_cached":
                detail = IMAGE_READ_ERRORS.get(reason, "QQ 未能提供可识别的图片")
                error = ImageUnavailable if reason in IMAGE_READ_ERRORS else ModelError
                raise error(f"这条来信的第 {index + 1} 张图片无法识别，{detail}。")
            seconds = next(retries, None)
            if seconds is None:
                raise CachedImagePending(f"QQ 尚未缓存消息 {message_id} 的第 {index + 1} 张图片。")
            for _ in range(seconds):
                if self.stop_event.wait(1) or self.store.job(job_id)["status"] != "generating":
                    return None
        return None

    def _attach_images(self, c, job, entries):
        encoded_size = 0
        has_text = any(_has_incoming_text(entry) for entry in entries)
        skipped = 0
        # A photo album shares one wait budget across all its attachments.
        retries = iter(()) if job.get("image_retry") else iter(IMAGE_CACHE_RETRY_SECONDS)
        for entry in entries:
            count = entry.pop("image_count", 0)
            if count < 0:
                raise ModelError("QQ 来信的图片序号无效，无法确认要识别的图片。")
            for index in range(count):
                try:
                    image = self._read_incoming_image(c, job["id"], entry["message_id"], index, retries)
                except ImageUnavailable:
                    if not has_text:
                        raise
                    entry.setdefault("missing_images", []).append(index + 1)
                    skipped += 1
                    continue
                if image is None:
                    return False
                encoded_size += len(image["data_base64"])
                if encoded_size > 48 * 1024 * 1024:
                    raise ModelError("本轮图片数据合计超过 48 MiB，无法提交识别。")
                item = {k: image[k] for k in ("mime_type", "data_base64", "source", "first_frame_only") if k in image}
                entry.setdefault("images", []).append(item)
        if skipped:
            self.store.event("warning", f"{c['display_name']} 本轮有 {skipped} 张图片未能读取，将依据文字和可读图片生成回复。")
        return True

    def prepare_contact_memory(self, cid):
        """Populate the selected contact's memory without starting a reply or altering its cursor."""
        with self.lock:
            c = self._contact(cid)
            if platform_of(c) != "qq" or c["kind"] != "private" or cid != c["contact_id"]:
                raise ValueError("请选择一个 QQ 私聊。")
            status = self.status_platform("qq")
            account = self.memory_account
            if not account or status.get("memory_account") != account or not status.get("isolated_logged_in"):
                raise ValueError("请先登录此工作台使用的 QQ 账号。")
            if not self._contact_managed(cid) and not self._known_qq_peer(cid, "private"):
                raise ValueError("这个联系人尚未出现在工作台里。")
            rows = self._history(c, scope="private", count=20)
            self.store.import_contact_history(account, cid, rows)
            cfg, key = self.model_settings(dict(self.config.get(), platform="qq", kind="private"))
        self.refresh_contact_memory(account, cid, key, cfg)
        return self.store.contact_memory(account, cid)

    def refresh_contact_memory(self, account, cid, key, config, exclude_ids=()):
        """Fold one eligible batch of verified dialogue into this account's contact summary."""
        if not account or not cid.startswith("qq:private:") or account != self.memory_account:
            raise ModelError("当前 QQ 账号与私聊记忆不匹配")
        with self.worker_lock:
            lock = self._memory_locks.setdefault((account, cid), threading.Lock())
        with lock:
            if account != self.memory_account:
                raise ModelError("QQ 账号已切换")
            part = self.store.memory_slice(account, cid, exclude_ids=exclude_ids)
            if not part["rows"]:
                return part["summary"]
            cfg = dict(config, memory_update_mode=part["mode"])
            summary = self.summarizer(cfg, key, part["summary"], part["rows"])
            if account != self.memory_account:
                raise ModelError("QQ 账号已切换")
            if self.store.save_contact_memory(account, cid, part["watermark"], part["through"], summary):
                return summary
            return self.store.contact_memory(account, cid)["summary"]

    def _reply(self, c, job):
        cid = c["contact_id"]
        if self.stop_event.is_set() or self.store.job(job["id"])["status"] != "generating":
            return
        private = platform_of(c) == "qq" and c["kind"] == "private"
        account = self.memory_account if private else None
        cfg = dict(
            self.active,
            platform=platform_of(c),
            kind=c["kind"],
            relationship=c.get("relationship", ""),
            persona=c.get("persona") or self.active.get("persona", ""),
            last_decision=self.store.last_decision(cid, account=account) if account else self.store.last_decision(cid),
            incoming_messages=self.store.inputs(job),
        )
        if job.get("manual_handoff_due"):
            cfg["manual_handoff_due"] = True
        input_ids = set(json.loads(job["message_ids"]))
        try:
            if account and job.get("memory_account") != account:
                raise ModelError("该计划所属的 QQ 账号已变化")
            if not self._attach_images(c, job, cfg["incoming_messages"]):
                return
            cfg, key = self.model_settings(cfg)
            if account:
                try:
                    cfg["contact_memory"] = self.refresh_contact_memory(account, cid, key, cfg, input_ids)
                except ModelError as exc:
                    if account != self.memory_account:
                        raise
                    cfg["contact_memory"] = self.store.contact_memory(account, cid)["summary"]
                    self.store.event("error", f"{c['display_name']} 的记忆暂未更新：{self._error(exc)}")
                rows = self.store.timeline(cid, 20 + len(input_ids), account=account)
                history = [r for r in rows if r["message_id"] not in input_ids][-20:]
            else:
                character = provider.uses_linmian(cfg)
                rows = [r for r in self.store.timeline(cid, 1000 if character else 100)
                        if r["message_id"] not in input_ids]
                history = rows[-30:]
                if character:
                    cfg["character_recall"] = provider.select_character_recall(rows[:-30], job["incoming"])
            if self.stop_event.is_set() or self.store.job(job["id"])["status"] != "generating":
                return
            plan = self._generate_current_plan(c, job, cfg, key, history)
            if isinstance(plan, str):  # Existing programmatic text-only providers.
                plan = {
                    "action": "reply",
                    "reason": "",
                    "initial_delay_sec": 0,
                    "bubbles": [{"text": plan, "gap_sec": 0}],
                    "next_state": "active",
                    "recheck_after_sec": None,
                }
            with self.lock:
                if self.stop_event.is_set():
                    self.store.update_job(job["id"], "cancelled", error="工作台已暂停")
                    return
                if not self.store.install_plan(job, plan, self._mode(c, self.active) == "review"):
                    return
        except Exception as exc:
            with self.lock:
                if self.stop_event.is_set():
                    return
                error = self._error(exc)
                if isinstance(exc, CachedImagePending):
                    now = time.time()
                    deadline = job["created"] + IMAGE_CACHE_TIMEOUT_SECONDS
                    if now < deadline:
                        due = min(deadline, now + IMAGE_CACHE_RECHECK_SECONDS)
                        if self.store.park_image(job, due, error) and not job.get("image_retry"):
                            self.store.event("info", f"{c['display_name']} 正在等待 QQ 缓存图片，将每分钟复查，最多等待 30 分钟。")
                        return
                    error += " 等待缓存已到期，本轮未生成回复。"
                if self.store.fail_generation(job, error):
                    self.store.event("error", f"{c['display_name']} 本轮未回复：{error} 仍在监听新消息。")
            return
        if self.store.due_job(cid) == job["id"]:
            self._dispatch(c, job["id"])

    def _generate_current_plan(self, c, job, cfg, key, history):
        # Keep format corrections and network retries on the same turn's instructions.
        cfg = self.with_owner_rules(cfg)
        # One extra request per turn, shared by network failures and invalid plans.
        retried = False

        def before_retry(reason, *, delay=0):
            nonlocal retried
            if retried:
                raise ModelError(f"本轮已重试一次。{reason}")
            # Do not hold the desktop lock during backoff. Check for new messages afterwards.
            if delay and self.stop_event.wait(delay):
                raise ModelError("工作台已暂停，已停止重试。")
            with self.lock:
                def current():
                    return self.store.job(job["id"])["status"] == "generating"

                if self.stop_event.is_set() or not current() or not self._sync_current(c, current):
                    raise ModelError("无法确认本轮仍待回复，已停止重试。")
                retried = True
                self.store.event("warning", f"{c['display_name']} 本轮将重新请求模型一次。{reason}")

        def request():
            if self.model is provider.generate_plan:
                return self.model(cfg, key, history, job["incoming"], before_correction=before_retry)
            return self.model(cfg, key, history, job["incoming"])

        try:
            return request()
        except provider.ModelTransientError as exc:
            before_retry(self._error(exc), delay=2)
        except provider.ModelTimeoutError as exc:
            if cfg["platform"] != "qq" or cfg["kind"] != "private":
                raise
            before_retry(self._error(exc))
            def still_current():
                return not self.stop_event.is_set() and self.store.job(job["id"])["status"] == "generating"

            cfg = dict(cfg, extended_timeout=True)
            if self.model is provider.generate_plan:
                cfg["stream_is_current"] = still_current
        try:
            return request()
        except provider.ModelTimeoutError as exc:
            raise ModelError(f"本轮重试后仍未收到模型结果。{self._error(exc)}") from None

    def _sync_current(self, c, current):
        """Drain observations while holding the desktop lock, then verify this turn is still live."""
        if self._uses_qq_feed(c) and self.feed_retry_at:
            return False
        try:
            while self._refresh(c):
                if self.stop_event.is_set() or not current():
                    return False
        except QQError as exc:
            if self._uses_qq_feed(c) and "cursor" not in exc.code:
                self.feed_retry_at = time.monotonic()
                self.phase = "正在重新连接 QQ"
                self.store.event("warning", "未能同步私聊新消息，等待重连：" + self._error(exc))
            else:
                self._block(c, exc)
            return False
        except Exception as exc:
            self._block(c, exc)
            return False
        return not self.stop_event.is_set() and current()

    def _dispatch(self, c, jid):
        # Serialize observation, freshness check, durable send intent, external call and receipt.
        with self.lock:
            cid = c["contact_id"]
            if (
                self.stop_event.is_set()
                or cid in self.blocked
                or self._mode(self._contact(cid), self.active) == "paused"
            ):
                return
            if self.store.due_job(cid) != jid:
                return
            if not self._sync_current(self._contact(cid), lambda: self.store.job(jid)["status"] == "scheduled"):
                return
            bubble = self.store.claim(jid)
            if not bubble:
                return
            self._send_claimed(c, self.store.job(jid), bubble)

    def _job_scope(self, job, c):
        if platform_of(c) != "qq" or c["kind"] != "private":
            return None
        # Scope is part of the durable send's idempotency key, even after a mode switch.
        if job.get("qq_friends_scope"):
            return "friends"
        if job.get("qq_private_scope"):
            return "private"
        return None

    def _send_args(self, c, job, bubble):
        args = dict(target_args(c), text=bubble["text"], request_id=bubble["request_id"])
        scope = self._job_scope(job, c)
        if scope:
            args["scope"] = scope
        if scope == "private" or (scope == "friends" and job.get("manual_handoff_due")):
            anchor = self.store.retry_anchor(job)
            if not anchor:
                raise ValueError("找不到这次私聊回复对应的来信")
            args["reply_to_message_id"] = anchor["message_id"]
        return args

    def _send_claimed(self, c, job, bubble):
        try:
            args = self._send_args(c, job, bubble)
        except ValueError as exc:
            self.store.settle(job, bubble, "blocked_before_send", self._error(exc))
            return "blocked_before_send"
        try:
            result = self._call(platform_of(c), "send_text", args)
        except Exception as exc:
            if (isinstance(exc, QQError) and exc.tool == "qq_send_text"
                    and platform_of(c) == "qq" and exc.code == QQ_SEND_BUSY):
                status = self.store.retry_qq_before_send(job, bubble)
                if status == "scheduled":
                    self.store.event("info", c["display_name"] + " QQ 正忙，本条稍后按原编号再试")
                else:
                    self.store.settle(job, bubble, status, QQ_SEND_BUSY)
                    if status == "blocked_before_send":
                        self.store.event("warning", c["display_name"] + " QQ 持续忙碌，本次未提交，可按原编号重试")
                return status
            self.store.settle(
                job, bubble, "unknown", "传输中断，等待核对：" + self._error(exc)
            )
            self._await_receipt(c)
            return "unknown"
        status = result.get("status", "unknown")
        if status == "sent_confirmed":
            self.store.settle(
                job, bubble, status, confirmed=result.get("confirmed_messages", [])
            )
        else:
            error = (
                "ledger_unknown"
                if result.get("status") == "unknown"
                else str(result.get("issue", "发送结果未知"))
            )
            if status != "blocked_before_send":
                status = "unknown"
                if platform_of(c) == "wechat" and error == "ledger_unknown":
                    error = "微信发送回执待核对"
            elif platform_of(c) == "qq" and c["kind"] == "private":
                reason = error.partition(":")[0]
                if result.get("send_invoked") is False and error in QQ_RETRYABLE_WINDOW_ERRORS:
                    status = self.store.retry_qq_before_send(job, bubble)
                    if status == "scheduled":
                        self.store.event("info", c["display_name"] + " 的聊天窗口尚未就绪，稍后重新核对并发送")
                        return status
                    if status == "cancelled":
                        self.store.settle(job, bubble, status, error)
                        return status
                if reason == QQ_SUPERSEDED:
                    # The native check saw a newer message before submission. Let the
                    # normal duplex poll identify its author and update the session.
                    self.store.settle(job, bubble, "cancelled", error)
                    message = c["display_name"] + " " + SUPERSEDED_LABEL
                    cleanup = result.get("draft_cleanup")
                    if cleanup == "cleared":
                        message += "，已清除刚写入的草稿"
                    elif cleanup:
                        message += f"；未确认清除刚写入的草稿（{cleanup}）"
                    self.store.event("info", message)
                    return "cancelled"
                if reason in QQ_EDITOR_BLOCKS:
                    match = result.get("matching_blocked_private_intent")
                    label = QQ_EDITOR_BLOCKS[reason][1]
                    if reason == "existing_user_draft_preserved" and isinstance(match, dict) and match.get("matched") is True:
                        error = reason + ":matching_blocked_private_intent"
                        label += "。框内文字与工作台之前未发送的回复相同"
                    self.store.settle(job, bubble, status, error)
                    self.store.event("warning", c["display_name"] + " " + label)
                    return status
                label = {
                    "target_not_verified_unique_independent_chat_required": "QQ 未找到唯一匹配的聊天窗口",
                    "target_not_verified_independent_chat_not_activated_by_navigation": "QQ 未切换到已核对的聊天窗口",
                    "target_not_verified_unique_number_and_type_result_required": "QQ 搜索结果未能唯一确认收件人的号码和会话类型",
                    "target_not_verified_recent_private_row_required": "最近会话里未找到唯一匹配的联系人条目",
                    "target_not_verified_private_message_not_visible": "已尝试打开私聊，但当前聊天窗口未能核对上原会话的消息编号",
                    "isolated_renderer_hwnd_not_verified": "QQ 没能定位当前聊天控件所属的窗口，消息停在发送前",
                    "qq_ui_operation_blocked_before_send": "QQ 界面操作在发送前中断，本条未发送",
                }.get(reason)
                if reason == "editor_readback_mismatch" and "search=1" in error:
                    label = "QQ 搜索框回读的号码与目标不一致，消息停在发送前"
                if label:
                    error = f"{label}（{error}）"
            self.store.settle(job, bubble, status, error)
            if status == "unknown":
                if platform_of(c) == "qq":
                    details = [str(result[k])[:160] for k in ("issue", "reconcile_issue") if result.get(k)]
                    if details:
                        self.store.event("warning", c["display_name"] + " QQ 提交或回执异常：" + "，".join(details))
                self._await_receipt(c)
            else:
                self.store.event("error", c["display_name"] + " 发送中止：" + error)
        return status

    def _await_receipt(self, c):
        cid = c["contact_id"]
        self.blocked.add(cid)
        if platform_of(c) == "wechat":
            self.wechat_receipts[cid] = (0, 2, "")
            self.store.event("warning", c["display_name"] + " 的微信发送回执待核对，正在自动查询")
        elif self._uses_qq_feed(c) and self.memory_account:
            self.qq_receipts[cid] = (0, 2, 0)
            self.store.event("warning", c["display_name"] + " 的 QQ 回执待核对，正在自动查阅原私聊，不会重发")
        else:
            self.store.event("error", c["display_name"] + " 发送结果不确定，请核对")

    def _poll_qq_receipts(self):
        """QQ can sync offline messages after the shared cursor has already advanced."""
        for cid, (due, delay, floor) in tuple(self.qq_receipts.items()):
            if cid not in self.blocked:
                self.qq_receipts.pop(cid, None)
                continue
            if time.monotonic() < due or not self._known_qq_peer(cid, self._feed_scope()):
                continue
            self.qq_receipts[cid] = (time.monotonic() + delay, min(60, delay * 2), floor)
            self._release_superseded_qq_send(self._contact(cid))

    def _wechat_receipt(self, c, job):
        bubble = next((b for b in job["bubbles"] if b["status"] == "unknown"), None)
        if not job["bubbles"]:
            bubble = {"request_id": job["request_id"], "text": job["reply"]}
        if not bubble:
            raise ValueError("缺少待核对的气泡")
        result = self._call("wechat", "reconcile_send", self._send_args(c, job, bubble))
        proof = result.get("confirmed_messages") or []
        if result.get("status") == "unknown":
            issue = {
                "request_not_recorded": "微信发送台账中没有这个请求",
                "legacy_account_unverified": "旧台账缺少账号标识，无法唯一核对这次发送",
                "dispatch_end_unknown": "发送中断，台账缺少本次提交结束时间",
                "account_changed": "当前微信账号与发送时不同",
                "multiple_matches": "微信记录里有多条相符消息，无法唯一确认",
                "overlapping_requests": "同一条微信记录可能属于另一个发送请求",
                "saved_receipt_mismatch": "微信记录与已保存回执不符",
                "receipt_source_unavailable": "微信本地回执库暂时不可读",
            }.get(result.get("reason"))
            if issue:
                raise ValueError(issue)
            return False
        if result.get("status") != "sent_confirmed" or len(proof) != 1 or not proof[0].get("message_id"):
            raise ValueError("微信未返回唯一的已发回执")
        self.store.settle(job, bubble, "sent_confirmed", confirmed=proof)
        return True

    def _poll_wechat_receipts(self, c):
        cid = c["contact_id"]
        due, delay, last_error = self.wechat_receipts[cid]
        if time.monotonic() < due:
            return
        error = ""
        try:
            for job in self.store.unknown_jobs(cid):
                self._wechat_receipt(c, job)
        except (QQError, ValueError, OSError) as exc:
            error = self._error(exc)
            if error != last_error:
                self.store.event("warning", c["display_name"] + " 暂时无法核对微信回执：" + error)
        if self.store.unknown_jobs(cid):
            self.wechat_receipts[cid] = (time.monotonic() + delay, min(60, delay * 2), error)
            return
        self._wechat_receipt_ready(c)

    def _wechat_receipt_ready(self, c):
        cid = c["contact_id"]
        self.wechat_receipts.pop(cid, None)
        self.blocked.discard(cid)
        message = "已确认原微信消息"
        if (not self.stop_event.is_set() and self._contact_managed(cid)
                and self._mode(c, self.active) != "paused"):
            message += "，已恢复监听"
        self.store.event("info", c["display_name"] + " " + message)

    def _qq_history_after(self, c, job, anchor, incoming=()):
        """Validate a private conversation before using its native message order."""
        cid, account = c["contact_id"], job.get("memory_account")
        if not account or self.memory_account != account or self.store.memory_account != account:
            raise ValueError("无法确认原 QQ 账号，未补录会话记录")
        scope = "friends" if "friends" in (self._job_scope(job, c), self._feed_scope()) else "private"
        packet = self._call("qq", "history", dict(target_args(c), scope=scope, count=100))
        rows = packet.get("messages")
        if (packet.get("contact_id") != cid or packet.get("memory_account") != account
                or packet.get("kind") != "private" or packet.get("scope") != scope or not isinstance(rows, list)):
            raise ValueError("QQ 历史未能核对原账号和私聊，未补录会话记录")
        anchors = [i for i, row in enumerate(rows) if isinstance(row, dict)
                   and str(row.get("message_id")) == anchor["message_id"] and row.get("is_self") is False]
        if not anchors and incoming:
            # An old anchor may have scrolled out of QQ's 100-row history. Only a
            # fresh event in both the current feed and this history can replace it.
            arrived = {str(row["message_id"]) for row in incoming if not row["is_self"]}
            newer = [row for row in rows if isinstance(row, dict) and row.get("is_self") is False
                     and str(row.get("message_id")) in arrived and type(row.get("timestamp")) in (int, float)
                     and row["timestamp"] > max(anchor["timestamp"], job["created"])]
        elif len(anchors) != 1:
            raise ValueError("未在 QQ 最近记录中唯一确认原来信位置，未补录会话记录")
        else:
            newer = rows[anchors[0] + 1:]
        if any(not isinstance(row, dict) or not row.get("message_id") or type(row.get("is_self")) is not bool
               or type(row.get("timestamp")) not in (int, float) or row.get("contact_id", cid) != cid for row in newer):
            raise ValueError("QQ 历史缺少可核对的消息编号、方向或时间，未补录会话记录")
        return [row for row in newer if not row.get("qq_event_kind")]

    def _release_superseded_qq_send(self, c, incoming=()):
        """A newer turn ends the old plan without asserting its missing receipt."""
        cid = c["contact_id"]
        jobs = self.store.unknown_jobs(cid)
        if not jobs or not self.memory_account or self.memory_account != (self.qq_status or {}).get("memory_account"):
            return
        for job in jobs:
            unresolved = [b for b in job["bubbles"] if b["status"] == "unknown"]
            anchor = self.store.retry_anchor(job)
            if not anchor or len(unresolved) != 1 or job.get("memory_account") != self.memory_account:
                continue
            try:
                newer = self._qq_history_after(c, job, anchor, incoming)
            except (QQError, ValueError) as exc:
                self.store.event("warning", c["display_name"] + " 旧发送仍待核对：" + self._error(exc))
                continue
            bubble = unresolved[0]
            start, end = bubble.get("sent_at"), bubble.get("settled_at")
            rows = [r for r in newer if not r["is_self"] or not self.store.bot_receipt(cid, r["message_id"])]
            echoes = [r for r in rows if r["is_self"] and r.get("text_parsed") is True
                      and r.get("text") == bubble["text"]]
            # Never infer a receipt from a long period of system suspension,
            # an earlier bubble, an already attributed ID or an ambiguous echo.
            matched = (start and end and 0 <= end - start <= 120 and len(echoes) == 1
                       and int(start) <= echoes[0]["timestamp"] <= int(end)
                       and not self.store.seen(cid, echoes[0]["message_id"]))
            advanced = any(not r["is_self"] or (
                r.get("text_parsed") is True and r.get("text") != bubble["text"]
            ) for r in rows)
            if not matched and not advanced:
                continue
            floor = self.qq_receipts.get(cid, (0, 0, float("inf")))[2]
            # Only the unobserved suffix of this same private turn can be
            # recovered. The shared feed may present the same IDs again.
            recover = [r for r in rows if start and r["timestamp"] >= max(int(start), floor)
                       and (r not in echoes or matched)]
            if matched:
                self.store.settle(job, bubble, "observed", confirmed=echoes)
                self.store.event("info", c["display_name"] + " 已从 QQ 原会话核对到本条回复，未重发")
            else:
                if (start and end and end - start > 60 and not echoes and job.get("error") == "ledger_unknown"
                        and self._job_scope(job, c) == "private" and self._feed_scope() == "private"
                        and any(not r["is_self"] for r in recover) and self._mode(c, self.active) != "paused"):
                    self._check_interrupted_draft(c, bubble)
                self.store.retire_qq_plan(job, bubble)
                self.store.event("info", c["display_name"] + " 已有后续消息，旧气泡保留待核对，已结束旧计划")
            if recover:
                count = self.store.observe(cid, recover, None, 0, self._mode(c, self.active) == "paused")
                if count:
                    self.store.event("info", f"{c['display_name']} 已从 QQ 补录 {count} 条中断期间的消息")
        if not self.store.unknown_jobs(cid):
            self.blocked.discard(cid)
            self.qq_receipts.pop(cid, None)

    def _check_interrupted_draft(self, c, bubble):
        # The isolated plugin checks the original account, peer, request digest,
        # newer inbound row and exact selected text. It cannot invoke Send here.
        try:
            result = self._call("qq", "bind_target", dict(contact_id=c["contact_id"], scope="private",
                                recover_aborted_draft_request_id=bubble["request_id"]))
        except QQError as exc:
            self.store.event("warning", c["display_name"] + " 中断草稿未能核对，已保留：" + self._error(exc))
            return
        state = result.get("draft_recovery")
        if state == "cleared" and result.get("messages_sent") == 0:
            self.store.event("info", c["display_name"] + " 已核验并清除工作台中断时遗留的旧草稿，未重发")
        elif state not in ("empty", "already_empty"):
            self.store.event("warning", c["display_name"] + " 未清理输入框，原内容保留：" + str(state))

    def _recover_qq_lock_gap(self, c, job, anchor):
        # Older versions skipped this peer's events while advancing the shared cursor.
        cid = c["contact_id"]
        newer = self._qq_history_after(c, job, anchor)
        admitted = self.store.observe(cid, newer, None, 0)
        superseded = any(not (row["is_self"] and self.store.bot_receipt(cid, row["message_id"])) for row in newer)
        self.store.finish_lock_recovery(job["id"], superseded)
        if admitted:
            self.store.event("info", f"{c['display_name']} 已从原私聊补录 {admitted} 条监听中断期间的消息")

    def retry_before_send(self, jid):
        with self.lock:
            job = self.store.job(jid)
            recover = job.get("qq_lock_recovery") and job["contact_id"].startswith("qq:private:")
            if job["status"] != "blocked_before_send" and not (recover and job["status"] == "cancelled"):
                raise ValueError("仅可恢复已明确未发的气泡，请查看当前发送记录")
            cid = job["contact_id"]
            if self.stop_event.is_set() or not self.running:
                raise ValueError("请先启用监听，以便核对会话的新消息")
            if not self._contact_managed(cid) or cid in self.blocked:
                raise ValueError("会话未在监听或仍有待核对的错误")
            c = self._contact(cid)
            if self._mode(c, self.active) == "paused":
                raise ValueError("此联系人已暂停")
            private = platform_of(c) == "qq" and c["kind"] == "private"
            if private and job.get("memory_account") and job["memory_account"] != self.memory_account:
                raise ValueError("原草稿属于另一个 QQ 账号，无法恢复发送")
            anchor = self.store.retry_anchor(job)
            if not anchor:
                raise ValueError("缺少原会话的消息记录，无法核对草稿")
            if recover:
                self._recover_qq_lock_gap(c, job, anchor)
                if self.store.job(jid)["status"] == "cancelled":
                    return {"status": "cancelled", "job": self.store.job(jid)}
            observed_ids = set()
            while self._refresh(c, observed_ids):
                if self.stop_event.is_set() or self.store.job(jid)["status"] != "blocked_before_send":
                    break
            if self.stop_event.is_set():
                raise ValueError("监听已经暂停")
            job_scope = self._job_scope(job, c)
            if private and self.store.job(jid)["status"] == "blocked_before_send":
                # A retry may cross a switch between a selected conversation and the feed.
                # Require the original inbound row in this peer's native history in either mode.
                observed_ids.clear()
                history_scope = "friends" if "friends" in (job_scope, self._feed_scope()) else "private"
                transcript = self._history(c, scope=history_scope)
                for index, line in enumerate(transcript):
                    mid = str(line.get("message_id") or "")
                    if mid == anchor["message_id"] and line.get("is_self") is False:
                        observed_ids.add(mid)
                        if any(not self.store.bot_receipt(cid, msg.get("message_id"))
                               for msg in transcript[index + 1:]):
                            self.store.invalidate(cid, "原草稿之后已有更新的会话记录")
                        break
            if self.store.job(jid)["status"] == "cancelled":
                return {"status": "cancelled", "job": self.store.job(jid)}
            if anchor["message_id"] not in observed_ids:
                raise ValueError("插件最新消息中找不到原会话的位置，草稿已保留")
            if private and not job_scope:
                # Older selected jobs used an unscoped send. Verify the peer with the original
                # inbound ID, then keep the prior send parameters and request ID intact.
                binding = self._call("qq", "bind_target", {"scope": "private", "contact_id": cid,
                                                           "reply_to_message_id": anchor["message_id"]})
                peer = binding.get("contact") or {}
                if (binding.get("bound") is not True or binding.get("messages_sent") != 0
                        or peer.get("contact_id") != cid or peer.get("kind") != "private"):
                    raise ValueError("QQ 未核对上原私聊，草稿已保留")
            bubble = self.store.claim_blocked_bubble(job, anchor)
            status = self._send_claimed(c, self.store.job(jid), bubble) if bubble else "cancelled"
            return {"status": status, "job": self.store.job(jid)}

    def approve(self, jid):
        with self.lock:
            if self.stop_event.is_set() or not self.running:
                raise ValueError("监听已经暂停")
            job = self.store.job(jid)
            cid = job["contact_id"]
            if cid in self.blocked:
                raise ValueError("会话需要先处理发送错误")
            while self._refresh(self._contact(cid)):
                if (
                    self.stop_event.is_set()
                    or self.store.job(jid)["status"] != "preview"
                ):
                    raise ValueError("草稿已过期或监听已暂停")
            self.store.approve(jid)
            return {"job": self.store.job(jid)}

    def cancel(self, jid):
        with self.lock:
            job = self.store.job(jid)
            if job["status"] not in ("generating", "scheduled", "deferred", "preview", "waiting_image"):
                raise ValueError("此计划已经结束")
            self.store.invalidate(job["contact_id"], "手动取消计划")
            return {"job": self.store.job(jid)}

    def reconcile(self, jid):
        with self.lock:
            job = self.store.job(jid)
            if job["status"] != "unknown":
                raise ValueError("这条发送无需核对")
            c = self._contact(job["contact_id"])
            if platform_of(c) == "wechat":
                if not self._wechat_receipt(c, job):
                    raise ValueError("本机微信记录尚未确认这条发送，继续保留待核对状态")
                cid = c["contact_id"]
                if not self.store.unknown_jobs(cid):
                    if cid in self.wechat_receipts or cid not in self.blocked:
                        self._wechat_receipt_ready(c)
                return {"status": "sent_confirmed"}
            bubble = next((b for b in job["bubbles"] if b["status"] == "unknown"), None)
            legacy = not job["bubbles"]
            if legacy:
                bubble = {
                    "text": job["reply"],
                    "request_id": job["request_id"],
                    "sent_at": job["created"],
                }
            if not bubble:
                raise ValueError("缺少待核对的气泡")
            if job["error"] == "ledger_unknown":
                args = self._send_args(c, job, bubble)
                result = self._call(
                    platform_of(c),
                    "send_text",
                    args,
                )
                if result.get("status") != "sent_confirmed":
                    raise ValueError("本机消息记录尚未确认这条发送")
                status, proof = "sent_confirmed", result.get("confirmed_messages", [])
            else:
                # Only new, previously unattributed native IDs from the known
                # call window are eligible. A stopped process has no end stamp.
                start = bubble.get("sent_at")
                end = bubble.get("settled_at")
                if not start or not end:
                    raise ValueError("缺少完整的本次提交时间窗口，发送结果仍待核对")
                matches = [
                    r
                    for r in self._history(c, scope=self._job_scope(job, c))
                    if r.get("is_self")
                    and r.get("text") == bubble["text"]
                    and r.get("message_id")
                    and not self.store.seen(job["contact_id"], r["message_id"])
                    and int(start) <= int(r.get("timestamp") or 0) <= int(end)
                ]
                if len(matches) != 1:
                    raise ValueError("未找到唯一匹配的己方消息，请核对客户端")
                status, proof = "observed", matches
            if legacy:
                self.store.update_job(jid, status)
            else:
                self.store.settle(job, bubble, status, confirmed=proof)
            if job["contact_id"] not in self.store.uncertain_contacts():
                cid = job["contact_id"]
                if (
                    self.running
                    and self._contact_managed(cid)
                    and cid not in self.baselined
                    and not self._uses_qq_feed(c)
                ):
                    self._baseline(c)
                self.blocked.discard(cid)
                self.qq_receipts.pop(cid, None)
            return {"status": status}

    def _contact_managed(self, cid):
        scope = self._feed_scope()
        if scope:
            if self._known_qq_peer(cid, scope):
                return True
            if cid.startswith("wechat:"):
                return any(c["contact_id"] == cid for c in selected_wechat(self.active))
            return scope == "private" and any(c["contact_id"] == cid and platform_of(c) == "qq"
                                              and c["kind"] == "private" for c in self.active["contacts"])
        return any(
            c["contact_id"] == cid for c in (self.active or {}).get("contacts", [])
        )

    @staticmethod
    def _error(exc):
        return (
            str(exc)[:500]
            if isinstance(exc, (QQError, ModelError, ValueError))
            else f"内部错误（{type(exc).__name__}）"
        )

    def _fail(self, message, exc):
        self.stop_event.set()
        self.running = False
        self.phase = message
        self.store.discard_pending()
        self.store.event("error", message + "：" + self._error(exc))

    def close(self):
        self.stop()
        with self.lock:
            self.client.close()
