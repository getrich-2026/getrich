from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import polars as pl
import pytest
from gr_data.common.replay_evidence import compute_stock_slice_sha256
from gr_data.ingest.ricequant.replay_actions import import_rq_dividends, normalize_rq_dividends
from gr_data.raw.ricequant.dividend_capture import capture_rq_dividends, read_rq_dividend_batch


CODE = "300750.XSHE"
THROUGH = date(2024, 5, 7)


BASE = {"order_book_id": CODE, "ex_dividend_date": "2024-05-10"}
CASH = dict(
    BASE,
    quarter="2023q4",
    declaration_announcement_date="2024-05-06",
    book_closure_date="2024-05-09",
    payable_date="2024-05-10",
    dividend_cash_before_tax="20.11",
    round_lot=10,
)
SPLIT = dict(
    BASE,
    book_closure_date="2024-05-09",
    payable_date="2024-05-13",
    split_coefficient_from=10,
    split_coefficient_to=12,
)
INFO = dict(
    BASE,
    event_procedure="方案实施",
    info_date="2024-05-06",
    effective_date="2023-12-31",
    special_dividend=False,
    dividend_type="transferred share",
    dividend_bonus_share=None,
    dividend_transferred_share=2,
)
SPECIAL = dict(CASH, dividend_cash_before_tax="30.17")


def normalize(cash=(), split=(), info=(), through=THROUGH):
    frames = dict(
        dividend=pl.DataFrame(cash), split=pl.DataFrame(split), dividend_info=pl.DataFrame(info)
    )
    return normalize_rq_dividends(frames, through_date=through)[CODE]


def test_cash_merge_preserves_future_ex_and_listing():
    (row,) = normalize([CASH, SPECIAL], [SPLIT], [INFO])
    assert row == (
        date(2023, 12, 31),
        date(2024, 5, 6),
        date(2024, 5, 9),
        date(2024, 5, 10),
        date(2024, 5, 10),
        date(2024, 5, 13),
        Decimal("5.028"),
        Decimal("0.2"),
    )

    second = (date(2022, 12, 31), *row[1:])
    assert compute_stock_slice_sha256(42, [row, second]) == compute_stock_slice_sha256(
        42, [second, (*row[:6], Decimal("5.02800"), row[7])]
    )
    assert compute_stock_slice_sha256(42, []) != compute_stock_slice_sha256(43, [])
    assert normalize([dict(CASH, book_closure_date=None)], [SPLIT], [INFO])[0][2] == row[2]
    with pytest.raises(ValueError, match="Conflicting RiceQuant record dates"):
        normalize([CASH], [dict(SPLIT, book_closure_date="2024-05-08")], [INFO])


@pytest.mark.parametrize("field", ["payable_date", "book_closure_date", "ex_dividend_date"])
def test_dividend_date_conflicts(field):
    with pytest.raises(ValueError, match="Conflicting"):
        normalize([CASH, CASH | {field: "2024-05-11"}])


def test_coverage_boundary_and_cutoff():
    early = dict(
        CASH,
        ex_dividend_date="2018-01-01",
        quarter="2017q3",
        declaration_announcement_date="2017-12-31",
    )
    rows = normalize(
        [
            early,
            dict(early, ex_dividend_date="2017-12-31", quarter=None),
            dict(CASH, declaration_announcement_date="2024-05-08"),
        ]
    )
    assert [row[3] for row in rows] == [date(2018, 1, 1)]
    with pytest.raises(ValueError, match="quarter"):
        normalize([dict(CASH, quarter=None)])


@pytest.mark.parametrize(
    ("plans", "pattern"),
    [
        ([], "unique"),
        ([INFO, INFO], "unique"),
        ([dict(INFO, special_dividend=True)], "unique"),
        ([dict(INFO, effective_date=None)], "Invalid RiceQuant event date"),
        ([dict(INFO, effective_date="not-a-date")], "Invalid isoformat string"),
    ],
)
def test_pure_split_rejects_invalid_plan(plans, pattern):
    with pytest.raises(ValueError, match=pattern):
        normalize(split=[SPLIT], info=plans)


