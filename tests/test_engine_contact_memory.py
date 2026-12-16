"""A real planner turn uses only confirmed dialogue from its QQ account and peer."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from provider import ModelError
from storage import Store
from test_engine import ALICE, BOB, FakeConfig, FakeQQ, message
from test_private_engine import PrivateClient


class ContactMemoryFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "memory.sqlite3"
        self.summaries = []
        self.plans = []
        self.launch("account-A")

    def launch(self, account):
        self.store = Store(self.path)
        self.config = FakeConfig("review")
        self.client = FakeQQ()
        self.client_status = self.client.call
        def call(name, args):
            result = self.client_status(name, args)
            return dict(result, memory_account=account) if name in ("qq_status", "qq_history", "qq_wait_messages") else result
        self.client.call = call
        self.engine = Engine(self.config, self.store, client=self.client, model=self.plan, summarizer=self.summarize)
        self.engine.active = self.config.get()
        self.engine.status_platform("qq")
        self.engine.running = True
        self.engine.stop_event.clear()

    def summarize(self, cfg, key, previous, rows):
        self.summaries.append((previous, [dict(r) for r in rows]))
        return previous + "／" + rows[-1]["content"]

    def plan(self, cfg, key, rows, incoming):
        self.plans.append((cfg.get("contact_memory"), rows, incoming))
        return "草稿"

    def new_job(self, text, mid, peer=ALICE):
        self.store.observe(peer["contact_id"], [message(mid, text)], None, 0)
        job = self.store.batch(peer, 0)
        self.assertIsNotNone(job)
        return job

    def test_initial_plan_condenses_only_last_twenty_prior_rows_and_includes_both_sides(self):
        cid = ALICE["contact_id"]
        past = [message(str(n), f"只有甲{n}", timestamp=100 + n, is_self=bool(n % 2)) for n in range(25)]
        self.store.reset_memory(cid, past)
        self.store.reset_memory(BOB["contact_id"], [message("unrelated", "乙的秘密")])
        self.engine._reply(ALICE, self.new_job("我今天再问一次", "new"))
        previous, rows = self.summaries[0]
        self.assertFalse(previous)
        self.assertEqual([r["message_id"] for r in rows], [str(n) for n in range(5, 25)])
        self.assertEqual({r["role"] for r in rows}, {"assistant", "user"})
        summary, recent, current = self.plans[0]
        self.assertIn("只有甲24", summary)
        self.assertEqual([r["message_id"] for r in recent], [str(n) for n in range(5, 25)])
        self.assertEqual(current, "我今天再问一次")
        self.assertNotIn("乙的秘密", str(self.plans))
        self.assertFalse(self.client.sends())

    def test_first_message_can_be_answered_then_its_facts_survive_restart_and_account_switch(self):
        self.engine._reply(ALICE, self.new_job("咖啡不放糖", "one"))
        self.assertEqual(self.summaries, [])
        self.engine._reply(ALICE, self.new_job("上次提过", "two"))
        self.assertIn("咖啡不放糖", self.plans[-1][0])
        self.launch("account-A")
        self.engine._reply(ALICE, self.new_job("重启之后", "three"))
        self.assertEqual(len(self.summaries), 1)
        self.assertIn("咖啡不放糖", self.plans[-1][0])
        self.launch("account-B")
        self.engine._reply(ALICE, self.new_job("另一个 QQ 号", "different"))
        self.assertEqual(self.plans[-1][1], [])
        self.assertFalse(self.plans[-1][0])

    def test_private_feed_seeds_at_most_twenty_prior_messages_only_on_new_activity(self):
        feed = PrivateClient()
        self.engine.client = feed
        original_call = feed.call
        def call(name, args):
            result = original_call(name, args)
            return dict(result, memory_account="account-A") if name == "qq_history" else result
        feed.call = call
        self.engine.active.update(qq_all_private=True, mode="review")
        for n in range(23):
            feed.add(ALICE, f"甲的原文{n}", own=bool(n % 2))
        feed.add(BOB, "乙的旧记录")
        self.engine._read_qq_feed()
        self.assertFalse(self.summaries)
        feed.add(ALICE, "轮到我追问")
        self.engine._read_qq_feed()
        job = self.store.batch(ALICE, 0)
        self.engine._reply(ALICE, job)
        self.assertEqual(len(self.summaries[0][1]), 20)
        self.assertIn("甲的原文3", self.summaries[0][1][0]["content"])
        self.assertFalse(any("乙" in r["content"] for r in self.summaries[0][1]))
        self.assertEqual([args["count"] for name, args in feed.calls if name == "qq_history"], [21])
        self.assertFalse(feed.sent)

    def test_summary_failure_is_visible_and_recent_dialogue_still_reaches_actual_planner(self):
        self.store.reset_memory(ALICE["contact_id"], [message("old", "见面在八点")])
        def unavailable(*_):
            raise ModelError("记忆模型请求失败")
        self.engine.summarizer = unavailable
        job = self.new_job("几点呢", "new")
        self.engine._reply(ALICE, job)
        self.assertIn("见面在八点", str(self.plans[-1][1]))
        self.assertEqual(self.store.job(job["id"])["status"], "preview")
        self.assertIn("记忆暂未更新", str(self.store.events()))

    def test_selected_private_chat_does_not_import_history_from_a_switched_account(self):
        original_call = self.client.call
        def switch(name, args):
            reply = original_call(name, args)
            return dict(reply, memory_account="account-B") if name == "qq_history" else reply
        self.client.call = switch
        self.client.messages = [message("other-account", "其他账号私聊")]
        with self.assertRaisesRegex(ValueError, "账号与当前记忆账号不匹配"):
            self.engine._refresh(ALICE)
        self.assertFalse(self.engine.running)
        self.assertEqual(self.store.timeline(ALICE["contact_id"], account="account-A"), [])

    def test_new_message_interrupts_old_planner_without_summarizing_same_rows_twice(self):
        self.store.reset_memory(ALICE["contact_id"], [message("old", "五月见")])
        entered, finish = threading.Event(), threading.Event()
        def slow(*args):
            entered.set()
            if not finish.wait(5):
                raise RuntimeError("test timeout")
            return self.summarize(*args)
        self.engine.summarizer = slow
        old = self.new_job("你好", "first")
        first = threading.Thread(target=self.engine._reply, args=(ALICE, old))
        first.start()
        try:
            self.assertTrue(entered.wait(3))
            fresh = self.new_job("我再补一句", "second")
            second = threading.Thread(target=self.engine._reply, args=(ALICE, fresh))
            second.start()
        finally:
            finish.set()
            first.join(5)
        second.join(5)
        self.assertEqual(len(self.summaries), 1)
        self.assertEqual(len(self.plans), 1)
        self.assertIn("我再补一句", self.plans[0][2])
        self.assertEqual(self.store.job(old["id"])["status"], "cancelled")
        self.assertEqual(self.store.job(fresh["id"])["status"], "preview")
