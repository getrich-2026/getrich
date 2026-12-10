"""按快照中的已验证全收益基准身份取数。"""

from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Literal

from gr_data.common.benchmark import benchmark_version
from gr_data.db import DictConnection


BenchmarkCacheKey = tuple[int | None, str | None, str | None, bool]


@dataclass(frozen=True)
class BenchmarkReadResult:
    """结构化全收益基准读取结果，区分未选基准、版本校验失败与正常取数。"""

    status: Literal["ok", "benchmark_missing", "data_not_validated"]
    symbol: str | None
    name: str | None
    version: str | None
    returns: dict[date, float]
    reason: str | None = None


_EMPTY_RETURNS: Mapping[date, float] = MappingProxyType({})


@dataclass(frozen=True)
class VerifiedBenchmark:
    """已核验整版内容哈希与发布绑定的全收益基准，可在同快照内按多窗口复用切片。"""

    status: Literal["ok", "benchmark_missing", "data_not_validated"]
    symbol: str | None
    name: str | None
    version: str | None
    returns: Mapping[date, float]
    reason: str | None = None


async def load_verified_benchmark(
    db: DictConnection,
    instrument_id: int | None,
    version: str | None,
    *,
    data_version_id: str | None = None,
    require_binding: bool = False,
) -> VerifiedBenchmark:
    """读取并校验完整全收益基准版本内容与发布绑定，不做日期窗口切片。"""
    if instrument_id is None or not version:
        return VerifiedBenchmark(
            status="benchmark_missing",
            symbol=None,
            name=None,
            version=None,
            returns=_EMPTY_RETURNS,
            reason="未选择或缺少已准入的全收益基准。",
        )
    bound = not require_binding
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT i.symbol, i.name, b.dt, b.simple_return FROM market.index_total_return_1d b
            JOIN meta.instruments i ON i.instrument_id=b.instrument_id
            WHERE b.instrument_id=%s AND b.version=%s AND b.source='tushare'
            ORDER BY b.dt
            """,
            (instrument_id, version),
        )
        rows = await cur.fetchall()
        if require_binding and rows and re.fullmatch(r"[0-9a-f]{64}", version):
            await cur.execute(
                """SELECT 1 FROM diag.benchmark_version_binding b
                   JOIN meta.instruments i USING(instrument_id)
                   JOIN diag.data_version v USING(data_version_id)
                   WHERE b.data_version_id=%s AND b.instrument_id=%s AND b.symbol=%s
                     AND b.version=%s AND i.asset='index' AND i.exchange='CSI'
                     AND i.symbol=b.symbol
                     AND v.available_options->'benchmarks' @> jsonb_build_array(
                         jsonb_build_object('instrument_id',b.instrument_id,
                                            'symbol',b.symbol,'version',b.version))""",
                (data_version_id, instrument_id, rows[0]["symbol"], version),
            )
            bound = await cur.fetchone() is not None
    values = {row["dt"]: row["simple_return"] for row in rows}
    expected = f"tushare-tr-{version}" if require_binding else version
    if not bound or not rows or benchmark_version(rows[0]["symbol"], values) != expected:
        symbol = str(rows[0]["symbol"]) if rows else None
        raw_name = rows[0].get("name") if rows else None
        return VerifiedBenchmark(
            status="data_not_validated",
            symbol=symbol,
            name=(str(raw_name) if raw_name else symbol),
            version=version,
            returns=_EMPTY_RETURNS,
            reason="已绑定的全收益基准版本记录缺失或整版内容哈希校验未通过。",
        )
    symbol = str(rows[0]["symbol"])
    raw_name = rows[0].get("name")
    name = str(raw_name).strip() if raw_name else symbol
    if not name:
        name = symbol
    return VerifiedBenchmark(
        status="ok",
        symbol=symbol,
        name=name,
        version=version,
        returns=MappingProxyType({day: float(value) for day, value in values.items()}),
    )


def slice_benchmark(verified: VerifiedBenchmark, window: tuple[date, date]) -> BenchmarkReadResult:
    """将已核验的整版全收益基准按闭区间切片为单次窗口结果。"""
    if verified.status != "ok":
        return BenchmarkReadResult(
            status=verified.status,
            symbol=verified.symbol,
            name=verified.name,
            version=verified.version,
            returns={},
            reason=verified.reason,
        )
    return BenchmarkReadResult(
        status="ok",
        symbol=verified.symbol,
        name=verified.name,
        version=verified.version,
        returns={
            day: value for day, value in verified.returns.items() if window[0] <= day <= window[1]
        },
    )


async def read_benchmark(
    db: DictConnection,
    instrument_id: int | None,
    version: str | None,
    window: tuple[date, date],
    *,
    data_version_id: str | None = None,
    require_binding: bool = False,
    cache: MutableMapping[BenchmarkCacheKey, VerifiedBenchmark] | None = None,
) -> BenchmarkReadResult:
    """校验整个全收益基准版本内容后返回身份与闭区间日简单收益。

    传入同一次只读快照内的 ``cache`` 时，相同基准身份与绑定要求只读取和哈希一次，
    各调用方按自身日期窗口独立切片。
    """
    key: BenchmarkCacheKey = (instrument_id, version, data_version_id, require_binding)
    verified = cache.get(key) if cache is not None else None
    if verified is None:
        verified = await load_verified_benchmark(
            db,
            instrument_id,
            version,
            data_version_id=data_version_id,
            require_binding=require_binding,
        )
        if cache is not None:
            cache[key] = verified
    return slice_benchmark(verified, window)


# 逐股 Beta 与 C 区使用同一个版本校验与状态契约。
fetch_benchmark_returns = read_benchmark
