"""无感游客签发、限流与代理信任边界。只替换业务连接，不跳过路由依赖。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import psycopg
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from gr_api import deps, rate_limit
from gr_api.auth import verify_token
from gr_api.config import WebConfig, load_api_settings
from gr_api.main import create_app
from gr_api.rate_limit import SlidingWindowRateLimiter, resolve_client_ip
from gr_tools.config import Environment, SettingsError
from httpx import Response
from psycopg_pool import PoolTimeout


GUEST = "/v1/auth/guest"
REFRESH = "/v1/auth/refresh"
ORIGIN = "https://app.example.org"


def _app(path: Path, **env: str) -> FastAPI:
    return create_app(
        load_api_settings(
            Environment(
                path,
                {
                    "GETRICH_ALLOW_GUEST_AUTH": "true",
                    "WEB_CORS_ORIGINS": ORIGIN,
                    "GETRICH_V1_DIAGNOSIS_ONLY": "true",
                    **env,
                },
            )
        )
    )


def _security(response: Response) -> None:
    assert response.headers["Content-Security-Policy"]
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def _db(app: FastAPI) -> tuple[MagicMock, MagicMock, AsyncMock]:
    db = MagicMock()
    cursor = db.cursor.return_value.__aenter__.return_value
    cursor.execute = AsyncMock()
    cursor.fetchone = AsyncMock()
    borrow = AsyncMock(return_value=db)

    async def connection():
        return await borrow()

    app.dependency_overrides[deps.get_db] = connection
    return db, cursor, borrow


def test_guest_defaults_and_mock_exclusion(tmp_path: Path) -> None:
    web = load_api_settings(Environment(tmp_path, {})).web
    assert not web.allow_guest_auth
    assert not web.trust_proxy_headers
    assert web.guest_refresh_expire_days == 45
    assert web.guest_rate_limit_per_hour == 10
    with pytest.raises(SettingsError, match="cannot both be enabled"):
        _app(tmp_path, GETRICH_ALLOW_MOCK_AUTH="true")


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "no"])
@pytest.mark.parametrize(
    "key,default", [("GUEST_RATE_LIMIT_PER_HOUR", 10), ("GUEST_REFRESH_EXPIRE_DAYS", 45)]
)
def test_invalid_guest_settings(value: str, key: str, default: int) -> None:
    env = {f"GETRICH_{key}": value}
    with pytest.raises(SettingsError, match=key):
        WebConfig.from_env(True, env)
    assert getattr(WebConfig.from_env(False, env), key.lower()) == default


@pytest.mark.parametrize(
    "trust,real,forwarded,peer,expected",
    [
        (False, "10.0.0.1", "10.0.0.2", "127.0.0.1", "127.0.0.1"),
        (True, "10.0.0.1", "10.0.0.2", "127.0.0.1", "10.0.0.1"),
        (True, " 2001:DB8:0:0::1 ", "10.0.0.2", None, "2001:db8::1"),
        (True, "invalid", " 2001:db8::1, 10.0.0.2", None, "2001:db8::1"),
        (True, "999.999.1.1", "bad, 10.0.0.2", "::1", "::1"),
        (True, "::ffff:192.0.2.3", "", None, "192.0.2.3"),
        (True, "fe80::1%eth0", "invalid", None, "unknown"),
    ],
)
def test_resolve_ip(
    trust: bool, real: str, forwarded: str, peer: str | None, expected: str
) -> None:
    request = Request(
        {
            "type": "http",
            "client": (peer, 443) if peer else None,
            "headers": [(b"x-real-ip", real.encode()), (b"x-forwarded-for", forwarded.encode())],
        }
    )
    assert resolve_client_ip(request, trust_proxy_headers=trust) == expected


def test_limiter_window_and_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: now))
    limiter = SlidingWindowRateLimiter(limit=2, window_seconds=10.0, max_keys=2)
    assert limiter.check_and_record("a") is None
    now = 1.25
    assert limiter.check_and_record("b") is None
    assert limiter.check_and_record("a") is None
    assert limiter.check_and_record("c") is not None
    assert limiter.check_and_record("a") == 9
    now = 9.99
    assert limiter.check_and_record("a") == 1
    now = 10.0
    assert limiter.check_and_record("c") is not None
    assert limiter.check_and_record("a") is None
    assert limiter.check_and_record("a") == 2
    now = 11.25
    assert limiter.check_and_record("c") is None
    assert limiter.check_and_record("a") is None
    assert limiter.check_and_record("a") == 9


def test_guest_disabled_does_not_borrow(tmp_path: Path) -> None:
    app = _app(tmp_path, GETRICH_ALLOW_GUEST_AUTH="false")
    _, _, borrow = _db(app)
    response = TestClient(app).post(GUEST)
    assert response.status_code == 403
    _security(response)
    borrow.assert_not_awaited()


def test_concurrent_guest_issue_cors_and_pre_db_limit(tmp_path: Path) -> None:
    app = _app(tmp_path, GETRICH_GUEST_RATE_LIMIT_PER_HOUR="3")
    db, cursor, borrow = _db(app)
    client = TestClient(app)

    def post(i: int) -> Response:
        return client.post(
            GUEST,
            headers={
                "Origin": ORIGIN,
                "X-Real-IP": f"192.0.2.{i}",
                "X-Forwarded-For": f"192.0.2.{i}",
            },
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        responses = list(executor.map(post, range(16)))
    assert sorted(r.status_code for r in responses) == [200] * 3 + [429] * 13
    assert borrow.await_count == db.transaction.call_count == 3
    assert cursor.execute.await_count == 6
    db.commit.assert_not_called()
    for response in responses:
        _security(response)
        expose = response.headers["access-control-expose-headers"].lower()
        assert "retry-after" in expose and "x-request-id" in expose
        if response.status_code == 429:
            assert int(response.headers["Retry-After"]) >= 1
            assert response.json()["code"] == 4290
        else:
            assert response.headers["cache-control"] == "no-store"
            data = response.json()["data"]
            payload = verify_token(data["access_token"], app.state.settings.web.jwt_secret)
            assert payload["sub"] == data["user"]["id"]
            assert payload["is_guest"] is data["user"]["is_guest"] is True
            assert payload["name"] == "内测访客"
    other = _app(tmp_path)
    assert other.state.guest_rate_limiter is not app.state.guest_rate_limiter


@pytest.mark.parametrize("failure", [PoolTimeout, TimeoutError, psycopg.OperationalError])
def test_auth_pool_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    app = _app(tmp_path)
    pool = MagicMock()
    pool.connection.side_effect = failure("sensitive connection details")
    monkeypatch.setattr(deps, "pg_pool", pool)
    client = TestClient(app)
    for response in (client.post(GUEST), client.post(REFRESH, json={"refresh_token": "old"})):
        assert response.status_code == 503
        assert response.json()["code"] == 5030
        assert response.json()["message"] == "authentication service unavailable"
        _security(response)


@pytest.mark.parametrize(
    "enabled,active,expected",
    [(True, True, 200), (True, False, 401), (False, True, 401), (False, False, 401)],
)
def test_refresh_checks_guest_and_uses_own_ttl(
    tmp_path: Path, enabled: bool, active: bool, expected: int
) -> None:
    app = _app(
        tmp_path, GETRICH_ALLOW_GUEST_AUTH=str(enabled), GETRICH_GUEST_REFRESH_EXPIRE_DAYS="49"
    )
    db, cursor, _ = _db(app)
    cursor.fetchone.return_value = {
        "user_id": UUID(int=1),
        "is_guest": True,
        "is_active": active,
        "name": "内测访客",
        "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
    }
    response = TestClient(app).post(REFRESH, json={"refresh_token": "old"})
    assert response.status_code == expected
    db.transaction.assert_called_once()
    db.commit.assert_not_called()
    if expected == 200:
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["data"]["user"]["is_guest"] is True
        assert cursor.execute.await_args.args[1]["expire_seconds"] == 49 * 86400
    else:
        cursor.execute.assert_awaited_once()


@pytest.mark.parametrize("endpoint", [GUEST, REFRESH])
def test_auth_write_failure_exits_transaction_with_error(tmp_path: Path, endpoint: str) -> None:
    app = _app(tmp_path)
    db, cursor, _ = _db(app)
    cursor.fetchone.return_value = {
        "user_id": UUID(int=1),
        "is_guest": True,
        "is_active": True,
        "name": "内测访客",
        "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
    }
    failure = psycopg.OperationalError("write failed")

    async def execute(sql: str, params: dict) -> None:
        if "INSERT INTO app.refresh_tokens" in sql:
            raise failure

    cursor.execute.side_effect = execute
    response = TestClient(app).post(endpoint, json={"refresh_token": "old"})
    assert response.status_code == 503
    assert response.json()["code"] == 5030
    db.transaction.assert_called_once()
    exit_transaction = db.transaction.return_value.__aexit__
    exit_transaction.assert_awaited_once()
    assert exit_transaction.await_args.args[1] is failure
    db.commit.assert_not_called()


def test_expired_token_uses_absolute_time(tmp_path: Path) -> None:
    """上海时间比 UTC 早八小时进入下一日，禁止把本地钟面误当作 UTC。"""
    app = _app(tmp_path)
    _, cursor, _ = _db(app)
    cursor.fetchone.return_value = {
        "user_id": UUID(int=1),
        "is_guest": False,
        "is_active": True,
        "name": "用户",
        "expires_at": datetime.now(timezone(timedelta(hours=8))) - timedelta(minutes=5),
    }
    response = TestClient(app).post(REFRESH, json={"refresh_token": "old"})
    assert response.status_code == 401
    cursor.execute.assert_awaited_once()
