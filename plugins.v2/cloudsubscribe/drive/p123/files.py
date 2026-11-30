"""123 网盘目录、查询与文件变更能力。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, List, Mapping, Optional

from app.core.cache import TTLCache
from app.log import logger

from .client import check_response, is_success
from ..common import CloudDriveFileServiceBase, create_directory_cache, safe_int
from ...core.cloud import CloudFile
from ...core.transfer import HttpFileDownloadService


def cloud_file(item: Any) -> Optional[CloudFile]:
    if not isinstance(item, Mapping):
        return None
    normalized = dict(item)
    raw = normalized.get("raw")
    raw = dict(raw) if isinstance(raw, Mapping) else normalized
    file_id = normalized.get("id") or raw.get("FileId") or raw.get("fileId")
    name = str(
        normalized.get("name") or raw.get("FileName") or raw.get("fileName") or ""
    ).strip()
    if file_id in (None, "") or not name:
        return None
    is_directory = bool(
        normalized.get("is_dir")
        or safe_int(raw.get("Type") or raw.get("type")) == 1
    )
    checksum = str(
        normalized.get("md5") or raw.get("Etag") or raw.get("etag") or ""
    ).strip()
    size = 0 if is_directory else safe_int(
        normalized.get("size") or raw.get("Size") or raw.get("size")
    )
    s3_key_flag = str(
        normalized.get("s3keyflag") or raw.get("S3KeyFlag") or ""
    ).strip()
    playback_values = {}
    if not is_directory:
        playback_values = {
            "file_id": str(file_id),
            "md5": checksum,
            "size": str(size),
            "s3_key_flag": s3_key_flag,
        }
    return CloudFile(
        id=str(file_id),
        name=name,
        is_directory=is_directory,
        size=size,
        sha1=checksum,
        md5=checksum,
        playback_values=playback_values,
        native=raw,
    )


@dataclass
class P123FileService(CloudDriveFileServiceBase):
    client: Any
    page_size: int = 100
    root_directory_id = "0"
    provider_name = "123"
    provider_key = "p123"
    _directory_cache: TTLCache = field(init=False, repr=False)

    def __post_init__(self):
        self._directory_cache = create_directory_cache("p123", self.client)

    def download_file(self, file_item: CloudFile, local_path: str,
                      progress_callback=None, stop_requested=None,
                      preserve_partial: bool = False,
                      download_threads: int = 5) -> str:
        download_url, headers = self.resolve_download_link(file_item)
        return HttpFileDownloadService(
            lambda _: (download_url, headers), concurrency=download_threads,
        ).download_file(
            file_item, local_path, progress_callback, stop_requested,
            preserve_partial=preserve_partial,
        )

    def _download_info(self, payload: Mapping[str, Any]) -> dict:
        body = {
            "driveId": 0,
            "etag": str(payload.get("etag") or "").strip(),
            "fileId": int(payload.get("file_id") or 0),
            "fileName": str(payload.get("file_name") or ""),
            "s3keyFlag": str(payload.get("s3_key_flag") or "").strip(),
            "size": int(payload.get("size") or 0),
            "type": int(payload.get("type") or 0),
        }
        return self.client.request(
            "file/download_info", method="POST", json=body,
            headers={"platform": "android"},
        )

    def resolve_download_link(self, file_item: CloudFile) -> tuple[str, dict]:
        values = file_item.playback_values or {}
        payload = {
            "etag": str(values.get("md5") or file_item.md5 or "").strip(),
            "file_id": file_item.id,
            "file_name": file_item.name,
            "s3_key_flag": str(values.get("s3_key_flag") or "").strip(),
            "size": int(file_item.size or safe_int(values.get("size")) or 0),
        }
        self._complete_download_payload(file_item, payload)
        missing = [
            name for name, value in (
                ("etag", payload["etag"]),
                ("S3KeyFlag", payload["s3_key_flag"]),
            ) if not value
        ]
        if missing:
            raise RuntimeError(
                f"123 文件元数据不完整（缺少 {'/'.join(missing)}），"
                f"无法获取下载地址：{file_item.name}"
            )
        response = self._download_info(payload)
        check_response(response)
        data = response.get("data") or {}
        download_url = str(
            data.get("DownloadUrl") or data.get("downloadUrl") or ""
        ).strip()
        if not download_url:
            raise RuntimeError(f"123 未返回下载地址：{file_item.name}")
        return download_url, {"Referer": "https://yun.123pan.com/"}

    def _complete_download_payload(
            self, file_item: CloudFile, payload: dict
    ) -> None:
        """用文件详情补齐直链元数据。

        123 的列表接口与转存完成后可能暂时缺少 ``S3KeyFlag``，直接取直链必然
        失败；这里按文件 ID 查询一次详情再重试，避免把失败请求计入风控。
        """
        if payload["etag"] and payload["s3_key_flag"]:
            return
        info = self._file_info(str(file_item.id or ""))
        if info:
            payload["etag"] = payload["etag"] or str(info.get("Etag") or "").strip()
            payload["s3_key_flag"] = payload["s3_key_flag"] or str(
                info.get("S3KeyFlag") or ""
            ).strip()
            payload["size"] = payload["size"] or safe_int(info.get("Size"))
            payload["file_name"] = payload["file_name"] or str(
                info.get("FileName") or ""
            ).strip()
        if not payload["s3_key_flag"] and payload["etag"] and payload["size"]:
            payload["s3_key_flag"] = self._reuse_s3_key_flag(
                payload["etag"], payload["size"]
            )

    def _reuse_s3_key_flag(self, etag: str, size: int) -> str:
        """用 MD5 + 大小探测已存在的 123 存储对象，取回其 S3KeyFlag。

        与直链接口的秒传探测一致：命中时能拿到上传者存储名，未命中不产生文件。
        """
        try:
            response = self.client.request(
                "file/upload_request", method="POST",
                json={
                    "driveId": 0,
                    "duplicate": 2,
                    "etag": str(etag or "").lower(),
                    "fileName": ".tempfile",
                    "parentFileId": 0,
                    "size": int(size),
                    "type": 0,
                },
            )
            if not is_success(response):
                return ""
            data = response.get("data") or {}
            if not data.get("Reuse"):
                return ""
            info = data.get("Info") or {}
            return str(info.get("S3KeyFlag") or "").strip() if isinstance(
                info, Mapping
            ) else ""
        except Exception as error:
            logger.debug(f"123 秒传探测 S3KeyFlag 失败：{etag}，{error}")
            return ""

    def _file_info(self, file_id: str) -> Mapping[str, Any]:
        """按文件 ID 读取详情（``POST /api/file/info``，返回 Etag / S3KeyFlag）。"""
        if not str(file_id or "").isdigit():
            return {}
        try:
            response = self.client.request(
                "file/info", method="POST",
                json={"fileIdList": [{"FileId": int(file_id)}]},
            )
            if not is_success(response):
                return {}
            items = (response.get("data") or {}).get("infoList") or []
            for item in items:
                if isinstance(item, Mapping):
                    return item
        except Exception as error:
            logger.debug(f"123 文件详情查询失败：{file_id}，{error}")
        return {}

    def _list(self, directory_id: str) -> List[CloudFile]:
        directory_id = str(directory_id or "0")
        cached = self._directory_cache.get(directory_id)
        if cached is not None:
            return list(cached)
        result: List[CloudFile] = []
        page = 1
        next_val = 0
        while True:
            response = self.client.request(
                "file/list/new", method="GET",
                params={
                    "driveId": 0,
                    "limit": self.page_size,
                    "next": int(next_val) if str(next_val).isdigit() else 0,
                    "orderBy": "file_id",
                    "orderDirection": "desc",
                    "parentFileId": int(directory_id) if directory_id.isdigit() else 0,
                    "trashed": "false",
                    "SearchData": "",
                    "Page": page,
                    "OnlyLookAbnormalFile": "0",
                    "event": "homeListFile",
                    "operateType": "4",
                    "inDirectSpace": "false",
                },
            )
            check_response(response)
            data = response.get("data") or {}
            items = data.get("InfoList") or data.get("infoList") or []
            if not items:
                break
            for item in items:
                file_item = cloud_file(item)
                if file_item is not None:
                    result.append(file_item)
            next_str = str(data.get("Next") or data.get("next") or "-1").strip()
            if next_str == "-1" or len(items) == 0:
                break
            next_val = next_str
            page += 1
        self._directory_cache.set(directory_id, tuple(result))
        return result

    def _create_folder(self, name: str, parent_id: str) -> Optional[CloudFile]:
        response = self.client.request(
            "file/upload_request", method="POST",
            json={
                "driveId": 0,
                "etag": "",
                "fileName": str(name).strip(),
                "parentFileId": int(parent_id or 0),
                "size": 0,
                "type": 1,
                "duplicate": 1,
                "NotReuse": True,
                "event": "newCreateFolder",
                "operateType": 1,
            },
        )
        if not is_success(response):
            return None
        self._invalidate_directory_cache()
        data = response.get("data") or {}
        return cloud_file(data.get("Info") or data.get("info") or data)

    def _move(self, file_ids: list, parent_id: str) -> dict:
        ids = [int(fid) for fid in file_ids if str(fid).isdigit()]
        return self.client.request(
            "file/mod_pid", method="POST",
            json={
                "fileIdList": [{"FileId": fid} for fid in ids],
                "parentFileId": int(parent_id or 0),
            },
        )

    def _rename(self, file_id: str, new_name: str) -> dict:
        return self.client.request(
            "file/rename", method="POST",
            json={
                "driveId": 0,
                "fileId": int(file_id),
                "fileName": str(new_name),
            },
        )

    def _trash(self, file_ids: list) -> dict:
        ids = [int(fid) for fid in file_ids if str(fid).isdigit()]
        return self.client.request(
            "file/trash", method="POST",
            json={
                "driveId": 0,
                "operation": True,
                "fileTrashInfoList": [{"FileId": fid} for fid in ids],
            },
        )

    def rename_file(self, path: str, item: CloudFile, target_name: str) -> bool:
        response = self._rename(item.id, target_name)
        success = is_success(response)
        if success:
            self._invalidate_directory_cache()
            if item.is_directory:
                self._invalidate_path_cache()
        return success

    def move_file(
            self, item: CloudFile, save_path: str, target_name: str
    ) -> Optional[CloudFile]:
        lookup = self.resolve_directory(save_path, create=True)
        if not lookup.checked or lookup.directory_id is None:
            return None
        response = self._move([item.id], lookup.directory_id)
        if not is_success(response):
            return None
        self._invalidate_directory_cache()
        if item.is_directory:
            self._invalidate_path_cache()
        if target_name and target_name != item.name:
            if not self.rename_file(save_path, item, target_name):
                logger.warning(f"123网盘文件移入目录后重命名失败，保留原名：{item.name} -> {target_name}")
                return self.find_file(save_path, item.name)
        return self.find_file(save_path, target_name or item.name)

    def delete_file(self, file_id: str) -> bool:
        response = self._trash([file_id])
        success = is_success(response)
        if success:
            self._invalidate_directory_cache()
            self._invalidate_path_cache()
        return success

    def rename_files(self, path: str, items: dict) -> dict[str, CloudFile]:
        """批量重命名。"""
        renamed = {}
        for key, value in (items or {}).items():
            item = value.get("item")
            target_name = str(value.get("target_name") or "")
            if item and target_name:
                resp = self._rename(item.id, target_name)
                if is_success(resp):
                    renamed[str(key)] = replace(item, name=target_name)
        if renamed:
            self._invalidate_directory_cache()
            if any(item.is_directory for item in renamed.values()):
                self._invalidate_path_cache()
        return renamed

    def move_files(
            self, items: dict[str, CloudFile], save_path: str
    ) -> dict[str, CloudFile]:
        """批量移动。"""
        lookup = self.resolve_directory(save_path, create=True)
        if not lookup.checked or lookup.directory_id is None:
            return {}
        entries = list(dict(items or {}).items())
        moved = {}
        for offset in range(0, len(entries), 100):
            batch = entries[offset:offset + 100]
            response = self._move(
                [item.id for _, item in batch],
                lookup.directory_id,
            )
            if is_success(response):
                moved.update({str(key): item for key, item in batch})
        if moved:
            self._invalidate_directory_cache()
            if any(item.is_directory for item in moved.values()):
                self._invalidate_path_cache()
        return moved

    def delete_files(self, file_ids: list[str]) -> set[str]:
        """批量删除。"""
        file_ids = list(dict.fromkeys(
            str(value) for value in (file_ids or []) if str(value or "")
        ))
        deleted = set()
        for offset in range(0, len(file_ids), 100):
            batch = file_ids[offset:offset + 100]
            response = self._trash(batch)
            if is_success(response):
                deleted.update(batch)
        if deleted:
            self._invalidate_directory_cache()
            self._invalidate_path_cache()
        return deleted
