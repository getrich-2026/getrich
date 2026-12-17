"""按 API 和 worker 的需要显式加载并组装配置。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from gr_data.config import PostgresConfig, load_postgres
from gr_tools.config import (
    Environment,
    LoggingConfig,
    SettingsError,
    load_environment,
    parse_bool,
    warn_config,
)


@dataclass(frozen=True)
class BacktestStorageConfig:
    """回测产物的存储根目录，也是下载路径的允许范围。

    相对路径以项目根目录解析，严格模式下路径不存在会报错。
    """

    artifact_dir: Path

    @classmethod
    def from_env(
        cls, project_root: Path, strict: bool, environ: Mapping[str, str] | None = None
    ) -> BacktestStorageConfig:
        source = os.environ if environ is None else environ
        raw = source.get("BACKTEST_ARTIFACT_DIR", "tmp/artifacts")
        path = Path(raw) if raw else Path("tmp/artifacts")
        if not path.is_absolute():
            path = project_root / path
        if not path.exists():
            warn_config(f"Backtest artifact dir does not exist: {path}", strict)
        return cls(artifact_dir=path)


@dataclass(frozen=True)
class WebConfig:
    """Web 服务的认证、跨域、安全策略和诊断配置。"""

    host: str
    port: int
    cors_origins: tuple[str, ...]
    jwt_secret: str = field(repr=False)
    jwt_expire_minutes: int
    jwt_refresh_expire_hours: int
    csp_policy: str
    # 仅开发环境可启用，缺少 Bearer token 时信任 X-User-Id。
    allow_mock_auth: bool = False
    diagnosis_publications_enabled: bool = False
    v1_diagnosis_only: bool = False
    allow_guest_auth: bool = False
    guest_rate_limit_per_hour: int = 10
    guest_refresh_expire_days: int = 45
    trust_proxy_headers: bool = False

    @classmethod
    def from_env(cls, strict: bool, environ: Mapping[str, str] | None = None) -> WebConfig:
        source = os.environ if environ is None else environ

        def positive_int(name: str, default: int) -> int:
            try:
                value = int(source.get(name, str(default)))
            except (ValueError, TypeError):
                value = 0
            if value <= 0:
                warn_config(f"{name} must be a positive integer", strict)
                return default
            return value

        host = source.get("WEB_HOST", "0.0.0.0") or "0.0.0.0"
        port_str = source.get("WEB_PORT", "8000")
        origins_str = source.get("WEB_CORS_ORIGINS", "http://localhost:5173") or ""
        jwt_secret = (
            source.get("JWT_SECRET", "getrich-dev-secret-change-in-prod")
            or "getrich-dev-secret-change-in-prod"
        )
        jwt_expire_str = source.get("JWT_EXPIRE_MINUTES", "1440")  # 24 小时
        jwt_refresh_expire_str = source.get("JWT_REFRESH_EXPIRE_HOURS", "168")  # 7 天
        # 默认规则兼容本地开发，部署时可通过 CSP_POLICY 覆盖。
        csp_policy = (
            source.get(
                "CSP_POLICY",
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: https:; "
                "font-src 'self' data:; "
                "connect-src 'self' ws: wss: http://localhost:* http://127.0.0.1:*; "
                "frame-ancestors 'none'; "
                "base-uri 'self'; "
                "form-action 'self'",
            )
            or ""
        )

        try:
            port = int(port_str)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            warn_config("Invalid WEB_PORT", strict)
            port = 8000

        try:
            jwt_expire_minutes = int(jwt_expire_str)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            jwt_expire_minutes = 1440

        try:
            jwt_refresh_expire_hours = int(jwt_refresh_expire_str)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            jwt_refresh_expire_hours = 168

        cors_origins = tuple(o.strip() for o in origins_str.split(",") if o.strip())

        return cls(
            host=host,
            port=port,
            cors_origins=cors_origins,
            jwt_secret=jwt_secret,
            jwt_expire_minutes=jwt_expire_minutes,
            jwt_refresh_expire_hours=jwt_refresh_expire_hours,
            csp_policy=csp_policy,
            diagnosis_publications_enabled=parse_bool(
                source.get("GETRICH_DIAG_PUBLICATIONS_ENABLED"),
                name="GETRICH_DIAG_PUBLICATIONS_ENABLED",
            ),
            v1_diagnosis_only=parse_bool(
                source.get("GETRICH_V1_DIAGNOSIS_ONLY"),
                name="GETRICH_V1_DIAGNOSIS_ONLY",
            ),
            allow_guest_auth=parse_bool(
                source.get("GETRICH_ALLOW_GUEST_AUTH"), name="GETRICH_ALLOW_GUEST_AUTH"
            ),
            trust_proxy_headers=parse_bool(
                source.get("GETRICH_TRUST_PROXY_HEADERS"), name="GETRICH_TRUST_PROXY_HEADERS"
            ),
            guest_rate_limit_per_hour=positive_int("GETRICH_GUEST_RATE_LIMIT_PER_HOUR", 10),
            guest_refresh_expire_days=positive_int("GETRICH_GUEST_REFRESH_EXPIRE_DAYS", 45),
            allow_mock_auth=parse_bool(
                source.get("GETRICH_ALLOW_MOCK_AUTH"), name="GETRICH_ALLOW_MOCK_AUTH"
            ),
        )


@dataclass(frozen=True)
class WorkerConfig:
    """回测任务执行配置。

    ``inproc`` 在 API 进程内执行，``celery`` 将任务投递给独立 worker，默认使用 Redis。
    """

    backend: str
    broker_url: str = field(repr=False)
    result_backend: str = field(repr=False)
    flower_url: str = field(repr=False)

    @classmethod
    def from_env(cls, strict: bool, environ: Mapping[str, str] | None = None) -> WorkerConfig:
        source = os.environ if environ is None else environ
        backend = (source.get("GETRICH_WORKER_BACKEND", "inproc") or "inproc").lower()
        if backend not in ("inproc", "celery"):
            warn_config("Invalid GETRICH_WORKER_BACKEND; falling back to inproc", strict)
            backend = "inproc"
        broker_url = (
            source.get("GETRICH_BROKER_URL", "redis://localhost:6379/0")
            or "redis://localhost:6379/0"
        )
        result_backend = source.get("GETRICH_RESULT_BACKEND", broker_url) or broker_url
        flower_url = (
            source.get("GETRICH_FLOWER_URL", "http://localhost:5555") or "http://localhost:5555"
        )
        return cls(
            backend=backend,
            broker_url=broker_url,
            result_backend=result_backend,
            flower_url=flower_url,
        )


@dataclass(frozen=True)
class WorkerSettings:
    """API 与后台任务共用的日志、PostgreSQL、执行后端和产物配置。"""

    root: Path
    logging: LoggingConfig
    postgres: PostgresConfig
    worker: WorkerConfig
    backtest_storage: BacktestStorageConfig


@dataclass(frozen=True)
class ApiSettings(WorkerSettings):
    """在共用配置上补充应用环境、Web 配置、管理员名单和支付回调密钥。"""

    env: str
    web: WebConfig
    admin_user_ids: frozenset[str] = frozenset()
    payment_webhook_secret: str = field(default="", repr=False)

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"


def load_worker_settings(environment: Environment | None = None) -> WorkerSettings:
    """读取或接收一个环境快照，组装 worker 所需配置。"""
    env = environment if environment is not None else load_environment()
    return WorkerSettings(
        root=env.root,
        logging=LoggingConfig.from_env(env.root, env.values),
        postgres=load_postgres(env),
        worker=WorkerConfig.from_env(env.strict, env.values),
        backtest_storage=BacktestStorageConfig.from_env(env.root, env.strict, env.values),
    )


def load_api_settings(environment: Environment | None = None) -> ApiSettings:
    """应用创建时加载独立配置，并校验当前环境的 Web 安全要求。"""
    env = environment if environment is not None else load_environment()
    app_env = env.values.get("APP_ENV", "dev").strip().lower()
    web = WebConfig.from_env(env.strict, env.values)
    if web.allow_mock_auth and web.allow_guest_auth:
        raise SettingsError(
            "GETRICH_ALLOW_MOCK_AUTH and GETRICH_ALLOW_GUEST_AUTH cannot both be enabled"
        )
    if web.allow_mock_auth and app_env != "dev":
        # 认证限制独立于 STRICT_MODE。
        raise SettingsError("GETRICH_ALLOW_MOCK_AUTH is only allowed when APP_ENV=dev")
    if app_env not in {"dev", "staging", "prod"}:
        raise SettingsError("APP_ENV must be dev, staging or prod")
    if app_env != "dev":
        secret = web.jwt_secret.strip().lower()
        if secret in ("", "getrich-dev-secret-change-in-prod") or secret.startswith("change-me"):
            raise SettingsError("JWT_SECRET must be explicitly configured outside dev")
        if not env.values.get("WEB_CORS_ORIGINS", "").strip() or not web.cors_origins:
            raise SettingsError("WEB_CORS_ORIGINS must be explicitly configured outside dev")
        if "*" in web.cors_origins:
            raise SettingsError("WEB_CORS_ORIGINS must use explicit origins outside dev")
        if any(
            urlsplit(origin).scheme not in {"http", "https"} or not urlsplit(origin).hostname
            for origin in web.cors_origins
        ):
            raise SettingsError("WEB_CORS_ORIGINS requires http/https origins with a hostname")
    if app_env == "prod" and any(
        urlsplit(origin).hostname in {"localhost", "127.0.0.1", "::1"}
        for origin in web.cors_origins
    ):
        raise SettingsError("WEB_CORS_ORIGINS must not include local origins in prod")
    common = load_worker_settings(env)
    return ApiSettings(
        root=common.root,
        logging=common.logging,
        postgres=common.postgres,
        worker=common.worker,
        backtest_storage=common.backtest_storage,
        env=app_env,
        payment_webhook_secret=env.values.get("PAYMENT_WEBHOOK_SECRET", ""),
        web=web,
        admin_user_ids=frozenset(
            x.strip() for x in env.values.get("GETRICH_ADMIN_USER_IDS", "").split(",") if x.strip()
        ),
    )
