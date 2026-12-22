"""MoviePilot 平台规则适配与资源候选排名。"""

import hashlib
import json
import time
from importlib import import_module
from typing import Any, Dict, List, Optional

from app.log import logger
from app.schemas import MediaInfo, TorrentInfo
from app.utils.string import StringUtils

from ...core import OwnerDelegator
from ...search.matching import positive_ints


class PlatformRuleService(OwnerDelegator):
    """集中处理平台过滤规则与 CloudSubscribe 资源结构之间的适配。"""

    @staticmethod
    def _resource_filter_title(resource: Dict[str, Any]) -> str:
        """将搜索源的结构化发布信息还原为可识别的规则标题。"""
        video_info = resource.get("video_info") or {}
        language_values = []
        for value in (
                resource.get("languages"), resource.get("subtitle_languages")
        ):
            if isinstance(value, (list, tuple, set)):
                language_values.extend(value)
            elif value:
                language_values.append(value)
        fields = (
            resource.get("title"),
            resource.get("resolution"),
            resource.get("quality"),
            resource.get("source_type"),
            resource.get("codec"),
            resource.get("audio_codec"),
            resource.get("audio_channels"),
            resource.get("hdr_type"),
            video_info.get("hdr") if isinstance(video_info, dict) else "",
            resource.get("release_group"),
            " ".join(str(value) for value in language_values if str(value).strip()),
            resource.get("subtitle"),
            resource.get("description"),
        )
        return " ".join(dict.fromkeys(
            str(value).strip() for value in fields if str(value or "").strip()
        ))

    @staticmethod
    def _file_filter_title(item: Any, index: int) -> str:
        """保留父目录中的版本信息，供平台规则识别清晰度、来源和编码。"""
        value = (
                item.get("_relative_path")
                or item.get("cloud_path")
                or item.get("name")
                or f"file-{index}"
        )
        title = str(value).replace("\\", " ").replace("/", " ").strip()
        file_name = str(item.get("name") or "").strip()
        if file_name and file_name not in title:
            title = f"{title} {file_name}".strip()
        return title

    @staticmethod
    def _resolve_subscribe_chain() -> Any:
        """解析订阅链：v2 走包根，v3 同时兼容查询模块的独立入口。"""
        for module_name, attr_name in (
                ("app.chain.subscribe", "SubscribeChain"),
                ("app.chain.subscribe.query", "SubscribeQueryChain"),
        ):
            try:
                module = import_module(module_name)
            except ImportError:
                continue
            chain = getattr(module, attr_name, None)
            if chain is not None:
                return chain
        return None

    @staticmethod
    def _safe_subscribe_params(subscribe: Any) -> Optional[Dict[str, Any]]:
        """安全读取订阅参数，同时兼容 MoviePilot v2 与 v3 契约。"""
        if not subscribe:
            return None
        SubscribeChain = PlatformRuleService._resolve_subscribe_chain()
        if not SubscribeChain:
            return None

        # 补充所有可能字段的默认值，防止 v3 dot-access 触发 AttributeError
        for attr in (
            "quality", "resolution", "effect", "include", "exclude",
            "audio_quality", "audio_format", "min_bitrate", "min_bit_depth",
            "min_sample_rate", "filter_groups", "sites", "custom_words",
        ):
            if not hasattr(subscribe, attr):
                try:
                    setattr(subscribe, attr, None)
                except Exception:
                    pass

        # 优先类方法/静态方法（v3）
        get_params = getattr(SubscribeChain, "get_params", None)
        if callable(get_params):
            try:
                return get_params(subscribe)
            except TypeError:
                try:
                    chain = SubscribeChain() if callable(SubscribeChain) else None
                    if chain and hasattr(chain, "get_params"):
                        return chain.get_params(subscribe)
                except Exception:
                    pass
            except Exception as err:
                logger.debug(f"SubscribeChain.get_params 读取失败：{err}")
                return None

        # 备选实例化调用（v2）
        try:
            chain = SubscribeChain() if callable(SubscribeChain) else None
            if chain and hasattr(chain, "get_params") and callable(chain.get_params):
                return chain.get_params(subscribe)
        except Exception:
            pass

        return None

    def _filter_by_platform_rules(
            self,
            resources: List[Dict],
            mediainfo: MediaInfo,
            subscribe: Any = None,
            season: Optional[int] = None,
            target_episodes: Optional[List[int]] = None,
            prefiltered: bool = False,
    ) -> List[Dict]:
        """使用平台规则组筛选并按平台优先级排序。"""
        if not resources:
            return []
        if not prefiltered:
            resources = self._prefilter_resource_order(
                resources, season=season, target_episodes=target_episodes
            )
        try:
            try:
                from app.application.torrent.download import TorrentHelper
            except ImportError:
                try:
                    from app.helper.torrent import TorrentHelper
                except ImportError:
                    TorrentHelper = None

            rule_groups = self._platform_rule_groups(subscribe)
            filter_params = self._safe_subscribe_params(subscribe)
            torrent_helper = TorrentHelper() if TorrentHelper else None

            torrents = []
            resource_by_url = {}
            for index, resource in enumerate(resources):
                title = self._resource_filter_title(resource)
                page_url = f"https://cloudsubscribe.invalid/resource/{index}"
                torrent_info = TorrentInfo(
                    title=title or f"resource-{index}",
                    downloadvolumefactor=0,
                    description=str(resource.get("description") or ""),
                    page_url=page_url,
                    size=max(
                        0,
                        int(StringUtils.num_filesize(resource.get("size")) or 0),
                    ),
                    labels=[],
                )
                if filter_params and torrent_helper and not torrent_helper.filter_torrent(
                        torrent_info=torrent_info, filter_params=filter_params
                ):
                    logger.debug(
                        f"[平台过滤] 资源未通过订阅卡片规则过滤：{torrent_info.title}"
                    )
                    continue

                torrents.append(torrent_info)
                resource_by_url[page_url] = resource

            if not torrents:
                return []

            if not rule_groups:
                return [resource_by_url[t.page_url] for t in torrents if t.page_url in resource_by_url]

            matched = self.filter_torrents_by_rules(
                rule_groups=rule_groups,
                torrent_list=torrents,
                mediainfo=mediainfo,
                preview=True,
            ) or []
            filtered = []
            for item in matched:
                resource = resource_by_url.get(getattr(item, "page_url", None))
                if resource is None:
                    continue
                resource = dict(resource)
                resource["platform_priority"] = int(
                    getattr(item, "pri_order", 0) or 0
                )
                filtered.append(resource)
            targets = positive_ints(target_episodes)
            filtered.sort(
                key=lambda resource: self._resource_sort_key(
                    resource, season, targets
                )
            )
            logger.debug(
                f"平台优先级规则组筛选资源：{len(resources)} -> {len(filtered)}，"
                f"规则组：{rule_groups}"
            )
            return filtered
        except Exception as error:
            logger.warning(
                f"平台优先级规则组筛选异常，降级使用原始候选：{error}"
            )
            return resources

    def _platform_rule_groups(self, subscribe: Any = None) -> List[str]:
        """读取订阅指定规则组，否则使用对应的全局规则组。"""
        from app.db.systemconfig_oper import SystemConfigOper
        from app.schemas.types import SystemConfigKey

        raw_groups = getattr(subscribe, "filter_groups", None)
        if raw_groups and not hasattr(raw_groups, "_mock_return_value"):
            return list(raw_groups)
        # 全局规则组在一次搜索内被每个搜索源各读一次，短 TTL 缓存避免重复读库。
        cache = self.__dict__.get("_platform_rule_groups_cache")
        if cache is None:
            cache = {}
            object.__setattr__(self, "_platform_rule_groups_cache", cache)
        config_key = (
            SystemConfigKey.BestVersionFilterRuleGroups
            if self._is_cloud_upgrade_subscribe(subscribe)
            else SystemConfigKey.SubscribeFilterRuleGroups
        )
        cached = cache.get(config_key)
        now = time.monotonic()
        if cached and now - cached[0] < 5.0:
            return list(cached[1])
        groups: List[str] = []
        try:
            val = SystemConfigOper().get(config_key)
            if val and not hasattr(val, "_mock_return_value"):
                groups = list(val)
        except Exception:
            pass
        if not groups:
            # MoviePilot 未选择订阅/洗版规则组时，评分会全部为 0，
            # 回退到“用户规则组”，由规则库按媒体类型与分类自动筛选。
            try:
                user_groups = SystemConfigOper().get(
                    SystemConfigKey.UserFilterRuleGroups
                ) or []
                groups = [
                    str(group.get("name"))
                    for group in user_groups
                    if isinstance(group, dict) and group.get("name")
                ]
                if groups:
                    logger.debug(
                        f"未配置 {config_key}，回退使用用户规则组："
                        f"{','.join(groups)}"
                    )
            except Exception:
                pass
        if not groups:
            warned = self.__dict__.setdefault("_platform_rule_warned", set())
            if config_key not in warned:
                warned.add(config_key)
                logger.warning(
                    "未配置订阅/洗版规则组，所有候选评分将为 0，"
                    "洗版只能按文件大小判断；请在 MoviePilot 设置中选择规则组"
                )
        cache[config_key] = (now, groups)
        return list(groups)

    def rank_file_candidates(
            self,
            files: List[Any],
            mediainfo: MediaInfo,
            subscribe: Any = None,
    ) -> List[tuple]:
        """使用规则组筛选实际文件并返回 ``(文件, pri_order)``。"""
        candidates = [item for item in files or [] if item]
        if not candidates:
            return []
        rule_groups = self._platform_rule_groups(subscribe)
        if not rule_groups:
            return sorted(
                ((item, 0) for item in candidates),
                key=lambda pair: max(
                    0, int(StringUtils.num_filesize(pair[0].get("size")) or 0)
                ),
                reverse=True,
            )

        try:
            from app.application.torrent.download import TorrentHelper
        except ImportError:
            try:
                from app.helper.torrent import TorrentHelper
            except ImportError:
                TorrentHelper = None

        torrents = []
        by_url = {}
        size_by_url = {}
        filter_params = self._safe_subscribe_params(subscribe)
        torrent_helper = TorrentHelper() if TorrentHelper else None

        for index, item in enumerate(candidates):
            page_url = f"https://cloudsubscribe.invalid/file/{index}"
            size_bytes = max(
                0, int(StringUtils.num_filesize(item.get("size")) or 0)
            )
            torrent_info = TorrentInfo(
                title=self._file_filter_title(item, index),
                downloadvolumefactor=0,
                description="",
                page_url=page_url,
                size=size_bytes,
                labels=[],
            )
            if filter_params and torrent_helper and not torrent_helper.filter_torrent(
                    torrent_info=torrent_info, filter_params=filter_params
            ):
                continue

            torrents.append(torrent_info)
            by_url[page_url] = item
            size_by_url[page_url] = size_bytes
        try:
            matched = self.filter_torrents_by_rules(
                rule_groups=rule_groups,
                torrent_list=torrents,
                mediainfo=mediainfo,
                preview=all(item.get("_resource_preview") for item in candidates),
            )
        except Exception as error:
            logger.error(f"平台优先级规则匹配文件失败：{error}")
            return []
        ranked = [
            (
                by_url[item.page_url],
                int(item.pri_order or 0),
                size_by_url[item.page_url],
            )
            for item in matched or []
            if getattr(item, "page_url", None) in by_url
        ]
        ranked.sort(key=lambda item: (item[1], item[2]), reverse=True)
        return [(item, priority) for item, priority, _ in ranked]

    def select_file_candidate(
            self,
            files: List[Any],
            mediainfo: MediaInfo,
            subscribe: Any = None,
    ) -> tuple:
        ranked = self.rank_file_candidates(files, mediainfo, subscribe)
        return ranked[0] if ranked else (None, 0)

    def filter_torrents_by_rules(
            self,
            rule_groups: List[str],
            torrent_list: List[Any],
            mediainfo: MediaInfo,
            preview: bool = False,
    ) -> List[Any]:
        """复用 MoviePilot 过滤模块，避免每次搜索或评分重复加载规则集。"""
        with self._platform_filter_lock:
            signature = self._platform_rules_signature()
            if (
                    self._platform_filter_module is None
                    or signature != self._platform_filter_signature
            ):
                from app.modules.filter import FilterModule

                self._platform_filter_module = FilterModule()
                from copy import copy

                self._platform_filter_module.init_module()
                # 资源卡片可能标整季大小，单文件规则留到文件列表阶段执行。
                preview_module = copy(self._platform_filter_module)
                preview_module.rule_set = {
                    key: {**rule, "size_range": None} if rule.get("size_range") else rule
                    for key, rule in self._platform_filter_module.rule_set.items()
                }
                self._platform_preview_module = preview_module
                self._platform_filter_signature = signature
                logger.debug("MoviePilot平台过滤规则已同步到 CloudSubscribe")
            module = self._platform_preview_module if preview else self._platform_filter_module
            return module.filter_torrents(
                rule_groups=rule_groups,
                torrent_list=torrent_list,
                mediainfo=mediainfo,
            ) or []

    def _platform_rules_signature(self) -> str:
        """检测平台规则配置变化，避免长期复用已经过期的 FilterModule。"""
        cached = self._platform_filter_signature_cache.get("signature")
        if cached:
            return str(cached)
        from app.db.systemconfig_oper import SystemConfigOper
        from app.schemas.types import SystemConfigKey

        oper = SystemConfigOper()
        payload = {
            "groups": oper.get(SystemConfigKey.UserFilterRuleGroups) or [],
            "rules": oper.get(SystemConfigKey.CustomFilterRules) or [],
        }
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        signature = hashlib.sha1(serialized.encode("utf-8")).hexdigest()
        self._platform_filter_signature_cache.set("signature", signature)
        return signature
