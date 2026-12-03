"""日更两阶段发布的可选回放与全收益基准证据包处理（批次 B2）。

阶段 A（只读）：核验分红全历史原件、全市场退市名录原件与全收益基准原件，
冻结原件拷贝与内容哈希进 artifact；
阶段 B（单外层事务）：在签收之前完成归属校验、分红/退市/基准写入，
并在签收后按数据库事实构造当日 ``available_options.replay`` 与 ``benchmarks``。
"""

from __future__ import annotations

import re
import shutil
from collections import Counter
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import polars as pl
import psycopg

from gr_data.common.benchmark import benchmark_version
from gr_data.common.paths import RawPaths
from gr_data.common.replay_evidence import (
    DIVIDEND_SIGNATURE_SQL,
    RQ_COVERAGE_START,
    ReplayMember,
    compute_replay_members_hash,
    replay_hash,
)
from gr_data.db import DictConnection
from gr_data.ingest.ricequant.replay_actions import import_rq_dividends
from gr_data.ingest.tushare.replay_actions import (
    import_actions,
    import_admitted_delistings,
    normalize_actions,
    read_delisting_coverage,
    read_dividend_coverage,
)
from gr_data.ingest.tushare.total_return import (
    TOTAL_RETURN_SYMBOLS,
    import_total_return,
    import_total_return_bundle,
    index_simple_returns,
)
from gr_data.raw.ricequant.dividend_capture import capture_rq_dividends, read_rq_dividend_batch
from gr_data.raw.tushare.dividend_capture import capture_delistings
from gr_data.raw.tushare.total_return_capture import (
    capture_total_return_bundle,
    read_total_return_bundle,
)

from .evidence import file_hash


REPLAY_MANIFEST_VERSION = "pa12-local-v1"


def _copy_with_receipt(src: Path, dest_dir: Path) -> tuple[Path, str]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dst = dest_dir / src.name
    shutil.copy2(src, dst)
    receipt = src.with_suffix(".coverage.json")
    if receipt.exists():
        shutil.copy2(receipt, dst.with_suffix(".coverage.json"))
    return dst, file_hash(dst)


