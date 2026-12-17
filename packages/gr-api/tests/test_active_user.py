"""A01～A05、A10：真实依赖链、错误信封与公开路由边界。"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import psycopg
import pytest
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from gr_api import deps
from gr_api.auth import create_token
from gr_api.config import load_api_settings
from gr_api.errors import NotFound
from gr_api.main import create_app
from gr_api.services import diagnosis
from gr_tools.config import Environment
from httpx import Response
from psycopg.pq import TransactionStatus
from psycopg_pool import PoolTimeout

from .fixture_auth import override_active_user


ADMIN = UUID(int=1)
USER = UUID(int=2)
SECRET = "active-user-test-key"
STREAM = f"/v1/diagnosis/snapshots/{USER}/stream"
SHARE = "/v1/diagnosis/share/sample"


def _app(path: Path, **values: str) -> FastAPI:
    settings = load_api_settings(
        Environment(path, {"JWT_SECRET": SECRET, "GETRICH_V1_DIAGNOSIS_ONLY": "true", **values})
    )
    app = create_app(settings)

    @app.get("/optional")
    async def optional(uid: str | None = Depends(deps.get_current_user)):
        return uid

    @app.get("/mixed", dependencies=[Depends(deps.require_user)])
    async def mixed(
        uid: str = Depends(deps.require_user),
        optional: str | None = Depends(deps.get_current_user),
        admin: str = Depends(deps.require_admin),
    ):
        return [uid, optional, admin]

    @app.get("/admin")
    async def admin(uid: str = Depends(deps.require_admin)):
        return uid

    return app


def _jwt(uid: UUID = USER, *, secret: str = SECRET, expires_in: int = 60) -> str:
    return "Bearer " + create_token({"sub": str(uid)}, secret, expires_in=expires_in)


def _security(response: Response) -> None:
    assert response.headers["Content-Security-Policy"]
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_checker_cached_once_per_request(tmp_path: Path) -> None:
    app = _app(tmp_path)
    checker = override_active_user(app)
    client = TestClient(app)
    for uid in (ADMIN, USER):
        response = client.get(
            "/mixed", headers={"Authorization": _jwt(uid).replace("Bearer", "bEaReR", 1)}
        )
        assert response.status_code == 200
        assert response.json() == [str(uid)] * 3
        checker.assert_awaited_once_with(uid)
        checker.reset_mock()
        _security(response)


@pytest.mark.parametrize(
    "claims", [{}, {"sub": None}, {"sub": ""}, {"sub": 123}, {"sub": "user-1"}]
)
def test_bad_subject_never_queries(tmp_path: Path, claims: dict[str, object]) -> None:
    app = _app(tmp_path, GETRICH_ALLOW_MOCK_AUTH="true")
    checker = override_active_user(app)
    headers = {"Authorization": "Bearer " + create_token(claims, SECRET), "X-User-Id": str(ADMIN)}
    client = TestClient(app)
    for path in ("/optional", STREAM):
        response = client.get(path, headers=headers)
        assert response.status_code == 401
        _security(response)
    checker.assert_not_awaited()


def test_bearer_never_falls_back_to_mock_or_anonymous(tmp_path: Path) -> None:
    app = _app(tmp_path, GETRICH_ALLOW_MOCK_AUTH="true")
    checker = override_active_user(app, active=False)
    client = TestClient(app)
    mock = {"X-User-Id": str(ADMIN)}
    assert client.get("/optional").json() is None
    assert client.get("/optional", headers=mock).json() == str(ADMIN)
    for header in (
        "Bearer ",
        "BEARER",
        "bearer\t",
        "bearer invalid",
        _jwt(secret="wrong"),
        _jwt(expires_in=-1),
        _jwt() + " extra",
        _jwt() + "!!!!",
    ):
        response = client.get("/optional", headers={**mock, "Authorization": header})
        assert response.status_code == 401
        assert response.json()["code"] == 4010
        _security(response)
    checker.assert_not_awaited()
    response = client.get("/optional", headers={**mock, "Authorization": _jwt()})
    assert response.status_code == 401
    assert response.json()["message"] == "user account is inactive or not found"
    checker.assert_awaited_once_with(USER)


@pytest.mark.parametrize(
    "uid,active,status", [(ADMIN, True, 200), (ADMIN, False, 401), (USER, True, 403)]
)
def test_admin_checks_activity_before_permissions(
    tmp_path: Path, uid: UUID, active: bool, status: int
) -> None:
    app = _app(
        tmp_path,
        APP_ENV="staging",
        GETRICH_ADMIN_USER_IDS=str(ADMIN),
        WEB_CORS_ORIGINS="https://app.example.org",
    )
    checker = override_active_user(app, active=active)
    response = TestClient(app).get("/admin", headers={"Authorization": _jwt(uid)})
    checker.assert_awaited_once_with(uid)
    assert response.status_code == status
    if status != 200:
        assert response.json()["code"] == status * 10
    _security(response)


@pytest.mark.parametrize("failure", [RuntimeError, PoolTimeout, TimeoutError, psycopg.Error])
def test_lookup_failure_before_stream_and_orders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: type[Exception],
) -> None:
    app = _app(tmp_path)
    token = _jwt()
    exc = failure(f"postgresql://sensitive:password@db {token}")
    pool = MagicMock()
    pool.getconn = AsyncMock()
    pool.putconn = AsyncMock()
    monkeypatch.setattr(deps, "pg_pool", pool)
    if failure in (RuntimeError, PoolTimeout):
        pool.getconn.side_effect = exc
    else:
        conn = MagicMock(closed=False, execute=AsyncMock())
        conn.info.transaction_status = TransactionStatus.IDLE
        conn.cursor.return_value.__aenter__.return_value.execute.side_effect = exc
        pool.getconn.return_value = conn
    client = TestClient(app, headers={"Authorization": token})
    with caplog.at_level(logging.ERROR, logger=deps.__name__):
        stream = client.get(STREAM)
        orders = client.get("/v1/user/orders")
    for response in (stream, orders):
        assert response.status_code == 503
        assert response.headers["content-type"] == "application/json"
        _security(response)
        assert response.json()["request_id"] == response.headers["X-Request-Id"]
    message = "authentication service unavailable"
    assert stream.json()["error"] == {
        "code": "data_unavailable",
        "retryable": True,
        "message": message,
        "issues": [],
    }
    assert orders.json()["code"] == 5030
    assert orders.json()["message"] == message
    assert orders.json()["data"] is None
    assert [
        r.getMessage()
        for r in caplog.records
        if r.name == deps.__name__ and r.levelno == logging.ERROR
    ] == [f"active user lookup failed: error_type={failure.__name__}"] * 2
    for sensitive in ("postgresql://", "sensitive", "password", token.split()[1]):
        assert sensitive not in caplog.text
    pool.getconn.assert_awaited_with(timeout=3.0)
    assert pool.putconn.await_count == (0 if failure in (RuntimeError, PoolTimeout) else 2)


def test_inactive_user_stream_revoke_and_public_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    checker = override_active_user(app, active=False)
    client = TestClient(app)
    for method, path in (("GET", STREAM), ("DELETE", SHARE), ("GET", "/v1/user/orders")):
        response = client.request(method, path, headers={"Authorization": _jwt()})
        assert response.status_code == 401
        assert response.headers["content-type"] == "application/json"
        _security(response)
        if path.startswith("/v1/diagnosis"):
            assert response.json()["error"]["code"] == "unauthorized"
        else:
            assert response.json()["code"] == 4010
    assert checker.await_count == 3
    checker.reset_mock()
    db = object()
    app.dependency_overrides[deps.get_db] = lambda: db
    read = AsyncMock(side_effect=NotFound("share token revoked"))
    monkeypatch.setattr(diagnosis, "get_shared_report", read)
    for header in (_jwt(), "Bearer invalid"):
        headers = {"Authorization": header}
        for path in ("/health", "/metrics"):
            assert client.get(path, headers=headers).status_code == 200
        response = client.get(f"{SHARE}/report", headers=headers)
        assert response.status_code == 404
        assert response.json()["error"]["message"] == "share token revoked"
        read.assert_awaited_once_with(db, "sample")
        read.reset_mock()
    checker.assert_not_awaited()


@pytest.mark.parametrize("path", ["/optional", "/mixed"])
@pytest.mark.parametrize("mock_auth", ["true", "false"])
def test_ambiguous_authorization_rejected_before_checker(
    tmp_path: Path, path: str, mock_auth: str
) -> None:
    app = _app(tmp_path, GETRICH_ALLOW_MOCK_AUTH=mock_auth)
    checker = override_active_user(app)
    client = TestClient(app)
    for first, second in (
        ("Basic sample", "bearer invalid"),
        ("BEARER", "Basic sample"),
        (_jwt(), "Bearer invalid"),
        ("Basic first", "Basic second"),
    ):
        response = client.get(
            path,
            headers=[
                ("Authorization", first),
                ("authorization", second),
                ("X-User-Id", str(ADMIN)),
            ],
        )
        assert response.status_code == 401
        assert response.json()["message"] == "invalid or expired token"
        _security(response)
    checker.assert_not_awaited()


def test_verifier_programming_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path)
    checker = override_active_user(app)

    def broken_verifier(token: str, secret: str) -> None:
        raise AttributeError("verifier bug")

    monkeypatch.setattr(deps, "verify_token", broken_verifier)
    with pytest.raises(AttributeError, match="verifier bug"):
        TestClient(app).get("/optional", headers={"Authorization": _jwt()})
    checker.assert_not_awaited()


def test_admin_receives_canonical_uuid(tmp_path: Path) -> None:
    uid = UUID("abcdef01-2345-4678-9abc-def012345678")
    app = _app(
        tmp_path,
        APP_ENV="staging",
        GETRICH_ADMIN_USER_IDS=str(uid),
        WEB_CORS_ORIGINS="https://app.example.org",
    )
    checker = override_active_user(app)
    client = TestClient(app)
    for sub in (uid.hex, str(uid).upper(), uid.urn):
        token = create_token({"sub": sub}, SECRET)
        response = client.get("/admin", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert response.json() == str(uid)
        checker.assert_awaited_once_with(uid)
        checker.reset_mock()


def _sign_raw_payload(raw_body: bytes, secret: str = SECRET) -> str:
    """使用合法服务端密钥对任意载荷字节签名，测试异常载荷校验。"""
    import base64
    import hashlib
    import hmac
    import json

    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header_b64 = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body_b64 = _b64(raw_body)
    signing_input = f"{header_b64}.{body_b64}"
    sig_b64 = _b64(hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest())
    return f"{header_b64}.{body_b64}.{sig_b64}"


@pytest.mark.parametrize(
    "raw_body",
    [
        b"[]",
        b'"not-a-dict"',
        b"123",
        b"null",
        b"{bad-json",
        b"\xff\xfe",
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": null}',
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": "9999999999"}',
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": true}',
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": false}',
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": []}',
        b'{"sub": "11111111-1111-1111-1111-111111111111", "exp": {}}',
    ],
)
def test_signed_malformed_jwt_payload_and_exp_return_401(tmp_path: Path, raw_body: bytes) -> None:
    """合法签名但载荷非对象或 exp 非数字的 JWT 必须统一返 401 且零查库。"""
    app = _app(tmp_path)
    checker = override_active_user(app)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_sign_raw_payload(raw_body)}"}

    opt = client.get("/optional", headers=headers)
    assert opt.status_code == 401
    assert opt.json()["code"] == 4010
    _security(opt)

    diag = client.get(STREAM, headers=headers)
    assert diag.status_code == 401
    assert diag.json()["error"]["code"] == "unauthorized"
    _security(diag)

    checker.assert_not_awaited()


@pytest.mark.parametrize(
    "enabled,guest,active,diagnosis_status,other_status",
    [
        (True, True, True, 418, 403),
        (False, True, True, 401, 401),
        (True, True, False, 401, 401),
        (False, True, False, 401, 401),
        (False, False, True, 418, 418),
        (True, False, True, 418, 418),
    ],
)
def test_guest_permissions_at_business_boundary(
    tmp_path: Path,
    enabled: bool,
    guest: bool,
    active: bool,
    diagnosis_status: int,
    other_status: int,
) -> None:
    """使用真实挂载路由。418 仅表示通过认证并到达业务连接边界，不执行后续读写。"""

    app = _app(
        tmp_path,
        GETRICH_ALLOW_GUEST_AUTH=str(enabled),
        GETRICH_V1_DIAGNOSIS_ONLY="false",
        GETRICH_ADMIN_USER_IDS=str(USER),
    )
    checker = override_active_user(app)
    checker.return_value = deps.UserAccountStatus(is_active=active, is_guest=guest)

    async def business_boundary(request: Request) -> None:
        assert request.state.authenticated_user_id == str(USER)
        assert request.state.authenticated_is_guest is guest
        raise HTTPException(status_code=418)

    app.dependency_overrides[deps.get_db] = business_boundary
    client = TestClient(app, headers={"Authorization": _jwt()})
    snapshot = f"/v1/diagnosis/snapshots/{USER}"
    diagnosis_routes = [
        ("GET", "/v1/diagnosis/instruments/search"),
        ("GET", "/v1/diagnosis/options"),
        ("GET", "/v1/diagnosis/spec-versions"),
        ("GET", "/v1/diagnosis/spec-versions/current"),
        ("POST", "/v1/diagnosis/snapshots"),
        ("GET", "/v1/diagnosis/snapshots"),
        ("DELETE", snapshot),
        ("POST", f"{snapshot}/recompute"),
        ("GET", f"{snapshot}/result"),
        ("GET", f"{snapshot}/report"),
        ("GET", f"{snapshot}/data-quality"),
        ("POST", f"{snapshot}/share"),
        ("DELETE", SHARE),
        ("POST", "/v1/telemetry/events"),
    ]
    other_routes = [
        ("GET", "/v1/user/orders"),
        ("POST", "/v1/strategies/sample/subscribe"),
        ("GET", "/v1/strategies/sample/subscription"),
        ("GET", "/v1/backtest-jobs"),
        ("POST", "/v1/backtest-jobs/backtest"),
        ("POST", "/v1/backtest-jobs/sweep"),
        ("POST", "/v1/backtest-jobs/walk-forward"),
        ("GET", "/v1/user/signal-settings"),
        ("GET", "/v1/admin/imports/history"),
    ]
    for routes, expected in ((diagnosis_routes, diagnosis_status), (other_routes, other_status)):
        for method, path in routes:
            checker.reset_mock()
            response = client.request(method, path)
            assert response.status_code == expected, (method, path, response.status_code)
            checker.assert_awaited_once_with(USER)
