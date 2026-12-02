"""冻结全收益指数历史与 SSE 日历。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from uuid import uuid4

import polars as pl

from gr_data.common.dates import int_to_date, to_int_date
from gr_data.common.paths import RawPaths
from gr_data.common.replay_evidence import read_replay_frames, write_replay_snapshot
from gr_data.common.retry import retry_call
from gr_data.ingest.tushare.total_return import TOTAL_RETURN_SYMBOLS, index_simple_returns_strict
from gr_data.raw.tushare.client import TushareClient


def capture_total_return_bundle(
    client: TushareClient, paths: RawPaths, *, day: date, expected_starts: Mapping[str, date]
) -> Path:
    """从独立配置的首个收益日起冻结窗口及前收盘。"""
    if expected_starts.keys() != TOTAL_RETURN_SYMBOLS or max(expected_starts.values()) > day:
        raise ValueError("Expected all three historical benchmark starts through target day")

    def calendar_page(lower: date, upper: date) -> pl.DataFrame:
        return pl.from_pandas(
            retry_call(
                client.query,
                "trade_cal",
                exchange="SSE",
                start_date=lower.strftime("%Y%m%d"),
                end_date=upper.strftime("%Y%m%d"),
                fields="exchange,cal_date,is_open,pretrade_date",
            )
        )

    first = min(expected_starts.values())
    opening = calendar_page(first, first)
    if opening.height != 1:
        raise ValueError("Missing benchmark opening day")
    start = int_to_date(to_int_date(str(opening["pretrade_date"][0])))
    if start >= first:
        raise ValueError("Invalid benchmark previous trading day")
    through = day.strftime("%Y%m%d")
    files = {}
    for symbol in sorted(TOTAL_RETURN_SYMBOLS):
        raw = retry_call(
            client.query_all,
            "index_daily",
            ts_code=symbol,
            start_date=start.strftime("%Y%m%d"),
            end_date=through,
            fields="ts_code,trade_date,close",
        )
        files[f"index_daily_{symbol}.parquet"] = pl.from_pandas(raw).with_columns(
            pl.col("trade_date").cast(pl.String)
        )
    pages = [
        calendar_page(max(start, date(year, 1, 1)), min(day, date(year, 12, 31)))
        for year in range(start.year, day.year + 1)
    ]
    calendar = pl.concat(pages, how="vertical_relaxed").with_columns(
        pl.col("cal_date", "pretrade_date").cast(pl.String), pl.col("is_open").cast(pl.Int64)
    )
    if (
        calendar["cal_date"].min() != start.strftime("%Y%m%d")
        or calendar["cal_date"].max() != through
    ):
        raise ValueError("Incomplete SSE calendar at benchmark boundaries")

    parent = paths.dataset_dir("tushare", "total_return")
    files["trade_cal_SSE.parquet"] = calendar
    return write_replay_snapshot(
        parent / f"{day.isoformat()}-{uuid4().hex}",
        files,
        {
            "version": "tushare-total-return-v1",
            "source": "tushare",
            "through_date": day.isoformat(),
            "start_dates": {symbol: start.isoformat() for symbol, start in expected_starts.items()},
        },
        lambda path: read_total_return_bundle(path, expected_starts=expected_starts),
    )


def read_total_return_bundle(
    directory: Path, *, expected_starts: Mapping[str, date]
) -> tuple[dict[str, dict[date, float]], date]:
    """验读原件并计算严格窗口收益。"""
    proof = json.loads((directory / ".coverage.json").read_bytes())
    starts = {symbol: date.fromisoformat(value) for symbol, value in proof["start_dates"].items()}
    names = {symbol: f"index_daily_{symbol}.parquet" for symbol in sorted(TOTAL_RETURN_SYMBOLS)}
    calendar_name = "trade_cal_SSE.parquet"
    if (
        proof["version"] != "tushare-total-return-v1"
        or proof["source"] != "tushare"
        or starts.keys() != TOTAL_RETURN_SYMBOLS
        or starts != expected_starts
        or set(proof["files"]) != {calendar_name, *names.values()}
    ):
        raise ValueError("Invalid total-return bundle receipt")
    frames = read_replay_frames(directory, proof["files"])
    calendar = frames[calendar_name]
    day = date.fromisoformat(proof["through_date"])
    snapshots = {}
    for symbol, name in names.items():
        actual, returns = index_simple_returns_strict(
            frames[name], calendar, start_date=starts[symbol], end_date=day
        )
        if actual != symbol:
            raise ValueError(f"Unexpected benchmark identity: {actual} != {symbol}")
        snapshots[symbol] = returns
    return snapshots, day
