"""栖影 OpenAPI 离线契约测试，所有出站调用均为桩。"""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from plugin_env import OwnerDelegator, load_module, register_mock

with patch.dict(sys.modules):
    for name in (
        "app", "app.log", "app.utils.string", "app.schemas.types",
        "haven.utils", "haven.utils.cache", "haven.utils.cloudflare",
        "haven.utils.http_client", "haven.search.types", "haven.search.budget",
        "haven.search.hdhaven.security", "haven.core.media",
    ):
        register_mock(name)
    register_mock("haven.core", OwnerDelegator=OwnerDelegator)
    load_module("haven.core.delegation", "plugins.v2/cloudsubscribe/core/delegation.py")
    load_module("haven.core.definitions", "plugins.v2/cloudsubscribe/core/definitions.py")
    register_mock("haven.search.hdhaven.provider")
    root = "plugins.v2/cloudsubscribe/search/hdhaven"
    client = load_module("haven.search.hdhaven.client", f"{root}/client.py")
    resource = load_module("haven.search.hdhaven.resource", f"{root}/resource.py")
    definition = load_module("haven.search.hdhaven.definition", f"{root}/definition.py")
    service = load_module("haven.search.hdhaven.service", f"{root}/service.py")


class HDHavenTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(patch.object(client, "gated_idempotent_request"))
        self.enterContext(patch.object(client.HDHavenClient, "cooldown_remaining", 0))
        self.enterContext(patch.object(resource, "normalize_resource_type", str))
        self.enterContext(patch.object(resource, "parse_episode_range", return_value={}))

    def api(self, **kwargs):
        return client.HDHavenClient(app_key="hda_test", access_token="hdt_test", **kwargs)

    def reply(self, data, status=200):
        self.send.return_value = Mock(status_code=status)
        self.send.return_value.json.return_value = {"success": status == 200, "data": data}

    def test_web_error_reaches_channel_test_instead_of_empty_success(self):
        handler = Mock(available=True, resource_types={"115"}, _hdhaven_magnet_enabled=False)
        handler.get_client.return_value.cooldown_remaining = 0
        handler._get_resource_service.return_value.get_pan_resources.side_effect = (
            client.HDHavenError("登录失败", code="login_failed")
        )
        query = SimpleNamespace(mediainfo=SimpleNamespace(tmdb_id=123), media_type="tv",
                                season=1, subscribe=None, resource_list_mode=True)
        with self.assertRaises(client.HDHavenError):
            service.HDHavenSearchService.search(handler, query)

    def test_search_uses_official_host_and_only_matching_resources(self):
        api = self.api(base_url="https://example.invalid", get_data_func=Mock(side_effect=AssertionError))
        row = dict(tmdb_id="123", media_type="tv", pan_type="115", slug="abc",
                   unlock_points=0, is_unlocked=False, share_size="1 GB", title="Example")
        self.reply([row, dict(row, tmdb_id="456"), dict(row, media_type="movie"),
                    dict(row, validate_status="invalid"), dict(row, unlock_points=None)])
        with patch.object(resource.StringUtils, "num_filesize", return_value=1024):
            results = resource.HDHavenResourceService(api).get_pan_resources(123, "tv")
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["need_access"])
        self.assertEqual(self.send.call_count, 1)
        args, kwargs = self.send.call_args
        self.assertEqual(args[2:4], ("GET", "https://hdhaven.com/api/openapi/v1/resources"))
        self.assertEqual(kwargs["params"]["tmdb_id"], "123")
        self.assertEqual(kwargs["headers"]["X-HDHaven-App-Key"], "hda_test")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer hdt_test")
        self.assertFalse(kwargs["allow_redirects"])

    def test_incomplete_config_does_not_fall_back_to_password(self):
        with self.assertRaises(client.HDHavenError):
            api = client.HDHavenClient(username="user", password="pw", app_key="hda_test")
            api.get_account_info()
        self.send.assert_not_called()

    def test_account_and_idempotent_checkin(self):
        api = self.api()
        self.reply({"nickname": "Test", "points": 99, "checkin_today": True})
        self.assertEqual(api.get_account_info()["points"], 99)
        self.assertTrue(self.send.call_args.args[3].endswith("/v1/me"))
        self.reply({"already_checked_in": True, "points": 99})
        result = api.checkin()
        self.assertTrue(result["already_checked_in"])
        self.assertEqual(result["points_change"], 0)
        self.assertTrue(self.send.call_args.args[3].endswith("/v1/checkin"))

    def test_price_changed_is_not_a_success_or_retry(self):
        api = self.api()
        self.reply({}, 409)
        with self.assertRaises(client.HDHavenError):
            api.unlock_openapi("abc", 0)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.kwargs["json"], {"max_points": 0})
        self.assertTrue(self.send.call_args.args[3].endswith("/v1/resources/abc/unlock"))

    def test_config_and_checkin_use_the_same_credentials(self):
        source = definition.HDHavenSourceDefinition
        self.assertTrue({"hdhaven_app_key", "hdhaven_access_token"} <= source.get_config_keys())
        settings = {"hdhaven_app_key": "hda_test", "hdhaven_access_token": "hdt_test"}
        owner = SimpleNamespace(**settings)
        source.configure_owner(owner, settings)
        self.assertTrue(source.get_checkin_definition().ready(owner))
        self.assertTrue(source.create_client(settings).openapi)
        owner._hdhaven_access_token = ""
        self.assertFalse(source.get_checkin_definition().ready(owner))
        web = source.create_client({"hdhaven_username": "user", "hdhaven_password": "pass"})
        self.assertFalse(web.openapi)

    def test_owned_link_uses_zero_ceiling_and_no_preview_post(self):
        api = self.api()
        self.reply([dict(tmdb_id="123", media_type="movie", pan_type="115",
                         slug="abc", unlock_points=5, is_unlocked=True, title="Example")])
        handler = resource.HDHavenResourceService(api)
        with patch.object(resource.StringUtils, "num_filesize", return_value=1024):
            row, = handler.get_pan_resources(123)
        self.assertEqual(row["unlock_points"], 0)
        self.assertTrue(row["need_access"])
        self.assertFalse(row["need_unlock"])
        self.assertEqual(handler.get_file_preview("abc")["files"], [])
        self.send.assert_called_once()
        self.reply({"url": "https://example.invalid/sample", "already_owned": True})
        budget = Mock()
        budget.cached_url.return_value = ""
        with patch.object(resource, "normalize_share_url", return_value="sample"):
            handler.unlock_resource("abc", media_type="movie", budget=budget, point_cost=row["unlock_points"])
        self.assertEqual(self.send.call_args.kwargs["json"], {"max_points": 0})
        budget.record_result.assert_called_once_with("abc", "sample", 0)

    def test_free_only_mode_rejects_paid_candidate(self):
        handler = Mock(_hdhaven_auto_unlock=False)
        handler.get_client.return_value.openapi = True
        result = service.HDHavenSearchService.unlock(handler, {"slug": "abc", "unlock_points": 1})
        self.assertEqual(result, "")
        self.send.assert_not_called()

    def test_error_does_not_echo_response_or_credentials(self):
        api = self.api()
        self.reply({}, 401)
        self.send.return_value.json.return_value = {"success": False, "message": "hdt_test"}
        with self.assertRaises(client.HDHavenError) as error:
            api.get_account_info()
        self.assertNotIn("hdt_test", str(error.exception))
        self.assertEqual(error.exception.status_code, 401)
