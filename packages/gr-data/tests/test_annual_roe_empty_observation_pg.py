"""新股年报空观察冷却表（068）的隔离 PostgreSQL 真库集成测试。

通过随机命名的全新隔离库执行完整迁移与 ``diagnosis_daily`` 端到端链路，
绝不触碰本机 ``getrich`` 或 ``getrich_v1`` 工作库。
运行方式：
``GETRICH_TEST_PG=1 uv run pytest packages/gr-data/tests/test_annual_roe_empty_observation_pg.py``
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from uuid import uuid4

import numpy as np
import pandas as pd
import polars as pl
import psycopg
import pytest
from gr_data.common import contracts
from gr_data.common.ownership import OwnershipManager
from gr_data.config import load_postgres, make_pg_dsn
from gr_data.config.ricequant_risk import RiskOptions
from gr_data.db.postgres import risk_receipts
from gr_data.db.postgres.sync import PgConfig
from gr_data.diagnosis_daily import apply, prepare
from gr_data.diagnosis_daily.evidence import write_json
from gr_data.diagnostic_publication import ENHANCED_BASIC_DATASETS
from gr_data.ingest.tushare.financial import normalize_annual_roe
from gr_data.raw.ricequant.risk_shapes import STYLE_FACTORS
from gr_db import migrate_postgres
from gr_tools.config import load_environment
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row


pytestmark = pytest.mark.xdist_group("shared_pg")


@contextmanager
def _isolated_db():
    base = make_pg_dsn(load_postgres(load_environment()))
    name = f"getrich_empty_roe_{uuid4().hex}"
    try:
        admin = psycopg.connect(base, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PostgreSQL for isolated tests", pytrace=False)
    with admin:
        ident = sql.Identifier(name)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        try:
            dsn = make_conninfo(base, dbname=name)
            with psycopg.connect(dsn) as conn:
                migrate_postgres(conn)
            yield dsn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))


@pytest.fixture
def isolated_pg():
    if os.getenv("GETRICH_TEST_PG") != "1":
        pytest.skip("requires PostgreSQL 18 with TimescaleDB (set GETRICH_TEST_PG=1)")
    with _isolated_db() as dsn:
        yield dsn


def test_068_ddl_constraints_and_054_publication_isolation(isolated_pg: str) -> None:
    """验证 068 CHECK 约束生效且读写该表不触发 054 诊断发布失效。"""
    ddl = run_path(str(Path(__file__).parents[2] / "gr-db/tests/test_replay_universe_ddl_pg.py"))
    with psycopg.connect(isolated_pg) as conn:
        iid = ddl["_instrument"](conn, "688999.SH", "XSHG", "stock", date(2024, 6, 1))
        ddl["_publication"].__globals__["DAY"] = date(2024, 6, 3)
        ddl["_publication"](conn, "base-pub")
        assert conn.execute("SELECT diag.publication_is_valid('base-pub')").fetchone() == (True,)

        # 非 12-31 报告期应被 CHECK 拒绝
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                "INSERT INTO ops.annual_roe_empty_observation "
                "(source,instrument_id,period,observed_day,observed_at,next_probe_day) "
                "VALUES ('tushare',%s,'2023-09-30','2024-06-03',now(),'2024-06-17')",
                (iid,),
            )

        # next_probe_day < observed_day 应被 CHECK 拒绝
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute(
                "INSERT INTO ops.annual_roe_empty_observation "
                "(source,instrument_id,period,observed_day,observed_at,next_probe_day) "
                "VALUES ('tushare',%s,'2023-12-31','2024-06-03',now(),'2024-06-02')",
                (iid,),
            )

        # 正常写入与更新不得使现有 054 发布失效
        with conn.transaction():
            conn.execute(
                "INSERT INTO ops.annual_roe_empty_observation "
                "(source,instrument_id,period,observed_day,observed_at,next_probe_day) "
                "VALUES ('tushare',%s,'2023-12-31','2024-06-03',now(),'2024-06-17')",
                (iid,),
            )
        assert conn.execute("SELECT diag.publication_is_valid('base-pub')").fetchone() == (True,)


def test_annual_roe_empty_observation_full_lifecycle_pg(
    isolated_pg: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """真库全链路：首次空查落库 -> 冷却跳过 -> 强制重查递增 -> 失败回滚 -> 到期/年报到达清表。"""
    import gr_data.diagnosis_daily as daily

    ddl = run_path(str(Path(__file__).parents[2] / "gr-db/tests/test_replay_universe_ddl_pg.py"))
    rq_mod = run_path(str(Path(__file__).parent / "ingest/test_rq_replay_actions.py"))

    base_day = date(2024, 5, 31)
    d1 = date(2024, 6, 3)  # 首次探测为空 -> next_probe_day = 2024-06-17
    d2 = date(2024, 6, 4)  # 冷却期内 -> 0 次探测
    d3 = date(2024, 6, 5)  # 冷却期内 + refresh_empty_roe=True -> 强制重探仍为空 (empty_count=2)
    d4 = date(2024, 6, 19)  # 冷却到期 (d3 + 14 天) -> 自动重探且返回真实年报 -> 自动清表
    start = d1 - timedelta(days=400)
    cal_days = pd.date_range(start, d4 + timedelta(days=10)).date
    opens = {d for d in cal_days if d.weekday() < 5}
    prev_map = {d: max((x for x in opens if x < d), default=None) for d in cal_days}
    stamp = datetime.now(timezone.utc)
    sha = "a" * 64

    pg = PgConfig.from_dict(conninfo_to_dict(isolated_pg))
    with psycopg.connect(isolated_pg) as conn, conn.cursor() as cur:
        owner = OwnershipManager(conn)
        iid_old = ddl["_instrument"](conn, "600000.SH", "XSHG", "stock", start)
        iid_ipo = ddl["_instrument"](conn, "688999.SH", "XSHG", "stock", d1)
        ddl["_insert"](conn, "meta.symbol_map", (iid_old, "tushare", "600000.SH"))
        ddl["_insert"](conn, "meta.symbol_map", (iid_ipo, "tushare", "688999.SH"))
        for table in ENHANCED_BASIC_DATASETS:
            owner.claim(table, "tushare")
        cur.executemany(
            "INSERT INTO meta.trading_calendar (exchange,trading_day,is_open,prev_trading_day) "
            "VALUES (%s,%s,%s,%s)",
            [(ex, d, d in opens, prev_map[d]) for d in cal_days for ex in ("XSHG", "XSHE")],
        )
        cur.executemany(
            "INSERT INTO market.stock_suspend_coverage "
            "(trading_day,source,raw_sha256,observed_at) VALUES (%s,'tushare',%s,%s)",
            [(d, sha, stamp) for d in sorted(opens) if d < d4],
        )
        # 600000.SH 已有年报基线；688999.SH 尚无年报
        cur.execute(
            "INSERT INTO fundamental.indicator_q "
            "(instrument_id,end_date,ann_date,roe,source,source_revision,available_at) "
            "VALUES (%s,'2023-12-31','2024-03-30',0.12,'tushare','0',%s)",
            (iid_old, stamp),
        )
        ddl["_publication"].__globals__["DAY"] = base_day
        ddl["_publication"](conn, "base-pub")

    factors = sorted(STYLE_FACTORS["v2"] | {"comovement", "银行"})
    listed_dates = {"600000.SH": start, "688999.SH": d1}
    code_map = {"600000.XSHG": "600000.SH", "688999.XSHG": "688999.SH"}
    current_day = d1

    class FakeRq(rq_mod["_Feed"]):
        def risk_reference(self, codes, **kwargs):
            return {
                "sdk_version": "fixture",
                "sdk_mapping": {c: c for c in codes},
                "instruments": [
                    {
                        "order_book_id": c,
                        "listed_date": str(listed_dates[code_map[c]]),
                        "de_listed_date": "0000-00-00",
                    }
                    for c in codes
                ],
            }

        def get_trading_dates(self, s, e):
            return [current_day]

        def risk_piece(self, piece, d, codes, **kwargs):
            if piece == "covariance":
                return pd.DataFrame(np.eye(len(factors)) * 0.001, columns=factors, index=factors)
            if piece == "factor_return":
                return pd.DataFrame(0.0, index=[d], columns=factors)
            if piece != "exposure":
                val = 0.20 if piece == "specific_risk" else 0.0001
                return pd.DataFrame(val, index=[d], columns=codes)
            idx = pd.MultiIndex.from_product(
                [codes, [pd.Timestamp(d)]], names=["order_book_id", "date"]
            )
            return pd.DataFrame({f: float(f in {"comovement", "银行"}) for f in factors}, index=idx)

    def make_options(conn, target_day, pub):
        return RiskOptions(
            "v2",
            "sws_2021",
            target_day,
            target_day,
            (),
            {
                "covariance": "dec2_annual",
                "specific_risk": "dec_annual",
                "factor_return": "dec_daily",
                "specific_return": "dec_daily",
            },
            "fixture",
            purpose="production",
            universe_policy="listed_cn_a_v2",
            production_symbol_rules_version="cn_stock_code_intervals_v4",
        )

    def fake_normalize(conn, paths, target_day, observed):
        with conn.cursor(row_factory=dict_row) as cur:
            stocks = cur.execute(
                "SELECT instrument_id,symbol,asset,exchange,list_date,delist_date,name,status "
                "FROM meta.instruments WHERE asset='stock' ORDER BY instrument_id"
            ).fetchall()
        ids = {r["symbol"]: r["instrument_id"] for r in stocks}
        aliases = [
            {"instrument_id": r["instrument_id"], "source": "tushare", "source_symbol": r["symbol"]}
            for r in stocks
        ]

        def empty(contract):
            return pl.DataFrame(schema=dict.fromkeys(contract.columns, pl.Null))

        bar = dict.fromkeys(contracts.bar_1d("stock").columns)
        bar.update(
            dt=target_day,
            trading_day=target_day,
            open=10,
            close=10,
            adj_factor=1,
            source="tushare",
            price_limit_status="NO_LIMIT",
        )
        frames = {table: pl.DataFrame() for table in daily._CONTRACTS}
        frames.update(
            {
                "meta.instruments": pl.DataFrame(stocks),
                "meta.symbol_map": pl.DataFrame(aliases),
                "market.stock_bar_1d": pl.DataFrame(
                    [dict(bar, instrument_id=i) for i in ids.values()]
                ),
                "market.stock_suspend_event": empty(contracts.STOCK_SUSPEND_EVENT).cast(
                    {"trading_day": pl.Date}
                ),
                "market.stock_suspend_coverage": pl.DataFrame(
                    {
                        "trading_day": [target_day],
                        "source": ["tushare"],
                        "raw_sha256": [sha],
                        "observed_at": [observed],
                    }
                ),
                "classify.industry_node": empty(contracts.INDUSTRY_NODE),
                "classify.instrument_industry": pl.DataFrame(schema={"instrument_id": pl.Int64}),
                "industry_closed": pl.DataFrame(),
                "fundamental.indicator_q": normalize_annual_roe(
                    pl.DataFrame(
                        schema={
                            "ts_code": pl.String,
                            "end_date": pl.String,
                            "ann_date": pl.String,
                            "roe_waa": pl.Float64,
                            "update_flag": pl.String,
                        }
                    ),
                    symbol_ids=ids,
                    as_of=target_day,
                    observed_at=observed,
                ),
            }
        )
        write_json(paths.dataset_dir("tushare", "daily_capture") / "audits.json", [])
        metadata = [
            {
                **r,
                "list_date": str(r["list_date"]),
                "delist_date": r["delist_date"].isoformat() if r["delist_date"] else None,
            }
            for r in stocks
        ]
        return frames, {"instruments": metadata, "aliases": aliases}, ids, start

    monkeypatch.setattr(daily, "get_importer_version", lambda **kwargs: "test-version")
    monkeypatch.setattr(risk_receipts, "get_importer_version", lambda **kwargs: "test-version")
    monkeypatch.setattr(daily, "risk_options", make_options)
    monkeypatch.setattr(daily, "collect_tushare", lambda *args: datetime.now(timezone.utc))
    monkeypatch.setattr(daily, "normalize_tushare", fake_normalize)

    probed_calls: list[tuple[str, str]] = []
    return_real_annual = False

    class FakeTushare:
        def query_all(self, endpoint, **params):
            assert endpoint == "fina_indicator"
            probed_calls.append((params["ts_code"], params["period"]))
            if return_real_annual and params["period"] == "20231231":
                return pd.DataFrame(
                    {
                        "ts_code": [params["ts_code"]],
                        "end_date": ["20231231"],
                        "ann_date": ["20240618"],
                        "roe_waa": [18.5],
                        "update_flag": ["0"],
                    }
                )
            return pd.DataFrame()

    rq = FakeRq([])
    ts = FakeTushare()

    def fetch_empty_rows() -> list[dict[str, object]]:
        with psycopg.connect(isolated_pg) as conn, conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT source,instrument_id,period,observed_day,next_probe_day,empty_count "
                "FROM ops.annual_roe_empty_observation ORDER BY period DESC"
            ).fetchall()

    # 1. d1: 首次探测 688999.SH 两年为空；先测 fail_after 回滚不写脏缓存，再正式 apply
    current_day = d1
    art1 = tmp_path / "d1"
    prepare(pg, art1, d1, tushare=ts, ricequant=rq, auto_replay=False)
    assert probed_calls == [("688999.SH", "20231231"), ("688999.SH", "20221231")]
    with pytest.raises(RuntimeError, match="Injected failure"):
        apply(pg, art1, fail_after="basics")
    assert fetch_empty_rows() == []

    res1 = apply(pg, art1)
    assert res1["replay"] is False
    rows1 = fetch_empty_rows()
    assert len(rows1) == 2
    assert [
        (r["instrument_id"], r["period"], r["next_probe_day"], r["empty_count"]) for r in rows1
    ] == [
        (iid_ipo, date(2023, 12, 31), date(2024, 6, 17), 1),
        (iid_ipo, date(2022, 12, 31), date(2024, 6, 17), 1),
    ]
    # 幂等重放不得误增 empty_count
    replay1 = apply(pg, art1)
    assert replay1["replay"] is True
    assert [r["empty_count"] for r in fetch_empty_rows()] == [1, 1]

    # 2. d2: 冷却期内自动跳过，Tushare fina_indicator 零调用
    probed_calls.clear()
    current_day = d2
    art2 = tmp_path / "d2"
    prepare(pg, art2, d2, tushare=ts, ricequant=rq, auto_replay=False)
    assert probed_calls == []
    apply(pg, art2)
    assert [r["empty_count"] for r in fetch_empty_rows()] == [1, 1]

    # 3. d3: 冷却期内通过 refresh_empty_roe=True 强制重查 -> 仍空则 empty_count 增至 2
    probed_calls.clear()
    current_day = d3
    art3 = tmp_path / "d3"
    prepare(pg, art3, d3, tushare=ts, ricequant=rq, auto_replay=False, refresh_empty_roe=True)
    assert probed_calls == [("688999.SH", "20231231"), ("688999.SH", "20221231")]
    apply(pg, art3)
    rows3 = fetch_empty_rows()
    assert [(r["period"], r["next_probe_day"], r["empty_count"]) for r in rows3] == [
        (date(2023, 12, 31), date(2024, 6, 19), 2),
        (date(2022, 12, 31), date(2024, 6, 19), 2),
    ]

    # 4. d4 (= next_probe_day): 冷却到期自动重探，返回真实 2023 年报 -> 入库并清空空观察表
    probed_calls.clear()
    return_real_annual = True
    current_day = d4
    art4 = tmp_path / "d4"
    prepare(pg, art4, d4, tushare=ts, ricequant=rq, auto_replay=False)
    assert probed_calls == [("688999.SH", "20231231"), ("688999.SH", "20221231")]
    res4 = apply(pg, art4)
    assert res4["replay"] is False
    assert fetch_empty_rows() == []
    with psycopg.connect(isolated_pg) as conn:
        roe_row = conn.execute(
            "SELECT end_date,ann_date,roe FROM fundamental.indicator_q WHERE instrument_id=%s",
            (iid_ipo,),
        ).fetchone()
        assert roe_row is not None and roe_row[0] == date(2023, 12, 31)
        assert conn.execute(
            "SELECT diag.publication_is_valid(%s)", (res4["version_id"],)
        ).fetchone() == (True,)
