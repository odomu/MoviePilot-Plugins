"""HDHaven OpenAPI 客户端与服务模式适配回归。"""

import base64
import hashlib
import re
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from plugin_env import OwnerDelegator, load_module, register_mock, register_module


class _Cache:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def pop(self, key, default=None):
        return self.data.pop(key, default)

    def delete(self, key):
        self.data.pop(key, None)

    def clear(self):
        self.data.clear()

    def items(self):
        return list(self.data.items())


class _RequestException(Exception):
    pass


requests_stub = SimpleNamespace(
    Session=MagicMock(),
    exceptions=SimpleNamespace(RequestException=_RequestException),
)
VALID_APP_KEY = "hda_" + "a" * 64
VALID_ACCESS_TOKEN = "hdt_" + "b" * 64
VALID_AUTH_CODE = "hdc_" + "c" * 64


def _valid_share_url(value, resource_type):
    text = str(value or "").strip()
    if resource_type == "ed2k":
        return text.startswith("ed2k://")
    if resource_type == "115":
        return "115.com" in text and "password=" in text
    return text.startswith("http")


def _normalize_share_url(value, resource_type, access_code=""):
    candidate = str(value or "").strip()
    if resource_type == "115" and access_code and "password=" not in candidate:
        candidate = f"{candidate}?password={access_code}"
    return candidate if _valid_share_url(candidate, resource_type) else ""


def _parse_episode_range(text, fallback_season=None):
    matched = re.search(r"第(\d+)季\s*·\s*第(\d+)-(\d+)集", str(text or ""))
    if not matched:
        return {}
    season = str(max(1, int(matched.group(1))))
    start, end = int(matched.group(2)), int(matched.group(3))
    return {season: list(range(start, end + 1))}


with patch.dict(sys.modules):
    register_mock("app")
    register_mock("app.log", logger=MagicMock())
    register_module(
        "hdhaven_test.utils.cache",
        create_platform_ttl_cache=lambda *args, **kwargs: _Cache(),
        normalize_platform_cache_key=lambda value: str(value),
        cached_resource_call=lambda cache, key, loader, **kwargs: loader(),
    )
    register_module(
        "hdhaven_test.utils.http_client",
        requests=requests_stub,
        RequestGate=MagicMock(),
        RequestGateCancelled=type("RequestGateCancelled", (Exception,), {}),
        RequestGateCooldown=type("RequestGateCooldown", (Exception,), {"remaining": 0, "status": 0}),
        gated_request=lambda gate, func, *args, **kwargs: func(*args, **kwargs),
        normalize_proxies=lambda value: None,
    )
    open_root = "plugins.v2/cloudsubscribe/search/hdhaven/open"
    load_module("hdhaven_test.search.hdhaven.open.errors", f"{open_root}/errors.py")
    oauth_mod = load_module(
        "hdhaven_test.search.hdhaven.open.oauth", f"{open_root}/oauth.py"
    )
    load_module("hdhaven_test.search.hdhaven.open.account", f"{open_root}/account.py")
    load_module("hdhaven_test.search.hdhaven.open.resource", f"{open_root}/resource.py")
    open_client_mod = load_module(
        "hdhaven_test.search.hdhaven.open.client", f"{open_root}/client.py"
    )
    HDHavenOpenAPIClient = open_client_mod.HDHavenOpenAPIClient
    HDHavenOpenAPIError = open_client_mod.HDHavenOpenAPIError
    create_pkce_pair = oauth_mod.create_pkce_pair


