"""Exercise the complete private-message flow without a running QQ client."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import ConfigStore
from engine import Engine
from mcp_transport import QQError
import provider
from storage import QQ_SEND_BUSY, Store
from test_engine import ALICE, BOB
from test_friend_engine import FriendClient


TEMP = dict(contact_id="qq:private:u_temp-42", kind="private", display_name="临时会话")
GROUP = dict(contact_id="qq:group:12345", kind="group", display_name="群")
SELF = dict(contact_id="qq:private:myself", kind="private", display_name="我")


class PrivateClient(FriendClient):
    def __init__(self):
        super().__init__()
        self.interrupt_next_send = None
        self.images = {}

    def call(self, name, args):
        if name == "qq_read_message_image":
            self.calls.append((name, args.copy()))
            key = (args["contact_id"], args["message_id"], args["index"])
            return dict(args, **self.images.get(key, {"status": "unavailable", "reason": "image_not_cached"}))
        if args.get("scope") != "private":
            return super().call(name, args)
        self.calls.append((name, args.copy()))
        if name == "qq_wait_messages":
            assert "contact_id" not in args
            pos = int(args.get("cursor", len(self.feed)))
            end = min(pos + 2, len(self.feed))
            return dict(scope="private", cursor=str(end), has_more=end < len(self.feed),
                        messages=self.feed[pos:end])
        cid = args["contact_id"]
        rows = [m for m in self.feed if m["contact_id"] == cid]
        if name == "qq_history":
            return {"messages": rows}
        if name == "qq_send_text":
            anchor = args["reply_to_message_id"]
            assert anchor in {m["message_id"] for m in rows if not m["is_self"]}
            peer = {"contact_id": cid, "kind": "private", "display_name": rows[-1]["display_name"]}
            if self.interrupt_next_send:
                text, own = self.interrupt_next_send
                self.interrupt_next_send = None
                self.add(peer, text, own=own, is_friend=rows[-1]["is_friend"])
                return {"status": "blocked_before_send", "issue": "qq_private_reply_superseded"}
            self.sent.append((cid, args["text"]))
            receipt = self.add(peer, args["text"], own=True, is_friend=rows[-1]["is_friend"])
            return {"status": "sent_confirmed", "confirmed_messages": [receipt]}
        raise AssertionError(name)


class PrivateEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = ConfigStore(folder.name)
        self.config.save(dict(base_url="http://localhost:11434", qq_all_friends=True,
                              qq_all_private=True, qq_private_persona="linmian", mode="auto"))
        self.store = Store(Path(folder.name) / "test.db")
        self.client = PrivateClient()
        self.plans = []
        self.engine = Engine(self.config, self.store, self.client, self.model)

    def model(self, cfg, key, history, incoming):
        self.plans.append((cfg, history, incoming))
        return "好呀"

    def start(self):
        with patch("engine.threading.Thread"):
            return self.engine.start()

    def test_maintenance_restart_reads_downtime_message_and_deduplicates_overlap(self):
        account = "fixture-account"
        original_call = self.client.call

        def call(name, args):
            packet = original_call(name, args)
            if name in ("qq_status", "qq_history", "qq_wait_messages"):
                packet["memory_account"] = account
            return packet

        self.client.call = call
        self.start()
        old = self.client.add(TEMP, "维护前")
        self.drain()
        self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        self.drain()
        cursor = self.engine.feed_cursor
        self.engine.stop()
        self.client.feed.append(old.copy())
        new = self.client.add(TEMP, "维护期间")
        self.store = Store(self.store.path)
        self.engine = Engine(self.config, self.store, self.client, self.model)
        with patch("engine.threading.Thread"):
            result = self.engine.start(maintenance_cursor=cursor, maintenance_account=account)
        self.assertTrue(result["maintenance_resumed"])
        self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        jobs = self.store.jobs(contact_id=TEMP["contact_id"])
        self.assertEqual(len(jobs), 2)
        self.assertEqual([json.loads(j["message_ids"]) for j in jobs], [[new["message_id"]], [old["message_id"]]])
        self.assertEqual(len(self.client.sent), 2)

    def test_maintenance_requires_matching_logged_in_account_and_private_scope(self):
        with patch.object(self.client, "call", return_value={"database_ready": True, "isolation_mode": True,
                              "isolated_logged_in": True, "memory_account": "current-account"}):
            with self.assertRaisesRegex(ValueError, "账号与维护前不同"):
                self.engine.start(maintenance_cursor="opaque", maintenance_account="another-account")
        with patch.object(self.client, "call", return_value={"database_ready": True, "isolation_mode": True,
                              "isolated_logged_in": False, "memory_account": "current-account"}):
            with self.assertRaisesRegex(ValueError, "未就绪"):
                self.engine.start(maintenance_cursor="opaque", maintenance_account="current-account")
        self.assertFalse(any(name == "qq_wait_messages" for name, _ in self.client.calls))
        self.config.save({"qq_all_private": False, "qq_all_friends": True})
        with self.assertRaisesRegex(ValueError, "仅适用"):
            self.engine.start(maintenance_cursor="opaque", maintenance_account="another-account")
        self.config.save({"qq_all_private": True})
        self.start()
        with self.assertRaisesRegex(ValueError, "已经运行"):
            self.engine.start(maintenance_cursor="opaque", maintenance_account="another-account")

    def drain(self):
        while self.engine._read_qq_feed():
            pass

    def reply(self, contact):
        c = self.engine._contact(contact["contact_id"])
        job = self.store.batch(c, 0)
        self.engine._reply(c, job)
        return self.store.job(job["id"])

    def photo(self, text="", *, count=1, available=True, **fields):
        attachments = [dict(type="image", index=i) for i in range(count)]
        row = self.client.add(TEMP, text, text_parsed=bool(text), attachments=attachments, **fields)
        for i in range(count):
            if available:
                key = (TEMP["contact_id"], row["message_id"], i)
                self.client.images[key] = dict(status="available", mime_type="image/jpeg",
                                               data_base64=f"c3ludGhldGljVGVzdEltYWdlAAA{i}", source="original")
        return row

    def test_batched_images_and_captions_are_bound_to_each_incoming_message_only(self):
        old = self.photo("旧图")
        self.start()
        first = self.photo(count=1)
        second = self.photo("选哪张？", count=2)
        question = self.client.add(TEMP, "喜欢哪一种颜色？")
        self.drain()
        self.assertFalse([n for n, _ in self.client.calls if n == "qq_read_message_image"])
        job = self.reply(TEMP)
        self.assertEqual(job["status"], "sent_confirmed")
        cfg, history, incoming = self.plans[0]
        self.assertIn("旧图", history[0]["content"])
        self.assertEqual(history[0]["message_id"], old["message_id"])
        self.assertEqual([m["message_id"] for m in cfg["incoming_messages"]],
                         [first["message_id"], second["message_id"], question["message_id"]])
        self.assertEqual([len(m.get("images", [])) for m in cfg["incoming_messages"]], [1, 2, 0])
        self.assertIn("选哪张？", incoming)
        calls = [args for n, args in self.client.calls if n == "qq_read_message_image"]
        self.assertEqual([(c["message_id"], c["index"]) for c in calls],
                         [(first["message_id"], 0), (second["message_id"], 0), (second["message_id"], 1)])
        self.assertTrue(all(c["contact_id"] == TEMP["contact_id"] for c in calls))
        self.assertTrue(all("data_base64" not in line for line in history))
        with self.store.db() as db:
            contents = "\n".join(db.iterdump())
        self.assertNotIn("c3ludGhldGljVGVzdEltYWdl", contents)
        self.assertNotIn("data_base64", contents)

    def test_missing_image_only_expires_and_next_normal_message_replies(self):
        self.start()
        self.photo(available=False)
        self.drain()
        with patch("engine.IMAGE_CACHE_RETRY_SECONDS", (0, 0, 0)), \
                patch("engine.IMAGE_CACHE_TIMEOUT_SECONDS", 0):
            job = self.reply(TEMP)
        self.assertEqual(job["status"], "failed")
        self.assertIn("QQ 尚未缓存", job["error"])
        self.assertIn("QQ 尚未缓存", self.engine.state()["events"][0]["message"])
        self.assertFalse(self.client.sent)
        self.assertFalse(self.plans)
        self.assertFalse(self.store.ready_contacts())
        self.client.add(TEMP, "换个话题吧")
        self.drain()
        self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        self.assertEqual(self.plans[0][2], "换个话题吧")
        self.assertEqual(self.store.job(job["id"])["status"], "failed")
        self.assertEqual(sum(n == "qq_read_message_image" for n, _ in self.client.calls), 4)

    def test_missing_photo_and_separate_text_use_text_after_short_wait(self):
        self.start()
        self.photo(available=False, timestamp=1800000000)
        self.client.add(TEMP, "周末有空吗？", timestamp=1800000001)
        self.drain()
        with patch.object(self.engine.stop_event, "wait", return_value=False) as wait:
            job = self.reply(TEMP)
        self.assertEqual(wait.call_count, 14)
        self.assertEqual(job["status"], "sent_confirmed")
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(len(self.plans), 1)
        messages = provider._messages(*self.plans[0], 100)
        self.assertIn("不得猜测", messages[0]["content"])
        batch = json.loads(messages[-1]["content"])["本轮消息"]
        self.assertEqual(batch[0]["本条未读到的原图位置"], [1])
        self.assertEqual(batch[1]["text"], "周末有空吗？")
        self.assertFalse(self.store.ready_contacts())

    def test_caption_survives_unreadable_first_image_and_keeps_second(self):
        self.start()
        photo = self.photo("你今天有空吗？", count=2, timestamp=1800000000)
        self.client.images[TEMP["contact_id"], photo["message_id"], 0] = {
            "status": "unavailable", "reason": "image_unreadable"}
        self.drain()
        self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        messages = provider._messages(*self.plans[0], 100)
        parts = messages[-1]["content"]
        self.assertEqual(len(parts), 2)
        entry = json.loads(parts[0]["text"])["本轮消息"][0]
        self.assertIn("你今天有空吗？", entry["text"])
        self.assertEqual(entry["本条未读到的原图位置"], [1])
        self.assertEqual(entry["图片序号"], [1])
        self.assertTrue(parts[1]["image_url"]["url"].endswith("c3ludGhldGljVGVzdEltYWdlAAA1"))

    def test_photo_transport_timeout_keeps_caption_and_verifies_before_send(self):
        self.start()
        self.photo("今晚几点见？")
        self.drain()
        call = self.client.call
        def timeout(name, args):
            if name == "qq_read_message_image":
                raise QQError("读取超时", code="adapter_timeout")
            return call(name, args)
        with patch.object(self.client, "call", side_effect=timeout):
            self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(self.plans[0][0]["incoming_messages"][0]["missing_images"], [1])

    def test_mixed_turn_does_not_bypass_image_identity_error(self):
        self.start()
        self.photo("问题")
        self.drain()
        with patch.object(self.client, "call", side_effect=QQError("不匹配", code="invalid_image_result")):
            self.assertEqual(self.reply(TEMP)["status"], "failed")
        self.assertFalse(self.plans)
        self.assertFalse(self.client.sent)

    def test_manual_reply_during_short_image_wait_cancels_fallback(self):
        self.start()
        self.photo("这张图你看到了吗？", available=False)
        self.drain()
        def take_over(_):
            self.client.add(TEMP, "我来回复", own=True)
            self.drain()
            return False
        with patch.object(self.engine.stop_event, "wait", side_effect=take_over):
            self.assertEqual(self.reply(TEMP)["status"], "cancelled")
        self.assertFalse(self.plans)
        self.assertFalse(self.client.sent)

    def test_newly_cached_image_reaches_model_once_with_original_identity(self):
        self.start()
        photo = self.photo(available=False)
        self.drain()
        cid, mid = TEMP["contact_id"], photo["message_id"]
        def cache_image(_):
            self.client.images[cid, mid, 0] = dict(status="available", mime_type="image/jpeg",
                                                   data_base64="cGhvdG8=", source="thumbnail")
            return False
        with patch.object(self.engine.stop_event, "wait", side_effect=cache_image):
            self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        reads = [args for name, args in self.client.calls if name == "qq_read_message_image"]
        self.assertEqual(reads, [{"contact_id": cid, "message_id": mid, "index": 0}] * 2)
        self.assertEqual(len(self.plans), 1)
        image = self.plans[0][0]["incoming_messages"][0]["images"][0]
        self.assertEqual((image["source"], image["data_base64"]), ("thumbnail", "cGhvdG8="))

    def test_late_thumbnail_resumes_original_turn_and_only_then_reads_memory(self):
        original_call = self.client.call
        def with_account(name, args):
            result = original_call(name, args)
            if name in ("qq_status", "qq_history", "qq_wait_messages"):
                return dict(result, memory_account="account-A")
            return result
        self.client.call = with_account
        self.start()
        photo = self.photo(available=False)
        self.drain()
        cid, mid = TEMP["contact_id"], photo["message_id"]
        c = self.engine._contact(cid)
        with patch.object(self.engine, "refresh_contact_memory", wraps=self.engine.refresh_contact_memory) as memory:
            with patch("engine.IMAGE_CACHE_RETRY_SECONDS", ()):
                waiting = self.reply(TEMP)
            self.assertEqual(waiting["status"], "waiting_image")
            self.assertNotIn(cid, self.store.ready_contacts())
            with patch("engine.time.time", return_value=waiting["due_at"] + 1):
                first_recheck = self.engine._next_job(c)
                self.assertEqual(first_recheck["id"], waiting["id"])
                with patch.object(self.engine.stop_event, "wait") as wait:
                    self.engine._reply(c, first_recheck)
                wait.assert_not_called()
            memory.assert_not_called()
            self.assertFalse(self.plans)
            self.assertEqual(sum("正在等待 QQ 缓存图片" in e["message"] for e in self.store.events()), 1)
            self.client.images[cid, mid, 0] = dict(status="available", mime_type="image/jpeg",
                                                   data_base64="bGF0ZQ==", source="thumbnail")
            with patch("engine.time.time", return_value=waiting["created"] + 27 * 60):
                resumed = self.engine._next_job(c)
                self.assertEqual(resumed["id"], waiting["id"])
                self.engine._reply(c, resumed)
            memory.assert_called_once()
        self.assertEqual(self.store.job(waiting["id"])["status"], "sent_confirmed")
        self.assertEqual(len(self.plans), 1)
        self.assertEqual(self.plans[0][0]["incoming_messages"][0]["images"][0]["source"], "thumbnail")
        self.assertEqual(len(self.client.sent), 1)

    def test_incoming_message_cancels_image_wait_before_reopening_attachment(self):
        self.start()
        self.photo(available=False)
        self.drain()
        def interrupt(_):
            self.client.add(TEMP, "换个话题")
            self.drain()
            return False
        with patch.object(self.engine.stop_event, "wait", side_effect=interrupt):
            self.assertEqual(self.reply(TEMP)["status"], "cancelled")
        self.assertEqual(sum(n == "qq_read_message_image" for n, _ in self.client.calls), 1)
        self.assertFalse(self.plans)
        self.assertFalse(self.client.sent)

    def test_due_recheck_checks_live_feed_for_owner_reply_before_using_image(self):
        self.start()
        self.photo(available=False)
        self.drain()
        with patch("engine.IMAGE_CACHE_RETRY_SECONDS", ()):
            waiting = self.reply(TEMP)
        self.client.add(TEMP, "我已经看到了", own=True)
        with patch("engine.time.time", return_value=waiting["due_at"] + 1):
            self.assertIsNone(self.engine._next_job(self.engine._contact(TEMP["contact_id"])))
        self.assertEqual(self.store.job(waiting["id"])["status"], "cancelled")
        self.assertEqual(sum(n == "qq_read_message_image" for n, _ in self.client.calls), 1)
        self.assertFalse(self.plans)
        self.assertFalse(self.client.sent)

    def test_damaged_image_is_reported_without_cache_polling(self):
        self.start()
        row = self.photo(available=False)
        self.drain()
        self.client.images[TEMP["contact_id"], row["message_id"], 0] = {
            "status": "unavailable", "reason": "image_unreadable"}
        with patch.object(self.engine.stop_event, "wait") as wait:
            job = self.reply(TEMP)
        self.assertEqual(job["status"], "failed")
        self.assertIn("图片损坏", job["error"])
        wait.assert_not_called()
        self.assertFalse(self.plans)

    def test_photo_album_shares_one_retry_budget_across_all_images(self):
        self.start()
        photo = self.photo(count=2, available=False)
        self.drain()
        def cache_first(_):
            self.client.images[TEMP["contact_id"], photo["message_id"], 0] = dict(
                status="available", mime_type="image/jpeg", data_base64="b25l")
            return False
        with patch("engine.IMAGE_CACHE_RETRY_SECONDS", (1, 1)), \
                patch.object(self.engine.stop_event, "wait", side_effect=cache_first):
            self.assertEqual(self.reply(TEMP)["status"], "waiting_image")
        reads = [args["index"] for name, args in self.client.calls if name == "qq_read_message_image"]
        self.assertEqual(reads, [0, 0, 1, 1])
        self.assertFalse(self.plans)

    def test_new_question_while_image_plan_is_outstanding_reuses_only_unanswered_image(self):
        self.start()
        first = self.photo()
        self.drain()
        c = self.engine._contact(TEMP["contact_id"])
        original = self.store.batch(c, 0)
        def interrupt(*args):
            self.client.add(TEMP, "这是什么颜色？")
            self.drain()
            return "过期回答"
        self.engine.model = interrupt
        self.engine._reply(c, original)
        self.assertEqual(self.store.job(original["id"])["status"], "cancelled")
        self.assertFalse(self.client.sent)
        self.engine.model = self.model
        self.assertEqual(self.reply(TEMP)["status"], "sent_confirmed")
        entries = self.plans[0][0]["incoming_messages"]
        self.assertEqual(entries[0]["message_id"], first["message_id"])
        self.assertEqual(len(entries[0]["images"]), 1)
        self.assertEqual(entries[1]["text"], "这是什么颜色？")
        self.client.add(TEMP, "谢谢")
        self.drain()
        self.reply(TEMP)
        self.assertNotIn("images", self.plans[1][0]["incoming_messages"][0])

    def test_manually_answered_image_is_not_carried_to_later_followup(self):
        self.start()
        self.photo()
        self.drain()
        c = self.engine._contact(TEMP["contact_id"])
        original = self.store.batch(c, 0)
        self.client.add(TEMP, "我先回答了", own=True)
        self.client.add(TEMP, "下一题")
        self.drain()
        self.engine._reply(c, original)
        self.assertEqual(self.store.job(original["id"])["status"], "cancelled")
        self.reply(TEMP)
        self.assertFalse([n for n, _ in self.client.calls if n == "qq_read_message_image"])
        self.assertEqual(self.plans[0][2], "下一题")

    def test_first_private_messages_admit_strangers_and_new_friends_only_once(self):
        self.client.contacts.clear()
        self.client.add(TEMP, "之前的事", is_friend=None)
        self.assertIsNone(self.start()["ready_contacts"])
        self.assertEqual(len(self.client.calls), 2)
        self.assertFalse(self.store.ready_contacts())
        self.client.add(ALICE, "陌生人第一次来信", is_friend=False)
        self.client.contacts.add(BOB["contact_id"])
        self.client.add(BOB, "刚加为好友")
        latest = self.client.add(TEMP, "记得吗", is_friend=None)
        self.client.add(GROUP, "群消息")
        self.client.add(SELF, "自言自语", own=True, is_self_chat=True)
        self.drain()
        expected = {ALICE["contact_id"], BOB["contact_id"], TEMP["contact_id"]}
        self.assertEqual(self.store.ready_contacts(), expected)
        state = self.engine.state()
        self.assertEqual(state["qq_private_scope"], {"enabled": True, "active_sessions": 3})
        self.assertFalse(state["qq_friend_scope"]["enabled"])
        self.assertEqual({s["contact_id"] for s in state["sessions"]}, expected)
        job = self.reply(TEMP)
        self.assertEqual((job["status"], job["qq_private_scope"], job["qq_friends_scope"]),
                         ("sent_confirmed", 1, 0))
        cfg, history, incoming = self.plans[0]
        self.assertEqual((cfg["kind"], cfg["qq_private_persona"], incoming),
                         ("private", "linmian", "记得吗"))
        self.assertIn("character_recall", cfg)
        self.assertIn("之前的事", str(history))
        self.assertNotIn("陌生人第一次", str(history))
        self.assertEqual([a["reply_to_message_id"] for n, a in self.client.calls
                          if n == "qq_send_text"], [latest["message_id"]])
        self.client.feed.append(latest.copy())
        self.drain()
        self.assertEqual(self.store.ready_contacts(), expected - {TEMP["contact_id"]})

    def test_manual_message_cancels_only_the_same_peer_including_before_submit(self):
        self.start()
        self.client.add(ALICE, "要回复的吗", is_friend=False)
        self.client.add(TEMP, "还在吗", is_friend=None)
        self.drain()
        c = self.engine._contact(ALICE["contact_id"])
        job = self.store.batch(c, 0)
        self.client.add(ALICE, "我已接手", own=True, is_friend=False)
        self.engine._reply(c, job)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertEqual(self.store.ready_contacts(), {TEMP["contact_id"]})
        self.client.interrupt_next_send = ("刚才我自己回答了", True)
        cancelled = self.reply(TEMP)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["bubbles"][0]["status"], "cancelled")
        self.assertEqual(self.store.session(TEMP["contact_id"])["phase"], "idle")
        self.assertEqual(self.store.events()[0]["level"], "info")
        with self.assertRaisesRegex(ValueError, "明确未发"):
            self.engine.retry_before_send(cancelled["id"])
        self.drain()
        self.assertFalse(self.store.ready_contacts())
        self.assertFalse(self.client.sent)

    def test_peer_interrupt_during_second_bubble_keeps_receipt_and_queues_only_new_input(self):
        self.start()
        cid = TEMP["contact_id"]
        self.client.add(TEMP, "第一问")
        self.drain()
        self.engine.model = lambda *_: {
            "action": "reply", "reason": "", "initial_delay_sec": 0,
            "bubbles": [{"text": text, "gap_sec": 0} for text in ("一", "二", "三")],
            "next_state": "active", "recheck_after_sec": None,
        }
        job = self.reply(TEMP)
        self.client.interrupt_next_send = ("补充问题", False)
        self.engine._dispatch(self.engine._contact(cid), job["id"])
        result = self.store.job(job["id"])
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual([b["status"] for b in result["bubbles"]], ["sent_confirmed", "cancelled", "cancelled"])
        self.assertNotIn(cid, self.engine.blocked)
        self.drain()
        self.assertEqual(self.store.session(cid)["phase"], "buffering")
        self.engine.model = self.model
        self.assertEqual(self.reply(TEMP)["incoming"], "补充问题")
        self.assertEqual(self.client.sent, [(cid, "一"), (cid, "好呀")])
        self.drain()
        self.assertFalse(self.store.ready_contacts())

    def test_editor_block_reports_evidence_and_expires_on_next_message(self):
        self.start()
        cid = TEMP["contact_id"]
        old_call = self.client.call
        previous = None
        for phase, issue, matched in [
            ("draft_wait", "existing_user_draft_preserved", True),
            ("editor_unverified", "empty_editor_not_proven_existing_draft_preserved", False),
        ]:
            with self.subTest(phase=phase):
                self.client.add(TEMP, "来信")
                self.drain()
                if previous:
                    expired = self.store.job(previous)
                    self.assertEqual((expired["status"], expired["bubbles"][0]["status"]), ("cancelled", "cancelled"))
                result = {"status": "blocked_before_send", "issue": issue,
                          "matching_blocked_private_intent": {"matched": matched}}
                with patch.object(self.client, "call", side_effect=lambda name, args:
                                  result if name == "qq_send_text" else old_call(name, args)):
                    job = self.reply(TEMP)
                self.assertEqual((job["status"], job["blocked_phase"]), ("blocked_before_send", phase))
                self.assertEqual(self.store.session(cid)["phase"], phase)
                self.assertEqual(self.store.events()[0]["level"], "warning")
                if matched:
                    self.assertIn("之前未发送的回复相同", job["error"])
                self.assertNotIn(cid, self.engine.blocked)
                previous = job["id"]

    def test_explicit_draft_retry_preserves_unsubmitted_tail_and_original_ids(self):
        self.start()
        self.client.add(TEMP, "来信")
        self.drain()
        c = self.engine._contact(TEMP["contact_id"])
        job = self.store.batch(c, 0)
        jid = job["id"]
        self.store.install_plan(job, dict(action="reply", reason="", next_state="active",
            initial_delay_sec=0, bubbles=[dict(text=t, gap_sec=0) for t in ("甲", "乙", "丙")]), False)
        ids = [b["request_id"] for b in self.store.job(jid)["bubbles"]]
        self.store.settle(job, self.store.claim(jid), "blocked_before_send", "existing_user_draft_preserved")
        self.assertEqual(self.engine.retry_before_send(jid)["status"], "sent_confirmed")
        for _ in range(2):
            self.engine._dispatch(c, jid)
        self.assertEqual([a["request_id"] for n,a in self.client.calls if n == "qq_send_text"], ids)
        self.assertEqual(self.store.job(jid)["status"], "sent_confirmed")

    def test_missing_window_retries_same_request_but_never_retries_ambiguity(self):
        self.start()
        self.client.add(TEMP, "现在方便吗")
        self.drain()
        original_call = self.client.call
        sent_ids = []
        def blocked(name, args):
            if name != "qq_send_text":
                return original_call(name, args)
            sent_ids.append(args["request_id"])
            matches = 0 if len(sent_ids) == 1 else 2
            return {"status": "blocked_before_send", "send_invoked": False,
                    "issue": f"target_not_verified_unique_independent_chat_required:matches={matches}"}
        with patch.object(self.client, "call", side_effect=blocked), patch("storage.QQ_BUSY_RETRY_DELAYS", (0, 0)):
            job = self.reply(TEMP)
            self.assertEqual(job["status"], "scheduled")
            self.engine._dispatch(self.engine._contact(TEMP["contact_id"]), job["id"])
        self.assertEqual(sent_ids, [job["bubbles"][0]["request_id"]] * 2)
        self.assertEqual(self.store.job(job["id"])["status"], "blocked_before_send")

    def test_only_proven_notice_plans_retire_on_restart(self):
        from test_qq_unknown_recovery import AccountClient
        self.client = AccountClient()
        self.engine = Engine(self.config, self.store, self.client, self.model)
        self.start()
        row = self.client.add(TEMP, "")
        self.drain()
        job = self.store.batch(self.engine._contact(TEMP["contact_id"]), 0)
        self.store.install_plan(job, {"action": "reply", "reason": "", "next_state": "active",
            "initial_delay_sec": 0, "bubbles": [{"text": "旧草稿", "gap_sec": 0}]}, False)
        self.store.settle(job, self.store.claim(job["id"]), "blocked_before_send", "old")
        self.engine._retire_qq_notices()
        self.assertEqual(self.store.job(job["id"])["status"], "blocked_before_send")
        row["qq_event_kind"] = "empty_record"
        self.engine._retire_qq_notices()
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertFalse(self.client.sent)

    def test_two_bubbles_share_the_original_incoming_anchor(self):
        self.start()
        original = self.client.add(TEMP, "今天有空吗", is_friend=False)
        self.drain()
        self.engine.model = lambda *_: {
            "action": "reply", "reason": "", "initial_delay_sec": 0,
            "bubbles": [{"text": "有啊", "gap_sec": 0}, {"text": "怎么啦", "gap_sec": 0}],
            "next_state": "active", "recheck_after_sec": None,
        }
        job = self.reply(TEMP)
        self.assertEqual(job["status"], "scheduled")
        self.engine._dispatch(self.engine._contact(TEMP["contact_id"]), job["id"])
        self.assertEqual(self.store.job(job["id"])["status"], "sent_confirmed")
        self.assertEqual([a["reply_to_message_id"] for n, a in self.client.calls
                          if n == "qq_send_text"], [original["message_id"]] * 2)
        self.assertEqual(self.client.sent, [(TEMP["contact_id"], "有啊"), (TEMP["contact_id"], "怎么啦")])

    def test_reopening_migrates_old_superseded_block_without_requeueing_it(self):
        self.start()
        self.client.add(TEMP, "来信")
        self.drain()
        c = self.engine._contact(TEMP["contact_id"])
        job = self.store.batch(c, 0)
        self.store.install_plan(job, {"action": "reply", "reason": "", "next_state": "active",
            "initial_delay_sec": 0, "bubbles": [{"text": "旧答复", "gap_sec": 0}]}, False)
        self.store.settle(job, self.store.claim(job["id"]), "blocked_before_send", "qq_private_reply_superseded")
        restored = Store(self.store.path)
        legacy = restored.job(job["id"])
        self.assertEqual((legacy["status"], legacy["bubbles"][0]["status"]), ("cancelled", "cancelled"))
        self.assertIsNone(restored.latest_blocked_job(c["contact_id"]))
        self.assertFalse(restored.ready_contacts())

    def test_migrated_lock_refusal_backfills_verified_gap_and_only_replies_to_new_input(self):
        account = "test-account"
        original_call = self.client.call

        def call(name, args):
            packet = original_call(name, args)
            if name in ("qq_status", "qq_wait_messages", "qq_history"):
                packet["memory_account"] = account
            if name == "qq_history":
                packet.update(kind="private", scope=args["scope"], contact_id=args["contact_id"])
            return packet

        self.client.call = call
        self.start()
        anchor = self.client.add(TEMP, "原问题")
        self.client.add(ALICE, "另一条")
        self.drain()
        errors = ["传输中断，等待核对：" + QQ_SEND_BUSY, "传输中断，等待核对：request_timeout"]
        jobs = []
        for contact, error in zip((TEMP, ALICE), errors):
            c = self.engine._contact(contact["contact_id"])
            job = self.store.batch(c, 0)
            self.store.install_plan(job, {"action": "reply", "reason": "", "next_state": "active",
                "initial_delay_sec": 0, "bubbles": [{"text": "原草稿", "gap_sec": 0}]}, False)
            self.store.settle(job, self.store.claim(job["id"]), "unknown", error)
            jobs.append(job)
        self.engine.stop()
        missed = self.client.add(TEMP, "补充问题", source_order=9, source_table="c2c_msg_table")
        self.store = Store(self.store.path)
        self.engine = Engine(self.config, self.store, self.client, self.model)
        self.start()
        jid, cid = jobs[0]["id"], TEMP["contact_id"]
        self.assertEqual(self.store.job(jid)["status"], "blocked_before_send")
        self.assertEqual(self.store.job(jobs[1]["id"])["status"], "unknown")
        self.assertFalse(self.store.seen(cid, missed["message_id"]))
        for mismatch in ({"memory_account": "someone-else"}, {"contact_id": ALICE["contact_id"]},
                         {"messages": [missed]}):
            with self.subTest(mismatch=list(mismatch)):
                def wrong_packet(name, args):
                    return {**call(name, args), **mismatch}
                with patch.object(self.client, "call", side_effect=wrong_packet), self.assertRaises(ValueError):
                    self.engine.retry_before_send(jid)
                self.assertFalse(self.store.seen(cid, missed["message_id"]))
        self.assertEqual(self.engine.retry_before_send(jid)["status"], "cancelled")
        self.assertTrue(self.store.seen(cid, missed["message_id"]))
        self.assertFalse(self.client.sent)
        self.assertEqual(self.store.job(jid)["bubbles"][0]["request_id"], jobs[0]["request_id"])
        resumed = self.reply(TEMP)
        self.assertEqual(json.loads(resumed["message_ids"]), [missed["message_id"]])
        self.assertEqual(self.store.retry_anchor(resumed)["source_order"], 9)
        self.assertEqual(self.client.sent, [(cid, "好呀")])
        self.assertNotEqual(resumed["request_id"], jobs[0]["request_id"])
        self.assertNotEqual(missed["message_id"], anchor["message_id"])
        self.drain()
        self.assertNotIn(cid, self.store.ready_contacts())

    def test_pause_survives_restart_and_switching_back_to_friends(self):
        self.start()
        self.client.add(TEMP, "临时联系人", is_friend=None)
        self.client.add(ALICE, "好友")
        self.drain()
        self.engine.update_contact(TEMP["contact_id"], {"mode": "paused", "relationship": "同事"})
        self.engine.stop()
        self.store = Store(self.store.path)
        self.engine = Engine(self.config, self.store, self.client, self.model)
        self.start()
        self.client.add(TEMP, "人工接管中", is_friend=False)
        self.client.add(BOB, "刚加好友")
        self.drain()
        self.assertEqual(self.store.ready_contacts(), {BOB["contact_id"]})
        sess = next(s for s in self.engine.state()["sessions"] if s["contact_id"] == TEMP["contact_id"])
        self.assertEqual((sess["phase"], sess["relationship"]), ("paused", "同事"))
        self.engine.stop()
        self.config.save({"qq_all_private": False})
        self.assertEqual({s["contact_id"] for s in self.engine.state()["sessions"]},
                         {ALICE["contact_id"], BOB["contact_id"]})
        self.engine.threads = []
        self.start()
        self.client.add(TEMP, "陌生来信", is_friend=False)
        self.drain()
        self.assertFalse(self.store.ready_contacts())
        self.client.contacts.add(TEMP["contact_id"])
        self.client.add(TEMP, "现已加好友")
        self.drain()
        self.assertFalse(self.store.ready_contacts())
        self.assertEqual(self.engine._contact(TEMP["contact_id"])["mode"], "paused")


if __name__ == "__main__":
    unittest.main()
