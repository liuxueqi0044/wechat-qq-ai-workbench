"""Account-wide QQ transport projections exercised with synthetic adapter replies."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_transport import MessagingClient, QQError


class PrivateTransportTests(unittest.TestCase):
    def setUp(self):
        self.qq = Mock()
        self.wechat = Mock()
        self.client = MessagingClient(self.qq, self.wechat)
        self.peer = "qq:private:u_stranger-1"
        self.row = dict(kind="private", contact_id=self.peer, message_id=72, is_self=False)
        self.page = dict(scope="private", cursor="opaque-next", has_more=False, messages=[self.row])
        self.history = dict(scope="private", kind="private", contact_id=self.peer,
                            messages=[dict(message_id=72, is_self=False)])

    def test_feed_contains_new_friend_temporary_and_unknown_membership(self):
        rows = [dict(self.row, contact_id="qq:private:10000", is_friend=True),
                dict(self.row, is_friend=False), dict(self.row, is_friend=None),
                dict(self.row, is_self=True)]
        self.qq.call.return_value = dict(self.page, messages=rows, has_more=True)
        args = dict(scope="private", cursor="opaque-prev", timeout=0, limit=5)
        result = self.client.call("qq_wait_messages", args)
        self.qq.call.assert_called_once_with("qq_wait_messages", args)
        self.assertEqual(result["messages"], [dict(row, message_id="72") for row in rows])
        self.assertTrue(result["has_more"])
        self.assertEqual(result["cursor"], "opaque-next")
        self.wechat.call.assert_not_called()

    def test_rejects_unscoped_pages_and_mixed_or_unidentified_rows(self):
        for change in [dict(scope="friends"), dict(cursor=None), dict(has_more=0), dict(messages=None),
                       dict(messages=[dict(self.row, kind="group")]),
                       dict(messages=[dict(self.row, contact_id="qq:group:10000")]),
                       dict(messages=[dict(self.row, is_self=None)]),
                       dict(messages=[dict(self.row, is_friend="false")]),
                       dict(messages=[dict(self.row, message_id=True)])]:
            with self.subTest(change=change):
                self.qq.call.return_value = dict(self.page, **change)
                with self.assertRaises(QQError) as raised:
                    self.client.call("qq_wait_messages", {"scope": "private", "timeout": 0})
                self.assertEqual(raised.exception.code, "invalid_qq_private_feed")

    def test_history_checks_peer_and_directions_without_membership(self):
        args = dict(scope="private", contact_id=self.peer, kind="private", count=5)
        self.qq.call.return_value = self.history
        result = self.client.call("qq_history", args)
        self.qq.call.assert_called_once_with("qq_history", args)
        self.assertEqual(result["messages"], [dict(message_id="72", is_self=False)])
        for change in [dict(scope=None), dict(kind="group"), dict(contact_id="qq:private:other"),
                       dict(messages=[dict(self.row, contact_id="qq:private:other")]),
                       dict(messages=[dict(self.row, is_self="false")])]:
            with self.subTest(change=change):
                self.qq.call.return_value = dict(self.history, **change)
                with self.assertRaises(QQError) as raised:
                    self.client.call("qq_history", args)
                self.assertEqual(raised.exception.code, "invalid_qq_private_history")

    def test_private_bind_confirms_original_target_without_a_send(self):
        args = {"scope": "private", "contact_id": self.peer}
        result = {"bound": True, "messages_sent": 0, "contact": {"kind": "private", "contact_id": self.peer}}
        self.qq.call.return_value = result
        self.assertEqual(self.client.call("qq_bind_target", args), result)
        self.qq.call.assert_called_once_with("qq_bind_target", args)
        self.qq.call.return_value = dict(result, contact={"kind": "private", "contact_id": "qq:private:other"})
        with self.assertRaises(QQError):
            self.client.call("qq_bind_target", args)

    def test_private_send_preserves_anchor_and_blocked_outcome(self):
        args = dict(scope="private", contact_id=self.peer, kind="private", text="synthetic",
                    request_id="test-request", reply_to_message_id="72")
        self.qq.call.return_value = dict(status="blocked_before_send", request_id="test-request",
                                         issue="qq_private_reply_superseded", send_invoked=False)
        result = self.client.call("qq_send_text", args)
        self.qq.call.assert_called_once_with("qq_send_text", args)
        self.assertEqual(result, self.qq.call.return_value)
        self.wechat.call.assert_not_called()

    def test_image_read_is_bound_to_its_original_peer_message_and_index(self):
        args = {"contact_id": self.peer, "message_id": "72", "index": 1}
        available = dict(args, status="available", mime_type="image/jpeg", data_base64="dGVzdA==")
        self.qq.call.return_value = available
        self.assertEqual(self.client.call("qq_read_message_image", args), available)
        self.qq.call.assert_called_once_with("qq_read_message_image", args)
        for change in [dict(contact_id="qq:private:other"), dict(message_id="73"),
                       dict(index=True), dict(index=0), dict(data_base64=None)]:
            self.qq.call.return_value = dict(available, **change)
            with self.subTest(change=change), self.assertRaises(QQError):
                self.client.call("qq_read_message_image", args)
        self.qq.call.reset_mock()
        for change in [dict(contact_id="qq:group:1"), dict(index=True), dict(message_id=""),
                       dict(index=-1), dict(path="test.png")]:
            with self.subTest(change=change), self.assertRaises(QQError):
                self.client.call("qq_read_message_image", dict(args, **change))
        self.qq.call.assert_not_called()

    def test_invalid_private_targets_never_reach_sender_or_history(self):
        for name, args in [
            ("qq_history", {"kind": "group", "contact_id": self.peer}),
            ("qq_send_text", {"kind": "private", "contact_id": "qq:group:10000"}),
            ("qq_wait_messages", {"kind": "group"}),
            ("qq_wait_messages", {"contact_id": self.peer}),
        ]:
            with self.subTest(name=name, args=args), self.assertRaises(QQError) as raised:
                self.client.call(name, dict(args, scope="private"))
            self.assertEqual(raised.exception.code, "invalid_qq_private_target")
        self.qq.call.assert_not_called()
        self.wechat.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
