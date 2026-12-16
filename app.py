"""Local conversation workbench and isolated desktop connector control."""
from __future__ import annotations
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
import webbrowser
import account_window
from config import ConfigStore, atomic_json
from storage import Store
from engine import Engine, qq_feed_scope
from provider import generate_plan

ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 14963
DEFAULT_DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "MessengerChatWorkbench"

class ListenerControl:
    """Keep an explicit request to listen pending while the user signs in to QQ."""
    def __init__(self, engine, interval=4):
        self.engine = engine
        self.interval = interval
        self.pending = None
        self.closing = False

    @staticmethod
    def needs_login(status):
        return (status.get("database_ready") and status.get("isolation_mode") and
                status.get("action_required", {}).get("code") == "manual_isolated_qq_login_required")

    def start(self, **maintenance):
        with self.engine.lock:
            if self.closing:
                raise ValueError("服务正在关闭，请在新版工作台启动后再启用监听。")
            if maintenance:
                if self.pending is not None:
                    raise ValueError("当前正在等待 QQ 登录，无法接续维护游标。")
                if not all(isinstance(maintenance.get(k), str) and maintenance[k].strip()
                           for k in ("maintenance_cursor", "maintenance_account")):
                    raise ValueError("维护接续需要同时提供原监听游标和 QQ 账号标识。")
                return self.engine.start(**maintenance)
            if self.pending is not None:
                return {"running": False, "waiting_for_qq_login": True}
            if not self.engine.running and qq_feed_scope(self.engine.config.get()):
                status = self.engine.status_platform("qq")
                if self.needs_login(status):
                    token = threading.Event()
                    self.pending = token
                    self.engine.phase = "等待 QQ 登录"
                    self.engine.store.event("info", "QQ 登录后将启用私聊监听")
                    threading.Thread(target=self._await_login, args=(token,), daemon=True,
                                     name="qq-login").start()
                    return {"running": False, "waiting_for_qq_login": True}
            return self.engine.start()

    def _await_login(self, token):
        while not token.wait(self.interval):
            with self.engine.lock:
                if self.pending is not token:
                    return
                try:
                    status = self.engine.status_platform("qq")
                    if self.needs_login(status):
                        continue
                    self.pending = None
                    if not status.get("isolated_logged_in"):
                        raise ValueError(status.get("isolation_issue") or "QQ 登录面板已断开，请检查平台连接")
                    self.engine.start()
                except Exception as exc:
                    self.pending = None
                    self.engine._fail("启用失败", exc)
                return

    def stop(self):
        with self.engine.lock:
            if self.pending is not None:
                self.pending.set()
                self.pending = None
            return self.engine.stop()

    def shutdown(self, only_if_idle=False):
        with self.engine.lock:
            if type(only_if_idle) is not bool:
                raise ValueError("only_if_idle 需为布尔值。")
            if only_if_idle and (self.pending is not None or self.engine.store.has_inflight()):
                return {"busy": True}
            result = {"stopped": True}
            if (only_if_idle and self.engine.running and self.engine._feed_scope() == "private"
                    and self.engine.feed_cursor and self.engine.memory_account):
                result.update(maintenance_cursor=self.engine.feed_cursor,
                              maintenance_account=self.engine.memory_account)
            self.closing = True
            self.stop()
            return result

