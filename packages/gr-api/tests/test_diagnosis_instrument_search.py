"""持仓诊断标的模糊搜索接口测试（GET /v1/diagnosis/instruments/search）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from gr_api.auth import create_token
from gr_api.config import load_api_settings
from gr_api.deps import get_db
from gr_api.main import create_app
from gr_api.services import diagnosis as svc
from gr_tools.config import Environment

from .fixture_auth import override_active_user


HEADERS = (
    "Content-Security-Policy",
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Referrer-Policy",
)
UID = "11111111-1111-4111-8111-111111111111"


def _fake_db(rows: list[dict[str, Any]]) -> tuple[MagicMock, AsyncMock]:
    cursor = AsyncMock()
    cursor.fetchall.return_value = rows
    db = MagicMock()
    db.cursor.return_value.__aenter__.return_value = cursor
    return db, cursor


@pytest.mark.anyio
async def test_search_instruments_blank_query_skips_database() -> None:
    db, cursor = _fake_db([])
    assert await svc.search_instruments(db, "") == []
    assert await svc.search_instruments(db, "   ") == []
    assert await svc.search_instruments(db, "\t") == []
    cursor.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_search_instruments_sql_and_rows() -> None:
    sample_rows = [
        {
            "instrument_id": 30698,
            "symbol": "600000.SH",
            "code": "600000",
            "name": "浦发银行",
            "exchange": "XSHG",
        },
        {
            "instrument_id": 30697,
            "symbol": "600004.SH",
            "code": "600004",
            "name": "白云机场",
            "exchange": "XSHG",
        },
    ]
    db, cursor = _fake_db(sample_rows)
    res = await svc.search_instruments(db, " 6 ", limit=10, as_of=date(2026, 11, 26))
    assert res == sample_rows
    sql, params = cursor.execute.call_args.args
    sql = " ".join(sql.split())
    assert sql.count("%s") == len(params) == 12
    assert "FROM meta.instruments AS i" in sql
    assert "LEFT JOIN meta.stock_profile AS sp ON sp.instrument_id = i.instrument_id" in sql
    assert "sp.cnspell IS NOT NULL" not in sql
    assert "sp.source" not in sql
    assert "i.asset = 'stock' AND i.exchange = ANY(%s) AND i.status = 'active'" in sql
    assert "(i.delist_date IS NULL OR i.delist_date > %s)" in sql
    assert r"i.symbol !~ '^(900[0-9]{3}\.SH|200[0-9]{3}\.SZ|201872\.SZ)$'" in sql
    like = r"ILIKE %s ESCAPE '\'"
    spell = "BTRIM(COALESCE(sp.cnspell, ''))"
    assert (f"i.symbol {like} OR COALESCE(i.name, '') {like} OR {spell} {like}") in sql
    assert (
        "ORDER BY CASE "
        "WHEN UPPER(i.symbol) = %s OR split_part(UPPER(i.symbol), '.', 1) = %s THEN 0 "
        f"WHEN i.symbol {like} OR UPPER({spell}) = %s THEN 1 "
        f"WHEN COALESCE(i.name, '') {like} OR {spell} {like} THEN 2 "
        "ELSE 3 END, i.symbol ASC LIMIT %s"
    ) in sql


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "exchanges", "code", "spell"),
    [
        ("gzmt", ["XSHE", "XSHG"], "GZMT", "GZMT"),
        ("GZMT", ["XSHE", "XSHG"], "GZMT", "GZMT"),
        (" GzMt ", ["XSHE", "XSHG"], "GZMT", "GZMT"),
        ("gz", ["XSHE", "XSHG"], "GZ", "GZ"),
        ("zmt", ["XSHE", "XSHG"], "ZMT", "ZMT"),
        ("sh60051", ["XSHG"], "60051", "SH60051"),
        ("sz000001", ["XSHE"], "000001", "SZ000001"),
        ("SHJC", ["XSHE", "XSHG"], "SHJC", "SHJC"),
        ("SZNY", ["XSHE", "XSHG"], "SZNY", "SZNY"),
        ("sh", ["XSHE", "XSHG"], "SH", "SH"),
        ("sz", ["XSHE", "XSHG"], "SZ", "SZ"),
    ],
)
async def test_search_instruments_parameters(
    query: str, exchanges: list[str], code: str, spell: str
) -> None:
    db, cursor = _fake_db([])
    day = date(2026, 11, 26)
    await svc.search_instruments(db, query, limit=15, as_of=day)
    _, params = cursor.execute.call_args.args
    name = query.strip()
    assert params == (
        exchanges,
        day,
        f"%{code}%",
        f"%{name}%",
        f"%{spell}%",
        code,
        code,
        f"{code}%",
        spell,
        f"{name}%",
        f"{spell}%",
        15,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "escaped"),
    [("%", r"\%"), ("_", r"\_"), ("\\", r"\\"), (r"60%_\1", r"60\%\_\\1"), ("gz\\", r"gz\\")],
)
async def test_search_instruments_like_escape(query: str, escaped: str) -> None:
    db, cursor = _fake_db([])
    day = date(2026, 11, 26)
    await svc.search_instruments(db, query, as_of=day)
    _, params = cursor.execute.call_args.args
    assert params == (
        ["XSHE", "XSHG"],
        day,
        f"%{escaped.upper()}%",
        f"%{escaped}%",
        f"%{escaped.upper()}%",
        query.upper(),
        query.upper(),
        f"{escaped.upper()}%",
        query.upper(),
        f"{escaped}%",
        f"{escaped.upper()}%",
        10,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (100, 50)])
async def test_search_instruments_limit(limit: int, expected: int) -> None:
    db, cursor = _fake_db([])
    await svc.search_instruments(db, "600", limit=limit)
    _, params = cursor.execute.call_args.args
    assert params[11] == expected


def _make_client(tmp_path: Path, *, v1_only: bool = True) -> TestClient:
    settings = load_api_settings(
        Environment(
            tmp_path,
            {
                "JWT_SECRET": "fixture-key",
                "GETRICH_V1_DIAGNOSIS_ONLY": "true" if v1_only else "false",
            },
        )
    )
    app = create_app(settings)
    override_active_user(app)

    async def fake_db():
        yield object()

    app.dependency_overrides[get_db] = fake_db
    return TestClient(app)


def test_http_search_instruments_auth_validation_and_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, v1_only=True)
    token = create_token({"sub": UID}, "fixture-key", expires_in=60)
    auth = {"Authorization": f"Bearer {token}"}

    # 1) 未登录 401 + 4 项安全头
    path = "/v1/diagnosis/instruments/search"
    unauth = client.get(path, params={"q": "6"})
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "unauthorized"
    assert all(h in unauth.headers for h in HEADERS)

    # 2) 已登录正常搜索返回标准信封 + Cache-Control + 4 项安全头
    mock_search = AsyncMock(
        return_value=[
            {
                "instrument_id": 30322,
                "symbol": "600519.SH",
                "code": "600519",
                "name": "贵州茅台",
                "exchange": "XSHG",
            }
        ]
    )
    monkeypatch.setattr(svc, "search_instruments", mock_search)
    ok_resp = client.get(path, params={"q": "gzmt"}, headers=auth)
    assert ok_resp.status_code == 200
    assert ok_resp.headers["Cache-Control"] == "private, no-store"
    assert all(h in ok_resp.headers for h in HEADERS)
    body = ok_resp.json()
    assert body["code"] == 0
    assert body["data"]["items"] == [
        {
            "instrument_id": 30322,
            "symbol": "600519.SH",
            "code": "600519",
            "name": "贵州茅台",
            "exchange": "XSHG",
        }
    ]
    mock_search.assert_awaited_once()
    assert mock_search.call_args.args[1] == "gzmt"
    assert mock_search.call_args.kwargs == {"limit": 10}

    for query in ("60051", "a" * 64):
        resp = client.get(path, params={"q": query, "limit": 50}, headers=auth)
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "private, no-store"
        assert all(h in resp.headers for h in HEADERS)
        assert mock_search.call_args.args[1] == query
        assert mock_search.call_args.kwargs == {"limit": 50}

    # 3) limit 越界与超长 q 返回诊断 422 契约
    for suffix in ("q=6&limit=0", "q=6&limit=51", f"q={'6' * 65}"):
        invalid = client.get(f"{path}?{suffix}", headers=auth)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "validation_error"
        assert all(h in invalid.headers for h in HEADERS)
    assert mock_search.await_count == 3
