"""Exercise QQ model selection through the workbench's actual entry points using fake keys."""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import make_handler
from config import ConfigStore
from engine import Engine
from storage import Store
from test_engine import ALICE, BOB, message
from test_private_engine import GROUP, PrivateClient
from test_scheduler import Duplex, WX


GLM = ("https://open.bigmodel.cn/api/paas/v4", "glm-5.3-flash", "fixture-glm")
GLOBAL = ("https://global.invalid/v1", "fixture-model", "fixture-global")


def connection(call):
    cfg, key = call.args[:2]
    return cfg["base_url"], cfg["model"], key


class QQPrivateModelRouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.settings = ConfigStore(self.directory)
        self.store = Store(self.directory / "test.sqlite3")
        self.planner = Mock(return_value="草稿")
        self.summarizer = Mock(return_value="该联系人的记忆")
        dpapi = patch("config._dpapi", side_effect=lambda data, encrypt: data)
        self.addCleanup(dpapi.stop)
        dpapi.start()
        self.settings.save(dict(base_url=GLOBAL[0], model=GLOBAL[1], api_key=GLOBAL[2]))

    def enable_glm(self, **options):
        self.settings.qq_private_secret_path.write_bytes(b"fixture-glm")
        self.settings.save(dict(options, qq_private_provider=GLM[1]))

    def start_engine(self, client):
        engine = Engine(self.settings, self.store, client, self.planner, self.summarizer)
        with patch("engine.threading.Thread"):
            started = engine.start()
        return engine, started

    def test_legacy_config_and_http_model_test_for_both_platforms(self):
        legacy = self.settings.get()
        del legacy["qq_private_provider"]
        self.settings.path.write_text(json.dumps(legacy), encoding="utf-8")
        public = self.settings.public()
        self.assertEqual(public["qq_private_provider"], "default")
        self.assertFalse(public["qq_private_api_key_set"])

        engine = Engine(self.settings, self.store, Duplex())
        with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
            port = server.server_port
            server.RequestHandlerClass = make_handler(engine, server.shutdown, port)
            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()

            def post(path, **values):
                req = Request(f"http://127.0.0.1:{port}/api/{path}",
                              data=json.dumps(values).encode(), headers={"X-Workbench": "1"})
                with urlopen(req, timeout=3) as response:
                    return json.load(response)

            try:
                with patch("app.generate_plan", return_value={"action": "ignore"}) as generate:
                    self.assertEqual(post("model-test", text="旧配置")["model"], GLOBAL[1])
                    self.assertEqual(connection(generate.call_args), GLOBAL)
                    with self.assertRaises(HTTPError) as missing:
                        post("config", qq_private_provider=GLM[1])
                    with missing.exception as response:
                        self.assertEqual(response.code, 400)
                        self.assertIn("智谱 API Key", json.load(response)["error"])
                    self.assertEqual(self.settings.get()["qq_private_provider"], "default")
                    self.settings.qq_private_secret_path.write_bytes(b"fixture-glm")
                    chosen = post("config", qq_private_provider=GLM[1])["config"]
                    self.assertTrue(chosen["qq_private_api_key_set"])
                    self.assertEqual(chosen["model"], GLOBAL[1])
                    self.assertNotIn("fixture-glm", json.dumps(chosen))
                    with patch.object(engine.owner_chat, "ask", return_value=engine.owner_chat.state()) as ask:
                        for scope, route in (("qq", GLM), ("wechat", GLOBAL), ("all", GLOBAL)):
                            self.assertEqual(post("owner-chat", text="现在的设定是什么？", request_id="s-" + scope,
                                                  default_scope=scope)["rules"], [])
                            question, request_id, cfg, key = ask.call_args.args
                            self.assertEqual((cfg["base_url"], cfg["model"], key), route)
                            self.assertEqual((question, request_id, ask.call_args.kwargs["default_scope"]),
                                             ("现在的设定是什么？", "s-" + scope, scope))
                    for platform, route in (("qq", GLM), ("wechat", GLOBAL)):
                        result = post("model-test", platform=platform, text="试聊")
                        self.assertEqual(result, {"plan": {"action": "ignore"}, "model": route[1]})
                        self.assertEqual(connection(generate.call_args), route)
                    post("config", qq_private_provider="default")
                    post("model-test", platform="qq", text="切回主模型")
                    self.assertEqual(connection(generate.call_args), GLOBAL)
            finally:
                server.shutdown()
                worker.join(3)

    def test_mixed_selection_routes_replies_and_isolates_missing_keys_at_start(self):
        self.enable_glm()
        for c in (ALICE, GROUP, WX):
            self.settings.add_contact(c)
        engine, started = self.start_engine(Duplex())
        self.assertEqual(started["ready_contacts"], 3)
        for c, route in ((ALICE, GLM), (GROUP, GLOBAL), (WX, GLOBAL)):
            self.store.observe(c["contact_id"], [message("one", "来信")], None, 0)
            job = self.store.batch(c, 0)
            engine._reply(c, job)
            self.assertEqual(self.store.job(job["id"])["status"], "preview")
            self.assertEqual(connection(self.planner.call_args), route)
        engine.stop()

        self.settings.secret_path.unlink()
        engine, started = self.start_engine(Duplex())
        self.assertEqual(started["ready_contacts"], 1)
        self.assertEqual(engine.blocked, {GROUP["contact_id"], WX["contact_id"]})
        engine.stop()
        self.settings.save({"api_key": GLOBAL[2]})
        self.settings.qq_private_secret_path.unlink()
        engine, started = self.start_engine(Duplex())
        self.assertEqual(started["ready_contacts"], 2)
        self.assertEqual(engine.blocked, {ALICE["contact_id"]})
        self.assertIn("智谱 API Key", " ".join(started["warnings"]))

    def test_friend_feed_routes_new_friends_and_both_memory_operations(self):
        self.enable_glm(qq_all_friends=True)
        self.settings.secret_path.unlink()
        client = PrivateClient()
        original_call = client.call

        def with_account(name, args):
            return dict(original_call(name, args), memory_account="fixture-account")

        client.call = with_account
        client.contacts.remove(BOB["contact_id"])
        client.add(ALICE, "旧对话")
        engine, started = self.start_engine(client)
        self.assertEqual(started["ready_contacts"], 1)
        client.contacts.add(BOB["contact_id"])
        client.add(ALICE, "再次来信")
        client.add(BOB, "新好友的第一句")
        engine._read_qq_feed()
        self.assertEqual(engine.friend_count, 2)
        for c in (ALICE, BOB):
            contact = engine._contact(c["contact_id"])
            job = self.store.batch(contact, 0)
            engine._reply(contact, job)
            self.assertEqual(self.store.job(job["id"])["status"], "preview")
            self.assertEqual(connection(self.planner.call_args), GLM)
        self.assertEqual(connection(self.summarizer.call_args), GLM)
        self.assertEqual(self.summarizer.call_count, 1)
        engine.prepare_contact_memory(BOB["contact_id"])
        self.assertEqual(connection(self.summarizer.call_args), GLM)
        self.assertEqual(self.summarizer.call_count, 2)
        self.assertFalse(client.sent)
