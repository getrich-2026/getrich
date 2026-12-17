"""FastAPI 公共依赖。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, TypeAlias
from uuid import UUID, uuid4

import anyio
import psycopg
from fastapi import Depends, Header, Query, Request
from gr_api.auth import verify_token
from gr_api.config import ApiSettings
from gr_api.errors import ApiError, Forbidden, Unauthorized
from gr_api.logging_middleware import get_current_request_id
from gr_api.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    PageParams,
    make_page_params,
)
from gr_data.db import pg_pool
from psycopg.pq import TransactionStatus
from psycopg_pool import PoolTimeout


if TYPE_CHECKING:
    from gr_data.db import DictConnection


logger = logging.getLogger(__name__)


def get_settings(request: Request) -> ApiSettings:
    """读取所属应用的配置，避免请求之间共享全局配置。"""
    return request.app.state.settings


async def get_db() -> AsyncIterator[DictConnection]:
    """提供一个数据库连接（请求级别），用完自动归还连接池。"""
    borrowed = False
    try:
        async with pg_pool.connection() as conn:
            borrowed = True
            yield conn
    except RuntimeError as exc:
        if borrowed:
            raise
        logger.error("database pool unavailable: error_type=%s", type(exc).__name__)
        raise ApiError("database service unavailable", http_status=503, code=5030) from exc


# ---------------------------------------------------------------------------
# JWT auth helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserAccountStatus:
    """从同一次数据库读取取得的账号权限状态。"""

    is_active: bool
    is_guest: bool


ActiveUserChecker: TypeAlias = Callable[[UUID], Awaitable[UserAccountStatus | bool]]
_LOOKUP_ERRORS = (PoolTimeout, psycopg.Error, TimeoutError)
_QUERY_TIMEOUT = 4.0
_CLEANUP_TIMEOUT = 5.0
_pending_returns: set[asyncio.Task[object]] = set()


def _return_finished(task: asyncio.Task[object]) -> None:
    """回收超过请求等待上限的后台任务，避免事件循环输出未处理异常正文。"""
    _pending_returns.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("active user lookup failed: error_type=%s", type(error).__name__)


async def _finish_transaction(conn: DictConnection, *, commit: bool) -> None:
    if commit:
        await conn.commit()
    elif not conn.closed and conn.info.transaction_status != TransactionStatus.IDLE:
        await conn.rollback()
    if not conn.closed and conn.info.transaction_status != TransactionStatus.IDLE:
        raise psycopg.OperationalError("authentication transaction did not finish")


async def _release_lookup(conn: DictConnection, *, discard: bool) -> None:
    """只归还空闲或已关闭的连接。坏连接由池补齐槽位。"""
    if discard:
        await conn.close()
    try:
        await pg_pool.putconn(conn)
    except _LOOKUP_ERRORS:
        await conn.close()
        await pg_pool.putconn(conn)
        raise


async def _cleanup_lookup(
    conn: DictConnection,
    *,
    state: dict[str, bool],
    error: BaseException | None,
    query_task: asyncio.Task[UserAccountStatus],
    query_timed_out: bool = False,
) -> None:
    """请求方独立计时，查询取消或事务退出期间驱动继续等待 I/O 也不能延长清理预算。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CLEANUP_TIMEOUT
    cancelled = error if isinstance(error, asyncio.CancelledError) else None

    async def wait_until_deadline(
        task: asyncio.Task[object], *, suppress_errors: bool = False
    ) -> None:
        nonlocal cancelled
        while not task.done():
            try:
                # wait 不会像 wait_for 那样等待驱动响应取消。剩余时间为零时也让
                # 归还任务先执行 close（本池的 psycopg close 直接调用 PQfinish）。
                await asyncio.wait({task}, timeout=max(0, deadline - loop.time()))
            except asyncio.CancelledError as exc:
                cancelled = exc
            if not task.done() and loop.time() >= deadline:
                _pending_returns.add(task)
                task.add_done_callback(_return_finished)
                raise TimeoutError
        if suppress_errors:
            if not task.cancelled():
                task.exception()
        else:
            task.result()

    try:
        with anyio.CancelScope(shield=True):
            discard = True
            try:
                if not query_task.done():
                    # 查询超时或请求取消后，驱动可能仍在等待服务器取消响应；
                    # 将收尾严格纳入统一清理截止时间，超时即关闭连接并替换槽位。
                    await wait_until_deadline(query_task, suppress_errors=True)
                if state["started"] and not query_timed_out:
                    finish = asyncio.create_task(_finish_transaction(conn, commit=error is None))
                    try:
                        await wait_until_deadline(finish)
                    except TimeoutError:
                        finish.cancel()
                        raise
                    discard = False
            finally:
                # 池等待归还锁之前已清除连接的池标记，超时只能让原归还继续，
                # 不能中断或二次归还。超时的事务或查询任务本身不持有归还权。
                await wait_until_deadline(
                    asyncio.create_task(_release_lookup(conn, discard=discard))
                )
    finally:
        if cancelled is not None:
            raise cancelled
        await anyio.lowlevel.checkpoint_if_cancelled()


