"""诊断提交、输入解析、计算参数解析、A 区取数计算及固定终态存储。

网页 DTO 与报告由 diagnosis_presentation 组装；公式在 gr_api.diagnosis_calc（D-021）。
计算缓存不携带请求覆盖率、方案名称或报告画像（D-018）。快照单独固化业务终态。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from gr_api.diagnosis_calc.exposure import (
    CalcHolding,
    IndustryAssignment,
    Valuation,
    compute_exposure,
)
from gr_api.diagnosis_calc.history import (
    BenchmarkSensitivity,
    DailyObservation,
    benchmark_sensitivity,
    correlation_view,
    daily_returns,
    historical_volatility,
    trading_status,
)
from gr_api.diagnosis_calc.metrics import degraded, has_value, ok, unavailable
from gr_api.diagnosis_calc.model_risk import (
    ModelRiskResult,
    RiskModelInputs,
    compute_model_risk,
)
from gr_api.diagnosis_calc.replay import ReplayResult
from gr_api.diagnosis_calc.replay_section import BenchmarkSeries, history_section
from gr_api.diagnosis_calc.sections import risk_section, structure_section
from gr_api.diagnosis_calc.weights import (
    WEIGHT_UNITS,
    InputRow,
    NoCalculableHoldingsError,
    normalize_plan,
)
from gr_api.errors import BadRequest, Conflict, Forbidden, NotFound
from gr_api.pagination import PageParams, make_pagination
from gr_api.schemas.diagnosis import (
    CalculationOptions,
    OptionWindow,
    PortfolioPlan,
    RecomputeRequest,
    SnapshotRequest,
)
from gr_api.schemas.diagnosis_response import (
    CalculationPayload,
    DiagnosisResult,
    PublicationStatus,
    ResolvedCalculationOptions,
)
from gr_api.services import (
    diagnosis_presentation as presentation,
    diagnosis_publication as publication,
    diagnosis_scope,
)
from gr_api.services.diagnosis_benchmark import (
    BenchmarkCacheKey,
    VerifiedBenchmark,
    fetch_benchmark_returns,
    read_benchmark,
)
from gr_api.services.diagnosis_replay import (
    REPLAY_DATASETS,
    REPLAY_V2,
    first_common_open,
    replay_evidence,
    replay_snapshot,
)
from gr_api.services.pick_symbols import parse_symbol
from gr_data.common.replay_evidence import RQ_COVERAGE_START
from gr_data.diagnostic_publication import normalize_industry_schemes
from pydantic import TypeAdapter, ValidationError


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, MutableMapping

    from gr_api.diagnosis_calc.model_risk import Matrix
    from gr_data.db import DictConnection


logger = logging.getLogger(__name__)


#: ``diag.diagnosis_run.payload`` 的结构版本。payload 是 CalculationPayload 同形 JSON，
#: 缓存字段增删必须同步 +1；它也进入 calculation_hash，旧结构不会被新代码复用。
PAYLOAD_SCHEMA_VERSION = "7.6"

#: 进程时区不能决定业务日期；数据库连接虽钉住了会话时区，却不会改变 Python 进程时区。
PLATFORM_TZ = ZoneInfo("Asia/Shanghai")

#: 交易日历统一用上交所（一期只支持沪深，两所交易日一致）。
CALENDAR_EXCHANGE = "XSHG"

#: PA-01：一期只诊断沪深 A 股个股。
SUPPORTED_EXCHANGES = frozenset({"XSHG", "XSHE"})

#: 股票日线、复权因子与停复牌的唯一写入方（D-012 单表单一来源）。
MARKET_SOURCE = "tushare"

#: 米筐 v2 已验收市场因子与 16 个风格因子代码（与 057 迁移门禁严格对齐）。
V2_MARKET_FACTOR = "comovement"
V2_STYLE_FACTORS = frozenset(
    {
        "beta",
        "book_to_price",
        "dividend_yield",
        "earnings_quality",
        "earnings_variability",
        "earnings_yield",
        "growth",
        "investment_quality",
        "leverage",
        "liquidity",
        "longterm_reversal",
        "mid_cap",
        "momentum",
        "profitability",
        "residual_volatility",
        "size",
    }
)

SECTION_REASONS: dict[str, str] = {
    "section_c": "组合回放与历史指标尚未开放：分红送转、退市终止价值与全收益基准数据尚未接入。",
    "stress_scenarios": "压力测试不在一期开放范围内。",
}


class BaseDataVersionUnavailableError(Conflict):
    """原快照的数据版本不可取得，拒绝重算（PA-14、PA-15 I7）。"""

    error_code = "BASE_DATA_VERSION_UNAVAILABLE"


def _issue_error(message: str, path: str, *, code: str = "invalid_input") -> BadRequest:
    """业务校验也携带原始输入位置，页面无需解析错误文案。"""
    error = BadRequest(message, http_status=422)
    error.issues = [{"path": path, "code": code, "message": message}]
    return error


def _feature_not_available(message: str, path: str) -> BadRequest:
    return _issue_error(message, path, code="feature_not_available")


# ===========================================================================
# canonical JSON 与计算缓存键（§7.8）
# ===========================================================================


def _canonical_json(payload: Any) -> str:
    """规范化 JSON：固定键序、无多余空白、非 ASCII 不转义。

    不要改成裸字符串拼接：拼接没有转义规则，``["a,b"]`` 与 ``["a","b"]`` 会拼出
    同一个串，两个不同的组合于是共用一份缓存。
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _calculation_hash(
    *,
    weight_mode: str,
    quantized: dict[int, int],
    resolved_as_of_date: date,
    spec_version: str,
    data_fingerprint: str,
    resolved_options: dict[str, Any],
    full_input_scope_hash: str | None = None,
    publication_active: bool = False,
) -> str:
    """单个 plan 的计算缓存键，跨用户共享（T17）。

    plan_id、label、plan_index、intent不参与。持仓按instrument_id升序、采用整数份额。
    完整组合风险还依赖原分母/未知项范围hash，防止不完整组合污染成功缓存。
    """
    return _sha256(
        _canonical_json(
            {
                "payload_schema_version": PAYLOAD_SCHEMA_VERSION,
                "publication_active": publication_active,
                **(
                    {"full_input_scope_hash": full_input_scope_hash}
                    if full_input_scope_hash is not None
                    else {}
                ),
                "weight_mode": weight_mode,
                "resolved_holdings": [
                    {"instrument_id": iid, "weight_units": quantized[iid]}
                    for iid in sorted(quantized)
                ],
                "resolved_as_of_date": resolved_as_of_date.isoformat(),
                "spec_version": spec_version,
                "data_fingerprint": data_fingerprint,
                "resolved_options": resolved_options,
            }
        )
    )


# ===========================================================================
# 口径版本、数据版本与诊断日期
# ===========================================================================


async def get_active_spec_version(
    db: DictConnection, spec_version: str | None = None
) -> dict[str, Any]:
    """取指定口径版本；``spec_version`` 为空时取当前生效版本。"""
    async with db.cursor() as cur:
        if spec_version:
            await cur.execute(
                "SELECT * FROM diag.spec_version WHERE spec_version = %s",
                (spec_version,),
            )
        else:
            await cur.execute("SELECT * FROM diag.spec_version WHERE is_active LIMIT 1")
        row = await cur.fetchone()
    if row is None:
        if spec_version:
            raise _issue_error("spec_version not found", "/spec_version")
        raise BadRequest("no active diagnosis spec_version", http_status=503)
    return row


async def list_spec_versions(db: DictConnection) -> list[dict[str, Any]]:
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT spec_version, factor_model, factor_model_version, params,
                   effective_from, effective_to, is_active
            FROM diag.spec_version
            ORDER BY effective_from DESC, spec_version DESC
            """
        )
        return list(await cur.fetchall())


async def get_data_version(db: DictConnection) -> dict[str, Any]:
    """取最新的数据快照版本，其 id 即 ``data_fingerprint``。

    .. warning::
       版本应由 gr-data 在导入并通过质量检查后发布（D-022 2b），该流程尚未落地；
       数据重新导入后 fingerprint 不会自动推进，旧结果仍会被复用。
    """
    if publication.enabled.get():
        return await publication.require_publication(db)
    async with db.cursor() as cur:
        await cur.execute("SELECT * FROM diag.data_version ORDER BY snapshot_at DESC LIMIT 1")
        row = await cur.fetchone()
    if row is None:
        raise BadRequest("no diag.data_version row has been published", http_status=503)
    return row


async def _get_data_version_by_id(db: DictConnection, data_version_id: str) -> dict[str, Any]:
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT * FROM diag.data_version WHERE data_version_id = %s", (data_version_id,)
        )
        row = await cur.fetchone()
    if row is None:
        raise BaseDataVersionUnavailableError("base data version is no longer available")
    return row


def _today() -> date:
    return datetime.now(PLATFORM_TZ).date()


async def _trading_day_on_or_before(db: DictConnection, day: date) -> date | None:
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT trading_day FROM meta.trading_calendar
            WHERE exchange = %s AND is_open AND trading_day <= %s
            ORDER BY trading_day DESC LIMIT 1
            """,
            (CALENDAR_EXCHANGE, day),
        )
        row = await cur.fetchone()
    return None if row is None else row["trading_day"]


async def _trading_day_on_or_after(db: DictConnection, day: date) -> date | None:
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT trading_day FROM meta.trading_calendar
            WHERE exchange = %s AND is_open AND trading_day >= %s
            ORDER BY trading_day LIMIT 1
            """,
            (CALENDAR_EXCHANGE, day),
        )
        row = await cur.fetchone()
    return None if row is None else row["trading_day"]


async def _nth_trading_day_back(db: DictConnection, end: date, n: int) -> date:
    """``end`` 起向前第 ``n`` 个交易日（含 end）；日历不足时取最早可得日。"""
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT trading_day FROM meta.trading_calendar
            WHERE exchange = %s AND is_open AND trading_day <= %s
            ORDER BY trading_day DESC LIMIT %s
            """,
            (CALENDAR_EXCHANGE, end, n),
        )
        rows = list(await cur.fetchall())
    return rows[-1]["trading_day"] if rows else end


