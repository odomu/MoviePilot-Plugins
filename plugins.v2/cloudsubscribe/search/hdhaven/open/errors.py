"""HDHaven OpenAPI 错误类型与凭证格式。"""

import re

APP_KEY_RE = re.compile(r"hda_[a-f0-9]{64}")
ACCESS_TOKEN_RE = re.compile(r"hdt_[a-f0-9]{64}")
AUTH_CODE_RE = re.compile(r"hdc_[a-f0-9]{64}")


class HDHavenOpenAPIError(RuntimeError):
    """HDHaven OpenAPI 请求、业务或鉴权错误。"""

    def __init__(
            self,
            message: str,
            code: str = "",
            description: str = "",
            status_code: int = 0,
            retry_after=None,
            limits=None,
            server_message=None,
            limit_scope=None,
            limit_window=None,
            limit=None,
    ):
        super().__init__(description or message or code)
        self.code = str(code or "")
        self.message = str(message or "")
        self.description = str(description or "")
        self.status_code = int(status_code or 0)
        self.status = self.status_code
        self.retry_after = retry_after
        self.limits = dict(limits or {})
        self.server_message = (
            str(server_message) if server_message is not None else self.description
        )
        self.limit_scope = limit_scope
        self.limit_window = limit_window
        self.limit = limit