class _FakeOpenAPIClient:
    is_ready = True
    cooldown_remaining = 0

    def __init__(self):
        self.search_calls = []
        self.unlock_calls = []
        self.detail_calls = []

    def search_resources(self, tmdb_id, media_type):
        self.search_calls.append((tmdb_id, media_type))
        return {"success": True, "data": [
            {
                "slug": "free", "media_type": "tv", "title": "Free", "pan_type": "115",
                "unlock_points": 0, "is_unlocked": False, "share_size": "1 GB",
                "episode_range": "第1季 · 第1-3集", "created_at": "2026-01-01T00:00:00Z",
                "video_resolution": ["1080p"],
            },
            {
                "slug": "paid", "media_type": "tv", "title": "Paid", "pan_type": "115",
                "unlock_points": 10, "is_unlocked": False, "share_size": "2 GB",
                "episode_range": "第1季 · 第1-3集", "created_at": "2026-01-02T00:00:00Z",
            },
            {
                "slug": "owned", "media_type": "tv", "title": "Owned", "pan_type": "115",
                "unlock_points": 5, "is_unlocked": True, "share_size": "3 GB",
                "episode_range": "第1季 · 第1-3集", "created_at": "2026-01-03T00:00:00Z",
            },
            {
                "slug": "other-pan", "media_type": "tv", "title": "Other", "pan_type": "quark",
                "unlock_points": 0, "is_unlocked": False, "created_at": "2026-01-04T00:00:00Z",
            },
            {
                "slug": "other-episodes", "media_type": "tv", "title": "Later Episodes", "pan_type": "115",
                "unlock_points": 0, "is_unlocked": False,
                "episode_range": "第1季 · 第4-6集", "created_at": "2026-01-05T00:00:00Z",
            },
        ]}

    def unlock_resource(self, slug, max_points=None):
        self.unlock_calls.append((slug, max_points))
        return {
            "url": f"https://115.com/s/{slug}",
            "access_code": "abcd",
            "already_owned": slug == "owned",
            "points_left": 40,
        }

    def get_resource(self, slug):
        self.detail_calls.append(slug)
        return {
            "slug": slug,
            "title": "Paid",
            "is_unlocked": False,
            "file_count": 3,
            "episode_range": "第1季 · 第1-3集",
        }


with patch.dict(sys.modules):
    register_mock("app")
    register_mock("app.log", logger=MagicMock())
    register_module(
        "app.schemas.types",
        MediaType=SimpleNamespace(MOVIE="movie", TV="tv"),
    )
    register_module(
        "app.utils.string",
        StringUtils=SimpleNamespace(num_filesize=lambda value: 0),
    )
    register_module(
        "hdhaven_svc_test.core",
        OwnerDelegator=OwnerDelegator,
        SearchQuery=object,
        format_search_label=lambda mediainfo, media_type, season=None: str(
            getattr(mediainfo, "title", "")
        ),
    )
    register_module("hdhaven_svc_test.core.media", tmdb_id_of=lambda subscribe: 0)
    register_module(
        "hdhaven_svc_test.utils.cache",
        create_platform_ttl_cache=lambda *args, **kwargs: _Cache(),
    )
    register_module(
        "hdhaven_svc_test.search.types",
        SUPPORTED_CLOUD_TYPES=("115", "123"),
        normalize_resource_type=lambda value: str(value or "").strip().lower(),
        preview_item=lambda item: item,
        resource_type_name=lambda resource_type, name: resource_type or name,
    )
    register_module(
        "hdhaven_svc_test.search.hdhaven.open",
        HDHavenOpenAPIClient=object,
        HDHavenOpenAPIError=type("HDHavenOpenAPIError", (Exception,), {}),
    )
    register_module(
        "hdhaven_svc_test.search.hdhaven.web",
        HDHavenClient=object,
        HDHavenResourceService=object,
        HDHavenWebError=type("HDHavenWebError", (Exception,), {}),
        normalize_share_url=_normalize_share_url,
        parse_episode_range=_parse_episode_range,
        preview_episodes_from_files=lambda files, season=None: {},
        valid_share_url=_valid_share_url,
    )
    load_module(
        "hdhaven_svc_test.search.budget",
        "plugins.v2/cloudsubscribe/search/budget.py",
    )
    service_mod = load_module(
        "hdhaven_svc_test.search.hdhaven.service",
        "plugins.v2/cloudsubscribe/search/hdhaven/service.py",
    )
    HDHavenSearchService = service_mod.HDHavenSearchService


