"""DS08 全收益指数快照。只接受指定中证全收益代码和 SSE 开市日历。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from math import isfinite
from pathlib import Path

import polars as pl
import psycopg
from psycopg.pq import TransactionStatus

from gr_data.common.benchmark import benchmark_version
from gr_data.common.dates import int_to_date, to_int_date
from gr_data.common.ownership import OwnershipManager
from gr_data.common.replay_evidence import REPLAY_LOCK


TOTAL_RETURN_SYMBOLS = frozenset({"H00300.CSI", "H00905.CSI", "H00852.CSI"})
TARGET = "market.index_total_return_1d"


def index_simple_returns(
    prices: pl.DataFrame, calendar: pl.DataFrame
) -> tuple[str, dict[date, float]]:
    """按相邻开市日收盘指数计算日简单收益，区间首日或前一日缺报价时无收益。"""
    codes = prices["ts_code"].unique().to_list()
    if len(codes) != 1 or codes[0] not in TOTAL_RETURN_SYMBOLS:
        raise ValueError("Expected one supported CSI total-return index")
    if (
        calendar["exchange"].unique().to_list() != ["SSE"]
        or calendar["cal_date"].n_unique() != calendar.height
    ):
        raise ValueError("Expected a unique SSE calendar")
    if prices["trade_date"].n_unique() != prices.height:
        raise ValueError("Duplicate benchmark date")
    if not prices.select(
        (pl.col("close").is_finite() & (pl.col("close") > 0)).fill_null(False).all()
    ).item():
        raise ValueError("Invalid benchmark close")
    civil_days = calendar["cal_date"].str.to_date("%Y%m%d")
    first, last = civil_days.min(), civil_days.max()
    if (
        not isinstance(first, date)
        or not isinstance(last, date)
        or civil_days.null_count()
        or last.toordinal() - first.toordinal() + 1 != calendar.height
        or not set(calendar["is_open"].unique()) <= {0, 1}
    ):
        raise ValueError("Incomplete daily SSE calendar")
    days = (
        calendar.filter(pl.col("is_open") == 1).sort("cal_date").select("cal_date", "pretrade_date")
    )
    open_dates = days["cal_date"].to_list()
    previous_dates = days["pretrade_date"].to_list()
    if previous_dates[1:] != open_dates[:-1]:
        raise ValueError("Inconsistent previous trading day in SSE calendar")
    quotes = dict(prices.select("trade_date", "close").iter_rows())
    if not quotes.keys() <= set(days["cal_date"]):
        raise ValueError("Missing trading calendar coverage")
    returns = {
        int_to_date(to_int_date(day)): quotes[day] / quotes[previous] - 1.0
        for day, previous in zip(open_dates[1:], open_dates[:-1], strict=True)
        if day in quotes and previous in quotes
    }
    if not returns:
        raise ValueError("No consecutive trading days with benchmark prices")
    return codes[0], returns


def index_simple_returns_strict(
    prices: pl.DataFrame, calendar: pl.DataFrame, *, start_date: date, end_date: date
) -> tuple[str, dict[date, float]]:
    """计算闭区间全部开市日收益，要求首日前收盘和尾日收益。"""
    if start_date > end_date:
        raise ValueError("Invalid benchmark return window")
    symbol, returns = index_simple_returns(prices, calendar)
    open_days = {
        int_to_date(to_int_date(day)) for day in calendar.filter(pl.col("is_open") == 1)["cal_date"]
    }
    expected = {day for day in open_days if start_date <= day <= end_date}
    window = {day: value for day, value in returns.items() if start_date <= day <= end_date}
    if (
        start_date not in expected
        or end_date not in expected
        or window.keys() != expected
        or not all(isfinite(value) and value >= -1 for value in window.values())
    ):
        raise ValueError("Incomplete benchmark prices or SSE calendar in strict window")
    return symbol, window


def _write_total_returns(
    conn: psycopg.Connection, snapshots: Mapping[str, dict[date, float]], *, strict: bool
) -> list[tuple[str, str, int]]:
    if not conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
        conn.execute("SELECT 1")
    with conn.transaction():
        _lock_total_returns(conn)
        return [_persist(conn, symbol, returns, strict) for symbol, returns in snapshots.items()]


def _lock_total_returns(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (REPLAY_LOCK,))
    conn.execute("SET LOCAL timescaledb.enable_event_triggers = 'on'")
    conn.execute("LOCK TABLE ops.table_ownership IN SHARE ROW EXCLUSIVE MODE")
    ownership = OwnershipManager(conn)
    if ownership.owner(TARGET) is None:
        ownership.claim(TARGET, "tushare")
    else:
        ownership.check(TARGET, "tushare")


def _persist(
    conn: psycopg.Connection, symbol: str, returns: dict[date, float], strict: bool
) -> tuple[str, str, int]:
    fingerprint = benchmark_version(symbol, returns)
    version = fingerprint.removeprefix("tushare-tr-") if strict else fingerprint
    with conn.cursor() as cur:
        cur.execute(
            """SELECT i.instrument_id FROM meta.symbol_map s
               JOIN meta.instruments i USING (instrument_id)
               WHERE s.source = 'tushare' AND s.source_symbol = %s
                 AND i.asset = 'index' AND i.exchange = 'CSI' AND i.symbol = %s""",
            (symbol, symbol),
        )
        rows = cur.fetchall()
        if len(rows) != 1:
            raise ValueError(f"Missing or nonunique Tushare CSI identity: {symbol}")
        key = rows[0][0], version
        if (
            cur.execute(
                """SELECT 1 FROM diag.benchmark_version_binding
               WHERE instrument_id=%s AND version=%s LIMIT 1""",
                key,
            ).fetchone()
            is None
        ):
            cur.executemany(
                """INSERT INTO market.index_total_return_1d
                   (instrument_id,version,dt,simple_return,source) VALUES (%s,%s,%s,%s,'tushare')
                   ON CONFLICT (instrument_id,version,dt) DO NOTHING""",
                [(*key, day, value) for day, value in returns.items()],
            )
        rows = cur.execute(
            """SELECT dt,simple_return,source FROM market.index_total_return_1d
               WHERE instrument_id=%s AND version=%s""",
            key,
        ).fetchall()
        values = {day: value for day, value, source in rows if source == "tushare"}
        if len(rows) != len(returns) or benchmark_version(symbol, values) != fingerprint:
            raise ValueError(f"Stored total-return version mismatch: {symbol}")
    return symbol, version, len(returns)


def import_total_return(
    conn: psycopg.Connection, prices_path: Path, calendar_path: Path
) -> tuple[str, str, int]:
    """导入单个 DS08 快照并保留旧版本标识。"""
    symbol, returns = index_simple_returns(
        pl.read_parquet(prices_path), pl.read_parquet(calendar_path)
    )
    return _write_total_returns(conn, {symbol: returns}, strict=False)[0]


def import_total_return_bundle(
    conn: psycopg.Connection, directory: Path, *, day: date, expected_starts: Mapping[str, date]
) -> list[tuple[str, str, int]]:
    """同事务导入按独立窗口验收的完整三指数快照。"""
    from gr_data.raw.tushare.total_return_capture import read_total_return_bundle

    snapshots, end_date = read_total_return_bundle(directory, expected_starts=expected_starts)
    if end_date != day:
        raise ValueError("Strict benchmark bundle does not end on the target day")
    return _write_total_returns(conn, snapshots, strict=True)
