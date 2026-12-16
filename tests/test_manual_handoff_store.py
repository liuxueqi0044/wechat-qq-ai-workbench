import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import Store


class HandoffStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "messages.db"
        self.s = Store(self.path)
        self.s.set_memory_account("account-A")
        self.c = {"contact_id": "qq:private:test", "kind": "private", "display_name": "Test"}
        self.cid = self.c["contact_id"]
        clock = patch("storage.time.time", return_value=1_000.)
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def observe(self, mid, stamp, own=False, order=None, paused=False):
        row = dict(message_id=mid, is_self=own, text_parsed=True, text=mid, timestamp=stamp)
        if order is not None:
            row.update(source_table="c2c_msg_table", source_order=order)
        return self.s.observe(self.cid, [row], None, 0, paused)

    def test_handoff_counts_from_first_unanswered_input_even_after_long_gap(self):
        self.observe("human", 100)
        self.observe("manual", 200, True)
        self.observe("first", 1_000)
        self.observe("extra", 1_085)
        self.assertEqual(self.s.session(self.cid)["due_at"], 1_120.)
        self.now.return_value = 1_119.99
        self.assertIsNone(self.s.batch(self.c, 0))
        self.assertNotIn(self.cid, self.s.ready_contacts())
        self.now.return_value = 1_120.
        self.assertIn(self.cid, self.s.ready_contacts())
        job = self.s.batch(self.c, 4)
        self.assertEqual(job["manual_handoff_due"], 1)
        self.assertEqual(job["incoming"], "first\nextra")
        self.assertEqual(job["contact_id"], self.cid)
        self.assertEqual(self.s.retry_anchor(job)["message_id"], "extra")
        self.s.install_plan(job, {"action": "reply", "reason": "", "next_state": "active",
            "initial_delay_sec": 0, "bubbles": [{"text":"ok", "gap_sec":0}]}, False)
        bubble = self.s.claim(job["id"])
        self.s.settle(job,bubble,"sent_confirmed",confirmed=[{"message_id":"ai","timestamp":1_121}])
        self.assertEqual(self.observe("ai",1_121,True),0)
        self.observe("ordinary", 1_122)
        self.assertEqual(self.s.batch(self.c, 0)["manual_handoff_due"],0)

    def test_returning_human_answers_pending_and_next_input_starts_fresh_window(self):
        self.observe("manual", 990, True)
        self.observe("first", 1_000)
        self.observe("human_answer", 1_050, True)
        self.now.return_value = 1_200
        self.assertIsNone(self.s.batch(self.c, 0))
        self.assertNotIn(self.cid,self.s.ready_contacts())
        self.observe("second", 1_200)
        self.assertEqual(self.s.session(self.cid)["due_at"],1_320)
        self.observe("paused",1_220,paused=True)
        self.assertEqual(self.s.session(self.cid)["phase"],"paused")

    def test_late_older_human_input_never_cancels_a_newer_plan(self):
        self.observe("newer", 1_000, order=20)
        job=self.s.batch(self.c,0)
        self.observe("old_manual",1_000,True,10)
        self.assertEqual(self.s.job(job["id"])["status"],"generating")
        self.assertEqual(self.s.retry_anchor(job)["message_id"],"newer")
        self.observe("old_inbound",990,order=7)
        self.assertEqual(self.s.job(job["id"])["status"],"generating")

    def test_late_manual_before_pending_keeps_newer_input_and_original_deadline(self):
        self.observe("current", 1_000, order=20)
        self.observe("manual", 1_000, True, order=10)
        self.assertEqual(self.s.session(self.cid)["due_at"], 1_120)
        self.now.return_value = 1_120
        job = self.s.batch(self.c, 0)
        self.assertEqual(job["incoming"], "current")
        self.assertEqual(self.s.retry_anchor(job)["message_id"], "current")

    def test_late_bot_receipt_corrects_manual_identity_and_unblocks_followup(self):
        self.observe("q",990)
        first = self.s.batch(self.c,0)
        self.s.install_plan(first,{"action":"reply","reason":"","next_state":"active","initial_delay_sec":0,
                            "bubbles":[{"text":"ai_echo","gap_sec":0}]},False)
        bubble=self.s.claim(first["id"])
        self.observe("ai_echo",995,True)
        self.observe("q2",1_000)
        self.assertEqual(self.s.session(self.cid)["phase"],"manual_wait")
        self.s.settle(first,bubble,"sent_confirmed",confirmed=[{"message_id":"ai_echo","timestamp":995}])
        self.assertTrue(self.s.bot_receipt(self.cid,"ai_echo"))
        self.assertEqual(self.s.session(self.cid)["phase"],"buffering")

    def test_correction_during_handoff_planning_keeps_initial_deadline(self):
        self.observe("manual", 800, True)
        self.observe("first", 1_000)
        self.now.return_value = 1_120
        old = self.s.batch(self.c, 0)
        self.observe("extra", 1_120)
        self.assertEqual(self.s.job(old["id"])["status"], "cancelled")
        self.assertEqual(self.s.session(self.cid)["due_at"],1_120)
        new = self.s.batch(self.c, 0)
        self.assertEqual(new["incoming"],"first\nextra")
        self.assertEqual(self.s.retry_anchor(new)["message_id"],"extra")

    def test_handoff_superseded_by_sender_waits_for_feed_and_keeps_original_deadline(self):
        self.observe("manual", 800, True)
        self.observe("first", 1_000)
        self.now.return_value = 1_120
        old = self.s.batch(self.c, 0)
        self.s.install_plan(old, {"action": "reply", "reason": "", "next_state": "active", "initial_delay_sec": 0,
                                  "bubbles": [{"text": "过期答复", "gap_sec": 0}]}, False)
        self.s.settle(old, self.s.claim(old["id"]), "cancelled", "qq_private_reply_superseded")
        self.assertNotIn(self.cid, self.s.ready_contacts())
        self.observe("extra", 1_120)
        self.assertEqual(self.s.session(self.cid)["due_at"], 1_120)
        new = self.s.batch(self.c, 0)
        self.assertEqual(new["incoming"], "first\nextra")
        self.assertEqual(self.s.retry_anchor(new)["message_id"], "extra")

    def test_human_priority_survives_restart_and_is_scoped_to_account(self):
        self.observe("manual",800,True)
        self.s=Store(self.path)
        self.s.set_memory_account("account-A")
        self.observe("first",1000)
        self.assertEqual(self.s.session(self.cid)["due_at"],1120)
        self.s.discard_pending()
        self.s.set_memory_account("account-B")
        self.observe("other-account",1001)
        self.assertEqual(self.s.session(self.cid)["phase"],"buffering")
        self.assertEqual(self.s.batch(self.c,0)["incoming"],"other-account")