with patch.dict(sys.modules):
    register_mock("app")
    register_mock("app.log", logger=MagicMock())
    register_mock("fastapi", Request=object)
    register_module(
        "hdhaven_acct_test.core",
        package=True,
        OwnerDelegator=OwnerDelegator,
        CloudDriveCapability=object,
        SearchCapability=object,
    )
    register_module("hdhaven_acct_test.core.api", package=True)
    register_module(
        "hdhaven_acct_test.core.api.page",
        clear_ui_options_cache=lambda: None,
    )
    register_module("hdhaven_acct_test.utils", package=True)
    register_module(
        "hdhaven_acct_test.utils.cache",
        create_platform_ttl_cache=lambda *args, **kwargs: _Cache(),
    )
    register_module(
        "hdhaven_acct_test.utils.http_client",
        normalize_service_url=lambda value: (
            str(value or "").strip().rstrip("/")
            if str(value or "").strip().startswith(("http://", "https://"))
            else ""
        ),
    )
    register_module("hdhaven_acct_test.search", package=True)
    register_module(
        "hdhaven_acct_test.search.hdhaven",
        HDHavenOpenAPIClient=HDHavenOpenAPIClient,
        HDHavenOpenAPIError=HDHavenOpenAPIError,
        create_pkce_pair=create_pkce_pair,
    )
    account_mod = load_module(
        "hdhaven_acct_test.core.api.account",
        "plugins.v2/cloudsubscribe/core/api/account.py",
    )
    AccountApi = account_mod.AccountApi


class _FakeOAuthClient(HDHavenOpenAPIClient):
    token_requests = []

    def _request_absolute(
            self, method, url, params=None, body=None, with_user_token=True
    ):
        type(self).token_requests.append((method, url, body, with_user_token))
        return {
            "access_token": "hdt_new",
            "token_type": "Bearer",
            "scope": "account:read checkin:write resources:read resources:unlock",
            "user_number": 1024,
        }

    def get_me(self):
        return {"user_number": 1024, "nickname": "tester"}


def _service_owner(**overrides):
    attrs = {
        "_hdhaven_query_mode": "api",
        "_hdhaven_base_url": "https://hdhaven.com",
        "_hdhaven_api_key": "hda_test",
        "_hdhaven_client_id": "app1",
        "_hdhaven_access_token": "hdt_test",
        "_hdhaven_username": "",
        "_hdhaven_password": "",
        "_hdhaven_auto_unlock": True,
        "_hdhaven_max_unlock_points": 50,
        "_hdhaven_max_points_per_sub": 20,
        "_hdhaven_request_interval": 2.0,
        "_hdhaven_timeout": 60,
        "_hdhaven_candidate_limit": 4,
        "_hdhaven_unlocks_per_minute": 5,
        "_hdhaven_magnet_enabled": False,
        "_resource_type_order_config": ["115", "123"],
        "_search_proxy": None,
        "_stop_requested": lambda: False,
    }
    attrs.update(overrides)
    return SimpleNamespace(**attrs)


def _service_with_fake(fake, **overrides):
    service = HDHavenSearchService(_service_owner(**overrides))
    object.__setattr__(service, "get_openapi_client", lambda: fake)
    return service


