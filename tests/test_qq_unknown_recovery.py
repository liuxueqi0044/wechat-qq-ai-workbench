"""A lost QQ receipt cannot authorize a resend or silence unrelated future turns."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from config import ConfigStore
from engine import Engine
from storage import Store
from test_private_engine import PrivateClient, TEMP


class AccountClient(PrivateClient):
    history_changes = None

    def call(self, name, args):
        packet = super().call(name, args)
        if name in ("qq_status", "qq_wait_messages", "qq_history"):
            packet["memory_account"] = "original-account"
        if name == "qq_history":
            packet.update(contact_id=args["contact_id"], kind="private", scope=args["scope"])
            packet.update(self.history_changes or {})
        return packet


class UnknownRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.config = ConfigStore(folder.name)
        self.config.save(dict(base_url="http://localhost:11434", mode="auto", qq_all_private=True))
        self.client = AccountClient()
        self.cid = TEMP["contact_id"]
        self.restart()
        self.client.add(TEMP, "旧问题")
        self.engine._read_qq_feed()
        job = self.store.batch(self.engine._contact(self.cid), 0)
        self.jid = job["id"]
        self.store.install_plan(job, {"action": "reply", "reason": "", "next_state": "active",
            "initial_delay_sec": 0, "bubbles": [{"text": "旧回复", "gap_sec": 0}]}, False)
        self.rid = self.store.claim(self.jid)["request_id"]
        # Simulate termination after claim, before recording an outcome.

    def restart(self):
        self.store = Store(self.path)
        self.engine = Engine(self.config, self.store, self.client, lambda *_: "新回复")
        with patch("engine.threading.Thread"):
            self.engine.start()

    def assert_retired(self):
        self.assertNotIn(self.cid, self.engine.blocked)
        job = self.store.job(self.jid)
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("程序在发送确认前退出", job["error"])
        self.assertEqual(job["bubbles"][0]["status"], "unknown")
        self.assertEqual(job["bubbles"][0]["request_id"], self.rid)
        self.assertIsNone(job["bubbles"][0]["settled_at"])
        self.assertFalse(self.client.sent)

    def test_different_manual_message_retires_plan_on_start_without_inventing_receipt(self):
        self.client.add(TEMP, "本人另有回复", own=True, text_parsed=True)
        self.restart()
        self.assert_retired()
        self.assertFalse(self.store.ready_contacts())
        self.restart()
        self.assert_retired()
        with self.assertRaises(ValueError):
            self.engine.retry_before_send(self.jid)

    def test_incoming_after_unconfirmed_send_starts_a_new_turn_only_once(self):
        self.restart()
        self.assertIn(self.cid, self.engine.blocked)
        self.client.add(TEMP, "新问题")
        self.engine._read_qq_feed()
        self.assert_retired()
        c = self.engine._contact(self.cid)
        current = self.store.batch(c, 0)
        self.assertNotEqual(current["id"], self.jid)
        self.engine._reply(c, current)
        self.engine._read_qq_feed()
        self.assertEqual(self.client.sent, [(self.cid, "新回复")])
        self.assertFalse(self.store.ready_contacts())

    def test_equivalent_or_unreadable_own_message_does_not_prove_a_new_turn(self):
        self.client.add(TEMP, "旧回复", own=True, text_parsed=True)
        self.client.add(TEMP, "", own=True, text_parsed=False)
        self.restart()
        self.assertIn(self.cid, self.engine.blocked)
        self.assertEqual(self.store.job(self.jid)["status"], "unknown")
        self.assertFalse(self.client.sent)

    def test_no_cross_account_or_unverified_contact_recovery(self):
        self.client.add(TEMP, "本人已回复", own=True, text_parsed=True)
        for change in ({"memory_account": "other"}, {"contact_id": "qq:private:other"},
                       {"kind": "group"}, {"messages": self.client.feed[1:]}):
            with self.subTest(change=list(change)):
                self.client.history_changes = change
                self.restart()
                self.assertIn(self.cid, self.engine.blocked)
                self.assertEqual(self.store.job(self.jid)["status"], "unknown")
                self.assertFalse(self.client.sent)

    def test_old_anchor_outside_history_requires_matching_live_event(self):
        self.client.history_changes = {"messages": []}
        self.restart()
        self.assertIn(self.cid, self.engine.blocked)
        row = self.client.add(TEMP, "很久以后的新问题", timestamp=int(time.time()) + 30)
        self.client.history_changes = {"messages": [row]}
        self.engine._read_qq_feed()
        self.assert_retired()
        self.assertEqual(self.store.ready_contacts(), {self.cid})

    def ledger_unknown(self):
        job = self.store.job(self.jid)
        self.store.settle(job, job["bubbles"][0], "unknown", "ledger_unknown")
        self.engine._await_receipt(self.engine._contact(self.cid))
        bubble = self.store.job(self.jid)["bubbles"][0]
        self.assertLessEqual(bubble["sent_at"], bubble["settled_at"])
        return bubble

    def test_history_recovers_two_missed_incoming_rows_without_a_new_feed_event(self):
        bubble = self.ledger_unknown()
        end = int(bubble["settled_at"])
        rows = [self.client.add(TEMP, text, timestamp=end + i, text_parsed=True)
                for i, text in enumerate(("等一下", "还有件事"), 1)]
        # QQ history already has these messages, but the shared cursor has passed both.
        self.engine.feed_cursor = str(len(self.client.feed))
        self.engine._poll_qq_receipts()
        self.engine._poll_qq_receipts()
        self.assertNotIn(self.cid, self.engine.blocked)
        job = self.store.job(self.jid)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["bubbles"][0]["status"], "unknown")
        self.assertEqual(job["bubbles"][0]["request_id"], self.rid)
        self.assertEqual(self.store.ready_contacts(), {self.cid})
        c = self.engine._contact(self.cid)
        current = self.store.batch(c, 0)
        self.assertEqual(current["incoming"], "等一下\n还有件事")
        self.client.feed.extend(row.copy() for row in rows)
        self.engine._read_qq_feed()
        self.assertFalse(self.store.ready_contacts())
        self.assertEqual(self.store.job(current["id"])["status"], "generating")
        self.assertFalse(self.client.sent)

    def test_unique_own_echo_in_complete_ledger_window_is_observed_without_resending(self):
        bubble = self.ledger_unknown()
        row = self.client.add(TEMP, bubble["text"], own=True, text_parsed=True,
                              timestamp=int(bubble["sent_at"]))
        self.engine._poll_qq_receipts()
        self.engine._poll_qq_receipts()
        self.engine._read_qq_feed()
        self.assertNotIn(self.cid, self.engine.blocked)
        job = self.store.job(self.jid)
        self.assertEqual(job["status"], "observed")
        self.assertEqual(job["bubbles"][0]["status"], "observed")
        self.assertTrue(self.store.bot_receipt(self.cid, row["message_id"]))
        self.assertEqual(self.store.session(self.cid)["phase"], "idle")
        self.assertFalse(self.store.ready_contacts())
        self.assertFalse(self.client.sent)

    def assert_no_ledger_match(self):
        self.engine._poll_qq_receipts()
        self.assertIn(self.cid, self.engine.blocked)
        job = self.store.job(self.jid)
        self.assertEqual(job["status"], "unknown")
        self.assertEqual(job["bubbles"][0]["status"], "unknown")
        self.assertFalse(self.store.ready_contacts())
        self.assertFalse(self.client.sent)

    def test_ledger_echo_must_belong_to_original_account(self):
        bubble = self.ledger_unknown()
        self.client.add(TEMP, bubble["text"], own=True, text_parsed=True,
                        timestamp=int(bubble["sent_at"]))
        self.client.history_changes = {"memory_account": "other"}
        self.assert_no_ledger_match()

    def test_two_matching_ledger_echoes_are_ambiguous(self):
        bubble = self.ledger_unknown()
        for _ in range(2):
            self.client.add(TEMP, bubble["text"], own=True, text_parsed=True,
                            timestamp=int(bubble["sent_at"]))
        self.assert_no_ledger_match()

    def test_ledger_echo_after_submission_window_is_not_a_receipt(self):
        bubble = self.ledger_unknown()
        self.client.add(TEMP, bubble["text"], own=True, text_parsed=True,
                        timestamp=int(bubble["settled_at"]) + 60)
        self.assert_no_ledger_match()

    def test_sleep_during_send_restores_offline_turn_and_only_requests_exact_draft_cleanup(self):
        start = time.time() - 4800
        with self.store.db() as db:
            db.execute("UPDATE bubbles SET sent_at=? WHERE request_id=?", (start, self.rid))
        self.ledger_unknown()
        self.client.add(TEMP, "第一条", timestamp=int(start + 105), text_parsed=True)
        self.client.add(TEMP, "第二条", timestamp=int(start + 119), text_parsed=True)
        original = self.client.call
        cleanups = []
        def handle(name, args):
            if name == "qq_bind_target":
                cleanups.append(args)
                return dict(messages_sent=0, draft_recovery="cleared")
            return original(name, args)
        with patch.object(self.client, "call", side_effect=handle):
            self.engine._poll_qq_receipts()
            self.engine._read_qq_feed()
        self.assertEqual(cleanups, [dict(contact_id=self.cid, scope="private",
                                       recover_aborted_draft_request_id=self.rid)])
        self.assertEqual(self.store.batch(self.engine._contact(self.cid), 0)["incoming"], "第一条\n第二条")
        self.assertEqual(self.store.job(self.jid)["bubbles"][0]["status"], "unknown")
        self.assertFalse(self.client.sent)
