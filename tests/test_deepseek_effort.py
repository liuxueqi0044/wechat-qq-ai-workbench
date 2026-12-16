import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import ConfigStore, QQ_GLM_BASE_URL, QQ_GLM_MODEL
from owner_chat import OwnerChat
from provider import generate_plan, summarize_contact
from storage import Store


class DeepSeekEffortTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.configs = ConfigStore(directory.name)
        self.chat = OwnerChat(Store(Path(directory.name) / "messages.sqlite3"))
        self.configs.save({"deepseek_chat_effort": "max"})
        self.config = ConfigStore(directory.name).get()
        self.plan = {"action": "ignore", "reason": "对话结束", "initial_delay_sec": 0,
                     "bubbles": [], "next_state": "closed", "recheck_after_sec": None}
        patcher = patch("provider.urllib.request.build_opener")
        self.open = patcher.start().return_value.open
        self.addCleanup(patcher.stop)

    def response(self, result):
        message = {"reasoning_content": "internal fixture", "content": json.dumps(result)}
        self.open.return_value = io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    def request(self):
        return json.loads(self.open.call_args.args[0].data)

    def test_owner_and_qq_private_request_highest_effort(self):
        self.response({"reply": "最高", "changes": []})
        turn = self.chat.ask("现在是多少？", "owner-effort", self.config, "fixture")
        self.assertEqual(turn["messages"][-1]["text"], "最高")
        self.assertEqual(self.request()["thinking"], {"type": "enabled"})
        self.assertEqual(self.request()["reasoning_effort"], "max")

        qq_private = dict(self.config, platform="qq", kind="private")
        self.response(self.plan)
        self.assertEqual(generate_plan(qq_private, "fixture", [], "好的"), self.plan)
        self.assertEqual(self.request()["thinking"], {"type": "enabled"})
        self.assertEqual(self.request()["reasoning_effort"], "max")
        self.response({"summary": "喜欢散步"})
        summarize_contact(qq_private, "fixture", "", [{"role": "user", "content": "喜欢散步"}])
        self.assertEqual(self.request()["reasoning_effort"], "max")

    def test_other_channels_and_providers_keep_their_request_format(self):
        for platform, kind in (("wechat", "private"), ("qq", "group")):
            with self.subTest(platform=platform, kind=kind):
                self.response(self.plan)
                generate_plan(dict(self.config, platform=platform, kind=kind), "fixture", [], "好的")
                self.assertEqual(self.request()["thinking"], {"type": "disabled"})
                self.assertNotIn("reasoning_effort", self.request())
        self.response(self.plan)
        generate_plan(dict(self.config, base_url=QQ_GLM_BASE_URL, model=QQ_GLM_MODEL,
                           platform="qq", kind="private"), "fixture", [], "好的")
        self.assertNotIn("thinking", self.request())
        self.assertNotIn("reasoning_effort", self.request())

    def test_invalid_effort_leaves_saved_value_intact(self):
        with self.assertRaisesRegex(ValueError, "思考强度"):
            self.configs.save({"deepseek_chat_effort": "unexpected"})
        self.assertEqual(self.configs.get()["deepseek_chat_effort"], "max")
