"""HDHaven 搜索、预览、风控与积分解锁服务编排器。"""

import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.log import logger
from app.schemas.types import MediaType
from app.utils.string import StringUtils

from .open import HDHavenOpenAPIClient, HDHavenOpenAPIError
from .web import (
    HDHavenClient,
    HDHavenResourceService,
    HDHavenWebError,
    normalize_share_url,
    parse_episode_range,
    preview_episodes_from_files,
    valid_share_url,
)
from ..budget import PointBudgetLedger
from ..types import (
    SUPPORTED_CLOUD_TYPES,
    normalize_resource_type,
    preview_item,
    resource_type_name,
)
from ...core import OwnerDelegator, SearchQuery, format_search_label
from ...core.media import tmdb_id_of
from ...utils.cache import create_platform_ttl_cache


class HDHavenSearchService(OwnerDelegator):
    """提供 HDHaven 搜索与转存服务。"""

    _HISTORY_KEY = "hdhaven_sub_points_history"

    def __init__(self, owner: Any):
        super().__init__(owner)
        mode = str(getattr(owner, "_hdhaven_query_mode", "api") or "api").strip().lower()
        mode = mode if mode in {"api", "web"} else "api"
        cache_identity = ":".join((
            mode,
            str(getattr(owner, "_hdhaven_username", "") or ""),
            str(getattr(owner, "_hdhaven_client_id", "") or ""),
            str(getattr(owner, "_hdhaven_access_token", "") or ""),
        ))
        unlocked_cache = create_platform_ttl_cache(
            "search:hdhaven_unlocked_urls",
            cache_identity,
            maxsize=256,
            ttl=30 * 60,
        )
        object.__setattr__(self, "_budget", PointBudgetLedger(
            self._HISTORY_KEY,
            int(getattr(owner, "_hdhaven_max_unlock_points", 50) or 50),
            int(getattr(owner, "_hdhaven_max_points_per_sub", 20) or 20),
            unlocked_cache=unlocked_cache,
        ))
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_unlock_operation_lock", threading.Lock())
        object.__setattr__(self, "_client", None)
        object.__setattr__(self, "_resource_service", None)
        object.__setattr__(self, "_openapi_client", None)

    @property
    def _query_mode(self) -> str:
        mode = str(getattr(self, "_hdhaven_query_mode", "api") or "api").strip().lower()
        return mode if mode in {"api", "web"} else "api"

    @property
    def available(self) -> bool:
        if self._query_mode == "api":
            return bool(
                str(getattr(self, "_hdhaven_api_key", "") or "").strip()
                and str(getattr(self, "_hdhaven_access_token", "") or "").strip()
            )
        return bool(
            str(getattr(self, "_hdhaven_username", "") or "").strip()
            and str(getattr(self, "_hdhaven_password", "") or "").strip()
        )

    @property
    def budget(self) -> PointBudgetLedger:
        return self._budget

    @staticmethod
    def _split_share_values(value: Any) -> List[str]:
        raw_values = (
            value if isinstance(value, (list, tuple, set)) else [value]
        )
        values: List[str] = []
        for raw in raw_values:
            text = str(raw or "").strip()
            if not text:
                continue
            values.extend(
                line.strip() for line in text.splitlines() if line.strip()
            )
        return values

    @classmethod
    def _valid_share_value(cls, value: Any, resource_type: str) -> bool:
        values = cls._split_share_values(value)
        expected = str(resource_type or "").strip().casefold()
        return bool(values) and all(
            valid_share_url(item, expected)
            for item in values
        )

    @staticmethod
    def _normalize_openapi_urls(
            raw_url: Any, resource_type: str, access_code: Any = ""
    ) -> Any:
        """规范化 OpenAPI 解锁返回的单个或多行分享链接。"""
        expected = str(resource_type or "").strip().casefold()
        lines = [
            line.strip() for line in str(raw_url or "").splitlines()
            if line.strip()
        ]
        if not lines:
            return ""
        normalized: List[str] = []
        for line in lines:
            candidate = normalize_share_url(line, expected, access_code)
            if candidate and candidate not in normalized:
                normalized.append(candidate)
        if not normalized:
            return ""
        return normalized[0] if len(normalized) == 1 else normalized

    @staticmethod
    def _update_timestamp(value: Any) -> float:
        text = str(value or "").strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).timestamp()
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @property
    def resource_types(self):
        types = set(self._resource_type_order_config)
        return frozenset(types)

    @property
    def cache_context(self) -> Dict[str, Any]:
        return {
            "version": 3,
            "mode": self._query_mode,
            "base_url": str(getattr(self, "_hdhaven_base_url", "") or ""),
            "magnet_enabled": bool(
                getattr(self, "_hdhaven_magnet_enabled", False)
            ) if self._query_mode == "web" else False,
            "resource_types": sorted(self.resource_types),
        }

    def _openapi_values(self):
        return (
            str(
                getattr(self, "_hdhaven_base_url", "https://hdhaven.com")
                or "https://hdhaven.com"
            ).strip().rstrip("/"),
            str(getattr(self, "_hdhaven_api_key", "") or "").strip(),
            str(getattr(self, "_hdhaven_client_id", "") or "").strip(),
            str(getattr(self, "_hdhaven_access_token", "") or "").strip(),
            self._search_proxy,
            float(getattr(self, "_hdhaven_request_interval", 2.0) or 2.0),
            int(getattr(self, "_hdhaven_timeout", 60) or 60),
        )

    def get_openapi_client(self) -> HDHavenOpenAPIClient:
        values = self._openapi_values()
        base_url, app_key, client_id, access_token, proxy, interval, timeout = values
        interval = max(1.0, min(float(interval or 2.0), 10.0))
        timeout = max(5, min(int(timeout or 30), 120))
        with self._lock:
            client = self._openapi_client
            if (
                    client is None
                    or client.base_url != base_url
                    or client.app_key != app_key
                    or client.client_id != client_id
                    or client.access_token != access_token
                    or client.proxy != proxy
                    or client.request_interval != interval
                    or client.timeout != timeout
            ):
                if client:
                    client.close()
                client = HDHavenOpenAPIClient(
                    app_key=app_key,
                    client_id=client_id,
                    access_token=access_token,
                    base_url=base_url,
                    proxy=proxy,
                    timeout=timeout,
                    request_interval=interval,
                )
                object.__setattr__(self, "_openapi_client", client)
            return client

    def _get_web_client(self) -> HDHavenClient:
        base_url = str(
            getattr(self, "_hdhaven_base_url", "https://hdhaven.com")
            or "https://hdhaven.com"
        ).strip().rstrip("/")
        username = str(getattr(self, "_hdhaven_username", "") or "").strip()
        password = str(getattr(self, "_hdhaven_password", "") or "").strip()
        proxy = self._search_proxy
        with self._lock:
            client = self._client
            if (
                    client is None
                    or client.base_url != base_url
                    or client.username != username
                    or client.password != password
                    or client.proxy != proxy
            ):
                if client:
                    client.close()
                client = HDHavenClient(
                    base_url=base_url,
                    username=username,
                    password=password,
                    proxy=proxy,
                    request_interval=float(
                        getattr(self, "_hdhaven_request_interval", 2.0) or 2.0
                    ),
                    **self.storage_hooks(),
                )
                object.__setattr__(self, "_client", client)
                object.__setattr__(self, "_resource_service", None)
            return client

    def get_client(self) -> Any:
        """返回当前查询模式复用的账户客户端。"""
        if self._query_mode == "api":
            return self.get_openapi_client()
        return self._get_web_client()

    def _get_resource_service(self) -> HDHavenResourceService:
        client = self._get_web_client()
        with self._lock:
            if self._resource_service is None or self._resource_service.client is not client:
                unlocks_limit = int(getattr(self, "_hdhaven_unlocks_per_minute", 5) or 5)
                object.__setattr__(self, "_resource_service", HDHavenResourceService(client, unlocks_limit))
            return self._resource_service

    def search(self, query: SearchQuery) -> Optional[List[Dict[str, Any]]]:
        """直达 TMDB 资源与磁力搜索。"""
        mediainfo = query.mediainfo
        media_type = query.media_type
        season = query.season
        subscribe = query.subscribe
        resource_list_mode = bool(getattr(query, "resource_list_mode", False))
        result_limit = getattr(query, "result_limit", None)

        tmdb_id = mediainfo.tmdb_id or tmdb_id_of(subscribe)
        search_prefix = f"[{format_search_label(mediainfo, media_type, season)}][HDHAVEN]"

        if not tmdb_id:
            logger.warning(f"{search_prefix} 缺少 TMDB ID，跳过直达查询")
            return []

        if not self.available:
            if self._query_mode == "api":
                logger.warning(
                    f"{search_prefix} 未配置 HDHaven OpenAPI 凭据（应用凭证和用户授权 Token）"
                )
            else:
                logger.warning(f"{search_prefix} 未配置 HDHaven 凭据（Token 或用户名密码）")
            return []

        type_str = "movie" if media_type == MediaType.MOVIE else "tv"
        target_episodes = list(getattr(query, "target_episodes", []) or [])
        if self._query_mode == "api":
            results = self._search_openapi(
                tmdb_id=int(tmdb_id),
                media_type=type_str,
                season=season,
                target_episodes=target_episodes,
                resource_list_mode=resource_list_mode,
                result_limit=result_limit,
                search_prefix=search_prefix,
            )
        else:
            results = self._search_web(
                tmdb_id=int(tmdb_id),
                media_type=type_str,
                resource_list_mode=resource_list_mode,
                search_prefix=search_prefix,
            )

        target_episode_air_dates = dict(getattr(query, "target_episode_air_dates", {}) or {})
        subscribe_id = getattr(subscribe, "id", None) if subscribe else None

        filtered_results = []
        for item in results or []:
            if not resource_list_mode and item.get("need_unlock") and not self._hdhaven_auto_unlock:
                continue
            if (
                    not resource_list_mode
                    and not item.get("url")
                    and not item.get("need_unlock")
                    and not item.get("need_access")
                    and not (item.get("is_unlocked") and item.get("resource_ref"))
            ):
                continue
            if (
                    not resource_list_mode
                    and type_str == "tv"
                    and target_episodes
                    and item.get("episode_range")
            ):
                available = parse_episode_range(
                    str(item.get("episode_range") or ""),
                    fallback_season=season,
                ).get(str(max(1, int(season or 1))), [])
                if available and not (set(target_episodes) & set(available)):
                    continue

            item["identity_verified"] = True
            item["search_label"] = search_prefix
            item["target_season"] = int(season) if season is not None else None
            item["target_episodes"] = target_episodes
            item["target_episode_air_dates"] = target_episode_air_dates
            item["subscribe_id"] = subscribe_id
            item["media_type"] = type_str
            if self._query_mode == "api":
                if item.get("episode_range") and not item.get("preview_episodes"):
                    parsed_episodes = parse_episode_range(
                        str(item.get("episode_range") or ""),
                        fallback_season=season,
                    )
                    if parsed_episodes:
                        item["preview_episodes"] = parsed_episodes
                item["preview_episodes_authoritative"] = False
            else:
                item["preview_episodes_authoritative"] = bool(
                    item.get("preview_episodes")
                )
            filtered_results.append(item)

        order_map = {
            str(value).strip().casefold(): index
            for index, value in enumerate(self._resource_type_order_config)
        }

        filtered_results.sort(key=lambda item: (
            order_map.get(str(item.get("resource_type") or "").casefold(), 999),
            0 if item.get("is_unlocked") or item.get("is_free") else 1,
            -self._update_timestamp(item.get("update_time")),
        ))

        limit = (
            max(1, int(result_limit or self._hdhaven_candidate_limit))
            if resource_list_mode
            else max(1, int(self._hdhaven_candidate_limit))
        )
        final_results = filtered_results[:limit]
        logger.debug(f"{search_prefix} 查询完成：共命中 {len(final_results)} 条资源（网盘+磁力）")
        return final_results

    def _search_web(
            self,
            tmdb_id: int,
            media_type: str,
            resource_list_mode: bool,
            search_prefix: str,
    ) -> Optional[List[Dict[str, Any]]]:
        """WebAPI 模式查询资源列表与原生磁力。"""
        if not self._hdhaven_username or not self._hdhaven_password:
            logger.warning(f"{search_prefix} WebAPI 需要配置用户名和密码")
            return []
        client = self._get_web_client()
        if client.cooldown_remaining > 0:
            message = (
                f"{search_prefix} HDHaven 处于风控保护中"
                f"（剩余 {client.cooldown_remaining:.0f}s），快速跳过"
            )
            if resource_list_mode:
                raise HDHavenWebError(message, code="rate_limited")
            logger.warning(message)
            return []

        # 资源列表模式：不按用户网盘偏好过滤，返回 HDHaven 上全部网盘资源
        # 订阅搜索模式：仅返回用户在网盘偏好中选择的类型
        pan_targets = None if resource_list_mode else [
            t for t in self.resource_types if t in SUPPORTED_CLOUD_TYPES
        ]
        query_magnets = bool(self._hdhaven_magnet_enabled and (
                resource_list_mode or "magnet" in self.resource_types
                or not self.resource_types
        ))
        if not resource_list_mode and not pan_targets and not query_magnets:
            logger.warning(
                f"{search_prefix} 网盘偏好中没有 HDHaven 可查询的网盘类型，"
                "且磁力搜索未开启，已跳过查询"
            )
            return []

        service = self._get_resource_service()
        results: List[Dict[str, Any]] = []
        try:
            if resource_list_mode or pan_targets:
                results.extend(service.get_pan_resources(
                    tmdb_id=int(tmdb_id),
                    media_type=media_type,
                    enabled_pan_types=pan_targets,
                ))

            if query_magnets:
                results.extend(service.get_magnets(
                    tmdb_id=int(tmdb_id),
                    media_type=media_type,
                ))
        except HDHavenWebError as error:
            if resource_list_mode:
                raise
            message = f"{search_prefix} HDHaven 查询失败：{error}"
            if getattr(error, "code", "") in {"rate_limited", "cancelled"}:
                logger.debug(message)
            else:
                logger.warning(message)
            return None
        return results

    def _openapi_candidate(
            self, resource: Dict[str, Any], media_type: str, tmdb_id: int
    ) -> Dict[str, Any]:
        std_pan = normalize_resource_type(resource.get("pan_type"))
        slug = str(resource.get("slug") or "").strip()
        orig_title = str(resource.get("title") or resource.get("media_title") or "").strip()
        remark = str(resource.get("remark") or "").strip()
        title = remark if (remark and len(remark) >= 6) else (orig_title or "HDHaven 资源")
        try:
            point_cost = max(0, int(resource.get("unlock_points") or 0))
        except (TypeError, ValueError):
            point_cost = 0
        is_unlocked = bool(resource.get("is_unlocked"))
        if is_unlocked:
            point_cost = 0
        is_free = is_unlocked or point_cost <= 0
        episode_range = str(resource.get("episode_range") or "").strip()
        size_str = str(resource.get("share_size") or "").strip()
        size_bytes = int(StringUtils.num_filesize(size_str) or 0) if size_str else 0
        raw_resolutions = resource.get("video_resolution") or []
        if isinstance(raw_resolutions, (list, tuple)):
            resolution = ", ".join(
                str(value).strip() for value in raw_resolutions if str(value or "").strip()
            )
        else:
            resolution = str(raw_resolutions or "").strip()
        user_obj = resource.get("user") if isinstance(resource.get("user"), dict) else {}

        desc_parts = [
            f"网盘: {std_pan}",
            f"积分: {point_cost}{' (免费)' if is_free else ''}",
        ]
        if episode_range:
            desc_parts.append(f"范围: {episode_range}")
        if resolution:
            desc_parts.append(f"清晰度: {resolution}")

        return {
            "url": "",
            "title": title,
            "description": " | ".join(desc_parts),
            "size": size_bytes,
            "size_str": size_str,
            "size_human": size_str or StringUtils.num_filesize(size_bytes),
            "resource_type": std_pan,
            "source": "hdhaven",
            "provider": "hdhaven",
            "uploader": str(user_obj.get("nickname") or ""),
            "resolution": resolution,
            "quality": "",
            "is_official": False,
            "update_time": str(
                resource.get("updated_at")
                or resource.get("created_at")
                or ""
            ),
            "slug": slug,
            "resource_ref": slug,
            "id": slug,
            "need_unlock": (not is_unlocked) and point_cost > 0,
            "need_access": point_cost <= 0,
            "unlock_points": point_cost,
            "is_unlocked": is_unlocked,
            "is_free": is_free,
            "can_preview": False,
            "supports_file_preview": False,
            "download_url": "",
            "episode_range": episode_range,
            "provider_data": {
                "slug": slug,
                "tmdb_id": tmdb_id,
                "media_type": media_type,
                "episode_range": episode_range,
            },
            "raw_item": resource,
        }

    def _search_openapi(
            self,
            tmdb_id: int,
            media_type: str,
            season: Optional[int],
            target_episodes: List[int],
            resource_list_mode: bool,
            result_limit: Optional[int],
            search_prefix: str,
    ) -> Optional[List[Dict[str, Any]]]:
        """OpenAPI 模式查询资源列表。"""
        client = self.get_openapi_client()
        if not client.is_ready:
            logger.warning(
                f"{search_prefix} OpenAPI 模式需要配置应用凭证并完成用户授权"
            )
            return []
        if client.cooldown_remaining > 0:
            message = (
                f"{search_prefix} HDHaven OpenAPI 处于冷却期"
                f"（剩余 {client.cooldown_remaining:.0f}s），快速跳过"
            )
            if resource_list_mode:
                raise HDHavenOpenAPIError(message, code="rate_limited")
            logger.warning(message)
            return []
        enabled_types = set(self.resource_types)
        if not resource_list_mode and not (enabled_types - {"magnet"}):
            logger.warning(
                f"{search_prefix} OpenAPI 模式不支持磁力，且网盘偏好为空，已跳过查询"
            )
            return []

        try:
            payload = client.search_resources(tmdb_id, media_type)
        except HDHavenOpenAPIError as error:
            if resource_list_mode:
                raise
            message = (
                f"{search_prefix} OpenAPI 查询失败："
                f"[{error.code}] {error.message} {error.description}"
            ).strip()
            if error.code in {"rate_limited", "cancelled"}:
                logger.debug(message)
            else:
                logger.warning(message)
            return None

        raw_list = [
            item for item in (payload.get("data") or [])
            if isinstance(item, dict)
        ] if isinstance(payload, dict) else []
        candidates: List[Dict[str, Any]] = []
        for resource in raw_list:
            std_pan = normalize_resource_type(resource.get("pan_type"))
            if not std_pan or std_pan in {"unknown", "magnet"}:
                continue
            if not resource_list_mode and std_pan not in enabled_types:
                continue
            candidate = self._openapi_candidate(resource, media_type, tmdb_id)
            if not candidate.get("resource_ref"):
                continue
            if (
                    not resource_list_mode
                    and media_type == "tv"
                    and target_episodes
                    and candidate.get("episode_range")
            ):
                available = parse_episode_range(
                    str(candidate.get("episode_range") or ""),
                    fallback_season=season,
                ).get(str(max(1, int(season or 1))), [])
                if available and not (set(target_episodes) & set(available)):
                    continue
            if (
                    not resource_list_mode
                    and candidate.get("need_unlock")
                    and not self._hdhaven_auto_unlock
            ):
                continue
            candidates.append(candidate)

        order_map = {
            str(value).strip().casefold(): index
            for index, value in enumerate(self._resource_type_order_config)
        }
        candidates.sort(key=lambda item: (
            order_map.get(str(item.get("resource_type") or "").casefold(), 999),
            0 if item.get("is_unlocked") or item.get("is_free") else 1,
            -self._update_timestamp(item.get("update_time")),
        ))
        limit = (
            max(1, int(result_limit or self._hdhaven_candidate_limit))
            if resource_list_mode
            else max(1, int(self._hdhaven_candidate_limit))
        )
        selected = candidates[:limit]
        logger.debug(
            f"{search_prefix} OpenAPI 渠道统计：站点资源={len(raw_list)}，"
            f"预筛={len(candidates)}，返回={len(selected)}"
        )
        return selected

    def preview(self, candidate: Any) -> Dict[str, Any]:
        resource = dict(candidate or {})
        slug = resource.get("resource_ref") or resource.get("slug") or resource.get("id")
        if not slug:
            return {"files": [], "file_count": 0}
        if self._query_mode == "api":
            return self._preview_openapi(resource, str(slug))
        service = self._get_resource_service()
        try:
            res = service.get_file_preview(str(slug))
            files = res.get("files") or []
            target_season = resource.get("target_season")
            if files and "preview_episodes" not in res:
                res["preview_episodes"] = preview_episodes_from_files(files, target_season)
            return res
        except HDHavenWebError as err:
            # 403 冷却期/风控时静默降级，由前端根据 episode_range 展示剧集覆盖信息
            if getattr(err, "code", "") in ("rate_limited", "cooldown"):
                logger.debug(f"HDHaven 处于冷却期，预览降级为元数据展示：slug={slug}，{err}")
                return {
                    "files": [],
                    "file_count": 0,
                    "cooldown_message": str(err),
                }
            raise

    def _preview_openapi(self, resource: Dict[str, Any], slug: str) -> Dict[str, Any]:
        """OpenAPI 不提供文件列表，按资源详情中的集数范围做元数据预览。"""
        target_season = resource.get("target_season")
        episode_range = str(resource.get("episode_range") or "").strip()
        try:
            data = self.get_openapi_client().get_resource(slug)
            episode_range = str(data.get("episode_range") or episode_range or "").strip()
            return {
                "title": str(data.get("title") or resource.get("title") or ""),
                "slug": str(data.get("slug") or slug),
                "is_unlocked": bool(data.get("is_unlocked") or resource.get("is_unlocked")),
                "files": [],
                "file_count": int(data.get("file_count") or 0),
                "message": "HDHaven OpenAPI 不提供文件列表预览",
                "preview_episodes": (
                    parse_episode_range(episode_range, fallback_season=target_season)
                    if episode_range else {}
                ),
            }
        except HDHavenOpenAPIError as err:
            if err.code in {"rate_limited", "cancelled"}:
                logger.debug(
                    f"HDHaven OpenAPI 处于冷却期，预览降级为元数据展示：slug={slug}，{err}"
                )
                return {
                    "files": [],
                    "file_count": 0,
                    "message": str(err),
                    "cooldown_message": str(err),
                    "preview_episodes": (
                        parse_episode_range(episode_range, fallback_season=target_season)
                        if episode_range else {}
                    ),
                }
            raise

    def preview_files(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """渠道自有预览：只读列出 HDHaven 文件列表，未解锁时降级为集数范围说明。"""
        payload = dict(payload or {})
        resource_ref = str(payload.get("resource_ref") or "").strip()
        resource_type = normalize_resource_type(payload.get("resource_type"))
        candidate = {
            "resource_ref": resource_ref,
            "slug": resource_ref,
            "id": resource_ref,
            "resource_type": resource_type,
            "unlock_points": int(payload.get("unlock_points") or 0),
            "is_unlocked": bool(payload.get("is_unlocked")),
            "episode_range": str(payload.get("episode_range") or ""),
            "raw_item": dict(payload.get("raw_item") or {}),
            "target_season": payload.get("target_season"),
            "target_episodes": payload.get("target_episodes"),
            "supports_file_preview": payload.get("supports_file_preview"),
            "provider_data": dict(payload.get("provider_data") or {}),
            "search_label": "测试只读预览",
        }
        preview = self.preview(candidate)
        files = [
            {**preview_item(item), "can_enter": False}
            for item in (preview.get("files") or [])
        ][:500]
        episode_range_str = str(payload.get("episode_range") or "").strip()
        api_mode = self._query_mode == "api"
        if files:
            message = f"只读预览到 {len(files)} 个文件，未执行解锁"
        elif api_mode:
            message = (
                f"OpenAPI 不提供文件列表预览，集数范围：{episode_range_str}"
                if episode_range_str else "OpenAPI 不提供文件列表预览"
            )
        elif episode_range_str:
            message = f"资源需先解锁才可预览文件，集数范围：{episode_range_str}"
        else:
            message = "资源需先解锁才可预览文件"
        fallback_validate_message = (
            f"集数范围：{episode_range_str}" if episode_range_str else (
                "OpenAPI 不提供文件列表预览" if api_mode else ""
            )
        )
        return {
            "success": True,
            "message": message,
            "data": {
                "items": files,
                "count": len(files),
                "provider_name": "HDHaven",
                "resource_type": resource_type,
                "resource_type_name": resource_type_name(resource_type, "HDHaven"),
                "share_url": "",
                "parent_id": "",
                "preview_episodes": preview.get("preview_episodes") or {},
                "covers_target": preview.get("covers_target"),
                "resource_validate_status": preview.get("resource_validate_status") or "",
                "resource_validate_message": preview.get("resource_validate_message")
                or fallback_validate_message,
            },
        }

    def unlock(self, candidate: Any, search_label: str = "") -> Any:
        resource = dict(candidate or {})
        slug = resource.get("resource_ref") or resource.get("slug") or resource.get("id")
        resource_type = resource.get("resource_type") or resource.get("pan_type", "")
        if not slug:
            return ""

        if resource_type == "magnet" or resource.get("source") == "magnet":
            return str(resource.get("url") or resource.get("download_url") or resource.get("link", "")).strip()

        target_season = resource.get("target_season")
        target_episodes = resource.get("target_episodes") or []
        media_type = resource.get("media_type") or "tv"
        is_unlocked = bool(resource.get("is_unlocked"))
        point_cost = int(resource.get("unlock_points") or resource.get("point_cost") or 0)
        if is_unlocked:
            # 已解锁资源只读取链接，不消耗积分。
            point_cost = 0
        if self._query_mode == "api" and point_cost > 0 and not self._hdhaven_auto_unlock:
            logger.debug(
                f"[{search_label or 'HDHAVEN'}] 已关闭积分解锁，跳过付费资源：slug={slug}"
            )
            return ""
        subscribe_id = resource.get("subscribe_id")
        episode_range = resource.get("episode_range") or ""
        raw_item = resource.get("raw_item") or {}

        cached_url = self._budget.cached_url(slug)
        if cached_url and self._valid_share_value(cached_url, resource_type):
            cached_values = self._split_share_values(cached_url)
            return cached_values[0] if len(cached_values) == 1 else cached_values
        if cached_url:
            self._budget.discard_cached_url(slug)

        status = self._budget.status(point_cost)
        if status is None:
            logger.warning(
                f"[{search_label or 'HDHAVEN'}] 解锁积分无效："
                f"{self._budget.format_snapshot(point_cost)}"
            )
            return ""
        if not status.task_allowed:
            logger.warning(
                f"[{search_label or 'HDHAVEN'}] 解锁积分预算不足："
                f"{self._budget.format_snapshot(point_cost)}"
            )
            return ""
        if not status.subscribe_allowed:
            logger.warning(
                f"[{search_label or 'HDHAVEN'}] 单订阅积分预算不足："
                f"{self._budget.format_snapshot(point_cost)}"
            )
            return ""

        if self._stop_requested():
            logger.info(f"[{search_label or 'HDHAVEN'}] 已停止任务，跳过积分解锁")
            return ""

        if not self._unlock_operation_lock.acquire(timeout=0.25):
            logger.debug(f"[{search_label or 'HDHAVEN'}] 已有解锁请求进行中，跳过重复请求：{slug}")
            return ""
        try:
            if self._query_mode == "api":
                return self._unlock_openapi(
                    slug=str(slug),
                    resource_type=str(resource_type or ""),
                    point_cost=point_cost,
                    search_label=search_label,
                    is_unlocked=is_unlocked,
                    target_season=target_season,
                    target_episodes=target_episodes,
                    media_type=media_type,
                    episode_range=episode_range,
                )
            return self._unlock_web(
                slug=str(slug),
                resource_type=str(resource_type or ""),
                point_cost=point_cost,
                search_label=search_label,
                target_season=target_season,
                target_episodes=target_episodes,
                media_type=media_type,
                subscribe_id=subscribe_id,
                episode_range=episode_range,
                raw_item=raw_item,
            )
        finally:
            self._unlock_operation_lock.release()

    def _unlock_web(
            self,
            slug: str,
            resource_type: str,
            point_cost: int,
            search_label: str,
            target_season: Any,
            target_episodes: Any,
            media_type: str,
            subscribe_id: Any,
            episode_range: str,
            raw_item: Dict[str, Any],
    ) -> str:
        service = self._get_resource_service()
        try:
            res = service.unlock_resource(
                slug=slug,
                resource_type=resource_type,
                target_season=target_season,
                target_episodes=target_episodes,
                media_type=media_type,
                point_cost=point_cost,
                budget=self._budget,
                subscribe_id=subscribe_id,
                episode_range=episode_range,
                raw_item=raw_item,
            )
        except HDHavenWebError as error:
            logger.warning(f"[{search_label or 'HDHAVEN'}] 解锁失败：{error}")
            return ""
        except Exception as error:
            logger.exception(f"[{search_label or 'HDHAVEN'}] 解锁异常：{error}")
            return ""

        raw_url = str(res.get("download_url") or res.get("url") or "").strip()
        code = str(res.get("share_code") or res.get("access_code") or "").strip()
        url = normalize_share_url(raw_url, resource_type, code) if raw_url else ""

        # 记录规范化后的最终链接，后续重复命中时直接使用且不重复扣点
        if url:
            self._budget.record_result(slug, url, 0)

        if res.get("is_unlocked") and point_cost > 0:
            try:
                account_info = self.get_account_info()
                new_points = account_info.get("points")
                if isinstance(new_points, dict):
                    new_points = new_points.get("available")
                if new_points is not None:
                    owner_obj = getattr(self, "_owner", None)
                    if owner_obj and hasattr(owner_obj, "update_search_account_points"):
                        owner_obj.update_search_account_points("hdhaven", int(new_points))
            except Exception as err:
                logger.debug(f"HDHaven 解锁后更新账号积分失败：{err}")

        if url and resource_type and not self._valid_share_value(url, resource_type):
            logger.warning(
                f"[{search_label or 'HDHAVEN'}] 解锁返回链接类型不匹配，已拒绝："
                f"type={resource_type}，url={url}"
            )
            self._budget.discard_cached_url(slug)
            return ""
        return url

    def _unlock_openapi(
            self,
            slug: str,
            resource_type: str,
            point_cost: int,
            search_label: str,
            is_unlocked: bool,
            target_season: Any,
            target_episodes: Any,
            media_type: str,
            episode_range: str,
    ) -> Any:
        search_prefix = f"[{search_label}][HDHAVEN]" if search_label else "[HDHAVEN]"
        if self._stop_requested():
            logger.info(f"{search_prefix} 已停止任务，跳过积分解锁")
            return ""
        client = self.get_openapi_client()
        if not client.is_ready:
            logger.warning(f"{search_prefix} OpenAPI 模式需要应用凭证和有效用户 Token 才能解锁")
            return ""

        if media_type == "tv" and target_episodes and episode_range:
            available = set(parse_episode_range(
                str(episode_range), fallback_season=target_season
            ).get(str(max(1, int(target_season or 1))), []))
            targets = set()
            for episode in target_episodes or []:
                try:
                    number = int(episode)
                except (TypeError, ValueError):
                    continue
                if number > 0:
                    targets.add(number)
            if targets and available and not (targets & available):
                logger.debug(
                    f"{search_prefix} OpenAPI 资源集数范围未覆盖当前缺集，跳过解锁：slug={slug}"
                )
                return ""

        max_points = 0 if is_unlocked or point_cost <= 0 else point_cost
        try:
            data = client.unlock_resource(slug, max_points=max_points)
        except HDHavenOpenAPIError as error:
            message = (
                f"{search_prefix} OpenAPI 解锁失败："
                f"[{error.code}] {error.message} {error.description}"
            ).strip()
            if error.code in {"rate_limited", "cancelled"}:
                logger.debug(message)
            else:
                logger.warning(message)
            return ""

        raw_url = str(data.get("url") or "").strip()
        access_code = str(data.get("access_code") or "").strip()
        already_owned = bool(data.get("already_owned"))
        url = self._normalize_openapi_urls(raw_url, resource_type, access_code)
        if not url:
            logger.warning(
                f"{search_prefix} OpenAPI 解锁未返回有效分享链接：slug={slug}"
            )
            return ""

        actual_points = 0 if already_owned or is_unlocked or point_cost <= 0 else point_cost
        cache_value = url if isinstance(url, str) else "\n".join(url)
        recorded_points, _, _ = self._budget.record_result(
            slug, cache_value, actual_points
        )
        if recorded_points > 0:
            remaining_task, remaining_subscribe = self._budget.remaining()
            logger.debug(
                f"{search_prefix} OpenAPI 成功解锁并记录 {recorded_points} 积分；"
                f"全局剩余 {remaining_task}，当前订阅剩余 {remaining_subscribe}"
            )
        else:
            logger.debug(
                f"{search_prefix} OpenAPI 已读取已拥有或零积分资源链接，未消耗积分"
            )

        points_left = data.get("points_left")
        if points_left is not None:
            try:
                owner_obj = getattr(self, "_owner", None)
                if owner_obj and hasattr(owner_obj, "update_search_account_points"):
                    owner_obj.update_search_account_points("hdhaven", int(points_left))
            except Exception as err:
                logger.debug(f"HDHaven OpenAPI 解锁后更新账号积分失败：{err}")
        return url

    def checkin(self, mode: str = "normal") -> Dict[str, Any]:
        client = self.get_client()
        return client.checkin(mode)

    def get_account_info(self) -> Dict[str, Any]:
        return self.get_client().get_account_info()

    def clear_cache(self) -> int:
        total = 0
        targets = (self._resource_service, self._openapi_client)
        for target in targets:
            if not target or not callable(getattr(target, "clear_cache", None)):
                continue
            result = target.clear_cache()
            total += (
                sum(int(value or 0) for value in result.values())
                if isinstance(result, dict) else int(result or 0)
            )
        return total

    def close(self) -> None:
        with self._lock:
            web_client = self._client
            object.__setattr__(self, "_client", None)
            object.__setattr__(self, "_resource_service", None)
            openapi_client = self._openapi_client
            object.__setattr__(self, "_openapi_client", None)
        if web_client:
            web_client.close()
        if openapi_client:
            openapi_client.close()