def prepare_replay_bundle(
    conn: psycopg.Connection,
    bundle_dir: Path,
    *,
    artifact: Path,
    day: date,
    symbol_ids: Mapping[str, int],
) -> dict[str, Any]:
    """阶段 A 只读核验回放证据包并将冻结副本写入 ``artifact/replay``。

    期望 ``bundle_dir`` 含：
    - 一份退市名录 ``stock_basic_delisted.parquet``（或 ``delisted*.parquet``）
      及其 ``.coverage.json``；
    - 一份或多份分红原件 ``dividend_*.parquet`` 及 ``.coverage.json``；
    - 可选全收益基准 ``index_daily_*.parquet`` 与 ``trade_cal_SSE.parquet``。
    """
    if not bundle_dir.is_dir():
        raise ValueError(f"Replay bundle directory does not exist: {bundle_dir}")

    delist_candidates = sorted(
        p
        for p in bundle_dir.glob("*.parquet")
        if p.name.startswith(("stock_basic_delisted", "delisted"))
    )
    if len(delist_candidates) != 1:
        raise ValueError(
            f"Replay bundle requires exactly 1 delisting parquet, found {len(delist_candidates)}"
        )
    delist_src = delist_candidates[0]
    delist_bytes = delist_src.read_bytes()
    delist_frame = pl.read_parquet(BytesIO(delist_bytes))
    delist_sha = sha256(delist_bytes).hexdigest()
    delist_observed = read_delisting_coverage(delist_src, delist_frame, delist_sha)
    delist_rows = normalize_actions(delist_frame, "stock_basic")
    raw_delist_by_symbol = {sym: str(dt) for sym, dt in delist_rows}

    div_sources = sorted(bundle_dir.glob("dividend_*.parquet"))
    if not div_sources:
        raise ValueError(f"Replay bundle contains no dividend_*.parquet files: {bundle_dir}")

    replay_dir = artifact / "replay"
    delist_dst, _ = _copy_with_receipt(delist_src, replay_dir)

    dividends_meta: list[dict[str, Any]] = []
    seen_div_ids: set[int] = set()
    through_dates: list[date] = []
    delist_dates_meta: dict[str, str | None] = {}

    for div_src in div_sources:
        content = div_src.read_bytes()
        frame = pl.read_parquet(BytesIO(content))
        digest = sha256(content).hexdigest()
        symbol, through, observed = read_dividend_coverage(div_src, frame, digest)
        if through < day:
            raise ValueError(
                f"Dividend coverage for {symbol} ends on {through}, before target day {day}"
            )
        normalize_actions(frame, "dividend")
        iid = symbol_ids.get(symbol)
        if iid is None:
            # 兜底查库内已存在映射（如研究/历史标的）
            row = conn.execute(
                "SELECT instrument_id FROM meta.symbol_map "
                "WHERE source='tushare' AND source_symbol=%s",
                (symbol,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Replay bundle dividend symbol not mapped in DB: {symbol}")
            iid = int(row[0])
        if iid in seen_div_ids:
            raise ValueError(f"Duplicate dividend file for instrument_id={iid} ({symbol})")
        seen_div_ids.add(iid)
        through_dates.append(through)
        div_dst, _ = _copy_with_receipt(div_src, replay_dir)
        dividends_meta.append(
            {
                "instrument_id": iid,
                "symbol": symbol,
                "file": div_dst.relative_to(artifact).as_posix(),
                "receipt_file": div_dst.with_suffix(".coverage.json")
                .relative_to(artifact)
                .as_posix(),
                "sha256": digest,
                "receipt_sha256": file_hash(div_dst.with_suffix(".coverage.json")),
                "through_date": str(through),
                "observed_at": observed.isoformat(),
            }
        )
        # 完整退市名录中查无该已核实代码才可记为 None
        delist_dates_meta[str(iid)] = raw_delist_by_symbol.get(symbol)

    benchmarks_meta: list[dict[str, Any]] = []
    bench_sources = sorted(bundle_dir.glob("index_daily_*.parquet"))
    if bench_sources:
        cal_src = bundle_dir / "trade_cal_SSE.parquet"
        if not cal_src.exists():
            raise ValueError("Replay bundle with benchmark files requires trade_cal_SSE.parquet")
        cal_dst, cal_sha = _copy_with_receipt(cal_src, replay_dir)
        cal_frame = pl.read_parquet(cal_src)
        for bench_src in bench_sources:
            bench_frame = pl.read_parquet(bench_src)
            symbol, returns = index_simple_returns(bench_frame, cal_frame)
            if symbol not in TOTAL_RETURN_SYMBOLS:
                raise ValueError(f"Unsupported benchmark symbol in replay bundle: {symbol}")
            if max(returns) < day:
                raise ValueError(
                    f"Benchmark {symbol} ends on {max(returns)}, before target day {day}"
                )
            version = benchmark_version(symbol, returns)
            row = conn.execute(
                """
                SELECT i.instrument_id FROM meta.symbol_map s
                JOIN meta.instruments i USING (instrument_id)
                WHERE s.source = 'tushare' AND s.source_symbol = %s
                  AND i.asset = 'index' AND i.exchange = 'CSI' AND i.symbol = %s
                """,
                (symbol, symbol),
            ).fetchone()
            if row is None:
                raise ValueError(f"Missing admitted Tushare index identity: {symbol}")
            bench_dst, bench_sha = _copy_with_receipt(bench_src, replay_dir)
            benchmarks_meta.append(
                {
                    "instrument_id": int(row[0]),
                    "symbol": symbol,
                    "version": version,
                    "file": bench_dst.relative_to(artifact).as_posix(),
                    "sha256": bench_sha,
                    "calendar_file": cal_dst.relative_to(artifact).as_posix(),
                    "calendar_sha256": cal_sha,
                    "max_date": str(max(returns)),
                    "return_count": len(returns),
                }
            )

    return {
        "version": REPLAY_MANIFEST_VERSION,
        "through_date": str(min(through_dates)),
        "delisting": {
            "file": delist_dst.relative_to(artifact).as_posix(),
            "receipt_file": delist_dst.with_suffix(".coverage.json")
            .relative_to(artifact)
            .as_posix(),
            "sha256": delist_sha,
            "receipt_sha256": file_hash(delist_dst.with_suffix(".coverage.json")),
            "observed_at": delist_observed.isoformat(),
        },
        "dividends": sorted(dividends_meta, key=lambda x: x["instrument_id"]),
        "delist_dates": dict(sorted(delist_dates_meta.items(), key=lambda kv: int(kv[0]))),
        "benchmarks": sorted(benchmarks_meta, key=lambda x: x["instrument_id"]),
    }


def verify_frozen_replay_files(artifact: Path, replay_meta: Mapping[str, Any]) -> None:
    """阶段 B 装载校验：确保 ``artifact/replay`` 内全部冻结文件与 ``prepared.json`` 哈希一致。"""
    root = artifact.resolve()

    def _check(rel: str, expected_sha: str) -> None:
        path = (artifact / rel).resolve()
        if not path.is_relative_to(root) or not path.exists() or file_hash(path) != expected_sha:
            raise ValueError(f"Replay artifact file checksum mismatch: {rel}")

    delist = replay_meta["delisting"]
    _check(delist["file"], delist["sha256"])
    _check(delist["receipt_file"], delist["receipt_sha256"])
    for item in replay_meta.get("dividends") or ():
        _check(item["file"], item["sha256"])
        _check(item["receipt_file"], item["receipt_sha256"])
    for item in replay_meta.get("benchmarks") or ():
        _check(item["file"], item["sha256"])
        _check(item["calendar_file"], item["calendar_sha256"])


def reverify_existing_benchmarks(
    conn: psycopg.Connection,
    previous_benchmarks: list[dict[str, Any]] | None,
    *,
    day: date,
) -> list[dict[str, Any]]:
    """沿用旧版基准前重新核对身份、整版内容哈希与当日覆盖；不满足者不沿用。"""
    verified: list[dict[str, Any]] = []
    for item in previous_benchmarks or ():
        iid = item.get("instrument_id")
        symbol = item.get("symbol")
        version = item.get("version")
        if not isinstance(iid, int) or not isinstance(symbol, str) or not isinstance(version, str):
            continue
        rows = conn.execute(
            """
            SELECT b.dt, b.simple_return FROM market.index_total_return_1d b
            JOIN meta.instruments i ON i.instrument_id = b.instrument_id
            WHERE b.instrument_id = %s AND b.version = %s AND b.source = 'tushare'
              AND i.symbol = %s
            ORDER BY b.dt
            """,
            (iid, version, symbol),
        ).fetchall()
        if not rows:
            continue
        values = {r[0]: float(r[1]) for r in rows}
        if max(values) < day:
            continue
        if benchmark_version(symbol, values) != version:
            continue
        verified.append({"instrument_id": iid, "symbol": symbol, "version": version})
    return verified


def apply_replay_bundle(
    conn: psycopg.Connection,
    artifact: Path,
    replay_meta: Mapping[str, Any],
    *,
    day: date,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """阶段 B 在外层事务内导入回放原件，并返回待写入 ``available_options`` 的回放与基准清单。"""
    verify_frozen_replay_files(artifact, replay_meta)

    delist_path = artifact / replay_meta["delisting"]["file"]
    delist_result = import_admitted_delistings(conn, delist_path)
    delist_sha = str(replay_meta["delisting"]["sha256"])
    if delist_result["raw_sha256"] != delist_sha:
        raise ValueError("Delisting observation SHA-256 mismatch during apply")

    dividend_sha256: dict[str, str] = {}
    dividend_signatures: dict[str, list[Any]] = {}
    delist_dates: dict[str, str | None] = {}

    for item in replay_meta["dividends"]:
        div_path = artifact / item["file"]
        symbol = str(item["symbol"])
        iid = int(item["instrument_id"])
        expected_sha = str(item["sha256"])
        import_actions(conn, div_path, "dividend", symbols={symbol})
        sig_row = conn.execute(DIVIDEND_SIGNATURE_SQL, (iid, expected_sha)).fetchone()
        if sig_row is None:
            raise ValueError(f"Failed to compute dividend signature for {symbol} ({iid})")
        dividend_sha256[str(iid)] = expected_sha
        dividend_signatures[str(iid)] = [int(sig_row[0]), str(sig_row[1])]
        expected_delist = replay_meta["delist_dates"].get(str(iid))
        actual_delist = delist_result["delisted_by_id"].get(str(iid))
        if expected_delist != actual_delist:
            raise ValueError(
                f"Delisting date mismatch for {symbol} ({iid}): "
                f"prepared={expected_delist}, persisted={actual_delist}"
            )
        delist_dates[str(iid)] = actual_delist

    benchmarks_manifest: list[dict[str, Any]] = []
    for item in replay_meta.get("benchmarks") or ():
        bench_path = artifact / item["file"]
        cal_path = artifact / item["calendar_file"]
        symbol, version, _count = import_total_return(conn, bench_path, cal_path)
        if symbol != item["symbol"] or version != item["version"]:
            raise ValueError(
                f"Benchmark mismatch during apply for {item['symbol']}: "
                f"expected={item['version']}, actual={version}"
            )
        benchmarks_manifest.append(
            {
                "instrument_id": int(item["instrument_id"]),
                "symbol": symbol,
                "version": version,
            }
        )

    through = date.fromisoformat(str(replay_meta["through_date"]))
    if through < day:
        raise ValueError(f"Replay bundle through_date {through} precedes publication day {day}")

    replay_manifest = {
        "version": str(replay_meta["version"]),
        "through_date": str(through),
        "delisting_sha256": delist_sha,
        "dividend_sha256": dividend_sha256,
        "dividend_signatures": dividend_signatures,
        "delist_dates": delist_dates,
    }
    return replay_manifest, benchmarks_manifest, delist_result


REPLAY_V2 = "pa12-universe-v2"
REPLAY_POLICY = "rq-full-daily-v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_BENCHMARK_STARTS = {symbol: date(2018, 1, 2) for symbol in TOTAL_RETURN_SYMBOLS}
MANIFEST_DIGESTS = ("dividend_batch_sha256", "delisting_raw_sha256", "delisting_receipt_sha256")
_REPLAY_OWNERS = {
    "finance.dividend": "ricequant",
    "finance.dividend_coverage": "ricequant",
    "market.stock_delisting": "tushare",
    "market.index_total_return_1d": "tushare",
}


def benchmark_ids(
    conn: psycopg.Connection, day: date, starts: Mapping[str, date]
) -> dict[str, int]:
    if starts.keys() != TOTAL_RETURN_SYMBOLS or max(starts.values()) > day:
        raise ValueError("Expected all three benchmark starts through target day")
    rows = conn.execute(
        """SELECT i.symbol,i.instrument_id,s.source_symbol
           FROM meta.instruments i JOIN meta.symbol_map s USING(instrument_id)
           WHERE i.asset='index' AND i.exchange='CSI' AND i.symbol=ANY(%s)
             AND s.source='tushare'""",
        (sorted(starts),),
    ).fetchall()
    result = {symbol: iid for symbol, iid, alias in rows if symbol == alias}
    if len(rows) != len(result) or result.keys() != TOTAL_RETURN_SYMBOLS:
        raise ValueError("Expected three unique Tushare CSI benchmark identities")
    return result


def preflight_replay(
    conn: psycopg.Connection, day: date, starts: Mapping[str, date]
) -> dict[str, int]:
    owners = dict(conn.execute("SELECT target,provider FROM ops.table_ownership").fetchall())
    for table, provider in _REPLAY_OWNERS.items():
        if owners.get(table) not in (None, provider):
            raise ValueError(
                f"{table} is owned by {owners[table]}; expected {provider}. "
                "请执行 gr-data own release/set → 受控重新签收组成、建立有效基线 → prepare"
            )
    return benchmark_ids(conn, day, starts)


def latest_replay_version(conn: psycopg.Connection) -> str | None:
    row = conn.execute(
        """SELECT m.data_version_id FROM diag.replay_universe_manifest m
           JOIN diag.data_publication p USING(data_version_id)
           ORDER BY p.publication_seq DESC LIMIT 1"""
    ).fetchone()
    return row[0] if row else None


def replay_universe(
    conn: psycopg.Connection, day: date, frames: Mapping[str, pl.DataFrame] | None = None
) -> list[list[Any]]:
    """按主档冲突键覆盖当前快照，然后按 063 的有效期和沪深 A 股谓词筛选。"""
    master = {
        (asset, exchange, symbol): (iid, listed, delisted)
        for iid, symbol, asset, exchange, listed, delisted in conn.execute(
            """SELECT instrument_id,symbol,asset,exchange,list_date,delist_date
               FROM meta.instruments WHERE asset='stock' AND exchange IN ('XSHG','XSHE')"""
        )
    }
    aliases = {
        (source, symbol): iid
        for source, symbol, iid in conn.execute(
            """SELECT source,source_symbol,instrument_id FROM meta.symbol_map
               WHERE source IN ('ricequant','tushare')"""
        )
    }
    if frames is not None:
        for r in frames["meta.instruments"].iter_rows(named=True):
            key = (r["asset"], r["exchange"], r["symbol"])
            iid = r["instrument_id"]
            if key in master and master[key][0] != iid:
                raise ValueError("Prepared master identity conflicts with the canonical key")
            master[key] = (iid, r["list_date"], r["delist_date"])
        for iid, source, symbol in (
            frames["meta.symbol_map"].select("instrument_id", "source", "source_symbol").iter_rows()
        ):
            if aliases.get((source, symbol), iid) != iid:
                raise ValueError(f"Conflicting {source} alias: {symbol}")
            aliases[source, symbol] = iid
    members = []
    for (asset, exchange, symbol), (iid, listed, delisted) in master.items():
        if (
            asset != "stock"
            or exchange not in ("XSHG", "XSHE")
            or listed is None
            or listed > day
            or (delisted is not None and delisted <= day)
            or re.fullmatch(r"900[0-9]{3}[.]SH|(200[0-9]{3}|201872)[.]SZ", symbol)
        ):
            continue
        suffix = "SH" if exchange == "XSHG" else "SZ"
        if not re.fullmatch(rf"[0-9]{{6}}[.]{suffix}", symbol):
            raise ValueError(f"Unsupported canonical replay symbol: {symbol}")
        code = f"{symbol[:6]}.{exchange}"
        if aliases.get(("tushare", symbol)) != iid or aliases.get(("ricequant", code), iid) != iid:
            raise ValueError(f"Conflicting RiceQuant stock aliases: {code}")
        members.append([iid, symbol, exchange, code])
    if not members or len({r[0] for r in members}) != len(members):
        raise ValueError("Expected a nonempty one-to-one replay universe")
    return sorted(members)


def _raw_replay_path(paths: RawPaths, provider: str, dataset: str, pattern: str) -> Path:
    candidates = sorted(paths.dataset_dir(provider, dataset).glob(pattern))
    if not candidates:
        raise ValueError(f"Missing reused replay observation: {provider}/{dataset}")
    return candidates[-1]


def prepare_replay_universe(
    artifact: Path,
    paths: RawPaths,
    *,
    day: date,
    starts: Mapping[str, date],
    identities: list[list[Any]],
    benchmarks: dict[str, int],
    previous_replay_version: str | None,
    tushare: Any,
    ricequant: Any,
    token: str,
    reuse: bool,
) -> dict[str, Any]:
    codes = sorted(r[3] for r in identities)
    if reuse:
        dividends = _raw_replay_path(paths, "ricequant", "rq_dividend", "*/.coverage.json").parent
        delistings = _raw_replay_path(paths, "tushare", "stock_basic", "delisted/*.parquet")
        returns = _raw_replay_path(
            paths, "tushare", "total_return", f"{day}-*/.coverage.json"
        ).parent
    else:
        dividends = capture_rq_dividends(ricequant, codes, paths)
        with httpx.Client() as client:
            delistings = capture_delistings(client, token, paths)
        returns = capture_total_return_bundle(tushare, paths, day=day, expected_starts=starts)
    root = artifact / "replay"
    for source, name in ((dividends, "dividends"), (returns, "benchmarks")):
        shutil.copytree(source, root / name, dirs_exist_ok=True)
    delist_path, raw_sha = _copy_with_receipt(delistings, root / "delistings")
    proof, _, observed = read_rq_dividend_batch(root / "dividends")
    receipt = delist_path.with_suffix(".coverage.json")
    files = {
        p.relative_to(artifact).as_posix(): file_hash(p) for p in root.rglob("*") if p.is_file()
    }
    metadata = {
        "version": REPLAY_V2,
        "paths": {
            "dividends": "replay/dividends",
            "delistings": delist_path.relative_to(artifact).as_posix(),
            "benchmarks": "replay/benchmarks",
        },
        "files": files,
        "expected_starts": {symbol: start.isoformat() for symbol, start in starts.items()},
        "identities": identities,
        "benchmark_ids": benchmarks,
        "previous_replay_version": previous_replay_version,
        "batch_observed_at": observed.isoformat(),
        "dividend_batch_sha256": proof["batch_sha256"],
        "dividend_codes_hash": replay_hash(codes),
        "delisting_raw_sha256": raw_sha,
        "delisting_receipt_sha256": files[receipt.relative_to(artifact).as_posix()],
    }
    verify_replay_universe_files(artifact, metadata, day)
    return metadata


def verify_replay_universe_files(artifact: Path, meta: dict[str, Any], day: date) -> None:
    root = (artifact / "replay").resolve()
    if not root.is_relative_to(artifact.resolve()) or meta["version"] != REPLAY_V2:
        raise ValueError("Invalid replay artifact")
    for name in (*meta["paths"].values(), *meta["files"]):
        if not (artifact / name).resolve().is_relative_to(root):
            raise ValueError("Replay evidence escapes the artifact")
    files = {
        p.relative_to(artifact).as_posix(): file_hash(p)
        for p in (artifact / "replay").rglob("*")
        if p.is_file() and p.name != "delisting_audit.json"
    }
    if files != meta["files"]:
        raise ValueError("Replay artifact file checksum or inventory mismatch")
    paths = {key: artifact / name for key, name in meta["paths"].items()}
    proof, _, observed = read_rq_dividend_batch(paths["dividends"])
    codes = sorted(r[3] for r in meta["identities"])
    raw_sha = file_hash(paths["delistings"])
    delisted_at = read_delisting_coverage(
        paths["delistings"], pl.read_parquet(paths["delistings"]), raw_sha
    )
    _, through = read_total_return_bundle(
        paths["benchmarks"], expected_starts=_benchmark_starts(meta)
    )
    receipt = paths["delistings"].with_suffix(".coverage.json")
    if (
        sorted(proof["order_book_ids"]) != codes
        or meta["dividend_codes_hash"] != replay_hash(codes)
        or proof["batch_sha256"] != meta["dividend_batch_sha256"]
        or observed.isoformat() != meta["batch_observed_at"]
        or raw_sha != meta["delisting_raw_sha256"]
        or files[receipt.relative_to(artifact).as_posix()] != meta["delisting_receipt_sha256"]
        or not RQ_COVERAGE_START
        <= day
        < min(observed.astimezone(SHANGHAI).date(), delisted_at.astimezone(SHANGHAI).date())
        or through != day
    ):
        raise ValueError("Replay receipts differ from the frozen target observation")


def _benchmark_starts(meta: Mapping[str, Any]) -> dict[str, date]:
    return {symbol: date.fromisoformat(start) for symbol, start in meta["expected_starts"].items()}


@contextmanager
def frozen_replay(artifact: Path, meta: dict[str, Any], day: date) -> Generator[dict[str, Path]]:
    with TemporaryDirectory() as directory:
        snapshot = Path(directory).resolve()
        root = (artifact / "replay").resolve()
        for name in meta["files"]:
            source, target = artifact / name, snapshot / name
            if not source.resolve().is_relative_to(root) or not target.resolve().is_relative_to(
                snapshot / "replay"
            ):
                raise ValueError("Replay evidence escapes the artifact")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        verify_replay_universe_files(snapshot, meta, day)
        yield {key: snapshot / name for key, name in meta["paths"].items()}


def check_replay_prices(
    frames: Mapping[str, pl.DataFrame], identities: list[list[Any]], day: date
) -> tuple[set[int], set[int]]:
    def today(table: str, column: str = "trading_day") -> pl.DataFrame:
        return frames[table].filter((pl.col(column) == day) & (pl.col("source") == "tushare"))

    if today("market.stock_suspend_coverage").height != 1:
        raise ValueError("Missing target-batch suspension coverage")
    ids = {r[0] for r in identities}
    aliases = frames["meta.symbol_map"].select("instrument_id", "source", "source_symbol")
    if not {(i, "tushare", s) for i, s, _, _ in identities} <= set(aliases.iter_rows()):
        raise ValueError("Replay member lacks a target-batch identity")
    bar_ids = set(today("market.stock_bar_1d", "dt")["instrument_id"]) & ids
    events = today("market.stock_suspend_event")
    counts = Counter(events["instrument_id"])
    full = {
        i
        for i, kind, timing in events.select(
            "instrument_id", "suspend_type", "suspend_timing"
        ).iter_rows()
        if kind == "S" and timing is None and i in ids
    }
    if bar_ids | full != ids or bar_ids & full or any(counts[i] != 1 for i in full):
        raise ValueError("Missing or conflicting replay prices")
    return bar_ids, full


def apply_replay_universe(
    conn: psycopg.Connection,
    artifact: Path,
    meta: dict[str, Any],
    day: date,
    frames: Mapping[str, pl.DataFrame],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[ReplayMember], dict[str, Any]]:
    identities = replay_universe(conn, day)
    if identities != meta["identities"]:
        raise ValueError("Persisted replay universe differs from the freeze")
    iids = [r[0] for r in identities]
    bars, full = check_replay_prices(frames, identities, day)
    stored = conn.execute(
        """SELECT instrument_id,'bar' FROM market.stock_bar_1d
           WHERE source='tushare' AND dt=%s AND instrument_id=ANY(%s)
           UNION ALL SELECT instrument_id,CASE WHEN count(*)=1 THEN 'full' ELSE 'invalid' END
           FROM market.stock_suspend_event
           WHERE source='tushare' AND trading_day=%s AND instrument_id=ANY(%s)
           GROUP BY instrument_id HAVING bool_or(suspend_type='S' AND suspend_timing IS NULL)""",
        (day, iids, day, iids),
    ).fetchall()
    if set(stored) != ({(i, "bar") for i in bars} | {(i, "full") for i in full}):
        raise ValueError("Persisted replay prices differ")
    starts = _benchmark_starts(meta)
    bindings = benchmark_ids(conn, day, starts)
    if bindings != meta["benchmark_ids"]:
        raise ValueError("Benchmark identities changed since phase A")
    with frozen_replay(artifact, meta, day) as paths:
        delistings = import_admitted_delistings(conn, paths["delistings"])
        dividends = import_rq_dividends(conn, paths["dividends"], through_date=day)
        returns = import_total_return_bundle(
            conn, paths["benchmarks"], day=day, expected_starts=starts
        )
    benchmarks = [
        {"instrument_id": bindings[symbol], "symbol": symbol, "version": version}
        for symbol, version, _ in returns
    ]
    by_id = {member[0]: member for member in dividends.values()}
    if len(by_id) != len(dividends) or {code: r[0] for code, r in dividends.items()} != {
        code: iid for iid, _, _, code in identities
    }:
        raise ValueError("Dividend slices differ from the frozen replay identities")
    members: list[ReplayMember] = []
    for iid, sha, count, event_digest, _ in sorted(by_id.values()):
        stamp = delistings["delisted_by_id"].get(str(iid))
        delisted = date.fromisoformat(stamp) if stamp else None
        if delisted is not None and delisted <= day:
            raise ValueError(f"DS07 proves an active replay member is delisted: {iid}")
        members.append((iid, sha, count, event_digest, delisted))
    summary = {
        "version": REPLAY_V2,
        "policy_version": REPLAY_POLICY,
        "coverage_start": RQ_COVERAGE_START.isoformat(),
        "through_date": day.isoformat(),
        "universe_hash": replay_hash(iids),
        "members_hash": compute_replay_members_hash(members),
        "covered_count": len(members),
    }
    return summary, benchmarks, members, delistings["audit_payload"]


async def seal_replay_universe(
    conn: DictConnection,
    version_id: str,
    summary: dict[str, Any],
    meta: dict[str, Any],
    members: list[ReplayMember],
    benchmarks: list[dict[str, Any]],
    *,
    fail_after: str | None,
) -> None:
    await conn.execute(
        """INSERT INTO diag.replay_universe_manifest
           (data_version_id,previous_data_version_id,policy_version,dividend_source,
            coverage_start,through_date,batch_observed_at,universe_hash,members_hash,
            dividend_batch_sha256,delisting_raw_sha256,delisting_receipt_sha256,covered_count)
           VALUES (%s,%s,%s,'ricequant',%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            version_id,
            meta["previous_replay_version"],
            summary["policy_version"],
            date.fromisoformat(summary["coverage_start"]),
            date.fromisoformat(summary["through_date"]),
            datetime.fromisoformat(meta["batch_observed_at"]),
            summary["universe_hash"],
            summary["members_hash"],
            *(meta[key] for key in MANIFEST_DIGESTS),
            summary["covered_count"],
        ),
    )
    await conn.execute(
        """INSERT INTO diag.replay_universe_member
           (data_version_id,instrument_id,dividend_raw_sha256,event_count,event_digest,delist_date)
           SELECT %s,m.* FROM unnest(%s::bigint[],%s::text[],%s::int[],%s::text[],%s::date[]) m""",
        (version_id, *(list(col) for col in zip(*members, strict=True))),
    )
    if fail_after == "replay_members":
        raise RuntimeError("Injected failure while sealing replay members")
    async with conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO diag.benchmark_version_binding
               (data_version_id,instrument_id,symbol,version) VALUES (%s,%s,%s,%s)""",
            [(version_id, b["instrument_id"], b["symbol"], b["version"]) for b in benchmarks],
        )
