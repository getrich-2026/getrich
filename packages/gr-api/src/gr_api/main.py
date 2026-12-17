"""FastAPI 应用入口。

启动方式：
    uvicorn gr_api.main:app --reload --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncGenerator


# psycopg3 的异步连接不支持 Windows 默认的 ProactorEventLoop。
# 在事件循环创建前切换到 SelectorEventLoop。
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from gr_api.config import ApiSettings, load_api_settings
from gr_api.logging_middleware import (
    RequestIdLogFilter,
    RequestIdMiddleware,
)
from gr_api.metrics import render_metrics
from gr_api.metrics_middleware import MetricsMiddleware
from gr_api.middleware import SecurityHeadersMiddleware
from gr_api.rate_limit import SlidingWindowRateLimiter
from gr_api.response import register_exception_handlers
from gr_api.routers import (
    admin_imports as admin_imports_router,
    auth as auth_router,
    backtest_jobs as backtest_jobs_router,
    backtest_runs as backtest_runs_router,
    backtest_sweeps as backtest_sweeps_router,
    backtest_walk_forwards as backtest_walk_forwards_router,
    diagnosis as diagnosis_router,
    payments as payments_router,
    picks as picks_router,
    signal_settings as signal_settings_router,
    signals as signals_router,
    strategies as strategies_router,
    subscriptions as subscriptions_router,
    telemetry as telemetry_router,
    user as user_router,
)
from gr_api.services import (
    backtest_job as job_svc,
    backtest_sweep as sweep_svc,
    backtest_walk_forward as wf_svc,
)
from gr_api.services.job_listener import BacktestJobListener
from gr_data.db import pg_pool
from gr_tools.config import setup_logging


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """先初始化 PostgreSQL 连接池，再按配置启动回测监听器，关闭时顺序相反。

    拿到 PostgreSQL advisory lock 的进程通过独立连接接收通知，唤醒回测 SSE。
    其他进程的 SSE 每秒轮询一次，监听器停止时释放锁。
    """
    settings = app.state.settings
    setup_logging(settings.logging, filters=(RequestIdLogFilter(),))
    if settings.web.allow_mock_auth:
        logger.warning("mock auth enabled: X-User-Id header is trusted (app_env=%s)", settings.env)
    await pg_pool.init(settings.postgres)

    listener: BacktestJobListener | None = None
    if settings.web.v1_diagnosis_only:
        job_svc._LISTENER = None
        sweep_svc._LISTENER = None
        wf_svc._LISTENER = None
    else:
        listener = BacktestJobListener(settings.postgres)
        await listener.start()

        if listener.is_holder:
            # 让三类回测 SSE 通过同一个监听器接收通知。
            job_svc._LISTENER = listener
            sweep_svc._LISTENER = listener
            wf_svc._LISTENER = listener
        else:
            # 清除旧监听器引用，让 SSE 回退到轮询。
            job_svc._LISTENER = None
            sweep_svc._LISTENER = None
            wf_svc._LISTENER = None
            await listener.stop()
            listener = None  # noqa: F841 — 避免在 finally 中重复停止。

    try:
        yield
    finally:
        if listener is not None:
            await listener.stop()
        job_svc._LISTENER = None
        sweep_svc._LISTENER = None
        wf_svc._LISTENER = None
        await pg_pool.close()


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    settings = settings if settings is not None else load_api_settings()
    app = FastAPI(
        title="GetRich API",
        version="1.1.0",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.guest_rate_limiter = SlidingWindowRateLimiter(
        limit=settings.web.guest_rate_limit_per_hour, window_seconds=3600.0
    )
    app.state.task_queue = None
    if settings.worker.backend == "celery" and not settings.web.v1_diagnosis_only:
        from gr_api.worker.factory import make_celery_app

        app.state.task_queue = make_celery_app(settings)

    # Starlette 将后注册的中间件放在外层。响应信封和 X-Request-Id 头共用请求 ID。
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.web.cors_origins) or ["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After", "X-Request-Id"],
    )

    # 统一为内层返回的响应添加安全头，包括 /health 和已处理的错误响应。
    app.add_middleware(
        SecurityHeadersMiddleware,
        csp_policy=settings.web.csp_policy,
    )

    # 请求指标排除 /metrics，避免把 Prometheus 抓取计入请求量。
    app.add_middleware(MetricsMiddleware)

    register_exception_handlers(app)

    app.include_router(auth_router.router, prefix="/v1")
    # 持仓诊断挂载在 /v1/diagnosis。契约见 getrich-design/portfolio-analysis/
    # 持仓诊断_表与接口设计.md §7.1，实际前缀以此处为准。
    app.include_router(diagnosis_router.router, prefix="/v1")
    app.include_router(telemetry_router.router, prefix="/v1")
    app.include_router(user_router.router, prefix="/v1")
    if not settings.web.v1_diagnosis_only:
        app.include_router(backtest_jobs_router.router, prefix="/v1")
        app.include_router(backtest_runs_router.router, prefix="/v1")
        app.include_router(backtest_sweeps_router.router, prefix="/v1")
        app.include_router(backtest_walk_forwards_router.router, prefix="/v1")
        app.include_router(strategies_router.router, prefix="/v1")
        # 选股接口读取 pick.*，与提供业绩数据的择时策略接口分开。
        app.include_router(picks_router.strategies_router, prefix="/v1")
        app.include_router(picks_router.picks_router, prefix="/v1")
        app.include_router(signals_router.router, prefix="/v1")
        app.include_router(subscriptions_router.router, prefix="/v1")
        app.include_router(signal_settings_router.router, prefix="/v1")
        app.include_router(payments_router.router, prefix="/v1")
        # 策略导入接口统一由 require_admin 校验管理员权限。
        app.include_router(admin_imports_router.router, prefix="/v1")
        app.include_router(picks_router.admin_router, prefix="/v1")

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics", tags=["meta"])
    async def metrics() -> Response:
        """供 Prometheus 免鉴权采集，以文本格式返回进程内的指标。"""
        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    return app


def __getattr__(name: str) -> FastAPI:
    """首次访问 main:app 时创建默认应用，兼容 uvicorn 启动入口。"""
    if name != "app":
        raise AttributeError(name)
    application = create_app()
    globals()["app"] = application
    return application
