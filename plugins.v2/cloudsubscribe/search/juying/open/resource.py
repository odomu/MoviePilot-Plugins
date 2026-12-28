"""聚影官方个人只读接口的资源搜索、缓存与链接组装。

接口依据：https://www.jying.top/api-developer-guide#personal-access
* ``GET /api/read/v1/movies/``：搜索 / 列表（每页最多 50 条，最多 20 页）
* ``GET /api/read/v1/movie/<id>/resources/``：有效资源（直接返回 share_link 与 extraction_code）
"""

import re
import threading
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

from app.log import logger

from .client import JuyingOpenAPIClient, JuyingOpenAPIError
from ...matching import (
    extract_season,
    extract_year,
    normalize_title,
    title_matches,
)
from ...types import (
    RESOURCE_TYPE_ORDER,
    SUPPORTED_RESOURCE_TYPES,
    TYPE_HOSTS,
    append_share_password,
    resource_type_from_text,
    resource_type_from_url,
)
from ....utils.cache import (
    create_platform_ttl_cache,
    normalize_platform_cache_key,
)


class JuyingOpenAPIResourceService:
    """使用官方个人只读接口查询资源，不管理登录会话。"""

    #: 官方限制：每页最多 50 条，最多浏览 20 页。
    _MOVIE_PAGE_SIZE = 50
    _RESOURCE_PAGE_SIZE = 50
    #: 控制单次搜索消耗的请求额度：资源最多翻 4 页（200 条）。
    _MAX_RESOURCE_PAGES = 4

    def __init__(self, client: JuyingOpenAPIClient):
        self._client = client
        self._lock = threading.RLock()
        cache_namespace = str(
            getattr(client, "cache_namespace", "") or ""
        ).strip()
        if not cache_namespace:
            cache_namespace = f"account:{getattr(client, 'base_url', '')}"
        cache_identity = cache_namespace
        self._search_cache = create_platform_ttl_cache(
            "juying:search", cache_identity, maxsize=128, ttl=15 * 60
        )
        self._resource_cache = create_platform_ttl_cache(
            "juying:resources", cache_identity, maxsize=1024, ttl=5 * 60
        )
        self._resource_context = create_platform_ttl_cache(
            "juying:resource_context", cache_identity,
            maxsize=1024, ttl=6 * 3600,
        )

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(str(value or "0").strip())
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _type_matches(value: object, media_type: str) -> bool:
        actual = str(value or "").strip().casefold()
        if media_type == "tv":
            return actual in {"tv", "anime", "variety", "doc"}
        return actual in {"movie", "anime", "doc"}

    @staticmethod
    def _row_title(row: Dict[str, Any]) -> str:
        return str(row.get("title") or row.get("name") or "").strip()

    def _select_movie(
            self, rows: Iterable[Dict[str, Any]], expected_titles: List[str],
            expected_year: str, media_type: str, tmdb_id: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        candidates = self._select_movie_candidates(
            rows, expected_titles, expected_year, media_type, tmdb_id,
        )
        return candidates[0] if candidates else None

    def _select_movie_candidates(
            self, rows: Iterable[Dict[str, Any]], expected_titles: List[str],
            expected_year: str, media_type: str, tmdb_id: Optional[int],
    ) -> List[Dict[str, Any]]:
        """按精确 TMDB、类型、片名与年份排序返回全部候选，供首选无资源时回退。"""
        scored = []
        for index, row in enumerate(rows):
            row_title = self._row_title(row)
            exact_tmdb = bool(
                tmdb_id and self._safe_int(row.get("tmdb_id")) == int(tmdb_id)
            )
            row_type = row.get("movie_type")
            if (
                    not exact_tmdb and row_type
                    and not self._type_matches(row_type, media_type)
            ):
                continue
            if not exact_tmdb and not title_matches(row_title, expected_titles):
                continue
            row_year = extract_year(row.get("release_year") or row.get("year"))
            # 精确 TMDB 命中时不做年份硬过滤，仅按年份排序降权，保留跨年条目作为回退。
            if not exact_tmdb:
                if media_type == "movie" and expected_year and row_year != expected_year:
                    continue
                if media_type == "tv" and expected_year and row_year and row_year != expected_year:
                    continue
            score = (1000 if exact_tmdb else 200) + (
                60 if row_year == expected_year else 0
            )
            scored.append(((score, -index), row, exact_tmdb))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {**row, "_identity_verified": exact_tmdb}
            for _, row, exact_tmdb in scored
        ]

    def _find_movie(
            self, title: str, alternative_titles: List[str], year: str,
            media_type: str, tmdb_id: Optional[object],
            douban_id: Optional[object], imdb_id: Optional[object]):
        candidates = self._find_movie_candidates(
            title, alternative_titles, year, media_type, tmdb_id, douban_id, imdb_id,
        )
        return candidates[0] if candidates else None

    def _search_movie_rows(self, query: str) -> List[Dict[str, Any]]:
        """调用官方只读搜索接口，返回影片列表行。"""
        payload = self._client.request_json(
            "GET",
            "/api/read/v1/movies/",
            params={
                "q": query,
                "page": 1,
                "page_size": self._MOVIE_PAGE_SIZE,
            },
        )
        rows = payload.get("results")
        if rows is None:
            rows = payload.get("movies")
        if not isinstance(rows, list):
            logger.debug(f"[JUYING] 搜索“{query}”响应缺少 results/movies 列表：{list(payload)}")
            return []
        rows = [row for row in rows if isinstance(row, dict)]
        logger.debug(f"[JUYING] 搜索“{query}”返回 {len(rows)} 条影片")
        return rows

    def _find_movie_candidates(
            self, title: str, alternative_titles: List[str], year: str,
            media_type: str, tmdb_id: Optional[object],
            douban_id: Optional[object], imdb_id: Optional[object],
    ) -> List[Dict[str, Any]]:
        """返回按可信度排序的站内候选；首选条目无资源时可继续尝试后续条目。"""
        del douban_id, imdb_id  # 官方只读搜索接口只接受关键词，编号仅用于本地排序
        titles = list(dict.fromkeys(
            str(value).strip() for value in [title, *alternative_titles]
            if str(value or "").strip()
        ))
        attempted = set()
        for query in titles:
            normalized = normalize_title(query)
            if not normalized or normalized in attempted:
                continue
            attempted.add(normalized)
            rows = self._search_movie_rows(query)
            candidates = self._select_movie_candidates(
                rows, titles, year, media_type, tmdb_id,
            )
            if candidates:
                logger.debug(
                    f"[JUYING] 关键词“{query}”命中 {len(candidates)} 个候选"
                )
                return candidates
        return []

    def _iter_resource_rows(self, movie_id: int, page_size: int):
        """逐页产出资源行，调用方可提前停止以减少请求。"""
        for page in range(1, self._MAX_RESOURCE_PAGES + 1):
            payload = self._client.request_json(
                "GET",
                f"/api/read/v1/movie/{movie_id}/resources/",
                params={"page": page, "page_size": page_size},
            )
            rows = payload.get("resources")
            if rows is None:
                rows = payload.get("results")
            if not isinstance(rows, list) or not rows:
                return
            for row in rows:
                if isinstance(row, dict):
                    yield row
            has_more = payload.get("has_more")
            if has_more is None:
                total_pages = self._safe_int(payload.get("total_pages"))
                if total_pages > 0:
                    has_more = page < total_pages
                else:
                    has_more = len(rows) >= page_size
            if not has_more:
                return

    @staticmethod
    def _resource_type(row: Dict[str, Any]) -> str:
        actual = resource_type_from_text(row.get("resource_type"))
        if actual:
            return actual
        marker = " ".join(
            str(row.get(key) or "").strip().casefold()
            for key in (
                "resource_type_display", "title", "description",
                "resource_description", "share_link", "raw_share_link",
                "share_link_with_code",
            )
            if str(row.get(key) or "").strip()
        )
        return resource_type_from_text(marker)

    @staticmethod
    def _resource_size(value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return 0
        return f"{text}GB" if re.fullmatch(r"\d+(?:\.\d+)?", text) else text

    @staticmethod
    def _usable_share_link(value: Any) -> str:
        """校验分享链接是否可直接使用（官方可能按站点策略隐藏或打码）。"""
        link = str(value or "").strip()
        if not link or "*" in link or " " in link:
            return ""
        try:
            parsed = urlparse(link)
            hostname = parsed.hostname
        except ValueError:
            # 站点可能出现方括号不匹配的脏链接，按不可用处理，不影响其他候选。
            return ""
        if parsed.scheme not in {"http", "https"} or not hostname:
            return ""
        return link

    def _load_search_context(self, title: str, alternative_titles: List[str], year: str,
                             media_type: str, tmdb_id: Optional[object],
                             douban_id: Optional[object], imdb_id: Optional[object],
                             season: Optional[int],
                             force: bool = False,
                             filter_season: bool = True,
                             allowed_types: Optional[Iterable[str]] = None,
                             limit: Optional[int] = None,
                             resource_list_mode: bool = False) -> List[Dict[str, Any]]:
        allowed = tuple(dict.fromkeys(
            str(value).strip().casefold() for value in (allowed_types or ())
            if str(value).strip()
        ))
        allowed_set = set(allowed)
        top_type = allowed[0] if allowed else ""
        limit_value = max(1, int(limit)) if limit else 0
        cache_key = (media_type, tmdb_id or 0, str(douban_id or ""),
                     str(imdb_id or "").casefold(), normalize_title(title),
                     tuple(normalize_title(item) for item in alternative_titles), year,
                     season or 0, bool(filter_season), allowed, limit_value,
                     bool(resource_list_mode))
        cache_key = normalize_platform_cache_key(cache_key)
        if not force:
            cached = self._search_cache.get(cache_key)
            if cached is not None:
                logger.debug(f"[JUYING] 资源搜索缓存命中，候选 {len(cached)} 个")
                return [dict(item) for item in cached]
        context = {"title": title, "alternative_titles": alternative_titles, "year": year,
                   "media_type": media_type, "tmdb_id": tmdb_id,
                   "douban_id": douban_id, "imdb_id": imdb_id, "season": season,
                   "filter_season": filter_season,
                   "allowed_types": list(allowed) if allowed else None,
                   "limit": limit_value or None,
                   "resource_list_mode": bool(resource_list_mode)}
        public_rows: List[Dict[str, Any]] = []
        for movie in self._find_movie_candidates(
                title, alternative_titles, year, media_type,
                tmdb_id, douban_id, imdb_id,
        ):
            movie_id = self._safe_int(movie.get("id"))
            if not movie_id:
                continue
            source_url = f"{self._client.base_url}/movie/{movie_id}"
            identity_verified = bool(movie.get("_identity_verified"))
            candidate_rows: List[Dict[str, Any]] = []
            top_count = 0
            page_size = max(20, min(50, (limit_value or 5) * 5))
            for row in self._iter_resource_rows(movie_id, page_size):
                resource_type = self._resource_type(row)
                resource_id = str(row.get("id") or "").strip()
                if not resource_type or not resource_id:
                    continue
                if allowed_set and resource_type not in allowed_set:
                    continue
                raw_title = str(
                    row.get("title") or row.get("description")
                    or row.get("resource_description") or ""
                ).strip()
                if not raw_title:
                    movie_title = self._row_title(movie)
                    movie_year = extract_year(
                        movie.get("release_year") or movie.get("year")
                    )
                    resolution = str(row.get("resolution") or "").strip()
                    raw_title = " ".join(
                        part for part in (
                            movie_title,
                            f"({movie_year})" if movie_year else "",
                            resolution.upper(),
                        ) if part
                    ) or str(row.get("resource_type_display") or "").strip()
                resource_title = raw_title or f"聚影资源 #{resource_id}"
                resource_season = extract_season(raw_title)
                if (filter_season and media_type == "tv" and season
                        and resource_season not in (None, season)):
                    continue
                self._resource_cache.set(resource_id, dict(row))
                self._resource_context.set(resource_id, dict(context))
                share_link = self._usable_share_link(row.get("share_link"))
                if allowed_set and not resource_list_mode and not share_link:
                    continue
                candidate_rows.append({
                    "resource_id": resource_id,
                    "title": resource_title,
                    "description": str(
                        row.get("description")
                        or row.get("resource_description") or ""
                    ).strip(),
                    "size": self._resource_size(row.get("file_size")),
                    "resource_type": resource_type,
                    "link_exposed": bool(share_link),
                    "link_hidden_reason": (
                        "" if share_link
                        else str(row.get("link_hidden_reason")
                                 or "聚影未返回可用的分享链接，可能已被站点策略隐藏")
                    ),
                    "update_time": str(
                        row.get("added_at") or row.get("created_at")
                        or row.get("updated_at") or ""
                    ),
                    "uploader": str(
                        row.get("added_by") or row.get("uploader") or ""
                    ),
                    "source_url": source_url,
                    "identity_verified": identity_verified,
                    "target_season": (
                        int(season)
                        if identity_verified and season else None
                    ),
                })
                if top_type and resource_type == top_type:
                    top_count += 1
                    if limit_value and top_count >= limit_value:
                        break
            if candidate_rows:
                public_rows = candidate_rows
                logger.debug(
                    f"[JUYING] 采用站内条目 {movie_id} 的 {len(candidate_rows)} 个资源"
                )
                break
        self._search_cache.set(
            cache_key, [dict(item) for item in public_rows]
        )
        return public_rows

    def _reload_resource(self, resource_id: str) -> Optional[Dict[str, Any]]:
        context = self._resource_context.get(resource_id)
        if not context:
            return None
        self._load_search_context(**context, force=True)
        cached = self._resource_cache.get(resource_id)
        return dict(cached) if isinstance(cached, dict) else None

    @staticmethod
    def _validate_target(resource_type: str, target: str) -> None:
        scheme = str(urlparse(target).scheme or "").casefold()
        if (
                resource_type not in SUPPORTED_RESOURCE_TYPES
                or resource_type_from_url(target) != resource_type
                or (resource_type in TYPE_HOSTS and scheme != "https")
        ):
            raise JuyingOpenAPIError("聚影返回的资源链接格式异常", "juying_invalid_link")

    @staticmethod
    def _append_access_code(resource_type: str, target: str, access_code: str) -> str:
        access_code = str(access_code or "").strip()
        if not access_code:
            return target
        if resource_type == "115" and not re.fullmatch(r"[A-Za-z0-9]{4}", access_code):
            # 115 提取码固定 4 位，其他取值一律不写入链接。
            return target
        return append_share_password(resource_type, target, access_code)

    def _resolve_resource(self, resource_id: str) -> Dict[str, Any]:
        raw = self._resource_cache.get(resource_id)
        if not isinstance(raw, dict):
            raw = self._reload_resource(resource_id)
        if not isinstance(raw, dict):
            raise JuyingOpenAPIError("聚影资源票据已失效，请重新搜索", "juying_ticket_expired")
        share_link = self._usable_share_link(
            raw.get("share_link") or raw.get("raw_share_link")
        )
        if not share_link:
            raise JuyingOpenAPIError(
                str(raw.get("link_hidden_reason")
                    or "聚影未返回可用的分享链接，可能已被站点策略隐藏"),
                "juying_link_hidden",
            )
        resource_type = (
            resource_type_from_url(share_link) or self._resource_type(raw)
        )
        self._validate_target(resource_type, share_link)
        access_code = str(
            raw.get("extraction_code") or raw.get("access_code") or ""
        ).strip()
        target = self._append_access_code(resource_type, share_link, access_code)
        return {
            "url": target,
            "resource_type": resource_type,
            "access_mode": str(raw.get("access_mode") or "read_api"),
            "expires_in": self._safe_int(raw.get("expires_in")),
        }

    def resolve_resource(self, resource_id: str) -> Dict[str, Any]:
        """按测试搜索返回的资源 ID 返回实际链接（官方只读接口直接下发 share_link）。"""
        with self._lock:
            return self._resolve_resource(str(resource_id or "").strip())

    def search(self, title: str, alternative_titles: Iterable[str], year: object,
               media_type: str, tmdb_id: Optional[object],
               douban_id: Optional[object], imdb_id: Optional[object],
               season: Optional[int],
               resource_type_order: Iterable[str], limit: int = 5,
               resource_list_mode: bool = False) -> List[Dict[str, Any]]:
        normalized_limit = max(1, min(int(limit or 5), 80))
        allowed_order = (
            list(RESOURCE_TYPE_ORDER)
            if resource_list_mode
            else list(dict.fromkeys(
                str(value).strip().casefold()
                for value in resource_type_order
                if str(value).strip().casefold() in SUPPORTED_RESOURCE_TYPES
            ))
        )
        if not allowed_order:
            return []
        alternatives = [str(value).strip() for value in alternative_titles if str(value or "").strip()]
        with self._lock:
            rows = self._load_search_context(str(title or "").strip(), alternatives,
                                             extract_year(year), "tv" if media_type == "tv" else "movie",
                                             tmdb_id, douban_id, imdb_id, season,
                                             filter_season=not resource_list_mode,
                                             allowed_types=allowed_order,
                                             limit=normalized_limit,
                                             resource_list_mode=resource_list_mode)
            order_map = {value: index for index, value in enumerate(allowed_order)}
            fallback_order = len(allowed_order)
            rows.sort(
                key=lambda item: order_map.get(
                    item["resource_type"], fallback_order
                )
            )
            rows = [
                row for row in rows
                if row["resource_type"] in allowed_order
                   and (resource_list_mode or row["link_exposed"])
            ][:normalized_limit]
            results = []
            for row in rows:
                if resource_list_mode:
                    results.append({
                        **{
                            key: value for key, value in row.items()
                            if key != "resource_id"
                        },
                        "url": "",
                        "source_url": row["source_url"],
                        "provider_data": {
                            "resource_id": row["resource_id"]
                        },
                    })
                    continue
                try:
                    resolved = self._resolve_resource(row["resource_id"])
                except JuyingOpenAPIError as error:
                    if error.code == "juying_rate_limited":
                        raise
                    logger.debug(
                        f"[JUYING] 资源 #{row['resource_id']} 获取失败：{error.code}"
                    )
                    continue
                if resolved["resource_type"] not in allowed_order:
                    continue
                results.append({**resolved, "title": row["title"],
                                "description": row["description"], "size": row["size"],
                                "update_time": row["update_time"], "uploader": row["uploader"],
                                "source_url": row["source_url"],
                                "identity_verified": bool(
                                    row.get("identity_verified")
                                ),
                                "target_season": row.get("target_season"),
                                "provider_data": {
                                    "resource_id": row["resource_id"]
                                }})
            return results

    def clear_cache(self) -> Dict[str, int]:
        with self._lock:
            counts = {
                "search": len(list(self._search_cache.items())),
                "resource": len(list(self._resource_cache.items())),
                "context": len(list(self._resource_context.items())),
            }
            self._search_cache.clear()
            self._resource_cache.clear()
            self._resource_context.clear()
            return counts