def make_handler(engine, shutdown, port):
    listener = ListenerControl(engine)
    service_started_at = time.time()
    class Handler(BaseHTTPRequestHandler):
        server_version = "Chat-Workbench/2.0"
        def log_message(self, *args):
            pass

        def reply(self, data, status=200):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_bytes(body, "application/json; charset=utf-8", status)

        def send_bytes(self, body, mime, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.headers_common()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def headers_common(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")

        def trusted(self, write=False):
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return False
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return False
            return not write or (self.headers.get("X-Workbench") == "1" or self.headers.get("X-QQ-AI") == "1")

        def do_GET(self):
            if not self.trusted():
                return self.reply({"error": "仅接受本机同源请求。"}, 403)
            parsed = urlsplit(self.path)
            path = parsed.path
            try:
                if path == "/api/health":
                    return self.reply({"service": "chat-workbench", "root": str(ROOT)})
                if path == "/api/state":
                    return self.reply(dict(engine.state(), service_started_at=service_started_at,
                                           waiting_for_qq_login=listener.pending is not None))
                if path == "/api/owner-chat":
                    return self.reply(engine.owner_chat.state())
                if path in ("/api/windows", "/api/account-frame"):
                    query = parse_qs(parsed.query)
                    platform = query.get("platform", [""])[0]
                    if platform not in account_window.NAMES:
                        raise ValueError("请选择 QQ 或微信。")
                    status = engine.platform_status.get(platform) or {}
                    if path == "/api/windows":
                        return self.reply({"windows": account_window.window_sources(platform, status)})
                    source = query.get("source", [""])[0]
                    if source == "panel":
                        body, mime = account_window.local_panel(platform, status, "screenshot")
                    else:
                        body, mime = account_window.desktop_frame(platform, source)
                    return self.send_bytes(body, mime)
                if path == "/api/conversation":
                    contact_id = parse_qs(parsed.query).get("contact_id", [""])[0]
                    if not contact_id:
                        raise ValueError("请选择聊天对象。")
                    account = getattr(engine, "memory_account", None)
                    memory = (engine.store.contact_memory(account, contact_id)
                              if account and contact_id.startswith("qq:private:") else None)
                    return self.reply({"messages": engine.store.timeline(contact_id),
                                       "jobs": engine.store.jobs(contact_id=contact_id), "memory": memory})
                assets = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"),
                          "/workspace.js": ("workspace.js", "text/javascript"),
                          "/account.js": ("account.js", "text/javascript"),
                          "/owner-chat.js": ("owner-chat.js", "text/javascript"),
                          "/owner-chat.css": ("owner-chat.css", "text/css"),
                          "/workspace.css": ("workspace.css", "text/css"),
                          "/brand.png": ("brand.png", "image/png"), "/glass.webp": ("glass.webp", "image/webp")}
                if path in assets:
                    name, mime = assets[path]
                    body = (ROOT / "web" / name).read_bytes()
                    return self.send_bytes(body, mime + "; charset=utf-8" if mime.startswith("text/") else mime)
                return self.reply({"error": "未找到页面。"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                return self.reply({"error": engine._error(exc)}, 400)

        def do_POST(self):
            if not self.trusted(write=True):
                return self.reply({"error": "仅接受设置页面的同源操作。"}, 403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 128000:
                    return self.reply({"error": "请求内容过大。"}, 413)
                values = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(values, dict):
                    raise ValueError("请求需为 JSON 对象。")
                path = urlsplit(self.path).path
                if path == "/api/owner-chat":
                    scope = values.get("default_scope", "all")
                    if scope not in ("all", "qq", "wechat"):
                        raise ValueError("请选择全部私聊、QQ 或微信。")
                    config = engine.config.get()
                    if scope == "qq":
                        config, key = engine.model_settings(dict(config, platform="qq", kind="private"))
                    else:
                        key = engine.config.key()
                    result = engine.owner_chat.ask(values.get("text"), values.get("request_id"),
                                                   config, key, default_scope=scope)
                elif path == "/api/owner-rule-remove":
                    result = engine.owner_chat.remove(values.get("id"))
                elif path == "/api/window-focus":
                    result = account_window.foreground_window(values.get("platform"), values.get("source"))
                elif path == "/api/window-click":
                    platform = values.get("platform")
                    x, y = values.get("x"), values.get("y")
                    if (platform not in account_window.NAMES or values.get("source") != "panel" or
                            any(type(n) is not int or not 0 <= n < 65536 for n in (x, y))):
                        raise ValueError("请选择有效的客户端窗口和画面坐标。")
                    result = engine.client.click_panel(platform, engine.platform_status.get(platform) or {}, x, y)
                elif path == "/api/config":
                    with engine.lock:
                        if engine.running or listener.pending is not None:
                            raise ValueError("请先暂停监听或取消等待登录，再修改配置。")
                        result = {"config": engine.config.save(values)}
                elif path == "/api/model-test":
                    text = str(values.get("text", "")).strip()
                    if not text:
                        raise ValueError("请输入一句试聊内容。")
                    platform = values.get("platform", "qq")
                    if platform not in ("qq", "wechat"):
                        raise ValueError("请选择微信或 QQ。")
                    config, key = engine.model_settings(dict(engine.config.get(), platform=platform, kind="private"))
                    plan = generate_plan(engine.with_owner_rules(config), key, [], text)
                    result = {"plan": plan, "model": config["model"]}
                elif path in ("/api/qq-status", "/api/platform-status", "/api/platform-start", "/api/qq-start", "/api/search"):
                    platform = values.get("platform", "qq")
                    if platform not in ("qq", "wechat"):
                        raise ValueError("请选择微信或 QQ。")
                    if path == "/api/search":
                        query = str(values.get("query", "")).strip()
                        if not query:
                            raise ValueError("请输入联系人或群聊名称。")
                        result = engine.search(platform, query)
                    elif path.endswith("-start"):
                        result = engine.start_platform(platform)
                    else:
                        result = engine.status_platform(platform)
                elif path == "/api/contact-policy":
                    policy = {key: values[key] for key in ("mode", "persona", "relationship") if key in values}
                    result = engine.update_contact(str(values.get("contact_id", "")), policy)
                elif path == "/api/approve":
                    result = engine.approve(str(values.get("id", "")))
                elif path == "/api/cancel":
                    result = engine.cancel(str(values.get("id", "")))
                elif path == "/api/contact-add":
                    result = engine.add_contact(values)
                elif path == "/api/contact-memory":
                    result = engine.prepare_contact_memory(str(values.get("contact_id") or ""))
                elif path == "/api/contact-remove":
                    with engine.lock:
                        if engine.running:
                            raise ValueError("请先暂停监听，再移除聊天对象。")
                        engine.config.remove_contact(str(values.get("contact_id", "")))
                        result = {"removed": True}
                elif path == "/api/start":
                    result = listener.start(**{k: values[k] for k in ("maintenance_cursor", "maintenance_account", "maintenance_wechat_since")
                                               if k in values})
                elif path == "/api/stop":
                    result = listener.stop()
                elif path == "/api/reconcile":
                    result = engine.reconcile(str(values.get("id", "")))
                elif path == "/api/retry-before-send":
                    result = engine.retry_before_send(str(values.get("id", "")))
                elif path == "/api/shutdown":
                    result = listener.shutdown(values.get("only_if_idle", False))
                    if result.get("stopped"):
                        threading.Timer(0.3, shutdown).start()
                else:
                    return self.reply({"error": "没有此操作。"}, 404)
                self.reply(result if result is not None else {"ok": True})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                self.reply({"error": engine._error(exc)}, 400)
    return Handler

class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

def lock_profile(directory):
    """Hold the profile until exit, including when a second process uses another HTTP port."""
    handle = (directory / "workbench.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("这个数据目录已有工作台在使用，请打开已运行的工作台。") from None
    return handle

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--open", action="store_true", help="Open settings in the user's browser")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA))
    args = parser.parse_args()
    address = f"http://127.0.0.1:{args.port}"
    config = ConfigStore(args.data_dir)
    # Lock the server port before initializing persistent state or recovering jobs.
    try:
        server = LocalServer(("127.0.0.1", args.port), BaseHTTPRequestHandler)
    except OSError:
        try:
            with urlopen(address + "/api/health", timeout=2) as response:
                health = json.load(response)
            if health.get("service") == "chat-workbench" and health.get("root") == str(ROOT):
                if args.open:
                    webbrowser.open(address)
                return 0
        except Exception:
            pass
        raise RuntimeError(f"端口 {args.port} 已被其它程序占用。") from None
    with server, lock_profile(config.directory):
        store = Store(config.directory / "messages.sqlite3")
        engine = Engine(config, store)
        server.RequestHandlerClass = make_handler(engine, server.shutdown, args.port)
        store.event("info", "设置服务已启动。自动回复尚未启用，关闭网页后服务仍会保留。")
        atomic_json(config.directory / "service.json", {"pid": os.getpid(), "url": address})
        if args.open:
            webbrowser.open(address)
        try:
            server.serve_forever(poll_interval=0.25)
        finally:
            engine.close()
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        DEFAULT_DATA.mkdir(exist_ok=True, parents=True)
        (DEFAULT_DATA / "startup-error.txt").write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")
        raise
