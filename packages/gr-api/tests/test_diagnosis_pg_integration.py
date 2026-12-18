"""持仓诊断打真实 PostgreSQL 的端到端用例。

默认跳过，需要真库时::

    GETRICH_TEST_PG=1 uv run pytest \
        packages/gr-api/tests/test_diagnosis_pg_integration.py -v

覆盖 ``diag`` 不在 search_path 时的完整 SQL、UUID 参数绑定、请求幂等、跨用户计算
复用、请求级数据隔离、范围校验、历史别名、重算拒绝及 5 方案 × 100 行上限。
夹具迁移随机命名的空库，结束后强制删除测试库。
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from gr_api.deps import get_db, require_diagnosis_user
from gr_api.errors import ApiError, Conflict
from gr_api.routers import diagnosis as diag_router
from gr_api.schemas.diagnosis import (
    CalculationOptions,
    HoldingItem,
    PortfolioPlan,
    RecomputeRequest,
    SnapshotRequest,
)
from gr_api.schemas.diagnosis_response import DataQualityResponse, DiagnosisResult, ReportResponse
from gr_api.services import diagnosis as svc, diagnosis_publication as pub_mode
from gr_db import POSTGRES_DDL_DIR
from httpx import ASGITransport, AsyncClient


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

_TZ = ZoneInfo("Asia/Shanghai")
_AS_OF = date(2099, 1, 5)
# 连续自然日（含周末休市行）：历史收益要求日历完整，否则不判断相邻开市日。
_CALENDAR = [_AS_OF - timedelta(days=i) for i in range(220)]
_OPEN_DAYS = sorted(d for d in _CALENDAR if d.weekday() < 5)
_DATA_VERSION = "diagnosis-pg-test-20990105"
_SYMBOL_A = "888881.SH"
_SYMBOL_B = "888882.SZ"
_SYMBOL_BJ = "888883.BJ"
_ALIAS_OLD = "888884.SZ"  # 历史代码，只在 meta.symbol_map 中
_BULK = [f"8880{i:02d}.SH" for i in range(100)]
_NAME = "diagnosis-pg-test"
_EMAIL_PREFIX = "diagnosis-pg-test-"


@pytest.fixture(scope="module")
def replay_helpers():
    return run_path(str(Path(__file__).parents[2] / "gr-data/tests/test_diagnosis_daily_pg.py"))


@pytest.fixture(scope="module")
def diagnosis_dsn(replay_helpers):
    with replay_helpers["isolated_dsn"]() as dsn:
        yield dsn


async def _connect(dsn: str, *, autocommit: bool = False) -> DictConnection:
    """连接测试库；失败时不让 pytest traceback 打印含密码的 DSN。"""
    import psycopg
    from psycopg.rows import dict_row

    try:
        return await psycopg.AsyncConnection.connect(
            dsn,
            autocommit=autocommit,
            row_factory=dict_row,
            options="-c timezone=Asia/Shanghai -c search_path=app,market,meta,public",
        )
    except psycopg.OperationalError:
        pytest.fail(
            "unable to connect to PostgreSQL for diagnosis integration tests", pytrace=False
        )


@pytest.fixture
async def diagnosis_db(
    monkeypatch: pytest.MonkeyPatch,
    diagnosis_dsn: str,
) -> AsyncIterator[tuple[DictConnection, UUID, UUID]]:
    """准备两名用户、范围内外标的、历史别名、交易日和独立数据版本。"""
    monkeypatch.setattr(svc, "_today", lambda: date(2099, 1, 6))
    conn = await _connect(diagnosis_dsn)
    user_a = uuid4()
    user_b = uuid4()
    try:
        await _cleanup(conn)
        async with conn.cursor() as cur:
            await cur.executemany(
                """
                INSERT INTO app.users (id, email, password, name)
                VALUES (%(id)s, %(email)s, 'x', '诊断 PG 测试用户')
                """,
                [
                    {"id": user_a, "email": f"{_EMAIL_PREFIX}{user_a.hex}@example.invalid"},
                    {"id": user_b, "email": f"{_EMAIL_PREFIX}{user_b.hex}@example.invalid"},
                ],
            )
            await cur.executemany(
                """
                INSERT INTO meta.trading_calendar (exchange, trading_day, is_open)
                VALUES (%(exchange)s, %(day)s, %(open)s)
                ON CONFLICT (exchange, trading_day) DO UPDATE SET is_open = EXCLUDED.is_open
                """,
                [
                    {"exchange": exchange, "day": d, "open": d.weekday() < 5}
                    for exchange in ("XSHG", "XSHE")
                    for d in _CALENDAR
                ],
            )
            await cur.executemany(
                """
                INSERT INTO market.stock_suspend_coverage
                    (trading_day, source, raw_sha256, observed_at)
                VALUES (%(day)s, 'tushare', repeat('0', 64), now())
                ON CONFLICT DO NOTHING
                """,
                [{"day": d} for d in _OPEN_DAYS],
            )
            await cur.executemany(
                """
                INSERT INTO meta.instruments (symbol, asset, exchange, name, list_date, status)
                VALUES (%(symbol)s, 'stock', %(exchange)s, %(name)s, DATE '2098-01-02', 'active')
                """,
                [
                    {"symbol": _SYMBOL_A, "exchange": "XSHG", "name": _NAME},
                    {"symbol": _SYMBOL_B, "exchange": "XSHE", "name": _NAME},
                    {"symbol": _SYMBOL_BJ, "exchange": "XBSE", "name": _NAME},
                    *({"symbol": s, "exchange": "XSHG", "name": _NAME} for s in _BULK),
                ],
            )
            await cur.execute(
                """
                INSERT INTO meta.symbol_map (instrument_id, source, source_symbol)
                SELECT instrument_id, 'diagnosis-pg-test', %s
                FROM meta.instruments WHERE symbol = %s
                """,
                (_ALIAS_OLD, _SYMBOL_B),
            )
            await cur.execute(
                """
                INSERT INTO diag.data_version (data_version_id, snapshot_at, schemas_covered)
                VALUES (%s, %s, ARRAY['market', 'meta', 'classify'])
                """,
                (_DATA_VERSION, datetime(2099, 1, 5, 18, 0, tzinfo=_TZ)),
            )
        await conn.commit()
        yield conn, user_a, user_b
    finally:
        await conn.rollback()
        await _cleanup(conn)
        await conn.close()


async def _cleanup(conn: DictConnection) -> None:
    """只删除本文件创建的数据。"""
    async with conn.cursor() as cur:
        await cur.execute(
            "DELETE FROM diag.portfolio_snapshot WHERE data_fingerprint = %s", (_DATA_VERSION,)
        )
        await cur.execute(
            "DELETE FROM diag.diagnosis_run WHERE data_fingerprint = %s", (_DATA_VERSION,)
        )
        await cur.execute(
            "DELETE FROM diag.data_version WHERE data_version_id = %s", (_DATA_VERSION,)
        )
        await cur.execute("DELETE FROM meta.symbol_map WHERE source = 'diagnosis-pg-test'")
        await cur.execute(
            """
            DELETE FROM market.stock_bar_1d WHERE instrument_id IN (
                SELECT instrument_id FROM meta.instruments WHERE name = %s
            )
            """,
            (_NAME,),
        )
        await cur.execute("DELETE FROM meta.instruments WHERE name = %s", (_NAME,))
        await cur.execute(
            "DELETE FROM meta.trading_calendar WHERE exchange IN ('XSHG', 'XSHE') "
            "AND trading_day = ANY(%s)",
            (_CALENDAR,),
        )
        await cur.execute(
            "DELETE FROM market.stock_suspend_coverage WHERE source = 'tushare' "
            "AND trading_day = ANY(%s)",
            (_CALENDAR,),
        )
        await cur.execute("DELETE FROM app.users WHERE email LIKE %s", (f"{_EMAIL_PREFIX}%",))
    await conn.commit()


def _request(
    plan_id: str,
    holdings: list[HoldingItem],
    *,
    label: str | None = None,
) -> SnapshotRequest:
    return SnapshotRequest(
        plans=[PortfolioPlan(plan_id=plan_id, label=label, holdings=holdings)],
        as_of_date=_AS_OF,
    )


async def test_sql_end_to_end_cache_reuse_and_request_isolation(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    db, user_a, user_b = diagnosis_db
    request_a = _request(
        "before",
        [
            HoldingItem(symbol=_SYMBOL_A, weight=Decimal(50)),
            HoldingItem(symbol="GARBAGE", weight=Decimal(50)),
        ],
        label="before",
    )
    request_b = _request(
        "my-portfolio", [HoldingItem(symbol=_SYMBOL_A, weight=Decimal(100))], label="mine"
    )
    request_c = _request(
        "another-complete-plan",
        [HoldingItem(symbol=_SYMBOL_A, weight=Decimal(100))],
        label="another label",
    )

    accepted_a, status_a = await svc.create_snapshot(db, request_a, user_id=str(user_a))
    key = str(uuid4())
    accepted_b, status_b = await svc.create_snapshot(
        db, request_b, user_id=str(user_b), idempotency_key=key
    )
    repeated_b, repeated_status = await svc.create_snapshot(
        db, request_b, user_id=str(user_b), idempotency_key=key
    )
    accepted_c, status_c = await svc.create_snapshot(db, request_c, user_id=str(user_a))

    assert (status_a, status_b, repeated_status, status_c) == (201, 201, 200, 201)
    assert repeated_b["snapshot_id"] == accepted_b["snapshot_id"]

    result_a = await svc.get_result(db, UUID(accepted_a["snapshot_id"]), user_id=str(user_a))
    result_b = await svc.get_result(db, UUID(accepted_b["snapshot_id"]), user_id=str(user_b))
    report_b = await svc.get_report(db, UUID(accepted_b["snapshot_id"]), user_id=str(user_b))
    result_c = await svc.get_result(db, UUID(accepted_c["snapshot_id"]), user_id=str(user_a))

    plan_a = result_a["plans"][0]
    plan_b = result_b["plans"][0]
    assert plan_a["plan_id"] == "before"
    assert any(i["code"] == "unresolved" for i in result_a["data_quality"]["plans"][0]["issues"])
    assert plan_a["input"]["calculation_coverage_ratio"] == 0.5
    # 不完整与完整输入必须隔离；相同完整输入仍可跨用户复用，plan元数据不进缓存。
    assert plan_a["section_a"]["value"]["topn"]["status"] == "unavailable"
    assert plan_b["section_a"]["value"]["topn"]["value"][0]["weight"] == 1.0
    assert plan_b["plan_id"] == "my-portfolio"
    assert plan_b["label"] == "mine"
    assert plan_b["input"]["calculation_coverage_ratio"] == 1.0
    assert result_b["data_fingerprint"] == _DATA_VERSION
    assert result_b["options"]["correlation_window"]["end"] == _AS_OF.isoformat()
    assert report_b["snapshot_id"] == accepted_b["snapshot_id"]
    assert result_c["plans"][0]["plan_id"] == "another-complete-plan"
    assert result_c["plans"][0]["label"] == "another label"
    assert result_c["plans"][0]["input"]["calculation_coverage_ratio"] == 1.0

    async with db.cursor() as cur:
        await cur.execute(
            "SELECT snapshot_id,run_id FROM diag.snapshot_run WHERE snapshot_id=ANY(%s::uuid[])",
            ([accepted_a["snapshot_id"], accepted_b["snapshot_id"], accepted_c["snapshot_id"]],),
        )
        bindings = {str(row["snapshot_id"]): row["run_id"] for row in await cur.fetchall()}
        assert len(bindings) == 3
        assert bindings[accepted_a["snapshot_id"]] != bindings[accepted_b["snapshot_id"]]
        assert bindings[accepted_b["snapshot_id"]] == bindings[accepted_c["snapshot_id"]]
        await cur.execute(
            "SELECT COUNT(*)::int AS runs FROM diag.diagnosis_run WHERE data_fingerprint = %s",
            (_DATA_VERSION,),
        )
        row = await cur.fetchone()
    assert row is not None and row["runs"] == 2


async def test_equal_weight_baseline_metrics_on_real_sql(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    db, user_a, _user_b = diagnosis_db
    request = _request("pair", [HoldingItem(symbol=_SYMBOL_A), HoldingItem(symbol=_SYMBOL_B)])

    accepted, status = await svc.create_snapshot(db, request, user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    section_a = result["plans"][0]["section_a"]["value"]

    assert status == 201
    assert section_a["l1_count"]["value"] == 2
    assert section_a["hhi"]["value"] == pytest.approx(0.5)
    assert section_a["l2_effective_count"]["value"] == pytest.approx(2.0)
    assert [t["weight"] for t in section_a["topn"]["value"]] == [0.5, 1.0, 1.0]
    # 无估值数据：分布全落缺失档并降级，不判不可用
    assert section_a["mktcap_distribution"]["value"]["missing_or_invalid"] == 1.0
    assert section_a["mktcap_distribution"]["status"] == "degraded"
    assert section_a["industry_distribution"]["reason_code"] == "data_not_validated"


async def test_historical_alias_and_out_of_scope_assets(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    db, user_a, _ = diagnosis_db
    alias = _request("alias", [HoldingItem(symbol=_ALIAS_OLD), HoldingItem(symbol=_SYMBOL_B)])
    accepted, _ = await svc.create_snapshot(db, alias, user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    holdings = result["plans"][0]["input"]["holdings"]
    assert [h["status"] for h in holdings] == ["resolved", "duplicate"]
    assert result["resolved_intent"] == "single_instrument"

    beijing = _request("bj", [HoldingItem(symbol=_SYMBOL_A), HoldingItem(symbol=_SYMBOL_BJ)])
    with pytest.raises(ApiError) as exc_info:
        await svc.create_snapshot(db, beijing, user_id=str(user_a))
    assert exc_info.value.http_status == 422
    assert exc_info.value.issues[0]["path"] == "/plans/0/holdings/1/symbol"


async def test_history_date_is_rejected_and_recompute_is_refused(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    db, user_a, user_b = diagnosis_db
    early = SnapshotRequest(
        plans=[PortfolioPlan(plan_id="p", holdings=[HoldingItem(symbol=_SYMBOL_A)])],
        as_of_date=_AS_OF - timedelta(days=1),
    )
    with pytest.raises(ApiError) as exc_info:
        await svc.create_snapshot(db, early, user_id=str(user_a))
    assert exc_info.value.issues[0]["code"] == "feature_not_available"

    accepted, _ = await svc.create_snapshot(
        db, _request("p", [HoldingItem(symbol=_SYMBOL_A)]), user_id=str(user_a)
    )
    snapshot_id = UUID(accepted["snapshot_id"])
    with pytest.raises(svc.BaseDataVersionUnavailableError):
        await svc.recompute_snapshot(db, snapshot_id, RecomputeRequest(), user_id=str(user_a))
    from gr_api.errors import Forbidden

    with pytest.raises(Forbidden):
        await svc.recompute_snapshot(db, snapshot_id, RecomputeRequest(), user_id=str(user_b))


async def test_recompute_path_creates_linked_snapshot_when_base_is_available(
    diagnosis_db: tuple[DictConnection, UUID, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-022 2b 落地后的成功路径：沿用原方案、日期与数据版本，只覆盖给出的选项。"""
    db, user_a, _ = diagnosis_db
    accepted, _ = await svc.create_snapshot(
        db,
        _request("p", [HoldingItem(symbol=_SYMBOL_A, weight=Decimal(1))], label="mine"),
        user_id=str(user_a),
    )
    base_id = UUID(accepted["snapshot_id"])

    async def available(*_args: object) -> bool:
        return True

    monkeypatch.setattr(svc, "_base_data_version_available", available)
    body = RecomputeRequest.model_validate(
        {"options": {"correlation_window": {"start": "2099-01-01", "end": "2099-01-05"}}}
    )
    key = str(uuid4())
    recomputed, status = await svc.recompute_snapshot(
        db, base_id, body, user_id=str(user_a), idempotency_key=key
    )
    replay, replay_status = await svc.recompute_snapshot(
        db, base_id, body, user_id=str(user_a), idempotency_key=key
    )
    with pytest.raises(Conflict):
        await svc.recompute_snapshot(
            db, base_id, RecomputeRequest(), user_id=str(user_a), idempotency_key=key
        )

    assert (status, replay_status) == (201, 200)
    assert replay["snapshot_id"] == recomputed["snapshot_id"] != str(base_id)
    result = await svc.get_result(db, UUID(recomputed["snapshot_id"]), user_id=str(user_a))
    base = await svc.get_result(db, base_id, user_id=str(user_a))
    assert result["base_snapshot_id"] == str(base_id)
    assert result["options"]["correlation_window"] == {"start": "2099-01-01", "end": "2099-01-05"}
    assert result["options"]["beta_window"] == base["options"]["beta_window"]
    assert result["plans"][0]["label"] == "mine"
    assert result["data_fingerprint"] == base["data_fingerprint"]


