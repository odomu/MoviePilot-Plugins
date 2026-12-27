"""聚影搜索渠道自描述规范与表单声明。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from .open import (
    JuyingOpenAPIClient,
    JuyingOpenAPIError,
    JuyingOpenAPIResourceService,
)
from .provider import create_juying_provider
from .service import JuyingSearchService
from .web import JuyingClient, JuyingResourceService, JuyingWebError
from ...core.definitions import (
    CheckinDefinition,
    FieldSpec,
    GroupSpec,
    SearchSourceDefinition,
    build_checkin_definition,
)


def _is_openapi_mode(owner: Any) -> bool:
    """当前是否使用聚影官方 OpenAPI 查询模式（默认 WebAPI）。"""
    return str(
        getattr(owner, "_juying_query_mode", "web") or "web"
    ).strip().lower() == "api"


def _checkin_ready(owner: Any) -> bool:
    """OpenAPI 模式校验个人 API Key，WebAPI 模式校验账号密码。"""
    if _is_openapi_mode(owner):
        return bool(str(getattr(owner, "_juying_api_key", "") or "").strip())
    return bool(
        getattr(owner, "_juying_username", None)
        and getattr(owner, "_juying_password", None)
    )


def _checkin_hint(owner: Any) -> str:
    """按查询模式给出对应的未配置提示。"""
    if _is_openapi_mode(owner):
        return "请先配置并保存聚影个人 API Key"
    return "请先配置并保存聚影网页登录账号和密码"


class JuyingSourceDefinition(SearchSourceDefinition):
    """聚影搜索渠道规范（WebAPI 与官方个人只读 API 双模式）。"""

    id = "juying"
    name = "聚影"
    icon = "mdi-movie-search-outline"
    color = "orange"
    order = 40

    @classmethod
    def configure_owner(cls, owner: Any, config: Mapping[str, Any]) -> None:
        value = lambda key, default=None: cls.config_value(owner.__dict__, key, default)
        mode = str(value("juying_query_mode", "web") or "web").strip().lower()
        owner._juying_query_mode = mode if mode in {"api", "web"} else "web"
        owner._juying_base_url = str(
            value("juying_base_url", JuyingOpenAPIClient.BASE_URL)
            or JuyingOpenAPIClient.BASE_URL
        ).strip().rstrip("/")
        owner._juying_api_key = str(value("juying_api_key", "") or "").strip()
        owner._juying_username = str(value("juying_username", "") or "").strip()
        owner._juying_password = str(value("juying_password", "") or "")
        owner._juying_result_limit = max(
            1, min(int(value("juying_result_limit", 5) or 5), 20)
        )
        owner._juying_timeout = max(
            5, min(int(value("juying_timeout", 60) or 60), 120)
        )
        owner._juying_request_interval = max(
            1.0, min(float(value("juying_request_interval", 1.2) or 1.2), 10.0)
        )

    @classmethod
    def create_client(cls, config: Dict[str, Any], context: Optional[Any] = None) -> Any:
        ctx = context or {}
        mode = str(
            cls.config_value(config, "juying_query_mode", "web") or "web"
        ).strip().lower()
        base_url = str(
            cls.config_value(config, "juying_base_url", JuyingOpenAPIClient.BASE_URL)
            or JuyingOpenAPIClient.BASE_URL
        ).strip().rstrip("/")
        request_timeout = int(
            cls.config_value(config, "juying_timeout", 60) or 60
        )
        request_interval = float(
            cls.config_value(config, "juying_request_interval", 1.2) or 1.2
        )
        if mode == "api":
            api_key = str(
                cls.config_value(config, "juying_api_key", "") or ""
            ).strip()
            if not api_key:
                return None
            return JuyingOpenAPIClient(
                base_url=base_url,
                api_key=api_key,
                proxy=ctx.get("proxy"),
                request_timeout=request_timeout,
                request_interval=request_interval,
            )
        username = str(
            cls.config_value(config, "juying_username", "") or ""
        ).strip()
        password = str(cls.config_value(config, "juying_password", "") or "")
        if not username or not password:
            return None
        return JuyingClient(
            base_url=base_url,
            username=username,
            password=password,
            proxy=ctx.get("proxy"),
            request_timeout=request_timeout,
            request_interval=request_interval,
            **cls.storage_hooks(ctx),
        )

    @classmethod
    def get_checkin_definition(cls) -> Optional[CheckinDefinition]:
        """自动注册聚影签到契约：WebAPI 与 OpenAPI 共用同一执行器。"""
        return build_checkin_definition(
            cls,
            icon="mdi-movie-check-outline",
            credential_attrs=(
                "_juying_username", "_juying_password", "_juying_api_key",
            ),
            credential_keys=(
                "juying_username", "juying_password", "juying_api_key",
            ),
            error_types=(JuyingOpenAPIError, JuyingWebError),
            modes=("normal", "lucky"),
            mode_labels={"normal": "普通签到", "lucky": "幸运签到"},
            ready=_checkin_ready,
            hint=_checkin_hint,
            group_hint="WebAPI 支持普通签到与幸运签到；OpenAPI 仅支持普通签到（每日幂等）。",
            group_title="聚影签到",
            enable_cols=4,
        )

    @classmethod
    def get_config_groups(cls, context: Optional[Dict[str, Any]] = None) -> List[GroupSpec]:
        return [
            GroupSpec(
                tab="juying",
                title="聚影账号",
                icon="mdi-account-key-outline",
                hint="WebAPI 使用账号密码；OpenAPI 使用个人 API Key。",
                fields=[
                    FieldSpec(
                        key="juying_account_info",
                        type="account",
                        account_key="search:juying",
                        compact=True,
                        cols=12,
                    ),
                    FieldSpec(
                        key="juying_query_mode",
                        label="查询模式",
                        type="select",
                        default="web",
                        options=[
                            {"title": "WebAPI", "value": "web"},
                            {"title": "OpenAPI", "value": "api"},
                        ],
                        cols=4,
                    ),
                    FieldSpec(
                        key="juying_base_url",
                        label="服务地址",
                        placeholder="https://www.jying.top",
                        default="https://www.jying.top",
                        cols=8,
                    ),
                    FieldSpec(
                        key="juying_username",
                        label="网页登录账号",
                        cols=6,
                        show_condition="config.juying_query_mode === 'web'",
                    ),
                    FieldSpec(
                        key="juying_password",
                        label="网页登录密码",
                        type="password",
                        cols=6,
                        show_condition="config.juying_query_mode === 'web'",
                    ),
                    FieldSpec(
                        key="juying_api_key",
                        label="个人 API Key",
                        type="password",
                        placeholder="your_personal_api_key",
                        hint="聚影个人首页获取",
                        cols=12,
                        show_condition="config.juying_query_mode === 'api'",
                    ),
                    FieldSpec(
                        key="test_juying",
                        label="测试搜索",
                        type="test-source",
                        source="juying",
                        cols=12,
                    ),
                ],
            ),
            GroupSpec(
                tab="juying",
                title="搜索与风控",
                icon="mdi-shield-search",
                hint="请求间隔建议不低于 1 秒。",
                fields=[
                    FieldSpec(
                        key="juying_result_limit",
                        label="候选上限",
                        hint="最大保留候选数量",
                        type="number",
                        default=5,
                        min=1,
                        max=20,
                        cols=4,
                    ),
                    FieldSpec(
                        key="juying_request_interval",
                        label="请求访问间隔",
                        hint="最低 1.0 秒",
                        type="number",
                        default=1.2,
                        min=1.0,
                        max=10,
                        step=0.1,
                        suffix="秒",
                        cols=4,
                    ),
                    FieldSpec(
                        key="juying_timeout",
                        label="搜索超时",
                        hint="默认 60 秒",
                        type="number",
                        default=60,
                        min=5,
                        max=120,
                        suffix="秒",
                        cols=4,
                    ),
                ],
            ),
        ]

    @classmethod
    def create_provider(
            cls, service: Any, client: Any, config: Dict[str, Any], context: Optional[Any] = None
    ) -> Any:
        ctx = context or {}
        owner = ctx.get("owner")
        if not client:
            return None
        if isinstance(client, JuyingOpenAPIClient):
            resources: Any = JuyingOpenAPIResourceService(client)
        else:
            resources = JuyingResourceService(client)
        r_types = ctx.get("resource_types", ()) or getattr(owner, "_juying_resource_types", ())
        if not resources or not r_types or not getattr(client, "is_configured", False):
            return None
        limit = int(cls.config_value(config, "juying_result_limit", 20) or 20)
        svc = JuyingSearchService(client, resources, r_types, limit)
        return create_juying_provider(
            svc,
            client,
            r_types,
            {"result_limit": limit, "resource_types": list(r_types)},
        )