def test_dividend_info_skips_missing_ex_date_but_split_still_requires_match():
    no_ex_cash = dict(
        INFO,
        ex_dividend_date=None,
        dividend_type="cash only",
        dividend_transferred_share=None,
    )
    early_no_ex_share = dict(
        INFO,
        order_book_id="000001.XSHE",
        ex_dividend_date=None,
        effective_date="2016-12-31",
        info_date="2017-05-01",
    )
    (row,) = normalize(split=[SPLIT], info=[early_no_ex_share, no_ex_cash, INFO])
    assert row[:2] == (date(2023, 12, 31), date(2024, 5, 6))
    assert row[-1] == Decimal("0.2")

    # 覆盖期内携带送转权益的实施方案缺 ex_dividend_date 时，即使 rq_split 同步缺失也必须拦截。
    with pytest.raises(ValueError, match="Missing ex-date"):
        normalize(split=[], info=[dict(INFO, ex_dividend_date=None)])

    with pytest.raises(ValueError, match="Missing ex-date"):
        normalize(split=[SPLIT], info=[dict(INFO, ex_dividend_date=None)])

    # 若存在真实 split 但对应的 dividend_info 方案为非送转/缺失，唯一匹配门禁仍兜底拦截。
    with pytest.raises(ValueError, match="unique"):
        normalize(split=[SPLIT], info=[no_ex_cash])

    for bad_ex in ("", "not-a-date"):
        with pytest.raises(ValueError, match="isoformat"):
            normalize(split=[SPLIT], info=[dict(INFO, ex_dividend_date=bad_ex)])


def test_split_accepts_non_quarter_end_effective_date():
    same_day_split = dict(SPLIT, payable_date="2024-05-10")
    restructure = dict(INFO, effective_date="2024-04-18", info_date="2024-05-06")
    (row,) = normalize(split=[same_day_split], info=[restructure])
    assert row[:2] == (date(2024, 4, 18), date(2024, 5, 6))
    assert row[2:] == (
        date(2024, 5, 9),
        date(2024, 5, 10),
        None,
        date(2024, 5, 10),
        None,
        Decimal("0.2"),
    )

    # 同除权日下季末现金分红与非季末转增各自保留，摘要可稳定计算，且严格按 info_date 截断。
    combined = normalize([CASH], [same_day_split], [restructure])
    assert [item[:2] for item in combined] == [
        (date(2023, 12, 31), date(2024, 5, 6)),
        (date(2024, 4, 18), date(2024, 5, 6)),
    ]
    assert compute_stock_slice_sha256(42, combined) == compute_stock_slice_sha256(
        42, list(reversed(combined))
    )
    future_restructure = dict(restructure, info_date="2024-05-08")
    assert normalize([CASH], [same_day_split], [future_restructure], through=THROUGH) == [
        combined[0]
    ]


def test_pure_split_uses_implemented_quarter():
    (row,) = normalize(split=[SPLIT], info=[dict(INFO, event_procedure="预案"), INFO])
    assert row[:2] == (date(2023, 12, 31), date(2024, 5, 6))
    assert row[4:] == (None, date(2024, 5, 13), None, Decimal("0.2"))
    for splits in ([SPLIT, SPLIT], [dict(SPLIT, split_coefficient_to=9)]):
        with pytest.raises(ValueError, match="Duplicate|Non-positive"):
            normalize(split=splits, info=[INFO])


def test_split_uses_full_same_day_cash_set_before_cutoff():
    later = dict(CASH, quarter="2024q1", declaration_announcement_date="2024-05-08")
    plan = dict(INFO, effective_date="2024-03-31", info_date="2024-05-08")
    cash_only = dict(INFO, dividend_type="cash only", dividend_transferred_share=None)
    for cash, info in (([CASH, later], [plan]), ([CASH], [cash_only, plan])):
        assert [row[-1] for row in normalize(cash, [SPLIT], info)] == [None]
        rows = normalize(cash, [SPLIT], info, date(2024, 5, 8))
        assert [row[-1] for row in rows] == [None, Decimal("0.2")]
    for info in ([], [INFO, plan]):
        with pytest.raises(ValueError, match="unique"):
            normalize([CASH, later], [SPLIT], info)


class _Feed:
    def __init__(self, rows):
        self.rows = rows

    def validate_dividend_ids(self, _ids):
        pass

    def get_quota(self):
        return {"bytes_limit": 0, "bytes_used": 0}

    def get_dividend(self, _ids):
        return pd.DataFrame(self.rows)

    def get_split(self, _ids):
        return None

    get_dividend_info = get_split


def _stock(conn, code, *, listed=None):
    return conn.execute(
        """INSERT INTO meta.instruments (symbol,asset,exchange,list_date)
           VALUES (%s,'stock','XSHE',%s) RETURNING instrument_id""",
        (code[:6] + ".SZ", listed),
    ).fetchone()[0]