async def _open_trading_days(db: DictConnection, start: date, end: date) -> list[date]:
    """返回闭区间 ``[start, end]`` 内经核验的交易所开市日升序列表。"""
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT trading_day FROM meta.trading_calendar
            WHERE exchange = %s AND is_open AND trading_day BETWEEN %s AND %s
            ORDER BY trading_day
            """,
            (CALENDAR_EXCHANGE, start, end),
        )
        return [row["trading_day"] for row in await cur.fetchall()]


async def _resolve_as_of_date(
    db: DictConnection, requested: date | None, data_version: dict[str, Any]
) -> date:
    """PA-14：一期只诊断最新已发布且通过检查的数据日期。

    显式日期晚于最新发布日（如当日数据尚未发布）时向前取最新发布日并回显；
    早于最新发布日返回 422（历史诊断未开放）；未来日期返回 422。
    """
    today = _today()
    if requested is not None and requested > today:
        raise _issue_error("as_of_date must not be in the future", "/as_of_date")
    published = (
        data_version.get("as_of_date") or data_version["snapshot_at"].astimezone(PLATFORM_TZ).date()
    )
    latest = await _trading_day_on_or_before(db, min(published, today))
    if latest is None:
        # 日历没覆盖到发布日。不静默回退到自然日，否则后续按交易日过滤的查询会查空。
        raise BadRequest("no trading day on or before the published data date", http_status=503)
    if requested is None:
        return latest
    resolved = await _trading_day_on_or_before(db, requested)
    if resolved is None:
        raise _issue_error(f"no trading day on or before {requested}", "/as_of_date")
    if resolved < latest:
        raise _feature_not_available(
            f"historical diagnosis is not available; latest diagnosable date is {latest}",
            "/as_of_date",
        )
    return latest


# ===========================================================================
# 计算参数解析（§7.2 第 8 步）
# ===========================================================================


OPTION_GROUPS: dict[str, tuple[str, ...]] = {
    "industry_scheme": ("industry_scheme", "industry_scheme_version"),
    "benchmark": ("benchmark_instrument_id", "benchmark_version"),
    "correlation_window": ("correlation_window",),
    "beta_window": ("beta_window",),
    "replay_start": ("replay_start",),
    "stats_window": ("stats_window",),
}


async def _resolve_window(
    db: DictConnection, window: OptionWindow, *, as_of: date, path: str
) -> dict[str, str]:
    """把请求区间解析到交易日；不向区间外扩展，样本不足留给指标判定不可用。"""
    if window.end > as_of:
        raise _issue_error("window end must not be after the diagnosis date", f"{path}/end")
    start = await _trading_day_on_or_after(db, window.start)
    end = await _trading_day_on_or_before(db, window.end)
    if start is None or end is None or start >= end:
        raise _issue_error("window must contain at least two trading days", path)
    return {"start": start.isoformat(), "end": end.isoformat()}


async def _default_window(db: DictConnection, *, as_of: date, days: int) -> dict[str, str]:
    """默认最近 ``days`` 个交易日收益观测；区间前一个交易日的价格计算时另取。"""
    start = await _nth_trading_day_back(db, as_of, days)
    if start >= as_of:
        raise BadRequest("trading calendar does not cover a default window", http_status=503)
    return {"start": start.isoformat(), "end": as_of.isoformat()}


async def _resolve_options(
    db: DictConnection,
    *,
    requested: CalculationOptions,
    params: dict[str, Any],
    available: dict[str, Any],
    as_of: date,
    base: dict[str, Any] | None = None,
    reset: frozenset[str] = frozenset(),
    plans: list[PlanInput] | None = None,
) -> dict[str, Any]:
    """返回 ResolvedCalculationOptions 同形字典。

    新提交：未给出的项取口径默认值。重算：未给出且不在 ``reset`` 中的项沿用 ``base``。
    显式选择不可用的选项返回 422；默认项不可用时写 None，相关指标不可用（PA-05、PA-11）。
    """
    resolved: dict[str, Any] = {}

    def keep(field: str) -> bool:
        return base is not None and field not in reset and getattr(requested, field) is None

    for field, keys in OPTION_GROUPS.items():
        if keep(field):
            assert base is not None
            resolved.update({k: base[k] for k in keys})

    schemes = {
        s["code"]: s for s in normalize_industry_schemes(available.get("industry_schemes", []))
    }
    if "industry_scheme" not in resolved:
        if requested.industry_scheme is not None:
            chosen = schemes.get(requested.industry_scheme)
            if chosen is None:
                raise _issue_error(
                    "industry_scheme is not validated in the current data version",
                    "/options/industry_scheme",
                    code="option_unavailable",
                )
        else:
            chosen = schemes.get(str(params.get("industry_scheme") or ""))
        resolved["industry_scheme"] = None if chosen is None else chosen["code"]
        resolved["industry_scheme_version"] = None if chosen is None else chosen.get("version")

    benchmarks = list(available.get("benchmarks", []))
    if "benchmark_instrument_id" not in resolved:
        if requested.benchmark is not None:
            try:
                wanted = parse_symbol(requested.benchmark).symbol_full
            except ValueError:
                wanted = requested.benchmark.strip().upper()
            match = next((b for b in benchmarks if b.get("symbol") == wanted), None)
            if match is None:
                raise _issue_error(
                    "benchmark is not a validated total-return benchmark",
                    "/options/benchmark",
                    code="option_unavailable",
                )
        else:
            default_id = params.get("benchmark_instrument_id")
            match = next(
                (
                    b
                    for b in benchmarks
                    if (
                        b.get("instrument_id") == default_id
                        if default_id is not None
                        else b.get("symbol") == "H00300.CSI"
                    )
                ),
                None,
            )
        resolved["benchmark_instrument_id"] = None if match is None else int(match["instrument_id"])
        resolved["benchmark_version"] = None if match is None else match.get("version")

    for field, days in (
        (
            "correlation_window",
            int(
                (params.get("cov_method_params") or {}).get("historical", {}).get("lookback_days")
                or params.get("history_lookback_days")
                or 252
            ),
        ),
        ("beta_window", int(params.get("beta_lookback_days") or 252)),
    ):
        if field in resolved:
            continue
        window = getattr(requested, field)
        resolved[field] = (
            await _resolve_window(db, window, as_of=as_of, path=f"/options/{field}")
            if window is not None
            else await _default_window(db, as_of=as_of, days=days)
        )

    replay = available.get("replay") or {}
    replay_through = None
    if replay.get("version") == "pa12-local-v1":
        try:
            replay_through = date.fromisoformat(replay["through_date"])
            hashes = replay["dividend_sha256"]
            delist_dates = replay["delist_dates"]
            signatures = replay["dividend_signatures"]
            if (
                not isinstance(hashes, dict)
                or not hashes
                or not isinstance(delist_dates, dict)
                or delist_dates.keys() != hashes.keys()
                or not isinstance(signatures, dict)
                or signatures.keys() != hashes.keys()
                or any(
                    not isinstance(v, list) or len(v) != 2 or type(v[0]) is not int or v[0] < 0
                    for v in signatures.values()
                )
                or not all(
                    isinstance(value, str)
                    and len(value) == 64
                    and all(c in "0123456789abcdef" for c in value)
                    for value in [
                        replay["delisting_sha256"],
                        *hashes.values(),
                        *(v[1] for v in signatures.values()),
                    ]
                )
            ):
                raise ValueError("Invalid replay observation manifest")
            for stamp in delist_dates.values():
                if stamp is not None and date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError("Invalid delisting date")
        except (KeyError, ValueError, TypeError) as exc:
            raise BadRequest("invalid portfolio replay publication", http_status=503) from exc
    sealed = replay.get("version") == REPLAY_V2
    if sealed:
        await _validate_replay_starts(db, requested, plans or [])
    if sealed or (replay_through is not None and as_of <= replay_through):
        if "replay_start" not in resolved:
            start_day = requested.replay_start or await _nth_trading_day_back(db, as_of, 253)
            if sealed and requested.replay_start is not None:
                on_open = await first_common_open(db, start_day)
            else:
                on_open = await _trading_day_on_or_before(db, start_day)
            if start_day > as_of or on_open != start_day:
                raise _issue_error(
                    "replay_start must be a trading day on or before as_of", "/options/replay_start"
                )
            resolved["replay_start"] = start_day.isoformat()
        if (
            base
            and resolved["replay_start"] != base.get("replay_start")
            and requested.stats_window is None
        ):
            resolved.pop("stats_window", None)
        if "stats_window" not in resolved:
            if requested.stats_window is not None:
                resolved["stats_window"] = await _resolve_window(
                    db, requested.stats_window, as_of=as_of, path="/options/stats_window"
                )
            elif sealed and resolved["replay_start"] == as_of.isoformat():
                resolved["stats_window"] = None
            else:
                if resolved["replay_start"] >= as_of.isoformat():
                    raise _issue_error(
                        "replay_start must precede as_of so the default statistics window "
                        "spans at least two trading days",
                        "/options/replay_start",
                    )
                resolved["stats_window"] = {
                    "start": resolved["replay_start"],
                    "end": as_of.isoformat(),
                }
        if (
            resolved["stats_window"]
            and resolved["stats_window"]["start"] >= resolved["stats_window"]["end"]
        ):
            raise _issue_error(
                "statistics window must contain at least two trading days",
                "/options/stats_window",
            )
        if (
            resolved["stats_window"]
            and resolved["stats_window"]["start"] < resolved["replay_start"]
        ):
            raise _issue_error(
                "statistics cannot precede portfolio inception", "/options/stats_window"
            )
    else:
        for field in ("replay_start", "stats_window"):
            if field not in resolved:
                if getattr(requested, field) is not None:
                    raise _feature_not_available(
                        "portfolio replay is not available yet", f"/options/{field}"
                    )
                resolved[field] = None

    serialized = ResolvedCalculationOptions.model_validate(resolved).model_dump(mode="json")
    if publication.current.get() is not None:
        windows = [_window(serialized[name]) for name in ("correlation_window", "beta_window")]
        first = min(w[0] for w in windows)
        start = await _trading_day_before(db, first) or first
        await publication.require_coverage(
            db,
            start,
            max(w[1] for w in windows),
            (
                "market.stock_bar_1d",
                "meta.trading_calendar",
                "market.stock_suspend_event",
                "market.stock_suspend_coverage",
            ),
        )
    return serialized


# ===========================================================================
# 代码解析与输入规范化（§7.2 第 1～6 步）
# ===========================================================================


async def _validate_replay_starts(
    db: DictConnection, requested: CalculationOptions, plans: list[PlanInput]
) -> None:
    starts = [
        ("/options/replay_start", requested.replay_start),
        (
            "/options/stats_window/start",
            requested.stats_window.start if requested.stats_window else None,
        ),
    ]
    if all(start is None for _, start in starts):
        return
    ids = sorted({iid for plan in plans for iid, weight in plan.quantized.items() if weight > 0})
    async with db.cursor() as cur:
        await cur.execute(
            """SELECT instrument_id,list_date FROM meta.instruments
               WHERE instrument_id=ANY(%s) AND list_date IS NOT NULL""",
            (ids,),
        )
        rows = await cur.fetchall()
    latest = max((row["list_date"] for row in rows), default=RQ_COVERAGE_START)
    earliest = max(RQ_COVERAGE_START, latest)
    invalid = [(path, start) for path, start in starts if start is not None and start < earliest]
    if not invalid:
        return
    context = publication.current.get()
    first = None
    if context is None:
        first = await first_common_open(db, earliest)
    else:
        async with db.cursor() as cur:
            await cur.execute(
                """WITH ranges AS (
                     SELECT range_agg(daterange(coverage_start,coverage_end,'[]')) AS days
                     FROM diag.data_version_component WHERE data_version_id=%s
                       AND dataset_key=ANY(%s) GROUP BY dataset_key
                   ), common AS (
                     SELECT range_intersect_agg(days) AS days FROM ranges HAVING count(*)=%s
                   )
                   SELECT lower(span) AS start FROM common, unnest(days) span
                   WHERE span @> %s::date""",
                (
                    context.version_id,
                    list(REPLAY_DATASETS),
                    len(REPLAY_DATASETS),
                    context.as_of_date,
                ),
            )
            span = await cur.fetchone()
        if span:
            first = await first_common_open(db, max(earliest, span["start"]))
            if first and first > context.as_of_date:
                first = None
    error = BadRequest("显式起点早于已验证的回放范围。", http_status=422)
    error.issues = []
    for path, start in invalid:
        limited = sorted(row["instrument_id"] for row in rows if row["list_date"] > start)
        error.issues.append(
            dict(
                path=path,
                code="option_unavailable",
                message=f"受限标的 ID {limited}，首个可用共同开市日 {first or '未验证'}。",
            )
        )
    raise error


def _benchmark_binding() -> dict[str, Any]:
    context = publication.current.get()
    if (
        context is not None
        and ((context.version.get("available_options") or {}).get("replay") or {}).get("version")
        == REPLAY_V2
    ):
        return {"data_version_id": context.version_id, "require_binding": True}
    return {}


def _normalized_symbol(raw: str) -> str:
    try:
        return parse_symbol(raw).symbol_full
    except ValueError:
        return raw.strip().upper()


@dataclass(frozen=True)
class SymbolResolution:
    instrument: dict[str, Any] | None  # 一期范围内的已识别标的
    out_of_scope: str | None = None  # 已识别但不在一期范围的原因


async def _resolve_symbols(
    db: DictConnection, symbols: set[str], *, as_of: date
) -> dict[str, SymbolResolution]:
    """规范化代码 → 解析结果。先查当前代码，查不到再查历史别名 ``meta.symbol_map``。

    ``meta.instruments.symbol`` 存带后缀全码，按全码直查不需要交易所码转换；但凡改成按
    ``exchange`` 过滤，必须先经 ``pick_symbols.to_canonical_exchange``，否则整批查不到。
    """
    parsed = sorted(s for s in symbols if _parsable(s))
    candidates: dict[str, list[dict[str, Any]]] = {s: [] for s in parsed}
    if parsed:
        async with db.cursor() as cur:
            await cur.execute(
                """
                SELECT symbol AS lookup, instrument_id, symbol, asset, exchange, name,
                       list_date, delist_date, status
                FROM meta.instruments WHERE symbol = ANY(%s)
                """,
                (parsed,),
            )
            for row in await cur.fetchall():
                candidates[row["lookup"]].append(row)
            missing = [s for s in parsed if not candidates[s]]
            if missing:
                await cur.execute(
                    """
                    SELECT DISTINCT sm.source_symbol AS lookup, i.instrument_id, i.symbol, i.asset,
                           i.exchange, i.name, i.list_date, i.delist_date, i.status
                    FROM meta.symbol_map sm
                    JOIN meta.instruments i ON i.instrument_id = sm.instrument_id
                    WHERE sm.source_symbol = ANY(%s)
                    """,
                    (missing,),
                )
                for row in await cur.fetchall():
                    candidates[row["lookup"]].append(row)

    out: dict[str, SymbolResolution] = {}
    ambiguous: list[str] = []
    for symbol in symbols:
        rows = candidates.get(symbol, [])
        stocks = {r["instrument_id"]: r for r in rows if r["asset"] == "stock"}
        if len(stocks) > 1:
            ambiguous.append(symbol)
            continue
        if not rows:
            out[symbol] = SymbolResolution(instrument=None)
        elif not stocks:
            assets = "、".join(sorted({str(r["asset"]) for r in rows}))
            out[symbol] = SymbolResolution(
                instrument=None, out_of_scope=f"{assets} 不在一期诊断范围（仅支持沪深 A 股个股）"
            )
        else:
            row = next(iter(stocks.values()))
            out[symbol] = SymbolResolution(instrument=row, out_of_scope=_scope_reason(row, as_of))
    if ambiguous:
        raise BadRequest(
            f"ambiguous symbols matched multiple stock instruments: {', '.join(sorted(ambiguous))}",
            http_status=422,
        )
    return out


def _parsable(symbol: str) -> bool:
    try:
        parse_symbol(symbol)
    except ValueError:
        return False
    return True


def _scope_reason(row: dict[str, Any], as_of: date) -> str | None:
    """PA-01、PA-07：北交所、已退市（含退市日不晚于诊断日）不在一期范围。"""
    if row["exchange"] not in SUPPORTED_EXCHANGES:
        return "北交所股票不在一期诊断范围（仅支持沪深 A 股个股）"
    if row["status"] == "delisted" or (
        row["delist_date"] is not None and row["delist_date"] <= as_of
    ):
        return "已退市股票不在一期诊断范围"
    return None


@dataclass
class PlanInput:
    plan_index: int
    plan_id: str
    label: str | None
    requested_holdings: list[dict[str, Any]]
    weight_mode: str
    summary: dict[str, Any]
    quantized: dict[int, int]
    base_replay: ReplayResult | None = None
    base_replay_unavailable: dict[str, Any] | None = None


async def _normalize_request_plans(
    db: DictConnection, plans: list[PortfolioPlan], *, as_of: date
) -> list[PlanInput]:
    """解析全部方案；范围外资产和无可计算持仓的方案使整个请求 422（§7.2 第 2、4 步）。"""
    symbols = {_normalized_symbol(h.symbol) for p in plans for h in p.holdings}
    resolution = await _resolve_symbols(db, symbols, as_of=as_of)

    scope_issues = [
        {
            "path": f"/plans/{p_idx}/holdings/{h_idx}/symbol",
            "code": "unsupported_asset",
            "message": res.out_of_scope,
        }
        for p_idx, plan in enumerate(plans)
        for h_idx, h in enumerate(plan.holdings)
        if (res := resolution.get(_normalized_symbol(h.symbol))) and res.out_of_scope
    ]
    if scope_issues:
        error = BadRequest("unsupported assets must be removed or corrected", http_status=422)
        error.issues = scope_issues
        raise error

    out: list[PlanInput] = []
    for p_idx, plan in enumerate(plans):
        rows = [
            InputRow(
                input_index=h_idx,
                input_symbol=h.symbol,
                input_weight=h.weight,
                normalized_symbol=_normalized_symbol(h.symbol),
                instrument=resolution[_normalized_symbol(h.symbol)].instrument,
            )
            for h_idx, h in enumerate(plan.holdings)
        ]
        try:
            normalized = normalize_plan(rows)
        except NoCalculableHoldingsError:
            raise _issue_error(
                f"plan '{plan.plan_id}': no positive holdings could be resolved",
                f"/plans/{p_idx}/holdings",
            ) from None
        out.append(
            PlanInput(
                plan_index=p_idx,
                plan_id=plan.plan_id,
                label=plan.label,
                requested_holdings=[h.model_dump(mode="json") for h in plan.holdings],
                weight_mode=normalized.weight_mode,
                summary=normalized.summary,
                quantized=normalized.quantized,
            )
        )
    return out


def _resolve_intent(requested: str | None, plans: list[PlanInput]) -> str:
    """解析诊断意图；调仓比较按归一化后的正权重标的集合严格校验意图。"""
    if requested in ("rebalance_amount", "rebalance_holding"):
        if len(plans) != 2:
            raise _issue_error(f"{requested} requires exactly two plans", "/plans")
        if plans[0].summary["unresolved_weight"] > 0 or plans[1].summary["unresolved_weight"] > 0:
            raise _issue_error(
                f"{requested} cannot determine holding sets when unresolved symbols exist",
                "/intent",
            )
        before_ids = {int(h["instrument_id"]) for h in plans[0].summary["calculation_holdings"]}
        after_ids = {int(h["instrument_id"]) for h in plans[1].summary["calculation_holdings"]}
        if not before_ids or not after_ids:
            raise _issue_error(
                f"{requested} requires resolved positive-weight holdings in both plans",
                "/intent",
            )
        if requested == "rebalance_amount" and before_ids != after_ids:
            raise _issue_error(
                "rebalance_amount requires identical positive-weight holding sets",
                "/intent",
            )
        if requested == "rebalance_holding" and before_ids == after_ids:
            raise _issue_error(
                "rebalance_holding requires different positive-weight holding sets",
                "/intent",
            )
        return requested
    if len(plans) > 1:
        return "multi_portfolio"
    summary = plans[0].summary
    single = len(summary["calculation_holdings"]) == 1 and summary["unresolved_weight"] == 0
    if requested == "single_instrument" and not single:
        raise _issue_error(
            "single_instrument requires exactly one resolved positive holding", "/intent"
        )
    if requested == "single_portfolio":
        return "single_portfolio"
    return "single_instrument" if single else "single_portfolio"


def _report_mode(intent: str) -> str:
    if intent == "single_portfolio":
        return "standard"
    if intent == "single_instrument":
        return "single_instrument"
    return "compare"


# ===========================================================================
# 取数与计算
# ===========================================================================


async def _fetch_annual_roe(
    db: DictConnection, ids: list[int], *, as_of: date
) -> dict[int, dict[str, Any]]:
    """仅 v3/v4 读取已签财务组成；选最新完整年度及当时已披露修订。"""
    context = publication.current.get()
    if context is None or context.version.get("contract_version") not in {
        "diag-publication-v3",
        "diag-publication-v4",
    }:
        return {}
    await publication.require_coverage(db, as_of, as_of, ("fundamental.indicator_q",))
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT DISTINCT ON(instrument_id) instrument_id,roe,end_date,ann_date "
            "FROM fundamental.indicator_q WHERE instrument_id=ANY(%s) "
            "AND end_date<=%s AND ann_date<=%s AND available_at<=%s "
            "AND EXTRACT(MONTH FROM end_date)=12 AND EXTRACT(DAY FROM end_date)=31 "
            "AND source='tushare' ORDER BY instrument_id,end_date DESC,ann_date DESC",
            (diagnosis_scope.base_ids(ids), as_of, as_of, publication.cutoff()),
        )
        return {r["instrument_id"]: r for r in await cur.fetchall()}


async def _fetch_industry(
    db: DictConnection, ids: list[int], *, scheme_code: str, level: int, as_of: date
) -> dict[int, IndustryAssignment]:
    """取诊断日有效的行业归属（``in_date <= as_of < out_date``），不用当前归属回算。"""
    ids = diagnosis_scope.base_ids(ids)
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT ii.instrument_id, ii.industry_code,
                   COALESCE(n.industry_name, ii.industry_code) AS industry_name
            FROM classify.instrument_industry ii
            LEFT JOIN classify.industry_node n
                   ON n.scheme_code = ii.scheme_code
                  AND n.level = ii.level
                  AND n.industry_code = ii.industry_code
            WHERE ii.instrument_id = ANY(%s)
              AND ii.scheme_code = %s
              AND ii.level = %s
              AND ii.in_date <= %s
              AND (ii.out_date IS NULL OR ii.out_date > %s)
              AND ii.available_at <= %s
            """,
            (ids, scheme_code, level, as_of, as_of, publication.cutoff()),
        )
        return {
            r["instrument_id"]: IndustryAssignment(
                code=str(r["industry_code"]), name=str(r["industry_name"])
            )
            for r in await cur.fetchall()
        }


