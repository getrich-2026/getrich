from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl
import pytest
from gr_data.ingest.tushare.replay_actions import normalize_actions


def _row(**updates: object) -> dict:
    return {
        "ts_code": "000001.SZ",
        "end_date": "20241231",
        "imp_ann_date": "20250501",
        "ann_date": "20250401",
        "record_date": "20250506",
        "ex_date": "20250507",
        "pay_date": None,
        "div_listdate": None,
        "div_proc": "实施",
        "cash_div_tax": "0.123456",
        "stk_div": None,
        **updates,
    }


def test_same_distribution_appearing_under_two_proposals_is_counted_once() -> None:
    frame = pl.DataFrame(
        [
            _row(),
            _row(ann_date="20250402"),
            _row(div_proc="预案"),
            _row(div_proc="股东提议", imp_ann_date=None, ex_date=None, cash_div_tax=None),
            _row(div_proc="停止实施", imp_ann_date=None, ex_date=None),
            _row(div_proc="股东大会未通过", imp_ann_date=None, ex_date=None),
        ]
    )
    assert normalize_actions(frame, "dividend") == [
        (
            "000001.SZ",
            date(2024, 12, 31),
            date(2025, 5, 1),
            date(2025, 5, 6),
            date(2025, 5, 7),
            None,
            None,
            Decimal("0.123456"),
            None,
        )
    ]


@pytest.mark.parametrize("change", [{"cash_div_tax": "1.0"}, {"pay_date": "20250508"}])
def test_conflicting_terms_reject_whole_observation(change: dict) -> None:
    with pytest.raises(ValueError, match="Ambiguous"):
        normalize_actions(pl.DataFrame([_row(), _row(**change)]), "dividend")


@pytest.mark.parametrize(
    "change",
    [
        {"cash_div_tax": "NaN"},
        {"stk_div": "-1"},
        {"ex_date": "20251304"},
        {"imp_ann_date": None},
        {"div_proc": "unknown"},
    ],
)
def test_invalid_terms_fail_closed(change: dict) -> None:
    with pytest.raises(ValueError):
        normalize_actions(pl.DataFrame([_row(**change)]), "dividend")


def test_delisted_date_without_a_value_is_only_a_cutoff() -> None:
    frame = pl.DataFrame([{"ts_code": "603963.SH", "list_status": "D", "delist_date": "20250321"}])
    assert normalize_actions(frame, "stock_basic") == [("603963.SH", date(2025, 3, 21))]


def test_full_history_receipt_bound_to_bytes_and_null_terminal_page(tmp_path, monkeypatch) -> None:
    import json
    from hashlib import sha256

    import httpx
    from gr_data.common.paths import RawPaths
    from gr_data.ingest.tushare.replay_actions import read_dividend_coverage
    from gr_data.raw.tushare.dividend_capture import capture_dividend

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fields = body["fields"].split(",")
        items = [[_row().get(f) for f in fields]] if body["params"]["offset"] == 0 else []
        return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": items}})

    monkeypatch.setattr("gr_data.raw.tushare.dividend_capture.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        path = capture_dividend(client, "test", "000001.SZ", RawPaths(tmp_path))
    frame = pl.read_parquet(path)
    digest = sha256(path.read_bytes()).hexdigest()
    assert read_dividend_coverage(path, frame, digest)[0] == "000001.SZ"
    with pytest.raises(ValueError, match="Invalid full-history"):
        read_dividend_coverage(path, frame, "0" * 64)
    proof = json.loads(path.with_suffix(".coverage.json").read_text())
    proof["empty_page_offset"] = 0
    path.with_suffix(".coverage.json").write_text(json.dumps(proof))
    with pytest.raises(ValueError, match="Invalid full-history"):
        read_dividend_coverage(path, frame, digest)


def test_revised_implementation_notice_cannot_double_the_distribution() -> None:
    frame = pl.DataFrame([_row(), _row(imp_ann_date="20250502")])
    with pytest.raises(ValueError, match="Conflicting implementation"):
        normalize_actions(frame, "dividend")


def test_changed_observation_preserves_previously_admitted_dividend(pg_conn, tmp_path) -> None:
    import json
    from hashlib import sha256

    from gr_data.common.replay_evidence import DIVIDEND_SIGNATURE_SQL
    from gr_data.ingest.tushare.replay_actions import import_actions

    with pg_conn.cursor() as cur:
        cur.execute("""INSERT INTO meta.instruments(symbol,asset,exchange)
                       VALUES ('000001.SZ','stock','XSHE') RETURNING instrument_id""")
        iid = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO meta.symbol_map(instrument_id,source,source_symbol) "
            "VALUES (%s,'tushare','000001.SZ')",
            (iid,),
        )
    path = tmp_path / "dividend.parquet"
    for amount in ("0.2", "0.5"):
        frame = pl.DataFrame([_row(cash_div_tax=amount)])
        frame.write_parquet(path)
        digest = sha256(path.read_bytes()).hexdigest()
        path.with_suffix(".coverage.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "source": "tushare",
                    "dataset": "dividend",
                    "scope": "symbol_full_history",
                    "rows": 1,
                    "empty_page_offset": 1,
                    "symbol": "000001.SZ",
                    "observed_at": "2025-06-01T00:00:00Z",
                    "sha256": digest,
                }
            )
        )
        for _ in range(2):
            assert import_actions(pg_conn, path, "dividend") == 1
    with pg_conn.cursor() as cur:
        cur.execute(
            """SELECT d.cash_per_share FROM finance.dividend d
                       JOIN finance.dividend_coverage c USING(instrument_id,raw_sha256)
                       WHERE d.instrument_id=%s ORDER BY 1""",
            (iid,),
        )
        assert cur.fetchall() == [(Decimal(".2"),), (Decimal(".5"),)]
        cur.execute(DIVIDEND_SIGNATURE_SQL, (iid, digest))
        count, original = cur.fetchone()
        assert count == 1
        cur.execute(
            "UPDATE finance.dividend SET cash_per_share=1 WHERE instrument_id=%s AND raw_sha256=%s",
            (iid, digest),
        )
        cur.execute(DIVIDEND_SIGNATURE_SQL, (iid, digest))
        changed_count, changed = cur.fetchone()
        assert changed_count == 1 and changed != original
        cur.execute(
            "DELETE FROM finance.dividend WHERE instrument_id=%s AND raw_sha256=%s", (iid, digest)
        )
        cur.execute(DIVIDEND_SIGNATURE_SQL, (iid, digest))
        deleted_count, deleted = cur.fetchone()
        assert deleted_count == 0 and deleted != original


