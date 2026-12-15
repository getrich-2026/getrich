"""DS06 米筐分红与送转归一化、切片入库和回读。"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Context, Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import psycopg
from psycopg.pq import TransactionStatus

from gr_data.common.contracts.base import TableContract
from gr_data.common.ownership import OwnershipManager
from gr_data.common.replay_evidence import (
    DIVIDEND_SIGNATURE_BY_SOURCE_SQL,
    REPLAY_LOCK,
    RQ_COVERAGE_START,
    DividendEvent,
    ReplayMember,
    compute_dividend_event_digest,
    compute_stock_slice_sha256,
)
from gr_data.ingest.ricequant.riskmodel import _instrument_ids
from gr_data.raw.ricequant.dividend_capture import read_rq_dividend_batch


_QUARTER_ENDS = ((3, 31), (6, 30), (9, 30), (12, 31))


_EVENT_KEY = ("instrument_id", "period_end", "implementation_date", "raw_sha256")
_COVERAGE_KEY = ("instrument_id", "raw_sha256")
DATASET_CONTRACTS = {
    "rq_dividend": (
        TableContract(
            "finance",
            "dividend",
            (
                *_EVENT_KEY,
                "record_date",
                "ex_date",
                "pay_date",
                "share_listing_date",
                "cash_per_share",
                "shares_per_share",
                "source",
            ),
            _EVENT_KEY,
        ),
        TableContract(
            "finance",
            "dividend_coverage",
            (*_COVERAGE_KEY, "through_date", "observed_at", "source"),
            _COVERAGE_KEY,
        ),
    ),
}


def _date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError("Invalid RiceQuant event date")


def _optional_date(value: object) -> date | None:
    return None if value is None else _date(value)


def _quarter(value: object) -> date:
    match = re.fullmatch(r"([0-9]{4})q([1-4])", str(value))
    if match is None:
        raise ValueError("Missing or invalid RiceQuant dividend quarter")
    return date(int(match[1]), *_QUARTER_ENDS[int(match[2]) - 1])


def _number(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid RiceQuant distribution amount") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid RiceQuant distribution amount")
    return result


def normalize_rq_dividends(
    frames: dict[str, pl.DataFrame], *, through_date: date
) -> dict[str, list[DividendEvent]]:
    """先确定送转归属，再按实施公告日截断。"""
    # 固定 Decimal 精度使切片可复现。
    decimal = Context(prec=50)
    events: dict[str, dict[tuple[date, date], DividendEvent]] = defaultdict(dict)
    for row in frames["dividend"].iter_rows(named=True):
        code = row["order_book_id"]
        ex = _date(row["ex_dividend_date"])
        if ex < RQ_COVERAGE_START:
            continue
        implementation = _date(row["declaration_announcement_date"])
        period = _quarter(row["quarter"])
        record = _optional_date(row["book_closure_date"])
        pay = _optional_date(row["payable_date"])
        lot = _number(row["round_lot"])
        if lot <= 0:
            raise ValueError("Invalid RiceQuant dividend round lot")
        cash = decimal.divide(_number(row["dividend_cash_before_tax"]), lot)
        key = (period, implementation)
        prior = events[code].get(key)
        if prior is not None:
            if prior[2:5] != (record, ex, pay):
                raise ValueError(f"Conflicting RiceQuant dividend dates: {code} {key}")
            assert prior[6] is not None
            cash = decimal.add(cash, prior[6])
        events[code][key] = (period, implementation, record, ex, pay, None, cash, None)

    info: dict[tuple[str, date], list[dict]] = defaultdict(list)
    for row in frames["dividend_info"].iter_rows(named=True):
        if row["event_procedure"] == "方案实施":
            ex = _optional_date(row["ex_dividend_date"])
            if ex is None:
                info_date = _optional_date(row["info_date"])
                if info_date is not None:
                    if info_date < RQ_COVERAGE_START:
                        continue
                else:
                    effective = _optional_date(row["effective_date"])
                    if effective is not None and effective < date(RQ_COVERAGE_START.year - 1, 1, 1):
                        continue
                if row["special_dividend"] is False and (
                    "share" in str(row["dividend_type"])
                    or any(
                        _number(row[field] or 0) > 0
                        for field in ("dividend_bonus_share", "dividend_transferred_share")
                    )
                ):
                    raise ValueError("Missing ex-date for RiceQuant implemented share plan")
                continue
            if ex >= RQ_COVERAGE_START:
                info[row["order_book_id"], ex].append(row)

    seen_splits: set[tuple[str, date]] = set()
    for row in frames["split"].iter_rows(named=True):
        code = row["order_book_id"]
        ex = _date(row["ex_dividend_date"])
        if ex < RQ_COVERAGE_START:
            continue
        if (code, ex) in seen_splits:
            raise ValueError(f"Duplicate RiceQuant split: {code} {ex}")
        seen_splits.add((code, ex))
        before = _number(row["split_coefficient_from"])
        after = _number(row["split_coefficient_to"])
        if not 0 < before < after:
            raise ValueError(f"Non-positive RiceQuant split: {code} {ex}")
        shares = decimal.subtract(decimal.divide(after, before), Decimal(1))
        listing = _date(row["payable_date"])
        record = _optional_date(row["book_closure_date"])
        candidates = []
        for plan in info[code, ex]:
            if plan["special_dividend"] is not False or "share" not in str(plan["dividend_type"]):
                continue
            amount = sum(
                _number(plan[field] or 0)
                for field in ("dividend_bonus_share", "dividend_transferred_share")
            )
            if decimal.divide(amount, Decimal(10)) != shares:
                continue
            # 真实转增（如重整计划/其他分红/对价）的 effective_date 可为非季末日，仅校验合法日期。
            candidates.append((_date(plan["effective_date"]), _date(plan["info_date"])))
        if len(candidates) != 1:
            raise ValueError(f"Expected unique RiceQuant split implementation: {code} {ex}")
        key = candidates[0]
        cash_event = events[code].get(key)
        if cash_event is None:
            events[code][key] = (*key, record, ex, None, listing, None, shares)
        elif cash_event[3] == ex and cash_event[7] is None:
            cash_record = cash_event[2]
            if cash_record and record and cash_record != record:
                raise ValueError(f"Conflicting RiceQuant record dates: {code} {key}")
            record = cash_record or record
            events[code][key] = (*key, record, ex, cash_event[4], listing, cash_event[6], shares)
        else:
            raise ValueError(f"Conflicting RiceQuant cash and split events: {code} {key}")

    return {
        code: [rows[key] for key in sorted(rows) if key[1] <= through_date]
        for code, rows in events.items()
    }


def import_rq_dividends(
    conn: psycopg.Connection, directory: Path, *, through_date: date
) -> dict[str, ReplayMember]:
    """在外层事务中导入并回读逐股切片。"""
    proof, frames, observed = read_rq_dividend_batch(directory)
    if (
        not RQ_COVERAGE_START
        <= through_date
        < observed.astimezone(ZoneInfo("Asia/Shanghai")).date()
    ):
        raise ValueError("RiceQuant dividend cutoff is outside the admitted window")
    events = normalize_rq_dividends(frames, through_date=through_date)
    ids = proof["order_book_ids"]
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("RiceQuant dividend import requires an outer transaction")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (REPLAY_LOCK,))
        cur.execute("LOCK TABLE ops.table_ownership IN SHARE ROW EXCLUSIVE MODE")
        ownership = OwnershipManager(conn)
        for contract in DATASET_CONTRACTS["rq_dividend"]:
            target = contract.qualified
            owner = ownership.owner(target)
            if owner is None:
                ownership.claim(target, "ricequant", force=False)
            else:
                ownership.check(target, "ricequant")
        instrument_ids = _instrument_ids(conn, ids)
        result = {}
        coverage_sql = """
            SELECT source FROM finance.dividend_coverage WHERE instrument_id=%s AND raw_sha256=%s
        """
        for code, iid in zip(ids, instrument_ids, strict=True):
            stock_events = events.get(code, [])
            stock_sha = compute_stock_slice_sha256(iid, stock_events)
            expected_digest = compute_dividend_event_digest(stock_events)
            params = (iid, stock_sha)
            prior = cur.execute(coverage_sql, params).fetchone()
            if prior is None:
                cur.executemany(
                    """INSERT INTO finance.dividend
                       (instrument_id,period_end,implementation_date,record_date,ex_date,pay_date,
                        share_listing_date,cash_per_share,shares_per_share,source,raw_sha256)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'ricequant',%s)""",
                    [(iid, *event, stock_sha) for event in stock_events],
                )
                cur.execute(
                    """INSERT INTO finance.dividend_coverage
                       (instrument_id,raw_sha256,through_date,observed_at,source)
                       VALUES (%s,%s,%s,%s,'ricequant')
                       ON CONFLICT (instrument_id,raw_sha256) DO NOTHING""",
                    (*params, through_date, observed),
                )
                prior = cur.execute(coverage_sql, params).fetchone()
            if prior != ("ricequant",):
                raise ValueError(f"RiceQuant coverage source mismatch for {code}")
            cur.execute(DIVIDEND_SIGNATURE_BY_SOURCE_SQL, (*params, "ricequant"))
            if cur.fetchone() != (len(stock_events), expected_digest):
                raise ValueError(f"RiceQuant stored event signature mismatch for {code}")
            result[code] = iid, stock_sha, len(stock_events), expected_digest, None
    return result
