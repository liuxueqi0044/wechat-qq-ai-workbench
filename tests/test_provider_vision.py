import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from provider import ModelError, generate_plan


PNG = {
    "mime_type": "image/png",
    "data_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR90AAAAASUVORK5CYII=",
}
GIF = {"mime_type": "image/gif", "data_base64": "R0lGODlhAQABAIAAAP///wAAACwAAAAAAQABAAACAkQBADs="}
CONFIG = {"base_url": "https://api.deepseek.com", "model": "deepseek-flash",
          "platform": "qq", "kind": "private", "qq_private_persona": "linmian"}
PLAN = {"action": "reply", "reason": "回应对方的图", "initial_delay_sec": 0,
        "next_state": "active", "bubbles": [{"text": "看到了", "gap_sec": 0}], "recheck_after_sec": None}


def model_response():
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(PLAN)}}]}).encode())


class ProviderVisionTests(unittest.TestCase):
    @patch("provider.urllib.request.build_opener")
    def test_orders_images_and_associates_them_with_each_sender(self, build):
        build.return_value.open.return_value = model_response()
        messages = [
            {"content": "这两张", "sender": "甲",
             "images": [PNG, dict(GIF, source="thumbnail", first_frame_only=True)], "timestamp": 1800000101},
            {"content": "还是这张", "sender": "乙", "images": [PNG], "timestamp": 1800000103},
            {"content": "哪个好？", "sender": "乙", "timestamp": 1800000105},
        ]
        history = [{"role": "assistant", "content": "上次见过", "timestamp": 1800000100}]
        result = generate_plan(dict(CONFIG, incoming_messages=messages), "fixture", history, "哪个好？")
        request = build.return_value.open.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(result, PLAN)
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn("南京师范大学", body["messages"][0]["content"])
        parts = body["messages"][-1]["content"]
        turn = json.loads(parts[0]["text"])
        self.assertEqual([(row["说话方"], row["text"]) for row in turn["最近对话"]], [("我方", "上次见过")])
        batch = turn["本轮消息"]
        self.assertEqual([(row["sender"], row.get("图片序号")) for row in batch],
                         [("甲", [1, 2]), ("乙", [3]), ("乙", None)])
        self.assertEqual(batch[0]["图片说明"], {"2": "QQ 缩略图，仅有首帧"})
        self.assertNotIn("图片说明", batch[1])
        self.assertEqual(batch[-1]["seconds_from_previous"], 2)
        self.assertEqual([part["image_url"]["url"] for part in parts[1:]],
                         ["data:" + i["mime_type"] + ";base64," + i["data_base64"] for i in (PNG, GIF, PNG)])
        self.assertNotIn("base64", parts[0]["text"])

    @patch("provider.urllib.request.build_opener")
    def test_image_only_turn_does_not_need_a_dummy_incoming_string(self, build):
        build.return_value.open.return_value = model_response()
        cfg = dict(CONFIG, incoming_messages=[{"images": [PNG]}])
        self.assertEqual(generate_plan(cfg, "fixture", [], ""), PLAN)
        with self.assertRaises(ModelError):
            generate_plan(CONFIG, "fixture", [], "")
        self.assertEqual(build.return_value.open.call_count, 1)

    @patch("provider.urllib.request.build_opener")
    def test_bad_image_fails_before_request(self, build):
        for images in ([dict(PNG, data_base64="*")], [dict(PNG, mime_type="text/html")], [None]):
            with self.subTest(images=images), self.assertRaises(ModelError):
                generate_plan(dict(CONFIG, incoming_messages=[{"images": images}]), "fixture", [], "图片")
        build.assert_not_called()

    @patch("provider.urllib.request.build_opener")
    def test_rejected_vision_request_is_never_retried_without_images(self, build):
        cfg = dict(CONFIG, incoming_messages=[{"images": [PNG]}])
        build.return_value.open.side_effect = urllib.error.HTTPError("example", 400, "", {}, io.BytesIO())
        with self.assertRaisesRegex(ModelError, "图文.*HTTP 400"):
            generate_plan(cfg, "fixture", [], "看得到吗")
        self.assertEqual(build.return_value.open.call_count, 1)

    @patch("provider._MAX_DEEPSEEK_BODY", 100)
    @patch("provider.urllib.request.build_opener")
    def test_rejects_oversized_serialized_request(self, build):
        with self.assertRaisesRegex(ModelError, "48 MiB"):
            generate_plan(dict(CONFIG, incoming_messages=[{"images": [PNG]}]), "fixture", [], "图")
        build.assert_not_called()
