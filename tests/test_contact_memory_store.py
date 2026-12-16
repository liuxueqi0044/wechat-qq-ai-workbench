"""Persistent, account-scoped memory over actual incoming and sent chat records."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import Store


CID = "qq:private:20001"
OTHER = "qq:private:20002"


def row(n, text=None, own=False):
    return {"message_id": str(n), "timestamp": float(n), "text": text or f"消息{n}",
            "text_parsed": True, "sender_id": "self" if own else "peer", "is_self": own}


class MemoryStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "messages.sqlite3"
        self.store = Store(self.path)
        self.store.set_memory_account("acct-a")

    def commit(self, snap, text):
        return self.store.save_contact_memory("acct-a", CID, snap["watermark"], snap["through"], text)

    def test_recent_bootstrap_backfills_then_batches_and_includes_previous_input(self):
        self.store.reset_memory(CID, [row(i) for i in range(1, 62)])
        first = self.store.memory_slice("acct-a",CID,exclude_ids=["61"])
        self.assertEqual([r["message_id"] for r in first["rows"]], list(map(str,range(41,61))))
        self.assertTrue(self.commit(first,"近期"))
        self.assertFalse(self.commit(first,"过期并发摘要"))
        for start in (21, 1):
            page = self.store.memory_slice("acct-a",CID)
            self.assertEqual((page["mode"],page["rows"][0]["message_id"]), ("backfill",str(start)))
            self.assertTrue(self.commit(page,"旧资料也已保留"))
        self.store.reset_memory(CID,[row(i) for i in range(62,82)])
        inc = self.store.memory_slice("acct-a",CID,exclude_ids=["81"])
        self.assertEqual(inc["mode"],"incremental")
        self.assertEqual([r["message_id"] for r in inc["rows"]],list(map(str,range(61,81))))
        self.assertTrue(self.commit(inc,"朋友养猫"))
        self.assertFalse(self.store.memory_slice("acct-a",CID)["rows"])
        self.assertGreater(self.store.contact_memory("acct-a",CID)["updated_at"],0)
        reopened = Store(self.path)
        reopened.set_memory_account("acct-a")
        self.assertEqual(reopened.contact_memory("acct-a",CID)["summary"], "朋友养猫")

    def test_excludes_current_turn_keeps_contact_and_account_separate(self):
        self.store.observe(CID,[row(1,"Alice"),row(2,"人工回复",True),row(3,"当前")],None,0)
        self.store.observe(OTHER,[row(1,"另一个联系人")],None,0)
        snap = self.store.memory_slice("acct-a",CID,exclude_ids=["3"])
        self.assertEqual([(r["role"],r["content"]) for r in snap["rows"]],[("user","Alice"),("assistant","人工回复")])
        self.store.set_memory_account("acct-b")
        self.assertFalse(self.commit(snap,"不可串号"))
        self.assertFalse(self.store.import_contact_history("acct-a",CID,[row(7)]))
        self.assertFalse(self.store.timeline(CID,account="acct-a"))
        self.store.observe(CID,[row(1,"Bob")],None,0)
        self.assertEqual([r["content"] for r in self.store.timeline(CID,account="acct-b")],["Bob"])
        self.store.set_memory_account("acct-a")
        self.assertTrue(self.commit(snap,"Alice"))
        self.assertEqual(self.store.contact_memory("acct-a",OTHER)["summary"],"")

    def test_only_verified_legacy_native_history_is_adopted(self):
        self.store.set_memory_account(None)
        self.store.reset_memory(CID,[row(1,"核验过"),row(2,"来源未知")])
        self.store.set_memory_account("acct-a")
        self.assertFalse(self.store.timeline(CID,account="acct-a"))
        self.store.reset_memory(CID,[row(1,"核验过")])
        self.store.import_contact_history("acct-a",CID,[row(1,"核验过")])
        self.store.observe(CID,[row(3,"新消息")],None,0)
        self.assertEqual([r["content"] for r in self.store.timeline(CID,account="acct-a")], ["核验过","新消息"])
        self.assertEqual(self.store.ready_contacts(),{CID})

    def test_drafts_do_not_enter_scoped_history_and_old_decision_isolated(self):
        self.store.observe(CID,[row(1,"对方说话")],None,0)
        contact={"kind":"private","contact_id":CID,"display_name":"朋友"}
        job=self.store.batch(contact,0)
        self.assertEqual(job["memory_account"],"acct-a")
        self.store.install_plan(job,{"action":"reply","reason":"A的打算","next_state":"active",
                                     "initial_delay_sec":0,"recheck_after_sec":None,
                                     "bubbles":[{"text":"回复内容","gap_sec":0}]},True)
        self.assertEqual([r["content"] for r in self.store.timeline(CID,account="acct-a")],["对方说话"])
        self.assertEqual(self.store.last_decision(CID,account="acct-a")["reason"],"A的打算")
        self.store.approve(job["id"])
        bubble = self.store.claim(job["id"])
        receipt = row(2, "回复内容", own=True)
        self.store.settle(job, bubble, "sent_confirmed", confirmed=[receipt])
        self.store.observe(CID, [receipt], None, 0)
        self.assertEqual([r["content"] for r in self.store.timeline(CID,account="acct-a")],["对方说话","回复内容"])
        self.store.set_memory_account("acct-b")
        self.assertIsNone(self.store.last_decision(CID,account="acct-b"))
