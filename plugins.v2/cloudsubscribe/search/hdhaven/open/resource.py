"""HDHaven OpenAPI 资源搜索、详情与解锁。"""

import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from app.log import logger

from ....utils.cache import (
    cached_resource_call,
    normalize_platform_cache_key,
)
from .errors import HDHavenOpenAPIError


class HDHavenOpenAPIResourceMixin:
    """资源列表、详情与解锁接口。"""

    _resource_cache: Any
    _detail_cache: Any
    _resource_locks: Tuple[threading.Lock, ...]
    _detail_locks: Tuple[threading.Lock, ...]
    _lock: Any
    _unlock_lock: Any
    _unlock_timestamps: List[float]
    _UNLOCK_WINDOW_SECONDS: float
    _UNLOCK_WINDOW_LIMIT: int

    def _request(
            self,
            method: str,
            path: str,
            params: Optional[Dict[str, Any]] = None,
            body: Optional[Dict[str, Any]] = None,
            with_user_token: bool = True,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def search_resources(
            self,
            tmdb_id: Any,
            media_type: str,
            *,
            page: int = 1,
            page_size: int = 50,
            force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """按 TMDB ID 查询站内资源列表，返回完整响应（含 data/meta）。"""
        normalized_type = str(media_type or "").strip().lower()
        if normalized_type not in {"movie", "tv"}:
            raise HDHavenOpenAPIError(
                f"不支持的媒体类型: {normalized_type}", code="INVALID_PARAMETER"
            )
        normalized_tmdb = str(tmdb_id or "").strip()
        if not normalized_tmdb.isdigit() or int(normalized_tmdb) <= 0:
            raise HDHavenOpenAPIError(
                f"无效的 TMDB ID: {normalized_tmdb}", code="INVALID_PARAMETER"
            )
        try:
            page_value = max(1, int(page or 1))
            page_size_value = max(1, min(int(page_size or 50), 50))
        except (TypeError, ValueError):
            page_value, page_size_value = 1, 50
        params = {
            "tmdb_id": normalized_tmdb,
            "type": normalized_type,
            "page": page_value,
            "page_size": page_size_value,
            "sort": "newest",
        }
        cache_key = normalize_platform_cache_key((
            normalized_type,
            normalized_tmdb,
            page_value,
            page_size_value,
        ))
        return cached_resource_call(
            self._resource_cache,
            cache_key,
            lambda: self._request("GET", "/resources", params=params),
            locks=self._resource_locks,
            access_lock=self._lock,
            force_refresh=force_refresh,
        )

    def get_resource(
            self, slug: str, force_refresh: bool = False
    ) -> Dict[str, Any]:
        """按 slug 查询资源详情，返回 data Resource。"""
        normalized_slug = str(slug or "").strip()
        if not normalized_slug:
            raise HDHavenOpenAPIError("资源 slug 不能为空", code="INVALID_PARAMETER")

        def loader() -> Dict[str, Any]:
            payload = self._request(
                "GET",
                f"/resources/{urllib.parse.quote(normalized_slug, safe='')}",
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                raise HDHavenOpenAPIError(
                    "HDHaven OpenAPI 资源详情缺少 data 字段",
                    code="OPENAPI_SCHEMA_CHANGED",
                )
            return data

        return cached_resource_call(
            self._detail_cache,
            normalized_slug,
            loader,
            locks=self._detail_locks,
            access_lock=self._lock,
            force_refresh=force_refresh,
        )

    def unlock_resource(
            self, slug: str, max_points: Optional[int] = None
    ) -> Dict[str, Any]:
        """解锁资源并返回分享地址、提取码与是否已拥有。"""
        normalized_slug = str(slug or "").strip()
        if not normalized_slug:
            raise HDHavenOpenAPIError("资源 slug 不能为空", code="INVALID_PARAMETER")
        if max_points is None:
            raise HDHavenOpenAPIError(
                "解锁资源必须显式提供 max_points", code="INVALID_PARAMETER"
            )
        try:
            limit = max(0, min(int(max_points), 1000000))
        except (TypeError, ValueError):
            raise HDHavenOpenAPIError(
                f"无效的 max_points: {max_points}", code="INVALID_PARAMETER"
            )
        self._wait_unlock_slot()
        payload = self._request(
            "POST",
            f"/resources/{urllib.parse.quote(normalized_slug, safe='')}/unlock",
            body={"max_points": limit},
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise HDHavenOpenAPIError(
                "HDHaven OpenAPI 解锁响应缺少 data 字段",
                code="OPENAPI_SCHEMA_CHANGED",
            )
        # is_unlocked / unlock_points 已变化，清空资源相关缓存
        with self._lock:
            self._detail_cache.delete(normalized_slug)
            self._resource_cache.clear()
        return data

    def _wait_unlock_slot(self) -> None:
        """按规范限制每分钟最多 10 次解锁请求。"""
        while True:
            with self._unlock_lock:
                now = time.monotonic()
                self._unlock_timestamps = [
                    stamp for stamp in self._unlock_timestamps
                    if now - stamp < self._UNLOCK_WINDOW_SECONDS
                ]
                if len(self._unlock_timestamps) < self._UNLOCK_WINDOW_LIMIT:
                    self._unlock_timestamps.append(now)
                    return
                wait_seconds = (
                    self._UNLOCK_WINDOW_SECONDS
                    - (now - self._unlock_timestamps[0])
                )
            wait_seconds = max(0.05, min(wait_seconds, 5.0))
            logger.debug(f"HDHaven OpenAPI 解锁达到每分钟上限，等待 {wait_seconds:.1f} 秒")
            time.sleep(wait_seconds)
