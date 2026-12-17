"""A07、A08：仅替换数据库连接，使用 psycopg_pool 真实的单槽队列和归还锁。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID

import anyio
import psycopg
import pytest
from gr_api import deps
from gr_api.errors import ApiError
from psycopg.pq import TransactionStatus
from psycopg_pool import AsyncConnectionPool


pytestmark = pytest.mark.anyio
UID = UUID(int=1)


def _connection() -> MagicMock:
    conn = MagicMock(closed=False, execute=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    conn.pgconn.transaction_status = TransactionStatus.IDLE
    conn.info = conn.pgconn
    conn.cursor.return_value.__aenter__.return_value.fetchone.return_value = {
        "is_active": True,
        "is_guest": False,
    }

    async def close() -> None:
        conn.closed = True
        conn.pgconn.transaction_status = TransactionStatus.UNKNOWN

    conn.close = AsyncMock(side_effect=close)
    return conn


@pytest.fixture
async def slot(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncConnectionPool, MagicMock]]:
    conn = _connection()
    monkeypatch.setattr(
        psycopg.AsyncConnection, "connect", AsyncMock(side_effect=[conn, _connection()])
    )
    pool: AsyncConnectionPool = AsyncConnectionPool(min_size=1, max_size=1, open=False)
    await pool.open(wait=True, timeout=1)
    monkeypatch.setattr(deps, "pg_pool", pool)
    try:
        yield pool, conn
    finally:
        await pool.close()


@pytest.mark.parametrize(
    "row,active",
    [
        (None, False),
        ({"is_active": False, "is_guest": False}, False),
        ({"is_active": True, "is_guest": False}, True),
        ({"is_active": True, "is_guest": True}, True),
    ],
)
async def test_lookup_transaction(slot, row, active: bool) -> None:
    pool, conn = slot
    cur = conn.cursor.return_value.__aenter__.return_value
    cur.fetchone.return_value = row
    assert await deps.is_user_active(UID) is active
    conn.commit.assert_awaited_once_with()
    conn.rollback.assert_not_awaited()
    assert conn.execute.await_args_list == [
        call("SET TRANSACTION READ ONLY"),
        call("SET LOCAL statement_timeout = '3s'"),
    ]
    cur.execute.assert_awaited_once_with(
        "SELECT is_active, is_guest FROM app.users WHERE id = %(user_id)s", {"user_id": UID}
    )
    assert pool.get_stats()["pool_available"] == 1


@pytest.mark.parametrize("phase", ["wait", "query", "exit", "return"])
@pytest.mark.parametrize("source", ["asyncio", "anyio"])
async def test_cancel_preserves_slot(slot, phase: str, source: str) -> None:
    pool, conn = slot
    reached = asyncio.Event()
    resume = asyncio.Event()
    scope = anyio.CancelScope()

    async def block(*args: object) -> None:
        reached.set()
        await resume.wait()

    held = None
    if phase == "wait":
        held = await pool.getconn()
    elif phase == "query":
        conn.info.transaction_status = TransactionStatus.INTRANS

        async def rollback() -> None:
            conn.info.transaction_status = TransactionStatus.IDLE

        conn.rollback.side_effect = rollback
        conn.cursor.return_value.__aenter__.return_value.execute.side_effect = block
    elif phase == "exit":
        conn.commit.side_effect = block
    else:
        # 在事务退出时占住实际池锁，直到 putconn 已进入 _add_to_pool 才取消。
        async def lock_pool(*args: object) -> None:
            await pool._lock.acquire()
            reached.set()

        conn.commit.side_effect = lock_pool

    async def request() -> None:
        with scope, pytest.raises(asyncio.CancelledError):
            await deps.is_user_active(UID)

    async with asyncio.timeout(2):
        task = asyncio.create_task(request())
        if phase == "wait":
            while not pool.get_stats()["requests_waiting"]:
                await asyncio.sleep(0)
        else:
            await reached.wait()
        if phase == "return":
            while conn._pool is not None:
                await asyncio.sleep(0)
        try:
            if source == "anyio":
                scope.cancel()
            else:
                task.cancel()
            for _ in range(3):
                await asyncio.sleep(0)
            if phase in ("exit", "return"):
                assert not task.done()
                if source == "asyncio":
                    task.cancel()
            else:
                # 等待与查询本身必须能被中断，无需放行阻塞点。
                await task
        finally:
            resume.set()
            if held is not None:
                await pool.putconn(held)
            elif phase == "return":
                pool._lock.release()
        await task
        if phase == "query":
            conn.rollback.assert_awaited_once_with()
            conn.commit.assert_not_awaited()
        assert pool.get_stats()["pool_available"] == 1
        async with pool.connection(timeout=0.2) as borrowed:
            assert borrowed is conn
            assert not borrowed.closed


@pytest.mark.parametrize("failure", ["rollback", "exit_timeout", "cancel_and_rollback"])
async def test_failed_cleanup_replaces_closed_connection(
    slot, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    pool, conn = slot
    if failure == "exit_timeout":
        monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)

        async def hang(*args: object) -> None:
            await asyncio.Event().wait()

        conn.commit.side_effect = hang
    else:
        conn.info.transaction_status = TransactionStatus.INERROR
        conn.rollback.side_effect = psycopg.OperationalError("rollback failed")
        conn.cursor.return_value.__aenter__.return_value.execute.side_effect = (
            asyncio.CancelledError() if failure == "cancel_and_rollback" else psycopg.Error()
        )
    if failure == "cancel_and_rollback":
        with pytest.raises(asyncio.CancelledError):
            await deps.is_user_active(UID)
    else:
        with pytest.raises(ApiError) as caught:
            await deps.is_user_active(UID)
        assert caught.value.http_status == 503
    if failure != "exit_timeout":
        conn.rollback.assert_awaited_once_with()
    conn.close.assert_awaited_once()
    async with pool.connection(timeout=0.5) as replacement:
        assert replacement is not conn
        assert not replacement.closed


async def test_return_lock_timeout_does_not_lose_slot(
    slot, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, conn = slot
    monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)

    async def contend(*args: object) -> None:
        await pool._lock.acquire()

    conn.commit.side_effect = contend
    try:
        async with asyncio.timeout(1):
            with pytest.raises(ApiError) as failure:
                await deps.is_user_active(UID)
            assert failure.value.http_status == 503
    finally:
        pool._lock.release()
    async with pool.connection(timeout=0.3) as borrowed:
        assert not borrowed.closed


async def test_failed_return_closes_and_replaces_slot(
    slot, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, conn = slot
    put = pool.putconn
    attempts = 0

    async def fail_once(borrowed):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise psycopg.OperationalError("return failed")
        await put(borrowed)

    monkeypatch.setattr(pool, "putconn", fail_once)
    with pytest.raises(ApiError) as caught:
        await deps.is_user_active(UID)
    assert caught.value.http_status == 503
    conn.close.assert_awaited_once()
    async with pool.connection(timeout=0.5) as replacement:
        assert replacement is not conn
        assert not replacement.closed


async def test_exit_and_return_share_deadline(slot, monkeypatch: pytest.MonkeyPatch) -> None:
    pool, conn = slot
    monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)
    release = asyncio.Event()
    put = pool.putconn

    async def blocked_exit(*args: object) -> None:
        await release.wait()

    async def blocked_return(borrowed) -> None:
        await release.wait()
        await put(borrowed)

    conn.commit.side_effect = blocked_exit
    monkeypatch.setattr(pool, "putconn", blocked_return)
    try:
        async with asyncio.timeout(1):
            with pytest.raises(ApiError) as failure:
                await deps.is_user_active(UID)
            assert failure.value.http_status == 503
            conn.close.assert_awaited_once()
    finally:
        release.set()
    async with pool.connection(timeout=0.5) as replacement:
        assert replacement is not conn
        assert not replacement.closed


async def test_fetchone_programming_error_propagates(slot) -> None:
    pool, conn = slot
    conn.cursor.return_value.__aenter__.return_value.fetchone.side_effect = RuntimeError(
        "fetch bug"
    )
    with pytest.raises(RuntimeError, match="fetch bug"):
        await deps.is_user_active(UID)
    assert pool.get_stats()["pool_available"] == 1


@pytest.mark.parametrize("source", ["asyncio", "anyio"])
@pytest.mark.parametrize("phase", ["acquire", "query"])
async def test_cancellation_wins_over_driver_error(
    slot, source: str, phase: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pool, conn = slot
    reached = asyncio.Event()
    scope = anyio.CancelScope()

    async def interrupted(*args, **kwargs):
        reached.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            raise psycopg.OperationalError("driver failed after cancellation") from exc

    if phase == "acquire":
        monkeypatch.setattr(pool, "getconn", interrupted)
    else:
        conn.cursor.return_value.__aenter__.return_value.execute.side_effect = interrupted

    async def request() -> None:
        with scope, pytest.raises(asyncio.CancelledError):
            await deps.is_user_active(UID)

    async with asyncio.timeout(2):
        task = asyncio.create_task(request())
        await reached.wait()
        if source == "asyncio":
            task.cancel()
        else:
            scope.cancel()
        await task
    assert "active user lookup failed" not in caplog.text
    assert pool.get_stats()["pool_available"] == 1


@pytest.fixture
async def driver_slot(monkeypatch: pytest.MonkeyPatch):
    """保留 psycopg 的隐式 BEGIN、事务计数、wait 和池队列，模拟底层命令收发。"""
    from psycopg import pq, waiting
    from psycopg.rows import dict_row

    def connection():
        pg = MagicMock(
            status=pq.ConnStatus.OK,
            transaction_status=TransactionStatus.IDLE,
            host=b"synthetic-host",
            user=b"synthetic-user",
            db=b"synthetic-db",
            port=b"5432",
            pipeline_status=0,
            socket=0,
            _encoding="utf-8",
        )

        def finish() -> None:
            pg.status = pq.ConnStatus.BAD
            pg.transaction_status = TransactionStatus.UNKNOWN

        pg.finish.side_effect = finish
        pg.on_command = AsyncMock()
        return psycopg.AsyncConnection(pg, row_factory=dict_row)

    def command(conn, sql):
        yield conn.pgconn, sql

    def query(cur, sql, *args, **kwargs):
        yield from cur._start_query(sql)
        yield cur.connection.pgconn, sql.encode()

    async def wait_io(gen, socket, **kwargs):
        for pg, sql in gen:
            await pg.on_command(sql)
            if sql == b"BEGIN":
                pg.transaction_status = TransactionStatus.INTRANS
            elif sql in (b"COMMIT", b"ROLLBACK"):
                pg.transaction_status = TransactionStatus.IDLE

    first, second = connection(), connection()
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", AsyncMock(side_effect=[first, second]))
    monkeypatch.setattr(psycopg.AsyncConnection, "_exec_command", command)
    monkeypatch.setattr(psycopg.AsyncCursor, "_execute_gen", query)
    monkeypatch.setattr(
        psycopg.AsyncCursor,
        "fetchone",
        AsyncMock(return_value={"is_active": True, "is_guest": False}),
    )
    monkeypatch.setattr(waiting, "wait_async", wait_io)
    pool: AsyncConnectionPool = AsyncConnectionPool(min_size=1, max_size=1, open=False)
    await pool.open(wait=True, timeout=1)
    monkeypatch.setattr(deps, "pg_pool", pool)
    try:
        yield pool, first, second
    finally:
        await pool.close()


async def test_cancel_during_begin_replaces_even_idle_connection(driver_slot) -> None:
    pool, first, second = driver_slot
    reached = asyncio.Event()

    async def block_begin(command: bytes) -> None:
        assert command == b"BEGIN"
        reached.set()
        await asyncio.Event().wait()

    first.pgconn.on_command.side_effect = block_begin
    async with asyncio.timeout(2):
        request = asyncio.create_task(deps.is_user_active(UID))
        await reached.wait()
        assert first.info.transaction_status == TransactionStatus.IDLE
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert first.closed
        for _ in range(2):
            assert await deps.is_user_active(UID)
        async with pool.connection(timeout=0.3) as borrowed:
            assert borrowed is second
            # 同一连接还要能被业务侧正常用作最外层事务。
            async with borrowed.transaction():
                assert borrowed.info.transaction_status == TransactionStatus.INTRANS


async def test_rollback_failure_redacted_across_driver_loggers(
    driver_slot, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    pool, first, second = driver_slot

    async def fail(command: bytes) -> None:
        if command.startswith(b"SELECT") or command == b"ROLLBACK":
            raise psycopg.OperationalError("synthetic-secret-marker")

    first.pgconn.on_command.side_effect = fail
    assert "host=synthetic-host" in repr(first)
    with caplog.at_level(logging.DEBUG), pytest.raises(ApiError) as failure:
        await deps.is_user_active(UID)
    assert failure.value.http_status == 503
    assert call(b"ROLLBACK") in first.pgconn.on_command.await_args_list
    assert first.closed
    assert "active user lookup failed: error_type=OperationalError" in caplog.text
    for marker in ("synthetic-", "host=", "port=", "user=", "database="):
        assert marker not in caplog.text
    async with pool.connection(timeout=0.3) as borrowed:
        assert borrowed is second


@pytest.mark.parametrize("blocked", [b"COMMIT", b"ROLLBACK"])
async def test_driver_cancellation_io_cannot_extend_cleanup_budget(
    driver_slot, monkeypatch: pytest.MonkeyPatch, blocked: bytes
) -> None:
    pool, first, second = driver_slot
    monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)
    entered = asyncio.Event()
    cancelling = asyncio.Event()
    resume = asyncio.Event()

    async def block(command: bytes) -> None:
        if blocked == b"ROLLBACK" and command.startswith(b"SELECT"):
            raise psycopg.OperationalError("query failed")
        if command == blocked:
            first.pgconn.transaction_status = TransactionStatus.ACTIVE
            entered.set()
            await asyncio.Event().wait()

    async def slow_cancel(**kwargs) -> None:
        # 真实 AsyncConnection.wait 捕获取消后仍要等取消请求返回。
        cancelling.set()
        await resume.wait()

    first.pgconn.on_command.side_effect = block
    monkeypatch.setattr(first, "cancel_safe", slow_cancel)
    request = asyncio.create_task(deps.is_user_active(UID))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        done, _ = await asyncio.wait({request}, timeout=0.3)
        assert request in done
        with pytest.raises(ApiError) as failure:
            request.result()
        assert failure.value.http_status == 503
        assert cancelling.is_set()
        assert first.closed
        # 收尾仍阻塞时，替换连接已可供下一个请求使用。
        async with pool.connection(timeout=0.3) as borrowed:
            assert borrowed is second
        assert await deps.is_user_active(UID)
    finally:
        resume.set()
        await asyncio.gather(request, *deps._pending_returns, return_exceptions=True)
    assert pool.get_stats()["pool_available"] == 1


@pytest.mark.parametrize("blocked", [b"BEGIN", b"SELECT"])
async def test_unresponsive_db_during_query_times_out_and_recovers_pool(
    driver_slot, monkeypatch: pytest.MonkeyPatch, blocked: bytes
) -> None:
    """数据库持续无响应（含驱动取消后仍阻塞读响应）时，在总预算内返回 503 并替换坏连接。"""
    pool, first, second = driver_slot
    monkeypatch.setattr(deps, "_QUERY_TIMEOUT", 0.05)
    monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def hang_query(command: bytes) -> None:
        if command.startswith(blocked):
            first.pgconn.transaction_status = TransactionStatus.ACTIVE
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 模拟驱动 cancel_safe 成功后仍阻塞等待服务器返回响应
                await resume.wait()
                raise

    first.pgconn.on_command.side_effect = hang_query
    request = asyncio.create_task(deps.is_user_active(UID))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        done, _ = await asyncio.wait({request}, timeout=0.4)
        assert request in done
        with pytest.raises(ApiError) as failure:
            request.result()
        assert failure.value.http_status == 503
        assert failure.value.code == 5030
        assert first.closed
        async with pool.connection(timeout=0.3) as borrowed:
            assert borrowed is second
        assert await deps.is_user_active(UID)
    finally:
        resume.set()
        await asyncio.gather(request, *deps._pending_returns, return_exceptions=True)
    assert not deps._pending_returns
    assert pool.get_stats()["pool_available"] == 1


@pytest.mark.parametrize("blocked", [b"BEGIN", b"SELECT"])
@pytest.mark.parametrize("source", ["asyncio", "anyio"])
async def test_cancel_during_query_with_blocked_driver_io_recovers_within_budget(
    driver_slot, monkeypatch: pytest.MonkeyPatch, blocked: bytes, source: str
) -> None:
    """查询或 BEGIN 取消且驱动仍阻塞读响应时，按预算退出、保留取消并恢复单槽池。"""
    pool, first, second = driver_slot
    monkeypatch.setattr(deps, "_CLEANUP_TIMEOUT", 0.05)
    entered = asyncio.Event()
    resume = asyncio.Event()
    scope = anyio.CancelScope()

    async def hang_after_cancel(command: bytes) -> None:
        if command.startswith(blocked):
            first.pgconn.transaction_status = TransactionStatus.ACTIVE
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 驱动收到取消后继续阻塞等待服务器响应
                await resume.wait()
                raise

    first.pgconn.on_command.side_effect = hang_after_cancel

    async def run_request() -> None:
        with scope:
            await deps.is_user_active(UID)

    request = asyncio.create_task(run_request())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        if source == "asyncio":
            request.cancel()
        else:
            scope.cancel()
        done, _ = await asyncio.wait({request}, timeout=0.4)
        assert request in done
        if source == "asyncio":
            with pytest.raises(asyncio.CancelledError):
                request.result()
        else:
            # AnyIO CancelScope 正常吞掉作用域内取消并标记 cancelled_caught
            assert scope.cancelled_caught
        assert first.closed
        async with pool.connection(timeout=0.3) as borrowed:
            assert borrowed is second
        assert await deps.is_user_active(UID)
    finally:
        resume.set()
        await asyncio.gather(request, *deps._pending_returns, return_exceptions=True)
    assert not deps._pending_returns
    assert pool.get_stats()["pool_available"] == 1
