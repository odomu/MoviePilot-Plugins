"""聚影 WebAPI 与官方开放 API 客户端。"""

from .open import (
    JuyingOpenAPIClient,
    JuyingOpenAPIError,
    JuyingOpenAPIResourceService,
)
from .provider import create_juying_provider
from .service import JuyingSearchService
from .web import JuyingClient, JuyingResourceService, JuyingWebError

__all__ = [
    "JuyingClient",
    "JuyingResourceService",
    "JuyingWebError",
    "JuyingOpenAPIClient",
    "JuyingOpenAPIError",
    "JuyingOpenAPIResourceService",
    "JuyingSearchService",
    "create_juying_provider",
]
