"""CloudSubscribe 公共 HTTP 工具：代理地址规范化、异常摘要与请求门控。"""

import random
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from functools import partial
from hashlib import sha256
from math import ceil, isfinite
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from weakref import WeakValueDictionary

from app.log import logger
from curl_cffi import requests

TRANSIENT_REQUEST_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.SSLError,
    # 会话对象被热重载关闭后仍在途的请求，重建会话即可恢复
    requests.exceptions.SessionClosed,
)


def gated_request(
        gate: "RequestGate", requester: Callable, *args,
        retry_exceptions: tuple[type[BaseException], ...] = (),
        max_retries: int = 0,
        initial_delay: float = 0.5,
        backoff_factor: float = 2.0,
        on_retry: Optional[Callable[[BaseException, int], None]] = None,
        **kwargs,
):
    """通过共享门控执行请求，并对指定瞬态异常做指数退避。"""
    exceptions = retry_exceptions
    retries = max(0, min(int(max_retries or 0), 3))
    delay = max(0.1, min(float(initial_delay or 0.5), 10.0))
    factor = max(1.0, min(float(backoff_factor or 2.0), 4.0))
    for attempt in range(retries + 1):
        try:
            return gate.run(partial(requester, *args, **kwargs))
        except exceptions as error:
            if attempt >= retries:
                raise
            logger.debug(
                f"{gate.name} 请求异常：{request_error_summary(error)}，"
                f"{delay:.2f} 秒后第 {attempt + 1} 次重试"
            )
            if on_retry:
                on_retry(error, attempt + 1)
            time.sleep(delay)
            delay = min(delay * factor, 30.0)


def gated_idempotent_request(
        gate: "RequestGate", requester: Callable, method: str, *args,
        retry_delay: float = 0.75,
        retry_connection_errors: bool = True,
        on_retry: Optional[Callable[[BaseException, int], None]] = None,
        **kwargs,
):
    """幂等请求仅对连接类异常执行指数退避重试。"""
    normalized_method = str(method or "").strip().upper()
    should_retry = retry_connection_errors and normalized_method in {"GET", "HEAD"}
    return gated_request(
        gate, requester, normalized_method, *args,
        retry_exceptions=TRANSIENT_REQUEST_EXCEPTIONS if should_retry else (),
        max_retries=2 if should_retry else 0,
        initial_delay=max(0.1, float(retry_delay or 0.75)),
        backoff_factor=2.0,
        on_retry=on_retry,
        **kwargs,
    )


class RequestGateCancelled(RuntimeError):
    """请求在等待限速槽位时收到停止信号。"""


class RequestGateCooldown(RuntimeError):
    """调用方要求冷却期快速失败。"""

    def __init__(self, remaining: float, status: int = 0):
        super().__init__(f"请求渠道冷却中，剩余 {remaining:.1f} 秒")
        self.remaining = max(0.0, float(remaining or 0.0))
        self.status = int(status or 0)


def retry_after_seconds(headers) -> Optional[int]:
    """RFC Retry-After 支持非负秒数或 HTTP 日期；无效值交给默认退避。"""
    raw = str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        if re.fullmatch(r"[0-9]+", raw):
            seconds = int(raw)
            return seconds if isfinite(seconds) else None
        retry_at = parsedate_to_datetime(raw)
        if retry_at.tzinfo is not None:
            return max(0, ceil(retry_at.timestamp() - time.time()))
    except (ValueError, OverflowError, OSError):
        pass
    return None