def test_delisted_universe_is_complete_before_proving_absence(tmp_path, monkeypatch) -> None:
    import json
    from hashlib import sha256

    import httpx
    from gr_data.common.paths import RawPaths
    from gr_data.ingest.tushare.replay_actions import read_delisting_coverage
    from gr_data.raw.tushare.dividend_capture import capture_delistings

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["params"]["list_status"] == "D"
        fields = body["fields"].split(",")
        rows = (
            [["603963.SH", "测试", "SSE", "D", "20100101", "20250321"]]
            if body["params"]["offset"] == 0
            else []
        )
        return httpx.Response(200, json={"code": 0, "data": {"fields": fields, "items": rows}})

    monkeypatch.setattr("gr_data.raw.tushare.dividend_capture.time.sleep", lambda _: None)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        path = capture_delistings(client, "test", RawPaths(tmp_path))
    frame = pl.read_parquet(path)
    digest = sha256(path.read_bytes()).hexdigest()
    assert read_delisting_coverage(path, frame, digest).utcoffset() is not None
    proof = json.loads(path.with_suffix(".coverage.json").read_bytes())
    assert proof["empty_page_offset"] == proof["rows"] == 1
    assert proof["query_params"] == {"list_status": "D", "limit": 100}
    with pytest.raises(ValueError, match="Invalid full-history"):
        read_delisting_coverage(path, frame.clear(), digest)