async def test_five_plans_with_one_hundred_rows_each(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    """PA-02/PA-03 输入上限的边界验收；不作为性能达标证据。"""
    db, user_a, _ = diagnosis_db
    plans = [
        PortfolioPlan(
            plan_id=f"p{p}",
            holdings=[
                HoldingItem(symbol=s, weight=Decimal(1 + (i + p) % 7)) for i, s in enumerate(_BULK)
            ],
        )
        for p in range(5)
    ]
    request = SnapshotRequest(plans=plans, as_of_date=_AS_OF)
    accepted, status = await svc.create_snapshot(db, request, user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))

    assert status == 201
    assert result["resolved_intent"] == "multi_portfolio"
    assert [p["section_a"]["value"]["l1_count"]["value"] for p in result["plans"]] == [100] * 5
    assert result["comparison"]["reason_code"] == "feature_not_available"


async def test_concurrent_authenticated_requests_are_idempotent(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
    diagnosis_dsn: str,
) -> None:
    _db, user_a, _user_b = diagnosis_db
    request = _request("concurrent", [HoldingItem(symbol=_SYMBOL_A)])
    key = str(uuid4())

    async def submit() -> tuple[dict, int]:
        conn = await _connect(diagnosis_dsn, autocommit=True)
        try:
            return await svc.create_snapshot(
                conn, request, user_id=str(user_a), idempotency_key=key
            )
        finally:
            await conn.close()

    left, right = await asyncio.gather(submit(), submit())

    assert left[0]["snapshot_id"] == right[0]["snapshot_id"]
    assert sorted((left[1], right[1])) == [200, 201]


