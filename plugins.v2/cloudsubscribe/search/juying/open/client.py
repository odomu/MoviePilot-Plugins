"""聚影官方个人只读 API 客户端（X-API-Key）。

官方接入手册：https://www.jying.top/api-developer-guide#personal-access

* 鉴权：请求头 ``X-API-Key: <个人 API Key>``，不需要账号密码、AppID、CSRF 或站点 Cookie；
* 只读查询：``GET /api/read/v1/movies/``、``/api/read/v1/movie/<id>/detail/``、
  ``/api/read/v1/movie/<id>/resources/``；本客户端只允许 GET / HEAD；
* 唯一允许的写入：``POST /api/key/v1/checkin/do/``（请求体为空 JSON 对象 ``{}``，为 Key 本人签到）；
* 限流：只读接口按账号计算，每分钟 60 次，同时最多 1 个请求；收到 429 时按 Retry-After 等待；
  高频或持续自动调用会被官方按“首次暂停 1 小时、第二次 1 天、第三次永久停用”处理。
"""

import hashlib
import threading
import time
from typing import Any, Dict, Optional

from app.log import logger

from ....utils.http_client import (
    RequestGate,
    RequestGateCancelled,
    RequestGateCooldown,
    gated_idempotent_request,
    gated_request,
    normalize_proxies,
    request_error_summary,
    requests,
)


class JuyingOpenAPIError(RuntimeError):
    """聚影接口调用、鉴权或数据解析失败。"""

    def __init__(self, message: str, code: str = "juying_error", status_code: int = 0):
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code or 0)


