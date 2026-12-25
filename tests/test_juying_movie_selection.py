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
        PREFIX, PREFIX + ".search", PREFIX + ".search.juying", PREFIX + ".utils",
        "app", "app.schemas", "app.schemas.types",
    )
}
deps.update({
    "app.log": module("app.log", logger=logger),
    PREFIX + ".search.types": module(
        PREFIX + ".search.types",
        RESOURCE_TYPE_ORDER=[],
        SUPPORTED_RESOURCE_TYPES=[],
        TYPE_HOSTS={},
        append_share_password=lambda value, *a, **k: value,
        resource_type_from_text=lambda value: "115",
        resource_type_from_url=lambda value: "115",
    ),
    PREFIX + ".search.juying.client": module(
        PREFIX + ".search.juying.client", JuyingClient=object, JuyingError=Exception,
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
        PREFIX + ".search.juying.resource", "search/juying/resource.py"
    ).JuyingResourceService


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
    client.username = "u"
    client.cache_namespace = ""

    def request_json(method, url, params=None, **kwargs):
        if url == "/api/app/movies/":
            query = str((params or {}).get("q"))
            return {"results": list(rows_by_query.get(query, []))}
        match = re.match(r"/api/app/movie/(\d+)/resources/", url)
        if match:
            return {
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

    def test_prefers_target_year_among_shared_tmdb(self):
        rows = [movie_row(53672, 2015), movie_row(866, 2011)]
        service = self.service(make_client({"1399": rows}))
        candidates = service._find_movie_candidates(
            "权力的游戏", [], "2011", "tv", 1399, None, None
        )
        self.assertEqual([item["id"] for item in candidates], [866, 53672])
        self.assertTrue(all(item["_identity_verified"] for item in candidates))

    def test_dirty_other_identifier_keeps_valid_entry(self):
        # 站点把 douban_id 存错，但 TMDB 与年份正确；旧逻辑会整条排除。
        rows = [movie_row(866, 2011, douban_id="999")]
        service = self.service(make_client({"1399": rows}))
        candidates = service._find_movie_candidates(
            "权力的游戏", [], "2011", "tv", 1399, "100", None
        )
        self.assertEqual([item["id"] for item in candidates], [866])

    def test_falls_back_to_next_entry_when_first_has_no_resources(self):
        rows = [movie_row(53672, 2011), movie_row(866, 2011)]
        resources = {866: [resource_row("r1", "权力的游戏 第一季 115")]}
        service = self.service(make_client({"1399": rows}, resources))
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
        service = self.service(make_client({"1399": rows}, resources))
        result = service._load_search_context(
            "权力的游戏", [], "2011", "tv", 1399, None, None, season=1,
        )
        self.assertEqual([row["resource_id"] for row in result], ["s1"])
        self.assertEqual(result[0]["source_url"], "https://example.com/movie/866")


if __name__ == "__main__":
    unittest.main()
