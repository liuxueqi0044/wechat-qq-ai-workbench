"""Delayed WeChat receipts use a synthetic native feed and an isolated workbench DB."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import FakeConfig, message
from test_scheduler import Duplex, WX, plan
from engine import Engine
from storage import Store


class WechatRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "workbench.db")
        self.client = Duplex()
        self.config = FakeConfig()
        self.config.value["contacts"] = [WX]
        self.cid = WX["contact_id"]
        self.rows = self.client.rows.setdefault("filehelper", [])
        self.receipt = {"status": "unknown", "reason": "receipt_pending"}
        self.queries = []
        self.attempts = []
        call = self.client.call

        def adapter(name, args):
            if name == "wechat_reconcile_send":
                self.queries.append(dict(args))
                return self.receipt
            if name == "wechat_send_text":
                self.attempts.append(dict(args))
                return {"status": "unknown"}
            return call(name, args)

        self.client.call = adapter
        self.engine = Engine(self.config, self.store, self.client, lambda *_: plan("first", "second"))
        self.engine.active = self.config.get()
        self.engine.running = True
        self.engine.stop_event.clear()
        self.add_row(1, "initial")
        self.engine._refresh(WX)
        self.job = self.store.batch(WX, 0)
        self.engine._reply(WX, self.job)
        self.assertEqual(self.store.job(self.job["id"])["status"], "unknown")

    def add_row(self, number, text, own=False):
        self.rows.append(message(f"wx-row-{number}", text, local_id=number, timestamp=int(time.time()), is_self=own))

    def confirmed(self):
        self.receipt = {"status": "sent_confirmed", "confirmed_messages": [{"message_id": "wx-row-3"}]}

    def test_poll_holds_inputs_excludes_bot_echo_and_never_revives_later_bubble(self):
        self.add_row(2, "before echo")
        self.add_row(3, "first", True)
        self.add_row(4, "after echo")
        with patch("engine.time.monotonic", return_value=100):
            self.engine._refresh(WX)
            self.engine._refresh(WX)
        self.assertEqual(self.queries, self.attempts)
        self.assertEqual(self.engine.state()["sessions"][0]["phase"], "unknown")
        self.assertIsNone(self.store.batch(WX, 0))
        self.assertTrue(self.store.has_inflight())

        # A delayed native receipt may arrive after the original rows have left history.
        self.rows.clear()
        self.confirmed()
        with patch("engine.time.monotonic", return_value=200):
            self.engine._refresh(WX)
            self.engine._refresh(WX)
        old = self.store.job(self.job["id"])
        self.assertEqual([b["status"] for b in old["bubbles"]], ["sent_confirmed", "cancelled"])
        self.assertEqual(old["status"], "cancelled")
        self.assertTrue(self.store.bot_receipt(self.cid, "wx-row-3"))
        self.assertEqual(self.store.batch(WX, 0)["incoming"], "before echo\nafter echo")
        self.assertIsNone(self.store.batch(WX, 0))
        self.assertEqual(self.queries, self.attempts * 2)
        self.assertEqual(len(self.attempts), 1)
        self.assertNotIn(self.cid, self.engine.blocked)

    def test_real_manual_reply_supersedes_only_older_held_input(self):
        self.add_row(2, "already answered")
        self.add_row(3, "first", True)
        self.add_row(4, "human answer", True)
        self.add_row(5, "new question")
        self.engine._refresh(WX)
        self.rows.clear()
        self.confirmed()
        self.engine.reconcile(self.job["id"])
        self.engine._refresh(WX)
        self.assertEqual(self.store.batch(WX, 0)["incoming"], "new question")

    def test_missing_ledger_keeps_contact_held_and_reports_once(self):
        self.receipt = {"status": "unknown", "reason": "request_not_recorded"}
        for now in (100, 103, 110):
            with patch("engine.time.monotonic", return_value=now):
                self.engine._refresh(WX)
        self.assertEqual(len([e for e in self.store.events() if "台账中没有" in e["message"]]), 1)
        with self.assertRaisesRegex(ValueError, "台账中没有"):
            self.engine.reconcile(self.job["id"])
        self.assertEqual(self.store.job(self.job["id"])["status"], "unknown")
        self.assertEqual(len(self.attempts), 1)

    def test_explicit_stop_discards_held_and_does_not_reply_to_offline_inputs(self):
        self.add_row(2, "held")
        self.add_row(3, "first", True)
        self.engine._refresh(WX)
        self.engine.stop()
        self.add_row(4, "arrived while stopped")
        self.confirmed()
        with patch("engine.threading.Thread"):
            self.engine.start()
        self.assertTrue(self.store.bot_receipt(self.cid, "wx-row-3"))
        self.assertIsNone(self.store.batch(WX, 0))
        self.assertFalse(self.store.has_inflight())
        self.assertEqual(len(self.attempts), 1)

    def test_process_recovery_preserves_buffered_input_and_can_start_with_only_one_held_contact(self):
        self.add_row(2, "buffer survives process exit")
        self.add_row(3, "first", True)
        self.engine._refresh(WX)
        self.store = Store(self.store.path)
        self.engine = Engine(self.config, self.store, self.client)
        self.rows.clear()
        with patch("engine.threading.Thread"):
            started = self.engine.start()
        self.assertEqual(started["ready_contacts"], 1)
        self.assertIsNone(self.store.batch(WX, 0))
        self.confirmed()
        self.engine.reconcile(self.job["id"])
        self.engine._refresh(WX)
        self.assertEqual(self.store.batch(WX, 0)["incoming"], "buffer survives process exit")
        self.assertEqual(len(self.attempts), 1)

    def test_human_reply_during_process_outage_still_supersedes_held_turn(self):
        self.add_row(2, "responded while app down")
        self.add_row(3, "first", True)
        self.engine._refresh(WX)
        self.add_row(4, "handled by human", True)
        self.store = Store(self.store.path)
        self.engine = Engine(self.config, self.store, self.client)
        self.confirmed()
        with patch("engine.threading.Thread"):
            self.engine.start()
        self.assertIsNone(self.store.batch(WX, 0))
        self.assertEqual(len(self.attempts), 1)

    def test_paused_contact_leaves_new_input_in_observation_mode_after_recovery(self):
        self.add_row(2, "already waiting")
        self.add_row(3, "first", True)
        self.engine._refresh(WX)
        self.config.value["contacts"] = [dict(WX, mode="paused")]
        self.engine.active = self.config.get()
        self.confirmed()
        self.add_row(4, "new while paused")
        with patch("engine.time.monotonic", return_value=time.monotonic() + 120):
            self.engine._refresh(self.engine._contact(self.cid))
        self.assertIsNone(self.store.batch(WX, 0))
        self.assertFalse(any("已恢复监听" in e["message"] for e in self.store.events()))
