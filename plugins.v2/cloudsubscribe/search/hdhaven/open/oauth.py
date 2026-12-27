"""HDHaven OpenAPI OAuth 授权与 Token 换取。"""

import base64
import hashlib
import secrets
import urllib.parse
from typing import Any, Dict, Tuple

from app.log import logger

from .errors import APP_KEY_RE, AUTH_CODE_RE, HDHavenOpenAPIError


def create_pkce_pair() -> Tuple[str, str]:
    """生成 OAuth PKCE S256 的 code_verifier 与 code_challenge（与官方 SDK 一致）。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


class HDHavenOpenAPIOAuthMixin:
    """OAuth 授权链接、授权码换取 Token 与 Token 持久化回调。"""

    client_id: str
    app_key: str
    base_url: str
    access_token: str
    scope: str
    user_number: int
    DEFAULT_SCOPE: str
    AUTHORIZE_PATH: str
    TOKEN_PATH: str
    on_token_update: Any

    def _request_absolute(
            self,
            method: str,
            url: str,
            params: Any = None,
            body: Any = None,
            with_user_token: bool = True,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def build_authorize_url(
            self,
            redirect_uri: str,
            scope: str = "",
            state: str = "",
            code_challenge: str = "",
    ) -> str:
        """生成 OAuth 用户授权页 URL；调用方需保存 state 与 PKCE verifier。"""
        if not self.client_id:
            raise HDHavenOpenAPIError("缺少 HDHaven 应用编号 (client_id)", code="MISSING_CLIENT_ID")
        redirect_uri = str(redirect_uri or "").strip()
        parsed_redirect = urllib.parse.urlparse(redirect_uri)
        if (
                parsed_redirect.scheme not in {"http", "https"}
                or not parsed_redirect.netloc
                or parsed_redirect.fragment
                or parsed_redirect.username
                or parsed_redirect.password
        ):
            raise HDHavenOpenAPIError(
                "OAuth Redirect URI 必须是无 fragment 的完整 HTTP/HTTPS 地址",
                code="INVALID_REDIRECT_URI",
            )
        state = str(state or "").strip() or secrets.token_urlsafe(32)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": str(scope or self.DEFAULT_SCOPE).strip() or self.DEFAULT_SCOPE,
            "state": state,
        }
        challenge = str(code_challenge or "").strip()
        if challenge:
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        return f"{self.base_url}{self.AUTHORIZE_PATH}?{urllib.parse.urlencode(params)}"

    def exchange_code(
            self,
            code: str,
            redirect_uri: str,
            code_verifier: str = "",
    ) -> Dict[str, Any]:
        """用一次性授权码换取长期用户 Token。"""
        if not self.app_key:
            raise HDHavenOpenAPIError(
                "未配置 HDHaven 应用凭证 (App Key)", code="MISSING_API_KEY"
            )
        if not APP_KEY_RE.fullmatch(self.app_key):
            raise HDHavenOpenAPIError(
                "HDHaven 应用凭证格式无效（应为 hda_ 开头的 64 位十六进制）",
                code="INVALID_APP_CREDENTIAL",
            )
        code = str(code or "").strip()
        redirect_uri = str(redirect_uri or "").strip()
        if not code:
            raise HDHavenOpenAPIError("缺少 OAuth 授权码", code="INVALID_GRANT")
        if not AUTH_CODE_RE.fullmatch(code):
            raise HDHavenOpenAPIError("HDHaven 授权码格式无效", code="INVALID_GRANT")
        if not redirect_uri:
            raise HDHavenOpenAPIError("缺少 OAuth Redirect URI", code="INVALID_REDIRECT_URI")
        body: Dict[str, Any] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        verifier = str(code_verifier or "").strip()
        if verifier:
            body["code_verifier"] = verifier
        payload = self._request_absolute(
            "POST",
            f"{self.base_url}{self.TOKEN_PATH}",
            body=body,
            with_user_token=False,
        )
        data = (
            payload.get("data")
            if isinstance(payload.get("data"), dict)
            and not payload.get("access_token")
            else payload
        )
        if not isinstance(data, dict) or not str(data.get("access_token") or "").strip():
            raise HDHavenOpenAPIError(
                "HDHaven OAuth Token 响应缺少 Access Token",
                code="INVALID_TOKEN_RESPONSE",
            )
        self._apply_token_set(data)
        return data

    def _apply_token_set(self, data: Dict[str, Any]) -> None:
        """保存 Token 并触发持久化回调。"""
        if not isinstance(data, dict):
            return
        self.access_token = str(data.get("access_token") or self.access_token).strip()
        self.scope = str(data.get("scope") or self.scope or "").strip()
        try:
            self.user_number = int(data.get("user_number") or self.user_number or 0)
        except (TypeError, ValueError):
            self.user_number = 0
        if self.on_token_update:
            try:
                self.on_token_update(dict(data))
            except Exception as error:
                logger.error(f"HDHaven OpenAPI: Token 持久化回调失败: {error}")