def test_import_admitted_delistings_filters_scope_audits_and_rejects_empty(
    pg_conn, tmp_path
) -> None:
    """退市全集及回填。"""
    import json
    from hashlib import sha256

    from gr_data.ingest.tushare.replay_actions import (
        import_admitted_delistings,
        rebuild_delisting_audit,
        write_delisting_audit,
    )

    with pg_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO meta.instruments(symbol,asset,exchange,status,delist_date)
            VALUES ('603963.SH','stock','XSHG','delisted','2025-03-21')
            RETURNING instrument_id
            """
        )
        delisted_iid = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO meta.symbol_map(instrument_id,source,source_symbol) "
            "VALUES (%s,'tushare','603963.SH')",
            (delisted_iid,),
        )

    from pathlib import Path

    def _write_delist(name: str, rows: list[dict[str, str]]) -> Path:
        p = tmp_path / name
        df = pl.DataFrame(rows)
        df.write_parquet(p)
        digest = sha256(p.read_bytes()).hexdigest()
        p.with_suffix(".coverage.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "source": "tushare",
                    "dataset": "stock_basic",
                    "scope": "all_delisted",
                    "list_status": "D",
                    "rows": len(rows),
                    "empty_page_offset": len(rows),
                    "observed_at": "2026-11-25T00:00:00Z",
                    "sha256": digest,
                }
            )
        )
        return p

    mixed_path = _write_delist(
        "delisted_mixed.parquet",
        [
            {"ts_code": "603963.SH", "list_status": "D", "delist_date": "20250321"},
            {"ts_code": "900901.SH", "list_status": "D", "delist_date": "20200101"},
            {"ts_code": "201872.SZ", "list_status": "D", "delist_date": "20181226"},
            {"ts_code": "430047.BJ", "list_status": "D", "delist_date": "20240101"},
        ],
    )
    with pg_conn.transaction(force_rollback=True):
        summary = import_admitted_delistings(pg_conn, mixed_path)
    with pytest.raises(ValueError, match="differs from the admitted set"):
        rebuild_delisting_audit(pg_conn, mixed_path)
    pg_conn.execute(
        "INSERT INTO market.stock_delisting VALUES (%s,'2025-03-21','tushare',%s)",
        (delisted_iid, summary["raw_sha256"]),
    )
    assert import_admitted_delistings(pg_conn, mixed_path) == summary
    assert summary["delisted_by_id"] == {str(delisted_iid): "2025-03-21"}
    pg_conn.commit()
    with pg_conn.transaction(force_rollback=True):
        pg_conn.execute("UPDATE meta.instruments SET delist_date='2025-03-22'")
        audit = rebuild_delisting_audit(pg_conn, mixed_path)
    assert audit == summary["audit_payload"]
    assert len(audit["out_of_scope"]) == 3
    receipt = tmp_path / "delist_audit.json"
    write_delisting_audit(receipt, audit)
    assert json.loads(receipt.read_bytes()) == audit
    from runpy import run_path

    ddl = run_path(str(Path(__file__).parents[3] / "gr-db/tests/test_replay_universe_ddl_pg.py"))
    with pg_conn.transaction(force_rollback=True):
        ddl["_publication"](pg_conn, "delist")
        ddl["_manifest"](pg_conn, "delist", delisting=summary["raw_sha256"])
        assert import_admitted_delistings(pg_conn, mixed_path) == summary
    # 全部不可写（仅有 B 股和未映射股）必须拒绝开放回放
    unwritable_path = _write_delist(
        "delisted_none.parquet",
        [
            {"ts_code": "900901.SH", "list_status": "D", "delist_date": "20200101"},
            {"ts_code": "600999.SH", "list_status": "D", "delist_date": "20230505"},
        ],
    )
    with pytest.raises(ValueError, match="Unmapped in-scope"):
        import_admitted_delistings(pg_conn, unwritable_path)


@pytest.mark.parametrize("case", ["rollback", "recover", "extra_stock"])
def test_audit_recovery_for_invalid_publication(tmp_path, monkeypatch, case):
    import json
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    import gr_data.diagnosis_daily as daily
    from gr_data.ingest.tushare import replay_actions
    from psycopg.pq import TransactionStatus

    @contextmanager
    def transaction():
        yield
        if case == "rollback":
            raise RuntimeError("commit failed")

    connect = MagicMock()
    conn = connect.return_value.__enter__.return_value
    conn.info.transaction_status = TransactionStatus.INTRANS
    conn.transaction = transaction
    data = dict(
        day="2024-01-01",
        history_start="2020-01-01",
        version_id="v",
        replay_bundle={"delisting": {"file": "raw.parquet"}},
    )
    monkeypatch.setattr(daily, "connect", connect)
    monkeypatch.setattr(daily, "_load", lambda _: (data, {}, None, None))
    monkeypatch.setattr(daily, "_row", lambda *args: {"valid": False})
    stock, day = "000001.SZ", date(2024, 1, 1)
    pl.DataFrame(dict(ts_code=[stock], list_status=["D"], delist_date=["20240101"])).write_parquet(
        tmp_path / "raw.parquet"
    )
    monkeypatch.setattr(replay_actions, "read_delisting_coverage", lambda *args: day)
    conn.cursor.return_value.__enter__.return_value.fetchall.return_value = [(stock, 1, day)]
    stored = [(1, day, stock)]
    if case == "extra_stock":
        stored.append((2, day, "000002.SZ"))
    conn.execute.return_value.fetchall.return_value = stored
    audit_path = tmp_path / "replay/delisting_audit.json"
    if case == "recover":
        assert daily.apply(MagicMock(), tmp_path)["status"] == "audit_recovered"
        assert json.loads(audit_path.read_bytes())["delisted_by_id"] == {"1": str(day)}
    else:
        error = RuntimeError if case == "rollback" else ValueError
        match = "commit failed" if case == "rollback" else "differs from the admitted set"
        with pytest.raises(error, match=match):
            daily.apply(MagicMock(), tmp_path)
        assert not audit_path.exists()
