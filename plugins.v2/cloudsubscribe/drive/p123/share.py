"""123 分享访问与转存能力。"""

from __future__ import annotations

import re
from threading import RLock
from typing import Any, ClassVar, Dict, Iterable, List, Mapping, Optional, Set
from urllib.parse import parse_qs, urlsplit

import requests

from app.log import logger

from .client import is_success
from .files import cloud_file
from ..common import iter_transfer_batches, safe_int, should_skip_season_dir
from ...core.cloud import ShareLinkStatus


class P123ShareService:
    """枚举分享树并将选中文件转存到账户。"""

    def __init__(self, client: Any, files: Any):
        self.client = client
        self._files = files
        self.page_size = files.page_size
        self._share_items: Dict[str, Dict[str, Dict[str, Any]]] = {}

    _DEFAULT_SHARE_DOMAINS = (
        "123pan.com", "123pan.cn", "123684.com", "123685.com",
        "123865.com", "123912.com", "123592.com",
    )
    _domain_cache: ClassVar[Optional[Set[str]]] = None
    _domain_lock: ClassVar[RLock] = RLock()

    @classmethod
    def _share_domains(cls) -> Set[str]:
        if cls._domain_cache is not None:
            return cls._domain_cache
        with cls._domain_lock:
            if cls._domain_cache is not None:
                return cls._domain_cache
            domains = set(cls._DEFAULT_SHARE_DOMAINS)
            try:
                response = requests.get(
                    "https://user.123pan.cn/api/dydomain",
                    headers={
                        "referer": "https://user.123pan.cn/",
                        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    },
                    timeout=10,
                )
                response.raise_for_status()
                data = response.json().get("data") or {}
                domains.update(
                    str(value).strip().lower().removeprefix("www.")
                    for value in (data.get("shareDomains") or [])
                    if str(value).strip()
                )
            except Exception as error:
                logger.debug(f"读取123分享域名失败：{error}")
            cls._domain_cache = domains
            return domains

    def extract_share_info(self, share_url: str) -> Dict[str, Any]:
        value = str(share_url or "").strip()
        if not value:
            return {}
        share_key = ""
        direct = re.search(r"123://share/([\w-]+)", value, re.I)
        if direct:
            share_key = direct.group(1)
        else:
            try:
                parsed = urlsplit(value)
                host = str(parsed.hostname or "").lower().removeprefix("www.")
                path_match = re.search(r"/(?:s|123pan)/([\w-]+)", parsed.path)
                domains = self._share_domains()
                if path_match and (
                        host in domains
                        or any(host.endswith(f".{domain}") for domain in domains)
                ):
                    share_key = path_match.group(1)
            except ValueError:
                pass
        if not share_key:
            match = re.search(
                r"(?:https?://(?:[^/]*\.)?"
                r"(?:123pan\.(?:com|cn)|123684\.com|123685\.com|123865\.com|"
                r"123912\.com|123592\.com)/(?:s|123pan)/"
                r"|123://share/)([\w-]+)",
                value,
                re.I,
            )
            if not match:
                return {}
            share_key = match.group(1)
        password = ""
        try:
            query = parse_qs(urlsplit(value).query)
            password = str((query.get("pwd") or query.get("code") or [""])[0]).strip()
        except ValueError:
            pass
        if not password:
            code_match = re.search(
                r"(?:提取码|密码|pwd|code)\s*[：:=]?\s*([^\s&#]+)", value, re.I
            )
            password = code_match.group(1) if code_match else ""
        return {
            "share_code": share_key,
            "receive_code": password,
            "share_key": share_key,
            "share_pwd": password,
        }

    @staticmethod
    def _cache_key(info: Mapping[str, Any]) -> str:
        return f"{info.get('share_key', '')}|{info.get('share_pwd', '')}"

    def _list_share(
            self, share_key: str, share_pwd: str, parent_id: int, page: int
    ) -> dict:
        return self.client.request(
            "share/get", method="GET",
            params={
                "limit": 100,
                "next": 0,
                "orderBy": "file_name",
                "orderDirection": "asc",
                "Page": int(page),
                "parentFileId": int(parent_id or 0),
                "ShareKey": str(share_key),
                "SharePwd": str(share_pwd or ""),
            },
        )

    def _transfer_share(
            self, share_key: str, share_pwd: str, file_list: List[dict],
            parent_id: int,
    ) -> dict:
        normalized = [{
            "drive_id": 0,
            "file_id": item.get("file_id") or item.get("id"),
            "file_name": item.get("file_name") or item.get("name"),
            "etag": item.get("etag") or item.get("md5") or "",
            "size": int(item.get("size") or 0),
            "type": int(item.get("type") or 0),
            "parent_file_id": int(parent_id or 0),
            "s3_key_flag": item.get("s3_key_flag") or "",
        } for item in file_list]
        return self.client.request(
            "file/copy/async", method="POST",
            json={
                "share_key": str(share_key),
                "share_pwd": str(share_pwd or ""),
                "current_level": 1,
                "event": "transfer",
                "file_list": normalized,
            },
        )

    def _iterate_share_directory(
            self, share_key: str, share_pwd: str, parent_id: int = 0
    ) -> List[dict]:
        """获取单个分享目录下的所有文件/目录。"""
        page = 1
        items = []
        while True:
            resp = self._list_share(share_key, share_pwd, parent_id, page)
            data = resp.get("data") or {}
            info_list = data.get("InfoList") or data.get("infoList") or []
            if not info_list:
                break
            for raw in info_list:
                is_dir = safe_int(raw.get("Type") or raw.get("type")) == 1
                item = {
                    "id": str(raw.get("FileId") or raw.get("fileId") or ""),
                    "name": str(raw.get("FileName") or raw.get("fileName") or ""),
                    "is_dir": is_dir,
                    "size": 0 if is_dir else safe_int(raw.get("Size") or raw.get("size")),
                    "md5": str(raw.get("Etag") or raw.get("etag") or ""),
                    "s3keyflag": str(raw.get("S3KeyFlag") or raw.get("s3KeyFlag") or ""),
                    "raw": raw,
                    "total_siblings": safe_int(data.get("Total") or len(info_list)),
                }
                items.append(item)
            next_val = str(data.get("Next") or data.get("next") or "-1").strip()
            if next_val == "-1" or len(info_list) == 0:
                break
            page += 1
        return items

    def _iterate_share(
            self, info: Mapping[str, Any], max_depth: int = -1,
            target_season: Any = None,
    ):
        share_key = str(info.get("share_key") or "")
        share_pwd = str(info.get("share_pwd") or "")
        stack = [(0, 0, "")]
        while stack:
            parent_id, depth, parent_path = stack.pop()
            items = self.client.rate_limiter.call(
                lambda p=parent_id: self._iterate_share_directory(share_key, share_pwd, p)
            )
            for item in items:
                if parent_path:
                    item["parent_path"] = parent_path
                    item["relative_path"] = f"{parent_path}/{item.get('name')}"
                yield item
                if item.get("is_dir") and (max_depth < 0 or depth + 1 < max_depth):
                    dir_name = str(item.get("name") or "").strip()
                    if target_season is not None and should_skip_season_dir(dir_name, target_season):
                        continue
                    sub_parent = (
                        f"{parent_path}/{dir_name}".strip("/")
                        if parent_path else dir_name
                    )
                    stack.append((int(item["id"]), depth + 1, sub_parent))

    def check_share_status(self, share_url: str) -> ShareLinkStatus:
        status = ShareLinkStatus()
        info = self.extract_share_info(share_url)
        if not info:
            status.error_message = "无效的 123 分享链接"
            return status
        try:
            first = next(self._iterate_share(info, max_depth=1), None)
            status.is_valid = True
            status.file_count = int((first or {}).get("total_siblings") or bool(first))
        except Exception as error:
            message = str(error)
            status.error_message = message or "123 分享不可用"
            lowered = message.lower()
            status.is_expired = "过期" in message or "expired" in lowered
            status.is_cancelled = "取消" in message or "cancel" in lowered
            status.is_deleted = "删除" in message or "不存在" in message
        return status

    def list_share_files(self, share_url: str, **kwargs: Any) -> list:
        info = self.extract_share_info(share_url)
        if not info:
            return []
        max_depth = int(kwargs.get("max_depth", -1) or -1)
        target_season = kwargs.get("target_season")
        cache_key = self._cache_key(info)
        cached: Dict[str, Dict[str, Any]] = {}
        files = []
        try:
            for item in self._iterate_share(
                    info, max_depth=max_depth, target_season=target_season
            ):
                if not item or item.get("is_dir"):
                    continue
                file_id = str(item.get("id") or "")
                if not file_id:
                    continue
                raw = item.get("raw")
                cached[file_id] = {
                    "item": dict(item),
                    "raw": dict(raw) if isinstance(raw, Mapping) else {},
                }
                file_dict = dict(item)
                if item.get("parent_path"):
                    file_dict["parent_path"] = item["parent_path"]
                    file_dict["relative_path"] = (
                            item.get("relative_path")
                            or f"{item['parent_path']}/{item.get('name')}"
                    )
                files.append(file_dict)
            self._share_items[cache_key] = cached
            return files
        except Exception as error:
            logger.warning(f"读取123分享文件失败：{error}")
            return []

    def list_share_directory(
            self, share_url: str, parent_id: str = ""
    ) -> list:
        """列出分享中的当前目录。"""
        info = self.extract_share_info(share_url)
        if not info:
            raise ValueError("无效的 123 分享链接")
        directory_id = int(parent_id or 0)
        rows = self.client.rate_limiter.call(
            lambda: self._iterate_share_directory(
                str(info.get("share_key") or ""),
                str(info.get("share_pwd") or ""),
                directory_id,
            )
        )
        result = []
        for raw in rows:
            item = cloud_file(raw)
            if item:
                result.append(dict(item))
        return result

    def _resolve_items(
            self, share_url: str, file_ids: Iterable[str]
    ) -> tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
        info = self.extract_share_info(share_url)
        if not info:
            return {}, {}
        cache_key = self._cache_key(info)
        requested = {str(value) for value in file_ids}
        cached = self._share_items.get(cache_key, {})
        if not requested.issubset(cached):
            self.list_share_files(share_url)
            cached = self._share_items.get(cache_key, {})
        return info, {file_id: cached[file_id] for file_id in requested if file_id in cached}

    def _copy(self, share_url: str, file_ids: list, save_path: str) -> bool:
        info, items = self._resolve_items(share_url, file_ids)
        if not info or len(items) != len({str(value) for value in file_ids}):
            return False
        lookup = self._files.resolve_directory(save_path, create=True)
        if not lookup.checked or lookup.directory_id is None:
            return False
        file_list = []
        for file_id in file_ids:
            entry = items[str(file_id)]
            normalized = entry.get("item") or {}
            raw = entry.get("raw") or {}
            file_list.append({
                "file_id": normalized.get("id") or raw.get("FileId"),
                "file_name": normalized.get("name") or raw.get("FileName"),
                "etag": normalized.get("md5") or raw.get("Etag") or "",
                "size": normalized.get("size") or raw.get("Size") or 0,
                "type": raw.get("Type", 0),
                "s3_key_flag": normalized.get("s3keyflag") or raw.get("S3KeyFlag") or "",
            })
        response = self._transfer_share(
            info["share_key"], info["share_pwd"], file_list,
            lookup.directory_id,
        )
        return is_success(response)

    def transfer_share(self, share_url: str, save_path: str) -> bool:
        files = self.list_share_files(share_url)
        if not files:
            return False
        file_ids = [str(item["id"]) for item in files]
        succeeded, failed = self.transfer_files_batch(
            share_url, file_ids, save_path, batch_size=100
        )
        return len(succeeded) == len(file_ids) and not failed

    def transfer_file(
            self, share_url: str, file_id: str, save_path: str,
            target_name: str = "", **kwargs: Any,
    ) -> bool:
        success = self._copy(share_url, [str(file_id)], save_path)
        if not success:
            if target_name and self._files.find_file(save_path, target_name):
                return True
            info, items = self._resolve_items(share_url, [file_id])
            raw_name = str((items.get(str(file_id)) or {}).get("item", {}).get("name") or "")
            if raw_name and self._files.find_file(save_path, raw_name):
                return True
        return success

    def transfer_files_batch(
            self, share_url: str, file_ids: list, save_path: str, **kwargs: Any
    ) -> tuple:
        normalized = list(dict.fromkeys(str(value) for value in file_ids))
        stop_requested = kwargs.get("stop_requested")
        if not normalized:
            return [], []
        succeeded, failed = [], []
        for batch in iter_transfer_batches(
                normalized, kwargs.get("batch_size", 20),
                kwargs.get("batch_interval", 3), 100,
        ):
            if stop_requested and stop_requested():
                logger.debug("收到停止请求，剩余文件未转存")
                break
            if self._copy(share_url, batch, save_path):
                succeeded.extend(batch)
            else:
                failed.extend(batch)
        return succeeded, failed
