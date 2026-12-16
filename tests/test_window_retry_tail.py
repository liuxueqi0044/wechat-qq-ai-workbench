"""An explicit retry should continue only a verified, still-current private plan."""

import unittest
from unittest.mock import patch

import test_private_engine as private
from test_scheduler import plan


class WindowRetryTests(unittest.TestCase):
    def setUp(self):
        fx = private.PrivateEngineTests()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        fx.start()
        self.client, self.store, self.engine = fx.client, fx.store, fx.engine
        self.client.add(private.TEMP, "来信")
        fx.drain()
        self.peer = self.engine._contact(private.TEMP["contact_id"])
        job = self.store.batch(self.peer, 0)
        self.jid = job["id"]
        self.store.install_plan(job, plan("甲", "乙", "丙", gap=3), False)
        self.ids = [b["request_id"] for b in self.store.job(self.jid)["bubbles"]]

    def block(self, issue):
        job = self.store.job(self.jid)
        self.store.settle(job, self.store.claim(self.jid), "blocked_before_send", issue)

    def test_retry_after_window_retries_exhausted_keeps_ids_and_delays(self):
        call = self.client.call
        def unavailable(name, args):
            if name == "qq_send_text":
                return dict(status="blocked_before_send", send_invoked=False,
                            issue="target_not_verified_unique_independent_chat_required:matches=0")
            return call(name, args)

        with patch.object(self.client, "call", side_effect=unavailable), \
                patch("storage.QQ_BUSY_RETRY_DELAYS", (0, 0)):
            for _ in range(3):
                self.engine._dispatch(self.peer, self.jid)
        self.assertEqual(self.store.job(self.jid)["status"], "blocked_before_send")
        self.assertFalse(self.client.sent)
        result = self.engine.retry_before_send(self.jid)
        self.assertEqual(result["job"]["status"], "scheduled")
        for _ in range(2):
            job = self.store.job(self.jid)
            previous = [b for b in job["bubbles"] if b["status"] == "sent_confirmed"][-1]
            self.assertGreaterEqual(job["due_at"], previous["sent_at"] + 3)
            with patch("storage.time.time", return_value=job["due_at"]):
                self.engine._dispatch(self.peer, self.jid)
        self.assertEqual(self.store.job(self.jid)["status"], "sent_confirmed")
        sends = [a["request_id"] for name, a in self.client.calls if name == "qq_send_text"]
        self.assertEqual(sends, self.ids)

    def test_legacy_raw_navigation_error_resumes_tail(self):
        self.block("target_not_verified_independent_chat_not_activated_by_navigation")
        job = self.engine.retry_before_send(self.jid)["job"]
        self.assertEqual([b["status"] for b in job["bubbles"]], ["sent_confirmed", "pending", "pending"])

    def test_second_bubble_block_does_not_resend_confirmed_first(self):
        self.engine._dispatch(self.peer, self.jid)
        due = self.store.job(self.jid)["due_at"]
        with patch("storage.time.time", return_value=due):
            self.block("target_not_verified_unique_independent_chat_required:matches=0")
            job = self.engine.retry_before_send(self.jid)["job"]
        self.assertEqual([b["status"] for b in job["bubbles"]], ["sent_confirmed", "sent_confirmed", "pending"])
        self.assertEqual([text for _, text in self.client.sent], ["甲", "乙"])

    def test_ambiguous_window_does_not_restore_tail(self):
        self.block("target_not_verified_unique_independent_chat_required:matches=2")
        job = self.engine.retry_before_send(self.jid)["job"]
        self.assertEqual([b["status"] for b in job["bubbles"]], ["sent_confirmed", "cancelled", "cancelled"])

    def test_new_message_before_retry_expires_whole_plan(self):
        self.block("target_not_verified_unique_independent_chat_required:matches=0")
        self.client.add(private.TEMP, "不用回了")
        job = self.engine.retry_before_send(self.jid)["job"]
        self.assertEqual(job["status"], "cancelled")
        self.assertFalse(self.client.sent)