class _RequestCooldown:
    """按渠道账号共享冷却；运行时用单调时钟，落库只保存绝对截止时间。"""

    def __init__(self, key: str = "", store=None):
        self._lock = threading.RLock()
        self._key = key
        self._until = 0.0
        self._status = 0
        if store is not None:
            try:
                saved = store.load_request_cooldown(key)
                remaining = float(saved.get("until", 0)) - time.time()
                if isfinite(remaining) and remaining > 0:
                    self._status = int(saved.get("status", 0))
                    self._until = time.monotonic() + remaining
            except Exception as error:
                logger.warning(f"读取渠道冷却失败：{type(error).__name__}")

    def remaining(self, now: float):
        with self._lock:
            return (self._until - now, self._status) if self._until > now else (0.0, 0)

    def extend(self, seconds: int, status: int, store) -> bool:
        with self._lock:
            until = time.monotonic() + seconds
            if until <= self._until:
                return False
            self._until, self._status = until, status
            if self._key and store is not None:
                self._save(store, {"until": time.time() + seconds, "status": status})
            return True

    def clear(self, store) -> None:
        with self._lock:
            active = self._until > time.monotonic()
            self._until, self._status = 0.0, 0
            if active and self._key and store is not None:
                self._save(store, {})

    def _save(self, store, value) -> None:
        try:
            store.save_request_cooldown(self._key, value)
        except Exception as error:
            logger.warning(f"保存渠道冷却失败：{type(error).__name__}")