class TestHDHavenOpenAPIClient(unittest.TestCase):
    def setUp(self):
        requests_stub.Session.return_value = MagicMock()
        self.client = HDHavenOpenAPIClient(
            app_key=VALID_APP_KEY,
            client_id="app1",
            access_token=VALID_ACCESS_TOKEN,
            base_url="https://hdhaven.com",
            request_interval=2.0,
        )
        self.session_request = MagicMock()
        self.client._session.request = self.session_request
        self.client._wait_unlock_slot = lambda: None

    def respond(self, payload, status=200):
        response = MagicMock(status_code=status)
        response.json.return_value = payload
        response.text = str(payload)
        self.session_request.return_value = response
        return response

    def test_account_info_headers_and_mapping(self):
        self.respond({"success": True, "data": {
            "id": "u_1", "user_number": 1024, "nickname": "tester", "points": 350,
            "level": {"key": "fan", "name": "观影爱好者"}, "is_member": True,
            "checkin_today": True, "last_checkin": "2026-10-07", "api_daily_limit": 5000,
        }})
        info = self.client.get_account_info()
        call = self.session_request.call_args.kwargs
        self.assertEqual(call["url"], "https://hdhaven.com/api/openapi/v1/me")
        self.assertEqual(call["headers"]["X-HDHaven-App-Key"], VALID_APP_KEY)
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {VALID_ACCESS_TOKEN}")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertFalse(call["allow_redirects"])
        self.assertEqual(info["points"], 350)
        self.assertEqual(info["name"], "tester")
        self.assertEqual(info["level"], "VIP")
        self.assertEqual(info["level_name"], "观影爱好者")
        self.assertTrue(info["is_vip"])
        self.assertTrue(info["checkin_today"])

    def test_authorize_url_and_exchange_code(self):
        _, challenge = create_pkce_pair()
        url = self.client.build_authorize_url(
            "https://app.example/callback",
            scope="account:read resources:read",
            state="state123",
            code_challenge=challenge,
        )
        self.assertIn("https://hdhaven.com/oauth/authorize?", url)
        self.assertIn("response_type=code", url)
        self.assertIn("client_id=app1", url)
        self.assertIn("state=state123", url)
        self.assertIn("code_challenge_method=S256", url)

        self.respond({
            "access_token": "hdt_new", "token_type": "Bearer",
            "scope": "account:read resources:read", "user_number": 1024,
        })
        data = self.client.exchange_code(
            VALID_AUTH_CODE, "https://app.example/callback", code_verifier="verifier123"
        )
        call = self.session_request.call_args.kwargs
        self.assertEqual(call["url"], "https://hdhaven.com/api/openapi/oauth/token")
        self.assertEqual(call["headers"]["X-HDHaven-App-Key"], VALID_APP_KEY)
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertNotIn("Authorization", call["headers"])
        self.assertEqual(call["json"]["grant_type"], "authorization_code")
        self.assertEqual(call["json"]["code"], VALID_AUTH_CODE)
        self.assertEqual(call["json"]["code_verifier"], "verifier123")
        self.assertEqual(self.client.access_token, "hdt_new")
        self.assertEqual(self.client.user_number, 1024)
        self.assertEqual(data["scope"], "account:read resources:read")

    def test_checkin_modes_and_already_checked_in(self):
        self.respond({"success": True, "data": {
            "already_checked_in": True, "points": 100, "checkin_streak": 4,
        }})
        result = self.client.checkin("gambler")
        self.assertEqual(
            self.session_request.call_args.kwargs["url"],
            "https://hdhaven.com/api/openapi/v1/checkin/gamble",
        )
        self.assertTrue(result["success"])
        self.assertTrue(result["already_checked_in"])
        self.assertEqual(result["points_change"], 0)
        self.assertEqual(result["signin_days"], 4)

        self.respond({"success": True, "data": {
            "already_checked_in": False, "points": 97, "earned": -3,
            "outcome": "翻车", "checkin_streak": 4,
        }})
        result = self.client.checkin("normal")
        self.assertEqual(
            self.session_request.call_args.kwargs["url"],
            "https://hdhaven.com/api/openapi/v1/checkin",
        )
        self.assertEqual(self.session_request.call_args.kwargs["json"], {})
        self.assertTrue(result["success"])
        self.assertEqual(result["points_change"], -3)
        self.assertEqual(result["signin_points"], -3)
        self.assertEqual(result["points_after"], 97)
        self.assertIn("积分 -3", result["message"])

    def test_unlock_requires_max_points_and_uses_body(self):
        with self.assertRaises(HDHavenOpenAPIError) as ctx:
            self.client.unlock_resource("slug1")
        self.assertEqual(ctx.exception.code, "INVALID_PARAMETER")

        self.respond({"success": True, "data": {
            "url": "https://115.com/s/abc", "access_code": "abcd",
            "already_owned": False, "points_left": 40,
        }})
        data = self.client.unlock_resource("slug1", max_points=12)
        call = self.session_request.call_args.kwargs
        self.assertEqual(
            call["url"], "https://hdhaven.com/api/openapi/v1/resources/slug1/unlock"
        )
        self.assertEqual(call["json"], {"max_points": 12})
        self.assertEqual(data["access_code"], "abcd")

    def test_rejects_personal_api_key_and_bad_token_format(self):
        client = HDHavenOpenAPIClient(
            app_key="hdh_" + "a" * 64,
            access_token=VALID_ACCESS_TOKEN,
        )
        client._session.request = self.session_request
        with self.assertRaises(HDHavenOpenAPIError) as ctx:
            client.get_me()
        self.assertEqual(ctx.exception.code, "INVALID_APP_CREDENTIAL")
        self.assertFalse(self.session_request.called)

        client = HDHavenOpenAPIClient(
            app_key=VALID_APP_KEY,
            access_token="hdt_bad",
        )
        client._session.request = self.session_request
        with self.assertRaises(HDHavenOpenAPIError) as ctx:
            client.get_me()
        self.assertEqual(ctx.exception.code, "INVALID_ACCESS_TOKEN")
        self.assertFalse(self.session_request.called)

    def test_invalid_access_token_error_keeps_code(self):
        self.respond({
            "code": "INVALID_ACCESS_TOKEN", "message": "token revoked",
        }, status=401)
        with self.assertRaises(HDHavenOpenAPIError) as ctx:
            self.client.get_me()
        self.assertEqual(ctx.exception.code, "INVALID_ACCESS_TOKEN")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("重新", ctx.exception.message)