async def _fetch_category(
    db: DictConnection, ids: list[int], *, as_of: date
) -> dict[int, dict[str, str]]:
    ids = diagnosis_scope.base_ids(ids)
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT instrument_id, asset_category, market
            FROM classify.instrument_category
            WHERE instrument_id = ANY(%s)
              AND in_date <= %s
              AND (out_date IS NULL OR out_date > %s)
              AND available_at <= %s
            """,
            (ids, as_of, as_of, publication.cutoff()),
        )
        return {
            r["instrument_id"]: {"asset_category": r["asset_category"], "market": r["market"]}
            for r in await cur.fetchall()
        }


async def _fetch_valuation(
    db: DictConnection, ids: list[int], *, as_of: date
) -> dict[int, Valuation]:
    """取不晚于诊断日、且已可获得的最近一条估值（PA-07，不设天数上限）。

    停牌、非交易日都会让当日无行，硬等于 as_of 会整批查空；滞后由日期回显并降级。
    """
    ids = diagnosis_scope.base_ids(ids)
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT DISTINCT ON (instrument_id) instrument_id, trading_day, total_mv, pb
            FROM fundamental.valuation_1d
            WHERE instrument_id = ANY(%s)
              AND trading_day <= %s
              AND available_at <= %s
            ORDER BY instrument_id, trading_day DESC
            """,
            (ids, as_of, publication.cutoff()),
        )
        return {
            r["instrument_id"]: Valuation(
                trading_day=r["trading_day"], total_mv=r["total_mv"], pb=r["pb"]
            )
            for r in await cur.fetchall()
        }


class IncompleteCalendarError(ValueError):
    """交易日历缺行：不能判断相邻开市日，历史收益不可算（不跨缺口）。"""


