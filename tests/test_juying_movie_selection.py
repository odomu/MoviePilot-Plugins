"""聚影选片：同编号多条目按年份择优选、脏外部编号不误排、首选无资源时回退。"""

import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe"
PREFIX = "_juying_selection"
logger = MagicMock()


class _Cache:
    def __init__(self):
        self._data = {}

    def get(self, key):
        return self._data.get(key)

    def set(self, key, value):
        self._data[key] = value

    def delete(self, key):
        self._data.pop(key, None)


def module(name, **attrs):
    result = types.ModuleType(name)
    result.__path__ = []
    result.__dict__.update(attrs)
    return result


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


deps = {
    name: module(name) for name in (
        PREFIX, PREFIX + ".search", PREFIX + ".search.juying",
        PREFIX + ".search.juying.open", PREFIX + ".utils",
        "app", "app.schemas", "app.schemas.types",
    )
}
deps.update({
    "app.log": module("app.log", logger=logger),
    PREFIX + ".search.types": module(
        PREFIX + ".search.types",
        RESOURCE_TYPE_ORDER=["115"],
        SUPPORTED_RESOURCE_TYPES=["115"],
        TYPE_HOSTS={},
        append_share_password=lambda resource_type, target, password="": target,
        resource_type_from_text=lambda value: "115",
        resource_type_from_url=lambda value: "115",
    ),
    PREFIX + ".search.juying.open.client": module(
        PREFIX + ".search.juying.open.client",
        JuyingOpenAPIClient=object, JuyingOpenAPIError=Exception,
    ),
    PREFIX + ".utils.cache": module(
        PREFIX + ".utils.cache",
        create_platform_ttl_cache=lambda *a, **k: _Cache(),
        normalize_platform_cache_key=lambda value: value,
    ),
})
with patch.dict(sys.modules, deps):
    load(PREFIX + ".search.matching", "search/matching.py")
    Resource = load(
        PREFIX + ".search.juying.open.resource", "search/juying/open/resource.py"
    ).JuyingOpenAPIResourceService


def movie_row(movie_id, year, title="权力的游戏", movie_type="tv", **extra):
    return {
        "id": movie_id, "title": title, "movie_type": movie_type,
        "release_year": year, "tmdb_id": 1399, **extra,
    }


def resource_row(resource_id, title):
    return {
        "id": resource_id, "title": title, "resource_type": "115",
        "file_size": "1", "share_link": f"https://x/{resource_id}",
    }


def make_client(rows_by_query, resources_by_movie=None):
    resources_by_movie = resources_by_movie or {}
    client = MagicMock()
    client.base_url = "https://example.com"
    client.cache_namespace = ""

    def request_json(method, url, params=None, **kwargs):
        if url == "/api/read/v1/movies/":
            query = str((params or {}).get("q"))
            return {
                "status": "success",
                "results": list(rows_by_query.get(query, [])),
            }
        match = re.match(r"/api/read/v1/movie/(\d+)/resources/", url)
        if match:
            return {
                "status": "success",
                "resources": list(resources_by_movie.get(int(match.group(1)), [])),
                "has_more": False,
            }
        return {}

    client.request_json.side_effect = request_json
    return client