class TestHDHavenSearchServiceOpenAPI(unittest.TestCase):
    def test_default_query_mode_is_openapi(self):
        owner = _service_owner()
        delattr(owner, "_hdhaven_query_mode")
        service = HDHavenSearchService(owner)
        self.assertEqual(service._query_mode, "api")
        self.assertTrue(service.available)

    def test_search_maps_api_resources_and_filters(self):
        fake = _FakeOpenAPIClient()
        service = _service_with_fake(fake)
        query = SimpleNamespace(
            mediainfo=SimpleNamespace(title="Test Show", year=2026, tmdb_id=123),
            media_type="tv",
            season=1,
            target_episodes=(2,),
            target_episode_air_dates={},
            subscribe=None,
            resource_list_mode=False,
            result_limit=None,
        )
        results = service.search(query)
        self.assertEqual(fake.search_calls, [(123, "tv")])
        by_slug = {item["resource_ref"]: item for item in results}
        self.assertEqual(set(by_slug), {"free", "paid", "owned"})
        self.assertEqual(by_slug["free"]["resource_type"], "115")
        self.assertTrue(by_slug["free"]["need_access"])
        self.assertFalse(by_slug["free"]["need_unlock"])
        self.assertEqual(by_slug["free"]["url"], "")
        self.assertTrue(by_slug["paid"]["need_unlock"])
        self.assertEqual(by_slug["paid"]["unlock_points"], 10)
        self.assertTrue(by_slug["owned"]["is_unlocked"])
        self.assertTrue(by_slug["owned"]["is_free"])
        self.assertEqual(by_slug["owned"]["unlock_points"], 0)
        self.assertTrue(by_slug["owned"]["need_access"])
        self.assertEqual(by_slug["free"]["preview_episodes"], {"1": [1, 2, 3]})
        self.assertFalse(by_slug["free"]["preview_episodes_authoritative"])

    def test_resource_list_mode_propagates_openapi_error(self):
        fake = _FakeOpenAPIClient()
        fake.search_resources = MagicMock(
            side_effect=service_mod.HDHavenOpenAPIError("auth failed")
        )
        service = _service_with_fake(fake)
        query = SimpleNamespace(
            mediainfo=SimpleNamespace(title="Test Show", year=2026, tmdb_id=123),
            media_type="tv",
            season=1,
            target_episodes=(),
            target_episode_air_dates={},
            subscribe=None,
            resource_list_mode=True,
            result_limit=10,
        )
        with self.assertRaises(service_mod.HDHavenOpenAPIError):
            service.search(query)

    def test_web_resource_list_mode_propagates_login_error(self):
        service = HDHavenSearchService(_service_owner(
            _hdhaven_query_mode="web",
            _hdhaven_username="user",
            _hdhaven_password="password",
        ))
        object.__setattr__(
            service, "_get_web_client",
            lambda: SimpleNamespace(cooldown_remaining=0),
        )

        class _FailingWebResources:
            def get_pan_resources(self, **kwargs):
                raise service_mod.HDHavenWebError("登录失败")

            def get_magnets(self, **kwargs):
                return []

        object.__setattr__(
            service, "_get_resource_service", lambda: _FailingWebResources()
        )
        query = SimpleNamespace(
            mediainfo=SimpleNamespace(title="Test Show", year=2026, tmdb_id=123),
            media_type="tv",
            season=1,
            target_episodes=(),
            target_episode_air_dates={},
            subscribe=None,
            resource_list_mode=True,
            result_limit=10,
        )
        with self.assertRaises(service_mod.HDHavenWebError):
            service.search(query)

    def test_unlock_passes_max_points_records_once_and_uses_cache(self):
        fake = _FakeOpenAPIClient()
        service = _service_with_fake(fake)
        candidate = {
            "resource_ref": "paid",
            "resource_type": "115",
            "unlock_points": 10,
            "is_unlocked": False,
            "media_type": "tv",
            "target_season": 1,
            "target_episodes": [2],
            "episode_range": "第1季 · 第1-3集",
        }
        url = service.unlock(candidate)
        self.assertEqual(url, "https://115.com/s/paid?password=abcd")
        self.assertEqual(fake.unlock_calls, [("paid", 10)])
        self.assertEqual(service.budget.task_spent, 10)
        again = service.unlock(candidate)
        self.assertEqual(again, url)
        self.assertEqual(fake.unlock_calls, [("paid", 10)])
        self.assertEqual(service.budget.task_spent, 10)

    def test_unlock_already_owned_and_budget_guard(self):
        fake = _FakeOpenAPIClient()
        service = _service_with_fake(fake)
        owned = {
            "resource_ref": "owned",
            "resource_type": "115",
            "unlock_points": 5,
            "is_unlocked": True,
            "media_type": "movie",
        }
        url = service.unlock(owned)
        self.assertEqual(url, "https://115.com/s/owned?password=abcd")
        self.assertEqual(fake.unlock_calls, [("owned", 0)])
        self.assertEqual(service.budget.task_spent, 0)

        expensive = {
            "resource_ref": "expensive",
            "resource_type": "115",
            "unlock_points": 100,
            "is_unlocked": False,
            "media_type": "movie",
        }
        self.assertEqual(service.unlock(expensive), "")
        self.assertEqual(len(fake.unlock_calls), 1)

    def test_paid_candidate_rejected_when_auto_unlock_disabled(self):
        fake = _FakeOpenAPIClient()
        service = _service_with_fake(fake, _hdhaven_auto_unlock=False)
        candidate = {
            "resource_ref": "paid",
            "resource_type": "115",
            "unlock_points": 10,
            "is_unlocked": False,
            "media_type": "movie",
        }
        self.assertEqual(service.unlock(candidate), "")
        self.assertEqual(fake.unlock_calls, [])
        self.assertEqual(service.budget.task_spent, 0)

    def test_preview_uses_resource_metadata_without_files(self):
        fake = _FakeOpenAPIClient()
        service = _service_with_fake(fake)
        preview = service.preview({
            "resource_ref": "paid",
            "target_season": 1,
            "episode_range": "第1季 · 第1-3集",
        })
        self.assertEqual(preview["files"], [])
        self.assertEqual(preview["file_count"], 3)
        self.assertEqual(preview["preview_episodes"], {"1": [1, 2, 3]})
        self.assertIn("OpenAPI", preview["message"])
        self.assertEqual(fake.detail_calls, ["paid"])


