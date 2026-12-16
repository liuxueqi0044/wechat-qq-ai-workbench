import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from config import ConfigStore
from engine import Engine
from storage import Store
from test_engine import ALICE, message
from test_private_engine import GROUP, TEMP, PrivateClient


WX = {"contact_id": "wechat:private:wx-test", "platform": "wechat", "kind": "private", "display_name": "微信测试"}


class MixedScopeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = ConfigStore(folder.name)
        self.cfg.save(dict(base_url="http://localhost:11434", mode="auto", qq_all_private=True))
        for contact in (WX, ALICE, GROUP):
            self.cfg.add_contact(contact)
        self.store = Store(Path(folder.name) / "local.sqlite3")
        self.qq = PrivateClient()
        self.wxrows = []
        self.wx_calls = []

        def call(name, args):
            if name.startswith("qq_"):
                return self.qq.call(name, args)
            self.wx_calls.append((name, args))
            if name == "wechat_status":
                return dict(isolation_mode=True, database_ready=True, isolated_logged_in=True)
            self.assertEqual(args["contact_id"], "wx-test")
            self.assertNotIn("scope", args)
            if name == "wechat_wait_messages":
                return {"messages": [], "cursor": 17}
            if name == "wechat_history":
                return {"messages": self.wxrows.copy()}
            if name == "wechat_send_text":
                return {"status": "sent_confirmed"}
            self.fail(name)

        self.engine = Engine(self.cfg, self.store, model=lambda *_: "收到")
        self.engine.client.call = call

    def start(self):
        with patch("engine.threading.Thread"):
            self.engine.start()

    def test_private_scope_by_itself_excludes_wechat(self):
        self.start()
        self.assertFalse(self.engine._contact_managed(WX["contact_id"]))
        self.assertTrue(self.engine._contact_managed(ALICE["contact_id"]))
        self.assertEqual(self.wx_calls, [])

    def test_both_platforms_poll_and_reply_to_their_own_messages(self):
        self.cfg.save({"include_selected_wechat": True})
        self.start()
        self.assertEqual(len(self.engine.threads), 3)
        self.assertFalse(self.engine._contact_managed(GROUP["contact_id"]))
        self.wxrows.append(message("wx-17"))
        self.qq.add(TEMP, "你好", is_friend=False)
        self.engine._read_qq_feed()
        # A reconnecting QQ feed must not stop a healthy selected WeChat.
        self.engine.feed_retry_at = 1
        self.assertTrue(self.engine._sync_current(WX, lambda: True))
        self.engine.feed_retry_at = 0
        for cid in (WX["contact_id"], TEMP["contact_id"]):
            self.assertTrue(self.engine._contact_managed(cid))
            contact = self.engine._contact(cid)
            job = self.store.batch(contact, 0)
            self.engine._reply(contact, job)
            self.assertEqual(self.store.job(job["id"])["status"], "sent_confirmed")
        self.assertEqual(len([1 for name, _ in self.wx_calls if name == "wechat_send_text"]), 1)
        self.assertEqual(len(self.qq.sent), 1)
        state = self.engine.state()
        self.assertEqual(state["qq_private_scope"]["active_sessions"], 2)
        self.assertEqual({c["contact_id"] for c in state["sessions"]},
                         {WX["contact_id"], ALICE["contact_id"], TEMP["contact_id"]})

    def test_selected_wechat_keeps_new_messages_during_private_cutover(self):
        self.cfg.save({"include_selected_wechat": True})
        self.start()
        self.engine.stop()
        self.wxrows.extend([message("old", timestamp=time.time() - 400), message("during")])
        self.engine.threads = []  # The patched thread constructors did not launch workers.
        call = self.engine.client.call
        def with_account(name, args):
            result = call(name, args)
            return dict(result, memory_account="fixture") if name == "qq_status" else result
        with patch.object(self.engine.client, "call", side_effect=with_account), patch("engine.threading.Thread"):
            self.engine.start(maintenance_cursor="0", maintenance_account="fixture",
                              maintenance_wechat_since=int(time.time()) - 2)
        job = self.store.batch(WX, 0)
        self.assertEqual(self.store.inputs(job)[0]["message_id"], "during")
