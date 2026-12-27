"""
HDHaven OpenAPI 客户端
应用凭证 (X-HDHaven-App-Key) + OAuth 用户 Access Token (Bearer) 双层认证
参考文档: https://hdhaven.com/me#api-docs 与 https://hdhaven.com/api/openapi/spec
"""

import json
import re
import threading
from typing import Any, Callable, Dict, Optional

from ....utils.http_client import (
    RequestGate,
    RequestGateCancelled,
    RequestGateCooldown,
    gated_request,
    normalize_proxies,
    requests,
)
from ....utils.cache import create_platform_ttl_cache
from .account import HDHavenOpenAPIAccountMixin
from .errors import (
    ACCESS_TOKEN_RE,
    APP_KEY_RE,
    HDHavenOpenAPIError,
)
from .oauth import HDHavenOpenAPIOAuthMixin
from .resource import HDHavenOpenAPIResourceMixin


class HDHavenOpenAPIClient(
        HDHavenOpenAPIResourceMixin,
        HDHavenOpenAPIAccountMixin,
        HDHavenOpenAPIOAuthMixin,
):
    """HDHaven OpenAPI 客户端。

    认证模型:
    - 应用凭证: 每次调用与换取 Token 均放在 X-HDHaven-App-Key 请求头
    - 用户 Access Token: 业务接口附加 Authorization: Bearer
    - Token 长期有效，无 Refresh Token；失效或撤销后需引导用户重新授权
    """

    DEFAULT_BASE_URL = "https://hdhaven.com"
    DEFAULT_SCOPE = "account:read checkin:write resources:read resources:unlock"
    APP_KEY_HEADER = "X-HDHaven-App-Key"
    API_PREFIX = "/api/openapi/v1"
    TOKEN_PATH = "/api/openapi/oauth/token"
    AUTHORIZE_PATH = "/oauth/authorize"

    _RESOURCE_CACHE_TTL = 10 * 60
    _RESOURCE_CACHE_LIMIT = 128
    _DETAIL_CACHE_TTL = 10 * 60
    _DETAIL_CACHE_LIMIT = 256
    _RISK_COOLDOWN_SECONDS = 60
    _SERVER_ERROR_COOLDOWN_SECONDS = 5
    _UNLOCK_WINDOW_SECONDS = 60.0
    _UNLOCK_WINDOW_LIMIT = 10

    def __init__(
            self,
            app_key: str,
            client_id: str = "",
            access_token: str = "",
            base_url: str = DEFAULT_BASE_URL,
            proxy: Any = None,
            timeout: int = 30,
            request_interval: float = 2.0,
            on_token_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.app_key = str(app_key or "").strip()
        self.client_id = str(client_id or "").strip()
        self.access_token = str(access_token or "").strip()
        self.scope = ""
        self.user_number = 0
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self.proxy = proxy
        self.timeout = max(5, min(int(timeout or 30), 120))
        self.request_interval = max(1.0, min(float(request_interval or 2.0), 10.0))
        self.on_token_update = on_token_update
        self._proxies = normalize_proxies(proxy)
        self._session = requests.Session(impersonate="chrome")
        cache_identity = f"{self.base_url}|{self.app_key}|{self.client_id}|{self.access_token}"
        self._resource_cache = create_platform_ttl_cache(
            "hdhaven_open:resources",
            cache_identity,
            maxsize=self._RESOURCE_CACHE_LIMIT,
            ttl=self._RESOURCE_CACHE_TTL,
        )
        self._detail_cache = create_platform_ttl_cache(
            "hdhaven_open:details",
            cache_identity,
            maxsize=self._DETAIL_CACHE_LIMIT,
            ttl=self._DETAIL_CACHE_TTL,
        )
        self._resource_locks = tuple(threading.Lock() for _ in range(16))
        self._detail_locks = tuple(threading.Lock() for _ in range(16))
        self._lock = threading.RLock()
        self._unlock_lock = threading.Lock()
        self._unlock_timestamps: list = []
        self._request_gate = RequestGate.shared(
            "HDHaven OpenAPI",
            f"{self.base_url}|{self.app_key}|{self.client_id}",
            request_interval=self.request_interval,
            minimum_interval=1.0,
            risk_cooldown_seconds=self._RISK_COOLDOWN_SECONDS,
            server_error_cooldown_seconds=self._SERVER_ERROR_COOLDOWN_SECONDS,
            serial_requests=True,
            max_requests_per_window=60,
            request_window_seconds=60.0,
        )

    @property
    def is_ready(self) -> bool:
        """应用凭证与用户授权 Token 均已配置，可调用业务接口。"""
        return bool(self.app_key and self.access_token)

    @property
    def cooldown_remaining(self) -> float:
        return self._request_gate.cooldown_remaining

    def close(self) -> None:
        with self._lock:
            try:
                self._session.close()
            except Exception:
                pass
            self._resource_cache.clear()
            self._detail_cache.clear()

    def clear_cache(self) -> Dict[str, int]:
        """清空 OpenAPI 资源列表与详情缓存。"""
        with self._lock:
            counts = {
                "resources": len(list(self._resource_cache.items())),
                "details": len(list(self._detail_cache.items())),
            }
            self._resource_cache.clear()
            self._detail_cache.clear()
            return counts

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _request(
            self,
            method: str,
            path: str,
            params: Optional[Dict[str, Any]] = None,
            body: Optional[Dict[str, Any]] = None,
            with_user_token: bool = True,
    ) -> Dict[str, Any]:
        if not self.app_key:
            raise HDHavenOpenAPIError(
                "未配置 HDHaven 应用凭证 (App Key)", code="MISSING_API_KEY"
            )
        if with_user_token and not self.access_token:
            raise HDHavenOpenAPIError(
                "未完成 HDHaven 用户授权，缺少 Access Token",
                code="INVALID_ACCESS_TOKEN",
            )
        return self._request_absolute(
            method,
            f"{self.base_url}{self.API_PREFIX}{path}",
            params=params,
            body=body,
            with_user_token=with_user_token,
        )

    def _request_absolute(
            self,
            method: str,
            url: str,
            params: Optional[Dict[str, Any]] = None,
            body: Optional[Dict[str, Any]] = None,
            with_user_token: bool = True,
    ) -> Dict[str, Any]:
        if not self.app_key:
            raise HDHavenOpenAPIError(
                "未配置 HDHaven 应用凭证 (App Key)", code="MISSING_API_KEY"
            )
        if not APP_KEY_RE.fullmatch(self.app_key):
            raise HDHavenOpenAPIError(
                "HDHaven 应用凭证格式无效（应为 hda_ 开头的 64 位十六进制）",
                code="INVALID_APP_CREDENTIAL",
            )
        if with_user_token and not ACCESS_TOKEN_RE.fullmatch(self.access_token or ""):
            raise HDHavenOpenAPIError(
                "HDHaven 用户授权 Token 格式无效（应为 hdt_ 开头的 64 位十六进制），请重新授权",
                code="INVALID_ACCESS_TOKEN",
            )
        headers = {
            self.APP_KEY_HEADER: self.app_key,
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if not with_user_token:
            headers.pop("Authorization", None)
        return self._do_request(method, url, headers, params, body)

    def _do_request(
            self,
            method: str,
            url: str,
            headers: Dict[str, str],
            params: Optional[Dict[str, Any]],
            body: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        try:
            with self._lock:
                resp = gated_request(
                    self._request_gate,
                    self._session.request,
                    method=str(method or "GET").upper(),
                    url=url,
                    headers=headers,
                    params=params,
                    json=body if body is not None else None,
                    proxies=self._proxies,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
        except RequestGateCooldown as error:
            raise HDHavenOpenAPIError(
                f"HDHaven OpenAPI 处于冷却期（剩余 {error.remaining:.1f} 秒）",
                code="rate_limited",
                status_code=error.status,
            ) from error
        except RequestGateCancelled as error:
            raise HDHavenOpenAPIError(
                "HDHaven OpenAPI 请求已取消", code="cancelled"
            ) from error
        except requests.exceptions.RequestException as error:
            raise HDHavenOpenAPIError(
                "HDHaven OpenAPI 请求失败",
                code="REQUEST_FAILED",
                description=str(error),
            ) from error
        if resp is None:
            raise HDHavenOpenAPIError(
                "HDHaven OpenAPI 未返回响应", code="REQUEST_FAILED"
            )
        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError):
            raise HDHavenOpenAPIError(
                f"HDHaven OpenAPI 响应解析失败 (HTTP {resp.status_code})",
                code=str(resp.status_code),
                description=str(getattr(resp, "text", "") or "")[:200],
                status_code=resp.status_code,
            )
        if not isinstance(data, dict):
            data = {"success": True, "data": data}
        if not 200 <= resp.status_code < 300 or data.get("success") is False:
            raw_code = data.get("code")
            code = (
                raw_code
                if isinstance(raw_code, str)
                and re.fullmatch(r"[A-Z_]{1,80}", raw_code)
                else "HTTP_ERROR"
            )
            raw_message = str(data.get("message") or data.get("error") or "")
            description = str(data.get("description") or "")
            message = raw_message
            if code == "INVALID_ACCESS_TOKEN":
                message = "HDHaven 授权 Token 已失效或已撤销，请重新完成用户授权"
            elif code == "INVALID_APP_CREDENTIAL":
                message = "HDHaven 应用凭证无效、已重置或已过期，请检查 App Key"
            elif code == "INSUFFICIENT_SCOPE":
                message = "HDHaven 应用或授权缺少所需权限，请确认应用权限后重新授权"
            headers_obj = getattr(resp, "headers", {}) or {}
            limits = {
                key: headers_obj.get(key)
                for key in (
                    "X-RateLimit-Limit",
                    "X-RateLimit-Remaining",
                    "X-App-RateLimit-Limit",
                    "X-App-RateLimit-Remaining",
                )
            }
            retry_raw = str(headers_obj.get("Retry-After") or "").strip()
            retry_after = int(retry_raw) if retry_raw.isdigit() else None
            limit_scope = data.get("limit_scope")
            limit_window = data.get("limit_window")
            limit_value = data.get("limit")
            raise HDHavenOpenAPIError(
                message or f"HDHaven OpenAPI 请求失败 (HTTP {resp.status_code})",
                code=code,
                description=description,
                status_code=resp.status_code,
                retry_after=retry_after,
                limits=limits,
                server_message=raw_message[:500] if raw_message else None,
                limit_scope=(
                    limit_scope
                    if isinstance(limit_scope, str)
                    and re.fullmatch(r"[a-z_]{1,40}", limit_scope)
                    else None
                ),
                limit_window=(
                    limit_window
                    if limit_window in {"minute", "day"}
                    else None
                ),
                limit=(
                    limit_value
                    if isinstance(limit_value, int)
                    and not isinstance(limit_value, bool)
                    else None
                ),
            )
        return data
