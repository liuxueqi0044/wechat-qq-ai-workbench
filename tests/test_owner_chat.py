import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from owner_chat import OwnerChat
from provider import ModelError
from storage import Store


def addition(text, scope="all", expires_at=None):
    return dict(op="add", text=text, scope=scope, expires_at=expires_at)


def answer(*changes, reply="已收到。"):
    return json.dumps(dict(reply=reply, changes=changes), ensure_ascii=False)


class OwnerChatTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "messages.sqlite3")
        self.chat = OwnerChat(self.store)
        self.cfg = {"model": "provider-test", "persona": "清爽", "reply_rules": "自然",
                    "qq_private_persona": "linmian", "contacts": [{"name": "不应传输的联系人"}]}

    def ask(self, response, question="说明情况", request="req1", scope="all"):
        with patch("owner_chat._complete_json", return_value=response):
            return self.chat.ask(question, request, self.cfg, "test-secret", scope)

    def test_live_scope_persistence_and_exact_expiry(self):
        now = datetime(2026, 12, 5, 22, 0, tzinfo=timezone(timedelta(hours=8)))
        end = now.replace(hour=23)
        with patch("owner_chat.time.time", return_value=now.timestamp()):
            snapshot = self.ask(answer(addition("询问时说明", "qq", end.isoformat()),
                                       addition("语气轻松"), addition("微信用短句", "wechat")))
            self.assertEqual(len(snapshot["rules"]), 3)
            reopened = OwnerChat(self.store)
            self.assertCountEqual(reopened.active_rules("qq"), ["询问时说明", "语气轻松"])
            self.assertCountEqual(reopened.active_rules("wechat"), ["微信用短句", "语气轻松"])
        self.assertEqual(reopened.active_rules("qq", now=end.timestamp()), ["语气轻松"])
        with patch("owner_chat.time.time", return_value=end.timestamp()):
            self.assertEqual(len(reopened.state()["rules"]), 2)
            self.assertEqual(len(reopened.state()["messages"]), 2)

    def test_followup_without_mutation_and_settings_only(self):
        self.ask(answer(addition("来自贴吧的人提起时再提", "qq")))
        with patch("owner_chat._complete_json", return_value=answer(reply="那次是贴吧。")) as model:
            result = self.chat.ask("刚才说的是什么平台", "req2", self.cfg, "test-secret", "qq")
        payload = json.loads(model.call_args.args[2][-1]["content"])
        self.assertEqual(payload["有效设定"][0]["scope"], "qq")
        self.assertEqual(payload["基础设定"]["qq_private_persona"], "linmian")
        self.assertEqual(payload["最近沟通"][0]["text"], "说明情况")
        self.assertNotIn("不应传输的联系人", str(payload))
        self.assertNotIn("test-secret", str(payload))
        self.assertEqual(result["messages"][-1]["changes"], [])
        self.assertEqual(len(result["rules"]), 1)

    def test_update_and_direct_remove_record_their_inverse(self):
        before = self.ask(answer(addition("句子简短")))["rules"][0]
        original_id = before["id"]
        state = self.ask(answer(dict(op="update", id=original_id, scope="qq", text="每句再短点", expires_at=None)),
                         "只改QQ", "req2")
        self.assertEqual(state["rules"][0]["id"], original_id)
        self.assertEqual(state["messages"][-1]["changes"][0]["before"], before)
        self.assertEqual(self.chat.active_rules("wechat"), [])
        state = self.chat.remove(original_id)
        self.assertEqual(state["rules"], [])
        self.assertIsNone(state["messages"][-1]["changes"][0]["after"])
        self.assertEqual(self.chat.remove(original_id), state)
        self.assertIsNone(state["messages"][-1]["request_id"])
        with patch("owner_chat._complete_json", return_value=answer(addition("每句再短点", "qq"))) as model:
            result = self.chat.ask("撤销刚才的移除", "req3", self.cfg, "test-secret")
        data = json.loads(model.call_args.args[2][-1]["content"])
        self.assertEqual(data["最近一次变更"][0]["before"]["id"], original_id)
        self.assertEqual([r["text"] for r in result["rules"]], ["每句再短点"])

    def test_invalid_plan_or_unknown_target_writes_nothing(self):
        for response in ("not JSON", '{"reply":"重复","changes":[],"changes":[]}',
                         answer(addition("有效"), addition("错误", "group")),
                         answer(addition("临时", "qq", "2027-12-10T18:00:00")),
                         answer(addition("临时", "qq", "2000-01-01T18:00:00+08:00")),
                         answer(addition("有效"), {"op": "remove", "id": "unknown"}),
                         answer({"op": "send_text", "text": "不要发送"})):
            with self.subTest(response=response), self.assertRaises(ModelError):
                self.ask(response)
            self.assertEqual(self.chat.state(), dict(revision=0, messages=[], rules=[]))

    def test_idempotency_after_reopening_and_conflicting_id(self):
        once = self.ask(answer(addition("简洁")))
        reopened = OwnerChat(self.store)
        with patch("owner_chat._complete_json") as model:
            self.assertEqual(once, reopened.ask("说明情况", "req1", self.cfg, "different-key"))
            with self.assertRaises(ValueError):
                reopened.ask("替换", "req1", self.cfg, "different-key")
            model.assert_not_called()

    def test_read_only_and_remove_while_model_running(self):
        previous = self.ask(answer(addition("原规则")))["rules"][0]
        entered, release = threading.Event(), threading.Event()

        def delayed(*_, owner_chat):
            self.assertTrue(owner_chat)
            entered.set()
            if not release.wait(3):
                raise AssertionError("数据库被模型等待占用")
            return answer(addition("过时变更"))

        with patch("owner_chat._complete_json", side_effect=delayed), ThreadPoolExecutor() as threads:
            call = threads.submit(self.chat.ask, "调整", "req2", self.cfg, "test-secret")
            self.assertTrue(entered.wait(2))
            try:
                self.assertEqual(self.chat.active_rules("qq"), ["原规则"])
                self.chat.remove(previous["id"])
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "已更新"):
                call.result(timeout=3)
        self.assertEqual(self.chat.active_rules("qq"), [])


if __name__ == "__main__":
    unittest.main()
