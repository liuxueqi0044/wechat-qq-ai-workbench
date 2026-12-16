import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.request import Request, urlopen

from app import ListenerControl, make_handler


class LoginWaitTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock(running=False, lock=threading.RLock())
        self.engine.config.get.return_value = {"qq_all_friends": True}
        self.login = {"database_ready": True, "isolation_mode": True, "action_required":
                      {"code": "manual_isolated_qq_login_required"}}

    def test_verified_login_starts_once(self):
        started = threading.Event()
        self.engine.start.side_effect = started.set
        self.engine.status_platform.side_effect = [self.login, {"isolated_logged_in": True}]
        listener = ListenerControl(self.engine, interval=0.02)
        with self.engine.lock:
            self.assertTrue(listener.start()["waiting_for_qq_login"])
            self.assertTrue(listener.start()["waiting_for_qq_login"])
        self.assertTrue(started.wait(2))
        self.engine.start.assert_called_once_with()
        self.assertIsNone(listener.pending)

    def test_stop_cancels_pending_start(self):
        self.engine.config.get.return_value = {"qq_all_private": True, "qq_all_friends": False}
        self.engine.status_platform.return_value = self.login
        listener = ListenerControl(self.engine, interval=60)
        listener.start()
        token = listener.pending
        listener.stop()
        listener._await_login(token)
        self.assertTrue(token.is_set())
        self.assertIsNone(listener.pending)
        self.engine.start.assert_not_called()

    def test_lost_isolation_does_not_arm_forever(self):
        failed = threading.Event()
        self.engine._fail.side_effect = lambda *_: failed.set()
        self.engine.status_platform.side_effect = [self.login, {"isolated_logged_in": False}]
        listener = ListenerControl(self.engine, interval=0.02)
        listener.start()
        self.assertTrue(failed.wait(2))
        self.assertIsNone(listener.pending)
        self.engine.start.assert_not_called()

    def test_maintenance_start_never_silently_enters_normal_login_wait(self):
        listener = ListenerControl(self.engine)
        with self.assertRaisesRegex(ValueError, "同时提供"):
            listener.start(maintenance_cursor="c")
        listener.pending = threading.Event()
        with self.assertRaisesRegex(ValueError, "等待 QQ 登录"):
            listener.start(maintenance_cursor="c", maintenance_account="a")
        self.engine.start.assert_not_called()
        self.assertFalse(listener.pending.is_set())

    def test_idle_shutdown_refuses_work_and_returns_locked_cursor_when_idle(self):
        self.engine.running = True
        self.engine._feed_scope.return_value = "private"
        self.engine.feed_cursor = "opaque"
        self.engine.memory_account = "account"
        listener = ListenerControl(self.engine)
        self.engine.store.has_inflight.return_value = True
        self.assertEqual(listener.shutdown(True), {"busy": True})
        self.engine.store.has_inflight.return_value = False
        listener.pending = threading.Event()
        self.assertEqual(listener.shutdown(True), {"busy": True})
        self.engine.stop.assert_not_called()
        listener.pending = None
        self.assertEqual(listener.shutdown(True), {"stopped": True, "maintenance_cursor": "opaque",
                                                   "maintenance_account": "account"})
        self.engine.stop.assert_called_once_with()
        with self.assertRaisesRegex(ValueError, "正在关闭"):
            listener.start()

    def test_http_routes_forward_maintenance_and_busy_shutdown(self):
        shutdown = Mock()
        self.engine.start.return_value = {"running": True, "maintenance_resumed": True}
        self.engine.store.has_inflight.return_value = True
        with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
            port = server.server_port
            server.RequestHandlerClass = make_handler(self.engine, shutdown, port)
            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            def post(path, data):
                request = Request(f"http://127.0.0.1:{port}/api/{path}", data=json.dumps(data).encode(),
                                  headers={"X-Workbench": "1"})
                with urlopen(request, timeout=2) as response:
                    return json.load(response)
            try:
                checkpoint = dict(maintenance_cursor="opaque", maintenance_account="account")
                self.assertTrue(post("start", checkpoint)["maintenance_resumed"])
                self.engine.start.assert_called_once_with(**checkpoint)
                self.assertEqual(post("shutdown", {"only_if_idle": True}), {"busy": True})
                self.engine.stop.assert_not_called()
                shutdown.assert_not_called()
            finally:
                server.shutdown()
                worker.join(2)