async def _execute_lookup_query(
    conn: DictConnection, user_id: UUID, state: dict[str, bool]
) -> UserAccountStatus:
    # 池默认关闭 autocommit，第一条 SET 会先发 BEGIN。显式提交/回滚，避免
    # transaction() 在 BEGIN 取消时遗留嵌套计数，或在回滚失败时记录异常正文。
    await conn.execute("SET TRANSACTION READ ONLY")
    state["started"] = True
    await conn.execute("SET LOCAL statement_timeout = '3s'")
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT is_active, is_guest FROM app.users WHERE id = %(user_id)s",
            {"user_id": user_id},
        )
        row = await cur.fetchone()
    if row is None:
        return UserAccountStatus(False, False)
    return UserAccountStatus(row["is_active"] is True, row["is_guest"] is True)


async def _query_user_active(conn: DictConnection, user_id: UUID) -> UserAccountStatus:
    state = {"started": False}
    query_task = asyncio.create_task(_execute_lookup_query(conn, user_id, state))
    error: BaseException | None = None
    query_timed_out = False
    try:
        done, _ = await asyncio.wait({query_task}, timeout=_QUERY_TIMEOUT)
        if query_task not in done:
            query_timed_out = True
            query_task.cancel()
            raise TimeoutError("authentication query timed out")
        return query_task.result()
    except BaseException as exc:
        error = exc
        if not query_task.done():
            query_task.cancel()
        raise
    finally:
        await _cleanup_lookup(
            conn,
            state=state,
            error=error,
            query_task=query_task,
            query_timed_out=query_timed_out,
        )


async def _account_status(user_id: UUID) -> UserAccountStatus:
    """用独立短只读事务校验账号，业务依赖随后借到的连接必须仍为空闲状态。"""
    task = asyncio.current_task()
    before = task.cancelling() if task else 0
    try:
        conn = await pg_pool.getconn(timeout=3.0)
    except (RuntimeError, *_LOOKUP_ERRORS) as exc:
        failure = exc
    else:
        try:
            return await _query_user_active(conn, user_id)
        except _LOOKUP_ERRORS as exc:
            failure = exc

    # 驱动在取消后的收尾期间可能改抛 OperationalError。优先保留原请求的取消。
    await anyio.lowlevel.checkpoint_if_cancelled()
    if task and task.cancelling() > before:
        raise asyncio.CancelledError
    logger.error("active user lookup failed: error_type=%s", type(failure).__name__)
    raise ApiError("authentication service unavailable", http_status=503, code=5030) from failure


async def is_user_active(user_id: UUID) -> bool:
    return (await _account_status(user_id)).is_active


async def get_active_user_checker() -> ActiveUserChecker:
    """仅提供校验函数，匿名请求不借连接。"""
    return _account_status


def _extract_bearer_token(request: Request) -> str | None:
    """只要尝试 Bearer 认证，就不能退回匿名或开发身份。"""
    headers = request.headers.getlist("authorization")
    if len(headers) > 1:
        raise Unauthorized("invalid or expired token")
    parts = headers[0].split() if headers else []
    if not parts or parts[0].lower() != "bearer":
        return None
    if len(parts) != 2 or not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", parts[1], re.ASCII):
        raise Unauthorized("invalid or expired token")
    return parts[1]


