"""认证路由：登录、注册、内测游客签发与令牌轮换。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import bcrypt
import psycopg
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.routing import APIRoute
from gr_api.auth import create_token
from gr_api.config import ApiSettings, WebConfig
from gr_api.deps import get_db, get_settings, request_id
from gr_api.errors import ApiError, BadRequest, Forbidden, TooManyRequests, Unauthorized
from gr_api.rate_limit import resolve_client_ip
from gr_api.response import success
from gr_api.services import telemetry as telemetry_svc
from gr_data.db import DictConnection
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field


logger = logging.getLogger(__name__)


class AuthRoute(APIRoute):
    """在路由边界同时捕获依赖借还连接和事务执行阶段的数据库错误。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def wrapped(request: Request) -> Response:
            try:
                return await handler(request)
            except (PoolTimeout, psycopg.Error, TimeoutError) as exc:
                logger.error(
                    "auth route db error: path=%s error_type=%s",
                    request.url.path,
                    type(exc).__name__,
                )
                raise ApiError(
                    "authentication service unavailable", http_status=503, code=5030
                ) from exc

        return wrapped


router = APIRouter(prefix="/auth", tags=["auth"], route_class=AuthRoute)


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    name: str = Field(default="", max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(..., min_length=1)


# ---------------------------------------------------------------------------
# Refresh token helpers (stdlib SHA-256 hashing, keep raw tokens off disk)
# ---------------------------------------------------------------------------


def _hash_token(token: str) -> str:
    """SHA-256 hex digest — stored in DB, never the raw token."""
    return hashlib.sha256(token.encode()).hexdigest()


def _hash_password(password: str) -> str:
    """使用 bcrypt 计算密码哈希（供线程池调用，避免阻塞事件循环）。"""
    return bcrypt.hashpw(
        password.encode("utf-8"),
        bcrypt.gensalt(rounds=12),
    ).decode("utf-8")


async def _insert_refresh_token(
    cur: psycopg.AsyncCursor[dict[str, Any]], user_id: str, expire_seconds: int
) -> str:
    """只存哈希，事务由调用方控制。"""
    raw = secrets.token_hex(32)
    await cur.execute(
        """
        INSERT INTO app.refresh_tokens (user_id, token_hash, expires_at)
        VALUES (%(user_id)s, %(token_hash)s, NOW() + INTERVAL '1 second' * %(expire_seconds)s)
        """,
        {"user_id": user_id, "token_hash": _hash_token(raw), "expire_seconds": expire_seconds},
    )
    return raw


async def _delete_user_refresh_tokens(
    cur: psycopg.AsyncCursor[dict[str, Any]], user_id: str
) -> None:
    await cur.execute(
        "DELETE FROM app.refresh_tokens WHERE user_id = %(user_id)s", {"user_id": user_id}
    )


async def create_refresh_token(user_id: str, db: DictConnection, web: WebConfig) -> str:
    """为正式用户写入并提交刷新凭证。"""
    async with db.cursor() as cur:
        raw = await _insert_refresh_token(cur, user_id, web.jwt_refresh_expire_hours * 3600)
    await db.commit()
    return raw


async def revoke_refresh_tokens(user_id: str, db: DictConnection) -> None:
    """撤销该用户的全部刷新凭证并提交。"""
    async with db.cursor() as cur:
        await _delete_user_refresh_tokens(cur, user_id)
    await db.commit()


# ---------------------------------------------------------------------------
# Login helper: try user_auth first, fallback to users.email
# ---------------------------------------------------------------------------


async def _authenticate_via_user_auth(db: DictConnection, email: str) -> dict | None:
    """Query ``app.user_auth`` for active email+password login.

    Returns a dict with keys ``user_id``, ``credential``, ``name`` when an
    active user row with a non-NULL credential exists. Returns ``None`` when
    the email has no active password-based auth.
    """
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT ua.user_id, ua.credential,
                   COALESCE(u.display_name, u.name, '') AS name
            FROM app.user_auth ua
            JOIN app.users u ON u.id = ua.user_id
            WHERE ua.auth_type = 'email'
              AND ua.identifier = %(email)s
              AND ua.credential IS NOT NULL
              AND u.is_active = TRUE AND u.is_guest = FALSE
            """,
            {"email": email},
        )
        return await cur.fetchone()


async def _authenticate_via_users_fallback(db: DictConnection, email: str) -> dict | None:
    """Fallback: query ``app.users.email`` for dev accounts (legacy)."""
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT id, email, password, name FROM app.users"
            " WHERE email = %(email)s AND is_active = TRUE"
            " AND is_guest = FALSE AND password IS NOT NULL",
            {"email": email},
        )
        return await cur.fetchone()


# ---------------------------------------------------------------------------
# POST /v1/auth/login
# ---------------------------------------------------------------------------


@router.post("/login")
async def login(
    body: LoginRequest,
    # scope="function" 确保 handler 返回后即归还数据库连接，避免后台埋点在单槽池下自锁。
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
    settings: ApiSettings = Depends(get_settings),
    # 必须保持裸 BackgroundTasks 注解（不可改为 Union）以触发 FastAPI 自动注入，
    # 同时保留默认 None 以兼容单测直接按关键字调用 login()。
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
):
    """Authenticate with email + password, return a JWT access token.

    Two-path resolution:
    1. Primary: ``user_auth`` table (production schema).
    2. Fallback: ``users.email`` (legacy dev accounts via ALTER-added columns).
    """
    email_normalized = body.email.strip().lower()
    password_bytes = body.password.encode("utf-8")

    # Path 1: user_auth (production)
    auth_row = await _authenticate_via_user_auth(db, email_normalized)

    if auth_row is not None:
        # Verify password against bcrypt hash in user_auth.credential
        hash_bytes = auth_row["credential"].encode("utf-8")
        if not await asyncio.to_thread(bcrypt.checkpw, password_bytes, hash_bytes):
            raise Unauthorized("invalid email or password")

        user_id = str(auth_row["user_id"])
        name = str(auth_row["name"])
        token = create_token(
            {"sub": user_id, "email": email_normalized, "name": name},
            settings.web.jwt_secret,
            expires_in=settings.web.jwt_expire_minutes * 60,
        )
        refresh_token_val = await create_refresh_token(user_id, db, settings.web)
        if background_tasks is not None:
            background_tasks.add_task(
                telemetry_svc.record_server_event_detached,
                event_name="auth.login",
                user_id=user_id,
                request_id=rid,
            )

        return success(
            {
                "access_token": token,
                "refresh_token": refresh_token_val,
                "token_type": "bearer",
                "user": {
                    "id": user_id,
                    "email": email_normalized,
                    "name": name,
                },
            },
            rid,
        )

    # Path 2: users.email fallback (legacy dev accounts)
    user_row = await _authenticate_via_users_fallback(db, email_normalized)
    if user_row is None:
        raise Unauthorized("invalid email or password")

    hash_bytes = user_row["password"].encode("utf-8")
    if not await asyncio.to_thread(bcrypt.checkpw, password_bytes, hash_bytes):
        raise Unauthorized("invalid email or password")

    user_id = str(user_row["id"])
    token = create_token(
        {"sub": user_id, "email": user_row["email"], "name": user_row["name"]},
        settings.web.jwt_secret,
        expires_in=settings.web.jwt_expire_minutes * 60,
    )
    refresh_token_val = await create_refresh_token(user_id, db, settings.web)
    if background_tasks is not None:
        background_tasks.add_task(
            telemetry_svc.record_server_event_detached,
            event_name="auth.login",
            user_id=user_id,
            request_id=rid,
        )

    return success(
        {
            "access_token": token,
            "refresh_token": refresh_token_val,
            "token_type": "bearer",
            "user": {
                "id": user_id,
                "email": user_row["email"],
                "name": user_row["name"],
            },
        },
        rid,
    )


# ---------------------------------------------------------------------------
# POST /v1/auth/register
# ---------------------------------------------------------------------------


@router.post("/register")
async def register(
    body: RegisterRequest,
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
    settings: ApiSettings = Depends(get_settings),
    # 同 login：保持裸 BackgroundTasks 注解供 FastAPI 注入，默认 None 兼容直接调用测试。
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
):
    """Register a new user account. Returns a JWT so the user is logged in immediately.

    Writes to both ``users`` (profile) and ``user_auth`` (credential) tables.
    """
    email_lower = body.email.strip().lower()

    async with db.cursor() as cur:
        # Check uniqueness in user_auth (primary auth source)
        await cur.execute(
            "SELECT id FROM app.user_auth WHERE auth_type = 'email' AND identifier = %(email)s",
            {"email": email_lower},
        )
        if await cur.fetchone() is not None:
            raise BadRequest("an account with this email already exists")

        # Also check users.email fallback (legacy dev accounts)
        await cur.execute(
            "SELECT id FROM app.users WHERE email = %(email)s",
            {"email": email_lower},
        )
        if await cur.fetchone() is not None:
            raise BadRequest("an account with this email already exists")

        # Hash password off the event loop
        password_hash = await asyncio.to_thread(_hash_password, body.password)

        # 011要求email/password非空；与user_auth保存同一规范邮箱和bcrypt值。
        await cur.execute(
            """
            INSERT INTO app.users (email, password, name)
            VALUES (%(email)s, %(credential)s, %(name)s)
            RETURNING id
            """,
            {
                "email": email_lower,
                "credential": password_hash,
                "name": body.name.strip(),
            },
        )
        new_user = await cur.fetchone()
        assert new_user is not None
        user_id = str(new_user["id"])

        # Insert into user_auth (credential)
        await cur.execute(
            """
            INSERT INTO app.user_auth (user_id, auth_type, identifier, credential, verified)
            VALUES (%(user_id)s, 'email', %(email)s, %(credential)s, TRUE)
            """,
            {
                "user_id": user_id,
                "email": email_lower,
                "credential": password_hash,
            },
        )
        await db.commit()

    # Generate tokens (auto-login)
    token = create_token(
        {"sub": user_id, "email": email_lower, "name": body.name.strip()},
        settings.web.jwt_secret,
        expires_in=settings.web.jwt_expire_minutes * 60,
    )
    refresh_token_val = await create_refresh_token(user_id, db, settings.web)
    if background_tasks is not None:
        background_tasks.add_task(
            telemetry_svc.record_server_event_detached,
            event_name="auth.register",
            user_id=user_id,
            request_id=rid,
        )

    return success(
        {
            "access_token": token,
            "refresh_token": refresh_token_val,
            "token_type": "bearer",
            "user": {
                "id": user_id,
                "email": email_lower,
                "name": body.name.strip(),
            },
        },
        rid,
        message="registration successful",
    )


async def guard_guest_creation(
    request: Request, settings: ApiSettings = Depends(get_settings)
) -> None:
    """先检查开关和配额，拒绝的请求不占用业务连接。"""
    if not settings.web.allow_guest_auth:
        raise Forbidden("guest access is disabled")
    ip = resolve_client_ip(request, settings.web.trust_proxy_headers)
    retry_after = request.app.state.guest_rate_limiter.check_and_record(ip)
    if retry_after is not None:
        raise TooManyRequests(
            "guest rate limit exceeded", headers={"Retry-After": str(retry_after)}
        )


async def _issue_session(
    cur: psycopg.AsyncCursor[dict[str, Any]],
    web: WebConfig,
    user_id: str,
    name: str,
    is_guest: bool,
) -> dict[str, Any]:
    """在当前事务内签发会话，游客凭证使用独立留存窗口。"""
    seconds = (
        web.guest_refresh_expire_days * 86400 if is_guest else web.jwt_refresh_expire_hours * 3600
    )
    token = create_token(
        {"sub": user_id, "name": name, "is_guest": is_guest},
        web.jwt_secret,
        expires_in=web.jwt_expire_minutes * 60,
    )
    return {
        "access_token": token,
        "refresh_token": await _insert_refresh_token(cur, user_id, seconds),
        "token_type": "bearer",
        "user": {"id": user_id, "name": name, "is_guest": is_guest},
    }


@router.post("/guest", dependencies=[Depends(guard_guest_creation)])
async def guest(
    response: Response,
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
    settings: ApiSettings = Depends(get_settings),
) -> dict[str, Any]:
    """原子创建游客账号和凭证，无密码登录入口，不产生注册或登录事件。"""
    uid = uuid4()
    name = "内测访客"
    async with db.transaction(), db.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.users (id, email, password, name, is_active, is_internal, is_guest)
            VALUES (%(id)s, %(email)s, '!guest-login-disabled', %(name)s, TRUE, FALSE, TRUE)
            """,
            {"id": uid, "email": f"guest-{uid.hex}@guest.getrich.local", "name": name},
        )
        session = await _issue_session(cur, settings.web, str(uid), name, True)
    response.headers["Cache-Control"] = "no-store"
    return success(session, rid)