def test_committed_dividend_revisions(pg_conn, pg_dsn, tmp_raw_root):
    from pathlib import Path
    from runpy import run_path
    from uuid import uuid4

    import psycopg
    from gr_data.common.ricequant_specs import ContractViolationError

    ddl = run_path(str(Path(__file__).parents[3] / "gr-db/tests/test_replay_universe_ddl_pg.py"))
    insert, publish = ddl["_insert"], ddl["_publication"]
    publish.__globals__["DAY"] = THROUGH
    codes = ["000001.XSHE", CODE]
    ids = [_stock(pg_conn, code, listed="2010-01-01") for code in codes]

    old_event = dict(
        CASH,
        ex_dividend_date="2022-05-10",
        payable_date="2022-05-10",
        book_closure_date="2022-05-09",
        declaration_announcement_date="2022-05-06",
        quarter="2021q4",
    )

    def capture_and_import(through=THROUGH):
        directory = capture_rq_dividends(feed, codes, tmp_raw_root)
        pg_conn.execute("SELECT 1")
        return directory, import_rq_dividends(pg_conn, directory, through_date=through)

    benchmarks = []
    key = "a" * 64
    for symbol in ddl["CSI"]:
        iid = ddl["_index"](pg_conn, symbol)
        ddl["_benchmark"](pg_conn, iid, day=THROUGH)
        benchmarks.append(dict(instrument_id=iid, symbol=symbol, version=key))
    retired = ddl["_stock"](pg_conn, "000003.SZ")
    insert(pg_conn, "market.stock_delisting", (retired, THROUGH, "tushare", key, "000003.SZ"))
    prefix = uuid4().hex

    def seal(label, captured):
        path, result = captured
        proof, _, _ = read_rq_dividend_batch(path)
        members = list(result.values())
        publish.__globals__["STAMP"] = proof["observed_at"]
        options = ddl["_replay_options"](members, benchmarks)
        publish(pg_conn, label, options)
        replay = options["replay"]
        ddl["_manifest"](
            pg_conn,
            label,
            universe=replay["universe_hash"],
            root=replay["members_hash"],
            count=len(members),
            batch=proof["batch_sha256"],
        )
        for member in members:
            ddl["_member"](pg_conn, label, member)
        ddl["_bind_all"](pg_conn, label, benchmarks)
        pg_conn.commit()
        with psycopg.connect(**pg_dsn) as reader:
            assert reader.execute(
                "SELECT diag.publication_is_valid(%s),diag.verify_replay_universe_seal(%s)",
                (label, label),
            ).fetchone() == (True, True)
        return result

    query = "SELECT observed_at,through_date FROM finance.dividend_coverage ORDER BY instrument_id"
    feed = _Feed([old_event, CASH, SPECIAL])
    original = seal(prefix + "old", capture_and_import())
    assert original["000001.XSHE"][2] == 0
    receipts = pg_conn.execute(query).fetchall()
    assert capture_and_import(date(2024, 5, 8))[1] == original
    assert pg_conn.execute(query).fetchall() == receipts

    feed.rows[0] = old_event | {"payable_date": "2022-05-12"}
    corrected = seal(prefix + "corrected", capture_and_import())
    feed.rows.pop(0)
    deleted = seal(prefix + "deleted", capture_and_import())
    assert len({result[CODE][1] for result in (original, corrected, deleted)}) == 3
    with psycopg.connect(**pg_dsn) as reader:
        events = reader.execute(
            """SELECT m.data_version_id,d.period_end,d.pay_date FROM diag.replay_universe_member m
               JOIN finance.dividend d ON (d.instrument_id,d.raw_sha256)=
                 (m.instrument_id,m.dividend_raw_sha256)
               WHERE m.data_version_id LIKE %s ORDER BY 1,2""",
            (prefix + "%",),
        ).fetchall()
        recent = (date(2023, 12, 31), date(2024, 5, 10))
        old_period = date(2021, 12, 31)
        assert events == [
            (prefix + "corrected", old_period, date(2022, 5, 12)),
            (prefix + "corrected", *recent),
            (prefix + "deleted", *recent),
            (prefix + "old", old_period, date(2022, 5, 10)),
            (prefix + "old", *recent),
        ]

    for code, iid in zip(codes, ids, strict=True):
        pg_conn.execute(
            "INSERT INTO meta.symbol_map VALUES (%s,'tushare',%s)", (iid, code[:6] + ".SZ")
        )
    for code, iid in zip(codes, reversed(ids), strict=True):
        pg_conn.execute("INSERT INTO meta.symbol_map VALUES (%s,'ricequant',%s)", (iid, code))
    with pytest.raises(ContractViolationError, match="Conflicting"):
        capture_and_import()


@pytest.mark.parametrize("source", ["tushare", "ricequant"])
def test_reuse_rejects_foreign_coverage_or_corrupt_event(pg_conn, tmp_raw_root, source):
    iid = _stock(pg_conn, CODE)
    directory = capture_rq_dividends(_Feed([CASH]), [CODE], tmp_raw_root)
    digest = compute_stock_slice_sha256(iid, normalize([CASH]))
    pg_conn.execute(
        """INSERT INTO finance.dividend_coverage
           (instrument_id,raw_sha256,source,through_date,observed_at)
           VALUES (%s,%s,%s,%s,now())""",
        (iid, digest, source, THROUGH),
    )
    with pytest.raises(ValueError, match="source mismatch|signature mismatch"):
        import_rq_dividends(pg_conn, directory, through_date=THROUGH)
