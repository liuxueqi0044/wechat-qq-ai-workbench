"""Serialized local MCP sessions for the isolated QQ and WeChat adapters."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
from typing import Sequence


PUBLIC_TOOLS = frozenset({
    "qq_status", "qq_start", "qq_stop", "qq_find_contacts", "qq_bind_target",
    "qq_history", "qq_send_text", "qq_wait_messages", "qq_read_message_image",
})
WECHAT_TOOLS = frozenset({
    "wechat_status", "wechat_start", "wechat_stop", "wechat_find_contacts",
    "wechat_history", "wechat_send_text", "wechat_reconcile_send", "wechat_wait_messages",
})
_EOF = object()


class QQError(RuntimeError):
    """A safe transport/tool error; uncertain forbids automatic send replay."""

    def __init__(self, message: str, *, code: str = "qq_error", tool: str | None = None,
                 uncertain: bool = False):
        super().__init__(message)
        self.code = code
        self.tool = tool
        self.uncertain = uncertain


class AdapterClient:
    def __init__(self, home: Path | None = None, *, command: Sequence[str] | None = None,
                 timeout: float = 60.0, platform: str = "qq"):
        self.platform = platform
        if platform == "qq":
            self.label, self.tools = "QQ", PUBLIC_TOOLS
            self.home = Path(home or os.environ.get("QQ_HOME") or
                             Path.home() / ".dsh/automation/qq").expanduser().resolve()
            self.python = self.home / ".venv/Scripts/python.exe"
            self.server = self.home / "server/main.py"
            self.entrypoint = self.server
            self.home_key = "QQ_HOME"
        elif platform == "wechat":
            self.label, self.tools = "微信", WECHAT_TOOLS
            self.home = Path(home or os.environ.get("WEIXIN_HOME") or
                             Path.home() / ".codex/plugins-data/weixin").expanduser().resolve()
            self.python = self.home / "runtime/.venv/Scripts/python.exe"
            self.server = Path.home() / ".dsh/automation/weixin/server/main.py"
            self.entrypoint = Path(__file__).with_name("wechat_mcp.py")
            self.home_key = "WEIXIN_HOME"
        else:
            raise ValueError("platform must be qq or wechat")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if command is not None and (isinstance(command, (str, bytes)) or not command):
            raise ValueError("command must be a nonempty sequence")
        self.timeout = float(timeout)
        self._command = list(command) if command is not None else None
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._queue: queue.Queue = queue.Queue()
        self._reader: threading.Thread | None = None
        self._next_id = 0
        self._closed = False

    def validate_runtime(self) -> dict:
        """Check installation paths only; do not read configuration or messages."""
        return {"home": str(self.home), "python_exists": self.python.is_file(),
                "server_exists": self.server.is_file()}

    @staticmethod
    def _read_stdout(process: subprocess.Popen, destination: queue.Queue) -> None:
        try:
            for line in process.stdout:
                if line.strip():
                    destination.put(line)
        except (OSError, ValueError, UnicodeError):
            pass
        finally:
            destination.put(_EOF)

    def _ensure_started(self) -> None:
        if self._closed:
            raise QQError(f"{self.label}连接已关闭。", code="client_closed")
        if self._process is not None:
            if self._process.poll() is None:
                return
            self._shutdown_process()
        if self._command is None:
            state = self.validate_runtime()
            if not state["python_exists"] or not state["server_exists"]:
                raise QQError(f"未找到本机{self.label}插件运行时，请检查 {self.home_key} 路径。",
                              code="runtime_missing")
        command = self._command or [str(self.python), "-B", "-X", "utf8", str(self.entrypoint)]
        env = dict(os.environ, PYTHONUTF8="1",
                   PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        env[self.home_key] = str(self.home)
        try:
            self._process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="strict",
                bufsize=1, env=env, shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError:
            raise QQError(f"{self.label}插件连接进程启动失败。", code="adapter_start_failed") from None
        self._queue = queue.Queue()
        self._reader = threading.Thread(target=self._read_stdout,
                                        args=(self._process, self._queue), daemon=True,
                                        name=f"{self.platform}-mcp-stdout")
        self._reader.start()
        try:
            result = self._request("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "local-chat-workbench", "version": "2.0"},
            })
            if not isinstance(result, dict) or not result.get("protocolVersion"):
                raise QQError(f"{self.label}插件初始化响应无效。", code="invalid_initialize")
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            self._shutdown_process()
            raise

    def _write(self, message: dict, tool: str | None = None) -> None:
        try:
            if self._process is None or self._process.stdin is None:
                raise OSError()
            self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            raise self._transport_error("adapter_write_failed", tool) from None

    def _transport_error(self, code: str, tool: str | None) -> QQError:
        uncertain = tool in ("qq_send_text", "wechat_send_text")
        if uncertain:
            message = (f"{self.label}发送响应超时或连接中断，发送结果不确定。"
                       "请保留原 request_id 和原文，仅对账，不要自动重发。")
        else:
            message = f"{self.label}插件响应超时或连接中断，请检查插件运行状态。"
        return QQError(message, code=code, tool=tool, uncertain=uncertain)

    def _request(self, method: str, params: dict, *, tool: str | None = None):
        self._next_id += 1
        request_id = self._next_id
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method,
                     "params": params}, tool)
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._transport_error("adapter_timeout", tool)
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise self._transport_error("adapter_timeout", tool) from None
            if line is _EOF:
                raise self._transport_error("adapter_disconnected", tool)
            try:
                response = json.loads(line)
            except (ValueError, TypeError):
                raise QQError(f"{self.label}插件返回了无效的 MCP 数据。", code="invalid_json",
                              tool=tool, uncertain=tool in ("qq_send_text", "wechat_send_text")) from None
            if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                raise QQError(f"{self.label}插件返回了无效的 MCP 响应。", code="invalid_response",
                              tool=tool, uncertain=tool in ("qq_send_text", "wechat_send_text"))
            # Notifications and responses to a different request cannot complete
            # this call. In particular, never confuse a late reply with a send.
            if response.get("id") != request_id or isinstance(response.get("id"), bool):
                continue
            if "error" in response:
                raise QQError(f"{self.label}插件拒绝了 MCP 请求。", code="rpc_error", tool=tool,
                              uncertain=tool in ("qq_send_text", "wechat_send_text"))
            if "result" not in response:
                raise QQError(f"{self.label}插件响应缺少结果。", code="result_missing", tool=tool,
                              uncertain=tool in ("qq_send_text", "wechat_send_text"))
            return response["result"]

    def call(self, name: str, arguments: dict | None = None) -> dict:
        if name not in self.tools:
            raise QQError(f"未知的{self.label}插件工具。", code="tool_not_allowed")
        if arguments is not None and not isinstance(arguments, dict):
            raise QQError(f"{self.label}工具参数必须为对象。", code="invalid_arguments", tool=name)
        arguments = dict(arguments or {})
        if name.endswith("_wait_messages"):
            if arguments.get("timeout", 0) != 0 or isinstance(arguments.get("timeout"), bool):
                raise QQError("独立程序只使用 timeout=0 的非阻塞消息检查。",
                              code="poll_timeout_must_be_zero", tool=name)
            arguments["timeout"] = 0
        with self._lock:
            self._ensure_started()
            try:
                result = self._request("tools/call", {"name": name, "arguments": arguments},
                                       tool=name)
                if not isinstance(result, dict):
                    raise QQError(f"{self.label}工具结果格式无效。", code="invalid_tool_result", tool=name,
                                  uncertain=name in ("qq_send_text", "wechat_send_text"))
                if result.get("isError"):
                    blocks = result.get("content") or []
                    detail = next((block.get("text", "") for block in blocks
                                   if isinstance(block, dict) and block.get("type") == "text"), "")
                    # Adapter error identifiers are useful; arbitrary error text
                    # may echo a message or secret, so do not surface it.
                    safe = detail if isinstance(detail, str) and re.fullmatch(
                        r"[A-Za-z][A-Za-z0-9_:,.= -]{0,300}", detail) else f"{self.platform}_tool_error"
                    if self.platform == "wechat" and is_known_wechat_error(detail):
                        safe = detail
                    raise QQError(safe, code=safe, tool=name, uncertain=name in ("qq_send_text", "wechat_send_text"))
                payload = result.get("structuredContent")
                if payload is None:
                    blocks = result.get("content") or []
                    raw = next((block.get("text") for block in blocks
                                if isinstance(block, dict) and block.get("type") == "text"), None)
                    try:
                        payload = json.loads(raw)
                    except (ValueError, TypeError):
                        raise QQError(f"{self.label}工具返回了无效的数据。", code="invalid_tool_json",
                                      tool=name, uncertain=name in ("qq_send_text", "wechat_send_text")) from None
                if not isinstance(payload, dict):
                    raise QQError(f"{self.label}工具返回结果必须为对象。", code="invalid_tool_payload",
                                  tool=name, uncertain=name in ("qq_send_text", "wechat_send_text"))
                return payload
            except QQError:
                # Discard this connection; no operation is replayed. A caller's
                # next explicit call may establish a clean adapter process.
                self._shutdown_process()
                raise

    def discover(self) -> list[str]:
        """Initialize and list tools only. Does not query accounts or messages."""
        with self._lock:
            self._ensure_started()
            result = self._request("tools/list", {})
            return [tool["name"] for tool in result["tools"]]

    def _shutdown_process(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        # Only this exact child handle is terminated, never QQ or the shared
        # hidden-desktop panel, and never a process found by a name search.
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        finally:
            if self._reader is not None:
                self._reader.join(timeout=1)
                self._reader = None
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._shutdown_process()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class QQClient(AdapterClient):
    """Original QQ-only interface used by older callers."""


def validate_runtime(home: Path | None = None) -> dict:
    """Convenience form with the same path-only behavior as the client method."""
    return QQClient(home).validate_runtime()


def is_known_wechat_error(detail: str) -> bool:
    # Static diagnostics from the installed adapter, unlike arbitrary upstream
    # HTTP error bodies, can be shown safely in the local event panel.
    return isinstance(detail, str) and (detail in {
        "微信运行环境尚未配置；请先运行插件设置流程",
        "本机微信桥接服务未响应；请先调用 wechat_start",
        "微信桥接未确认隔离或允许抢焦点；已阻止操作，不回退主桌面",
        "面板端口由另一套 Flandora 环境占用；未操作该服务",
        "没有找到唯一的指定联系人；请先调用 wechat_find_contacts",
        "同名联系人或群不唯一，已取消发送；请先在微信中使用不同备注名",
        "无法确认本机密钥所属账号",
        "本机聊天库尚未就绪；请稍后查看状态，不会尝试发送",
        "微信历史记录缺少可识别的发送者",
        "request_id 已用于另一条消息",
    } or re.fullmatch(r"微信服务返回 HTTP [1-5][0-9]{2}", detail) is not None)


def wechat_row_id(value) -> str:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise QQError("微信消息缺少有效的本地行号。", code="invalid_wechat_message_id")
    return f"wx-row-{value}"


class MessagingClient:
    """Routes native IDs to one serialized stdio session per platform."""

    def __init__(self, qq=None, wechat=None):
        self.sessions = {"qq": qq or QQClient(), "wechat": wechat or AdapterClient(platform="wechat")}
        self.home = self.sessions["qq"].home
        self._desktop_io = threading.Lock()

    def close(self):
        for client in self.sessions.values():
            client.close()

    def discover(self, platform):
        return self.sessions[platform].discover()

    def click_panel(self, platform, status, x, y):
        from account_window import local_panel
        with self._desktop_io:
            return local_panel(platform, status, "click", {"x": x, "y": y})

    def call(self, name: str, arguments: dict | None = None) -> dict:
        platform, _, operation = name.partition("_")
        if platform not in self.sessions:
            raise QQError("未知聊天平台。", code="tool_not_allowed", tool=name)
        args = dict(arguments or {})
        if name == "qq_read_message_image":
            if (set(args) != {"contact_id", "message_id", "index"}
                    or not is_qq_private_id(args["contact_id"])
                    or not isinstance(args["message_id"], str) or not args["message_id"].strip()
                    or type(args["index"]) is not int or args["index"] < 0):
                raise QQError("QQ 图片缺少有效的私聊、消息或图片序号。", code="invalid_image_target", tool=name)
        private_scope = platform == "qq" and args.get("scope") == "private"
        if private_scope:
            valid_target = args.get("kind", "private") == "private"
            if operation == "wait_messages":
                valid_target = valid_target and args.get("contact_id") is None
            else:
                valid_target = (valid_target and operation in ("history", "send_text", "bind_target") and
                                is_qq_private_id(args.get("contact_id")))
            if not valid_target:
                raise QQError("QQ 私聊范围的目标无效。", code="invalid_qq_private_target", tool=name)
        if name == "wechat_bind_target":
            # WeChat has no bind tool. Check the exact native identifier against
            # the public address book, preserving its independent send-time check.
            rows = self.call("wechat_find_contacts", {
                "query": args["contact_id"], "kind": args["kind"], "limit": 50,
            })["contacts"]
            matches = [r for r in rows if r["contact_id"] == args["contact_id"] and r["kind"] == args["kind"]]
            if len(matches) != 1:
                raise QQError("微信联系人标识未唯一匹配，请重新搜索并选择。", code="target_not_unique")
            return {"bound": True, "contact": matches[0], "messages_sent": 0}
        if name == "wechat_wait_messages" and "cursor" in args:
            cursor = args["cursor"]
            if isinstance(cursor, str) and cursor.isascii() and cursor.isdecimal():
                cursor = int(cursor)
            if type(cursor) is not int or not 0 <= cursor < 2**63:
                raise QQError("微信游标必须是非负整数。", code="invalid_cursor")
            args["cursor"] = cursor
        # A native contact search can touch the same keyboard/clipboard as a
        # send, even when two different desktop adapters are involved.
        session = self.sessions[platform]
        if operation in ("find_contacts", "bind_target", "start", "stop", "send_text"):
            with self._desktop_io:
                result = session.call(name, args)
        else:
            result = session.call(name, args)
        if name == "qq_read_message_image":
            if (result.get("contact_id") != args["contact_id"]
                    or str(result.get("message_id") or "") != args["message_id"]
                    or type(result.get("index")) is not int or result["index"] != args["index"]
                    or result.get("status") not in ("available", "unavailable")):
                raise QQError("QQ 返回的图片与当前消息不匹配。", code="invalid_image_result", tool=name)
            if result["status"] == "available" and not (
                    isinstance(result.get("mime_type"), str)
                    and isinstance(result.get("data_base64"), str) and result["data_base64"]):
                raise QQError("QQ 返回的图片数据不完整。", code="invalid_image_data", tool=name)
            return result
        if private_scope and operation in ("history", "wait_messages"):
            return qq_private_messages(operation, args, result)
        if private_scope and operation == "bind_target":
            contact = result.get("contact") or {}
            if (result.get("bound") is not True or result.get("messages_sent") != 0
                    or contact.get("kind") != "private" or contact.get("contact_id") != args["contact_id"]):
                raise QQError("QQ 核验结果与原私聊不一致。", code="invalid_qq_private_binding", tool=name)
        if operation == "find_contacts":
            rows = result["matches" if platform == "wechat" else "contacts"]
            if name == "qq_find_contacts" and args.get("scope") == "friends":
                if (result.get("scope") != "friends" or result.get("coverage") != "local_qq_buddy_list" or
                        result.get("complete_friend_or_group_roster") is not True or
                        not isinstance(rows, list) or any(not is_qq_friend(row) for row in rows)):
                    raise QQError("QQ 插件未确认好友名册范围。", code="invalid_qq_friend_roster")
            return {**result, "contacts": [
                {**row, "platform": platform, "display_name": row.get("display_name") or row.get("name") or row.get("contact_id")}
                for row in rows
            ]}
        if platform == "wechat" and operation in ("status", "start"):
            return {**result, "database_ready": bool(result.get("receiver_ready"))}
        if platform == "wechat" and operation in ("history", "wait_messages"):
            rows = []
            for msg in result["messages"]:
                # History uses our read-only projection, wait is the native inbound feed.
                if operation == "history" and not isinstance(msg.get("is_self"), bool):
                    raise QQError("微信历史记录缺少方向标记。", code="invalid_history_direction")
                is_text = int(msg["local_type"]) & 0xFFFFFFFF == 1
                rows.append({**msg, "message_id": wechat_row_id(msg["local_id"]),
                             "is_self": msg["is_self"] if operation == "history" else False,
                             "timestamp": msg["time"], "text_parsed": is_text,
                             "text": msg["text"] if is_text else ""})
            return {**result, "messages": rows}
        if platform == "qq" and operation in ("history", "wait_messages"):
            if operation == "wait_messages" and args.get("scope") == "friends":
                rows = result.get("messages")
                if (result.get("scope") != "friends" or not isinstance(result.get("cursor"), str) or
                        not result["cursor"] or type(result.get("friend_count")) is not int or
                        result["friend_count"] < 0 or type(result.get("has_more")) is not bool or
                        not isinstance(rows, list) or any(not is_qq_friend(row) or
                            type(row.get("is_self")) is not bool or not row.get("message_id") for row in rows)):
                    raise QQError("QQ 插件未确认好友消息的来源或方向。", code="invalid_qq_friend_feed")
            return {**result, "messages": [{**row, "message_id": str(row["message_id"])}
                                            for row in result["messages"]]}
        if name == "wechat_reconcile_send":
            if (result.get("request_id") != args.get("request_id")
                    or result.get("retry_allowed") is not False
                    or result.get("status") not in ("unknown", "sent_confirmed")):
                raise QQError("微信对账结果与原请求不匹配。", code="invalid_receipt", tool=name)
            if result["status"] == "sent_confirmed":
                proof = result.get("confirmed_messages")
                if not (isinstance(proof, list) and len(proof) == 1 and isinstance(proof[0], dict)
                        and re.fullmatch(r"-?[1-9][0-9]*", str(proof[0].get("server_id") or ""))):
                    raise QQError("微信未返回唯一的已发回执。", code="invalid_receipt", tool=name)
        if operation in ("send_text", "reconcile_send") and result.get("confirmed_messages"):
            rows = []
            for item in result["confirmed_messages"]:
                mid = wechat_row_id(item["local_id"]) if platform == "wechat" else str(item["message_id"])
                rows.append({**item, "message_id": mid})
            return {**result, "confirmed_messages": rows}
        return result


def is_qq_private_id(value):
    return isinstance(value, str) and re.fullmatch(r"qq:private:[A-Za-z0-9_-]{1,128}", value) is not None


def is_qq_friend(row):
    return (isinstance(row, dict) and row.get("kind") == "private" and row.get("is_friend") is True and
            is_qq_private_id(row.get("contact_id")))


def qq_private_messages(operation, args, result):
    feed = operation == "wait_messages"
    code = "invalid_qq_private_feed" if feed else "invalid_qq_private_history"
    error = QQError("QQ 插件未确认私聊消息的范围、目标或方向。", code=code, tool=f"qq_{operation}")
    if result.get("scope") != "private" or not isinstance(result.get("messages"), list):
        raise error
    if feed:
        if (not isinstance(result.get("cursor"), str) or not result["cursor"] or
                type(result.get("has_more")) is not bool):
            raise error
    elif result.get("kind") != "private" or result.get("contact_id") != args["contact_id"]:
        raise error
    rows = []
    for row in result["messages"]:
        if not isinstance(row, dict) or type(row.get("is_self")) is not bool:
            raise error
        # Scoped history identifies its peer in the envelope. Feed rows must
        # each identify their peer, regardless of QQ address-book membership.
        cid = row.get("contact_id") if feed else row.get("contact_id", args["contact_id"])
        kind = row.get("kind") if feed else row.get("kind", "private")
        if kind != "private" or not is_qq_private_id(cid) or (not feed and cid != args["contact_id"]):
            raise error
        mid = row.get("message_id")
        if type(mid) not in (str, int) or not str(mid).strip():
            raise error
        if row.get("is_friend") is not None and type(row["is_friend"]) is not bool:
            raise error
        rows.append({**row, "message_id": str(mid)})
    return {**result, "messages": rows}
