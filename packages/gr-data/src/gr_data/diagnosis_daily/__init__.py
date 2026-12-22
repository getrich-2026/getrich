"""持仓诊断两阶段日更：离线准备，单连接原子发布。"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import shutil
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, Concatenate, LiteralString, ParamSpec
from uuid import UUID

import polars as pl
import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from gr_data.common import contracts
from gr_data.common.contracts import TableContract
from gr_data.common.ownership import OwnershipManager
from gr_data.common.paths import RawPaths
from gr_data.config.ricequant_risk import (
    CALIBRATED_V2_SWS2021_EVIDENCE,
    CALIBRATED_V2_SWS2021_SOURCE_UNITS,
    RiskOptions,
)
from gr_data.db import DictConnection
from gr_data.db.postgres.risk_receipts import get_importer_version
from gr_data.db.postgres.sync import PgConfig, connect
from gr_data.diagnostic_publication import (
    BARRIER_KEY,
    ENHANCED_BASIC_DATASETS,
    Component,
    InputReceipt,
    accept_input,
    accept_risk_input,
    admit_risk_universe,
    publish_version,
    security_universe_hash,
)
from gr_data.ingest.base import IngestContext
from gr_data.ingest.ricequant.riskmodel import _model_run_id, run_risk_ingest
from gr_data.ingest.tushare.financial import normalize_annual_roe, write_annual_roe
from gr_data.ingest.tushare.industry import IndustrySnapshot, write_industry_snapshot
from gr_data.ingest.tushare.replay_actions import rebuild_delisting_audit, write_delisting_audit

from ._bridge import publication_connection
from .collect import (
    collect_annual_backfill_targets,
    collect_risk,
    collect_tushare,
    normalize_tushare,
    probe_upstream_exposure,
)
from .evidence import (
    archive_failed_attempt,
    digest,
    file_hash,
    fingerprints,
    write_frame,
    write_json,
)
from .replay_inputs import (
    DEFAULT_BENCHMARK_STARTS,
    MANIFEST_DIGESTS,
    SHANGHAI,
    apply_replay_bundle,
    apply_replay_universe,
    check_replay_prices,
    frozen_replay,
    latest_replay_version,
    preflight_replay,
    prepare_replay_bundle,
    prepare_replay_universe,
    replay_universe,
    reverify_existing_benchmarks,
    seal_replay_universe,
    verify_frozen_replay_files,
    verify_replay_universe_files,
)


log = logging.getLogger(__name__)
V3_METRICS = sorted(
    (
        "annual_variance",
        "volatility",
        "daily_prediction_volatility",
        "risk_contribution",
        "risk_contribution_ratio",
        "marginal_risk_contribution",
        "l3_effective_count",
    )
)
V4_METRICS = sorted(
    (
        *V3_METRICS,
        "l4_effective_count",
        "l4_market_source_share",
        "l4_largest_source",
        "style_exposure",
        "model_correlation",
    )
)
METRICS = V4_METRICS
CONTRACT = "diag-publication-v4"
DEFAULT_EMPTY_ROE_TTL_DAYS = 14
_CONTRACTS = {
    c.qualified: c
    for c in (
        contracts.INSTRUMENTS,
        contracts.SYMBOL_MAP,
        contracts.TRADING_CALENDAR,
        contracts.bar_1d("stock"),
        contracts.ADJ_FACTOR_TS,
        contracts.STOCK_SUSPEND_EVENT,
        contracts.STOCK_SUSPEND_COVERAGE,
        contracts.VALUATION_1D,
        contracts.INSTRUMENT_CATEGORY,
    )
}


def _row(conn: psycopg.Connection, query: LiteralString, args: tuple = ()) -> Any:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(query, args).fetchone()


def latest_publication(conn: psycopg.Connection) -> dict:
    row = _row(
        conn,
        (
            "SELECT "
            "p.*,v.available_options,diag.publication_is_valid(p.data_version_id)"
            " AS valid FROM diag.data_publication p JOIN diag.data_version v "
            "USING(data_version_id) ORDER BY publication_seq DESC LIMIT 1"
        ),
    )
    if not row:
        raise ValueError("Daily update requires an accepted initial publication")
    return row


def risk_options(conn: psycopg.Connection, day: date, publication: dict) -> RiskOptions:
    """沿用已验收 v2 源单位与换码规则，符合已核准 P6 校准口径时开启 calibrated=True。"""
    scope = publication["available_options"]["publication_scope"]
    row = _row(conn, "SELECT units FROM factor.model_run WHERE run_id=%s", (scope["run_id"],))
    units = row["units"]
    if (
        units["purpose"] != "production"
        or units["model"] != "v2"
        or units["universe_policy"] != "listed_cn_a_v2"
    ):
        raise ValueError("Daily update requires accepted production v2 source conventions")
    is_calibrated = (
        units["industry_mapping"] == "sws_2021"
        and units["source_units"] == CALIBRATED_V2_SWS2021_SOURCE_UNITS
    )
    return RiskOptions(
        model="v2",
        industry_mapping=units["industry_mapping"],
        start_date=day,
        end_date=day,
        order_book_ids=(),
        source_units=units["source_units"],
        units_evidence=(
            CALIBRATED_V2_SWS2021_EVIDENCE if is_calibrated else units["units_evidence"]
        ),
        universe_policy=units["universe_policy"],
        purpose="production",
        production_symbol_rules_version=units["universe_evidence"]["symbol_rules_version"],
        calibrated=is_calibrated,
    )


def probe_upstream(
    pg: PgConfig,
    day: date,
    *,
    ricequant: Any,
    require_after_latest: bool = False,
) -> dict[str, Any]:
    """在只读事务内轻量探测目标交易日米筐 v2 风险暴露是否已就绪。

    Args:
        pg: PostgreSQL 连接配置。
        day: 目标交易日。
        ricequant: 米筐客户端实例。
        require_after_latest: 若为 True，则要求 day 必须晚于当前最新发布日。

    Returns:
        探测结果字典；未就绪时 status='pending_upstream' 且 ready=False。
    """
    with connect(pg) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        previous = latest_publication(conn)
        if not previous["valid"]:
            raise ValueError("Latest publication is invalid")
        if require_after_latest and day <= previous["as_of_date"]:
            raise ValueError(
                "Target must follow the latest publication; replay an existing artifact with apply"
            )
        options = risk_options(conn, day, previous)
        return probe_upstream_exposure(conn, ricequant, day, options)


def preflight_auto_replay(pg: PgConfig, day: date) -> None:
    """在 CLI 可选上游探测前验证自动回放的只读前提。"""
    with connect(pg) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        preflight_replay(conn, day, DEFAULT_BENCHMARK_STARTS)


def _version_id(day: date, artifact_hash: str) -> str:
    return f"diag-v4-{day:%Y%m%d}-daily-{artifact_hash[:16]}"


_P = ParamSpec("_P")


def _lock_prepare(
    fn: Callable[Concatenate[PgConfig, Path, _P], dict],
) -> Callable[Concatenate[PgConfig, Path, _P], dict]:
    @wraps(fn)
    def locked(pg: PgConfig, artifact: Path, *args: _P.args, **kwargs: _P.kwargs) -> dict:
        # 保留归档前后的锁 inode。
        artifact.parent.mkdir(parents=True, exist_ok=True)
        with artifact.with_name(f".{artifact.name}.prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return fn(pg, artifact, *args, **kwargs)

    return locked


def _annual_bootstrap_targets(
    paths: RawPaths,
    targets: list[tuple[str, date]],
    day: date,
    source: Any,
    reuse: bool,
) -> tuple[pl.DataFrame, datetime, list[tuple[str, date]]]:
    ordered = sorted(set(targets), key=lambda item: (item[0], -item[1].year))
    files = [
        (
            code,
            period_date,
            paths.dataset_file(
                "tushare", "fina_indicator", f"annual-bootstrap/{code}/{period_date:%Y%m%d}"
            ),
        )
        for code, period_date in ordered
    ]
    receipt = paths.dataset_dir("tushare", "daily_capture") / "annual-bootstrap.json"
    if not reuse:
        frame, observed, empty_targets = collect_annual_backfill_targets(
            source, paths, ordered, day
        )
        proof = json.loads(receipt.read_text())
        proof["files"] = {str(p.relative_to(paths.root)): file_hash(p) for _, _, p in files}
        write_json(receipt, proof)
        return frame, observed, empty_targets
    proof = json.loads(receipt.read_text())
    expected_pairs = [[code, str(period_date)] for code, period_date in ordered]
    if "targets" in proof:
        if proof["targets"] != expected_pairs:
            raise ValueError("Annual bootstrap scope differs")
    else:
        expected_years = sorted({period_date.year for _, period_date in ordered}, reverse=True)
        expected_symbols = sorted({code for code, _ in ordered})
        if (
            proof.get("years") != expected_years
            or sorted(proof.get("symbols", ())) != expected_symbols
            or len(ordered) != len(expected_symbols) * len(expected_years)
        ):
            raise ValueError("Annual bootstrap scope differs")
    frames = []
    observed_empty: list[tuple[str, date]] = []
    for code, period_date, p in files:
        content = p.read_bytes()
        if sha256(content).hexdigest() != proof["files"].get(str(p.relative_to(paths.root))):
            raise ValueError("Annual bootstrap checksum mismatch")
        item_frame = pl.read_parquet(BytesIO(content))
        if item_frame.height == 0:
            observed_empty.append((code, period_date))
        frames.append(item_frame)
    frame = pl.concat(frames, how="vertical_relaxed") if frames else pl.DataFrame()
    observed = datetime.fromisoformat(proof["observed_at"])
    if (
        frame.height != proof["rows"]
        or observed.utcoffset() is None
        or observed > datetime.now(timezone.utc)
    ):
        raise ValueError("Invalid annual bootstrap receipt")
    if "empty_targets" in proof:
        recorded_empty = [
            (str(code), date.fromisoformat(str(period_raw)))
            for code, period_raw in proof["empty_targets"]
        ]
        if recorded_empty != observed_empty:
            raise ValueError("Invalid annual bootstrap empty observation receipt")
    return frame, observed, observed_empty


def _annual_bootstrap(
    paths: RawPaths, symbols: list[str], day: date, source: Any, reuse: bool
) -> tuple[pl.DataFrame, datetime]:
    targets = [
        (code, date(year, 12, 31))
        for code in sorted(symbols)
        for year in (day.year - 1, day.year - 2)
    ]
    frame, observed, _ = _annual_bootstrap_targets(paths, targets, day, source, reuse)
    return frame, observed


def _sync_annual_roe_empty_observations(
    conn: psycopg.Connection,
    indicator_frame: pl.DataFrame,
    empty_evidence: dict[str, Any] | None,
) -> dict[str, int]:
    """在阶段 B 发布事务内同步空观察冷却表：先清已到年报，再幂等写入本次空观察。"""
    cleared = 0
    arrived_instruments: set[tuple[str, int]] = set()
    if not indicator_frame.is_empty():
        for row in indicator_frame.select("source", "instrument_id", "end_date").iter_rows():
            src, iid, end_date = str(row[0]), int(row[1]), row[2]
            if isinstance(end_date, date) and (end_date.month, end_date.day) == (12, 31):
                arrived_instruments.add((src, iid))
        if arrived_instruments:
            # 一旦某标的已有任意一期 12-31 年报入库，后续即退出 bootstrap 集合，
            # 按 source 分组批量清理该标的全部历史空观察行，并准确累计删除行数。
            by_source: dict[str, list[int]] = {}
            for src, iid in sorted(arrived_instruments):
                by_source.setdefault(src, []).append(iid)
            with conn.cursor() as cur:
                for src, iids in by_source.items():
                    cur.execute(
                        "DELETE FROM ops.annual_roe_empty_observation "
                        "WHERE source=%s AND instrument_id=ANY(%s)",
                        (src, iids),
                    )
                    cleared += max(cur.rowcount, 0)

    upserted = 0
    if empty_evidence:
        source = str(empty_evidence.get("source") or "")
        if source != "tushare":
            raise ValueError("Unsupported annual ROE empty observation source")
        observed_day = date.fromisoformat(str(empty_evidence["observed_day"]))
        observed_at = datetime.fromisoformat(str(empty_evidence["observed_at"]))
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("Annual ROE empty observation timestamp must be timezone aware")
        next_probe_day = date.fromisoformat(str(empty_evidence["next_probe_day"]))
        if next_probe_day < observed_day:
            raise ValueError("Annual ROE empty observation next_probe_day precedes observed_day")
        rows_to_upsert: list[tuple[str, int, date, date, datetime, date]] = []
        for entry in empty_evidence.get("entries") or ():
            iid = int(entry["instrument_id"])
            period = date.fromisoformat(str(entry["period"]))
            if (period.month, period.day) != (12, 31):
                raise ValueError("Annual ROE empty observation period must be December 31")
            if (source, iid) in arrived_instruments:
                continue
            rows_to_upsert.append((source, iid, period, observed_day, observed_at, next_probe_day))
        if rows_to_upsert:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO ops.annual_roe_empty_observation ("
                    "source,instrument_id,period,observed_day,observed_at,next_probe_day,empty_count"
                    ") VALUES (%s,%s,%s,%s,%s,%s,1) "
                    "ON CONFLICT (source,instrument_id,period) DO UPDATE SET "
                    "observed_day=EXCLUDED.observed_day,"
                    "observed_at=EXCLUDED.observed_at,"
                    "next_probe_day=EXCLUDED.next_probe_day,"
                    "empty_count=ops.annual_roe_empty_observation.empty_count+1,"
                    "updated_at=now() "
                    "WHERE ops.annual_roe_empty_observation.observed_at IS DISTINCT FROM "
                    "EXCLUDED.observed_at "
                    "OR ops.annual_roe_empty_observation.observed_day IS DISTINCT FROM "
                    "EXCLUDED.observed_day "
                    "OR ops.annual_roe_empty_observation.next_probe_day IS DISTINCT FROM "
                    "EXCLUDED.next_probe_day",
                    rows_to_upsert,
                )
                upserted = len(rows_to_upsert)
    return {"cleared": cleared, "recorded": upserted}


@_lock_prepare
def prepare(
    pg: PgConfig,
    artifact: Path,
    day: date,
    *,
    tushare: Any,
    ricequant: Any,
    reuse_raw: Path | None = None,
    replay_bundle: Path | None = None,
    auto_replay: bool = False,
    benchmark_starts: Mapping[str, date] = DEFAULT_BENCHMARK_STARTS,
    tushare_token: str = "",
    refresh_empty_roe: bool = False,
    empty_roe_ttl_days: int = DEFAULT_EMPTY_ROE_TTL_DAYS,
) -> dict:
    """阶段A：只读PG，网络与预检均在发布屏障之外；失败仅落盘报告。"""
    if isinstance(empty_roe_ttl_days, bool) or empty_roe_ttl_days < 1:
        raise ValueError("empty_roe_ttl_days must be a positive integer")
    if auto_replay and replay_bundle:
        raise ValueError("Conflicting replay modes")
    if auto_replay:
        today = datetime.now(SHANGHAI).date()
        if day > today:
            raise ValueError("Target day is in the future")
        if day == today:
            return {
                "status": "pending_upstream",
                "day": str(day),
                "reason": "Replay observation requires a previous Shanghai date",
            }
    if (artifact / "prepared.json").exists():
        raise ValueError("Prepared artifacts are immutable; use apply or a new artifact directory")
    attempt_metadata = {}
    if reuse_raw is None:
        archived = archive_failed_attempt(artifact, day)
        if archived is not None:
            attempt_metadata["archived_attempt"] = archived
    artifact.mkdir(parents=True, exist_ok=True)
    phase = "initial_state"
    try:
        if attempt_metadata:
            write_json(
                artifact / "status.json",
                {"phase": "A", "status": "preparing", "day": day, **attempt_metadata},
            )
        version = get_importer_version(require_clean=True)
        with connect(pg) as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            previous = latest_publication(conn)
            benchmarks = preflight_replay(conn, day, benchmark_starts) if auto_replay else {}
            if not previous["valid"]:
                raise ValueError("Latest publication is invalid")
            previous_replay_version = latest_replay_version(conn) if auto_replay else None
            options = risk_options(conn, day, previous)
        if day <= previous["as_of_date"]:
            raise ValueError(
                "Target must follow the latest publication; replay an existing artifact with apply"
            )
        paths = RawPaths(artifact / "raw")
        if reuse_raw is not None:
            if reuse_raw.resolve() == paths.root.resolve():
                raise ValueError("Reused raw must be outside the new artifact raw directory")
            shutil.copytree(reuse_raw, paths.root, dirs_exist_ok=True)
        phase = "tushare_capture"
        if reuse_raw is None:
            observed = collect_tushare(tushare, paths, day, previous["as_of_date"])
        else:
            captured = json.loads(
                (paths.dataset_dir("tushare", "daily_capture") / "complete.json").read_text()
            )
            if captured["day"] != str(day) or captured["previous"] != str(previous["as_of_date"]):
                raise ValueError("Reused raw dates differ from the publication boundary")
            observed = datetime.fromisoformat(captured["observed_at"])
        phase = "canonical_preflight"
        with connect(pg) as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            conn.execute("SET LOCAL timezone='Asia/Shanghai'")
            current = latest_publication(conn)
            if current["data_version_id"] != previous["data_version_id"] or not current["valid"]:
                raise ValueError("Current publication changed or is invalid")
            frames, metadata, symbols, start = normalize_tushare(conn, paths, day, observed)
            identities = replay_universe(conn, day, frames) if auto_replay else []
            if auto_replay and (
                preflight_replay(conn, day, benchmark_starts) != benchmarks
                or latest_replay_version(conn) != previous_replay_version
            ):
                raise ValueError("Replay baseline changed during preparation")
            if auto_replay:
                check_replay_prices(frames, identities, day)
            ids = sorted(
                {r["instrument_id"] for r in metadata["instruments"]} | {r[0] for r in identities}
            )
            before = fingerprints(conn, ids, start, day)
            owners = dict(
                conn.execute("SELECT target,provider FROM ops.table_ownership").fetchall()
            )
            for table in ENHANCED_BASIC_DATASETS:
                if table != "meta.symbol_map" and owners.get(table) != "tushare":
                    raise ValueError(f"Unexpected input owner: {table}")
            # 当前历史窗口可有IPO/停牌缺口；逐股历史计算按既有规则明确降级。
            history = conn.execute(
                (
                    "SELECT count(DISTINCT trading_day) FROM "
                    "market.stock_suspend_coverage WHERE source='tushare' AND trading_day"
                    " >= %s AND trading_day < %s"
                ),
                (start, day),
            ).fetchone()
            expected = conn.execute(
                (
                    "SELECT count(*) FROM meta.trading_calendar WHERE exchange='XSHG' AND"
                    " is_open AND trading_day >= %s AND trading_day < %s"
                ),
                (start, day),
            ).fetchone()
            if history is None or expected is None or history[0] != expected[0]:
                raise ValueError("Historical suspension coverage is incomplete")
            known_financial_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT instrument_id FROM fundamental.indicator_q "
                    "WHERE instrument_id=ANY(%s) AND ann_date<=%s AND "
                    "extract(month FROM end_date)=12 AND extract(day FROM end_date)=31",
                    (sorted(symbols.values()), day),
                ).fetchall()
            }
            known_financial_ids.update(frames["fundamental.indicator_q"]["instrument_id"])
            bootstrap_symbols = sorted(
                symbol for symbol, iid in symbols.items() if iid not in known_financial_ids
            )
            target_periods = [date(year, 12, 31) for year in (day.year - 1, day.year - 2)]
            all_bootstrap_targets = [
                (symbol, period_date)
                for symbol in bootstrap_symbols
                for period_date in target_periods
            ]
            cooled_empty_roe: set[tuple[int, date]] = set()
            if bootstrap_symbols and not refresh_empty_roe:
                bootstrap_ids = [symbols[symbol] for symbol in bootstrap_symbols]
                cooled_empty_roe = {
                    (int(r[0]), r[1])
                    for r in conn.execute(
                        "SELECT instrument_id,period FROM ops.annual_roe_empty_observation "
                        "WHERE source='tushare' AND instrument_id=ANY(%s) "
                        "AND period=ANY(%s) AND next_probe_day>%s",
                        (bootstrap_ids, target_periods, day),
                    ).fetchall()
                }
            bootstrap_targets = [
                (symbol, period_date)
                for symbol, period_date in all_bootstrap_targets
                if (symbols[symbol], period_date) not in cooled_empty_roe
            ]
            skipped_empty_roe_count = len(all_bootstrap_targets) - len(bootstrap_targets)
            replay_meta = (
                prepare_replay_bundle(
                    conn, replay_bundle, artifact=artifact, day=day, symbol_ids=symbols
                )
                if replay_bundle is not None
                else None
            )
        universe_meta = None
        if auto_replay:
            phase = "replay_capture"
            universe_meta = prepare_replay_universe(
                artifact,
                paths,
                day=day,
                starts=benchmark_starts,
                identities=identities,
                benchmarks=benchmarks,
                previous_replay_version=previous_replay_version,
                tushare=tushare,
                ricequant=ricequant,
                token=tushare_token,
                reuse=reuse_raw is not None,
            )
        empty_roe_evidence: dict[str, Any] | None = None
        if bootstrap_targets:
            phase = "annual_financial_bootstrap"
            extra, fiscal_observed, empty_targets = _annual_bootstrap_targets(
                paths, bootstrap_targets, day, tushare, reuse_raw is not None
            )
            frames["fundamental.indicator_q"] = pl.concat(
                [
                    frames["fundamental.indicator_q"],
                    normalize_annual_roe(
                        extra, symbol_ids=symbols, as_of=day, observed_at=fiscal_observed
                    ),
                ]
            )
            if empty_targets:
                empty_roe_evidence = {
                    "source": "tushare",
                    "observed_day": str(day),
                    "observed_at": fiscal_observed.isoformat(),
                    "next_probe_day": str(day + timedelta(days=empty_roe_ttl_days)),
                    "ttl_days": empty_roe_ttl_days,
                    "entries": [
                        {"instrument_id": symbols[sym], "period": str(period_date)}
                        for sym, period_date in empty_targets
                    ],
                }
        if bootstrap_symbols:
            log.info(
                "Annual ROE bootstrap day=%s candidates=%d skipped_cached=%d probed=%d "
                "empty=%d refresh=%s",
                day,
                len(all_bootstrap_targets),
                skipped_empty_roe_count,
                len(bootstrap_targets),
                len(empty_roe_evidence["entries"]) if empty_roe_evidence else 0,
                refresh_empty_roe,
            )
        phase = "ricequant_capture_preflight"
        risk = (
            collect_risk(ricequant, paths, day, options, metadata, reuse_raw=True)
            if reuse_raw is not None
            else collect_risk(ricequant, paths, day, options, metadata)
        )
        if not set(risk["security_ids"]) <= set(symbols.values()):
            raise ValueError("Risk universe contains stocks outside the source target-day universe")
        for table, frame in frames.items():
            output = artifact / "canonical" / (table + ".parquet")
            output.parent.mkdir(exist_ok=True)
            write_frame(output, frame)
        files = {
            p.relative_to(artifact).as_posix(): file_hash(p)
            for p in (artifact / "canonical").glob("*.parquet")
        }
        raw_files = {
            p.relative_to(paths.root).as_posix(): file_hash(p)
            for p in paths.root.rglob("*")
            if p.is_file() and ".tmp-" not in p.name and not p.name.endswith(".lock")
        }
        options_dict = asdict(options)
        evidence = {
            "protocol": "diagnosis-daily-v1",
            "day": str(day),
            "history_start": str(start),
            "observed_at": str(observed),
            "importer_version": version,
            "previous_version": previous["data_version_id"],
            "owners": owners,
            "baseline": before,
            "baseline_ids": ids,
            "security_ids": risk["security_ids"],
            "industry_missing_ids": sorted(
                set(symbols.values()) - set(frames["classify.instrument_industry"]["instrument_id"])
            ),
            "options": options_dict,
            "risk_observation_id": risk["manifest"]["observation_id"],
            "risk_manifest_hash": digest(risk["manifest"]),
            "quality": risk["quality"],
            "canonical_files": files,
            "raw_files": raw_files,
            "raw_root": str(paths.root.resolve()),
            **({"replay_bundle": replay_meta} if replay_meta is not None else {}),
            **({"replay_universe": universe_meta} if universe_meta is not None else {}),
            **(
                {"annual_roe_empty_observations": empty_roe_evidence}
                if empty_roe_evidence is not None
                else {}
            ),
            **attempt_metadata,
        }
        evidence["artifact_hash"] = digest(evidence)
        evidence["version_id"] = _version_id(day, evidence["artifact_hash"])
        write_json(artifact / "prepared.json", evidence)
        write_json(
            artifact / "status.json",
            {
                "phase": "A",
                "status": "ready",
                "day": day,
                "version_id": evidence["version_id"],
                **attempt_metadata,
            },
        )
        return evidence
    except Exception as exc:
        write_json(
            artifact / "status.json",
            {
                "phase": "A",
                "stage": phase,
                "status": "failed",
                "day": day,
                "reason": str(exc),
                "error_type": type(exc).__name__,
                **attempt_metadata,
            },
        )
        raise


def _load(artifact: Path) -> tuple[dict, dict[str, pl.DataFrame], RawPaths, RiskOptions]:
    data = json.loads((artifact / "prepared.json").read_text())
    if (
        digest({k: v for k, v in data.items() if k not in {"artifact_hash", "version_id"}})
        != data["artifact_hash"]
    ):
        raise ValueError("Prepared artifact identity changed")
    day = date.fromisoformat(data["day"])
    if data["version_id"] != _version_id(day, data["artifact_hash"]):
        raise ValueError("Prepared version ID does not match the artifact")
    if data.get("replay_universe") is not None:
        if data.get("replay_bundle") is not None:
            raise ValueError("Conflicting frozen replay modes")
        verify_replay_universe_files(artifact, data["replay_universe"], day)
    get_importer_version(require_clean=True)
    paths = RawPaths(data["raw_root"])
    frames = {}
    for name, expected in data["canonical_files"].items():
        path = artifact / name
        if not path.resolve().is_relative_to(artifact.resolve()) or file_hash(path) != expected:
            raise ValueError("Canonical artifact checksum mismatch")
        frames[path.stem] = pl.read_parquet(path)
    for name, expected in data["raw_files"].items():
        path = paths.root / name
        if not path.resolve().is_relative_to(paths.root.resolve()) or file_hash(path) != expected:
            raise ValueError("Raw artifact checksum mismatch")
    if data.get("replay_bundle") is not None:
        verify_frozen_replay_files(artifact, data["replay_bundle"])
    opts = data["options"]
    opts["start_date"] = date.fromisoformat(opts["start_date"])
    opts["end_date"] = date.fromisoformat(opts["end_date"])
    opts["order_book_ids"] = tuple(opts["order_book_ids"])
    return data, frames, paths, RiskOptions(**opts)


def _upsert_changed(
    conn: psycopg.Connection,
    contract: TableContract,
    frame: pl.DataFrame,
    *,
    ignore: tuple[str, ...] = (),
) -> int:
    """COPY临时表再仅更新实质变化；不刷新无变化行的观察时间。"""
    if frame.is_empty():
        return 0
    columns = contract.columns
    updates = [c for c in columns if c not in contract.conflict_keys]
    compared = [c for c in updates if c not in ignore]
    stage = sql.Identifier("daily_" + contract.table)
    table = sql.Identifier(contract.schema, contract.table)
    cols = sql.SQL(",").join(map(sql.Identifier, columns))
    conn.execute(
        sql.SQL("CREATE TEMP TABLE {} (LIKE {} INCLUDING DEFAULTS) ON COMMIT DROP").format(
            stage, table
        )
    )
    with conn.cursor() as cur:
        with cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(stage, cols)) as cp:
            types = contract.pg_types_for(columns)
            if types:
                cp.set_types(types)
            for row in frame.select(columns).iter_rows():
                cp.write_row(row)
        tail = sql.SQL("DO NOTHING")
        if updates:
            tail = sql.SQL("DO UPDATE SET {} WHERE ROW({}) IS DISTINCT FROM ROW({})").format(
                sql.SQL(",").join(
                    sql.SQL("{}=EXCLUDED.{}").format(sql.Identifier(c), sql.Identifier(c))
                    for c in updates
                ),
                sql.SQL(",").join(sql.Identifier("target", c) for c in compared),
                sql.SQL(",").join(sql.Identifier("excluded", c) for c in compared),
            )
        cur.execute(
            sql.SQL("INSERT INTO {} AS target ({}) SELECT {} FROM {} ON CONFLICT ({}) {}").format(
                table,
                cols,
                cols,
                stage,
                sql.SQL(",").join(map(sql.Identifier, contract.conflict_keys)),
                tail,
            )
        )
        count = cur.rowcount
        cur.execute(sql.SQL("DROP TABLE {}").format(stage))
    return count


async def _apply(
    conn: psycopg.Connection,
    data: dict,
    frames: dict[str, pl.DataFrame],
    paths: RawPaths,
    options: RiskOptions,
    *,
    artifact: Path | None = None,
    fail_after: str | None = None,
) -> dict:
    c = publication_connection(conn)
    day = date.fromisoformat(data["day"])
    start = date.fromisoformat(data["history_start"])
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("Phase B requires one outer transaction")
    conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    conn.execute("SET LOCAL lock_timeout='10s'")
    conn.execute("SET LOCAL statement_timeout='180s'")
    conn.execute("SET LOCAL timezone='Asia/Shanghai'")
    lock_started = perf_counter()
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (BARRIER_KEY,))
    conn.execute(
        "LOCK TABLE ops.table_ownership,meta.instruments,meta.symbol_map IN "
        "SHARE ROW EXCLUSIVE MODE"
    )
    locked = perf_counter()
    universe = data.get("replay_universe")
    bundle = data.get("replay_bundle")
    frozen = universe if universe is not None else bundle
    old = _row(
        conn,
        """SELECT diag.publication_is_valid(p.data_version_id) AS valid,
                  m.dividend_batch_sha256,m.delisting_raw_sha256,m.delisting_receipt_sha256,
                  (p.as_of_date,v.available_options->'replay'->>'version',
                   r.evidence->>'artifact_hash') IS DISTINCT FROM (%s::date,%s::text,%s::text)
                    AS evidence_mismatch
           FROM diag.data_publication p JOIN diag.data_version v USING(data_version_id)
           LEFT JOIN diag.replay_universe_manifest m USING(data_version_id)
           LEFT JOIN diag.data_version_component c ON c.data_version_id=p.data_version_id
             AND c.dataset_key='meta.instruments'
           LEFT JOIN ops.diag_input_receipt r ON r.receipt_id=c.basic_receipt_id
           WHERE p.data_version_id=%s""",
        (
            day,
            frozen.get("version") if frozen else None,
            data.get("artifact_hash"),
            data["version_id"],
        ),
    )
    if old:
        if old.get("evidence_mismatch") or (
            universe is not None and any(old[key] != universe[key] for key in MANIFEST_DIGESTS)
        ):
            raise ValueError("Existing publication does not match frozen replay evidence")
        result = {"version_id": data["version_id"], "replay": True, "business_rows_written": 0}
        if artifact is not None and frozen is not None:
            audit = artifact / "replay" / "delisting_audit.json"
            if not audit.exists():
                if universe is None:
                    result["delisting_audit"] = rebuild_delisting_audit(
                        conn, artifact / frozen["delisting"]["file"]
                    )
                else:
                    with frozen_replay(artifact, universe, day) as files:
                        result["delisting_audit"] = rebuild_delisting_audit(
                            conn, files["delistings"]
                        )
        if not old["valid"]:
            if "delisting_audit" not in result:
                raise ValueError("Existing daily publication is invalid; prepare a new observation")
            result["status"] = "audit_recovered"
        return result
    if get_importer_version(require_clean=True) != data["importer_version"]:
        raise ValueError("Importer changed since phase A; prepare a new artifact before writing")
    current = latest_publication(conn)
    if current["data_version_id"] != data["previous_version"] or not current["valid"]:
        raise ValueError("Publication changed since phase A")
    if universe is not None and (
        latest_replay_version(conn) != universe["previous_replay_version"]
        or replay_universe(conn, day, frames) != universe["identities"]
    ):
        raise ValueError("Replay baseline changed since phase A")
    if fingerprints(conn, data["baseline_ids"], start, day) != data["baseline"]:
        raise ValueError("Canonical inputs changed since phase A")
    if (
        dict(conn.execute("SELECT target,provider FROM ops.table_ownership").fetchall())
        != data["owners"]
    ):
        raise ValueError("Input ownership changed since phase A")
    master = frames["meta.instruments"]
    existing_ids = {
        r[0] for r in conn.execute("SELECT instrument_id FROM meta.instruments").fetchall()
    }
    new_ids = set(master["instrument_id"]) - existing_ids
    if new_ids:
        maximum = conn.execute(
            "SELECT greatest(coalesce(max(instrument_id),0), (SELECT last_value "
            "FROM meta.instruments_instrument_id_seq)) FROM meta.instruments"
        ).fetchone()
        if maximum is None or sorted(new_ids) != list(
            range(maximum[0] + 1, maximum[0] + 1 + len(new_ids))
        ):
            raise ValueError("New stock identity allocation changed since phase A")
    # 新建 TimescaleDB chunk 时启用诊断保护触发器。
    conn.execute("SELECT set_config('timescaledb.enable_event_triggers', 'on', true)")
    owner = OwnershipManager(conn)
    for table in _CONTRACTS:
        owner.check(table, "tushare")
        if table != "meta.symbol_map" and data["owners"].get(table) is None:
            owner.claim(table, "tushare")
    written = 0
    master_contract = TableContract(
        schema="meta",
        table="instruments",
        columns=("instrument_id", *contracts.INSTRUMENTS.columns),
        conflict_keys=contracts.INSTRUMENTS.conflict_keys,
    )
    written += _upsert_changed(conn, master_contract, master)
    for table in (
        "meta.symbol_map",
        "meta.trading_calendar",
        "market.adj_factor_ts",
        "market.stock_suspend_event",
        "market.stock_suspend_coverage",
        "market.stock_bar_1d",
        "fundamental.valuation_1d",
        "classify.instrument_category",
    ):
        if table == "market.stock_suspend_event":
            # 源空响应也可撤销旧事件；只替换这批沪深股票的目标日事件。
            conn.execute(
                (
                    "DELETE FROM market.stock_suspend_event WHERE source='tushare' AND "
                    "trading_day=%s AND instrument_id=ANY(%s)"
                ),
                (day, data["baseline_ids"]),
            )
        written += _upsert_changed(conn, _CONTRACTS[table], frames[table], ignore=("available_at",))
    audit_file = paths.dataset_dir("tushare", "daily_capture") / "audits.json"
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO ops.data_quality_check(rule,severity,detail) VALUES (%s,%s,%s)",
            json.loads(audit_file.read_text()),
        )
    await write_industry_snapshot(
        c,
        IndustrySnapshot(
            frames["classify.industry_node"],
            frames["classify.instrument_industry"],
            tuple(data["industry_missing_ids"]),
            frames["industry_closed"],
            day,
        ),
        expected_owners={
            t: data["owners"].get(t)
            for t in ("classify.scheme", "classify.industry_node", "classify.instrument_industry")
        },
    )
    await write_annual_roe(
        c,
        frames["fundamental.indicator_q"],
        expected_owner=data["owners"].get("fundamental.indicator_q"),
    )
    _sync_annual_roe_empty_observations(
        conn,
        frames["fundamental.indicator_q"],
        data.get("annual_roe_empty_observations"),
    )
    replay_manifest: dict[str, Any] | None = None
    delisting_audit = None
    benchmarks_manifest: list[dict[str, Any]] = []
    members = []
    if universe is not None:
        if artifact is None:
            raise ValueError("Missing replay artifact path")
        replay_manifest, benchmarks_manifest, members, delisting_audit = apply_replay_universe(
            conn, artifact, universe, day, frames
        )
        if fail_after == "replay_ownership":
            raise RuntimeError("Injected failure after replay ownership claims")
    elif bundle is not None:
        if artifact is None:
            raise ValueError("Missing replay artifact path")
        replay_manifest, benchmarks_manifest, delist_result = apply_replay_bundle(
            conn, artifact, bundle, day=day
        )
        delisting_audit = delist_result["audit_payload"]
    if not benchmarks_manifest:
        benchmarks_manifest = reverify_existing_benchmarks(
            conn,
            (current.get("available_options") or {}).get("benchmarks"),
            day=day,
        )
    if fail_after == "basics":
        raise RuntimeError("Injected failure after basic writes")
    risk_result = run_risk_ingest(
        conn,
        IngestContext(paths, observation_id=data["risk_observation_id"]),
        options,
        transaction_managed=True,
    )
    if fail_after == "risk":
        raise RuntimeError("Injected failure after risk writes")
    run_id = _model_run_id(options, str(day), data["risk_observation_id"])
    run = _row(
        conn,
        (
            "SELECT r.*,b.receipt_id FROM factor.model_run r JOIN "
            "factor.model_run_binding b USING(run_id) WHERE r.run_id=%s"
        ),
        (run_id,),
    )
    ids = data["security_ids"]
    fp = fingerprints(conn, data["baseline_ids"], start, day)
    components = []
    for table in ENHANCED_BASIC_DATASETS:
        providers = [data["owners"].get(table, "tushare")]
        if table == "meta.symbol_map":
            providers = [
                r[0]
                for r in conn.execute(
                    (
                        "SELECT DISTINCT source FROM meta.symbol_map WHERE "
                        "instrument_id=ANY(%s) ORDER BY source"
                    ),
                    (data["baseline_ids"],),
                ).fetchall()
            ]
        for provider in providers:
            part = f"daily-{day}-{provider}"
            evidence = {
                "kind": "two-phase-daily-v1",
                "artifact_hash": data["artifact_hash"],
                "row_fingerprint": fp[table],
                "source_partition": provider,
                "ownership_evidence": {
                    "provider": data["owners"].get(table),
                    "D012_source_partition": table == "meta.symbol_map",
                },
                "security_hash": security_universe_hash(ids),
                "observed_not_historical_pit": True,
            }
            head = _row(
                conn,
                (
                    "SELECT revision FROM ops.diag_input_head WHERE dataset_key=%s AND "
                    "partition_key=%s"
                ),
                (table, part),
            )
            await accept_input(
                c,
                InputReceipt(
                    table,
                    part,
                    provider,
                    digest(evidence),
                    data["importer_version"],
                    start,
                    day,
                    {"accepted": True},
                    evidence,
                ),
                expected_revision=head["revision"] if head else None,
            )
            components.append(Component(table, part, start, day))
    risk_part = f"daily-{day}-v2"
    head = _row(
        conn,
        (
            "SELECT revision FROM ops.diag_input_head WHERE "
            "dataset_key='factor.risk_bundle' AND partition_key=%s"
        ),
        (risk_part,),
    )
    await accept_risk_input(
        c,
        run_id=run_id,
        receipt_id=run["receipt_id"],
        as_of_date=day,
        partition_key=risk_part,
        expected_revision=head["revision"] if head else None,
    )
    components.append(Component("factor.risk_bundle", risk_part, day, day))
    quality = data.get("quality") or {}
    if quality.get("l4_orth_verified") is not True:
        raise ValueError("L4 orthogonality preflight evidence is required for v4 admission")
    proof = {
        "kind": "two-phase-daily-v1",
        "artifact_hash": data["artifact_hash"],
        "calibrated": bool(options.calibrated),
        "rc_definition": "volatility contribution; sum(RC)=sqrt(annual_variance)",
        "l4_orth_verified": True,
        "l4_min_corr_eigenvalue": quality.get("l4_min_corr_eigenvalue"),
        "l4_max_orth_offdiag": quality.get("l4_max_orth_offdiag"),
        "l4_max_conservation_rel_err": quality.get("l4_max_conservation_rel_err"),
        "l4_torsion_iterations": quality.get("l4_torsion_iterations"),
    }
    admission = await admit_risk_universe(
        c,
        run_id=run_id,
        receipt_id=run["receipt_id"],
        as_of_date=day,
        instrument_ids=ids,
        factor_order_hash=run["factor_order_hash"],
        units_evidence={
            "source_units": options.source_units,
            "evidence": options.units_evidence,
            "stored_variance": "pct2_annual",
        },
        evidence=proof,
        metrics=METRICS,
        contract_version=CONTRACT,
    )
    scope = {
        "scope_type": "security_universe",
        "as_of": str(day),
        "model": "v2",
        "run_id": str(run_id),
        "receipt_id": str(run["receipt_id"]),
        "metrics": METRICS,
        "security_ids": ids,
        "security_hash": security_universe_hash(ids),
        "universe_admission_id": str(admission),
        "calibrated": bool(options.calibrated),
    }

    async def seal(conn: DictConnection) -> None:
        assert replay_manifest is not None and universe is not None
        await seal_replay_universe(
            conn,
            data["version_id"],
            replay_manifest,
            universe,
            members,
            benchmarks_manifest,
            fail_after=fail_after,
        )

    next_available: dict[str, Any] = {
        "publication_scope": scope,
        "industry_schemes": (current.get("available_options") or {}).get("industry_schemes")
        or ["sw2021"],
    }
    if benchmarks_manifest:
        next_available["benchmarks"] = benchmarks_manifest
    if replay_manifest is not None:
        next_available["replay"] = replay_manifest
    await publish_version(
        c,
        version_id=data["version_id"],
        as_of_date=day,
        components=components,
        available_options=next_available,
        contract_version=CONTRACT,
        after_publish=seal if universe is not None else None,
    )
    verify_started = perf_counter()
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
    if not _row(conn, "SELECT diag.publication_is_valid(%s) AS valid", (data["version_id"],))[
        "valid"
    ]:
        raise ValueError("Final publication failed validity check")
    if universe is not None:
        log.info(
            "Replay publication verified day=%s members=%d lock_wait_s=%.3f "
            "write_s=%.3f seal_check_s=%.3f",
            day,
            len(members),
            locked - lock_started,
            verify_started - locked,
            perf_counter() - verify_started,
        )
    if fail_after == "publication":
        raise RuntimeError("Injected failure after publication")
    if new_ids:
        conn.execute(
            "SELECT "
            "setval(pg_get_serial_sequence('meta.instruments','instrument_id'), "
            "greatest((SELECT max(instrument_id) FROM meta.instruments), (SELECT "
            "last_value FROM meta.instruments_instrument_id_seq)))"
        )
    return {
        "version_id": data["version_id"],
        "day": str(day),
        "replay": False,
        "base_upsert_rows": written,
        "risk_rows_written": risk_result.rows_written,
        "security_count": len(ids),
        "run_id": str(run_id),
        "receipt_id": str(run["receipt_id"]),
        "fingerprints": fp,
        **({"delisting_audit": delisting_audit} if delisting_audit is not None else {}),
    }


def apply(pg: PgConfig, artifact: Path, *, fail_after: str | None = None) -> dict:
    """阶段B没有供应商请求；成功在外层退出时一次提交，失败整笔回滚。"""
    attempt_metadata = {}
    try:
        data, frames, paths, options = _load(artifact)
        if data.get("archived_attempt"):
            attempt_metadata["archived_attempt"] = data["archived_attempt"]
        with connect(pg) as conn, conn.transaction():
            result = asyncio.run(
                _apply(
                    conn,
                    data,
                    frames,
                    paths,
                    options,
                    artifact=artifact,
                    fail_after=fail_after,
                )
            )
        attempt_metadata["database_committed"] = True
        delisting_audit = result.pop("delisting_audit", None)
        if delisting_audit is not None:
            audit = artifact / "replay" / "delisting_audit.json"
            audit.parent.mkdir(exist_ok=True)
            with TemporaryDirectory(dir=audit.parent) as directory:
                staged = Path(directory) / audit.name
                write_delisting_audit(staged, delisting_audit)
                try:
                    os.link(staged, audit)
                except FileExistsError:
                    result.pop("status", None)
                else:
                    if result["replay"]:
                        result["status"] = "audit_recovered"
            if result["replay"]:
                if result.get("status"):
                    write_json(artifact / "status.json", {"phase": "B", **result})
                return result
        with connect(pg) as conn, conn.transaction():
            if not _row(
                conn, "SELECT diag.publication_is_valid(%s) AS valid", (result["version_id"],)
            )["valid"]:
                raise ValueError("Publication invalidated after commit; inspect external writes")
        attempt_metadata.pop("database_committed", None)
        result.update(attempt_metadata)
        write_json(artifact / "status.json", {"phase": "B", "status": "published", **result})
        return result
    except Exception as exc:
        write_json(
            artifact / "status.json",
            {
                "phase": "B",
                "status": "failed",
                "reason": str(exc),
                "error_type": type(exc).__name__,
                **attempt_metadata,
            },
        )
        raise