class RequestGate:
    """串行协调登录、挑战和业务接口的请求间隔及风控冷却。"""

    # 所有搜索渠道的登录、列表、详情和解锁接口共用此最低间隔。
    _GLOBAL_MINIMUM_INTERVAL = 1.0
    _SHARED_LOCK = threading.RLock()
    _SHARED_GATES: Dict[tuple, "RequestGate"] = {}
    _SHARED_COOLDOWNS = WeakValueDictionary()
    cooldown_store = None  # 由插件绑定私有库；独立客户端仍可使用内存门控。

    @classmethod
    def shared(cls, name: str, identity: Any, **kwargs) -> "RequestGate":
        """按渠道身份复用门控，避免客户端重建后瞬间打满接口。"""
        config = (
            round(float(kwargs.get("request_interval", 0.2) or 0.2), 3),
            round(float(kwargs.get("minimum_interval", 0.2) or 0.2), 3),
            int(kwargs.get("risk_cooldown_seconds", 60) or 60),
            int(kwargs.get("server_error_cooldown_seconds", 5) or 5),
            bool(kwargs.get("serial_requests", True)),
            int(kwargs.get("max_requests_per_window", 0) or 0),
            round(float(kwargs.get("request_window_seconds", 60.0) or 60.0), 3),
        )
        scope = (str(name or "搜索接口"), str(identity or "default"))
        key = (*scope, config)
        with cls._SHARED_LOCK:
            gate = cls._SHARED_GATES.get(key)
            if gate is None:
                cooldown = cls._SHARED_COOLDOWNS.get(scope)
                if cooldown is None:
                    digest = sha256(repr(scope).encode("utf-8")).hexdigest()[:48]
                    cooldown = _RequestCooldown(digest, cls.cooldown_store)
                    cls._SHARED_COOLDOWNS[scope] = cooldown
                gate = cls(name, _cooldown=cooldown, **kwargs)
                cls._SHARED_GATES[key] = gate
                if len(cls._SHARED_GATES) > 256:
                    cls._SHARED_GATES.pop(next(iter(cls._SHARED_GATES)))
            return gate

    def __init__(
            self,
            name: str,
            request_interval: float,
            minimum_interval: float = 0.2,
            risk_cooldown_seconds: int = 60,
            server_error_cooldown_seconds: int = 5,
            challenge_detector: Optional[Callable] = None,
            serial_requests: bool = True,
            max_requests_per_window: int = 0,
            request_window_seconds: float = 60.0,
            *,
            _cooldown: Optional[_RequestCooldown] = None,
    ):
        self._name = str(name or "搜索接口")
        self._request_interval = max(
            self._GLOBAL_MINIMUM_INTERVAL,
            minimum_interval,
            min(float(request_interval or minimum_interval), 10.0),
        )
        self._risk_cooldown_seconds = max(1, int(risk_cooldown_seconds or 60))
        self._server_error_cooldown_seconds = max(
            1, int(server_error_cooldown_seconds or 5)
        )
        self._challenge_detector = challenge_detector
        self._serial_requests = bool(serial_requests)
        self._max_requests_per_window = max(0, int(max_requests_per_window or 0))
        self._request_window_seconds = max(1.0, float(request_window_seconds or 60.0))
        self._request_history = deque()
        self._last_request_at = 0.0
        self._cooldown = _cooldown if _cooldown is not None else _RequestCooldown()
        self._lock = threading.RLock()
        self._sequence_local = threading.local()

    @property
    def request_interval(self) -> float:
        return self._request_interval

    @property
    def name(self) -> str:
        return self._name

    @property
    def cooldown_remaining(self) -> float:
        """返回当前冷却剩余秒数，供调用方决定等待或快速失败。"""
        return self._cooldown.remaining(time.monotonic())[0]

    @property
    def cooldown_status(self) -> int:
        return self._cooldown.remaining(time.monotonic())[1]

    def run(self, request: Callable):
        """按串行配置执行请求；非串行模式只锁定限速槽分配。"""
        queued_at = time.monotonic()
        if not self._serial_requests:
            self._reserve_request_slot()
            requested_at = time.monotonic()
            try:
                response = request()
                with self._lock:
                    self._apply_cooldown(response)
                return response
            finally:
                self._log_timing(queued_at, requested_at)
        with self._lock:
            self._wait_for_slot_locked(
                cancel_check=getattr(
                    self._sequence_local, "cancel_check", None
                ),
                fail_on_cooldown=bool(getattr(
                    self._sequence_local, "fail_on_cooldown", False
                )),
            )
            requested_at = time.monotonic()
            try:
                return self._run_request_locked(request)
            finally:
                self._log_timing(queued_at, requested_at)

    #: 仅当排队或网络明显偏慢才记录，避免每次请求都刷一行。
    SLOW_QUEUE_SECONDS = 3.0
    SLOW_REQUEST_SECONDS = 3.0

    def _log_timing(self, queued_at: float, requested_at: float) -> None:
        """记录明显偏慢的门控排队与网络耗时，便于定位渠道慢请求。"""
        completed_at = time.monotonic()
        queue_seconds = max(0.0, requested_at - queued_at)
        request_seconds = max(0.0, completed_at - requested_at)
        if (
                queue_seconds < self.SLOW_QUEUE_SECONDS
                and request_seconds < self.SLOW_REQUEST_SECONDS
        ):
            return
        logger.debug(
            f"{self._name} 耗时：排队 {queue_seconds:.2f}s / 网络 {request_seconds:.2f}s"
        )

    def _run_request_locked(self, request: Callable):
        self._record_request_locked()
        try:
            response = request()
            self._apply_cooldown(response)
            return response
        finally:
            self._last_request_at = time.monotonic()

    @contextmanager
    def immediate_sequence(
            self,
            request_count: int = 1,
            cancel_check: Optional[Callable[[], bool]] = None,
            fail_on_cooldown: bool = False,
    ):
        """串行执行强关联请求，跳过链内普通间隔但保留窗口限流。"""
        with self._lock:
            previous_cancel = getattr(
                self._sequence_local, "cancel_check", None
            )
            previous_fail = bool(getattr(
                self._sequence_local, "fail_on_cooldown", False
            ))
            previous_skip = bool(getattr(
                self._sequence_local, "skip_interval", False
            ))
            if previous_skip:
                # 外层协议链已经独占门控；嵌套链只让真实请求逐次计数，
                # 避免登录刷新或验证码重试重复预留窗口容量。
                yield
                return
            self._wait_for_slot_locked(
                required_slots=request_count,
                cancel_check=cancel_check,
                fail_on_cooldown=fail_on_cooldown,
            )
            self._sequence_local.cancel_check = cancel_check
            self._sequence_local.fail_on_cooldown = fail_on_cooldown
            self._sequence_local.skip_interval = True
            try:
                yield
            finally:
                self._sequence_local.cancel_check = previous_cancel
                self._sequence_local.fail_on_cooldown = previous_fail
                self._sequence_local.skip_interval = previous_skip

    def _reserve_request_slot(self) -> None:
        with self._lock:
            self._wait_for_slot_locked()
            self._record_request_locked()
            self._last_request_at = time.monotonic()

    def _wait_for_slot_locked(
            self,
            required_slots: int = 1,
            cancel_check: Optional[Callable[[], bool]] = None,
            fail_on_cooldown: bool = False,
    ) -> None:
        now = time.monotonic()
        self._prune_request_history_locked(now)
        window_wait = 0.0
        required = max(1, int(required_slots or 1))
        if (
                self._max_requests_per_window
                and required > self._max_requests_per_window
        ):
            raise ValueError("连续请求数不能超过限流窗口容量")
        overflow = (
            len(self._request_history) + required - self._max_requests_per_window
            if self._max_requests_per_window else 0
        )
        if overflow > 0:
            expiry_index = min(overflow - 1, len(self._request_history) - 1)
            window_wait = max(
                self._request_window_seconds
                - (now - self._request_history[expiry_index]),
                0.0,
            )
        interval_wait = 0.0
        if not getattr(self._sequence_local, "skip_interval", False):
            interval_wait = (
                    self._request_interval * random.uniform(1.0, 1.25)
                    - (now - self._last_request_at)
            )
        deadline = now + max(window_wait, interval_wait, 0.0)
        while True:
            now = time.monotonic()
            cooldown_wait, status = self._cooldown.remaining(now)
            if cooldown_wait > 0 and (fail_on_cooldown or cooldown_wait > 3.0):
                raise RequestGateCooldown(cooldown_wait, status)
            wait_seconds = max(cooldown_wait, deadline - now)
            if wait_seconds <= 0:
                return
            if cancel_check and cancel_check():
                raise RequestGateCancelled("请求等待已停止")
            time.sleep(min(wait_seconds, 0.25))

    def _prune_request_history_locked(self, now: float) -> None:
        while (
                self._request_history
                and now - self._request_history[0] >= self._request_window_seconds
        ):
            self._request_history.popleft()

    def _record_request_locked(self) -> None:
        if not self._max_requests_per_window:
            return
        now = time.monotonic()
        self._prune_request_history_locked(now)
        self._request_history.append(now)

    def activate_cooldown(
            self, seconds: int, status: int = 0, reason: str = "风险保护"
    ) -> None:
        """由协议层识别到软风控信号时主动开启共享冷却。"""
        if seconds > 0 and self._cooldown.extend(seconds, status, type(self).cooldown_store):
            logger.warning(f"{self._name} 触发{reason}，冷却 {seconds} 秒")

    def clear_cooldown(self) -> None:
        """重置冷却状态（例如在重新登录刷新成功后解除风控）。"""
        self._cooldown.clear(type(self).cooldown_store)

    def _apply_cooldown(self, response) -> None:
        status = int(getattr(response, "status_code", 0) or 0)
        if status not in {403, 429, 500, 502, 503, 504}:
            return
        if status == 403:
            # 没有挑战识别器时，403 只能表示接口拒绝，不能武断地当作风控。
            # 否则普通权限/会话错误会触发全渠道 60 秒冷却并掩盖真实原因。
            if not self._challenge_detector:
                return
            try:
                if not self._challenge_detector(response):
                    return
            except Exception:
                return
        seconds = retry_after_seconds(response.headers)
        if seconds is None:
            seconds = 0
            if status == 429:
                try:
                    body = getattr(response, "text", "") or ""
                    if not body:
                        raw = getattr(response, "content", b"")
                        body = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                    matched = re.search(
                        r"(?:冷却|重试|限制|retry)[^0-9]{0,24}(\d+)\s*(?:秒|s|seconds?)?",
                        body[:4096],
                        re.IGNORECASE,
                    )
                    if matched:
                        duration = int(matched[1])
                        if isfinite(duration):
                            seconds = duration
                except (TypeError, ValueError, OverflowError):
                    seconds = 0
            if not seconds:
                seconds = (
                    self._server_error_cooldown_seconds
                    if status >= 500 else self._risk_cooldown_seconds
                )
        self.activate_cooldown(seconds, status, reason=f" HTTP {status} 风控")


