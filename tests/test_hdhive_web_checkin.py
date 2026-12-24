"""影巢 Web 普通签到缺少明确提示时，用本次请求的账户快照复核。"""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from plugin_env import load_module, register_mock

with patch.dict(sys.modules):
    register_mock("app")
    register_mock("app.log")
    for name in (
        "hdhive_test.utils.cache", "hdhive_test.utils.cloudflare",
        "hdhive_test.utils.http_client", "hdhive_test.search.types",
        "hdhive_test.search.matching", "hdhive_test.search.hdhive.web.captcha",
        "hdhive_test.search.hdhive.web.security",
    ):
        register_mock(name)

    root = "plugins.v2/cloudsubscribe/search/hdhive"
    load_module("hdhive_test.search.hdhive.checkin", f"{root}/checkin.py")
    load_module("hdhive_test.search.hdhive.web.parser", f"{root}/web/parser.py")
    action = load_module("hdhive_test.search.hdhive.web.action", f"{root}/web/action.py")
    client = load_module("hdhive_test.search.hdhive.web.client", f"{root}/web/client.py")


class TestHDHiveWebCheckin(unittest.TestCase):
    def checkin(self, *, before=None, after=None, mode="normal", http=200, **fields):
        if before is None:
            before = {"points": 100, "signin_days_total": 4}
        if after is None:
            after = {"points": 103, "signin_days_total": 5}
        payload = {"success": True, "code": 200, "data": {}, **fields}

        def respond(*args, on_page, **kwargs):
            on_page(SimpleNamespace(text=json.dumps({"user_meta": before})))
            text = json.dumps({"response": payload, "user_meta": after})
            return action.ServerActionResponse(http, text.encode(), text, action.server_action_payload(text))

        stub = MagicMock()
        stub._server_actions.checkin.side_effect = respond
        return client.HDHiveClient.checkin(stub, mode)

    def test_normal_reward_without_message(self):
        result = self.checkin()
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "签到成功")
        self.assertEqual(result["signin_points"], 3)
        self.assertEqual(result["signin_days"], 5)

    def test_today_confirmed_without_new_reward(self):
        result = self.checkin(after={"points": 100, "signin_days_total": 4, "checked_in_today": True})
        self.assertTrue(result["already_checked_in"])
        self.assertEqual(result["signin_points"], 0)

    def test_do_not_suppress_retry(self):
        for case in (
            {"before": {}}, {"after": {}},
            {"after": {"points": 103, "signin_days_total": 4}},
            {"after": {"points": 100, "signin_days_total": 5}},
            {"after": {"points": 103, "signin_days_total": 5, "checked_in_today": False}},
            {"data": {"success": False}}, {"error": "expired"},
            {"success": False}, {"code": 403}, {"http": 502}, {"mode": "gambler"},
            {"data": {"checked_in": False}, "message": "签到成功"},
            {"data": {"checked_in": True, "already_checked_in": True}},
        ):
            with self.subTest(case=case):
                self.assertFalse(self.checkin(**case)["success"])