async def _trading_day_before(db: DictConnection, day: date) -> date | None:
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT trading_day FROM meta.trading_calendar
            WHERE exchange = %s AND is_open AND trading_day < %s
            ORDER BY trading_day DESC LIMIT 1
            """,
            (CALENDAR_EXCHANGE, day),
        )
        row = await cur.fetchone()
    return None if row is None else row["trading_day"]


async def _fetch_daily_observations(
    db: DictConnection, ids: list[int], *, start: date, end: date
) -> tuple[dict[int, list[date]], dict[int, dict[date, DailyObservation]]]:
    """取 [start, end] 内各股每个开市日的 D-023 状态与复权收盘价。

    状态判定与 ``gr_data.db.postgres.trading_status`` 相同（规则见
    ``diagnosis_calc.history.trading_status``）：由有无 bar、停复牌覆盖与事件推导，
    交易日既无 bar 也无停牌事件记为 UNKNOWN，不推断为停牌。只读当前观察，不声称历史 PIT；
    上市日之前、退市日之后不出行。

    Returns:
        ``(各股所在交易所的开市日列表, 各股按日期索引的观测)``。

    Raises:
        IncompleteCalendarError: 某交易所日历在区间内缺行。
    """
    all_ids = ids
    ids = diagnosis_scope.base_ids(ids)
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT instrument_id, exchange FROM meta.instruments WHERE instrument_id = ANY(%s)",
            (ids,),
        )
        exchange_of = {r["instrument_id"]: r["exchange"] for r in await cur.fetchall()}
        open_days: dict[str, list[date]] = {}
        for exchange in sorted(set(exchange_of.values())):
            await cur.execute(
                """
                SELECT trading_day, is_open FROM meta.trading_calendar
                WHERE exchange = %s AND trading_day BETWEEN %s AND %s
                ORDER BY trading_day
                """,
                (exchange, start, end),
            )
            rows = list(await cur.fetchall())
            if len(rows) != (end - start).days + 1:
                raise IncompleteCalendarError(f"incomplete trading calendar for {exchange}")
            open_days[exchange] = [r["trading_day"] for r in rows if r["is_open"]]
        await cur.execute(
            """
            WITH events AS (
                SELECT instrument_id, trading_day,
                       bool_or(suspend_type = 'S' AND suspend_timing IS NULL) AS full_suspend,
                       bool_or(suspend_type = 'S' AND suspend_timing IS NOT NULL)
                           AS intraday_suspend,
                       bool_or(suspend_type = 'R') AS resumed
                FROM market.stock_suspend_event
                WHERE instrument_id = ANY(%(ids)s)
                  AND trading_day BETWEEN %(start)s AND %(end)s AND source = %(source)s
                GROUP BY instrument_id, trading_day
            )
            SELECT i.instrument_id, c.trading_day,
                   b.instrument_id IS NOT NULL AS has_bar,
                   p.trading_day IS NOT NULL AS covered,
                   COALESCE(e.full_suspend, false) AS full_suspend,
                   COALESCE(e.intraday_suspend, false) AS intraday_suspend,
                   COALESCE(e.resumed, false) AS resumed,
                   b.close * b.adj_factor AS adj_close
            FROM meta.instruments i
            JOIN meta.trading_calendar c ON c.exchange = i.exchange AND c.is_open
            LEFT JOIN market.stock_bar_1d b ON b.instrument_id = i.instrument_id
                 AND b.dt = c.trading_day AND b.source = %(source)s
            LEFT JOIN events e ON e.instrument_id = i.instrument_id
                 AND e.trading_day = c.trading_day
            LEFT JOIN market.stock_suspend_coverage p ON p.trading_day = c.trading_day
                 AND p.source = %(source)s
            WHERE i.instrument_id = ANY(%(ids)s)
              AND c.trading_day BETWEEN %(start)s AND %(end)s
              AND i.list_date IS NOT NULL AND c.trading_day >= i.list_date
              AND (i.delist_date IS NULL OR c.trading_day <= i.delist_date)
            ORDER BY i.instrument_id, c.trading_day
            """,
            {"ids": ids, "start": start, "end": end, "source": MARKET_SOURCE},
        )
        rows = list(await cur.fetchall())

    observations: dict[int, dict[date, DailyObservation]] = {i: {} for i in all_ids}
    for row in rows:
        observations[row["instrument_id"]][row["trading_day"]] = DailyObservation(
            status=trading_status(
                has_bar=row["has_bar"],
                covered=row["covered"],
                full_suspend=row["full_suspend"],
                intraday_suspend=row["intraday_suspend"],
                resumed=row["resumed"],
            ),
            adj_close=row["adj_close"],
        )
    calendars = {i: open_days.get(exchange_of.get(i, ""), []) for i in all_ids}
    return calendars, observations


def _window(option: dict[str, str]) -> tuple[date, date]:
    return date.fromisoformat(option["start"]), date.fromisoformat(option["end"])


@dataclass(frozen=True)
class LoadedRiskModel:
    """一次诊断使用的风险截面及其身份（回显为 ``cov.forward_model``）。"""

    inputs: RiskModelInputs
    model_id: str
    model_version: str
    model_date: date
    admission: dict[str, Any] | None = None
    partial_coverage: bool = False
    validated_covariance: Matrix | None = None


async def _load_risk_model(
    db: DictConnection,
    ids: list[int],
    *,
    spec: dict[str, Any],
    as_of: date,
    weights: dict[int, Decimal] | None = None,
    assessment: dict[str, Any] | None = None,
    input_weights: dict[int, Decimal] | None = None,
) -> LoadedRiskModel | None:
    """读取发布固定run的完整组合；精确旧组合与证券清单准入分别核验。"""
    import numpy as np
    from gr_api.diagnosis_calc.model_risk import validated_factor_covariance
    from gr_api.services.diagnosis_scope import scope
    from gr_data.diagnostic_publication import portfolio_hash

    context = publication.current.get()
    if context is None:
        return None
    coverage = assessment if assessment is not None else {}
    original = input_weights if input_weights is not None else (weights or {})
    symbols: dict[int, str] = {}

    def issue(iid: int, reason: str) -> dict[str, Any]:
        return {
            "instrument_id": iid,
            "symbol": symbols.get(iid, str(iid)),
            "weight": format(original.get(iid, Decimal(0)), "f"),
            "reason": reason,
        }

    def fail(reason: str) -> None:
        coverage["reason"] = reason
        coverage["covered_count"] = 0
        coverage["covered_weight"] = "0"
        known = {x["instrument_id"] for x in coverage.get("missing", [])}
        coverage.setdefault("missing", []).extend(
            issue(i, reason) for i in original if i not in known
        )
        return None

    admitted = scope(dict(context.version))
    selector = (spec.get("params") or {}).get("forward_model_selector") or {}
    async with db.cursor(binary=True) as cur:
        # 二进制REAL读取保留真实float32值，避免文本短十进制改变既有验收精度。
        await cur.execute(
            "SELECT instrument_id,symbol FROM meta.instruments WHERE instrument_id=ANY(%s)",
            (list(original),),
        )
        symbols = {r["instrument_id"]: r["symbol"] for r in await cur.fetchall()}
        if "forward" not in (spec.get("params") or {}).get("cov_methods", []) or selector != {
            "source": "ricequant",
            "model": "v2",
            "industry_mapping": "sws_2021",
        }:
            return fail("spec_model_mismatch")
        if weights is None or not original:
            return fail("incomplete_input_holdings")
        if admitted["scope_type"] == "security_universe":
            table = "factor.risk_universe_admission"
            where = "a.admission_id=%s AND a.security_ids=%s::BIGINT[] AND a.security_hash=%s"
            identity = (
                admitted.get("universe_admission_id"),
                admitted.get("security_ids"),
                admitted.get("security_hash"),
            )
        else:
            table = "factor.risk_run_admission"
            where = "a.portfolio_hash=%s"
            identity = (portfolio_hash(weights),)
        # table/where仅由上方两个内部常量分支决定，不接受请求SQL片段。
        await cur.execute(
            """SELECT m.*,a.metrics,a.units_evidence,a.evidence,b.receipt_id,
                      v.identity->>'horizon' AS horizon,b.trading_day
               FROM diag.data_version_component c
               JOIN factor.model_run_binding b ON b.run_id=c.run_id
                 AND b.receipt_id=c.risk_receipt_id
               JOIN factor.model_run m ON m.run_id=b.run_id
               JOIN factor.dataset_variant v ON v.variant_id=b.variant_id
               JOIN """
            + table
            + """ a ON a.run_id=m.run_id AND a.receipt_id=b.receipt_id
               WHERE c.data_version_id=%s AND a.as_of_date=%s AND """
            + where
            + """
                 AND m.run_id=%s AND v.purpose='production'""",
            (context.version_id, as_of, *identity, admitted["run_id"]),
        )
        runs = await cur.fetchall()
        if len(runs) != 1:
            return fail("risk_run_not_admitted")
        run = runs[0]
        coverage["_identity"] = {
            "run_id": str(run["run_id"]),
            "receipt_id": str(run["receipt_id"]),
            "model_id": run["model_id"],
            "model_date": as_of.isoformat(),
            "calibrated": run["calibrated"],
            "units_evidence": run["units_evidence"],
            "metrics": run["metrics"],
        }
        if (
            set(run["metrics"]) != set(admitted["metrics"])
            or run["observed_at"] > context.published_at
            or run["trading_day"] != as_of
            or as_of != context.as_of_date
            or run["units"].get("model") != "v2"
            or run["source"] != "ricequant"
            or run["annualization_basis"] != "annual_252"
            or run["units"].get("covariance") != "pct2_annual"
            or run["units"].get("specific_risk") != "pct2_annual"
            or run["horizon"] != "daily"
            or (spec.get("factor_model") is not None and spec["factor_model"] != run["model_id"])
            or (
                spec.get("factor_model_version") is not None
                and spec["factor_model_version"] != run["model_version"]
            )
        ):
            return fail("risk_identity_or_units_mismatch")
        allowed = set(admitted.get("security_ids", original))
        await cur.execute(
            """SELECT i.instrument_id,e.exposure,s.specific_var,c.status,
                   e.available_at AS exposure_at,s.available_at AS specific_at
            FROM meta.instruments i
            LEFT JOIN factor.exposure e ON e.instrument_id=i.instrument_id
                AND e.run_id=%s AND e.trading_day=%s
            LEFT JOIN factor.specific_risk s ON s.instrument_id=i.instrument_id
                AND s.run_id=%s AND s.trading_day=%s
            LEFT JOIN factor.model_run_coverage c ON c.instrument_id=i.instrument_id
                AND c.run_id=%s AND c.trading_day=%s
            WHERE i.instrument_id=ANY(%s)""",
            (run["run_id"], as_of, run["run_id"], as_of, run["run_id"], as_of, list(original)),
        )
        rows = {r["instrument_id"]: r for r in await cur.fetchall()}
        included: dict[int, dict[str, Any]] = {}
        k = len(run["factor_order"])
        for iid in original:
            row = rows.get(iid)
            reason = None
            if iid not in allowed:
                reason = "outside_security_universe"
            elif row is None or row["exposure"] is None:
                reason = "exposure_missing"
            elif row["specific_var"] is None:
                reason = "specific_risk_missing"
            elif row["status"] != "included":
                reason = "risk_coverage_not_included"
            elif (
                row["exposure_at"] > context.published_at
                or row["specific_at"] > context.published_at
            ):
                reason = "risk_not_available_at_publication"
            elif len(row["exposure"]) != k or not np.isfinite(row["exposure"]).all():
                reason = "exposure_invalid"
            elif not np.isfinite(row["specific_var"]) or row["specific_var"] < 0:
                reason = "specific_risk_invalid"
            if reason:
                coverage.setdefault("missing", []).append(issue(iid, reason))
            else:
                assert row is not None
                included[iid] = row
        coverage["covered_count"] = len(included)
        coverage["covered_weight"] = format(sum((original[i] for i in included), Decimal(0)), "f")
        partial_coverage = bool(coverage.get("missing"))
        if partial_coverage:
            coverage["status"] = "incomplete"
            coverage["reason"] = "incomplete_holdings_coverage"
            # PA-13：完整组合指标一律拒绝；仅当已准入 model_correlation 且至少 2 只标的覆盖时
            # 保留已覆盖标的用于模型相关矩阵计算，不丢弃已读数据。
            if "model_correlation" not in admitted["metrics"] or len(included) < 2:
                return None
        await cur.execute(
            "SELECT cov_flat FROM factor.covariance WHERE run_id=%s AND trading_day=%s "
            "AND available_at<=%s",
            (run["run_id"], as_of, context.published_at),
        )
        covariance = await cur.fetchone()
        await cur.execute(
            "SELECT factor_code, factor_type FROM factor.definition "
            "WHERE model_id=%s ORDER BY ordinal",
            (run["model_id"],),
        )
        factor_defs = await cur.fetchall()
    if covariance is None:
        return fail("covariance_missing")
    def_order = [str(r["factor_code"]) for r in factor_defs]
    market_factors = [str(r["factor_code"]) for r in factor_defs if r["factor_type"] == "market"]
    style_factors = frozenset(
        str(r["factor_code"]) for r in factor_defs if r["factor_type"] == "style"
    )
    need_v4_defs = bool(
        set(admitted["metrics"])
        & {
            "l4_effective_count",
            "l4_market_source_share",
            "l4_largest_source",
            "style_exposure",
        }
    )
    if need_v4_defs and (
        def_order != list(run["factor_order"])
        or market_factors != [V2_MARKET_FACTOR]
        or style_factors != V2_STYLE_FACTORS
    ):
        return fail("risk_identity_or_units_mismatch")
    market_factor = V2_MARKET_FACTOR if market_factors == [V2_MARKET_FACTOR] else None
    upper = np.triu_indices(k)
    cov = np.zeros((k, k))
    cov[upper] = np.asarray(covariance["cov_flat"]) / 10000
    cov[(upper[1], upper[0])] = cov[upper]
    inputs = RiskModelInputs(
        tuple(run["factor_order"]),
        cov,
        {i: np.asarray(r["exposure"], dtype=float) for i, r in included.items()},
        {i: float(r["specific_var"]) / 10000 for i, r in included.items()},
        market_factor=market_factor,
        style_factors=style_factors if style_factors == V2_STYLE_FACTORS else frozenset(),
    )
    try:
        validated_cov = validated_factor_covariance(inputs)
    except ValueError:
        return fail("covariance_invalid")
    inputs = replace(inputs, factor_covariance=validated_cov)
    if not partial_coverage:
        coverage["covered_weight"] = "1"
        coverage["status"] = "complete"
        coverage["reason"] = None
    return LoadedRiskModel(
        inputs,
        run["model_id"],
        run["model_version"],
        as_of,
        {**run, "run_id": str(run["run_id"]), "receipt_id": str(run["receipt_id"])},
        partial_coverage=partial_coverage,
        validated_covariance=validated_cov,
    )


def _comparison_vectors(
    holdings: list[CalcHolding],
    inputs: RiskModelInputs,
    portfolio_volatility: float,
    *,
    portfolio_exposure: Matrix | None = None,
    factor_cov_exposure: Matrix | None = None,
) -> dict[str, Any]:
    """生成用于调仓前后对比的紧凑模型向量摘要（写入 diagnosis_run.data_quality['model']）。"""
    import numpy as np

    b = (
        sum(
            (float(h.weight) * inputs.exposures[h.instrument_id] for h in holdings),
            np.zeros(len(inputs.factor_codes)),
        )
        if portfolio_exposure is None
        else portfolio_exposure
    )
    g = inputs.factor_covariance @ b if factor_cov_exposure is None else factor_cov_exposure
    return {
        "factor_codes": list(inputs.factor_codes),
        "portfolio_factor_exposure": [float(x) for x in b],
        "factor_cov_exposure": [float(x) for x in g],
        "holding_exposures": {
            str(h.instrument_id): [float(x) for x in inputs.exposures[h.instrument_id]]
            for h in holdings
        },
        "holding_specific_var": {
            str(h.instrument_id): float(inputs.specific_variance[h.instrument_id]) for h in holdings
        },
        "portfolio_volatility": float(portfolio_volatility),
    }


def _wrap_admitted_metric(
    value: dict[str, Any], *, calibrated: bool, reason: str
) -> dict[str, Any]:
    if not has_value(value):
        return value
    if calibrated:
        return value
    if value.get("status") == "degraded":
        existing = str(value.get("reason") or "")
        merged_reason = existing if "未校准" in existing else f"{existing}（同时全区间未校准）"
        return {**value, "reason": merged_reason}
    return degraded(
        value["value"],
        reason_code="not_calibrated",
        reason=reason,
        method=str(value.get("method", "forward")),
    )


def _scoped_risk(
    holdings: list[CalcHolding], loaded: LoadedRiskModel, *, high_threshold: float = 0.7
) -> ModelRiskResult:
    """按发布准入清单计算模型风险指标；部分覆盖时仅出模型相关矩阵，完整组合指标显式不可用。"""
    import math

    import numpy as np

    admission = loaded.admission
    assert admission is not None
    na = unavailable(reason_code="data_not_validated", reason="本次单日验收未覆盖该模型指标。")
    values = {f.name: dict(na) for f in fields(ModelRiskResult) if f.name != "facts"}
    admitted = set(admission["metrics"])
    calibrated = bool(admission["calibrated"])

    if loaded.partial_coverage:
        partial_na = unavailable(
            reason_code="coverage_below_threshold",
            reason="部分持仓未识别或缺少风险模型数据，完整组合模型指标不可用。",
        )
        for field_name, metric_key in (
            ("volatility", "volatility"),
            ("risk_contribution", "risk_contribution"),
            ("risk_contribution_ratio", "risk_contribution_ratio"),
            ("marginal_risk_contribution", "marginal_risk_contribution"),
            ("l3_effective_count", "l3_effective_count"),
            ("l4_effective_count", "l4_effective_count"),
            ("l4_market_source_share", "l4_market_source_share"),
            ("l4_largest_source", "l4_largest_source"),
            ("style_exposure", "style_exposure"),
        ):
            if metric_key in admitted:
                values[field_name] = dict(partial_na)
        computed_partial = None
        if "model_correlation" in admitted:
            computed_partial = compute_model_risk(
                [(h.instrument_id, float(h.weight)) for h in holdings],
                loaded.inputs,
                high_threshold=high_threshold,
                include_risk_sources=False,
                validated_factor_cov=loaded.validated_covariance,
            )
            for field_name in ("correlation", "average_correlation", "high_correlation_pairs"):
                values[field_name] = _wrap_admitted_metric(
                    getattr(computed_partial, field_name),
                    calibrated=calibrated,
                    reason="本次单日模型相关性已准入；全区间未校准。",
                )
        facts = {
            "missing": list(computed_partial.facts.get("missing", [])) if computed_partial else [],
            "negative_contribution": False,
            "calibrated": admission["calibrated"],
            "run_id": admission["run_id"],
            "receipt_id": admission["receipt_id"],
            "units_evidence": admission["units_evidence"],
            "metrics": admission["metrics"],
            "annualization_days": 252,
        }
        return ModelRiskResult(**values, facts=facts)

    b = sum(
        (float(h.weight) * loaded.inputs.exposures[h.instrument_id] for h in holdings),
        np.zeros(len(loaded.inputs.factor_codes)),
    )
    g = loaded.inputs.factor_covariance @ b
    factor = float(b @ g)
    specific = sum(
        float(h.weight) ** 2 * loaded.inputs.specific_variance[h.instrument_id] for h in holdings
    )
    annual = factor + specific
    if not math.isfinite(annual) or annual < 0:
        raise ValueError("invalid portfolio variance")
    vol = math.sqrt(annual)
    if "volatility" in admitted:
        values["volatility"] = _wrap_admitted_metric(
            ok(vol, method="forward"),
            calibrated=calibrated,
            reason="本次单日范围与指标已准入；全区间未校准。",
        )
    enhanced = admitted & {
        "risk_contribution",
        "risk_contribution_ratio",
        "marginal_risk_contribution",
        "l3_effective_count",
    }
    l4_metrics = admitted & {
        "l4_effective_count",
        "l4_market_source_share",
        "l4_largest_source",
    }
    need_style = "style_exposure" in admitted
    need_corr = "model_correlation" in admitted
    computed = None
    if enhanced or l4_metrics or need_style or need_corr:
        computed = compute_model_risk(
            [(h.instrument_id, float(h.weight)) for h in holdings],
            loaded.inputs,
            high_threshold=high_threshold,
            include_risk_sources=bool(l4_metrics),
            validated_factor_cov=loaded.validated_covariance,
        )
        for metric in enhanced | l4_metrics:
            values[metric] = _wrap_admitted_metric(
                getattr(computed, metric),
                calibrated=calibrated,
                reason="本次单日增强指标已准入；全区间未校准。",
            )
        if need_style:
            values["style_exposure"] = _wrap_admitted_metric(
                computed.style_exposure,
                calibrated=calibrated,
                reason="本次单日风格暴露已准入；全区间未校准。",
            )
        if need_corr:
            for field_name in ("correlation", "average_correlation", "high_correlation_pairs"):
                values[field_name] = _wrap_admitted_metric(
                    getattr(computed, field_name),
                    calibrated=calibrated,
                    reason="本次单日模型相关性已准入；全区间未校准。",
                )
    facts = {
        "missing": [],
        "negative_contribution": bool(computed and computed.facts.get("negative_contribution")),
        "calibrated": admission["calibrated"],
        "run_id": admission["run_id"],
        "receipt_id": admission["receipt_id"],
        "units_evidence": admission["units_evidence"],
        "metrics": admission["metrics"],
        "factor_annual_variance": factor,
        "specific_annual_variance": specific,
        "annual_variance": annual,
        "daily_prediction_volatility": math.sqrt(annual / 252),
        "annualization_days": 252,
        **_comparison_vectors(
            holdings,
            loaded.inputs,
            vol,
            portfolio_exposure=b,
            factor_cov_exposure=g,
        ),
    }
    return ModelRiskResult(**values, facts=facts)


async def _compute_history(
    db: DictConnection,
    ids: list[int],
    *,
    params: dict[str, Any],
    options: dict[str, Any],
    model: ModelRiskResult | None = None,
    benchmark_cache: MutableMapping[BenchmarkCacheKey, VerifiedBenchmark] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """模块 B 的逐股历史波动率（PA-20，Beta 区间）与模块 D 的历史相关性（PA-09）。

    ``model`` 为同一截面的模型口径结果，与历史口径并列组装，互不顶替。

    Returns:
        ``(risk_section, structure_section, history_facts)``，前两者为区块 value 同形字典。
    """
    corr_window = _window(options["correlation_window"])
    beta_window = _window(options["beta_window"])
    historical = (params.get("cov_method_params") or {}).get("historical") or {}
    min_samples = int(
        params.get("history_min_samples") or historical.get("min_common_samples") or 120
    )
    threshold = float(params.get("corr_high_threshold") or 0.7)

    first = min(corr_window[0], beta_window[0])
    start = await _trading_day_before(db, first) or first
    try:
        calendars, observations = await _fetch_daily_observations(
            db, ids, start=start, end=max(corr_window[1], beta_window[1])
        )
    except IncompleteCalendarError:
        logger.warning("diagnosis history skipped: incomplete trading calendar %s..", start)
        calendars, observations = {i: [] for i in ids}, {i: {} for i in ids}

    beta_inputs = {
        iid: daily_returns(calendars[iid], observations[iid], window=beta_window) for iid in ids
    }
    volatility = {
        iid: historical_volatility(returns, window=beta_window, min_samples=min_samples)
        for iid, returns in beta_inputs.items()
    }
    benchmark = await fetch_benchmark_returns(
        db,
        options.get("benchmark_instrument_id"),
        options.get("benchmark_version"),
        beta_window,
        **_benchmark_binding(),
        cache=benchmark_cache,
    )
    reference = benchmark.returns
    sensitivities = (
        {
            iid: benchmark_sensitivity(
                returns, reference, window=beta_window, min_samples=min_samples
            )
            for iid, returns in beta_inputs.items()
        }
        if reference
        else {}
    )
    if benchmark.status == "data_not_validated":
        metric = unavailable(
            reason_code="data_not_validated", reason=benchmark.reason or "基准版本未通过校验。"
        )
        sensitivities = {iid: BenchmarkSensitivity(metric, metric) for iid in ids}
    corr_inputs = (
        beta_inputs
        if corr_window == beta_window
        else {
            iid: daily_returns(calendars[iid], observations[iid], window=corr_window) for iid in ids
        }
    )
    view = correlation_view(
        corr_inputs,
        window=corr_window,
        min_samples=min_samples,
        high_threshold=threshold,
    )
    facts = {
        "correlation_status": view.matrix["status"],
        "correlation_sample_count": view.matrix.get("sample_count"),
        "correlation_excluded": view.excluded_zero_variance,
        "volatility_insufficient": [
            iid for iid, metric in volatility.items() if not has_value(metric)
        ],
    }
    return (
        risk_section(ids, volatility, model, sensitivities=sensitivities),
        structure_section(view, single_instrument=len(ids) == 1, model=model),
        facts,
    )


def _unavailable_section(key: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason_code": "feature_not_available",
        "reason": SECTION_REASONS[key],
    }


async def _compute_plan(
    db: DictConnection,
    *,
    item: PlanInput,
    spec: dict[str, Any],
    as_of: date,
    options: dict[str, Any],
    benchmark_cache: MutableMapping[BenchmarkCacheKey, VerifiedBenchmark] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """算一个 plan 的纯计算载体与跨用户安全的数据事实。"""
    if benchmark_cache is None:
        benchmark_cache = {}
    params: dict[str, Any] = spec["params"]
    holdings = [
        CalcHolding(instrument_id=iid, weight=Decimal(units) / Decimal(WEIGHT_UNITS))
        for iid, units in sorted(item.quantized.items())
    ]
    ids = [h.instrument_id for h in holdings]
    scheme = options["industry_scheme"]
    industry = (
        await _fetch_industry(
            db, ids, scheme_code=scheme, level=int(params.get("industry_level", 1)), as_of=as_of
        )
        if scheme is not None
        else {}
    )
    metrics, facts = compute_exposure(
        holdings,
        as_of=as_of,
        params=params,
        industry_scheme=scheme,
        industry=industry,
        category=await _fetch_category(db, ids, as_of=as_of),
        valuation=await _fetch_valuation(db, ids, as_of=as_of),
    )
    annual_roe = await _fetch_annual_roe(db, ids, as_of=as_of)
    context = publication.current.get()
    if context is not None and context.version.get("contract_version") in {
        "diag-publication-v3",
        "diag-publication-v4",
    }:
        for entry in metrics["instrument_facts"]["value"].values():
            entry["roe"] = unavailable(
                reason_code="coverage_below_threshold",
                reason="缺少诊断时已披露的有效年度加权平均ROE。",
            )
    for iid, row in annual_roe.items():
        metrics["instrument_facts"]["value"][str(iid)].update(
            roe_report_year=row["end_date"].year, roe_ann_date=row["ann_date"].isoformat()
        )
        if row["roe"] is not None:
            metrics["instrument_facts"]["value"][str(iid)].update(
                roe={"status": "ok", "value": float(row["roe"]), "method": "annual_roe_waa"},
                roe_report_year=row["end_date"].year,
                roe_ann_date=row["ann_date"].isoformat(),
            )
    coverage, original_weights = diagnosis_scope.initial_coverage(item.summary)
    loaded = await _load_risk_model(
        db,
        ids,
        spec=spec,
        as_of=as_of,
        weights={h.instrument_id: h.weight for h in holdings},
        assessment=coverage,
        input_weights=original_weights,
    )
    high_threshold = float(params.get("corr_high_threshold") or 0.7)
    model = (
        (
            _scoped_risk(holdings, loaded, high_threshold=high_threshold)
            if loaded.admission is not None
            else compute_model_risk(
                [(h.instrument_id, float(h.weight)) for h in holdings],
                loaded.inputs,
                high_threshold=high_threshold,
                validated_factor_cov=loaded.validated_covariance,
            )
        )
        if loaded is not None
        else None
    )
    if (
        loaded is not None
        and model is not None
        and not model.facts.get("missing")
        and has_value(model.volatility)
        and "portfolio_factor_exposure" not in model.facts
    ):
        model.facts.update(_comparison_vectors(holdings, loaded.inputs, model.volatility["value"]))
    risk, structure, facts["history"] = await _compute_history(
        db, ids, params=params, options=options, model=model, benchmark_cache=benchmark_cache
    )
    identity = coverage.pop("_identity", {})
    model_coverage_ratio = float(
        Decimal(coverage["covered_weight"]) / Decimal(coverage["total_weight"])
    )
    facts["model"] = (
        {
            **identity,
            "missing": [
                x["instrument_id"] for x in coverage["missing"] if x["instrument_id"] is not None
            ],
            "coverage": model_coverage_ratio,
            "coverage_basis": "full_input",
            "model_coverage": coverage,
        }
        if model is None
        else {
            **model.facts,
            "missing": [
                x["instrument_id"] for x in coverage["missing"] if x["instrument_id"] is not None
            ]
            if coverage.get("missing")
            else list(model.facts.get("missing", [])),
            "coverage": model_coverage_ratio,
            "coverage_basis": "full_input",
            "model_coverage": coverage,
        }
    )
    if publication.current.get() is not None:
        risk["model_coverage"] = coverage
        risk["model_run_id"] = identity.get("run_id")
        risk["model_id"] = identity.get("model_id")
        risk["model_date"] = as_of
        risk["calibrated"] = identity.get("calibrated")
        risk["annualization_days"] = 252
        if model is None:
            incomplete = coverage.get("reason") == "incomplete_holdings_coverage"
            admitted_metrics = set(identity.get("metrics") or ())
            if incomplete:
                cov_na = unavailable(
                    reason_code="coverage_below_threshold",
                    reason="部分持仓未识别或缺少风险模型数据，完整组合模型指标不可用。",
                )
                if "volatility" in admitted_metrics:
                    risk["volatility"]["by_method"]["forward"] = dict(cov_na)
                    risk["volatility"]["primary"] = None
                for key in (
                    "risk_contribution",
                    "risk_contribution_ratio",
                    "marginal_risk_contribution",
                    "l3_effective_count",
                    "l4_effective_count",
                    "l4_market_source_share",
                    "l4_largest_source",
                ):
                    if key in admitted_metrics:
                        risk[key] = dict(cov_na)
                if "style_exposure" in admitted_metrics:
                    structure["style_exposure"] = dict(cov_na)
                if "model_correlation" in admitted_metrics:
                    # PA-09：完整输入本身只有 1 只正权重标的时，相关性恒为 not_applicable；
                    # 仅多股组合因缺失导致有效持仓不足 2 只时才报 coverage_below_threshold。
                    if coverage.get("total_count", len(ids)) <= 1:
                        corr_na = unavailable(
                            reason_code="not_applicable",
                            reason="单只股票不适用两两相关性。",
                        )
                    else:
                        corr_na = unavailable(
                            reason_code="coverage_below_threshold",
                            reason="具备风险模型数据的有效持仓不足两只，模型相关性不可用。",
                        )
                    for key in (
                        "correlation",
                        "avg_pairwise_correlation",
                        "high_correlation_pairs",
                    ):
                        structure[key]["by_method"]["forward"] = dict(corr_na)
                        if structure[key].get("primary") == "forward":
                            structure[key]["primary"] = None
                for metric_name in ("annual_variance", "daily_prediction_volatility"):
                    risk[metric_name] = (
                        dict(cov_na)
                        if metric_name in admitted_metrics
                        else unavailable(reason_code="data_not_validated", reason="该指标未准入。")
                    )
            else:
                reason = "完整组合风险不可用：" + (coverage["reason"] or "风险模型尚未准入")
                metric = unavailable(reason_code="data_not_validated", reason=reason)
                risk["annual_variance"] = dict(metric)
                risk["daily_prediction_volatility"] = dict(metric)
    if loaded is not None and loaded.admission is not None and model is not None:
        calibrated = bool(loaded.admission["calibrated"])
        for metric in ("annual_variance", "daily_prediction_volatility"):
            if loaded.partial_coverage:
                risk[metric] = unavailable(
                    reason_code="coverage_below_threshold",
                    reason="部分持仓未识别或缺少风险模型数据，完整组合模型指标不可用。",
                )
            elif metric in loaded.admission["metrics"]:
                risk[metric] = _wrap_admitted_metric(
                    ok(model.facts[metric], method="forward"),
                    calibrated=calibrated,
                    reason="本次单日范围与指标已准入；全区间未校准。",
                )
            else:
                risk[metric] = unavailable(
                    reason_code="data_not_validated", reason="该指标未准入。"
                )
        risk["annualization_days"] = 252
        risk["model_run_id"] = loaded.admission["run_id"]
        risk["calibrated"] = loaded.admission["calibrated"]
    forward_ok = model is not None and (has_value(model.volatility) or has_value(model.correlation))
    historical_ok = has_value(structure["correlation"]["by_method"]["historical"])
    payload = {
        "cov": {
            "requested": list(params.get("cov_methods") or []),
            "forward_model": {
                "model_id": loaded.model_id,
                "model_version": loaded.model_version,
                "model_date": loaded.model_date,
            }
            if forward_ok and loaded is not None
            else None,
            # primary 只能是口径主方法（forward）；未算出时为 null，历史只服务相关性视图，
            # 不顶替（PA-04/PA-10）
            "primary": "forward" if forward_ok else None,
            "computed": (["forward"] if forward_ok else [])
            + (["historical"] if historical_ok else []),
        },
        "section_a": {"status": "ready", "value": metrics},
        "section_b": {"status": "ready", "value": risk},
        "section_d": {"status": "ready", "value": structure},
        **{key: _unavailable_section(key) for key in SECTION_REASONS},
    }
    if context is not None and options.get("replay_start"):
        if item.base_replay_unavailable is not None:
            payload["section_c"] = dict(item.base_replay_unavailable)
        else:
            manifest = (context.version.get("available_options") or {}).get("replay") or {}
            _, missing = diagnosis_scope.input_weights(item.summary)
            hashes = manifest.get("dividend_sha256") or {}
            sealed = manifest.get("version") == REPLAY_V2
            if item.base_replay is None and (
                missing or (not sealed and any(str(i) not in hashes for i in ids))
            ):
                payload["section_c"] = unavailable(
                    reason_code="coverage_below_threshold",
                    reason="回放发布范围未覆盖全部正权重持仓。",
                )
            else:
                symbols = {
                    r["instrument_id"]: r["symbol"] for r in item.summary["calculation_holdings"]
                }
                start = date.fromisoformat(options["replay_start"])
                if item.base_replay is None and not sealed:
                    await publication.require_coverage(db, start, as_of, REPLAY_DATASETS)
                try:
                    result = (
                        item.base_replay
                        if item.base_replay is not None
                        else await replay_snapshot(
                            db,
                            {symbols[h.instrument_id]: h.weight for h in holdings},
                            start,
                            as_of,
                            **replay_evidence(manifest, context.version_id),
                        )
                    )
                except ValueError as exc:
                    logger.warning("Replay inputs failed validation: %s", exc)
                    payload["section_c"] = unavailable(
                        reason_code="data_not_validated",
                        reason="回放所需的连续历史或事件证据未通过校验。",
                    )
                else:
                    facts["replay_state"] = TypeAdapter(ReplayResult).dump_python(
                        result, mode="json"
                    )
                    stats = options["stats_window"]
                    window = _window(stats) if stats is not None else (start, as_of)
                    bench = await read_benchmark(
                        db,
                        options.get("benchmark_instrument_id"),
                        options.get("benchmark_version"),
                        window,
                        **_benchmark_binding(),
                        cache=benchmark_cache,
                    )
                    open_days = await _open_trading_days(db, window[0], window[1])
                    payload["section_c"] = history_section(
                        result,
                        window=window,
                        benchmark=BenchmarkSeries(
                            status=bench.status,
                            symbol=bench.symbol,
                            name=bench.name,
                            version=bench.version,
                            returns=bench.returns,
                            reason=bench.reason,
                        ),
                        trading_days=open_days,
                    )
    # 落库前过一遍 Pydantic：手写字典的字段拼错或三态组合非法在这里就失败，
    # 而不是等前端渲染成空白；同时完成 Decimal/date 到 JSON 的规范化。
    return CalculationPayload.model_validate(payload).model_dump(mode="json"), facts


async def _ensure_run(
    db: DictConnection,
    *,
    snapshot_id: UUID,
    item: PlanInput,
    spec: dict[str, Any],
    as_of: date,
    data_fingerprint: str,
    options: dict[str, Any],
    benchmark_cache: MutableMapping[BenchmarkCacheKey, VerifiedBenchmark] | None = None,
) -> UUID:
    """算一个 plan：命中成功终态就复用，否则现算并落 ``diag.diagnosis_run``。"""
    calc_hash = _calculation_hash(
        weight_mode=item.weight_mode,
        quantized=item.quantized,
        resolved_as_of_date=as_of,
        spec_version=spec["spec_version"],
        data_fingerprint=data_fingerprint,
        resolved_options=options,
        full_input_scope_hash=diagnosis_scope.cache_scope(item.summary),
        publication_active=publication.current.get() is not None,
    )
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT run_id FROM diag.diagnosis_run
            WHERE calculation_hash = %s AND status IN ('succeeded', 'partially_succeeded')
            LIMIT 1
            """,
            (calc_hash,),
        )
        hit = await cur.fetchone()

    if hit is not None:
        run_id = hit["run_id"]
    else:
        payload, facts = await _compute_plan(
            db,
            item=item,
            spec=spec,
            as_of=as_of,
            options=options,
            benchmark_cache=benchmark_cache,
        )
        run_id = uuid4()
        # run 行状态只表示计算是否无系统错误地完成；方案级「部分成功」由展示层按
        # 区块可用性合成（§7.4），不写进共享缓存行。
        async with db.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO diag.diagnosis_run (
                    run_id, calculation_hash, spec_version, data_fingerprint,
                    status, payload, payload_schema_version, data_quality, computed_at
                ) VALUES (%s, %s, %s, %s, 'succeeded', %s, %s, %s, now())
                ON CONFLICT (calculation_hash)
                    WHERE status IN ('succeeded', 'partially_succeeded')
                DO NOTHING
                RETURNING run_id
                """,
                (
                    run_id,
                    calc_hash,
                    spec["spec_version"],
                    data_fingerprint,
                    json.dumps(payload),
                    PAYLOAD_SCHEMA_VERSION,
                    json.dumps(facts),
                ),
            )
            inserted = await cur.fetchone()
            if inserted is None:
                # 并发下另一个请求先写成功了：同 hash 即同输入同口径，改读已成功那行。
                await cur.execute(
                    """
                    SELECT run_id FROM diag.diagnosis_run
                    WHERE calculation_hash = %s
                      AND status IN ('succeeded', 'partially_succeeded')
                    LIMIT 1
                    """,
                    (calc_hash,),
                )
                row = await cur.fetchone()
                if row is None:
                    raise RuntimeError(
                        "successful diagnosis run disappeared after calculation hash conflict"
                    )
                run_id = row["run_id"]

    async with db.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO diag.snapshot_run (snapshot_id, plan_index, run_id)
            VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
            """,
            (snapshot_id, item.plan_index, run_id),
        )
    return run_id


