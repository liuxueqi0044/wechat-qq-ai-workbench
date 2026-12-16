"""Exercise human-to-AI handoff through the QQ friend feed with a synthetic clock."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import ConfigStore
from engine import Engine
from storage import Store
from test_engine import ALICE, BOB
from test_friend_engine import FriendClient


class ManualHandoffEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = 1800000000
        clock = patch("storage.time.time", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.config = ConfigStore(folder.name)
        self.config.save(dict(base_url="http://localhost:11434", qq_all_friends=True,
                              debounce_seconds=0.5, mode="auto"))
        self.store = Store(Path(folder.name) / "db.sqlite")
        self.qq = FriendClient()
        self.inputs = []
        def model(cfg, key, history, incoming):
            self.inputs.append((cfg.get("manual_handoff_due"), history, incoming))
            return "已接上"
        self.engine = Engine(self.config, self.store, self.qq, model)
        with patch("engine.threading.Thread"):
            self.engine.start()

    def message(self, peer, text, own=False):
        return self.qq.add(peer, text, own=own, timestamp=self.clock,
                           source_order=len(self.qq.feed) + 1, source_table="c2c_msg_table")

    def drain(self):
        while self.engine._read_qq_feed():
            pass

    def begin_wait(self):
        self.message(ALICE, "我来接", own=True)
        self.drain()
        self.clock += 133
        first = self.message(ALICE, "下午几点见？")
        self.drain()
        self.assertEqual(self.store.session(ALICE["contact_id"])["phase"], "manual_wait")
        return self.engine._contact(ALICE["contact_id"]), first

    def test_waits_two_minutes_for_first_unanswered_message_and_passes_exact_anchor(self):
        c, _ = self.begin_wait()
        self.clock += 90
        self.message(BOB, "另一位好友")
        last = self.message(ALICE, "地点也说一下")
        self.drain()
        self.clock += 29
        self.assertNotIn(c["contact_id"], self.store.ready_contacts())
        other = self.engine._contact(BOB["contact_id"])
        normal = self.engine._next_job(other)
        self.assertFalse(normal.get("manual_handoff_due"))
        self.clock += 1
        self.assertIn(c["contact_id"], self.store.ready_contacts())
        job = self.engine._next_job(c)
        self.engine._reply(c, job)
        self.assertEqual(self.inputs[0][0], True)
        self.assertIn("我来接", str(self.inputs[0][1]))
        self.assertEqual(self.inputs[0][2], "下午几点见？\n地点也说一下")
        args = next(args for name, args in self.qq.calls if name == "qq_send_text")
        self.assertEqual((args["scope"], args["reply_to_message_id"]), ("friends", last["message_id"]))
        # The QQ echo of the confirmed bubble does not re-enable the human wait.
        self.drain()
        self.clock += 1
        self.message(ALICE, "嗯，那就这样")
        self.drain()
        self.clock += 1
        self.assertFalse(self.engine._next_job(c).get("manual_handoff_due"))

    def test_syncs_unpolled_manual_answer_before_generating_at_deadline(self):
        c, _ = self.begin_wait()
        self.clock += 119
        self.message(ALICE, "我已经告诉他时间", own=True)
        self.clock += 1
        self.assertIn(c["contact_id"], self.store.ready_contacts())
        self.assertIsNone(self.engine._next_job(c))
        self.assertFalse(self.inputs)
        self.assertFalse(self.qq.sent)
        self.assertNotIn(c["contact_id"], self.store.ready_contacts())

    def test_human_can_still_answer_while_the_handoff_reply_is_being_generated(self):
        c, _ = self.begin_wait()
        self.clock += 120
        job = self.engine._next_job(c)
        def model(cfg, _key, _history, _incoming):
            self.assertTrue(cfg["manual_handoff_due"])
            self.message(ALICE, "我已经亲自约好了", own=True)
            return "过期的草稿"
        self.engine.model = model
        self.engine._reply(c, job)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertFalse(self.qq.sent)

    def test_deadline_respects_explicit_pause_and_review(self):
        c, _ = self.begin_wait()
        self.engine.update_contact(c["contact_id"], {"mode": "paused"})
        self.clock += 121
        self.assertIsNone(self.engine._next_job(self.engine._contact(c["contact_id"])))
        self.assertFalse(self.qq.sent)
        self.engine.update_contact(c["contact_id"], {"mode": "review"})
        self.message(ALICE, "本人还在聊", own=True)
        self.clock += 1
        self.message(ALICE, "发我时间")
        self.drain()
        self.clock += 120
        c = self.engine._contact(c["contact_id"])
        job = self.engine._next_job(c)
        self.engine._reply(c, job)
        self.assertEqual(self.store.job(job["id"])["status"], "preview")
        self.assertFalse(self.qq.sent)