class AccountActionGate:
    """按渠道账号共享受保护操作的滚动窗口和执行锁。"""

    _STATE_LOCK = threading.RLock()
    _LOCKS: Dict[str, threading.RLock] = {}
    _HISTORIES: Dict[str, deque] = {}
    _GATES: Dict[tuple, "AccountActionGate"] = {}

    @classmethod
    def shared(
            cls,
            name: str,
            account_key: str,
            max_actions: int,
            maximum_actions: int,
            window_seconds: float = 60.0,
    ) -> "AccountActionGate":
        key = (
            str(account_key or "default"),
            max(1, min(int(max_actions or 1), int(maximum_actions or 1))),
            round(float(window_seconds or 60.0), 3),
        )
        with cls._STATE_LOCK:
            gate = cls._GATES.get(key)
            if gate is None:
                gate = cls(
                    name,
                    account_key,
                    max_actions=max_actions,
                    maximum_actions=maximum_actions,
                    window_seconds=window_seconds,
                )
                cls._GATES[key] = gate
                if len(cls._GATES) > 256:
                    cls._GATES.pop(next(iter(cls._GATES)))
            return gate

    def __init__(
            self,
            name: str,
            account_key: str,
            max_actions: int,
            maximum_actions: int,
            window_seconds: float = 60.0,
    ):
        self._name = str(name or "受保护操作")
        self._account_key = str(account_key or "default")
        self._max_actions = max(
            1, min(int(max_actions or 1), int(maximum_actions or 1))
        )
        self._window_seconds = max(1.0, float(window_seconds or 60.0))

    @property
    def max_actions(self) -> int:
        return self._max_actions

    def run(self, action: Callable):
        """串行等待可用操作槽；实际发起后无论结果均计入窗口。"""
        with self._action_lock():
            self._wait_for_slot()
            try:
                return action()
            finally:
                self._record_attempt()

    def _action_lock(self) -> threading.RLock:
        with self._STATE_LOCK:
            return self._LOCKS.setdefault(
                self._account_key, threading.RLock()
            )

    def _wait_for_slot(self) -> None:
        while True:
            with self._STATE_LOCK:
                history = self._HISTORIES.setdefault(
                    self._account_key, deque()
                )
                now = time.monotonic()
                self._prune(history, now)
                wait_seconds = 0.0
                if history:
                    interval = self._window_seconds / self._max_actions
                    wait_seconds = max(interval - (now - history[-1]), 0.0)
                if len(history) >= self._max_actions:
                    wait_seconds = max(
                        wait_seconds,
                        self._window_seconds - (now - history[0]),
                    )
            if wait_seconds <= 0:
                return
            logger.debug(f"{self._name}按风控节奏等待 {wait_seconds:.1f} 秒")
            time.sleep(wait_seconds)

    def _record_attempt(self) -> None:
        with self._STATE_LOCK:
            history = self._HISTORIES.setdefault(self._account_key, deque())
            now = time.monotonic()
            self._prune(history, now)
            history.append(now)

    def _prune(self, history: deque, now: float) -> None:
        while history and now - history[0] >= self._window_seconds:
            history.popleft()


