"""Shared friend feed, per-conversation policy and scoped sends on a simulated QQ."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import ALICE, BOB, message
from config import ConfigStore
from engine import Engine
from storage import Store


class FriendClient:
    def __init__(self):
        self.contacts = {ALICE["contact_id"], BOB["contact_id"]}
        self.feed = []
        self.calls = []
        self.sent = []

    def add(self, contact, text, own=False, **fields):
        row = dict(message(str(len(self.feed) + 1), text, is_self=own, timestamp=200),
                   contact_id=contact["contact_id"], display_name=contact["display_name"],
                   kind=contact["kind"], is_friend=True)
        row.update(fields)
        self.feed.append(row)
        return row

    def call(self, name, args):
        self.calls.append((name, args.copy()))
        if name == "qq_status":
            return dict(database_ready=True, isolation_mode=True, isolated_logged_in=True)
        if name == "qq_wait_messages":
            assert args["scope"] == "friends" and "contact_id" not in args
            pos = int(args.get("cursor", len(self.feed)))
            end = min(len(self.feed), pos + 2)
            return dict(scope="friends", friend_count=len(self.contacts), cursor=str(end),
                        messages=self.feed[pos:end], has_more=end != len(self.feed))
        cid = args["contact_id"]
        assert args["scope"] == "friends"
        if name == "qq_history":
            return {"messages": [m for m in self.feed if m["contact_id"] == cid]}
        if name == "qq_send_text":
            if cid not in self.contacts:
                return {"status": "blocked_before_send", "issue": "friend_removed"}
            self.sent.append((cid, args["text"]))
            contact = {"contact_id": cid, "display_name": "发送回执", "kind": "private"}
            row = self.add(contact, args["text"], own=True)
            return {"status": "sent_confirmed", "confirmed_messages": [row]}
        raise AssertionError(name)


class FriendEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = ConfigStore(folder.name)
        self.config.save(dict(base_url="http://localhost:11434", qq_all_friends=True,
                              qq_private_persona="linmian", mode="auto"))
        self.store = Store(Path(folder.name) / "test.db")
        self.client = FriendClient()
        self.prompts = []

        def respond(cfg, key, history, incoming):
            self.prompts.append((cfg, history, incoming))
            return "收到"

        self.engine = Engine(self.config, self.store, self.client, respond)

    def start(self):
        with patch("engine.threading.Thread"):
            return self.engine.start()

    def poll(self):
        while self.engine._read_qq_feed():
            pass

    def reply(self, contact):
        c = self.engine._contact(contact["contact_id"])
        job = self.store.batch(c, 0)
        self.engine._reply(c, job)
        return self.store.job(job["id"])

    def test_one_baseline_and_one_history_per_active_peer(self):
        self.client.contacts.update(f"qq:private:{n}" for n in range(10000, 11000))
        self.client.add(ALICE, "同一秒旧消息")
        self.assertEqual(self.start()["ready_contacts"], 1002)
        self.assertEqual([n for n, args in self.client.calls], ["qq_status", "qq_wait_messages"])
        self.assertEqual(self.engine.state()["sessions"], [])
        self.client.add(ALICE, "刚出现的消息")
        self.client.add(BOB, "陌生人", is_friend=False)
        self.client.add(ALICE, "群聊", kind="group", contact_id="qq:group:1001")
        self.poll()
        self.assertEqual(self.store.ready_contacts(), {ALICE["contact_id"]})
        job = self.reply(ALICE)
        self.assertEqual(job["status"], "sent_confirmed")
        self.assertEqual(job["qq_friends_scope"], 1)
        self.assertEqual(self.client.sent, [(ALICE["contact_id"], "收到")])
        cfg, history, incoming = self.prompts[0]
        self.assertIn("同一秒旧消息", str(history))
        self.assertEqual(incoming, "刚出现的消息")
        self.assertEqual((cfg["platform"], cfg["kind"], cfg["qq_private_persona"]), ("qq", "private", "linmian"))
        self.assertIn("character_recall", cfg)
        self.poll()
        self.client.add(ALICE, "再次来信")
        self.poll()
        self.assertEqual(sum(n == "qq_history" for n, args in self.client.calls), 1)
        self.assertEqual(self.config.get()["contacts"], [])

    def test_removed_friend_and_manual_reply_prevent_sending(self):
        self.start()
        self.client.add(ALICE, "刚来信")
        self.poll()
        c = self.engine._contact(ALICE["contact_id"])
        job = self.store.batch(c, 0)
        self.client.add(ALICE, "我已回复", own=True)
        self.engine._reply(c, job)
        self.assertEqual(self.store.job(job["id"])["status"], "cancelled")
        self.client.add(BOB, "来信时仍是好友")
        self.poll()
        self.client.contacts.remove(BOB["contact_id"])
        blocked = self.reply(BOB)
        self.assertEqual(blocked["status"], "blocked_before_send")
        self.assertFalse(self.client.sent)
        self.assertEqual(self.engine.state()["qq_friend_scope"]["friend_count"], 1)
        self.engine.stop()
        self.client.contacts.add(BOB["contact_id"])
        self.client.add(BOB, "暂停期间的新话")
        self.engine.threads = []
        self.start()
        self.assertEqual(self.engine.retry_before_send(blocked["id"])["status"], "cancelled")
        self.assertFalse(self.client.sent)
        self.assertEqual(self.store.ready_contacts(), set())

    def test_dynamic_friend_policy_survives_restart_and_stays_outside_selected(self):
        self.config.add_contact(dict(ALICE, mode="paused"))
        self.client.contacts.clear()
        self.assertEqual(self.start()["ready_contacts"], 0)
        self.client.contacts.update({ALICE["contact_id"], BOB["contact_id"]})
        self.client.add(ALICE, "手选联系人已人工接管")
        self.client.add(BOB, "新好友")
        self.poll()
        self.assertEqual(self.store.ready_contacts(), {BOB["contact_id"]})
        self.engine.update_contact(BOB["contact_id"], {"mode": "paused"})
        self.assertFalse(self.store.ready_contacts())
        self.engine.stop()
        self.engine = Engine(self.config, self.store, self.client, lambda *_: "unused")
        self.start()
        self.client.add(BOB, "重启后依然人工接管")
        self.poll()
        self.assertFalse(self.store.ready_contacts())
        self.assertEqual({s["phase"] for s in self.engine.state()["sessions"]}, {"paused"})
        self.engine.stop()
        self.config.save({"qq_all_friends": False})
        self.assertEqual([s["contact_id"] for s in self.engine.state()["sessions"]], [ALICE["contact_id"]])

    def test_own_messages_only_and_valid_unsent_retry(self):
        self.start()
        self.client.add(ALICE, "本人先打招呼", own=True)
        self.client.add(BOB, "好友消息")
        self.poll()
        self.assertEqual(self.store.ready_contacts(), {BOB["contact_id"]})
        self.client.contacts.remove(BOB["contact_id"])
        job = self.reply(BOB)
        self.client.contacts.add(BOB["contact_id"])
        self.assertEqual(self.engine.retry_before_send(job["id"])["status"], "sent_confirmed")
        self.assertEqual(self.client.sent, [(BOB["contact_id"], "收到")])
