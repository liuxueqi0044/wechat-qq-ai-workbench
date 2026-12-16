"""Verify owner settings at the private reply boundary, using synthetic messages and no network."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import ALICE, FakeConfig, message
from test_private_engine import GROUP
from test_scheduler import Duplex, WX, plan

from config import QQ_GLM_MODEL
from engine import Engine
import provider
from storage import Store


class OwnerPromptTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = FakeConfig(mode="review")
        self.config.value["contacts"] = [ALICE, WX, GROUP]
        self.store = Store(Path(folder.name) / "workbench.db")
        self.transport = Duplex()
        self.engine = Engine(self.config, self.store, self.transport)
        self.engine.stop_event.clear()
        self.engine.active = self.config.get()

    def reply(self, contact):
        cid = contact["contact_id"]
        native = cid.split(":", 2)[2] if contact == WX else cid
        rows = self.transport.rows.setdefault(native, [])
        rows.append(message(f"m{len(rows)}", "你好"))
        self.engine._refresh(contact)
        job = self.store.batch(contact, 0)
        self.engine._reply(contact, job)
        self.assertEqual(self.store.job(job["id"])["status"], "ignored")

    def test_live_rules_use_operator_context_and_update_without_restarting(self):
        current = {"qq": ["这几位新联系人可能来自贴吧"], "wechat": ["被问到时介绍周末安排"]}
        changes = [dict(op="add", scope=scope, text=rules[0], expires_at=None)
                   for scope, rules in current.items()]
        with patch("owner_chat._complete_json", return_value=json.dumps({"reply": "已记下", "changes": changes})):
            state = self.engine.owner_chat.ask("一条适用于 QQ，一条适用于微信", "setting-1", {}, "fixture")
        qq_rule = next(rule for rule in state["rules"] if rule["scope"] == "qq")
        self.engine.active.update(qq_private_provider=QQ_GLM_MODEL, model="default-fixture")
        result = json.dumps(plan(action="ignore"))
        with patch.object(self.config, "qq_private_key", return_value="fixture", create=True), \
             patch.object(provider, "_complete_json", return_value=result) as complete:
            for contact, expected in ((ALICE, current["qq"]), (WX, current["wechat"]), (GROUP, [])):
                self.reply(contact)
                cfg, _, messages = complete.call_args.args
                self.assertEqual(cfg["model"], QQ_GLM_MODEL if contact == ALICE else "default-fixture")
                settings = json.loads(messages[0]["content"].split("\n", 1)[1])
                self.assertEqual(settings.get("账号本人当前设定", []), expected)
                self.assertFalse(any(text in messages[1]["content"] for text in current["qq"] + current["wechat"]))
            self.engine.owner_chat.remove(qq_rule["id"])
            self.reply(ALICE)
            self.assertNotIn("账号本人当前设定", complete.call_args.args[2][0]["content"])
        self.assertEqual(self.transport.sends, [])

    def test_same_turn_keeps_scoped_instructions_for_timeout_and_format_repair(self):
        cases = [(ALICE, provider.ModelTimeoutError("模拟超时")), (WX, "模拟格式错误")]
        for contact, first_response in cases:
            with self.subTest(contact=contact["display_name"]), \
                 patch.object(self.engine.owner_chat, "active_rules", return_value=["简短些"]) as read, \
                 patch.object(provider, "_complete_json", side_effect=[first_response, json.dumps(plan(action="ignore"))]) as complete:
                self.reply(contact)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(complete.call_count, 2)
                for call in complete.call_args_list:
                    self.assertIn("简短些", call.args[2][0]["content"])
        self.assertEqual(self.transport.sends, [])
