"""123 网盘原生客户端实现与调用封装。"""

from __future__ import annotations

import random
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

from ..common import DriveRateLimiter, format_size, safe_int

P123_AVAILABLE = True


class P123ApiError(RuntimeError):
    """123网盘 API 请求异常。"""

    def __init__(self, message: str, code: int = 0, raw: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.raw = raw or {}


def check_response(response: Any) -> dict:
    """校验 123 响应是否成功，若失败抛出异常。"""
    if not isinstance(response, dict):
        raise P123ApiError("123网盘返回格式无效")
    code = safe_int(response.get("code"))
    if code not in (0, 200):
        message = str(response.get("message") or response.get("msg") or f"请求错误({code})")
        raise P123ApiError(message, code=code, raw=response)
    return response


def is_success(response: Any) -> bool:
    """快速判定响应是否成功。"""
    if not isinstance(response, dict):
        return False
    return safe_int(response.get("code")) in (0, 200)


def sign_path(path: str, platform: str = "web", version: str = "3") -> Tuple[str, str]:
    """123 官方 CRC32 动态时间戳鉴权签名算法。"""
    table = b"adefghlmyijnopqrstuvbcvwsz"
    random_num = str(round(1e7 * random.random()))
    now_utc = datetime.now(timezone.utc)
    now_cst = now_utc + timedelta(hours=8)
    timestamp = str(int(now_cst.timestamp()))
    now_str = now_cst.strftime("%Y%m%d%H%M").encode("ascii")
    mapped = bytes([table[b - 48] for b in now_str])
    time_sign = str(zlib.crc32(mapped) & 0xFFFFFFFF)
    data = f"{timestamp}|{random_num}|{path}|{platform}|{version}|{time_sign}".encode("utf-8")
    data_sign = str(zlib.crc32(data) & 0xFFFFFFFF)
    return time_sign, f"{timestamp}-{random_num}-{data_sign}"


class P123Client:
    """原生 123 网盘 HTTP 客户端。"""

    BASE_URL = "https://yun.123pan.com/b/api"
    LOGIN_URL = "https://login.123pan.com/api"
    QR_LOGIN_BASE = "https://user.123pan.cn/api"

    def __init__(self, token: str = "", timeout: int = 30, login_uuid: str = ""):
        self.token = str(token or "").strip().removeprefix("Bearer ").strip()
        self.timeout = max(5, min(int(timeout or 30), 300))
        self.login_uuid = str(login_uuid or "").strip()
        self.session = requests.Session()

    def close(self) -> None:
        self.session.close()

    def _headers(self, custom: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "origin": "https://yun.123pan.com",
            "referer": "https://yun.123pan.com/",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "platform": "web",
            "app-version": "132",
        }
        if self.login_uuid:
            headers["LoginUuid"] = self.login_uuid
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        if custom:
            headers.update(custom)
        return headers

    def request(
            self,
            path: str,
            method: str = "GET",
            *,
            params: Optional[Dict[str, Any]] = None,
            json: Optional[Any] = None,
            data: Optional[Any] = None,
            headers: Optional[Dict[str, str]] = None,
            timeout: Optional[int] = None,
            base_url: Optional[str] = None,
            **kwargs: Any,
    ) -> dict:
        """统一发送 123pan 请求，自动附带官方 CRC32 签名；兼容外部 S3 直传。"""
        kwargs.pop("parse", None)
        if path.startswith("http://") or path.startswith("https://"):
            url = path
        else:
            base = base_url or self.BASE_URL
            url = f"{base.rstrip('/')}/{path.lstrip('/')}"

        parsed = urlparse(url)
        req_params = dict(params or {})
        platform = str((headers or {}).get("platform") or "web").strip().lower()
        if "123pan.com" in parsed.netloc and method.upper() != "PUT":
            sign_key, sign_val = sign_path(parsed.path, platform or "web", "3")
            req_params[sign_key] = sign_val

        req_headers = self._headers(headers)
        if headers and headers.get("authorization") == "":
            req_headers.pop("authorization", None)

        resp = self.session.request(
            method=method,
            url=url,
            params=req_params,
            json=json,
            data=data,
            headers=req_headers,
            timeout=timeout or self.timeout,
            **kwargs,
        )
        resp.raise_for_status()
        if not resp.content:
            return {"code": 0, "message": "success"}
        try:
            return resp.json()
        except ValueError:
            return {"code": 0, "message": "success", "raw": resp.text}

    def user_info(self) -> dict:
        """获取当前用户信息与容量。"""
        return self.request("user/info", method="GET")

    @staticmethod
    def _qr_headers(login_uuid: str) -> Dict[str, str]:
        return {
            "origin": "https://user.123pan.cn",
            "referer": "https://user.123pan.cn/",
            "content-type": "application/json;charset=UTF-8",
            "platform": "web",
            "app-version": "132",
            "LoginUuid": login_uuid,
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/140.0.0.0 Safari/537.36",
        }

    @classmethod
    def login_qrcode_generate(
            cls, timeout: int = 30, session: requests.Session | None = None,
            login_uuid: str = "",
    ) -> dict:
        """生成扫码登录参数；同一二维码必须复用 session 与 loginuuid。"""
        owner = session is None
        session = session or requests.Session()
        try:
            resp = session.get(
                f"{cls.QR_LOGIN_BASE}/user/qr-code/generate",
                headers=cls._qr_headers(login_uuid or uuid.uuid4().hex),
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()
        finally:
            if owner:
                session.close()

    @classmethod
    def login_qrcode_result(
            cls, uni_id: str, timeout: int = 30,
            session: requests.Session | None = None, login_uuid: str = "",
    ) -> dict:
        """轮询扫码状态；必须与生成二维码使用同一 session 与 loginuuid。"""
        owner = session is None
        session = session or requests.Session()
        try:
            resp = session.get(
                f"{cls.QR_LOGIN_BASE}/user/qr-code/result",
                params={"uniID": uni_id},
                headers=cls._qr_headers(login_uuid or uuid.uuid4().hex),
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()
        finally:
            if owner:
                session.close()


class P123ClientManager:
    """按需创建 123 原生客户端，提供统一速率限制与代理。"""

    _login_rate_limiter = DriveRateLimiter(min_interval=0.8)
    #: 仅读操作允许在连接异常后重试；写操作超时重发可能造成重复转存并被风控。
    _RETRYABLE_METHODS = frozenset({
        "user_info",
    })

    def __init__(
            self,
            token: str = "",
            timeout: int = 30,
            login_uuid: str = "",
    ):
        self.token = str(token or "").strip().removeprefix("Bearer ").strip()
        self.timeout = max(5, min(int(timeout or 30), 300))
        self.login_uuid = str(login_uuid or "").strip()
        self._client: Optional[P123Client] = None
        self._qr_session: Optional[requests.Session] = None
        self._lock = RLock()
        self.rate_limiter = DriveRateLimiter.shared(
            "p123", self.token, min_interval=0.5
        )

    def _create_client(self) -> P123Client:
        return P123Client(
            token=self.token,
            timeout=self.timeout,
            login_uuid=self.login_uuid,
        )

    def _get_client(self) -> P123Client:
        if not self.token:
            raise RuntimeError("请扫码登录 123 网盘")
        with self._lock:
            if self._client is None:
                self._client = self._create_client()
            return self._client

    def __getattr__(self, name: str):
        attr = getattr(self._get_client(), name)
        if not callable(attr):
            return attr

        def wrapped(*args, **kwargs):
            method = getattr(self._get_client(), name)

            def invoke():
                return method(*args, **kwargs)

            return self.rate_limiter.call(
                invoke,
                retry_exceptions=(
                    (requests.Timeout, requests.ConnectionError)
                    if name in self._RETRYABLE_METHODS else ()
                ),
            )

        return wrapped

    def create_qrcode_login(self, client_type: str = "") -> Dict[str, Any]:
        """创建扫码会话，二维码与轮询共享同一个 session / loginuuid。"""
        if not self.login_uuid:
            self.login_uuid = uuid.uuid4().hex
        if self._client is not None:
            self._client.login_uuid = self.login_uuid
        if self._qr_session is not None:
            self._qr_session.close()
        self._qr_session = requests.Session()
        response = self._login_rate_limiter.call(
            P123Client.login_qrcode_generate,
            timeout=self.timeout,
            session=self._qr_session,
            login_uuid=self.login_uuid,
            retry_exceptions=(requests.Timeout, requests.ConnectionError),
        )
        check_response(response)
        data = response.get("data") or {}
        uni_id = str(data.get("uniID") or "").strip()
        login_url = str(data.get("url") or "").strip()
        if not uni_id or not login_url:
            raise RuntimeError("123网盘未返回完整的二维码登录参数")
        separator = "&" if "?" in login_url else "?"
        return {
            "uni_id": uni_id,
            "qr_url": (
                f"{login_url}{separator}env=production&uniID={uni_id}"
                "&source=123pan&type=login"
            ),
            "expires_in": 300,
            "interval": 1,
        }

    def check_qrcode_login(self, **kwargs: Any) -> Dict[str, Any]:
        """轮询扫码结果。"""
        uni_id = str(kwargs.get("uni_id") or kwargs.get("uniID") or "").strip()
        if not uni_id:
            raise ValueError("缺少 123 网盘扫码会话参数")
        response = self._login_rate_limiter.call(
            P123Client.login_qrcode_result,
            uni_id,
            timeout=self.timeout,
            session=self._qr_session,
            login_uuid=self.login_uuid,
            retry_exceptions=(requests.Timeout, requests.ConnectionError),
        )
        if not isinstance(response, dict):
            raise RuntimeError("123网盘扫码状态响应格式无效")
        data = response.get("data") or {}
        code = safe_int(response.get("code"))
        login_status = safe_int(data.get("loginStatus"))
        if code == 200:
            token = str(data.get("token") or "").strip()
            if not token:
                raise RuntimeError("请使用 123 云盘 App 扫码登录")
            if self._qr_session is not None:
                self._qr_session.close()
                self._qr_session = None
            return {
                "status": "success",
                "message": "登录成功",
                "token": token,
                "login_uuid": self.login_uuid,
            }
        if code != 0:
            check_response(response)
        status_map = {
            0: {"status": "waiting", "message": "等待扫码"},
            1: {"status": "scanned", "message": "已扫码，等待确认"},
            2: {"status": "cancelled", "message": "已取消登录"},
            3: {"status": "waiting", "message": "正在登录"},
            4: {"status": "expired", "message": "二维码已失效"},
        }
        result = status_map.get(
            login_status,
            {"status": "waiting", "message": "等待扫码"},
        )
        if login_status in (2, 4) and self._qr_session is not None:
            self._qr_session.close()
            self._qr_session = None
        return result

    def check_login(self) -> bool:
        if not self.token:
            return False
        try:
            return is_success(self.user_info())
        except Exception:
            return False

    def get_account_info(self) -> Dict[str, Any]:
        if not self.token:
            return {"connected": False, "error": "请扫码登录 123 网盘"}
        try:
            response = self.user_info()
            if not is_success(response):
                return {
                    "connected": False,
                    "error": response.get("message") or "Token 已失效",
                }
            data = response.get("data") or {}

            def value(*keys: str) -> Any:
                return next(
                    (data[key] for key in keys if data.get(key) is not None),
                    None,
                )

            professional_total = safe_int(value(
                "ProfessionalSpacePermanent", "professionalSpacePermanent"
            ))
            professional_used = safe_int(value(
                "ProfessionalSpaceUsed", "professionalSpaceUsed"
            ))
            standard_total = safe_int(value(
                "StandardSpacePermanent", "standardSpacePermanent"
            ))
            standard_used = safe_int(value(
                "StandardSpaceUsed", "standardSpaceUsed"
            ))
            total = safe_int(value("SpacePermanent", "spacePermanent"))
            used = safe_int(value("SpaceUsed", "spaceUsed"))
            if professional_total > 0:
                used, total = professional_used, professional_total
            elif standard_total > 0:
                used, total = standard_used, standard_total

            extra_parts = []
            if professional_total > 0 and standard_total > 0:
                extra_parts.append(
                    f"标准空间 {format_size(standard_used)} / "
                    f"{format_size(standard_total)}"
                )
            direct_traffic = value("DirectTraffic", "directTraffic")
            share_traffic = value("ShareTraffic", "shareTraffic")
            if direct_traffic is not None:
                extra_parts.append(
                    f"直链流量 {format_size(safe_int(direct_traffic))}"
                )
            if share_traffic is not None:
                extra_parts.append(
                    f"分享流量 {format_size(safe_int(share_traffic))}"
                )
            remaining = format_size(max(0, total - used))
            if extra_parts:
                remaining = f"{remaining}；" + "；".join(extra_parts)

            vip = bool(value("Vip", "vip") or False)
            vip_level = safe_int(value("VipLevel", "vipLevel"))
            return {
                "connected": True,
                "user": {
                    "name": str(
                        value("Nickname", "nickname", "UserName")
                        or "123用户"
                    ),
                    "avatar": str(
                        value("HeadImage", "headImage", "Avatar") or ""
                    ),
                    "membership_supported": True,
                    "is_vip": vip,
                    "is_forever_vip": False,
                    "vip_level": vip_level,
                    "vip_label": f"VIP{vip_level}" if vip_level > 0 else "",
                    "vip_expire_date": str(
                        value("VipExpire", "vipExpire") or ""
                    ),
                },
                "storage": {
                    "total": format_size(total),
                    "used": format_size(used),
                    "remaining": remaining,
                },
            }
        except Exception as error:
            return {"connected": False, "error": str(error)}

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
            qr_session = self._qr_session
            self._qr_session = None
        if qr_session is not None:
            qr_session.close()
        if client is not None:
            client.close()
