"""为 FastAPI 响应添加浏览器安全头。"""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp


# 固定安全头也由 response.py 的全局 500 处理器复用。
_STATIC_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """为内层返回的响应添加安全头，保留原响应体。

    Args:
        app: 内层 ASGI 应用。
        csp_policy: Content-Security-Policy 的值。为空时只添加固定安全头。
    """

    def __init__(self, app: ASGIApp, *, csp_policy: str) -> None:
        super().__init__(app)
        self._csp_policy = csp_policy

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        response: Response = await call_next(request)
        for header, value in _STATIC_SECURITY_HEADERS.items():
            response.headers[header] = value
        if self._csp_policy:
            response.headers["Content-Security-Policy"] = self._csp_policy
        return response
