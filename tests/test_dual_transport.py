"""Exercise both platform projections without contacting a chat client."""
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_transport import MessagingClient, QQError
from wechat_mcp import recent_rows


class ToolStub:
    def __init__(self, result=None):
        self.home = Path(".")
        self.result = result or {}
        self.calls = []

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        return self.result


class DualTransportTests(unittest.TestCase):
    def setUp(self):
        self.qq, self.wx = ToolStub(), ToolStub()
        self.client = MessagingClient(self.qq, self.wx)

    def test_exact_wechat_selection_uses_original_contact_id_and_kind(self):
        self.wx.result = {"matches": [
            {"name": "Peer", "kind": "private", "contact_id": "wxid_10"},
            {"name": "Peer", "kind": "private", "contact_id": "wxid_1"},
        ]}
        result = self.client.call("wechat_bind_target", {"contact_id": "wxid_1", "kind": "private"})
        self.assertEqual(result["contact"]["contact_id"], "wxid_1")
        self.assertEqual(result["contact"]["display_name"], "Peer")
        self.assertEqual(result["contact"]["platform"], "wechat")
        self.assertEqual([name for name, _ in self.wx.calls], ["wechat_find_contacts"])
        self.assertEqual(self.qq.calls, [])
        with self.assertRaises(QQError):
            self.client.call("wechat_bind_target", {"contact_id": "wxid_2", "kind": "private"})

    def test_history_wait_and_receipt_ids_share_native_row_identity(self):
        raw = {"local_id": 8, "local_type": 1, "sender_id": "peer", "text": "八点", "time": 100}
        self.wx.result = {"messages": [raw], "cursor": 8}
        waited = self.client.call("wechat_wait_messages", {"cursor": "7"})["messages"][0]
        self.assertEqual(self.wx.calls[-1][1]["cursor"], 7)
        self.assertEqual(waited["timestamp"], 100)
        self.assertTrue(waited["text_parsed"])
        self.assertFalse(waited["is_self"])
        self.wx.result = {"messages": [{**raw, "is_self": False}]}
        history = self.client.call("wechat_history", {})["messages"][0]
        self.assertEqual(waited["message_id"], history["message_id"])
        self.wx.result = {"confirmed_messages": [{"local_id": 9, "server_id": "1010"}]}
        receipt = self.client.call("wechat_send_text", {})["confirmed_messages"][0]
        self.wx.result = {"messages": [{**raw, "is_self": True, "local_id": 9}]}
        reflected = self.client.call("wechat_history", {})["messages"][0]
        self.assertTrue(reflected["is_self"])
        self.assertEqual(receipt["message_id"], reflected["message_id"])
        self.assertNotEqual(receipt["message_id"], waited["message_id"])

    def test_unknown_directions_and_invalid_cursor_are_explicit_errors(self):
        self.wx.result = {"messages": [{"local_id": 8, "local_type": 1}]}
        with self.assertRaises(QQError):
            self.client.call("wechat_history", {})
        for cursor in (False, "qqc_1", -1, 2**63):
            with self.subTest(cursor=cursor), self.assertRaises(QQError):
                self.client.call("wechat_wait_messages", {"cursor": cursor})

    def test_reconciliation_checks_request_and_native_receipt_without_using_send(self):
        args = {"request_id": "old-id", "contact_id": "wx_test", "kind": "private", "text": "synthetic"}
        valid = {"request_id": "old-id", "status": "sent_confirmed", "retry_allowed": False,
                 "confirmed_messages": [{"local_id": 7, "server_id": "-123"}]}
        self.wx.result = valid
        recovered = self.client.call("wechat_reconcile_send", args)
        self.assertEqual(recovered["confirmed_messages"][0]["message_id"], "wx-row-7")
        for bad in ({"request_id": "different"}, {"retry_allowed": True}, {"confirmed_messages": []},
                    {"confirmed_messages": [{"local_id": 7, "server_id": "0"}]},
                    {"confirmed_messages": valid["confirmed_messages"] * 2}):
            self.wx.result = dict(valid, **bad)
            with self.subTest(bad=bad), self.assertRaises(QQError):
                self.client.call("wechat_reconcile_send", args)
        self.assertEqual({name for name, _ in self.wx.calls}, {"wechat_reconcile_send"})

    def test_zero_cursor_is_forwarded_as_explicit_integer(self):
        self.wx.result = {"messages": [], "cursor": 0, "timed_out": True}
        result = self.client.call("wechat_wait_messages", {"cursor": "0"})
        self.assertEqual(self.wx.calls[-1], ("wechat_wait_messages", {"cursor": 0}))
        self.assertIs(type(self.wx.calls[-1][1]["cursor"]), int)
        self.assertEqual(result["cursor"], 0)

    def test_qq_cursor_and_stable_ids_are_preserved(self):
        self.qq.result = {"messages": [{"message_id": "qq-private-1"}], "cursor": "qqc_token"}
        result = self.client.call("qq_wait_messages", {"cursor": "qqc_token"})
        self.assertEqual(self.qq.calls[-1][1]["cursor"], "qqc_token")
        self.assertEqual(result["messages"][0]["message_id"], "qq-private-1")
        self.assertEqual(self.wx.calls, [])

    def test_history_reports_newest_rows_in_time_order_with_exact_authorship(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "test.db"
            table = "Msg_" + hashlib.md5(b"peer").hexdigest()
            db = sqlite3.connect(path)
            with db:
                db.execute("CREATE TABLE Name2Id(user_name)")
                db.executemany("INSERT INTO Name2Id(user_name) VALUES(?)", [("self",), ("peer",)])
                db.execute(f"CREATE TABLE {table}(local_id,server_id,local_type,create_time,message_content,real_sender_id)")
                db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?)",
                               [(1, 19, 1, 100, "earlier", 2), (500, 20, 1, 101, "same", 1),
                                (10000, 21, 1, 101, "same", 2), (10001, 22, 3, 101, b"image", 1)])
            db.close()
            rows = recent_rows(path, "self", "peer", 3, str)
            self.assertEqual([r["local_id"] for r in rows], [500, 10000, 10001])
            self.assertEqual([r["is_self"] for r in rows], [True, False, True])
            self.assertEqual([r["text"] for r in rows], ["same", "same", ""])
            self.assertEqual(recent_rows(path, "self", "other", 3, str), [])

    def test_group_projection_and_receipts_match_without_text_heuristics(self):
        group = "group-test@chatroom"
        table = "Msg_" + hashlib.md5(group.encode()).hexdigest()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "group.db"
            db = sqlite3.connect(path)
            try:
                with db:
                    db.execute("CREATE TABLE Name2Id(user_name)")
                    db.executemany("INSERT INTO Name2Id VALUES(?)", [("self",), ("peer1",), ("peer2",)])
                    db.execute(f"CREATE TABLE {table}(local_id,server_id,local_type,create_time,message_content,real_sender_id)")
                    db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?)", [
                        (21, 320, 1, 400, "好", 2), (22, 321, 1, 400, "好", 1),
                        (23, 322, 3, 400, b"png", 3),
                    ])
                source = recent_rows(path, "self", group, 3, str)
                self.wx.result = {"messages": source}
                history = self.client.call("wechat_history", {})["messages"]
                self.assertEqual([m["sender_id"] for m in history], ["peer1", "self", "peer2"])
                self.assertEqual([m["text_parsed"] for m in history], [True, True, False])
                self.wx.result = {"cursor": 23, "messages": [r for r in source if not r["is_self"]]}
                incoming = self.client.call("wechat_wait_messages", {"cursor": "0"})["messages"]
                self.assertEqual([m["message_id"] for m in incoming], [history[0]["message_id"], history[2]["message_id"]])
                self.wx.result = {"confirmed_messages": [{"local_id": 22, "server_id": "321"}]}
                receipt = self.client.call("wechat_send_text", {})["confirmed_messages"][0]
                self.assertEqual(receipt["message_id"], history[1]["message_id"])
                with db:
                    db.execute(f"INSERT INTO {table} VALUES(24,323,1,401,'x',1000)")
                with self.assertRaisesRegex(ValueError, "发送者"):
                    recent_rows(path, "self", group, 3, str)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