async def test_new_resources_key_conflict_and_failed_plan_isolation(diagnosis_db, monkeypatch):
    db, user_a, _ = diagnosis_db
    req = _request("p", [HoldingItem(symbol=_SYMBOL_A)])
    first, _ = await svc.create_snapshot(db, req, user_id=str(user_a))
    second, _ = await svc.create_snapshot(db, req, user_id=str(user_a))
    assert first["snapshot_id"] != second["snapshot_id"]
    key = str(uuid4())
    await svc.create_snapshot(db, req, user_id=str(user_a), idempotency_key=key)
    different = _request("renamed", [HoldingItem(symbol=_SYMBOL_A)])
    with pytest.raises(Conflict):
        await svc.create_snapshot(db, different, user_id=str(user_a), idempotency_key=key)

    original = svc._compute_plan

    async def faulty(*args, **kwargs):
        if kwargs["item"].plan_id == "broken":
            raise RuntimeError("private diagnostic detail must not appear in response")
        return await original(*args, **kwargs)

    monkeypatch.setattr(svc, "_compute_plan", faulty)
    pair = SnapshotRequest(
        plans=[
            req.plans[0],
            PortfolioPlan(plan_id="broken", holdings=[HoldingItem(symbol=_SYMBOL_B)]),
        ],
        as_of_date=_AS_OF,
    )
    submitted, _ = await svc.create_snapshot(db, pair, user_id=str(user_a))
    result = await svc.get_result(db, UUID(submitted["snapshot_id"]), user_id=str(user_a))
    assert result["run_status"] == "partially_succeeded"
    assert result["plans"][1]["run_status"] == "failed"
    assert "private diagnostic detail" not in str(result)
    assert result["comparison"]["reason_code"] == "feature_not_available"
    monkeypatch.setattr(svc, "_compute_plan", original)
    retry, _ = await svc.create_snapshot(db, pair, user_id=str(user_a))
    retried = await svc.get_result(db, UUID(retry["snapshot_id"]), user_id=str(user_a))
    assert retried["plans"][1]["section_a"]["status"] == "ready"
    original_result = await svc.get_result(db, UUID(submitted["snapshot_id"]), user_id=str(user_a))
    assert original_result == result


async def test_key_replay_uses_original_snapshot_before_resolving_latest_data(
    diagnosis_db, monkeypatch
):
    db, user_a, _ = diagnosis_db
    key = str(uuid4())
    req = _request("frozen", [HoldingItem(symbol=_SYMBOL_A)])
    first, _ = await svc.create_snapshot(db, req, user_id=str(user_a), idempotency_key=key)

    async def no_latest_data(*args, **kwargs):
        raise AssertionError("replay must not resolve the current data version")

    monkeypatch.setattr(svc, "get_data_version", no_latest_data)
    replay, code = await svc.create_snapshot(db, req, user_id=str(user_a), idempotency_key=key)
    assert code == 200
    assert replay == first


