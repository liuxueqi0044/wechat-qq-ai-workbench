import unittest
from unittest.mock import patch

import account_window as views


class AccountWindowTests(unittest.TestCase):
    def test_only_named_local_panels_are_accepted(self):
        for url in ("https://example.com/ui", "file:///view", "http://name@localhost:14950"):
            self.assertIsNone(views.panel_address("wechat", {"isolation_panel_url": url}))
        self.assertEqual(views.panel_address("wechat", {"isolation_panel_url": "http://127.0.0.1:14950/#/desktop"}),
                         "http://127.0.0.1:14950")

    @patch.object(views, "desktop_windows")
    def test_current_wechat_desktop_survives_an_offline_bridge(self, inventory):
        desktop = {"id": "desktop-10-20", "kind": "desktop", "label": "微信主窗口", "minimized": False}
        inventory.side_effect = lambda platform: [desktop.copy()]
        self.assertEqual(views.window_sources("wechat", {"online": False}), [desktop])
        online = {"isolation_mode": True, "isolated_wechat_running": True,
                  "isolation_panel_url": "http://127.0.0.1:14950/#/desktop"}
        self.assertEqual([w["id"] for w in views.window_sources("wechat", online)], [desktop["id"], "panel"])

    @patch.object(views, "desktop_windows", return_value=[])
    def test_a_closed_or_other_platform_window_cannot_be_reused(self, _inventory):
        with self.assertRaisesRegex(ValueError, "关闭"):
            views.desktop_handle("qq", "desktop-10-20")

    @patch.object(views, "desktop_windows", return_value=[])
    def test_running_qq_panel_supplies_source_after_reconnect(self, _inventory):
        status = {"isolation_mode": True, "isolated_qq_running": False,
                  "isolation_panel_url": "http://127.0.0.1:14960/"}
        self.assertEqual(views.window_sources("qq", status), [])
        status["isolated_qq_running"] = True
        self.assertEqual(views.window_sources("qq", status)[0]["id"], "panel")

    @patch.object(views, "desktop_handle", return_value=(123, True))
    def test_minimized_window_returns_an_actionable_error(self, _handle):
        with self.assertRaisesRegex(ValueError, "最小化"):
            views.desktop_frame("wechat", "desktop-10-123")