class JuyingOpenAPIClient:
    """使用个人 API Key 访问聚影官方只读接口。"""

    BASE_URL = "https://www.jying.top"
    READ_PREFIX = "/api/read/v1"
    KEY_PREFIX = "/api/key/v1"
    #: 官方个人接口唯一允许的写入路径（本人签到）。
    CHECKIN_DO_PATH = "/api/key/v1/checkin/do/"
    CHECKIN_STATS_PATH = "/api/key/v1/checkin/stats/"
    _ALLOWED_WRITE_PATHS = frozenset({CHECKIN_DO_PATH})
    #: 官方默认额度：每分钟 60 次、同时最多 1 个请求；留出余量按 55 次/60 秒执行。
    _MAX_REQUESTS_PER_WINDOW = 55
    _REQUEST_WINDOW_SECONDS = 60.0
    _GLOBAL_INTERVAL = 1.05
    _MAX_PENALTY_SECONDS = 7 * 24 * 3600

    _HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }

    def __init__(
            self,
            api_key: str = "",
            base_url: str = BASE_URL,
            proxy: Any = None,
            request_timeout: int = 30,
            request_interval: float = 1.2,
            **kwargs: Any,
    ):
        # 兼容旧调用方传入的 username/password/storage 钩子等参数，一律忽略。
        del kwargs
        self.base_url = str(base_url or self.BASE_URL).rstrip("/")
        self.api_key = str(api_key or "").strip()
        self._proxies = normalize_proxies(proxy)
        self._request_timeout = max(5, min(int(request_timeout or 30), 60))
        self._request_interval = max(
            self._GLOBAL_INTERVAL, min(float(request_interval or 1.2), 10.0)
        )
        self._key_digest = (
            hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:16]
            if self.api_key else "unconfigured"
        )
        # 复用旧缓存键格式；只放摘要，不把明文 Key 写进缓存命名空间或日志。
        self.cache_namespace = f"account:{self.base_url}|key:{self._key_digest}"
        self._session = self._create_session()
        self._lock = threading.RLock()
        self._last_request_at = 0.0
        self._penalty_until = 0.0
        self._penalty_message = ""
        self._request_gate = RequestGate.shared(
            "聚影个人API",
            self.cache_namespace,
            request_interval=self._GLOBAL_INTERVAL,
            minimum_interval=self._GLOBAL_INTERVAL,
            max_requests_per_window=self._MAX_REQUESTS_PER_WINDOW,
            request_window_seconds=self._REQUEST_WINDOW_SECONDS,
            serial_requests=True,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    @classmethod
    def _create_session(cls):
        session = requests.Session(impersonate="chrome")
        session.headers.update(cls._HEADERS)
        return session

    def _session_request(self, *args, **kwargs):
        try:
            return self._session.request(*args, **kwargs)
        finally:
            # 官方要求：浏览器/客户端调用不要携带站点 Cookie。
            try:
                self._session.cookies.clear()
            except Exception:
                pass

    @staticmethod
    def _format_duration(seconds: float) -> str:
        seconds = max(0, int(seconds or 0))
        if seconds >= 3600:
            hours, remainder = divmod(seconds, 3600)
            minutes = remainder // 60
            return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
        if seconds >= 60:
            return f"{max(1, seconds // 60)} 分钟"
        return f"{max(1, seconds)} 秒"

    def _ensure_available(self) -> None:
        if not self.api_key:
            raise JuyingOpenAPIError(
                "聚影个人 API Key 未配置，请在聚影个人首页获取后填入",
                "juying_not_configured",
            )
        if self._penalty_until > time.monotonic():
            remaining = self._penalty_until - time.monotonic()
            detail = f"：{self._penalty_message}" if self._penalty_message else ""
            raise JuyingOpenAPIError(
                f"聚影 API 处于调用保护冷却期，约 {self._format_duration(remaining)} 后自动恢复{detail}",
                "juying_cooldown",
            )

    def _wait_min_interval(self) -> None:
        wait = self._request_interval - (time.monotonic() - self._last_request_at)
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    @staticmethod
    def _json_content(response: requests.Response) -> bool:
        return "application/json" in str(
            response.headers.get("content-type") or ""
        ).casefold()

    @classmethod
    def _error_fields(cls, response: requests.Response) -> tuple[str, str]:
        code, message = "", ""
        if cls._json_content(response):
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                code = str(
                    body.get("code") or body.get("error_code")
                    or body.get("error") or ""
                ).strip()
                message = str(
                    body.get("message") or body.get("detail")
                    or body.get("error_message") or ""
                ).strip()
        return code, message

    @staticmethod
    def _retry_after(response: requests.Response) -> int:
        raw = str(response.headers.get("retry-after") or "").strip()
        try:
            return max(1, int(float(raw)))
        except (TypeError, ValueError):
            return 0

    def _handle_response(
            self, response: requests.Response, path: str
    ) -> Dict[str, Any]:
        status = int(response.status_code or 0)
        code, message = self._error_fields(response)
        if status == 401:
            raise JuyingOpenAPIError(
                "聚影个人 API Key 无效或已失效（HTTP 401），请在个人首页核对或重置 Key",
                "juying_auth_failed",
                401,
            )
        if status == 403:
            if code == "api_key_disabled" or "停用" in message or "封禁" in message:
                raise JuyingOpenAPIError(
                    "聚影个人 API Key 已被停用（api_key_disabled），"
                    "请在聚影个人首页“接入”提交申诉，申诉通过后重置 Key",
                    "juying_key_disabled",
                    403,
                )
            raise JuyingOpenAPIError(
                message or "聚影拒绝访问（HTTP 403）",
                "juying_forbidden",
                403,
            )
        if status == 429:
            retry_after = self._retry_after(response)
            if code == "api_key_cooldown":
                seconds = min(
                    retry_after or 3600, self._MAX_PENALTY_SECONDS
                )
                self._penalty_until = max(
                    self._penalty_until, time.monotonic() + seconds
                )
                self._penalty_message = message or "请勿高频或持续自动调用"
                logger.warning(
                    f"聚影 API 触发调用保护（api_key_cooldown），"
                    f"冷却 {self._format_duration(seconds)}"
                )
                raise JuyingOpenAPIError(
                    f"聚影 API 触发调用保护，约 {self._format_duration(seconds)} 后自动恢复"
                    f"（{self._penalty_message}）",
                    "juying_cooldown",
                    429,
                )
            # 服务端 Retry-After 优先且不截短，缺失或无效时才用默认退避。
            seconds = retry_after or 60
            self._request_gate.activate_cooldown(
                seconds, status=429, reason="聚影 HTTP 429"
            )
            raise JuyingOpenAPIError(
                message or "聚影接口触发限流（HTTP 429），已暂停该渠道，稍后自动恢复",
                "juying_rate_limited",
                429,
            )
        if status >= 400:
            if code and not code.startswith("juying_"):
                error_code = f"juying_{code}"
            else:
                error_code = code or "juying_request_failed"
            raise JuyingOpenAPIError(
                message or f"聚影请求失败（HTTP {status}）",
                error_code,
                status,
            )
        if not self._json_content(response):
            raise JuyingOpenAPIError(
                "聚影返回了非 JSON 页面，接口响应协议异常或已改版",
                "juying_schema_changed",
                status,
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise JuyingOpenAPIError(
                "聚影返回数据格式异常", "juying_schema_changed", status
            ) from error
        if not isinstance(payload, dict):
            raise JuyingOpenAPIError(
                "聚影返回数据格式异常", "juying_schema_changed", status
            )
        payload_status = str(payload.get("status") or "").strip().lower()
        if payload_status in {"error", "fail", "failed"}:
            raise JuyingOpenAPIError(
                str(payload.get("message") or payload.get("detail") or "聚影接口返回失败"),
                "juying_request_failed",
                status,
            )
        return payload

    def _request(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        self._ensure_available()
        normalized_method = str(method or "GET").strip().upper()
        normalized_path = str(path or "").strip()
        is_read = normalized_method in {"GET", "HEAD"}
        is_self_checkin = (
            normalized_method == "POST"
            and normalized_path in self._ALLOWED_WRITE_PATHS
        )
        if not (is_read or is_self_checkin):
            raise JuyingOpenAPIError(
                "聚影个人 Key 仅允许只读查询，写入仅支持本人签到接口",
                "juying_write_forbidden",
            )
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["X-API-Key"] = self.api_key
        url = f"{self.base_url}{normalized_path}"
        with self._lock:
            self._wait_min_interval()
            try:
                if normalized_method in {"GET", "HEAD"}:
                    response = gated_idempotent_request(
                        self._request_gate,
                        self._session_request,
                        normalized_method,
                        url,
                        headers=headers,
                        proxies=self._proxies,
                        timeout=self._timeout,
                        **kwargs,
                    )
                else:
                    response = gated_request(
                        self._request_gate,
                        self._session_request,
                        normalized_method,
                        url,
                        headers=headers,
                        proxies=self._proxies,
                        timeout=self._timeout,
                        **kwargs,
                    )
            except RequestGateCooldown as error:
                raise JuyingOpenAPIError(
                    f"聚影接口冷却中，约 {self._format_duration(error.remaining)} 后自动恢复",
                    "juying_rate_limited",
                    error.status,
                ) from error
            except RequestGateCancelled as error:
                raise JuyingOpenAPIError(
                    "聚影请求已取消", "juying_request_cancelled"
                ) from error
            except requests.exceptions.RequestException as error:
                raise JuyingOpenAPIError(
                    f"聚影请求失败：{request_error_summary(error)}",
                    "juying_request_failed",
                ) from error
        return self._handle_response(response, normalized_path)

    @property
    def _timeout(self) -> tuple[int, int]:
        return min(15, self._request_timeout), self._request_timeout

    def request_json(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        """执行聚影官方只读接口请求（仅 GET/HEAD，本人签到 POST 例外）。"""
        return self._request(method, path, **kwargs)

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(str(value or "0").strip())
        except (TypeError, ValueError):
            return 0

    def get_checkin_stats(self) -> Dict[str, Any]:
        """读取当前个人 Key 的签到状态。"""
        payload = self.request_json("GET", self.CHECKIN_STATS_PATH)
        if str(payload.get("status") or "").strip().lower() != "success":
            raise JuyingOpenAPIError(
                "聚影签到状态接口返回异常", "juying_schema_changed", 200
            )
        return payload

    def get_account_info(self) -> Dict[str, Any]:
        """读取个人 Key 对应的签到摘要；官方只读接口不提供积分余额。"""
        stats = self.get_checkin_stats()
        checked_today = bool(stats.get("checked_today"))
        total_days = max(0, self._safe_int(stats.get("my_total_days")))
        reward_points = max(0, self._safe_int(stats.get("reward_points")))
        details = {
            "今日签到": "已完成" if checked_today else "未完成",
            "签到重置": str(stats.get("next_reset_at") or ""),
        }
        return {
            "name": "聚影个人 Key",
            "email": "",
            "username": "",
            "avatar": "",
            "level": "",
            "points_label": "今日签到奖励",
            "points": reward_points,
            "signin_days": total_days,
            "checkin_days": total_days,
            "details": details,
        }

    def checkin(self, mode: str = "normal") -> Dict[str, Any]:
        """执行本人每日签到（官方个人接口仅支持普通签到，重复调用不会重复发放积分）。"""
        normalized_mode = str(mode or "normal").strip().lower()
        if normalized_mode != "normal":
            raise JuyingOpenAPIError(
                "聚影官方个人接口仅支持普通签到，幸运签到/奖池请在聚影网页端参与",
                "juying_mode_unsupported",
            )
        stats_before = self.get_checkin_stats()
        if bool(stats_before.get("checked_today")):
            return {
                "success": True,
                "already_checked_in": True,
                "status": "今日已签到",
                "message": "今天已经签到",
                "mode": "normal",
                "signin_points": 0,
                "points_change": 0,
                "points_before": None,
                "points_after": None,
                "signin_days": max(
                    0, self._safe_int(stats_before.get("my_total_days"))
                ),
                "status_code": 200,
                "error_code": "",
            }
        try:
            payload = self.request_json(
                "POST", self.CHECKIN_DO_PATH, json={}
            )
        except JuyingOpenAPIError as error:
            if error.status_code == 400:
                try:
                    stats = self.get_checkin_stats()
                except JuyingOpenAPIError:
                    stats = {}
                if stats.get("checked_today"):
                    return {
                        "success": True,
                        "already_checked_in": True,
                        "status": "今日已签到",
                        "message": str(error) or "今天已经签到",
                        "mode": "normal",
                        "signin_points": 0,
                        "points_change": 0,
                        "points_before": None,
                        "points_after": None,
                        "signin_days": max(
                            0, self._safe_int(stats.get("my_total_days"))
                        ),
                        "status_code": 200,
                        "error_code": "",
                    }
            raise
        awarded = max(0, self._safe_int(payload.get("points_awarded")))
        signin_days = payload.get("my_total_days")
        if signin_days is None:
            signin_days = stats_before.get("my_total_days")
        return {
            "success": True,
            "already_checked_in": False,
            "status": "签到成功",
            "message": str(
                payload.get("message")
                or (f"签到成功，获得 {awarded} 积分" if awarded else "签到成功")
            ),
            "mode": "normal",
            "signin_points": awarded,
            "points_change": awarded,
            "points_before": None,
            "points_after": None,
            "signin_days": max(0, self._safe_int(signin_days)),
            "status_code": 200,
            "error_code": "",
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._session.close()
            except Exception:
                pass