async def test_historical_correlation_and_volatility_on_real_sql(
    diagnosis_db: tuple[DictConnection, UUID, UUID],
) -> None:
    """日线 + 复权因子 + 停复牌覆盖的真实 SQL 路径：B 波动率与 D 历史相关性出数。"""
    db, user_a, _ = diagnosis_db
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT symbol, instrument_id FROM meta.instruments WHERE symbol = ANY(%s)",
            ([_SYMBOL_A, _SYMBOL_B],),
        )
        ids = {r["symbol"]: r["instrument_id"] for r in await cur.fetchall()}
        rows = []
        price_a, price_b = Decimal(10), Decimal(20)
        for i, day in enumerate(_OPEN_DAYS):
            step = Decimal("1.01") if i % 2 else Decimal("0.995")
            price_a *= step
            price_b *= step * step  # 与 A 同向，日收益不同但高度相关
            for symbol, price in ((_SYMBOL_A, price_a), (_SYMBOL_B, price_b)):
                rows.append(
                    {
                        "id": ids[symbol],
                        "dt": day,
                        "close": price.quantize(Decimal("0.000001")),
                        # 复权因子在中途翻倍、价格减半：复权收盘价连续，不能当成 -50% 收益
                        "factor": Decimal(2) if i >= 60 else Decimal(1),
                    }
                )
        for row in rows:
            if row["factor"] == 2:
                row["close"] = (row["close"] / 2).quantize(Decimal("0.000001"))
        await cur.executemany(
            """
            INSERT INTO market.stock_bar_1d (
                instrument_id, dt, trading_day, close, adj_factor, trading_status, source
            ) VALUES (%(id)s, %(dt)s, %(dt)s, %(close)s, %(factor)s, 'NORMAL', 'tushare')
            """,
            rows,
        )
    await db.commit()

    request = _request("hist", [HoldingItem(symbol=_SYMBOL_A), HoldingItem(symbol=_SYMBOL_B)])
    accepted, _ = await svc.create_snapshot(db, request, user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    plan = result["plans"][0]

    betas = plan["section_b"]["value"]["instrument_betas"]["value"]
    vol = betas[0]["historical_volatility"]
    assert vol["status"] == "ok"
    assert vol["sample_count"] == len(_OPEN_DAYS) - 1
    assert vol["value"] < 0.5  # 复权衔接正确时不会出现 -50% 的单日收益
    correlation = plan["section_d"]["value"]["correlation"]["by_method"]["historical"]
    assert correlation["status"] == "ok"
    assert correlation["value"]["matrix"][0][1] > 0.99
    assert plan["cov"]["computed"] == ["historical"]
    assert plan["cov"]["primary"] is None
    pairs = plan["section_d"]["value"]["high_correlation_pairs"]["by_method"]["historical"]
    assert len(pairs["value"]) == 1
    report = await svc.get_report(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    kinds = {s["section_id"]: s["content"]["status"] for s in report["sections"]}
    assert kinds["hist:risk"] == kinds["hist:diversification"] == "ready"


async def test_model_risk_path_with_injected_risk_model(
    diagnosis_db: tuple[DictConnection, UUID, UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """注入风险截面走完整服务路径：模型身份回显、B／D 模型口径出数、未识别份额时整体阻断。"""
    import numpy as np
    from gr_api.diagnosis_calc.model_risk import RiskModelInputs

    db, user_a, _ = diagnosis_db
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT symbol, instrument_id FROM meta.instruments WHERE symbol = ANY(%s)",
            ([_SYMBOL_A, _SYMBOL_B],),
        )
        ids = {r["symbol"]: r["instrument_id"] for r in await cur.fetchall()}

    async def loaded(*_args: object, **_kwargs: object) -> svc.LoadedRiskModel:
        return svc.LoadedRiskModel(
            inputs=RiskModelInputs(
                factor_codes=("comovement", "size"),
                factor_covariance=np.array([[0.04, 0.002], [0.002, 0.01]]),
                exposures={
                    ids[_SYMBOL_A]: np.array([1.0, 0.5]),
                    ids[_SYMBOL_B]: np.array([0.9, -0.3]),
                },
                specific_variance={ids[_SYMBOL_A]: 0.02, ids[_SYMBOL_B]: 0.03},
                market_factor="comovement",
                style_factors=frozenset({"size"}),
            ),
            model_id="rq_test_model",
            model_version="v2",
            model_date=_AS_OF,
        )

    monkeypatch.setattr(svc, "_load_risk_model", loaded)
    pair = [
        HoldingItem(symbol=_SYMBOL_A, weight=Decimal(60)),
        HoldingItem(symbol=_SYMBOL_B, weight=Decimal(40)),
    ]
    accepted, _ = await svc.create_snapshot(db, _request("model", pair), user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    plan = result["plans"][0]
    assert plan["cov"]["forward_model"] == {
        "model_id": "rq_test_model",
        "model_version": "v2",
        "model_date": _AS_OF.isoformat(),
    }
    assert plan["cov"]["primary"] == "forward"
    assert "forward" in plan["cov"]["computed"]
    risk = plan["section_b"]["value"]
    vol = risk["volatility"]["by_method"]["forward"]["value"]
    w = np.array([0.6, 0.4])
    b = np.array([[1.0, 0.5], [0.9, -0.3]])
    sigma = b @ np.array([[0.04, 0.002], [0.002, 0.01]]) @ b.T + np.diag([0.02, 0.03])
    assert vol == pytest.approx(float(np.sqrt(w @ sigma @ w)))
    assert risk["l4_effective_count"]["status"] == "ok"
    assert plan["section_d"]["value"]["style_exposure"]["value"] == pytest.approx(
        {"size": 0.6 * 0.5 + 0.4 * -0.3}
    )
    assert any("rq_test_model" in text for text in result["disclosures"])
    report = await svc.get_report(
        db, UUID(accepted["snapshot_id"]), user_id=str(user_a), user_level="pro"
    )
    risk_blocks = {s["section_id"]: s for s in report["sections"]}["model:risk"]["content"]
    assert risk_blocks["status"] == "ready"

    partial = [*pair, HoldingItem(symbol="GARBAGE", weight=Decimal(10))]
    accepted, _ = await svc.create_snapshot(db, _request("partial", partial), user_id=str(user_a))
    result = await svc.get_result(db, UUID(accepted["snapshot_id"]), user_id=str(user_a))
    risk = result["plans"][0]["section_b"]["value"]
    assert risk["volatility"]["by_method"]["forward"]["reason_code"] == "coverage_below_threshold"
    assert risk["l3_effective_count"]["reason_code"] == "coverage_below_threshold"


async def _replay_request(dsn, tmp_path, replay_helpers, monkeypatch, *, legacy=False):
    d1, d2, version = await asyncio.to_thread(
        replay_helpers["seed_replay_days"], dsn, tmp_path, monkeypatch, legacy=legacy
    )
    monkeypatch.setattr(svc.publication, "_latest_completed_date", lambda: d2)
    symbols = ("600000.SH",) if legacy else ("600000.SH", "000001.SZ")
    request = _request("legacy" if legacy else "sealed", [HoldingItem(symbol=s) for s in symbols])
    request.as_of_date = d2
    if legacy:
        request.options = CalculationOptions(replay_start=d1)
    return request, version


async def _submit(conn, request, key=None):
    accepted, code = await svc.create_snapshot(conn, request, user_id=None, idempotency_key=key)
    assert code == 201
    sid = UUID(accepted["snapshot_id"])
    return sid, await svc.get_result(conn, sid, user_id=None)


async def test_sealed_snapshot_reuses_replay_for_new_benchmark(
    legacy_dsn, tmp_path, replay_helpers, monkeypatch
):
    # 回放数据会提交真实股票代码，使用函数级隔离库，避免污染共享诊断库。
    request, version = await _replay_request(legacy_dsn, tmp_path, replay_helpers, monkeypatch)
    key = uuid4().hex
    original_compute = svc._compute_plan

    async def compute(*args, **kwargs):
        payload, facts = await original_compute(*args, **kwargs)
        facts.setdefault("industry_names", {})["fixture-sector"] = "冻结行业标签"
        return payload, facts

    monkeypatch.setattr(svc, "_compute_plan", compute)
    async with await _connect(legacy_dsn) as conn:
        async with svc.publication.consistent_read(conn, mutation=True):
            sid, first = await _submit(conn, request, key)
            await _assert_frozen_result(conn, sid, first)
            cur = await conn.execute(
                "SELECT payload FROM diag.diagnosis_run WHERE data_fingerprint=%s", (version,)
            )
            cached = await cur.fetchall()
            assert cached and all(
                row["payload"] and not ({"blindspots", "profile"} & row["payload"].keys())
                for row in cached
            )
        original = first["plans"][0]["section_c"]["value"]["replay"]["value"]
        assert first["data_fingerprint"] == version
        assert original["nav"] == [1.0, 1.05] and len(original["limiting_instrument_ids"]) == 2

        async def unexpected(*args, **kwargs):
            pytest.fail("benchmark-only recompute queried the replay reader")

        with monkeypatch.context() as patch:
            patch.setattr(svc, "replay_snapshot", unexpected)
            async with svc.publication.consistent_read(conn, mutation=True):
                accepted, _ = await svc.recompute_snapshot(
                    conn,
                    sid,
                    RecomputeRequest(options=CalculationOptions(benchmark="H00905.CSI")),
                    user_id=None,
                )
                rerun_id = UUID(accepted["snapshot_id"])
                second = await svc.get_result(conn, rerun_id, user_id=None)
                await _assert_frozen_result(conn, rerun_id, second)
        assert second["plans"][0]["section_c"]["value"]["replay"]["value"] == original

        async with (
            svc.publication.consistent_read(conn, mutation=True),
            conn.transaction(force_rollback=True),
        ):
            await conn.execute("SET LOCAL session_replication_role = 'replica'")
            await conn.execute(
                """DELETE FROM diag.replay_universe_member WHERE data_version_id=%s AND
                   instrument_id=(SELECT instrument_id FROM meta.instruments
                                     WHERE symbol='600000.SH')""",
                (version,),
            )
            await conn.execute("SET LOCAL session_replication_role = 'origin'")
            # 改用未缓存的权重组合，让方案重新核验封存成员。
            tampered = request.model_copy(deep=True)
            tampered.plans[0].holdings = [
                HoldingItem(symbol="600000.SH", weight=Decimal("0.6")),
                HoldingItem(symbol="000001.SZ", weight=Decimal("0.4")),
            ]
            tampered.plans.append(
                PortfolioPlan(plan_id="covered", holdings=[HoldingItem(symbol="000001.SZ")])
            )
            _, result = await _submit(conn, tampered)
            missing, covered = [p["section_c"] for p in result["plans"]]
            assert missing["reason_code"] == "data_not_validated"
            assert covered["status"] == "ready"

        async with conn.transaction(force_rollback=True):
            await conn.execute("SET LOCAL session_replication_role = 'replica'")
            await conn.execute(
                "DELETE FROM diag.benchmark_version_binding WHERE data_version_id=%s", (version,)
            )
            with pytest.raises(ApiError, match="publication is unavailable"):
                await svc.publication.require_publication(conn, version)

        await _assert_frozen_reads(conn, legacy_dsn, request, key, sid, first, version, monkeypatch)


@pytest.fixture
def legacy_dsn(replay_helpers):
    with replay_helpers["isolated_dsn"]() as dsn:
        yield dsn


async def test_manual_v1_publication_report_and_recompute(
    legacy_dsn, tmp_path, replay_helpers, monkeypatch
):
    req, version = await _replay_request(
        legacy_dsn, tmp_path, replay_helpers, monkeypatch, legacy=True
    )
    req.spec_version = "v1-model-20261031"
    async with await _connect(legacy_dsn) as conn:
        # 此用例在同一连接内模拟 064 前后的查询形状。
        conn.prepare_threshold = None
        async with svc.publication.consistent_read(conn, mutation=True):
            pub = await svc.publication.require_publication(conn)
            assert pub["available_options"]["replay"]["version"] == "pa12-local-v1"
            sid, report = await _submit(conn, req)
            assert report["data_fingerprint"] == version
            await svc.recompute_snapshot(conn, sid, RecomputeRequest(), user_id=None)
        for carrier in ("7.5", "7.6"):
            async with _rollback_publication(conn):
                await _assert_legacy_carrier_across_064(conn, sid, carrier)
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO diag.data_version_invalidation
                   (data_version_id,event_key,reason,dataset_key,partition_key)
                   VALUES (%s,'test-v1','fixture','meta.instruments','fixture')""",
                (version,),
            )
        async with svc.publication.consistent_read(conn, mutation=True):
            result = await svc.get_result(conn, sid, user_id=None)
            assert result["plans"][0]["section_c"]["value"]["replay"]["value"]["nav"] == [1.0, 1.0]
            with pytest.raises(Conflict):
                await svc.recompute_snapshot(conn, sid, RecomputeRequest(), user_id=None)


async def test_cold_run_without_publication_is_not_reused(
    legacy_dsn, tmp_path, replay_helpers, monkeypatch
):
    request, version = await _replay_request(legacy_dsn, tmp_path, replay_helpers, monkeypatch)
    async with await _connect(legacy_dsn) as conn:
        off_id, off = await _submit(conn, request)
        frozen = await _frozen(conn, off_id)
        assert off["data_fingerprint"] == version
        assert off["plans"][0]["cov"]["forward_model"] is None
        assert off["plans"][0]["section_c"]["status"] == "unavailable"
        cursor = await conn.execute(
            """SELECT r.run_id,r.status,p.weight_mode,p.resolved_holdings,p.input_context
               FROM diag.snapshot_run sr JOIN diag.diagnosis_run r USING(run_id)
               JOIN diag.portfolio_plan p USING(snapshot_id,plan_index) WHERE sr.snapshot_id=%s""",
            (off_id,),
        )
        old = await cursor.fetchone()
        assert old and old["status"] == "succeeded"
        legacy = dict(
            payload_schema_version=svc.PAYLOAD_SCHEMA_VERSION,
            weight_mode=old["weight_mode"],
            resolved_holdings=old["resolved_holdings"],
            resolved_as_of_date=off["as_of_date"],
            spec_version=off["spec_version"],
            data_fingerprint=version,
            resolved_options=off["options"],
            full_input_scope_hash=svc.diagnosis_scope.cache_scope(old["input_context"]),
        )
        await conn.execute(
            "UPDATE diag.diagnosis_run SET calculation_hash=%s WHERE run_id=%s",
            (svc._sha256(svc._canonical_json(legacy)), old["run_id"]),
        )
        await conn.commit()
        off_new, _ = await _submit(conn, request)
        await conn.rollback()
        async with pub_mode.consistent_read(conn, mutation=True):
            new_id, _ = await _submit(conn, request, uuid4().hex)
            rerun, _ = await svc.recompute_snapshot(
                conn, off_id, RecomputeRequest(), user_id=None, idempotency_key=uuid4().hex
            )
            ids = [off_id, off_new, new_id, UUID(rerun["snapshot_id"])]
            rows = await _runs(conn, ids)
            bindings = {r["snapshot_id"]: r["run_id"] for r in rows}
            assert bindings[off_id] == old["run_id"]
            assert len({bindings[i] for i in ids[:3]}) == 3
            assert bindings[new_id] == bindings[ids[3]]
            for sid in ids[2:]:
                result = (await _frozen(conn, sid))["result_payload"]
                for field in ("data_fingerprint", "spec_version", "as_of_date", "options"):
                    assert result[field] == off[field]
                plan = result["plans"][0]
                assert plan["section_b"]["value"]["model_coverage"]["status"] == "complete"
                assert plan["cov"]["forward_model"] is not None
                assert plan["section_c"]["value"]["replay"]["value"]["nav"] == [1.0, 1.05]
            now_on = await svc.get_result(conn, off_id, user_id=None)
            assert now_on == {**off, "publication": now_on["publication"]}
            assert await _frozen(conn, off_id) == frozen


async def _runs(conn, ids):
    cur = await conn.execute(
        "SELECT snapshot_id,run_id FROM diag.snapshot_run WHERE snapshot_id=ANY(%s)", (ids,)
    )
    return await cur.fetchall()


async def _frozen(conn, sid):
    cur = await conn.execute(
        "SELECT status,result_payload,xmin::text AS revision FROM diag.portfolio_snapshot "
        "WHERE snapshot_id=%s",
        (sid,),
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def _assert_frozen_result(conn, sid, result):
    row = await _frozen(conn, sid)
    assert row["status"] == result["run_status"] == "partially_succeeded"
    assert row["result_payload"] == result
    assert result["spec_version"] == "v2-full-20261201"
    publication = DiagnosisResult.model_validate(result).publication
    assert publication is not None and publication.calibrated is False
    assert publication.model_run_id and publication.units_evidence
    exposure = result["plans"][0]["section_a"]["value"]
    assert exposure["industry_labels"]["fixture-sector"] == "冻结行业标签"
    assert any("calibrated=false" in item for item in result["disclosures"])
    assert result["disclosures"] == result["data_quality"]["forced_disclosures"]
    issues = result["data_quality"]["plans"][0]["issues"]
    assert any(i["paths"][0].startswith("/blindspots/value/") for i in issues)


@asynccontextmanager
async def _rollback_publication(conn):
    async with pub_mode.consistent_read(conn, mutation=True), conn.transaction(force_rollback=True):
        yield


async def _assert_frozen_reads(conn, dsn, request, key, sid, result, version, monkeypatch):
    async with conn.transaction():
        token = (await svc.create_share_token(conn, sid, user_id=None))["token"]
    off_id, off = await _submit(conn, request)
    assert off["data_fingerprint"] == version and off["publication"] is None
    unfreshed = await _frozen(conn, off_id)
    assert unfreshed["result_payload"] == off
    original_row = await _frozen(conn, sid)
    await conn.rollback()
    async with pub_mode.consistent_read(conn):
        now_on = await svc.get_result(conn, off_id, user_id=None)
        publication = DiagnosisResult.model_validate(now_on).publication
        assert publication is not None
        assert publication.status == "available" and publication.recomputable
        for field in ("scope_type", "scope_id", "declared_metrics"):
            assert now_on["publication"][field] == result["publication"][field]
        assert (
            publication.model_run_id is publication.calibrated is publication.units_evidence is None
        )
        assert await _frozen(conn, off_id) == unfreshed

    async with _rollback_publication(conn):
        await conn.execute(
            """UPDATE diag.portfolio_snapshot SET result_payload=jsonb_set(
                   result_payload, '{publication,declared_metrics}',
                   (result_payload #> '{publication,declared_metrics}') - 'l4_effective_count')
               WHERE snapshot_id=%s""",
            (sid,),
        )
        for detail in (None, "holdings"):
            on = await svc.get_report(conn, sid, user_id=None, detail=detail)
            switch = pub_mode.enabled.set(False)
            try:
                off_report = await svc.get_report(conn, sid, user_id=None, detail=detail)
            finally:
                pub_mode.enabled.reset(switch)
            assert off_report["publication"] is None
            assert off_report["sections"] == on["sections"]
            risk = next(
                s["content"]["value"] for s in on["sections"] if s["section_id"] == "sealed:risk"
            )
            metrics = {
                card["metric_id"].split(":")[0]
                for block in risk
                if block["type"] == "metric_cards"
                for card in block["items"]
            }
            assert {"volatility.forward", "risk_contribution_ratio", "l4_largest_source"} <= metrics
            assert "l4_effective_count" not in metrics
            assert not any(b.get("text", "").startswith("L4") for b in risk)
            assert any(b["type"] == "holding_risk_comparison" for b in risk) is (detail is not None)

    async def get_conn():
        async with await _connect(dsn) as db:
            yield db

    connection = asynccontextmanager(get_conn)

    async def user():
        return str(uuid4())

    def forbidden(*args, **kwargs):
        pytest.fail("冻结 GET 重新组装或查询口径")

    # 失效由第二连接提交；同时间的两条按 event_key 稳定排序。
    async with connection() as writer, writer.transaction():
        await writer.execute(
            """INSERT INTO diag.data_version_invalidation
                   (data_version_id,event_key,reason,dataset_key,partition_key,invalidated_at)
               VALUES (%s,'z','last','meta.instruments','fixture','2026-12-02'),
                      (%s,'b','second','meta.instruments','fixture','2026-12-01'),
                      (%s,'a','first','meta.instruments','fixture','2026-12-01')""",
            (version, version, version),
        )

    app = FastAPI()
    app.state.settings = SimpleNamespace(web=SimpleNamespace(diagnosis_publications_enabled=True))
    app.include_router(diag_router.router, prefix="/v1")
    app.dependency_overrides[get_db] = get_conn
    app.dependency_overrides[require_diagnosis_user] = user
    monkeypatch.setattr(diag_router.pg_pool, "connection", connection)
    monkeypatch.setattr(svc, "get_active_spec_version", forbidden)
    monkeypatch.setattr(svc.presentation, "assemble", forbidden)
    expected = dict(
        result,
        publication=dict(
            result["publication"],
            status="invalidated",
            recomputable=False,
            invalidation_reasons=["first", "second", "last"],
        ),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        root = f"/v1/diagnosis/snapshots/{sid}"
        for route in ("result", "report", "data-quality", "stream"):
            response = await client.get(f"{root}/{route}")
            assert response.status_code == 200
            if route == "stream":
                frames = [
                    line[6:] for line in response.text.splitlines() if line.startswith("data: ")
                ]
                assert [json.loads(frame) for frame in frames][-1] == expected
                continue
            data = response.json()["data"]
            if route == "result":
                assert data == expected
            else:
                model = ReportResponse if route == "report" else DataQualityResponse
                model.model_validate(data)
        assert (await client.get(f"/v1/diagnosis/share/{token}/report")).status_code == 200

    async with pub_mode.consistent_read(conn, mutation=True):
        with pytest.raises(Conflict) as error:
            await svc.recompute_snapshot(
                conn, sid, RecomputeRequest(), user_id=None, idempotency_key=uuid4().hex
            )
        assert error.value.http_status == 409
        replay, code = await svc.create_snapshot(conn, request, user_id=None, idempotency_key=key)
        assert code == 200 and replay["snapshot_id"] == str(sid)
        assert await _frozen(conn, sid) == original_row


async def test_turning_publication_on_for_unpublished_frozen_snapshot(diagnosis_db):
    from psycopg.types.json import Jsonb

    db, owner, _ = diagnosis_db
    scope = dict(holdings=[], portfolio_hash="scope", metrics=["volatility"], private="hidden")
    await db.execute(
        "UPDATE diag.data_version SET available_options=%s WHERE data_version_id=%s",
        (Jsonb({"publication_scope": scope}), _DATA_VERSION),
    )
    request = _request("unpublished", [HoldingItem(symbol=_SYMBOL_A)])
    accepted, _ = await svc.create_snapshot(db, request, user_id=str(owner))
    sid = UUID(accepted["snapshot_id"])
    before = await _frozen(db, sid)
    await db.commit()
    async with pub_mode.consistent_read(db):
        result = await svc.get_result(db, sid, user_id=str(owner))
        DiagnosisResult.model_validate(result)
        assert result["publication"] == {
            "scope_type": "exact_portfolio",
            "scope_id": "scope",
            "declared_metrics": ["volatility"],
            "status": "unpublished",
            "recomputable": False,
            "invalidation_reasons": ["input_version_unavailable"],
            "model_run_id": None,
            "calibrated": None,
            "units_evidence": None,
        }
        assert result == {**before["result_payload"], "publication": result["publication"]}
        assert await _frozen(db, sid) == before


async def _assert_legacy_carrier_across_064(db, sid, carrier):
    raw = POSTGRES_DDL_DIR / "064_diag_v2_finalization.sql"
    await db.execute(
        """UPDATE diag.diagnosis_run AS r SET payload_schema_version=%s,
               payload=CASE WHEN %s='7.5' THEN payload #- '{section_c,value,period_comparison}'
                            ELSE payload END
           FROM diag.snapshot_run AS sr WHERE sr.snapshot_id=%s AND r.run_id=sr.run_id""",
        (carrier, carrier, sid),
    )
    await db.execute(
        "ALTER TABLE diag.portfolio_snapshot DROP COLUMN status, DROP COLUMN result_payload"
    )
    before = await svc.get_result(db, sid, user_id=None)
    assert before["spec_version"] == "v1-model-20261031"
    assert before["run_status"] == "partially_succeeded"
    (plan,) = before["plans"]
    assert plan["run_status"] == "partially_succeeded"
    hits = plan["blindspots"]["value"]
    assert all(hit["status"] == "unavailable" for hit in hits)
    assert [hit["reason_code"] for hit in hits] == ["spec_not_defined"] * 2 + [
        "feature_not_available"
    ] * 2
    profile = plan["profile"]
    assert (profile["status"], profile["reason_code"]) == ("unavailable", "spec_not_defined")
    quality = before["data_quality"]
    disclosures = before["disclosures"]
    assert quality["forced_disclosures"] == disclosures
    for prefix in (
        "本报告基于 ",
        "本报告分析当前输入持仓",
        "历史相关性与个股历史年化波动率",
        "历史回放按当前配置假设买入持有",
        "风险模型 calibrated=false；",
    ):
        assert any(text.startswith(prefix) for text in disclosures)
        assert any(text.startswith(prefix) for text in quality["forced_disclosures"])
    (plan_quality,) = quality["plans"]
    assert plan_quality.keys() == {"plan_id", "issues", "coverage_summary", "forced_disclosures"}
    assert plan_quality["plan_id"] == "legacy"
    assert plan_quality["coverage_summary"]["symbol_resolution"] == 1
    assert any(
        i["code"] == "spec_not_defined" and i["paths"] == ["/profile"]
        for i in plan_quality["issues"]
    )
    pub = before["publication"]
    assert pub["status"] == "available" and pub["recomputable"] is True
    assert pub["invalidation_reasons"] == []
    assert pub["calibrated"] is False and "volatility" in pub["declared_metrics"]
    cur = await db.execute(
        """SELECT available_options->'publication_scope' AS scope, run_id::text AS model_run_id
           FROM diag.data_version JOIN diag.data_version_component USING(data_version_id)
           WHERE data_version_id=%s AND dataset_key='factor.risk_bundle'""",
        (before["data_fingerprint"],),
    )
    row = await cur.fetchone()
    assert row and pub["scope_type"] == row["scope"]["scope_type"] == "security_universe"
    assert pub["scope_id"] == row["scope"]["universe_admission_id"]
    assert pub["model_run_id"] == row["model_run_id"] and pub["model_run_id"]
    assert set(pub["declared_metrics"]) == set(row["scope"]["metrics"])
    assert pub["units_evidence"] == {
        "source_units": {
            "covariance": "dec2_annual",
            "specific_risk": "dec_annual",
            "factor_return": "dec_daily",
            "specific_return": "dec_daily",
        },
        "evidence": "fixture",
        "stored_variance": "pct2_annual",
    }
    history = plan["section_c"]["value"]
    assert history["replay"]["value"]["nav"] == [1.0, 1.0]
    assert (history["period_comparison"] is None) is (carrier == "7.5")
    await db.execute(raw.read_text(encoding="utf-8"))
    assert (await _frozen(db, sid))["result_payload"] is None
    assert await svc.get_result(db, sid, user_id=None) == before


async def test_publication_concurrent_idempotency_and_atomic_assembly(
    legacy_dsn, tmp_path, replay_helpers, monkeypatch
):
    request, version = await _replay_request(legacy_dsn, tmp_path, replay_helpers, monkeypatch)

    async def submit(body, key=None):
        async with (
            await _connect(legacy_dsn) as conn,
            pub_mode.consistent_read(conn, mutation=True),
        ):
            return await svc.create_snapshot(conn, body, user_id=None, idempotency_key=key)

    same_key = uuid4().hex
    same = await asyncio.gather(submit(request, same_key), submit(request, same_key))
    assert sorted(code for _, code in same) == [200, 201]
    assert same[0][0]["snapshot_id"] == same[1][0]["snapshot_id"]

    renamed = request.model_copy(deep=True)
    renamed.plans[0].plan_id = "other"
    renamed.plans[0].label = "另一个方案"
    new_key = uuid4().hex
    conflict = await asyncio.gather(
        submit(request, new_key), submit(renamed, new_key), return_exceptions=True
    )
    assert sum(isinstance(item, Conflict) for item in conflict) == 1
    assert sum(isinstance(item, tuple) and item[1] == 201 for item in conflict) == 1

    separate = await asyncio.gather(submit(request), submit(renamed))
    ids = [UUID(accepted["snapshot_id"]) for accepted, _ in separate]
    assert ids[0] != ids[1]
    async with await _connect(legacy_dsn) as conn:
        rows = await _runs(conn, ids)
        assert len(rows) == 2 and rows[0]["run_id"] == rows[1]["run_id"]
        left, right = [(await _frozen(conn, sid))["result_payload"]["plans"][0] for sid in ids]
        assert (left["plan_id"], right["plan_id"]) == (request.plans[0].plan_id, "other")
        assert left["label"] is None and right["label"] == "另一个方案"

    original = svc._compute_plan

    async def compute(*args, **kwargs):
        if kwargs["item"].plan_id == "broken":
            raise RuntimeError("fixture calculation failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(svc, "_compute_plan", compute)
    broken = PortfolioPlan(plan_id="broken", holdings=[HoldingItem(symbol="600000.SH")])
    mixed = request.model_copy(update={"plans": [request.plans[0], broken]})
    failed = request.model_copy(update={"plans": [broken]})
    terminal = await asyncio.gather(submit(mixed), submit(failed))
    async with await _connect(legacy_dsn) as conn:
        states = (["partially_succeeded", "failed"], ["failed"])
        for (accepted, code), expected in zip(terminal, states, strict=True):
            row = await _frozen(conn, UUID(accepted["snapshot_id"]))
            assert code == 201 and row["status"] == expected[0]
            assert [p["run_status"] for p in row["result_payload"]["plans"]] == expected

    async def counts(conn):
        cur = await conn.execute(
            """SELECT ARRAY[
                (SELECT count(*) FROM diag.portfolio_snapshot WHERE data_fingerprint=%s),
                (SELECT count(*) FROM diag.diagnosis_run WHERE data_fingerprint=%s),
                (SELECT count(*) FROM diag.portfolio_plan), (SELECT count(*) FROM diag.snapshot_run)
            ] AS counts""",
            (version, version),
        )
        return await cur.fetchone()

    unique = request.model_copy(deep=True)
    unique.plans[0].holdings[0].weight = Decimal("0.51")
    unique.plans[0].holdings[1].weight = Decimal("0.49")
    async with await _connect(legacy_dsn) as observer:
        baseline = await counts(observer)
        error = RuntimeError("fixture final assembly failure")
        with monkeypatch.context() as patch:
            patch.setattr(svc.presentation, "assemble", Mock(side_effect=error))
            with pytest.raises(RuntimeError, match=str(error)):
                await submit(unique, same_key + "-retry")
        assert await counts(observer) == baseline
        recovered, code = await submit(unique, same_key + "-retry")
        assert code == 201
        assert (await _frozen(observer, UUID(recovered["snapshot_id"])))["status"] in {
            "succeeded",
            "partially_succeeded",
        }


def _snapshot_client(dsn: str, owner: UUID, *, publications: bool = False) -> AsyncClient:
    app = FastAPI()
    app.state.settings = SimpleNamespace(
        web=SimpleNamespace(diagnosis_publications_enabled=publications)
    )
    app.include_router(diag_router.router, prefix="/v1")

    async def connection() -> AsyncIterator[DictConnection]:
        async with await _connect(dsn) as db:
            yield db

    async def user() -> str:
        return str(owner)

    app.dependency_overrides[get_db] = connection
    app.dependency_overrides[require_diagnosis_user] = user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_list_snapshot_metadata_paginates_only_owner_snapshots(diagnosis_db, diagnosis_dsn):
    db, owner, other = diagnosis_db
    single = _request("single", [HoldingItem(symbol=_SYMBOL_A)])
    standard = single.model_copy(update={"intent": "single_portfolio"})
    compare = SnapshotRequest(
        intent="multi_portfolio",
        as_of_date=_AS_OF,
        plans=[
            PortfolioPlan(
                plan_id="z",
                label="原组合",
                holdings=[
                    HoldingItem(symbol=symbol, weight=Decimal(weight))
                    for symbol, weight in (
                        (_SYMBOL_A, 40),
                        (_SYMBOL_A, 30),
                        (_SYMBOL_B, 20),
                        ("GARBAGE", 10),
                        (_BULK[0], 0),
                    )
                ],
            ),
            PortfolioPlan(plan_id="a", holdings=[HoldingItem(symbol=_SYMBOL_B)]),
        ],
    )
    own = []
    for request, user in (
        (single, str(owner)),
        (standard, str(owner)),
        (compare, str(owner)),
        (single, str(other)),
        (single, None),
    ):
        snapshot, code = await svc.create_snapshot(db, request, user_id=user)
        assert code == 201
        if user == str(owner):
            own.append(snapshot)
    # 让前两名拥有完全相同的创建时间，验证 snapshot_id 作为第二排序键。
    await db.execute(
        "UPDATE diag.portfolio_snapshot SET created_at = %s WHERE snapshot_id = ANY(%s)",
        (datetime(2099, 1, 5, tzinfo=_TZ), [UUID(s["snapshot_id"]) for s in own[1:]]),
    )
    await db.execute(
        "UPDATE diag.portfolio_snapshot SET created_at = %s WHERE snapshot_id = %s",
        (datetime(2099, 1, 4, tzinfo=_TZ), own[0]["snapshot_id"]),
    )
    await db.commit()

    async with _snapshot_client(diagnosis_dsn, owner) as client:
        path = "/v1/diagnosis/snapshots"
        first = await client.get(path, params={"page_size": 1, "limit": 2})
        second = await client.get(path, params={"page": 2, "page_size": 2})
        beyond = await client.get(path, params={"page": 3, "page_size": 2})
    assert first.status_code == second.status_code == beyond.status_code == 200
    page1, page2, empty = [response.json()["data"] for response in (first, second, beyond)]
    assert page1["pagination"] == {
        "page": 1,
        "page_size": 2,
        "total": 3,
        "total_pages": 2,
        "has_more": True,
    }
    assert page2["pagination"] == {**page1["pagination"], "page": 2, "has_more": False}
    assert empty == {"items": [], "pagination": {**page2["pagination"], "page": 3}}
    items = [*page1["items"], *page2["items"]]
    ids = [snapshot["snapshot_id"] for snapshot in own]
    assert [item["snapshot_id"] for item in items] == [*sorted(ids[1:], reverse=True), ids[0]]
    by_id = {item["snapshot_id"]: item for item in items}
    assert [by_id[sid]["report_mode"] for sid in ids] == [
        "single_instrument",
        "standard",
        "compare",
    ]
    assert by_id[ids[-1]]["plans"] == [
        {"plan_id": "z", "label": "原组合", "holding_count": 2},
        {"plan_id": "a", "label": None, "holding_count": 1},
    ]


async def test_list_legacy_snapshot_status_matches_detail(diagnosis_db, diagnosis_dsn):
    db, owner, _ = diagnosis_db
    expected = {}
    for case, status in (
        ("completed", "partially_succeeded"),
        ("all-failed", "failed"),
        ("retried", "failed"),
        ("no-run", "pending"),
        ("no-plan", "pending"),
        ("pending", "pending"),
        ("running", "running"),
    ):
        plan = PortfolioPlan(plan_id=case, holdings=[HoldingItem(symbol=_SYMBOL_A)])
        plans = [plan]
        if case in ("all-failed", "no-run", "running"):
            plans.append(PortfolioPlan(plan_id="other", holdings=[HoldingItem(symbol=_SYMBOL_B)]))
        request = SnapshotRequest(plans=plans, as_of_date=_AS_OF, spec_version="v1-model-20261031")
        accepted, _ = await svc.create_snapshot(db, request, user_id=str(owner))
        sid = UUID(accepted["snapshot_id"])
        expected[str(sid)] = status
        await db.execute(
            "UPDATE diag.portfolio_snapshot SET status = NULL, result_payload = NULL "
            "WHERE snapshot_id = %s",
            (sid,),
        )
        new_run: UUID | None = None
        if case in ("all-failed", "retried", "pending", "running"):
            # 同一计划的旧成功 run 与最新 run 的时间相同，按 run_id 决定先后。
            # 固定 UUID 兼顾跨计划关联且确保落在正常 v4 UUID 之后。
            new_run = UUID(int=(1 << 128) - 1 - len(expected))
            await db.execute(
                """
                INSERT INTO diag.diagnosis_run
                    (run_id, calculation_hash, spec_version, data_fingerprint, status,
                     payload_schema_version)
                VALUES (%s, %s, 'v1-model-20261031', %s, %s, '7.6')
                """,
                (new_run, case, _DATA_VERSION, status),
            )
            await db.execute(
                """
                INSERT INTO diag.snapshot_run (snapshot_id, plan_index, run_id, created_at)
                SELECT snapshot_id, plan_index, %s, created_at
                FROM diag.snapshot_run WHERE snapshot_id = %s
                """,
                (new_run, sid),
            )
        if case == "all-failed":
            await db.execute(
                "DELETE FROM diag.snapshot_run WHERE snapshot_id = %s AND run_id <> %s",
                (sid, new_run),
            )
        elif case in ("no-run", "running"):
            await db.execute(
                "DELETE FROM diag.snapshot_run WHERE snapshot_id = %s AND plan_index = 1",
                (sid,),
            )
        elif case == "no-plan":
            await db.execute("DELETE FROM diag.portfolio_plan WHERE snapshot_id = %s", (sid,))
    await db.commit()

    async with _snapshot_client(diagnosis_dsn, owner) as client:
        response = await client.get("/v1/diagnosis/snapshots")
        assert response.status_code == 200
        actual = {
            item["snapshot_id"]: item["run_status"] for item in response.json()["data"]["items"]
        }
        assert actual == expected
        for sid, status in expected.items():
            detail = await client.get(f"/v1/diagnosis/snapshots/{sid}/result")
            assert detail.status_code == (202 if status in ("pending", "running") else 200)
            assert detail.json()["data"]["run_status"] == status


@pytest.mark.parametrize("publications", [False, True])
async def test_share_revocation_commits_across_connections(
    diagnosis_db, diagnosis_dsn, publications
):
    db, owner, other = diagnosis_db
    request = _request("shared", [HoldingItem(symbol=_SYMBOL_A)])
    snapshot, _ = await svc.create_snapshot(db, request, user_id=str(owner))
    await db.commit()

    # 每次 HTTP 请求借用新连接，避免连接内未提交的写入掩盖持久化问题。
    async with _snapshot_client(diagnosis_dsn, owner, publications=publications) as client:
        created = await client.post(f"/v1/diagnosis/snapshots/{snapshot['snapshot_id']}/share")
        assert created.status_code == 201
        token = created.json()["data"]["token"]
        path = f"/v1/diagnosis/share/{token}"
        report = await client.get(f"{path}/report")
        assert report.status_code == 200
        assert report.headers["Cache-Control"] == "no-store"

        missing = await client.delete("/v1/diagnosis/share/nonexistent-token")
        assert missing.status_code == 404
        async with _snapshot_client(
            diagnosis_dsn, other, publications=publications
        ) as other_client:
            forbidden = await other_client.delete(path)
            assert forbidden.status_code == 403
        # 非归属用户撤销被拒后，分享链接仍有效。
        assert (await client.get(f"{path}/report")).status_code == 200

        first, concurrent = await asyncio.gather(client.delete(path), client.delete(path))
        repeated = await client.delete(path)
        for response in (first, concurrent, repeated):
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "private, no-store"
        revoked = first.json()["data"]
        assert revoked["token"] == token
        assert revoked == concurrent.json()["data"] == repeated.json()["data"]

        report = await client.get(f"{path}/report")
        assert report.status_code == 404
        assert report.json()["error"]["message"] == "share token revoked"


async def test_search_instruments_cnspell_and_ranking(diagnosis_dsn: str) -> None:
    """在同一事务内构造竞争候选，验证排序、在市范围和 LIKE 字面匹配。"""
    conn = await _connect(diagnosis_dsn)

    async def add(
        symbol: str,
        cnspell: str | None,
        name: str = "测试标的",
        *,
        asset: str = "stock",
        status: str = "active",
        delist_date: date | None = None,
        with_profile: bool = True,
    ) -> None:
        exchange = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}[symbol.split(".")[1]]
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO meta.instruments (symbol, asset, exchange, name, status, delist_date)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING instrument_id
                """,
                (symbol, asset, exchange, name, status, delist_date),
            )
            if with_profile:
                row = await cur.fetchone()
                assert row is not None
                await cur.execute(
                    """
                    INSERT INTO meta.stock_profile (instrument_id, cnspell, source)
                    VALUES (%s, %s, 'tushare')
                    """,
                    (row["instrument_id"], cnspell),
                )

    async def symbols(query: str, limit: int = 50) -> list[str]:
        rows = await svc.search_instruments(conn, query, limit=limit, as_of=_AS_OF)
        return [row["symbol"] for row in rows]

    try:
        async with conn.transaction(force_rollback=True):
            await add("600909.SH", "gZ", delist_date=_AS_OF + timedelta(days=1))
            await add("000902.SZ", " GZMT ")
            await add("600903.SH", "GZAB")
            await add("000901.SZ", "XGZMT")

            # 以下标的即使拼音精确命中，也必须在排序和限幅前排除。
            await add("000900.SZ", "GZ", delist_date=_AS_OF - timedelta(days=1))
            await add("000899.SZ", "GZ", delist_date=_AS_OF)
            await add("000898.SZ", "GZ", status="inactive")
            await add("830001.BJ", "GZ")
            await add("900901.SH", "GZ")
            await add("200001.SZ", "GZ")
            await add("201872.SZ", "GZ")
            await add("510300.SH", "GZ", asset="etf")
            assert await symbols("gz") == ["600909.SH", "000902.SZ", "600903.SH", "000901.SZ"]
            assert await symbols("gz", limit=1) == ["600909.SH"]

            # 代码更小的前缀、子串候选排在全部精确匹配之后。
            await add("000890.SZ", "GZMTX")
            await add("000903.SZ", "gzmt")
            await add("000904.SZ", "GzMt")
            await add("600519.SH", "GZMT", "贵州茅台")
            for query in ("gzmt", "GZMT", " GzMt "):
                assert await symbols(query) == [
                    "000902.SZ",
                    "000903.SZ",
                    "000904.SZ",
                    "600519.SH",
                    "000890.SZ",
                    "000901.SZ",
                ]
            assert await symbols("zmt") == [
                "000890.SZ",
                "000901.SZ",
                "000902.SZ",
                "000903.SZ",
                "000904.SZ",
                "600519.SH",
            ]

            await add("000600.SZ", None, "无档案", with_profile=False)
            await add("000001.SZ", None, "平安银行")
            await add("000002.SZ", "   ", "空白拼音")
            for symbol, name in (
                ("000600.SZ", "无档案"),
                ("000001.SZ", "平安银行"),
                ("000002.SZ", "空白拼音"),
            ):
                assert await symbols(symbol.split(".")[0]) == [symbol]
                assert await symbols(name) == [symbol]
            assert await symbols("600") == ["600519.SH", "600903.SH", "600909.SH", "000600.SZ"]
            assert await symbols("sh600") == ["600519.SH", "600903.SH", "600909.SH"]
            assert await symbols("sh60051") == ["600519.SH"]
            assert await symbols("sz000001") == ["000001.SZ"]
            assert await symbols("sh000001") == []
            await add("000003.SZ", "600519")
            assert await symbols("600519") == ["600519.SH", "000003.SZ"]
            assert await symbols("600519.SH") == ["600519.SH"]

            await add("601001.SH", "ST")
            await add("000015.SZ", "STK")
            await add("000014.SZ", None, "ST样本")
            await add("000013.SZ", "XST")
            await add("000012.SZ", None, "*ST样本")
            assert await symbols("st") == [
                "601001.SH",
                "000014.SZ",
                "000015.SZ",
                "000012.SZ",
                "000013.SZ",
            ]
            assert await symbols("*st") == ["000012.SZ"]
            await add("000006.SZ", "SHJC")
            await add("601002.SH", "SZNY")
            assert await symbols("shjc") == ["000006.SZ"]
            assert await symbols("szny") == ["601002.SH"]

            await add("000007.SZ", "A%B")
            await add("000008.SZ", "A_B")
            await add("000009.SZ", "A\\B")
            await add("000010.SZ", "AXB")
            assert await symbols("%") == ["000007.SZ"]
            assert await symbols("_") == ["000008.SZ"]
            assert await symbols("\\") == ["000009.SZ"]
            assert await symbols("a\\") == ["000009.SZ"]
    finally:
        await conn.close()


async def test_active_user_single_slot(
    diagnosis_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A06/A07/A11/A12：同一事件循环、真实注册凭证与默认认证依赖，共用隔离库单槽池。"""
    from dataclasses import replace
    from hashlib import sha256

    import psycopg
    from gr_api.config import load_api_settings
    from gr_api.main import create_app
    from gr_data.config import load_postgres
    from gr_data.db import pg_pool
    from gr_tools.config import Environment, load_environment
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.pq import TransactionStatus

    cfg = replace(
        load_postgres(load_environment()),
        database=conninfo_to_dict(diagnosis_dsn)["dbname"],
        min_size=1,
        max_size=1,
    )
    env = Environment(
        tmp_path,
        {
            "GETRICH_DIAG_PUBLICATIONS_ENABLED": "true",
            "GETRICH_V1_DIAGNOSIS_ONLY": "true",
            "JWT_SECRET": uuid4().hex,
        },
    )
    app = create_app(replace(load_api_settings(env), postgres=cfg))
    execute = psycopg.AsyncCursor.execute
    observations = []

    async def observe(cursor, query, *args, **kwargs):
        if query == "SELECT is_active, is_guest FROM app.users WHERE id = %(user_id)s":
            probe = await cursor.connection.execute(
                "SELECT current_setting('transaction_read_only') AS ro, "
                "current_setting('statement_timeout') AS timeout"
            )
            observations.append(await probe.fetchone())
        return await execute(cursor, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.AsyncCursor, "execute", observe)
    assert not pg_pool.is_ready
    await pg_pool.init(cfg)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            registered = await client.post(
                "/v1/auth/register",
                json={
                    "email": f"slot-{uuid4().hex}@example.invalid",
                    "password": uuid4().hex,
                    "name": "单槽认证测试",
                },
            )
            assert registered.status_code == 200
            data = registered.json()["data"]
            uid = UUID(data["user"]["id"])
            headers = {"Authorization": "Bearer " + data["access_token"]}
            path = "/v1/diagnosis/instruments/search?q=600"
            async with pg_pool.connection() as original:
                await original.execute("SET statement_timeout = '17s'")

            async def search(db, *args, **kwargs):
                assert db is original
                assert pub_mode.enabled.get()
                return await real_search(db, *args, **kwargs)

            real_search = svc.search_instruments
            monkeypatch.setattr(svc, "search_instruments", search)
            async with asyncio.timeout(10):
                response = await client.get(path, headers=headers)
            assert response.status_code == 200
            assert observations == [{"ro": "on", "timeout": "3s"}]
            async with pg_pool.connection() as conn:
                assert conn is original
                assert conn.info.transaction_status == TransactionStatus.IDLE
                assert await (await conn.execute("SHOW statement_timeout")).fetchone() == {
                    "statement_timeout": "17s"
                }
                await conn.execute("UPDATE app.users SET is_active = FALSE WHERE id = %s", (uid,))
                # 离开连接上下文提交停用，再用同一 access token 发起新请求。
            disabled = await client.get(path, headers=headers)
            assert disabled.status_code == 401
            assert disabled.json()["error"]["code"] == "unauthorized"
            refreshed = await client.post(
                "/v1/auth/refresh", json={"refresh_token": data["refresh_token"]}
            )
            assert refreshed.status_code == 401
            assert refreshed.json()["code"] == 4010
            assert refreshed.json()["data"] is None
            async with pg_pool.connection() as conn:
                tokens = await conn.execute(
                    "SELECT token_hash FROM app.refresh_tokens WHERE user_id = %s", (uid,)
                )

                assert await tokens.fetchall() == [
                    {"token_hash": sha256(data["refresh_token"].encode()).hexdigest()}
                ]
                await conn.execute("UPDATE app.users SET is_active = TRUE WHERE id = %s", (uid,))
            assert (await client.get(path, headers=headers)).status_code == 200
            assert len(observations) == 3
    finally:
        await pg_pool.close()


async def test_guest_snapshot_and_report_events(
    diagnosis_db: tuple[DictConnection, UUID, UUID], diagnosis_dsn: str, tmp_path: Path
) -> None:
    """真实游客在单槽池创建快照、幂等重放并查看报告，事件与快照归属一致。"""
    from dataclasses import replace

    from gr_api.config import load_api_settings
    from gr_api.main import create_app
    from gr_data.config import load_postgres
    from gr_data.db import pg_pool
    from gr_tools.config import Environment, load_environment
    from psycopg.conninfo import conninfo_to_dict

    db, _, _ = diagnosis_db
    cfg = replace(
        load_postgres(load_environment()),
        database=conninfo_to_dict(diagnosis_dsn)["dbname"],
        min_size=1,
        max_size=1,
    )
    settings = load_api_settings(
        Environment(
            tmp_path,
            {
                "GETRICH_ALLOW_GUEST_AUTH": "true",
                "GETRICH_V1_DIAGNOSIS_ONLY": "true",
                "JWT_SECRET": uuid4().hex,
            },
        )
    )
    app = create_app(replace(settings, postgres=cfg))
    assert not pg_pool.is_ready
    await pg_pool.init(cfg)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            guest = await client.post("/v1/auth/guest")
            assert guest.status_code == 200
            session = guest.json()["data"]
            uid = UUID(session["user"]["id"])
            client.headers["Authorization"] = "Bearer " + session["access_token"]
            path = "/v1/diagnosis/snapshots"
            body = _request("p1", [HoldingItem(symbol=_SYMBOL_A, weight=Decimal(1))])
            headers = {"Idempotency-Key": str(uuid4())}
            payload = body.model_dump(mode="json", exclude_unset=True)
            created = await client.post(path, json=payload, headers=headers)
            assert created.status_code == 201
            sid = UUID(created.json()["data"]["snapshot_id"])
            repeated = await client.post(path, json=payload, headers=headers)
            assert repeated.status_code == 200
            assert UUID(repeated.json()["data"]["snapshot_id"]) == sid
            for suffix in ("result", "report?user_level=pro"):
                response = await client.get(f"{path}/{sid}/{suffix}")
                assert response.status_code == 200
                assert response.json()["data"]["run_status"] in ("succeeded", "partially_succeeded")
            events = await db.execute(
                """
                SELECT e.event_name FROM app.product_events e
                JOIN diag.portfolio_snapshot s ON s.snapshot_id = e.snapshot_id
                WHERE e.user_id = %s AND s.user_id = e.user_id AND s.snapshot_id = %s
                ORDER BY e.id
                """,
                (uid, sid),
            )
            assert [row["event_name"] for row in await events.fetchall()] == [
                "diagnosis.snapshot_created",
                "diagnosis.report_viewed",
            ]
    finally:
        await pg_pool.close()
