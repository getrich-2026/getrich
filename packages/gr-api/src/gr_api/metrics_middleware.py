"""记录供 Prometheus 抓取的 HTTP 请求数和耗时。"""

from __future__ import annotations

from time import perf_counter

from gr_api.metrics import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp


_UNMATCHED_PATH = "__unmatched__"


class MetricsMiddleware(BaseHTTPMiddleware):
    """按请求方法和路由模板记录请求数与耗时，请求数另按状态码区分。

    未匹配的路径归入 ``__unmatched__``，避免路径标签数量无限增长。
    """

    _EXCLUDED_PREFIXES: tuple[str, ...] = ("/metrics",)

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        path = request.url.path
        if any(path.startswith(prefix) for prefix in self._EXCLUDED_PREFIXES):
            # 排除 /metrics 前缀，避免把 Prometheus 抓取计入请求量。
            return await call_next(request)

        method = request.method
        start = perf_counter()
        # call_next 执行路由匹配，之后才能从 scope 读取路由模板。
        try:
            response: Response = await call_next(request)
        except Exception:
            # 先记录 500 和耗时，再抛给外层异常处理器。
            duration = perf_counter() - start
            route = request.scope.get("route")
            template_path = getattr(route, "path", None) or _UNMATCHED_PATH
            HTTP_REQUESTS_TOTAL.labels(method, template_path, "500").inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(method, template_path).observe(duration)
            raise
        route = request.scope.get("route")
        template_path = getattr(route, "path", None) or _UNMATCHED_PATH
        duration = perf_counter() - start
        HTTP_REQUESTS_TOTAL.labels(method, template_path, str(response.status_code)).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(method, template_path).observe(duration)
        return response