async def _record_failed_run(
    db: DictConnection,
    *,
    snapshot_id: UUID,
    item: PlanInput,
    spec: dict[str, Any],
    as_of: date,
    data_fingerprint: str,
    options: dict[str, Any],
) -> None:
    """失败终态只新开行，不进入成功缓存；对外只暴露安全错误码。"""
    run_id = uuid4()
    calc_hash = _calculation_hash(
        weight_mode=item.weight_mode,
        quantized=item.quantized,
        resolved_as_of_date=as_of,
        spec_version=spec["spec_version"],
        data_fingerprint=data_fingerprint,
        resolved_options=options,
        full_input_scope_hash=diagnosis_scope.cache_scope(item.summary),
        publication_active=publication.current.get() is not None,
    )
    async with db.cursor() as cur:
        await cur.execute(
            """INSERT INTO diag.diagnosis_run
               (run_id, calculation_hash, spec_version, data_fingerprint, status,
                payload_schema_version, error_reason, computed_at)
               VALUES (%s, %s, %s, %s, 'failed', %s, 'calculation_failed', now())""",
            (run_id, calc_hash, spec["spec_version"], data_fingerprint, PAYLOAD_SCHEMA_VERSION),
        )
        await cur.execute(
            "INSERT INTO diag.snapshot_run (snapshot_id, plan_index, run_id) VALUES (%s, %s, %s)",
            (snapshot_id, item.plan_index, run_id),
        )


