import unittest
from pathlib import Path
import sys
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_transport import MessagingClient, QQError


class FriendTransportTests(unittest.TestCase):
    def setUp(self):
        self.qq, self.wx = Mock(), Mock()
        self.client = MessagingClient(self.qq, self.wx)
        self.friend = dict(contact_id="qq:private:123456", display_name="Peer", is_friend=True, kind="private")

    def test_page_forwards_revision_and_refuses_cached_search_coverage(self):
        args = dict(scope="friends", query="", kind="private", limit=20, offset=20, roster_revision="revision")
        native = dict(scope="friends", coverage="local_qq_buddy_list", complete_friend_or_group_roster=True,
                      contacts=[self.friend], total_matches=21, next_offset=None, roster_revision="revision")
        self.qq.call.return_value = native
        result = self.client.call("qq_find_contacts", args)
        self.qq.call.assert_called_once_with("qq_find_contacts", args)
        self.assertEqual(result["contacts"][0]["platform"], "qq")
        for change in [dict(coverage="search"), dict(complete_friend_or_group_roster=False),
                       dict(contacts=[dict(self.friend, is_friend=False)])]:
            self.qq.call.return_value = {**native, **change}
            with self.assertRaises(QQError):
                self.client.call("qq_find_contacts", args)

    def test_feed_requires_scoped_private_rows_and_known_directions(self):
        row = dict(self.friend, message_id="123", is_self=False)
        native = dict(scope="friends", cursor="qqf_test", friend_count=1, has_more=False, messages=[row])
        self.qq.call.return_value = native
        args = dict(scope="friends", cursor="opaque", timeout=0)
        result = self.client.call("qq_wait_messages", args)
        self.qq.call.assert_called_once_with("qq_wait_messages", args)
        self.assertEqual(result, native)
        for change in [dict(kind="group"), dict(is_friend=False), dict(is_self=None), dict(contact_id="wxid_other")]:
            self.qq.call.return_value = dict(native, messages=[dict(row, **change)])
            with self.assertRaises(QQError):
                self.client.call("qq_wait_messages", args)
        self.wx.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
