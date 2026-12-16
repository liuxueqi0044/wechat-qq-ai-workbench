"""Exercise the actual HTTP planner against a loopback fixture with no credentials."""

import io
import json
import sys
import threading
import unittest
import urllib.error
from unittest.mock import Mock, patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import QQ_GLM_BASE_URL, QQ_GLM_MODEL
from provider import ModelError, ModelTimeoutError, generate_plan, parse_plan


def reply_plan():
    return {
        "action": "reply",
        "reason": "对方改了约定时间",
        "initial_delay_sec": 0.5,
        "bubbles": [{"text": "八点见", "gap_sec": 0}, {"text": "我来订位", "gap_sec": 1.2}],
        "recheck_after_sec": None,
        "next_state": "active",
    }


class HandoffContractTests(unittest.TestCase):
    def test_due_handoff_generates_a_reply_and_credits_the_elapsed_delay(self):
        ignored = dict(reply_plan(), action="ignore", initial_delay_sec=0, bubbles=[], next_state="closed")
        with patch("provider._complete_json", side_effect=[json.dumps(ignored), json.dumps(reply_plan())]) as model:
            result = generate_plan({"platform": "qq", "manual_handoff_due": True}, "", [], "晚上几点？")
        self.assertEqual(model.call_count, 2)
        self.assertEqual(result["initial_delay_sec"], 0)
        self.assertEqual(result["bubbles"], reply_plan()["bubbles"])
        with patch("provider._complete_json", return_value=json.dumps(ignored)) as model:
            self.assertEqual(generate_plan({"platform": "qq"}, "", [], "晚安")["action"], "ignore")
            self.assertEqual(model.call_count, 1)