# ===========================================================================
# 编排：幂等、提交与重算
# ===========================================================================


async def _with_idempotency(
    db: DictConnection,
    *,
    user_id: str | None,
    idempotency_key: str | None,
    requested_payload: dict[str, Any],
    create: Callable[[str], Awaitable[UUID]],
) -> tuple[dict[str, Any], int]:
    """新提交创建新资源；相同 UUIDv4 幂等键只重放原资源，同键异体 409（D-018）。

    事务锁在匿名和登录命名空间分别仲裁。快照、方案和终态同事务提交，
    不向轮询端暴露尚未固定数据版本的半成品。
    """
    scope = str(user_id) if user_id else "anonymous"
    key_hash = _sha256(f"diagnosis.v1:{scope}:{idempotency_key or uuid4()}")
    async with db.transaction():
        if idempotency_key:
            lock_key = int.from_bytes(bytes.fromhex(key_hash)[:8], "big", signed=True)
            async with db.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                await cur.execute(
                    "SELECT snapshot_id, requested_payload, deleted_at "
                    "FROM diag.portfolio_snapshot "
                    "WHERE request_hash = %s AND user_id IS NOT DISTINCT FROM %s",
                    (key_hash, user_id),
                )
                existing = await cur.fetchone()
            if existing:
                if existing["requested_payload"] != requested_payload:
                    raise Conflict("idempotency key was already used with a different request")
                if existing.get("deleted_at") is not None:
                    raise NotFound(f"snapshot was deleted: {existing['snapshot_id']}")
                result = await get_result(db, existing["snapshot_id"], user_id=user_id)
                return presentation.accepted(result), 200
        snapshot_id = await create(key_hash)
        result = await get_result(db, snapshot_id, user_id=user_id)
        return presentation.accepted(result), 201


async def _persist_snapshot(
    db: DictConnection,
    *,
    key_hash: str,
    user_id: str | None,
    idempotency_key: str | None,
    requested_intent: str | None,
    resolved_intent: str,
    requested_as_of: date | None,
    as_of: date,
    requested_spec_version: str | None,
    spec: dict[str, Any],
    data_version: dict[str, Any],
    options: dict[str, Any],
    requested_payload: dict[str, Any],
    base_snapshot_id: UUID | None,
    plans: list[PlanInput],
) -> UUID:
    snapshot_id = uuid4()  # 必须 v4：匿名用户之间的隔离只依赖它不可猜测
    data_fingerprint = str(data_version["data_version_id"])
    async with db.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO diag.portfolio_snapshot (
                snapshot_id, user_id, request_hash, idempotency_key,
                requested_intent, resolved_intent,
                requested_as_of_date, resolved_as_of_date,
                requested_spec_version, resolved_spec_version,
                requested_payload, user_level,
                data_fingerprint, resolved_options, base_snapshot_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'retail', %s, %s, %s)
            """,
            (
                snapshot_id,
                user_id,
                key_hash,
                idempotency_key,
                requested_intent,
                resolved_intent,
                requested_as_of,
                as_of,
                requested_spec_version,
                spec["spec_version"],
                json.dumps(requested_payload),
                data_fingerprint,
                json.dumps(options),
                base_snapshot_id,
            ),
        )
        for item in plans:
            await cur.execute(
                """
                INSERT INTO diag.portfolio_plan (
                    snapshot_id, plan_index, plan_id, label, weight_mode,
                    requested_holdings, resolved_holdings, input_context
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    snapshot_id,
                    item.plan_index,
                    item.plan_id,
                    item.label,
                    item.weight_mode,
                    json.dumps(item.requested_holdings),
                    json.dumps(
                        [
                            {"instrument_id": iid, "weight_units": units}
                            for iid, units in sorted(item.quantized.items())
                        ]
                    ),
                    json.dumps(item.summary),
                ),
            )

    # 每个方案用 savepoint 隔离计算故障，失败终态保留输入且不参与成功缓存。
    benchmark_cache: dict[BenchmarkCacheKey, VerifiedBenchmark] = {}
    for item in plans:
        try:
            async with db.transaction():
                await _ensure_run(
                    db,
                    snapshot_id=snapshot_id,
                    item=item,
                    spec=spec,
                    as_of=as_of,
                    data_fingerprint=data_fingerprint,
                    options=options,
                    benchmark_cache=benchmark_cache,
                )
        except Exception as exc:
            logger.error(
                "diagnosis plan failed: snapshot_id=%s plan_index=%s error_type=%s",
                snapshot_id,
                item.plan_index,
                type(exc).__name__,
            )
            await _record_failed_run(
                db,
                snapshot_id=snapshot_id,
                item=item,
                spec=spec,
                as_of=as_of,
                data_fingerprint=data_fingerprint,
                options=options,
            )

    snapshot = await _load_snapshot(db, snapshot_id, user_id=user_id)
    result, labels = await _assemble_result(db, snapshot, spec)
    for plan in result["plans"]:
        section = plan["section_a"]
        if section["status"] == "ready":
            exposure = section["value"]
            exposure["industry_labels"] = {**labels, **exposure["industry_labels"]}
    frozen = DiagnosisResult.model_validate(result).model_dump(mode="json")
    async with db.cursor() as cur:
        await cur.execute(
            "UPDATE diag.portfolio_snapshot SET status = %s, result_payload = %s::jsonb "
            "WHERE snapshot_id = %s",
            (frozen["run_status"], json.dumps(frozen), snapshot_id),
        )

    logger.info(
        "diagnosis snapshot created: snapshot_id=%s base=%s intent=%s plans=%d as_of=%s spec=%s",
        snapshot_id,
        base_snapshot_id,
        resolved_intent,
        len(plans),
        as_of,
        spec["spec_version"],
    )
    return snapshot_id


async def create_snapshot(
    db: DictConnection,
    req: SnapshotRequest,
    *,
    user_id: str | None,
    idempotency_key: str | None = None,
) -> tuple[dict[str, Any], int]:
    """``POST /snapshots``：返回 ``(SnapshotAccepted, HTTP 状态码)``。

    计算同步执行：单次数值计算在毫秒量级，请求路径不引入队列（架构篇 §6.1/§6.5）。
    幂等重放先查键，不重新解析「最新交易日」等缺省值。
    """
    requested_payload = req.model_dump(mode="json")

    async def create(key_hash: str) -> UUID:
        spec = await get_active_spec_version(db, req.spec_version)
        data_version = await get_data_version(db)
        if publication.enabled.get():
            diagnosis_scope.validate_request(data_version, [], req.as_of_date, req.metrics)
        as_of = await _resolve_as_of_date(db, req.as_of_date, data_version)
        plans = await _normalize_request_plans(db, req.plans, as_of=as_of)
        if publication.enabled.get():
            diagnosis_scope.validate_request(data_version, plans, req.as_of_date, req.metrics)
        intent = _resolve_intent(req.intent, plans)
        options = await _resolve_options(
            db,
            requested=req.options,
            params=spec["params"],
            available=data_version.get("available_options") or {},
            as_of=as_of,
            plans=plans,
        )
        return await _persist_snapshot(
            db,
            key_hash=key_hash,
            user_id=user_id,
            idempotency_key=idempotency_key,
            requested_intent=req.intent,
            resolved_intent=intent,
            requested_as_of=req.as_of_date,
            as_of=as_of,
            requested_spec_version=req.spec_version,
            spec=spec,
            data_version=data_version,
            options=options,
            requested_payload=requested_payload,
            base_snapshot_id=None,
            plans=plans,
        )

    return await _with_idempotency(
        db,
        user_id=user_id,
        idempotency_key=idempotency_key,
        requested_payload=requested_payload,
        create=create,
    )


async def _base_data_version_available(db: DictConnection, snapshot: dict[str, Any]) -> bool:
    """原快照的数据是否仍可原样取得（PA-14）。

    D1 下业务表不保留修订历史，判定需要 D-022 2b 的发布清单与组成收据；在其落地前
    无法证明底层数据自原版本以来未被修订，一律返回 False，由调用方返回 409。
    回放类统计区间重算可只读持久化的回放状态，但一期回放尚未开放，没有可读的状态。
    """
    if not publication.enabled.get():
        return False
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT diag.publication_is_valid(%s) AS valid", (snapshot["data_fingerprint"],)
        )
        row = await cur.fetchone()
        return bool(row and row["valid"])


