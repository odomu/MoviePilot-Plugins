"""影巢 Web 会话失效时，按业务错误码恢复并限制重试次数。"""

import sys
import unittest
from unittest.mock import MagicMock, patch

from plugin_env import load_module, register_mock

with patch.dict(sys.modules):
    register_mock("app")
    register_mock("app.log")
    for name in (
        "hdhive_session.utils.cache", "hdhive_session.utils.cloudflare",
        "hdhive_session.utils.http_client", "hdhive_session.search.types",
        "hdhive_session.search.matching", "hdhive_session.search.hdhive.web.captcha",
    ):
        register_mock(name)

    root = "plugins.v2/cloudsubscribe/search/hdhive"
    package = "hdhive_session.search.hdhive"
    load_module(f"{package}.checkin", f"{root}/checkin.py")
    load_module(f"{package}.web.parser", f"{root}/web/parser.py")
    security = load_module(f"{package}.web.security", f"{root}/web/security.py")
    load_module(f"{package}.web.action", f"{root}/web/action.py")
    client = load_module(f"{package}.web.client", f"{root}/web/client.py")


class TestHDHiveWebSession(unittest.TestCase):
    def setUp(self):
        self.stub = MagicMock()
        self.stub._security.response_error_code = security.HDHiveSecurityProtocol.response_error_code
        self.stub._captcha.is_challenge_response.return_value = False
        self.stub._security_session.prepare_retry.return_value = False
        self.expired = MagicMock(status_code=401)
        self.expired.json.return_value = {"code": 401, "error_code": "session_user_mismatch"}

    def test_error_formats(self):
        for status, payload, expected in (
            (401, {"code": "401", "error_code": "session_user_mismatch"}, "session_user_mismatch"),
            (401, {"code": "stale_ts", "error_code": 401}, "stale_ts"),
            (401, {"error_code": "replay"}, "replay"),
            (401, {"code": 401}, "401"),
            (401, [], ""),
            (403, {"error_code": "session_user_mismatch"}, ""),
        ):
            with self.subTest(payload=payload):
                response = MagicMock(status_code=status)
                response.json.return_value = payload
                self.assertEqual(self.stub._security.response_error_code(response), expected)

    def test_file_list_relogin_once(self):
        for status in (200, 401):
            with self.subTest(status=status):
                self.stub.reset_mock()
                final = MagicMock(status_code=status)
                final.json.return_value = self.expired.json.return_value
                self.stub._send_signed.side_effect = [self.expired, final]
                result = client.HDHiveClient._signed_request(
                    self.stub, "GET", "/api/customer/resources/example/file-list"
                )
                self.assertIs(result, final)
                self.stub._login_with_sequence.assert_called_once_with()
                self.assertEqual(self.stub._send_signed.call_count, 2)

    def test_login_must_not_call_itself(self):
        self.expired.json.return_value = {"code": "session_user_mismatch"}
        self.stub._send_signed.side_effect = [self.expired]
        result = client.HDHiveClient._signed_request(
            self.stub, "POST", "/api/public/auth/login", require_login=False
        )
        self.assertIs(result, self.expired)
        self.stub._login_with_sequence.assert_not_called()