async def _authenticate_user(
    request: Request,
    active_checker: Annotated[ActiveUserChecker, Depends(get_active_user_checker)],
) -> str | None:
    """优先校验 JWT 和账号状态。无 Bearer 时才允许开发身份或匿名。"""
    token = _extract_bearer_token(request)
    if token is not None:
        secret = get_settings(request).web.jwt_secret
        try:
            payload = verify_token(token, secret)
            sub = payload.get("sub")
            if not isinstance(sub, str) or not sub:
                raise ValueError("invalid subject")
            parsed_uid = UUID(sub)
        except ValueError as exc:
            raise Unauthorized("invalid or expired token") from exc
        status = await active_checker(parsed_uid)
        if isinstance(status, bool):
            status = UserAccountStatus(status, False)
        if not status.is_active:
            raise Unauthorized("user account is inactive or not found")
        if status.is_guest and not get_settings(request).web.allow_guest_auth:
            raise Unauthorized("guest access is disabled")
        request.state.authenticated_is_guest = status.is_guest
        uid_str = str(parsed_uid)
        request.state.authenticated_user_id = uid_str
        return uid_str

    # 开发期 mock 认证：任何人都能伪造该头，只在 GETRICH_ALLOW_MOCK_AUTH 开启时信任。
    x_user_id = request.headers.get("X-User-Id")
    if x_user_id and get_settings(request).web.allow_mock_auth:
        request.state.authenticated_is_guest = False
        request.state.authenticated_user_id = x_user_id
        return x_user_id
    return None


async def get_current_user(
    request: Request, user_id: Annotated[str | None, Depends(_authenticate_user)]
) -> str | None:
    """常规业务默认拒绝游客，包括支持匿名访问的回测和订阅接口。"""
    if getattr(request.state, "authenticated_is_guest", False):
        raise Forbidden("guest accounts cannot access this resource")
    return user_id


async def require_diagnosis_user(
    user_id: Annotated[str | None, Depends(_authenticate_user)],
) -> str:
    """仅诊断和前端埋点允许通过实时校验的游客。"""
    if not user_id:
        raise Unauthorized("auth required: please log in")
    return user_id


async def require_user(user_id: Annotated[str | None, Depends(get_current_user)]) -> str:
    """要求已登录（JWT，或 dev 开启 mock 认证时的 X-User-Id 头），返回用户 UUID。"""
    if not user_id:
        raise Unauthorized("auth required: please log in")
    return user_id


async def require_admin(
    settings: Annotated[ApiSettings, Depends(get_settings)],
    user_id: str = Depends(require_user),
) -> str:
    """要求当前用户具备后台导入权限。

    开发环境允许已登录用户访问，生产环境必须通过
    ``GETRICH_ADMIN_USER_IDS`` 显式配置管理员用户 ID。
    """
    admin_ids = settings.admin_user_ids
    if user_id in admin_ids:
        return user_id
    if settings.is_dev:
        return user_id

    raise Forbidden("admin permission required")


async def request_id(x_request_id: str | None = Header(default=None)) -> str:
    """获取或生成本次请求的 request_id。"""
    current = get_current_request_id()
    return current if current != "-" else x_request_id or uuid4().hex


def page_dep(
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    limit: int | None = Query(None, alias="limit", ge=1, le=MAX_PAGE_SIZE),
) -> PageParams:
    """Pagination dependency.

    Accepts both ``page_size`` (canonical) and ``limit`` (frontend alias used
    by ``frontend/src/api/orders.ts`` and similar modules). When ``limit`` is
    provided, it overrides ``page_size``.
    """
    effective_size = limit if limit is not None else page_size
    return make_page_params(page=page, page_size=effective_size)


__all__ = [
    "ActiveUserChecker",
    "UserAccountStatus",
    "require_diagnosis_user",
    "is_user_active",
    "get_active_user_checker",
    "get_db",
    "get_current_user",
    "require_user",
    "require_admin",
    "request_id",
    "page_dep",
    "Depends",
]