async def recompute_snapshot(
    db: DictConnection,
    base_snapshot_id: UUID,
    req: RecomputeRequest,
    *,
    user_id: str | None,
    idempotency_key: str | None = None,
) -> tuple[dict[str, Any], int]:
    """``POST /snapshots/{id}/recompute``：按新 options 基于原快照创建新快照。

    复制原快照的方案、解析结果、诊断日期、口径版本与数据版本，不重新解析缺省日期或
    最新数据；原快照不变。``user_id`` 取当前请求者，访问校验同读取原快照（PA-15 I4）。
    """
    requested_payload = {
        "base_snapshot_id": str(base_snapshot_id),
        **req.model_dump(mode="json"),
    }

    async def create(key_hash: str) -> UUID:
        # 持共享行锁校验未删源快照，与 delete_snapshot 的 FOR UPDATE 严格互斥。
        base = await _load_snapshot(db, base_snapshot_id, user_id=user_id, lock="share")
        if not await _base_data_version_available(db, base):
            raise BaseDataVersionUnavailableError(
                "the original data version cannot be reproduced; recompute is refused"
            )
        spec = await get_active_spec_version(db, base["resolved_spec_version"])
        data_version = (
            await publication.require_publication(db, base["data_fingerprint"])
            if publication.enabled.get()
            else await _get_data_version_by_id(db, base["data_fingerprint"])
        )
        as_of: date = base["resolved_as_of_date"]
        async with db.cursor() as cur:
            await cur.execute(
                """
                SELECT plan_index, plan_id, label, weight_mode,
                       requested_holdings, resolved_holdings, input_context
                FROM diag.portfolio_plan WHERE snapshot_id = %s ORDER BY plan_index
                """,
                (base_snapshot_id,),
            )
            rows = list(await cur.fetchall())
        plans = [
            PlanInput(
                plan_index=r["plan_index"],
                plan_id=r["plan_id"],
                label=r["label"],
                requested_holdings=r["requested_holdings"],
                weight_mode=r["weight_mode"],
                summary=r["input_context"],
                quantized={
                    int(h["instrument_id"]): int(h["weight_units"]) for h in r["resolved_holdings"]
                },
            )
            for r in rows
        ]
        options = await _resolve_options(
            db,
            requested=req.options,
            params=spec["params"],
            available=data_version.get("available_options") or {},
            as_of=as_of,
            plans=plans,
            base=base["resolved_options"],
            reset=frozenset(req.reset_to_default),
        )
        prior = base["resolved_options"]
        same_replay_start = bool(
            options.get("replay_start") and options["replay_start"] == prior.get("replay_start")
        )
        replay_slice_changed = (
            options.get("stats_window") != prior.get("stats_window")
            or options.get("benchmark_instrument_id") != prior.get("benchmark_instrument_id")
            or options.get("benchmark_version") != prior.get("benchmark_version")
        )
        if same_replay_start and replay_slice_changed:
            async with db.cursor() as cur:
                await cur.execute(
                    """SELECT sr.plan_index,
                              r.data_quality->'replay_state' AS state,
                              r.payload->'section_c' AS section_c
                       FROM diag.snapshot_run sr JOIN diag.diagnosis_run r USING(run_id)
                       WHERE sr.snapshot_id=%s ORDER BY sr.created_at, sr.run_id""",
                    (base_snapshot_id,),
                )
                prior_runs = {r["plan_index"]: r for r in await cur.fetchall()}
            for plan in plans:
                prior_row = prior_runs.get(plan.plan_index)
                if prior_row is None:
                    raise BaseDataVersionUnavailableError(
                        "the original portfolio replay state is unavailable"
                    )
                prior_sec_c = prior_row.get("section_c")
                if isinstance(prior_sec_c, dict) and prior_sec_c.get("status") == "unavailable":
                    plan.base_replay_unavailable = {
                        "status": "unavailable",
                        "reason_code": prior_sec_c.get("reason_code", "feature_not_available"),
                        "reason": str(prior_sec_c.get("reason") or "历史回放不可用。"),
                    }
                    continue
                try:
                    plan.base_replay = TypeAdapter(ReplayResult).validate_python(
                        prior_row.get("state")
                    )
                except ValidationError as exc:
                    raise BaseDataVersionUnavailableError(
                        "the original portfolio replay state is unavailable"
                    ) from exc
        if publication.enabled.get():
            diagnosis_scope.validate_request(data_version, plans, as_of, None)
        return await _persist_snapshot(
            db,
            key_hash=key_hash,
            user_id=user_id,
            idempotency_key=idempotency_key,
            requested_intent=None,
            resolved_intent=base["resolved_intent"],
            requested_as_of=None,
            as_of=as_of,
            requested_spec_version=None,
            spec=spec,
            data_version=data_version,
            options=options,
            requested_payload=requested_payload,
            base_snapshot_id=base_snapshot_id,
            plans=plans,
        )

    return await _with_idempotency(
        db,
        user_id=user_id,
        idempotency_key=idempotency_key,
        requested_payload=requested_payload,
        create=create,
    )


# ===========================================================================
# 读取：result / report / data-quality
# ===========================================================================


async def _load_snapshot(
    db: DictConnection,
    snapshot_id: UUID,
    *,
    user_id: str | None,
    lock: Literal["share"] | None = None,
) -> dict[str, Any]:
    """取未删除的 snapshot 及其固定数据版本并做归属校验（§7.7）。

    ``lock="share"`` 时在 ``diag.portfolio_snapshot`` 上加 ``FOR SHARE OF s``，
    与 ``delete_snapshot`` 的 ``FOR UPDATE`` 互斥；在 ``REPEATABLE READ`` 隔离级别下
    若并发软删抢先提交，捕获 ``SerializationFailure`` 并统一转为 ``NotFound``。
    """
    lock_clause = " FOR SHARE OF s" if lock == "share" else ""
    try:
        async with db.cursor() as cur:
            await cur.execute(
                f"""
                SELECT s.*, dv.snapshot_at AS data_snapshot_at
                FROM diag.portfolio_snapshot s
                JOIN diag.data_version dv ON dv.data_version_id = s.data_fingerprint
                WHERE s.snapshot_id = %s
                  AND s.deleted_at IS NULL{lock_clause}
                """,
                (snapshot_id,),
            )
            row = await cur.fetchone()
    except psycopg.errors.SerializationFailure as exc:
        # 不变式：已提交的 diag.portfolio_snapshot 行目前只会被 delete_snapshot 更新
        # deleted_at（无其他可变列更新）；若未来引入其他可变列，须改为重查最新 deleted_at
        # 后再区分 404 与并发冲突。
        if lock == "share":
            raise NotFound(f"snapshot not found: {snapshot_id}") from exc
        raise
    if row is None:
        raise NotFound(f"snapshot not found: {snapshot_id}")
    owner = row["user_id"]
    # 匿名 snapshot（owner 为 NULL）靠 snapshot_id 的不可猜测性保护，不校验用户维度。
    if owner is not None and str(owner) != str(user_id):
        raise Forbidden("no permission to access this snapshot")
    return row


def _aggregate_run_status(rows: list[dict[str, Any]]) -> str:
    """按每个 plan 最新 run 的显式状态聚合 snapshot 状态。"""
    statuses = [row["status"] for row in rows]
    if any(status == "running" for status in statuses):
        return "running"
    if not statuses or any(status is None or status == "pending" for status in statuses):
        return "pending"
    terminal = set(statuses)
    if terminal == {"succeeded"}:
        return "succeeded"
    if terminal == {"failed"}:
        return "failed"
    return "partially_succeeded"


async def _publication_fields(db: DictConnection, fingerprint: str) -> dict[str, Any]:
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT available_options FROM diag.data_version WHERE data_version_id=%s",
            (fingerprint,),
        )
        row = await cur.fetchone()
    declared = ((row["available_options"] or {}).get("publication_scope") or {}) if row else {}
    return {
        "scope_type": declared.get("scope_type")
        or ("exact_portfolio" if "holdings" in declared else None),
        "scope_id": declared.get("universe_admission_id") or declared.get("portfolio_hash"),
        "declared_metrics": declared.get("metrics", []),
    }


async def _publication_state(
    db: DictConnection,
    fingerprint: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT diag.publication_is_valid(%s) AS valid,
                EXISTS(SELECT 1 FROM diag.data_publication WHERE data_version_id=%s) AS published,
                ARRAY(SELECT reason FROM diag.data_version_invalidation WHERE data_version_id=%s
                      ORDER BY invalidated_at, event_key) AS invalidations
            """,
            (fingerprint, fingerprint, fingerprint),
        )
        state = await cur.fetchone()
    assert state is not None
    return PublicationStatus.model_validate(
        {
            **fields,
            "status": "available"
            if state["valid"]
            else ("invalidated" if state["published"] else "unpublished"),
            "recomputable": bool(state["valid"]),
            "invalidation_reasons": []
            if state["valid"]
            else (state["invalidations"] or ["input_version_unavailable"]),
        }
    ).model_dump(mode="json")


async def list_snapshots(db: DictConnection, *, user_id: str, page: PageParams) -> dict[str, Any]:
    """分页读取当前用户未删除快照元数据与当页方案摘要。"""
    async with db.transaction(), db.cursor() as cur:
        await cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        await cur.execute(
            "SELECT count(*) AS total FROM diag.portfolio_snapshot s "
            "WHERE s.user_id = %s AND s.deleted_at IS NULL",
            (user_id,),
        )
        count = await cur.fetchone()
        assert count is not None
        total = count["total"]
        pagination = make_pagination(page, total)
        if page.offset >= total:
            return {"items": [], "pagination": pagination}

        await cur.execute(
            """
            SELECT s.snapshot_id, s.created_at, s.resolved_as_of_date AS as_of_date,
                   s.resolved_intent, s.resolved_spec_version AS spec_version,
                   s.data_fingerprint, s.base_snapshot_id, s.status
            FROM diag.portfolio_snapshot s
            WHERE s.user_id = %s
              AND s.deleted_at IS NULL
            ORDER BY s.created_at DESC, s.snapshot_id DESC
            LIMIT %s OFFSET %s
            """,
            (user_id, page.limit, page.offset),
        )
        snapshots = await cur.fetchall()
        plans_by_snapshot: dict[UUID, list[dict[str, Any]]] = {
            row["snapshot_id"]: [] for row in snapshots
        }
        if plans_by_snapshot:
            await cur.execute(
                """
                SELECT snapshot_id, plan_index, plan_id, label,
                       jsonb_array_length(resolved_holdings) AS holding_count
                FROM diag.portfolio_plan
                WHERE snapshot_id = ANY(%s)
                ORDER BY snapshot_id, plan_index
                """,
                (list(plans_by_snapshot),),
            )
            for plan in await cur.fetchall():
                plans_by_snapshot[plan["snapshot_id"]].append(
                    {key: plan[key] for key in ("plan_id", "label", "holding_count")}
                )

        legacy_runs: dict[UUID, list[dict[str, Any]]] = {
            row["snapshot_id"]: [] for row in snapshots if row["status"] is None
        }
        if legacy_runs:
            await cur.execute(
                """
                SELECT DISTINCT ON (p.snapshot_id, p.plan_index) p.snapshot_id, r.status
                FROM diag.portfolio_plan p
                LEFT JOIN diag.snapshot_run sr
                       ON sr.snapshot_id = p.snapshot_id AND sr.plan_index = p.plan_index
                LEFT JOIN diag.diagnosis_run r ON r.run_id = sr.run_id
                WHERE p.snapshot_id = ANY(%s)
                ORDER BY p.snapshot_id, p.plan_index,
                         sr.created_at DESC NULLS LAST, sr.run_id DESC NULLS LAST
                """,
                (list(legacy_runs),),
            )
            for run in await cur.fetchall():
                legacy_runs[run["snapshot_id"]].append(run)

    for row in snapshots:
        snapshot_id = row["snapshot_id"]
        status = row.pop("status")
        if status is None:
            status = _aggregate_run_status(legacy_runs[snapshot_id])
            # 存量 V1 的普通完成结果沿用详情接口的部分成功状态。
            if status == "succeeded":
                status = "partially_succeeded"
        row.update(
            run_status=status,
            report_mode=_report_mode(row["resolved_intent"]),
            plans=plans_by_snapshot[snapshot_id],
        )
    return {"items": snapshots, "pagination": pagination}


async def _load_result(
    db: DictConnection, snapshot_id: UUID, *, user_id: str | None
) -> tuple[dict[str, Any], dict[str, str], set[str] | None]:
    """读取终态副本、兼容旧报告的行业标签，以及报告的发布准入集合。"""
    snapshot = await _load_snapshot(db, snapshot_id, user_id=user_id)
    frozen = snapshot.get("result_payload")
    if frozen is None:
        spec = await get_active_spec_version(db, snapshot["resolved_spec_version"])
        result, labels = await _assemble_result(db, snapshot, spec)
        return result, labels, None

    result = deepcopy(frozen)
    fields = result.get("publication")
    if publication.enabled.get():
        if fields is None:
            fields = await _publication_fields(db, result["data_fingerprint"])
        result["publication"] = await _publication_state(db, result["data_fingerprint"], fields)
        return result, {}, None

    result["publication"] = None
    admitted = set(fields["declared_metrics"]) if fields is not None else None
    return result, {}, admitted


async def _assemble_result(
    db: DictConnection,
    snapshot: dict[str, Any],
    spec: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """从关联 run 组装首次冻结结果，或兼容 7.5／7.6 旧快照。"""
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT DISTINCT ON (p.plan_index)
                   p.plan_index, p.plan_id, p.label, p.weight_mode, p.input_context,
                   r.status, r.payload, r.data_quality
            FROM diag.portfolio_plan p
            LEFT JOIN diag.snapshot_run sr
                   ON sr.snapshot_id = p.snapshot_id AND sr.plan_index = p.plan_index
            LEFT JOIN diag.diagnosis_run r ON r.run_id = sr.run_id
            WHERE p.snapshot_id = %s
            ORDER BY p.plan_index, sr.created_at DESC NULLS LAST, sr.run_id DESC NULLS LAST
            """,
            (snapshot["snapshot_id"],),
        )
        rows = list(await cur.fetchall())
    fingerprint = snapshot["data_fingerprint"]
    fields = await _publication_fields(db, fingerprint) if publication.enabled.get() else None
    result = presentation.assemble(
        snapshot,
        spec,
        rows,
        _aggregate_run_status(rows),
        report_mode=_report_mode,
        admitted=set(fields["declared_metrics"]) if fields is not None else None,
    )
    if fields is not None:
        model_facts = next(
            (
                (r["data_quality"] or {}).get("model")
                for r in rows
                if (r["data_quality"] or {}).get("model")
            ),
            None,
        )
        result["publication"] = await _publication_state(
            db,
            fingerprint,
            {
                **fields,
                "model_run_id": model_facts.get("run_id") if model_facts else None,
                "calibrated": model_facts.get("calibrated") if model_facts else None,
                "units_evidence": model_facts.get("units_evidence") if model_facts else None,
            },
        )
        if model_facts and model_facts.get("calibrated") is False and "disclosures" in result:
            admitted_scope = result["publication"]["scope_type"]
            boundary = (
                "已验收证券清单内的完整组合"
                if admitted_scope == "security_universe"
                else "指定组合"
            )
            names = {
                "annual_variance": "年化方差",
                "volatility": "前瞻年化波动率",
                "daily_prediction_volatility": "单日预测波动率",
                "risk_contribution": "个股风险贡献",
                "risk_contribution_ratio": "风险贡献占比",
                "marginal_risk_contribution": "边际风险贡献",
                "l3_effective_count": "风险有效持仓数 L3",
                "l4_effective_count": "风险源方差集中度 L4",
                "l4_market_source_share": "市场风险源占比",
                "l4_largest_source": "最大风险源占比",
                "style_exposure": "16 维风格暴露",
                "model_correlation": "模型相关性",
            }
            metrics = result["publication"]["declared_metrics"]
            coverage = "、".join(names.get(str(k), str(k)) for k in metrics) or "无已准入模型指标"
            disclosure = (
                f"风险模型 calibrated=false；本次仅覆盖{boundary}、指定单日的"
                f"{coverage}，全区间未校准。"
            )
            for items in (
                result["disclosures"],
                result["data_quality"]["forced_disclosures"],
            ):
                if disclosure not in items:
                    items.append(disclosure)

    labels: dict[str, str] = {}
    for row in rows:
        labels.update((row["data_quality"] or {}).get("industry_names") or {})
    return result, labels


