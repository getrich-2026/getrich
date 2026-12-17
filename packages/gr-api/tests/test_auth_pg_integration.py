"""登录／刷新令牌打真实 PostgreSQL 的回归用例。

默认跳过，需要真库时::

    GETRICH_TEST_PG=1 uv run pytest packages/gr-api/tests/test_auth_pg_integration.py -v

mock 用例看不到 SQL 与 schema 不一致：auth.py 读取 ``app.users.display_name``，
而该列直到 043 才进 DDL，全新库上登录与刷新都报 UndefinedColumn。本文件在已迁移的
真库上执行完整的登录 → 刷新链路，并确认 011 的公开演示口令已被 043 停用。
仅操作随机创建并按模块清理的隔离库。
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from runpy import run_path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import bcrypt
import psycopg
import pytest
from fastapi import Response
from gr_api.config import load_api_settings
from gr_api.errors import Unauthorized
from gr_api.main import create_app
from gr_api.routers.auth import (
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    login,
    refresh,
    register,
)
from gr_data.config import load_postgres
from gr_data.db import pg_pool
from gr_tools.config import Environment, load_environment
from httpx import ASGITransport, AsyncClient
from psycopg.conninfo import conninfo_to_dict


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from gr_data.db import DictConnection


pytestmark = [
    # 这些用例共用同一个真库并按业务键清理，在 xdist 下必须串行到同一 worker。
    pytest.mark.xdist_group("shared_pg"),
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("GETRICH_TEST_PG") is None,
        reason="requires real PostgreSQL; set GETRICH_TEST_PG=1 to enable",
    ),
]

_EMAIL_PREFIX = "auth-pg-test-"
_PASSWORD = "auth-pg-test-password"


@pytest.fixture(scope="module")
def auth_dsn():
    """完整迁移随机临时库，避免修改开发库的账号或凭证。"""
    helpers = run_path(str(Path(__file__).parents[2] / "gr-data/tests/test_diagnosis_daily_pg.py"))
    with helpers["isolated_dsn"]() as dsn:
        yield dsn


async def _connect(auth_dsn: str) -> DictConnection:
    """按连接池的 search_path 连接测试库；失败时不打印含密码的 DSN。"""
    from psycopg.rows import dict_row

    try:
        return await psycopg.AsyncConnection.connect(
            auth_dsn,
            row_factory=dict_row,
            options="-c timezone=Asia/Shanghai -c search_path=app,market,meta,public",
        )
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PostgreSQL for auth integration tests", pytrace=False)


async def _cleanup(conn: DictConnection) -> None:
    """只删除本文件创建的用户及其凭证、刷新令牌。"""
    pattern = f"{_EMAIL_PREFIX}%"
    async with conn.cursor() as cur:
        await cur.execute(
            "DELETE FROM app.refresh_tokens WHERE user_id IN "
            "(SELECT id FROM app.users WHERE email LIKE %s)",
            (pattern,),
        )
        await cur.execute("DELETE FROM app.user_auth WHERE identifier LIKE %s", (pattern,))
        await cur.execute("DELETE FROM app.users WHERE email LIKE %s", (pattern,))
    await conn.commit()


@pytest.fixture
async def auth_db(auth_dsn: str) -> AsyncIterator[tuple[DictConnection, str]]:
    """准备一名经 user_auth 邮箱登录的用户，display_name 留空。"""
    conn = await _connect(auth_dsn)
    user_id = uuid4()
    email = f"{_EMAIL_PREFIX}{user_id.hex}@example.invalid"
    # 测试口令只需能校验，rounds=4 让 bcrypt 不拖慢用例
    credential = bcrypt.hashpw(_PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
    try:
        await _cleanup(conn)
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO app.users (id, email, password, name) VALUES (%s, %s, 'x', %s)",
                (user_id, email, "认证 PG 测试用户"),
            )
            await cur.execute(
                "INSERT INTO app.user_auth (user_id, auth_type, identifier, credential, verified)"
                " VALUES (%s, 'email', %s, %s, TRUE)",
                (user_id, email, credential),
            )
        await conn.commit()
        yield conn, email
    finally:
        await conn.rollback()
        await _cleanup(conn)
        await conn.close()


async def test_login_and_refresh_fall_back_to_name(
    auth_db: tuple[DictConnection, str],
) -> None:
    conn, email = auth_db
    settings = load_api_settings()

    logged_in = await login(
        body=LoginRequest(email=email, password=_PASSWORD), db=conn, rid="rid", settings=settings
    )
    assert logged_in["data"]["user"]["name"] == "认证 PG 测试用户"

    refreshed = await refresh(
        response=Response(),
        body=RefreshRequest(refresh_token=logged_in["data"]["refresh_token"]),
        db=conn,
        rid="rid",
        settings=settings,
    )
    assert refreshed["data"]["user"]["name"] == "认证 PG 测试用户"


async def test_registration_populates_required_user_fields(
    auth_db: tuple[DictConnection, str],
) -> None:
    """注册必须兼容011必填列，并能由真实user_auth链路登录。"""
    conn, _ = auth_db
    email = f"{_EMAIL_PREFIX}{uuid4().hex}@example.invalid"
    settings = load_api_settings()
    created = await register(
        body=RegisterRequest(email=f"  {email.upper()}  ", password=_PASSWORD, name="注册回归"),
        db=conn,
        rid="registration-pg",
        settings=settings,
    )
    user_id = created["data"]["user"]["id"]
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT u.email,u.password,ua.credential FROM app.users u "
            "JOIN app.user_auth ua ON ua.user_id=u.id AND ua.auth_type='email' "
            "WHERE u.id=%s",
            (user_id,),
        )
        row = await cur.fetchone()
    assert row is not None
    assert row["email"] == email
    assert row["password"] == row["credential"]
    assert bcrypt.checkpw(_PASSWORD.encode(), row["password"].encode())
    authenticated = await login(
        body=LoginRequest(email=email, password=_PASSWORD),
        db=conn,
        rid="registration-pg-login",
        settings=settings,
    )
    assert authenticated["data"]["user"]["id"] == user_id


async def test_login_and_refresh_prefer_display_name(
    auth_db: tuple[DictConnection, str],
) -> None:
    conn, email = auth_db
    settings = load_api_settings()
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE app.users SET display_name = %s WHERE email = %s", ("展示名", email)
        )
    await conn.commit()

    logged_in = await login(
        body=LoginRequest(email=email, password=_PASSWORD), db=conn, rid="rid", settings=settings
    )
    assert logged_in["data"]["user"]["name"] == "展示名"

    refreshed = await refresh(
        response=Response(),
        body=RefreshRequest(refresh_token=logged_in["data"]["refresh_token"]),
        db=conn,
        rid="rid",
        settings=settings,
    )
    assert refreshed["data"]["user"]["name"] == "展示名"


async def test_public_demo_password_cannot_log_in(auth_dsn: str) -> None:
    """011 写入的 demo@getrich.io / password 必须无法登录（043 停用）。"""
    conn = await _connect(auth_dsn)
    try:
        with pytest.raises(Unauthorized):
            await login(
                body=LoginRequest(email="demo@getrich.io", password="password"),
                db=conn,
                rid="rid",
                settings=load_api_settings(),
            )
    finally:
        await conn.rollback()
        await conn.close()


@pytest.fixture
async def guest_client(auth_dsn: str, tmp_path: Path) -> AsyncIterator[AsyncClient]:
    """始终使用隔离库与线上连接池，允许多个独立事务并发竞争。"""
    cfg = replace(
        load_postgres(load_environment()),
        database=conninfo_to_dict(auth_dsn)["dbname"],
        min_size=2,
        max_size=5,
    )
    env = Environment(
        tmp_path,
        {
            "GETRICH_ALLOW_GUEST_AUTH": "true",
            "GETRICH_V1_DIAGNOSIS_ONLY": "true",
            "JWT_SECRET": uuid4().hex,
        },
    )
    app = create_app(replace(load_api_settings(env), postgres=cfg))
    assert not pg_pool.is_ready
    await pg_pool.init(cfg)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        await pg_pool.close()


async def _guest(client: AsyncClient) -> dict:
    response = await client.post("/v1/auth/guest")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()["data"]
    assert data["user"]["is_guest"] is True
    return data


async def test_guest_retention_and_permissions(guest_client: AsyncClient) -> None:
    """推进凭证年龄模拟 D0、D10、D15、D28，验证游客身份、权限与事件归属。"""
    client = guest_client
    data = await _guest(client)
    uid = UUID(data["user"]["id"])
    async with pg_pool.connection() as conn:
        row = await (
            await conn.execute(
                """SELECT u.email, u.password, u.is_active, u.is_internal, u.is_guest, ua.user_id
               FROM app.users u LEFT JOIN app.user_auth ua ON ua.user_id = u.id
               WHERE u.id = %s""",
                (uid,),
            )
        ).fetchone()
        assert row == {
            "email": f"guest-{uid.hex}@guest.getrich.local",
            "password": "!guest-login-disabled",
            "is_active": True,
            "is_internal": False,
            "is_guest": True,
            "user_id": None,
        }
    login_response = await client.post(
        "/v1/auth/login",
        json={"email": f"guest-{uid.hex}@guest.getrich.local", "password": "invalid"},
    )
    assert login_response.status_code == 401
    prev_day = 0
    for day in (0, 10, 15, 28):
        if day:
            elapsed = timedelta(days=day - prev_day)
            async with pg_pool.connection() as conn:
                await conn.execute(
                    """UPDATE app.refresh_tokens
                       SET expires_at = expires_at - %s, created_at = created_at - %s
                       WHERE user_id = %s""",
                    (elapsed, elapsed, uid),
                )
            response = await client.post(
                "/v1/auth/refresh", json={"refresh_token": data["refresh_token"]}
            )
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            data = response.json()["data"]
            assert data["user"]["is_guest"] is True
            assert UUID(data["user"]["id"]) == uid
        prev_day = day
        async with pg_pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT expires_at - created_at AS ttl "
                    "FROM app.refresh_tokens WHERE user_id = %s",
                    (uid,),
                )
            ).fetchall()
            assert rows == [{"ttl": timedelta(days=45)}]
        headers = {"Authorization": "Bearer " + data["access_token"]}
        assert (await client.get("/v1/user/orders", headers=headers)).status_code == 403
        search = await client.get("/v1/diagnosis/instruments/search?q=600", headers=headers)
        assert search.status_code == 200
        telemetry = await client.post(
            "/v1/telemetry/events",
            headers=headers,
            json={
                "events": [{"event_name": "diagnosis.entry_viewed", "session_id": f"day-{day}"}],
            },
        )
        assert telemetry.status_code == 202
    async with pg_pool.connection() as conn:
        events = await (
            await conn.execute(
                "SELECT event_name, session_id FROM app.product_events WHERE user_id = %s", (uid,)
            )
        ).fetchall()
        assert len(events) == 4
        assert {event["event_name"] for event in events} == {"diagnosis.entry_viewed"}
        assert {event["session_id"] for event in events} == {"day-0", "day-10", "day-15", "day-28"}


async def test_concurrent_refresh_only_one_wins(guest_client: AsyncClient) -> None:
    data = await _guest(guest_client)
    request = {"refresh_token": data["refresh_token"]}
    responses = await asyncio.gather(
        *(guest_client.post("/v1/auth/refresh", json=request) for _ in range(5))
    )
    assert sorted(r.status_code for r in responses) == [200, 401, 401, 401, 401]
    winner = next(r.json()["data"] for r in responses if r.status_code == 200)
    assert winner["user"] == data["user"]
    assert winner["refresh_token"] != data["refresh_token"]
    again = await guest_client.post(
        "/v1/auth/refresh", json={"refresh_token": winner["refresh_token"]}
    )
    assert again.status_code == 200


async def test_guest_and_refresh_rollback_on_insert_failure(
    guest_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """制造真实 token_hash 唯一约束冲突，证明两类写入回滚且旧凭证仍可续期。"""
    from types import SimpleNamespace

    from gr_api.routers import auth

    async def guest_count() -> int:
        async with pg_pool.connection() as conn:
            row = await (
                await conn.execute("SELECT count(*) AS n FROM app.users WHERE is_guest")
            ).fetchone()
            assert row is not None
            return row["n"]

    first = await _guest(guest_client)
    second = await _guest(guest_client)
    original = {"refresh_token": second["refresh_token"]}
    before = await guest_count()
    with monkeypatch.context() as mp:
        mp.setattr(auth, "secrets", SimpleNamespace(token_hex=lambda _: first["refresh_token"]))
        created = await guest_client.post("/v1/auth/guest")
        assert created.status_code == 503
        assert await guest_count() == before
        rotated = await guest_client.post("/v1/auth/refresh", json=original)
        assert rotated.status_code == 503
    retry = await guest_client.post("/v1/auth/refresh", json=original)
    assert retry.status_code == 200
    assert retry.json()["data"]["user"] == second["user"]
