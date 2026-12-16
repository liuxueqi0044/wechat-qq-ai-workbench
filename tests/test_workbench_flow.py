"""HTTP-to-scheduler regression with a simulated isolated desktop and two conversations."""

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import make_handler
from config import ConfigStore
from engine import Engine
from storage import Store


class DesktopFixture:
    def __init__(self, directory):
        self.home = Path(directory)
        self.rows = {"qq:private:12001": [], "wxid_fixture": []}
        self.sent = []
        self.lock = threading.RLock()

    def record(self, cid, text, own=False):
        with self.lock:
            row = {
                "message_id": str(len(self.rows[cid]) + 1),
                "timestamp": time.time(),
                "text": text,
                "is_self": own,
                "text_parsed": True,
                "sender_id": "self" if own else "peer",
            }
            self.rows[cid].append(row)
            return row

    def call(self, name, args=None):
        _, op = name.split("_", 1)
        args = args or {}
        cid = args.get("contact_id")
        with self.lock:
            if op == "status":
                return {
                    "database_ready": True,
                    "isolation_mode": True,
                    "isolated_logged_in": True,
                    "receiver_ready": True,
                    "sender_bound_to_isolated_desktop": True,
                }
            if op == "bind_target":
                return {"bound": True, "contact": {"contact_id": cid, "display_name": "本地测试"}}
            if op == "wait_messages":
                rows = self.rows[cid]
                offset = int(args.get("cursor") or 0)
                return {
                    "messages": [r.copy() for r in rows[offset:] if not r["is_self"]],
                    "cursor": len(rows),
                }
            if op == "history":
                return {"messages": [r.copy() for r in self.rows[cid]]}
            if op == "send_text":
                row = self.record(cid, args["text"], own=True)
                self.sent.append((cid, args["text"]))
                return {"status": "sent_confirmed", "confirmed_messages": [row.copy()]}
            raise AssertionError(name)

    def close(self):
        pass


class WorkbenchFlowTests(unittest.TestCase):
    def test_platforms_review_then_cancel_manually_during_gap(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = ConfigStore(folder)
            cfg.save(
                {"base_url": "http://localhost:11434/v1", "model": "fixture", "debounce_seconds": 0.5}
            )
            transport = DesktopFixture(folder)

            def plan(active, key, history, incoming):
                return {
                    "action": "reply",
                    "reason": "已收到",
                    "next_state": "active",
                    "initial_delay_sec": 0,
                    "recheck_after_sec": None,
                    "bubbles": [{"text": "八点见", "gap_sec": 0}, {"text": "我订位", "gap_sec": 300}],
                }

            engine = Engine(cfg, Store(Path(folder) / "messages.sqlite3"), client=transport, model=plan)
            server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            port = server.server_port
            server.RequestHandlerClass = make_handler(engine, server.shutdown, port)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def api(path, payload=None):
                body = None if payload is None else json.dumps(payload).encode("utf-8")
                req = Request(
                    f"http://127.0.0.1:{port}/api/{path}",
                    data=body,
                    headers={"X-Workbench": "1", "Content-Type": "application/json"},
                )
                with urlopen(req, timeout=10) as response:
                    return json.load(response)

            def until(function):
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    value = function()
                    if value:
                        return value
                    time.sleep(0.05)
                self.fail("工作台没有达到预期状态：" + str(api("state")))

            try:
                qq = "qq:private:12001"
                for platform, cid in (("qq", qq), ("wechat", "wxid_fixture")):
                    api(
                        "contact-add",
                        {
                            "platform": platform,
                            "contact_id": cid,
                            "kind": "private",
                            "display_name": "本地测试",
                        },
                    )
                api("start", {})
                transport.record(qq, "改八点")
                transport.record("wxid_fixture", "明天呢")

                def both_drafts():
                    drafts = [job for job in api("state")["jobs"] if job["status"] == "preview"]
                    return drafts if len(drafts) == 2 else None

                drafts = until(both_drafts)
                self.assertEqual(transport.sent, [])
                target = next(j for j in drafts if j["contact_id"] == qq)
                api("approve", {"id": target["id"]})
                until(lambda: transport.sent)
                transport.record(qq, "我来回复", own=True)
                until(
                    lambda: any(
                        j["id"] == target["id"] and j["status"] == "cancelled"
                        for j in api("state")["jobs"]
                    )
                )
                self.assertEqual(transport.sent, [(qq, "八点见")])
                state = api("conversation?contact_id=" + qq)
                self.assertTrue(any(row["content"] == "我来回复" for row in state["messages"]))
                self.assertEqual(
                    [b["status"] for b in state["jobs"][0]["bubbles"]], ["sent_confirmed", "cancelled"]
                )
            finally:
                engine.close()
                server.shutdown()
                worker.join(5)
                server.server_close()