# ---------------------------------------------------------------------------
# 代理地址与网络异常工具：搜索渠道、订阅渠道与核心 API 共用同一条底层实现。
# ---------------------------------------------------------------------------

_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5", "socks5h"})


def request_error_summary(error: BaseException) -> str:
    """返回不包含请求地址和凭据的网络异常摘要。"""
    name = type(error).__name__
    code = getattr(error, "code", 0)
    try:
        code_value = int(code or 0)
    except (TypeError, ValueError):
        code_value = 0
    return f"{name} (curl {code_value})" if code_value else name


def normalize_proxy_address(proxy: Any) -> str:
    value = str(proxy or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = f"http:{value}"
    elif "://" not in value:
        value = f"http://{value}"
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in _PROXY_SCHEMES or not parsed.hostname:
            return ""
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        userinfo = ""
        if parsed.username is not None:
            userinfo = quote(unquote(parsed.username), safe="")
            if parsed.password is not None:
                userinfo += f":{quote(unquote(parsed.password), safe='')}"
            userinfo += "@"
        netloc = f"{userinfo}{host}"
        if parsed.port is not None:
            netloc += f":{parsed.port}"
        return urlunsplit((parsed.scheme.lower(), netloc, parsed.path, parsed.query, parsed.fragment))
    except (TypeError, ValueError):
        return ""


def validate_proxy_address(proxy: Any) -> str:
    raw_value = str(proxy or "").strip()
    if not raw_value:
        return ""
    value = normalize_proxy_address(raw_value)
    if not value:
        raise ValueError("代理地址无效，仅支持 http、https、socks4、socks5 或 socks5h")
    parsed = urlsplit(value)
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("代理地址不能包含路径、查询参数或 fragment")
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def proxy_server(proxy: Any) -> str:
    value = normalize_proxy_address(proxy)
    if not value:
        return ""
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    server = f"{parsed.scheme}://{host}"
    if parsed.port is not None:
        server += f":{parsed.port}"
    return server


def build_proxy_url(proxy: Any, username: Any = "", password: Any = "") -> str:
    value = validate_proxy_address(proxy)
    normalized_username = str(username or "").strip()
    normalized_password = str(password or "")
    if not value:
        if normalized_username or normalized_password:
            raise ValueError("填写代理鉴权信息前必须先填写代理地址")
        return ""
    if normalized_password and not normalized_username:
        raise ValueError("填写代理密码时必须同时填写代理用户名")
    if not normalized_username:
        return value
    parsed = urlsplit(value)
    userinfo = quote(normalized_username, safe="")
    if normalized_password:
        userinfo += f":{quote(normalized_password, safe='')}"
    return urlunsplit((parsed.scheme, f"{userinfo}@{urlsplit(proxy_server(value)).netloc}", "", "", ""))


_SERVICE_HOST_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_SERVICE_IPV6_PATTERN = re.compile(r"^[0-9A-Fa-f:]+$")


def normalize_service_url(value: Any) -> str:
    """规范化 http(s) 服务地址：自动补协议并去掉尾部斜杠，非法地址抛 ``ValueError``。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as error:
        raise ValueError("必须是 http(s) 服务地址") from error
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if scheme not in {"http", "https"} or not host:
        raise ValueError("必须是 http(s) 服务地址")
    if not (
            _SERVICE_HOST_PATTERN.match(host)
            or _SERVICE_IPV6_PATTERN.match(host)
    ):
        raise ValueError("必须是 http(s) 服务地址")
    userinfo = ""
    if parsed.username is not None:
        userinfo = quote(parsed.username, safe="")
        if parsed.password is not None:
            userinfo += f":{quote(parsed.password, safe='')}"
        userinfo += "@"
    hostpart = f"[{host}]" if ":" in host and not host.startswith("[") else host
    netloc = f"{userinfo}{hostpart}"
    if port:
        netloc += f":{port}"
    return f"{scheme}://{netloc}{parsed.path.rstrip('/')}"


def normalize_proxies(proxy: Any) -> Optional[Dict[str, str]]:
    if not proxy:
        return None
    if isinstance(proxy, str):
        value = normalize_proxy_address(proxy)
        return {"http": value, "https": value} if value else None
    if isinstance(proxy, dict):
        if proxy.get("server"):
            value = build_proxy_url(proxy.get("server"), proxy.get("username"), proxy.get("password"))
            return {"http": value, "https": value} if value else None
        normalized = {str(key): normalize_proxy_address(value) for key, value in proxy.items() if
                      normalize_proxy_address(value)}
        return normalized or None
    return None
