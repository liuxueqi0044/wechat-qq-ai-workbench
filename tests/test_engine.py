"""Durable reply-flow tests using fake QQ/model boundaries only."""

from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import Engine
from mcp_transport import QQError
from provider import ModelError
from storage import QQ_SEND_BUSY, Store


ALICE = {"contact_id": "qq:private:1001", "kind": "private", "display_name": "Alice"}
BOB = {"contact_id": "qq:private:1002", "kind": "private", "display_name": "Bob"}


def message(identifier, text="你好", **changes):
    return {"message_id": identifier, "text": text, "text_parsed": True,
            "timestamp": time.time(), "is_self": False, "sender_id": "sender", **changes}


class FakeConfig:
    def __init__(self, mode="auto"):
        self.value = {"contacts": [ALICE, BOB], "mode": mode, "debounce_seconds": 0,
                      "persona": "测试人设", "reply_rules": "简短", "max_reply_chars": 100}

    def get(self):
        return dict(self.value)

    def public(self):
        return self.get()

    def key(self):
        return "not-a-real-key"


class FakeQQ:
    def __init__(self, send_result=None, send_error=None):
        self.calls = []
        self.send_result = send_result or {"status": "sent_confirmed"}
        self.send_error = send_error
        self.messages = []

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        if name == "qq_send_text":
            if self.send_error:
                raise self.send_error
            return dict(self.send_result)
        if name == "qq_history":
            return {"messages": list(self.messages)}
        if name == "qq_status":
            return {"database_ready": True, "isolation_mode": True, "isolated_logged_in": True}
        if name == "qq_wait_messages":
            return {"messages": list(self.messages), "cursor": "opaque-baseline"}
        if name == "qq_bind_target":
            return {"bound": True, "messages_sent": 0,
                    "contact": {"kind": "private", "contact_id": args["contact_id"]}}
        raise AssertionError("unexpected tool: " + name)

    def close(self):
        pass

    def sends(self):
        return [args for name, args in self.calls if name == "qq_send_text"]


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "messages.sqlite3")

    def engine(self, mode="auto", client=None, model=None):
        config = FakeConfig(mode)
        instance = Engine(config, self.store, client=client or FakeQQ(),
                          model=model or (lambda *_: "回复"))
        instance.active = config.get()
        instance.stop_event.clear()
        instance.running = True
        return instance

    def job(self, contact=ALICE, identifier="m1", text="你好"):
        self.assertEqual(self.store.receive(contact["contact_id"], [message(identifier, text)],
                                            "opaque-" + identifier, since=0), 1)
        result = self.store.batch(contact, 0)
        self.assertIsNotNone(result)
        return result

    def test_context_and_confirmed_reply_are_isolated_per_contact(self):
        self.store.reset_memory(ALICE["contact_id"], [message("a-old", "Alice的旧话")])
        self.store.reset_memory(BOB["contact_id"], [message("b-old", "Bob的旧话")])
        seen = []

        def model(config, key, history, incoming):
            seen.append((history, incoming))
            return "回答：" + incoming

        engine = self.engine(model=model)
        engine._reply(ALICE, self.job(ALICE, "a1", "Alice的新话"))
        engine._reply(BOB, self.job(BOB, "b1", "Bob的新话"))
        self.assertIn("Alice的旧话", str(seen[0]))
        self.assertNotIn("Bob", str(seen[0]))
        self.assertIn("Bob的旧话", str(seen[1]))
        self.assertNotIn("Alice", str(seen[1]))
        self.assertNotIn("Bob", str(self.store.history(ALICE["contact_id"])))
        self.assertEqual([s["contact_id"] for s in engine.client.sends()],
                         [ALICE["contact_id"], BOB["contact_id"]])
        self.assertEqual([(s["scope"], s["reply_to_message_id"]) for s in engine.client.sends()],
                         [("private", "a1"), ("private", "b1")])

    def test_duplicate_incoming_never_forms_second_reply(self):
        engine = self.engine()
        job = self.job()
        engine._reply(ALICE, job)
        accepted = self.store.receive(ALICE["contact_id"], [message("m1")], "cursor-next", 0)
        self.assertEqual(accepted, 0)
        self.assertIsNone(self.store.batch(ALICE, 0))
        self.assertEqual(len(engine.client.sends()), 1)
        self.assertEqual(engine.client.sends()[0]["request_id"], job["request_id"])
        self.assertEqual(self.store.cursor(ALICE["contact_id"]), "cursor-next")

    def test_self_old_unparsed_and_missing_identity_are_not_queued(self):
        now = time.time()
        rows = [message("self", is_self=True), message("old", timestamp=now - 10),
                message("media", text_parsed=False), message("", text="无ID"),
                message("blank", text=" "), message("new", timestamp=now)]
        self.assertEqual(self.store.receive(ALICE["contact_id"], rows, "cursor", now), 1)
        job = self.store.batch(ALICE, 0)
        self.assertEqual(job["incoming"], "你好")
        self.assertEqual(job["message_ids"], '["new"]')

    def test_baseline_ids_do_not_hide_new_messages_from_same_second(self):
        now = int(time.time())
        old = message("baseline-id", "基线已见消息", timestamp=now)
        self.store.reset_memory(ALICE["contact_id"], [old])
        new = message("new-id", "同秒新消息", timestamp=now)
        self.assertEqual(self.store.receive(ALICE["contact_id"], [old, new], "next", now), 1)
        self.assertEqual(self.store.batch(ALICE, 0)["incoming"], "同秒新消息")

    def test_preview_records_only_incoming_memory_without_sending(self):
        engine = self.engine(mode="preview")
        job = self.job()
        engine._reply(ALICE, job)
        self.assertEqual(engine.client.sends(), [])
        self.assertEqual(self.store.job(job["id"])["status"], "preview")
        self.assertEqual(self.store.history(ALICE["contact_id"]), [{"role": "user", "content": "你好"}])

    def test_stop_while_model_is_running_prevents_send(self):
        entered, release = threading.Event(), threading.Event()

        def model(*_):
            entered.set()
            if not release.wait(3):
                raise AssertionError("test did not release model")
            return "延迟生成的回复"

        engine = self.engine(model=model)
        job = self.job()
        worker = threading.Thread(target=engine._reply, args=(ALICE, job))
        worker.start()
        self.assertTrue(entered.wait(2))
        engine.stop()
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(engine.client.sends(), [])
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")

    def test_unknown_is_paused_and_explicit_reconcile_keeps_id_and_text(self):
        client = FakeQQ({"status": "unknown"})
        engine = self.engine(client=client)
        job = self.job()
        engine._reply(ALICE, job)
        self.assertIn(ALICE["contact_id"], engine.blocked)
        self.assertEqual(self.store.job(job["id"])["status"], "unknown")
        self.assertEqual(len(client.sends()), 1)
        self.assertIn(ALICE["contact_id"], self.store.uncertain_contacts())
        client.send_result = {"status": "sent_confirmed"}
        self.assertEqual(engine.reconcile(job["id"]), {"status": "sent_confirmed"})
        self.assertEqual(client.sends()[0], client.sends()[1])
        self.assertEqual(client.sends()[1]["request_id"], job["request_id"])
        self.assertNotIn(ALICE["contact_id"], engine.blocked)

    def test_transport_loss_reconcile_reads_history_and_never_resends(self):
        client = FakeQQ(send_error=TimeoutError("transport loss"))
        engine = self.engine(client=client)
        job = self.job()
        engine._reply(ALICE, job)
        self.assertEqual(self.store.job(job["id"])["status"], "unknown")
        with self.assertRaises(ValueError):
            engine.reconcile(job["id"])
        self.assertEqual(len(client.sends()), 1)
        sent_at = self.store.job(job["id"])["bubbles"][0]["sent_at"]
        client.messages = [message("sent", "回复", is_self=True, timestamp=sent_at)]
        self.assertEqual(engine.reconcile(job["id"]), {"status": "observed"})
        self.assertEqual(len(client.sends()), 1)

    def test_qq_busy_retries_same_request_without_pausing_contact(self):
        busy = QQError(QQ_SEND_BUSY, code=QQ_SEND_BUSY, tool="qq_send_text", uncertain=True)
        client = FakeQQ(send_error=busy)
        engine = self.engine(client=client)
        job = self.job()
        engine._reply(ALICE, job)
        for expected in ("scheduled", "blocked_before_send"):
            retry = self.store.job(job["id"])
            self.assertEqual(retry["status"], "scheduled")
            self.assertGreater(retry["due_at"], time.time())
            with patch("storage.time.time", return_value=retry["due_at"] + 1):
                engine._dispatch(ALICE, job["id"])
            self.assertEqual(self.store.job(job["id"])["status"], expected)
        self.assertEqual(client.sends(), [client.sends()[0]] * 3)
        self.assertFalse(engine.blocked)
        client.send_error = None
        client.messages = [message("m1")]
        self.assertEqual(engine.retry_before_send(job["id"])["status"], "sent_confirmed")
        self.assertEqual(client.sends(), [client.sends()[0]] * 4)

    def test_new_input_interrupts_a_qq_busy_retry(self):
        error = QQError(QQ_SEND_BUSY, code=QQ_SEND_BUSY, tool="qq_send_text")
        client = FakeQQ(send_error=error)
        engine = self.engine(client=client)
        job = self.job()
        engine._reply(ALICE, job)
        due = self.store.job(job["id"])["due_at"]
        client.messages = [message("m2", "补充")]
        with patch("storage.time.time", return_value=due + 1):
            engine._dispatch(ALICE, job["id"])
            self.assertEqual(self.store.batch(ALICE, 0)["incoming"], "补充")
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.assertEqual(len(client.sends()), 1)

    def blocked_attempt(self, *, legacy=False):
        client = FakeQQ({"status": "blocked_before_send", "issue": "editor busy"})
        engine = self.engine(client=client)
        job = self.job()
        if legacy:
            with self.store.db() as db:
                db.execute("UPDATE jobs SET qq_private_scope=0 WHERE id=?", (job["id"],))
        client.messages = [message("m1")]
        engine._reply(ALICE, job)
        self.assertEqual(self.store.job(job["id"])["status"], "blocked_before_send")
        return engine, client, job

    def test_retry_legacy_blocked_bubble_after_restart_uses_identical_send(self):
        engine, client, job = self.blocked_attempt()
        with self.store.db() as db:
            db.execute("UPDATE jobs SET inbox_watermark=NULL WHERE id=?", (job["id"],))
        engine.stop()
        reopened = Store(self.store.path)
        engine = Engine(FakeConfig(), reopened, client, model=lambda *_: "unused")
        with patch("engine.threading.Thread"):
            engine.start()
        client.send_result = {"status": "sent_confirmed", "confirmed_messages": [{"message_id": "sent"}]}
        result = engine.retry_before_send(job["id"])
        self.assertEqual(result["status"], "sent_confirmed")
        self.assertEqual(client.sends(), [client.sends()[0]] * 2)
        self.assertEqual(client.sends()[0]["request_id"], job["request_id"])
        with self.assertRaisesRegex(ValueError, "明确未发"):
            engine.retry_before_send(job["id"])
        self.assertEqual(len(client.sends()), 2)

    def test_new_inbound_during_downtime_supersedes_unsent_draft_and_queues_new_input(self):
        engine, client, job = self.blocked_attempt()
        engine.stop()
        client.messages.append(message("m2", "新问题"))
        reopened = Store(self.store.path)
        config = FakeConfig()
        config.value["contacts"] = [ALICE]
        engine = Engine(config, reopened, client, model=lambda *_: "unused")
        with patch("engine.threading.Thread"):
            engine.start()
        old = reopened.job(job["id"])
        self.assertEqual((old["status"], old["bubbles"][0]["text"]), ("cancelled", "回复"))
        self.assertEqual(reopened.batch(ALICE, 0)["incoming"], "新问题")
        self.assertEqual(len(client.sends()), 1)

    def test_selected_blocked_draft_recovers_after_switch_to_private_feed_without_a_new_event(self):
        engine, client, job = self.blocked_attempt(legacy=True)
        engine.stop()
        client.send_result = {"status": "sent_confirmed"}
        selected_call = client.call

        def call(name, args):
            if name == "qq_wait_messages" and args.get("scope") == "private":
                return {"cursor": "feed-baseline", "scope": "private", "has_more": False, "messages": []}
            return selected_call(name, args)

        client.call = call
        engine.config.value["qq_all_private"] = True
        with patch("engine.threading.Thread"):
            engine.start()
        self.assertFalse(engine.qq_peers)
        self.assertEqual(engine.retry_before_send(job["id"])["status"], "sent_confirmed")
        self.assertEqual(client.sends(), [client.sends()[0]] * 2)
        self.assertNotIn("scope", client.sends()[1])
        self.assertNotIn("reply_to_message_id", client.sends()[1])
        self.assertEqual([a for n, a in client.calls if n == "qq_bind_target"],
                         [{"scope": "private", "contact_id": ALICE["contact_id"], "reply_to_message_id": "m1"}])
        self.assertTrue(any(n == "qq_history" and a.get("scope") == "private" and a["contact_id"] == ALICE["contact_id"]
                            for n, a in client.calls))

    def test_selected_retry_needs_the_inbound_anchor_in_native_private_history(self):
        engine, client, job = self.blocked_attempt()
        selected_call = client.call
        for transcript in ([], [message("m1", is_self=True)]):
            with self.subTest(transcript=transcript):
                def call(name, args):
                    if name == "qq_history" and args.get("scope") == "private":
                        return {"messages": transcript}
                    return selected_call(name, args)

                client.call = call
                with self.assertRaisesRegex(ValueError, "原会话的位置"):
                    engine.retry_before_send(job["id"])
                self.assertEqual(self.store.job(job["id"])["status"], "blocked_before_send")
                self.assertEqual(len(client.sends()), 1)

    def test_legacy_retry_requires_successful_binding_to_original_private_recipient(self):
        engine, client, job = self.blocked_attempt(legacy=True)
        selected_call = client.call
        original = dict(kind="private", contact_id=ALICE["contact_id"])
        valid = dict(bound=True, messages_sent=0, contact=original)
        for result in (dict(valid, bound=False), dict(valid, contact=dict(original, kind="group")),
                       dict(valid, contact=dict(original, contact_id=BOB["contact_id"])),
                       dict(valid, messages_sent=1)):
            with self.subTest(result=result):
                client.call = lambda name, args: result if name == "qq_bind_target" else selected_call(name, args)
                with self.assertRaisesRegex(ValueError, "原私聊"):
                    engine.retry_before_send(job["id"])
                self.assertEqual(len(client.sends()), 1)
                self.assertEqual(self.store.job(job["id"])["bubbles"][0]["status"], "blocked_before_send")

    def test_retry_checks_manual_takeover_and_unknown_before_send(self):
        engine, client, job = self.blocked_attempt()
        client.messages.append(message("owner", "我已经回了", is_self=True))
        self.assertEqual(engine.retry_before_send(job["id"])["status"], "cancelled")
        self.assertIsNone(self.store.batch(ALICE, 0))
        self.store.update_job(job["id"], "unknown")
        with self.assertRaisesRegex(ValueError, "明确未发"):
            engine.retry_before_send(job["id"])
        self.assertEqual(len(client.sends()), 1)

    def test_blocked_contact_keeps_listening_without_replaying_old_plan(self):
        engine, client, job = self.blocked_attempt()
        self.assertNotIn(ALICE["contact_id"], engine.blocked)
        client.messages.append(message("m2", "刚才说错了"))
        engine._refresh(ALICE)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        next_job = self.store.batch(ALICE, 0)
        self.assertEqual(next_job["incoming"], "刚才说错了")
        self.assertNotEqual(job["request_id"], next_job["request_id"])
        self.assertEqual(len(client.sends()), 1)

    def test_failed_generation_keeps_listening_to_the_same_and_other_contacts(self):
        calls = []

        def model(config, key, history, incoming):
            calls.append(incoming)
            if incoming == "失败":
                raise ModelError("模型暂时不可用")
            engine.stop_event.wait = lambda *_: engine.stop_event.set()
            return "答：" + incoming

        engine = self.engine(model=model)
        failed_job = self.job(ALICE, "a1", "失败")
        engine._reply(ALICE, failed_job)
        self.assertEqual(self.store.job(failed_job["id"])["status"], "failed")
        self.assertNotIn(ALICE["contact_id"], engine.blocked)
        self.store.receive(ALICE["contact_id"], [message("a2", "再来一条")], "a2", 0)
        self.store.receive(BOB["contact_id"], [message("b1", "继续")], "b1", 0)
        engine._respond()
        self.assertEqual(calls, ["失败", "再来一条", "继续"])
        self.assertEqual([s["contact_id"] for s in engine.client.sends()], [ALICE["contact_id"], BOB["contact_id"]])
        self.assertEqual(self.store.job(failed_job["id"])["status"], "failed")

    def test_restart_preserves_uncertain_send_and_stable_request_id(self):
        job = self.job()
        self.store.update_job(job["id"], "sending", reply="可能已发")
        reopened = Store(self.store.path)
        recovered = reopened.job(job["id"])
        self.assertEqual(recovered["status"], "unknown")
        self.assertEqual(recovered["request_id"], job["request_id"])
        config = FakeConfig()
        config.value["contacts"] = [ALICE]
        engine = Engine(config, reopened, client=FakeQQ(), model=lambda *_: "unused")
        with self.assertRaisesRegex(ValueError, "不确定"):
            engine.start()
        self.assertEqual(engine.client.calls, [])

    def test_start_drains_backlog_without_queuing_automatic_replies(self):
        client = FakeQQ()
        client.messages = [message("backlog", "旧消息")]
        engine = Engine(FakeConfig(), self.store, client=client, model=lambda *_: "unused")
        with patch("engine.threading.Thread"):
            engine.start()
        self.assertEqual(self.store.jobs(), [])
        self.assertEqual(self.store.cursor(ALICE["contact_id"]), "opaque-baseline")
        self.assertEqual(client.sends(), [])
        engine.stop()

    def test_stop_during_startup_does_not_get_overridden_by_start(self):
        baseline_entered, release_baseline = threading.Event(), threading.Event()
        stop_entered = threading.Event()
        real_thread = threading.Thread
        errors = []

        class PausingQQ(FakeQQ):
            paused = False

            def call(self, name, args):
                if name == "qq_wait_messages" and not self.paused:
                    self.paused = True
                    baseline_entered.set()
                    if not release_baseline.wait(3):
                        raise AssertionError("test did not release baseline")
                return super().call(name, args)

        client = PausingQQ()
        engine = Engine(FakeConfig(), self.store, client=client, model=lambda *_: "unused")

        def start():
            try:
                engine.start()
            except ValueError:
                pass  # A clear cancelled-start error is also acceptable.
            except Exception as error:
                errors.append(error)

        def stop():
            stop_entered.set()
            engine.stop()

        starter, stopper = real_thread(target=start), real_thread(target=stop)
        with patch("engine.threading.Thread"):
            try:
                starter.start()
                self.assertTrue(baseline_entered.wait(2))
                stopper.start()
                self.assertTrue(stop_entered.wait(2))
                # Before the lifecycle lock fix, stop completed here and start
                # later replaced its event. With the lock, stop waits for start.
                stopper.join(0.05)
            finally:
                release_baseline.set()
                starter.join(3)
                stopper.join(3)
        self.assertFalse(starter.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(engine.running)
        self.assertTrue(engine.stop_event.is_set())
        self.assertEqual(client.sends(), [])


if __name__ == "__main__":
    unittest.main()