class PlannerContractTests(unittest.TestCase):
    def test_recovers_qq_private_schema_and_timing_once(self):
        cfg = {"platform": "qq", "kind": "private"}
        wrong_keys = {"text": "历史回复", "sender": "我方", "time": None}
        wrong_gap = dict(reply_plan(), bubbles=[{"text": "八点见", "gap_sec": 2}])
        for invalid, expected_error in ((wrong_keys, "缺少 action"), (wrong_gap, "gap_sec 应为 0")):
            with self.subTest(invalid=invalid), patch("provider._complete_json",
                    side_effect=[json.dumps(invalid), json.dumps(reply_plan())]) as complete:
                guard = Mock()
                plan = generate_plan(cfg, "", [], "改八点", before_correction=guard)
                self.assertEqual(plan, reply_plan())
                self.assertEqual(complete.call_count, 2)
                self.assertEqual(guard.call_count, 1)
                self.assertIn(expected_error, guard.call_args.args[0])
                correction = complete.call_args.args[2]
                self.assertEqual(json.loads(correction[-2]["content"]), invalid)
                self.assertIn(expected_error, correction[-1]["content"])

    def test_rejects_second_malformed_plan_and_can_cancel_before_correction(self):
        cfg = {"platform": "qq", "kind": "private"}
        with patch("provider._complete_json", return_value="{}") as complete:
            with self.assertRaisesRegex(ModelError, "纠正一次后"):
                generate_plan(cfg, "", [], "改八点")
            self.assertEqual(complete.call_count, 2)
        with patch("provider._complete_json", return_value="{}") as complete:
            with self.assertRaisesRegex(ModelError, "来信已更新"):
                generate_plan(cfg, "", [], "改八点", before_correction=Mock(side_effect=ModelError("来信已更新")))
            self.assertEqual(complete.call_count, 1)

    def test_timeout_is_typed_and_provider_does_not_retry_network(self):
        cfg = {"platform": "qq", "kind": "private", "base_url": "http://localhost", "model": "fixture"}
        for err in (TimeoutError(), urllib.error.URLError(TimeoutError()),
                    urllib.error.HTTPError("test", 408, "", {}, None),
                    urllib.error.HTTPError("test", 504, "", {}, None),
                    urllib.error.HTTPError("test", 401, "", {}, None)):
            with self.subTest(err=err), patch("provider.urllib.request.build_opener") as build:
                build.return_value.open.side_effect = err
                with self.assertRaises(ModelError) as outcome:
                    generate_plan(cfg, "", [], "改八点")
                self.assertEqual(isinstance(outcome.exception, ModelTimeoutError), getattr(err, "code", None) != 401)
                self.assertEqual(build.return_value.open.call_count, 1)

    def test_only_qq_private_explicit_timeout_retry_gets_120_seconds(self):
        base = {"platform": "qq", "kind": "private", "base_url": "http://localhost", "model": "fixture"}
        for options, seconds in (({}, 60), ({"extended_timeout": True}, 120), ({"extended_timeout": 1}, 60),
                                 ({"extended_timeout": True, "platform": "wechat"}, 60),
                                 ({"extended_timeout": True, "kind": "group"}, 60)):
            with self.subTest(options=options), patch("provider.urllib.request.build_opener") as build:
                build.return_value.open.side_effect = TimeoutError()
                with self.assertRaisesRegex(ModelTimeoutError, f"超过 {seconds} 秒"):
                    generate_plan(base | options, "", [], "改八点")
                self.assertEqual(build.return_value.open.call_args.kwargs["timeout"], seconds)

    def test_glm_stream_success_preserves_only_final_content(self):
        raw = json.dumps(reply_plan(), ensure_ascii=False)
        chunks = [{"choices":[{"delta":{"reasoning_content":"隐藏内容"}}]},
                  {"choices":[{"delta":{"content":raw[:13]}}]},
                  {"choices":[{"delta":{"content":raw[13:]}, "finish_reason":"stop"}]},
                  {"choices":[], "usage":{"total_tokens":44}}]
        wire = b": heartbeat\r\n\r\n" + b"".join(b"data: " + json.dumps(frame).encode() + b"\r\n\r\n"
                                                   for frame in chunks) + b"data: [DONE]\r\n\r\n"
        cfg = dict(base_url=QQ_GLM_BASE_URL, model=QQ_GLM_MODEL, platform="qq", kind="private", extended_timeout=True)
        with patch("provider.urllib.request.build_opener") as build:
            open_http = build.return_value.open
            open_http.return_value = io.BytesIO(wire)
            self.assertEqual(generate_plan(cfg, "fixture", [], "改八点"), reply_plan())
            request = open_http.call_args.args[0]
            self.assertTrue(json.loads(request.data)["stream"])
            self.assertEqual(request.get_header("Accept"), "text/event-stream")
            self.assertEqual(open_http.call_count, 1)
            for override in ({"extended_timeout":False}, {"model":"other"}, {"base_url":"https://other.example"},
                             {"kind":"group"}, {"platform":"wechat"}):
                open_http.return_value = io.BytesIO(json.dumps({"choices":[{"message":{"content":raw}}]}).encode())
                self.assertEqual(generate_plan(cfg | override, "fixture", [], "改八点"), reply_plan())
                self.assertFalse(json.loads(open_http.call_args.args[0].data)["stream"])

    def test_glm_never_returns_truncated_or_failed_stream(self):
        cfg = dict(base_url=QQ_GLM_BASE_URL, model=QQ_GLM_MODEL, platform="qq", kind="private", extended_timeout=True)
        frame = {"choices":[{"delta":{"content":json.dumps(reply_plan())}}]}
        partial = b"data: " + json.dumps(frame).encode() + b"\n\n"
        frame["choices"][0]["finish_reason"] = "stop"
        stopped = b"data: " + json.dumps(frame).encode() + b"\n\n"
        for wire in (partial, stopped, partial + b"data: [DONE]\n\n", stopped + b"data: [DONE]\n",
                     partial + b"data: not json\n\n", partial + b'event: error\ndata: {"msg":"hidden"}\n\n',
                     partial + b'data: {"error":{"message":"hidden"}}\n\n',
                     partial + b'data: {"choices":[{"finish_reason":"length","delta":{}}]}\n\n'):
            with self.subTest(wire=wire[-75:]), patch("provider.urllib.request.build_opener") as build:
                build.return_value.open.return_value = io.BytesIO(wire)
                with self.assertRaises(ModelError) as caught:
                    generate_plan(cfg, "fixture", [], "改八点")
                self.assertNotIn("hidden", str(caught.exception))
                self.assertEqual(build.return_value.open.call_count, 1)
        with patch("provider._MAX_MODEL_RESPONSE", 32), patch("provider.urllib.request.build_opener") as build:
            build.return_value.open.return_value = io.BytesIO(partial)
            with self.assertRaisesRegex(ModelError, "读取上限"):
                generate_plan(cfg, "fixture", [], "改八点")

    def test_glm_stream_wall_deadline_socket_timeout_http_status_and_cancellation(self):
        cfg = dict(base_url=QQ_GLM_BASE_URL, model=QQ_GLM_MODEL, platform="qq", kind="private", extended_timeout=True)
        release = threading.Event()
        def stall(*args, **kwargs):
            release.wait(2)
            return io.BytesIO()
        try:
            with patch("provider._GLM_STREAM_SECONDS", 0.05), patch("provider.urllib.request.build_opener") as build:
                build.return_value.open.side_effect = stall
                with self.assertRaisesRegex(ModelTimeoutError, "总时限"):
                    generate_plan(cfg, "fixture", [], "改八点")
        finally:
            release.set()
        with patch("provider.urllib.request.build_opener") as build:
            with self.assertRaisesRegex(ModelError, "取消"):
                generate_plan(cfg | {"stream_is_current":lambda:False}, "fixture", [], "改八点")
            build.return_value.open.assert_not_called()
            build.return_value.open.side_effect = TimeoutError()
            with self.assertRaisesRegex(ModelTimeoutError, "超过 120 秒"):
                generate_plan(cfg, "fixture", [], "改八点")
            build.return_value.open.side_effect = urllib.error.HTTPError("test", 403, "", {}, None)
            with self.assertRaisesRegex(ModelError, "HTTP 403"):
                generate_plan(cfg, "fixture", [], "改八点")

    def test_http_uses_structured_output_real_times_and_exact_delays(self):
        requests = []

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, self.headers, json.loads(body)))
                content = json.dumps(reply_plan(), ensure_ascii=False)
                result = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode("utf-8"))

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as endpoint:
            t = threading.Thread(target=endpoint.handle_request)
            t.start()
            cfg = {
                "base_url": f"http://127.0.0.1:{endpoint.server_port}/v1",
                "model": "fixture",
                "platform": "wechat",
                "last_decision": "defer",
                "incoming_messages": [{"text": "改八点", "timestamp": 1800000060}],
            }
            result = generate_plan(
                cfg, "", [{"role": "user", "content": "七点见", "timestamp": 1800000000}], "改八点"
            )
            t.join(2)
        self.assertEqual(result, reply_plan())
        path, headers, body = requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(body["response_format"]["type"], "json_object")
        self.assertIn("defer", body["messages"][0]["content"])
        self.assertEqual(
            json.loads(body["messages"][-1]["content"])["本轮消息"][0]["seconds_from_previous"], 60
        )

    def test_invalid_plans_raise_and_no_rewriting(self):
        cases = [
            dict(action="ignore"),
            dict(initial_delay_sec=-1),
            dict(recheck_after_sec=True),
            dict(bubbles=[{"text": "过长" * 20, "gap_sec": 0}]),
            dict(initial_delay_sec=float("inf")),
            dict(bubbles=[{"text": "OK", "gap_sec": 1}]),
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ModelError):
                parse_plan(json.dumps(reply_plan() | change), "qq", 15)
        self.assertRaises(ModelError, parse_plan, '{"action":"ignore","action":"reply"}', "qq", 50)
        odd = reply_plan() | {"bubbles": [{"text": "明天见😀", "gap_sec": 0}]}
        self.assertEqual(parse_plan(json.dumps(odd), "wechat", 30), odd)
        self.assertRaises(ModelError, parse_plan, json.dumps(odd), "qq", 30)

    def test_non_reply_contracts(self):
        base = reply_plan() | {
            "action": "ignore",
            "bubbles": [],
            "initial_delay_sec": 0,
            "next_state": "closed",
        }
        self.assertEqual(parse_plan(json.dumps(base), "qq", 30), base)
        later = base | {"action": "defer", "recheck_after_sec": 900.4}
        self.assertEqual(parse_plan(json.dumps(later), "qq", 30), later)
