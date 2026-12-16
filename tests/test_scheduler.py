"""End-to-end scheduler decisions with a synthetic duplex client and no desktop side effects."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import ALICE, BOB, FakeConfig, message

from engine import Engine
import provider
from storage import Store

WX = {
    "contact_id": "wechat:private:filehelper",
    "platform": "wechat",
    "kind": "private",
    "display_name": "文件助手",
}


def plan(*texts, action="reply", delay=0, gap=0):
    return {
        "action": action,
        "reason": "test decision",
        "next_state": "closed" if action == "ignore" else "active",
        "initial_delay_sec": delay,
        "bubbles": [
            {"text": s, "gap_sec": gap if i else 0} for i, s in enumerate(texts)
        ],
        "recheck_after_sec": 0.01 if action == "defer" else None,
    }


class Duplex:
    def __init__(self):
        self.rows = {}
        self.sends = []
        self.offline = set()
        self.wechat_ids = []

    def call(self, name, args):
        platform, operation = name.split("_", 1)
        cid = args.get("contact_id", "")
        if platform == "wechat" and cid:
            self.wechat_ids.append(cid)
        if operation == "status":
            return {
                "database_ready": platform not in self.offline,
                "isolated_logged_in": True,
                "isolation_mode": True,
            }
        rows = self.rows.setdefault(cid, [])
        if operation == "wait_messages":
            return {
                "messages": [r for r in rows if not r["is_self"]],
                "cursor": 3 if platform == "wechat" else "cursor",
            }
        if operation == "history":
            return {"messages": list(rows)}
        if operation == "send_text":
            self.sends.append((name, dict(args)))
            mid = "sent-" + str(len(self.sends))
            rows.append(message(mid, args["text"], is_self=True))
            return {
                "status": "sent_confirmed",
                "confirmed_messages": [{"message_id": mid}],
            }
        raise AssertionError(name)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "test.db")
        self.config = FakeConfig()
        self.client = Duplex()
        self.engine = Engine(
            self.config, self.store, self.client, lambda *_: plan("ok")
        )
        self.engine.running = True
        self.engine.active = self.config.get()
        self.engine.stop_event.clear()

    def inbound(self, text="original", contact=ALICE):
        native = (
            contact["contact_id"]
            if contact.get("platform") != "wechat"
            else contact["contact_id"].split(":", 2)[2]
        )
        rows = self.client.rows.setdefault(native, [])
        row = message("in-" + str(len(rows)), text)
        rows.append(row)
        self.engine._refresh(contact)
        return row

    def batch(self, contact=ALICE):
        job = self.store.batch(contact, 0)
        self.assertIsNotNone(job)
        return job

    def run_plan(self, p, contact=ALICE):
        self.engine.model = lambda *_: p
        job = self.batch(contact)
        self.engine._reply(contact, job)
        return job

    def start_wechat_plan(self):
        self.config.value["contacts"] = [WX]
        self.engine.active = self.config.get()
        self.engine.model = provider.generate_plan
        self.inbound(contact=WX)
        return self.batch(WX)

    def test_parked_photo_resumes_same_job_once_and_can_be_cancelled(self):
        self.assertFalse(self.store.has_inflight())
        self.inbound()
        self.assertTrue(self.store.has_inflight())
        job = self.batch()
        cid = ALICE["contact_id"]
        self.assertTrue(self.store.park_image(job, time.time() + 300, "等待缓存"))
        self.assertNotIn(cid, self.store.ready_contacts())
        self.assertIsNone(self.store.resume_image(cid))
        with self.store.db() as db:
            db.execute("UPDATE jobs SET due_at=0 WHERE id=?", (job["id"],))
            db.execute("UPDATE sessions SET due_at=0 WHERE contact_id=?", (cid,))
        self.assertIn(cid, self.store.ready_contacts())
        resumed = self.store.resume_image(cid)
        self.assertEqual((resumed["id"], resumed["created"]), (job["id"], job["created"]))
        self.assertTrue(resumed["image_retry"])
        self.assertIsNone(self.store.resume_image(cid))
        self.assertTrue(self.store.park_image(resumed, time.time() - 1, "等待缓存"))
        self.engine.stop()
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertIsNone(self.store.resume_image(cid))
        self.assertFalse(self.store.has_inflight())

    def test_timeout_retries_once_and_delivers_only_one_reply(self):
        self.inbound()
        with patch.object(self.engine, "model", side_effect=[
            provider.ModelTimeoutError("模型超时"), plan("面条可以呀")
        ]) as model:
            job = self.batch()
            self.engine._reply(ALICE, job)
        self.assertEqual(model.call_count, 2)
        self.assertNotIn("extended_timeout", model.call_args_list[0].args[0])
        self.assertTrue(model.call_args_list[1].args[0]["extended_timeout"])
        self.assertEqual(self.store.job(job["id"])["status"], "sent_confirmed")
        self.assertEqual([args["text"] for _, args in self.client.sends], ["面条可以呀"])

    def test_timeout_syncs_unobserved_interruption_before_retry(self):
        self.inbound()
        def timeout(*_):
            self.client.rows[ALICE["contact_id"]].append(message("new", "等下，刚说错了"))
            raise provider.ModelTimeoutError("模型超时")
        job = self.batch()
        with patch.object(self.engine, "model", side_effect=timeout) as model:
            self.engine._reply(ALICE, job)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertFalse(self.client.sends)

    def test_wechat_malformed_plan_gets_one_correction_and_one_send(self):
        job = self.start_wechat_plan()
        with patch.object(provider, "_complete_json", side_effect=["{", json.dumps(plan("八点见"))]) as model:
            self.engine._reply(WX, job)
        self.assertEqual(model.call_count, 2)
        feedback = model.call_args.args[2][-1]["content"]
        self.assertIn("有效的 JSON", feedback)
        self.assertEqual(self.store.job(job["id"])["status"], "sent_confirmed")
        self.engine._dispatch(WX, job["id"])
        self.assertEqual([args["text"] for _, args in self.client.sends], ["八点见"])

    def test_wechat_manual_reply_prevents_format_correction(self):
        job = self.start_wechat_plan()

        def invalid(*_):
            self.client.rows["filehelper"].append(message("own", "我自己回了", is_self=True))
            return "{"

        with patch.object(provider, "_complete_json", side_effect=invalid) as model:
            self.engine._reply(WX, job)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertFalse(self.client.sends)

    def test_wechat_new_inbound_during_correction_prevents_stale_send(self):
        job = self.start_wechat_plan()

        def complete(_cfg, _key, messages):
            if messages[-2]["role"] != "assistant":
                return "{"
            self.client.rows["filehelper"].append(message("later", "改九点"))
            return json.dumps(plan("八点见"))

        with patch.object(provider, "_complete_json", side_effect=complete) as model:
            self.engine._reply(WX, job)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertEqual(self.batch(WX)["incoming"], "改九点")
        self.assertFalse(self.client.sends)

    def test_wechat_failed_correction_and_service_errors_remain_visible(self):
        for responses, detail in [
            (["{", "{}"], "纠正一次后"),
            ([provider.ModelTimeoutError("模型超时")], "模型超时"),
            ([provider.ModelError("HTTP 401")], "HTTP 401"),
        ]:
            with self.subTest(detail=detail):
                job = self.start_wechat_plan()
                with patch.object(provider, "_complete_json", side_effect=responses) as model:
                    self.engine._reply(WX, job)
                self.assertEqual(model.call_count, len(responses))
                failed = self.store.job(job["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertIn(detail, failed["error"])
                self.assertFalse(self.client.sends)

    def test_format_and_timeout_share_one_extra_request_in_either_order(self):
        for contact, responses in [
            (ALICE, ["{}", provider.ModelTimeoutError("模型超时")]),
            (BOB, [provider.ModelTimeoutError("模型超时"), "{}"]),
        ]:
            with self.subTest(contact=contact["display_name"]):
                self.inbound(contact=contact)
                job = self.batch(contact)
                self.engine.model = provider.generate_plan
                with patch.object(provider, "_complete_json", side_effect=responses) as calls:
                    self.engine._reply(contact, job)
                self.assertEqual(calls.call_count, 2)
                failed = self.store.job(job["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertIn("已重试一次", failed["error"])
                self.assertFalse(self.client.sends)

    def test_stale_model_result_never_reaches_sender_and_revision_preserves_original_context(
        self,
    ):
        self.inbound("七点见")
        job = self.batch()

        def stale(*_):
            self.inbound("改八点")
            return plan("好，七点")

        self.engine.model = stale
        self.engine._reply(ALICE, job)
        self.assertEqual(self.client.sends, [])
        old = self.store.job(job["id"])
        self.assertEqual(old["bubbles"][0]["status"], "cancelled")
        next_job = self.batch()
        seen = []
        self.engine.model = lambda cfg, key, history, incoming: (
            seen.append((history, incoming)) or plan("好，八点")
        )
        self.engine._reply(ALICE, next_job)
        self.assertEqual([s[1]["text"] for s in self.client.sends], ["好，八点"])
        self.assertEqual([r["content"] for r in seen[0][0]], ["七点见"])
        self.assertEqual(seen[0][1], "改八点")

    def test_interrupt_while_remote_model_is_still_blocked_starts_new_plan(self):
        entered, release, sent = threading.Event(), threading.Event(), threading.Event()
        self.config.value["contacts"] = [ALICE]
        self.engine.active = self.config.get()
        self.inbound("original")

        def model(cfg, key, history, incoming):
            if incoming == "original":
                entered.set()
                release.wait(4)
                return plan("old")
            return plan("fresh")

        self.engine.model = model
        original = self.client.call

        def call(name, args):
            result = original(name, args)
            if name == "qq_send_text":
                sent.set()
            return result

        self.client.call = call
        loop = threading.Thread(target=self.engine._respond, args=(True,))
        loop.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.engine.lock:
                self.inbound("updated")
            self.assertTrue(sent.wait(2))
            self.assertEqual([s[1]["text"] for s in self.client.sends], ["fresh"])
        finally:
            release.set()
            self.engine.stop()
            loop.join(3)
            with self.engine.worker_lock:
                workers = [w for group in self.engine.workers.values() for w in group]
            for w in workers:
                w.join(3)

    def test_unobserved_interruption_seen_in_last_check_before_submit(self):
        self.inbound()
        job = self.batch()

        def model(*_):
            self.client.rows[ALICE["contact_id"]].append(
                message("late", "live correction")
            )
            return plan("stale")

        self.engine.model = model
        self.engine._reply(ALICE, job)
        self.assertEqual(self.client.sends, [])
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")

    def test_matching_self_echo_not_takeover_but_manual_message_with_same_text_is(self):
        self.inbound()
        job = self.run_plan(plan("第一条", "第二条", gap=10))
        self.engine._refresh(ALICE)
        self.assertEqual(self.store.job(job["id"])["status"], "scheduled")
        self.client.rows[ALICE["contact_id"]].append(
            message("human", "第一条", is_self=True)
        )
        self.engine._refresh(ALICE)
        self.assertEqual(
            [b["status"] for b in self.store.job(job["id"])["bubbles"]],
            ["sent_confirmed", "cancelled"],
        )
        self.assertIsNone(self.store.batch(ALICE, 0))
        self.assertEqual(
            [r["content"] for r in self.store.timeline(ALICE["contact_id"])],
            ["original", "第一条", "第一条"],
        )
        self.assertEqual(len(self.client.sends), 1)

    def test_review_approval_preserves_delay_and_new_messages_expire_draft(self):
        self.config.value["mode"] = "preview"
        self.engine.active = self.config.get()
        self.inbound()
        job = self.run_plan(plan("a", "b", delay=30))
        self.assertEqual(self.store.job(job["id"])["status"], "preview")
        before = time.time()
        self.engine.approve(job["id"])
        self.assertGreaterEqual(self.store.job(job["id"])["due_at"], before + 30)
        self.assertFalse(self.client.sends)
        self.inbound("new")
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        with self.assertRaises(ValueError):
            self.engine.approve(job["id"])

    def test_partial_plan_replan_uses_confirmed_bubble_only(self):
        self.inbound()
        job = self.run_plan(plan("已发", "草稿", gap=60))
        self.inbound("补一句")
        seen = []
        self.engine.model = lambda cfg, key, history, incoming: (
            seen.extend(history) or plan(action="ignore")
        )
        self.engine._reply(ALICE, self.batch())
        self.assertEqual([r["content"] for r in seen], ["original", "已发"])
        self.assertEqual(
            [r["status"] for r in self.store.job(job["id"])["bubbles"]],
            ["sent_confirmed", "cancelled"],
        )
        self.assertEqual(self.store.session(ALICE["contact_id"])["phase"], "concluded")
        self.assertEqual(len(self.client.sends), 1)

    def test_non_text_observation_interrupts_before_send(self):
        self.inbound()
        job = self.batch()

        def model(*_):
            self.client.rows[ALICE["contact_id"]].append(
                message("picture", "", text_parsed=False)
            )
            return plan("stale")

        self.engine.model = model
        self.engine._reply(ALICE, job)
        self.assertEqual(self.client.sends, [])
        self.assertIn("非文字消息", self.batch()["incoming"])

    def test_defer_rechecks_without_fake_inbound_then_ignore_sleeps(self):
        self.inbound()
        job = self.run_plan(plan(action="defer"))
        with patch("storage.time.time", return_value=time.time() + 1):
            retry = self.batch()
            self.assertEqual(self.store.job(job["id"])["status"], "rechecked")
            self.engine.model = lambda *_: plan(action="ignore")
            self.engine._reply(ALICE, retry)
            self.assertIsNone(self.store.batch(ALICE, 0))
        self.assertEqual(len(self.store.timeline(ALICE["contact_id"])), 1)
        self.assertFalse(self.client.sends)

    def test_crash_does_not_resume_future_bubbles(self):
        self.inbound()
        job = self.run_plan(plan("sent", "future", gap=600))
        restarted = Store(self.store.path)
        self.assertEqual(restarted.job(job["id"])["status"], "interrupted")
        self.assertEqual(
            [b["status"] for b in restarted.job(job["id"])["bubbles"]],
            ["sent_confirmed", "cancelled"],
        )
        self.assertIsNone(restarted.due_job(ALICE["contact_id"]))

    def test_per_bubble_gap_and_request_id(self):
        original = self.inbound()
        job = self.run_plan(plan("first", "second", gap=4))
        stored = self.store.job(job["id"])
        self.engine._dispatch(ALICE, job["id"])
        self.assertEqual(len(self.client.sends), 1)
        with patch("storage.time.time", return_value=stored["due_at"] + 1):
            self.engine._dispatch(ALICE, job["id"])
        self.assertEqual([s[1]["text"] for s in self.client.sends], ["first", "second"])
        self.assertEqual([(args["scope"], args["reply_to_message_id"]) for _, args in self.client.sends],
                         [("private", original["message_id"])] * 2)
        self.assertNotEqual(
            self.client.sends[0][1]["request_id"], self.client.sends[1][1]["request_id"]
        )

    def test_wechat_is_namespaced_but_native_calls_use_real_id(self):
        self.config.value["contacts"] = [WX]
        self.engine.active = self.config.get()
        self.inbound(contact=WX)
        self.run_plan(plan("微信已发"), WX)
        self.assertEqual({*self.client.wechat_ids}, {"filehelper"})
        self.assertEqual(self.client.sends[0][0], "wechat_send_text")
        self.assertEqual(len(self.store.timeline(WX["contact_id"])), 2)

    def test_platform_offline_local_error_does_not_prevent_other_starting(self):
        self.engine.running = False
        self.config.value["contacts"] = [ALICE, WX]
        self.client.offline.add("wechat")
        with patch("engine.threading.Thread"):
            result = self.engine.start()
        self.assertTrue(result["running"])
        self.assertEqual(result["ready_contacts"], 1)
        self.assertEqual(self.engine.blocked, {WX["contact_id"]})

    def test_unknown_result_blocks_only_its_contact_and_observation_needs_no_model_key(
        self,
    ):
        self.inbound()
        job = self.batch()
        self.store.update_job(job["id"], "unknown")
        self.engine.running = False
        self.config.value["contacts"] = [ALICE, dict(BOB, mode="paused")]

        def unexpected_key():
            raise AssertionError("观察不需要模型")

        self.config.key = unexpected_key
        with patch("engine.threading.Thread"):
            result = self.engine.start()
        self.assertEqual(result["ready_contacts"], 1)
        self.assertEqual(self.engine.blocked, {ALICE["contact_id"]})

    def test_cancel_old_job_does_not_cancel_current_plan(self):
        self.inbound()
        old = self.run_plan(plan("stale", delay=100))
        self.inbound("update")
        current = self.run_plan(plan("fresh", delay=100))
        with self.assertRaises(ValueError):
            self.engine.cancel(old["id"])
        self.assertEqual(self.store.job(current["id"])["status"], "scheduled")

    def test_arrival_between_initial_history_and_wait_cursor_is_not_swallowed(self):
        self.config.value["contacts"] = [ALICE]
        self.engine.running = False
        cid = ALICE["contact_id"]
        self.client.rows[cid] = [message("baseline", "older")]
        call = self.client.call

        def receives_during_wait(name, args):
            if name == "qq_wait_messages":
                self.client.rows[cid].append(message("after-baseline", "new"))
                return {"messages": [], "cursor": "advanced-past-new"}
            return call(name, args)

        self.client.call = receives_during_wait
        with patch("engine.threading.Thread"):
            self.engine.start()
        self.assertEqual(self.batch()["incoming"], "new")

    def test_old_self_message_same_text_in_same_second_cannot_clear_uncertain_send(
        self,
    ):
        cid = ALICE["contact_id"]
        own = message("old-own-id", "ok", is_self=True)
        self.client.rows[cid] = [own]
        self.store.reset_memory(cid, [own])
        self.inbound()
        call = self.client.call

        def disconnect_on_send(name, args):
            if name == "qq_send_text":
                raise TimeoutError()
            return call(name, args)

        self.client.call = disconnect_on_send
        job = self.run_plan(plan("ok"))
        with self.assertRaises(ValueError):
            self.engine.reconcile(job["id"])
        self.assertEqual(self.store.job(job["id"])["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