async def get_result(
    db: DictConnection, snapshot_id: UUID, *, user_id: str | None
) -> dict[str, Any]:
    """``GET /snapshots/{id}/result``：组装全量 ``DiagnosisResult`` 或进度。"""
    result, _, _ = await _load_result(db, snapshot_id, user_id=user_id)
    return result


async def get_data_quality(
    db: DictConnection, snapshot_id: UUID, *, user_id: str | None
) -> dict[str, Any]:
    """``GET /snapshots/{id}/data-quality``：单独取降级清单与强制声明。"""
    result = await get_result(db, snapshot_id, user_id=user_id)
    if result["run_status"] in ("pending", "running"):
        return result
    return presentation.data_quality(result)


async def get_report(
    db: DictConnection,
    snapshot_id: UUID,
    *,
    user_id: str | None,
    user_level: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """只读取已固定的终态，渲染偏好不进入计算或缓存。"""
    result, labels, admitted = await _load_result(db, snapshot_id, user_id=user_id)
    return presentation.report(
        result, user_level or "retail", industry_labels=labels, detail=detail, admitted=admitted
    )


# ===========================================================================
# 分享
# ===========================================================================


async def delete_snapshot(db: DictConnection, snapshot_id: UUID, *, user_id: str) -> dict[str, str]:
    """软删除当前用户拥有的历史快照，并在同事务内撤销全部关联有效分享。

    锁序固定为 ``diag.portfolio_snapshot (FOR UPDATE)`` -> ``diag.share_token``，
    与 ``create_share_token`` / ``recompute_snapshot`` 的 ``FOR SHARE OF s`` 互斥且无环。
    本人重复删除沿用首次 ``deleted_at`` 幂等返回；联动撤销不计入用户主动撤销埋点。
    """
    async with db.transaction(), db.cursor() as cur:
        await cur.execute(
            """
            SELECT snapshot_id, user_id, deleted_at
            FROM diag.portfolio_snapshot
            WHERE snapshot_id = %s
            FOR UPDATE
            """,
            (snapshot_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFound(f"snapshot not found: {snapshot_id}")
        owner = row["user_id"]
        if owner is None or str(owner) != user_id:
            raise Forbidden("no permission to delete this snapshot")
        deleted_at = row["deleted_at"]
        if deleted_at is None:
            await cur.execute(
                """
                UPDATE diag.portfolio_snapshot
                SET deleted_at = now()
                WHERE snapshot_id = %s
                RETURNING snapshot_id, deleted_at
                """,
                (snapshot_id,),
            )
            updated = await cur.fetchone()
            if updated is None:
                raise RuntimeError("snapshot soft delete returned no row")
            deleted_at = updated["deleted_at"]
            await cur.execute(
                """
                UPDATE diag.share_token
                SET revoked_at = now()
                WHERE snapshot_id = %s
                  AND revoked_at IS NULL
                """,
                (snapshot_id,),
            )
        return {
            "snapshot_id": str(row["snapshot_id"]),
            "deleted_at": deleted_at.isoformat(),
        }


async def create_share_token(
    db: DictConnection,
    snapshot_id: UUID,
    *,
    user_id: str | None,
    ttl_days: int = 30,
) -> dict[str, str]:
    """``POST /snapshots/{id}/share``：建一个只能访问 /report 的分享凭证。

    在事务内先对 ``diag.portfolio_snapshot`` 加 ``FOR SHARE OF s`` 行锁，
    保证与 ``delete_snapshot`` 严格串行：先删则此处返 404，先建则删除事务一并撤销。
    """
    async with db.transaction():
        await _load_snapshot(db, snapshot_id, user_id=user_id, lock="share")
        token = uuid4().hex + uuid4().hex[:16]  # 48 hex chars
        async with db.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO diag.share_token (token, snapshot_id, created_by, expires_at)
                VALUES (%s, %s, %s, now() + make_interval(days => %s))
                RETURNING token, expires_at
                """,
                (token, snapshot_id, user_id, ttl_days),
            )
            row = await cur.fetchone()
        if row is None:
            raise RuntimeError("share token insert returned no row")
        return {"token": row["token"], "expires_at": row["expires_at"].isoformat()}


_last_revoked_share_meta: ContextVar[tuple[UUID | None, bool] | None] = ContextVar(
    "diagnosis_last_revoked_share_meta", default=None
)


def reset_last_revoked_share_meta() -> None:
    """路由层在调用 ``revoke_share_token`` 前清零本次请求的撤销元信息。"""
    _last_revoked_share_meta.set(None)


def consume_last_revoked_share_meta() -> tuple[UUID | None, bool] | None:
    """取出并清空最近一次 ``revoke_share_token`` 的 ``(snapshot_id, newly_revoked)``。"""
    meta = _last_revoked_share_meta.get()
    _last_revoked_share_meta.set(None)
    return meta


async def revoke_share_token(db: DictConnection, token: str, *, user_id: str) -> dict[str, str]:
    """锁定分享凭证并校验归属，重复撤销沿用首次撤销时间。"""
    async with db.transaction(), db.cursor() as cur:
        await cur.execute(
            """
            SELECT t.token, t.snapshot_id, t.created_by, t.revoked_at,
                   s.user_id AS snapshot_user_id
            FROM diag.share_token t
            JOIN diag.portfolio_snapshot s ON s.snapshot_id = t.snapshot_id
            WHERE t.token = %s
            FOR UPDATE OF t
            """,
            (token,),
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFound("share token not found")
        owner = row["snapshot_user_id"]
        if owner is None:
            owner = row["created_by"]
        if owner is None or str(owner) != user_id:
            raise Forbidden("share token belongs to another user")
        raw_snapshot_id = row.get("snapshot_id")
        snapshot_id = (
            raw_snapshot_id
            if isinstance(raw_snapshot_id, UUID)
            else (UUID(str(raw_snapshot_id)) if raw_snapshot_id is not None else None)
        )
        newly_revoked = row["revoked_at"] is None
        if newly_revoked:
            await cur.execute(
                """
                UPDATE diag.share_token SET revoked_at = now()
                WHERE token = %s RETURNING token, revoked_at
                """,
                (token,),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError("share token update returned no row")
        result = {"token": row["token"], "revoked_at": row["revoked_at"].isoformat()}
    _last_revoked_share_meta.set((snapshot_id, newly_revoked))
    return result


async def get_shared_report(db: DictConnection, token: str) -> dict[str, Any]:
    """``GET /share/{token}/report``：token 只换报告，不暴露 /result 全量指标。"""
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT snapshot_id, expires_at, revoked_at FROM diag.share_token WHERE token = %s",
            (token,),
        )
        row = await cur.fetchone()
    if row is None:
        raise NotFound("share token not found")
    if row["revoked_at"] is not None:
        raise NotFound("share token revoked")
    if row["expires_at"] < datetime.now(row["expires_at"].tzinfo):
        raise NotFound("share token expired")

    snapshot_id = row["snapshot_id"]
    # 分享链接绕过归属校验是刻意的：token 本身就是授权凭证，因此只能换 /report；
    # 同时校验快照未软删除，形成与删除联动撤销的双重防线。
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT user_id FROM diag.portfolio_snapshot "
            "WHERE snapshot_id = %s AND deleted_at IS NULL",
            (snapshot_id,),
        )
        owner = await cur.fetchone()
    if owner is None:
        raise NotFound("snapshot not found")
    owner_id = owner["user_id"]
    return await get_report(db, snapshot_id, user_id=str(owner_id) if owner_id else None)


_EXCHANGE_PREFIX_RE = re.compile(r"^(SH|SZ)(\d{1,6})$")
_EXCHANGE_HINT_MAP: dict[str, str] = {"SH": "XSHG", "SZ": "XSHE"}


def _escape_like(text: str) -> str:
    """转义 SQL LIKE 通配符，防止用户输入 % / _ / \\ 触发全表扫描或意外通配。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search_instruments(
    db: DictConnection,
    query: str,
    *,
    limit: int = 10,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """``GET /instruments/search`` 按代码、简称或拼音缩写搜索在市沪深 A 股。

    匹配优先级为代码精确 → 代码前缀或拼音精确 → 简称或拼音前缀 → 模糊子串，同档按代码升序。
    仅返回诊断一期范围内的在市沪深 A 股个股（排除北交所、B 股、已退市及非股票资产），
    使用显式上海时区日期判断退市边界。
    """
    raw = query.strip()
    if not raw:
        return []
    capped = max(1, min(int(limit), 50))
    today = as_of or _today()
    upper = raw.upper()
    prefix_match = _EXCHANGE_PREFIX_RE.fullmatch(upper)
    if prefix_match:
        exchanges = [_EXCHANGE_HINT_MAP[prefix_match.group(1)]]
        code_query = prefix_match.group(2)
    else:
        exchanges = sorted(SUPPORTED_EXCHANGES)
        code_query = upper

    escaped_code = _escape_like(code_query)
    escaped_name = _escape_like(raw)
    code_prefix = f"{escaped_code}%"
    code_fuzzy = f"%{escaped_code}%"
    name_prefix = f"{escaped_name}%"
    name_fuzzy = f"%{escaped_name}%"
    cnspell_exact = upper
    escaped_cnspell = _escape_like(upper)
    cnspell_prefix = f"{escaped_cnspell}%"
    cnspell_fuzzy = f"%{escaped_cnspell}%"

    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT i.instrument_id,
                   i.symbol,
                   split_part(i.symbol, '.', 1) AS code,
                   COALESCE(i.name, i.symbol) AS name,
                   i.exchange
            FROM meta.instruments AS i
            LEFT JOIN meta.stock_profile AS sp ON sp.instrument_id = i.instrument_id
            WHERE i.asset = 'stock'
              AND i.exchange = ANY(%s)
              AND i.status = 'active'
              AND (i.delist_date IS NULL OR i.delist_date > %s)
              AND i.symbol !~ '^(900[0-9]{3}\\.SH|200[0-9]{3}\\.SZ|201872\\.SZ)$'
              AND (
                  i.symbol ILIKE %s ESCAPE '\\'
                  OR COALESCE(i.name, '') ILIKE %s ESCAPE '\\'
                  OR BTRIM(COALESCE(sp.cnspell, '')) ILIKE %s ESCAPE '\\'
              )
            ORDER BY
                CASE
                    WHEN UPPER(i.symbol) = %s OR split_part(UPPER(i.symbol), '.', 1) = %s THEN 0
                    WHEN i.symbol ILIKE %s ESCAPE '\\'
                      OR UPPER(BTRIM(COALESCE(sp.cnspell, ''))) = %s THEN 1
                    WHEN COALESCE(i.name, '') ILIKE %s ESCAPE '\\'
                      OR BTRIM(COALESCE(sp.cnspell, '')) ILIKE %s ESCAPE '\\' THEN 2
                    ELSE 3
                END,
                i.symbol ASC
            LIMIT %s
            """,
            (
                exchanges,
                today,
                code_fuzzy,
                name_fuzzy,
                cnspell_fuzzy,
                code_query,
                code_query,
                code_prefix,
                cnspell_exact,
                name_prefix,
                cnspell_prefix,
                capped,
            ),
        )
        rows = await cur.fetchall()
    return [
        {
            "instrument_id": int(row["instrument_id"]),
            "symbol": str(row["symbol"]),
            "code": str(row["code"]),
            "name": str(row["name"]),
            "exchange": str(row["exchange"]),
        }
        for row in rows
    ]


__all__ = [
    "PAYLOAD_SCHEMA_VERSION",
    "BaseDataVersionUnavailableError",
    "create_share_token",
    "create_snapshot",
    "delete_snapshot",
    "get_active_spec_version",
    "get_data_quality",
    "get_data_version",
    "get_report",
    "get_result",
    "get_shared_report",
    "list_spec_versions",
    "recompute_snapshot",
    "search_instruments",
]