@router.post("/refresh")
async def refresh(
    body: RefreshRequest,
    response: Response,
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
    settings: ApiSettings = Depends(get_settings),
) -> dict[str, Any]:
    """锁住旧令牌并原子轮换，并发请求等待后只能看到已提交的状态。"""
    async with db.transaction(), db.cursor() as cur:
        await cur.execute(
            """
            SELECT rt.id AS rt_id, rt.expires_at, u.id AS user_id,
                   COALESCE(u.display_name, u.name, '') AS name, u.is_active, u.is_guest
            FROM app.refresh_tokens rt
            JOIN app.users u ON u.id = rt.user_id
            WHERE rt.token_hash = %(token_hash)s
            FOR UPDATE OF rt
            """,
            {"token_hash": _hash_token(body.refresh_token)},
        )
        row = await cur.fetchone()
        if (
            row is None
            or row["is_active"] is not True
            or row["expires_at"] <= datetime.now(UTC)
            or (row["is_guest"] and not settings.web.allow_guest_auth)
        ):
            raise Unauthorized("invalid or expired refresh token")
        user_id = str(row["user_id"])
        await _delete_user_refresh_tokens(cur, user_id)
        session = await _issue_session(cur, settings.web, user_id, row["name"], row["is_guest"])
    response.headers["Cache-Control"] = "no-store"
    return success(session, rid)