class TestJuyingMovieSelection(unittest.TestCase):
    def service(self, client):
        service = Resource(client)
        service._search_cache = _Cache()
        service._resource_cache = _Cache()
        service._resource_context = _Cache()
        return service

    def test_tv_search_accepts_anime_entry_and_filters_year(self):
        rows = [
            movie_row(1001, 2025, title="凡人修仙传", movie_type="tv"),
            movie_row(1002, 2020, title="凡人修仙传", movie_type="anime"),
        ]
        service = self.service(make_client({"凡人修仙传": rows}))
        candidates = service._find_movie_candidates(
            "凡人修仙传", [], "2020", "tv", None, None, None
        )
        self.assertEqual([item["id"] for item in candidates], [1002])

    def test_prefers_target_year_among_shared_tmdb(self):
        rows = [movie_row(53672, 2015), movie_row(866, 2011)]
        service = self.service(make_client({"权力的游戏": rows}))
        candidates = service._find_movie_candidates(
            "权力的游戏", [], "2011", "tv", 1399, None, None
        )
        self.assertEqual([item["id"] for item in candidates], [866, 53672])
        self.assertTrue(all(item["_identity_verified"] for item in candidates))

    def test_dirty_other_identifier_keeps_valid_entry(self):
        # 站点把 douban_id 存错，但 TMDB 与年份正确；旧逻辑会整条排除。
        rows = [movie_row(866, 2011, douban_id="999")]
        service = self.service(make_client({"权力的游戏": rows}))
        candidates = service._find_movie_candidates(
            "权力的游戏", [], "2011", "tv", 1399, "100", None
        )
        self.assertEqual([item["id"] for item in candidates], [866])

    def test_falls_back_to_next_entry_when_first_has_no_resources(self):
        rows = [movie_row(53672, 2011), movie_row(866, 2011)]
        resources = {866: [resource_row("r1", "权力的游戏 第一季 115")]}
        service = self.service(make_client({"权力的游戏": rows}, resources))
        result = service._load_search_context(
            "权力的游戏", [], "2011", "tv", 1399, None, None, season=1,
        )
        self.assertEqual([row["resource_id"] for row in result], ["r1"])
        self.assertEqual(result[0]["source_url"], "https://example.com/movie/866")
        self.assertTrue(result[0]["identity_verified"])
        self.assertEqual(result[0]["target_season"], 1)

    def test_skips_season_mismatch_and_uses_next_entry(self):
        rows = [movie_row(53672, 2011), movie_row(866, 2011)]
        resources = {
            53672: [resource_row("s2", "权力的游戏 第二季 115")],
            866: [resource_row("s1", "权力的游戏 第一季 115")],
        }
        service = self.service(make_client({"权力的游戏": rows}, resources))
        result = service._load_search_context(
            "权力的游戏", [], "2011", "tv", 1399, None, None, season=1,
        )
        self.assertEqual([row["resource_id"] for row in result], ["s1"])
        self.assertEqual(result[0]["source_url"], "https://example.com/movie/866")

    def test_resource_link_comes_from_share_link_and_extraction_code(self):
        rows = [movie_row(866, 2011)]
        resources = {
            866: [{
                "id": "r1", "resource_type": "115",
                "share_link": "https://115.com/s/xxx", "extraction_code": "abcd",
                "description": "权力的游戏 第一季 4K", "file_size": "10GB",
                "added_at": "2026-12-25T10:00:00+08:00", "added_by": "alice",
            }]
        }
        service = self.service(make_client({"权力的游戏": rows}, resources))
        result = service.search(
            "权力的游戏", [], "2011", "tv", 1399, None, None, 1, ["115"], limit=5,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["url"], "https://115.com/s/xxx")
        self.assertEqual(result[0]["update_time"], "2026-12-25T10:00:00+08:00")
        self.assertEqual(result[0]["uploader"], "alice")

    def test_restricted_cloud_type_stops_after_enough_rows(self):
        rows = [movie_row(553, 2020, title="凡人修仙传", movie_type="anime")]
        resources = [
            {"id": f"r{i}", "resource_type": "115" if i < 5 else "quark",
             "share_link": f"https://115.com/s/{i}"}
            for i in range(25)
        ]
        client = make_client({"凡人修仙传": rows})
        client.request_json.side_effect = None
        calls = []

        def request_json(method, url, params=None, **kwargs):
            calls.append((url, dict(params or {})))
            if url == "/api/read/v1/movies/":
                return {"status": "success", "results": rows}
            return {"status": "success", "resources": resources, "has_more": True}

        client.request_json.side_effect = request_json
        service = self.service(client)
        result = service.search(
            "凡人修仙传", [], "2020", "tv", 106449, None, None, 1,
            ["115"], limit=5, resource_list_mode=True,
        )
        self.assertEqual(len(result), 5)
        resource_calls = [
            item for item in calls if "/resources/" in item[0]
        ]
        self.assertEqual(len(resource_calls), 1)
        self.assertLessEqual(resource_calls[0][1]["page_size"], 50)

    def test_resource_without_title_uses_movie_title_and_resolution(self):
        rows = [movie_row(553, 2020, title="凡人修仙传", movie_type="anime")]
        resources = {
            553: [{
                "id": 500638, "resource_type": "115",
                "share_link": "https://115.com/s/xxx", "extraction_code": "abcd",
                "file_size": "3.27 GB", "resolution": "4k",
                "link_exposed": True, "link_hidden_reason": "",
            }]
        }
        service = self.service(make_client({"凡人修仙传": rows}, resources))
        result = service._load_search_context(
            "凡人修仙传", [], "2020", "tv", 106449, None, None, season=1,
        )
        self.assertEqual(result[0]["title"], "凡人修仙传 (2020) 4K")
        self.assertEqual(result[0]["resource_type"], "115")

    def test_invalid_share_link_does_not_abort_search(self):
        # 脏链接只按不可用处理，不能中断整次搜索。
        rows = [movie_row(866, 2011)]
        resources = {
            866: [
                {"id": "bad", "resource_type": "115", "share_link": "https://[bad/path"},
                resource_row("ok", "权力的游戏 第一季 115"),
            ]
        }
        service = self.service(make_client({"权力的游戏": rows}, resources))
        result = service._load_search_context(
            "权力的游戏", [], "2011", "tv", 1399, None, None, season=1,
        )
        by_id = {row["resource_id"]: row for row in result}
        self.assertFalse(by_id["bad"]["link_exposed"])
        self.assertTrue(by_id["ok"]["link_exposed"])
        self.assertEqual(len(result), 2)

    def test_masked_share_link_is_not_exposed(self):
        rows = [movie_row(866, 2011)]
        resources = {
            866: [{
                "id": "r2", "resource_type": "115",
                "share_link": "https://115.com/s/***",
                "description": "权力的游戏 第一季",
            }]
        }
        service = self.service(make_client({"权力的游戏": rows}, resources))
        result = service._load_search_context(
            "权力的游戏", [], "2011", "tv", 1399, None, None, season=1,
        )
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0]["link_exposed"])
        self.assertTrue(result[0]["link_hidden_reason"])


if __name__ == "__main__":
    unittest.main()