class TestHDHavenOAuthApi(unittest.TestCase):
    def setUp(self):
        _FakeOAuthClient.token_requests = []
        requests_stub.Session.return_value = MagicMock()
        root = types.ModuleType("hdhaven_acct_test")
        root.__path__ = []
        search = types.ModuleType("hdhaven_acct_test.search")
        search.__path__ = []
        hdhaven = types.ModuleType("hdhaven_acct_test.search.hdhaven")
        hdhaven.HDHavenOpenAPIClient = _FakeOAuthClient
        hdhaven.HDHavenOpenAPIError = HDHavenOpenAPIError
        hdhaven.create_pkce_pair = create_pkce_pair
        root.search = search
        search.hdhaven = hdhaven
        patcher = patch.dict(sys.modules, {
            "hdhaven_acct_test": root,
            "hdhaven_acct_test.search": search,
            "hdhaven_acct_test.search.hdhaven": hdhaven,
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = AccountApi(SimpleNamespace(
            _search_proxy=None,
            _hdhaven_base_url="https://hdhaven.com",
            _hdhaven_request_interval=2.0,
        ))
        self.payload = {
            "client_id": "app1",
            "app_key": VALID_APP_KEY,
            "redirect_uri": "https://app.example/callback",
            "base_url": "https://hdhaven.com/",
            "scope": "account:read resources:read bogus",
        }

    def start(self):
        result = self.api.api_vue_hdhaven_oauth_start(self.payload)
        self.assertTrue(result["success"], result)
        return result["data"]

    def test_start_builds_pkce_url_and_pending_state(self):
        data = self.start()
        self.assertIn("https://hdhaven.com/oauth/authorize?", data["authorize_url"])
        self.assertIn("response_type=code", data["authorize_url"])
        self.assertIn("client_id=app1", data["authorize_url"])
        self.assertIn("scope=account%3Aread+resources%3Aread", data["authorize_url"])
        self.assertIn("code_challenge_method=S256", data["authorize_url"])
        pending = account_mod._HDHAVEN_OAUTH_PENDING.get(data["state"])
        self.assertIsNotNone(pending)
        verifier = pending["code_verifier"]
        self.assertGreaterEqual(len(verifier), 43)
        self.assertEqual(pending["base_url"], "https://hdhaven.com")
        self.assertEqual(pending["scope"], "account:read resources:read")
        expected_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        self.assertIn(f"code_challenge={expected_challenge}", data["authorize_url"])

    def test_exchange_validates_state_and_sends_verifier(self):
        data = self.start()
        pending = account_mod._HDHAVEN_OAUTH_PENDING.get(data["state"])
        result = self.api.api_vue_hdhaven_oauth_exchange({
            **self.payload,
            "callback": (
                f"https://app.example/callback?code={VALID_AUTH_CODE}"
                f"&state={data['state']}"
            ),
        })
        self.assertTrue(result["success"], result)
        self.assertEqual(result["data"]["access_token"], "hdt_new")
        self.assertEqual(result["data"]["user"]["nickname"], "tester")
        request = _FakeOAuthClient.token_requests[-1]
        self.assertEqual(request[0], "POST")
        self.assertTrue(request[1].endswith("/api/openapi/oauth/token"))
        self.assertEqual(request[2]["code"], VALID_AUTH_CODE)
        self.assertEqual(request[2]["code_verifier"], pending["code_verifier"])
        self.assertFalse(request[3])
        self.assertIsNone(account_mod._HDHAVEN_OAUTH_PENDING.get(data["state"]))

    def test_exchange_rejects_unknown_state(self):
        result = self.api.api_vue_hdhaven_oauth_exchange({
            **self.payload,
            "callback": (
                f"https://app.example/callback?code={VALID_AUTH_CODE}&state=unknown"
            ),
        })
        self.assertFalse(result["success"])
        self.assertIn("state", result["message"])


if __name__ == "__main__":
    unittest.main()
