"""显式一次性库与阶段A原件的事务验收；不默认触碰工作库。"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from gr_data.cli import _pg
from gr_data.config.pipeline import load_config
from gr_data.db.postgres.sync import connect
from gr_data.diagnosis_daily import apply, latest_publication, prepare
from gr_data.diagnosis_daily.evidence import digest, fingerprints
from gr_tools.config import load_environment


@pytest.fixture
def daily_case():
    database = os.environ.get("GETRICH_DIAG_DAILY_DB", "")
    path = os.environ.get("GETRICH_DIAG_DAILY_ARTIFACT", "")
    if not database or not path:
        pytest.skip("requires explicit isolated daily database and prepared artifact")
    assert database.startswith("getrich_diag_") and database != "getrich"
    cfg = load_config(environment=load_environment())
    pg = _pg(cfg)
    pg.dbname = database
    artifact = Path(path)
    data = json.loads((artifact / "prepared.json").read_text())
    return pg, artifact, data


def state(pg, data):
    with connect(pg) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL timezone='Asia/Shanghai'")
        publication = latest_publication(conn)
        inputs = fingerprints(
            conn,
            data["baseline_ids"],
            date.fromisoformat(data["history_start"]),
            date.fromisoformat(data["day"]),
        )
        audit = {}
        for table in (
            "ops.diag_input_head",
            "ops.diag_input_receipt",
            "factor.import_checkpoint",
            "factor.import_receipt",
            "factor.model_run_binding",
            "factor.model_run",
            "diag.data_publication",
            "diag.data_version_invalidation",
            "ops.table_ownership",
            "diag.replay_universe_manifest",
            "diag.replay_universe_member",
            "diag.benchmark_version_binding",
            "finance.dividend",
            "finance.dividend_coverage",
            "market.stock_delisting",
            "market.index_total_return_1d",
        ):
            # 固定表白名单，不接收外部SQL标识符。
            from psycopg import sql

            rows = conn.execute(
                sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY to_jsonb(t)::text").format(
                    sql.SQL(table)
                )
            ).fetchall()
            audit[table] = digest(rows)
        return {
            "publication": publication["data_version_id"],
            "valid": publication["valid"],
            "inputs": inputs,
            "audit": audit,
        }


def test_phase_a_missing_vendor_input_preserves_publication(daily_case, monkeypatch, tmp_path):
    import gr_data.diagnosis_daily as daily

    pg, _, data = daily_case
    before = state(pg, data)

    def missing(*args):
        raise ValueError("Missing vendor closing data")

    monkeypatch.setattr(daily, "collect_tushare", missing)
    with pytest.raises(ValueError, match="Missing vendor"):
        prepare(pg, tmp_path, date.fromisoformat(data["day"]), tushare=Mock(), ricequant=Mock())
    assert state(pg, data) == before
    assert json.loads((tmp_path / "status.json").read_text())["stage"] == "tushare_capture"


@pytest.mark.parametrize("point", ["basics", "risk", "publication"])
def test_phase_b_failure_restores_all_inputs_receipts_and_publication(daily_case, point):
    pg, artifact, data = daily_case
    before = state(pg, data)
    assert before["valid"] and before["publication"] == data["previous_version"]
    with pytest.raises(RuntimeError, match="Injected failure"):
        apply(pg, artifact, fail_after=point)
    assert state(pg, data) == before


def test_normal_next_day_and_replay_zero_changes(daily_case):
    from concurrent.futures import ThreadPoolExecutor

    pg, artifact, data = daily_case
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: apply(pg, artifact), range(2)))
    assert sorted(r["replay"] for r in results) == [False, True]
    assert {r["version_id"] for r in results} == {data["version_id"]}
    before = state(pg, data)
    assert before["valid"] and before["publication"] == data["version_id"]
    replay = apply(pg, artifact)
    assert replay["replay"] and replay["business_rows_written"] == 0
    assert state(pg, data) == before


@contextmanager
def isolated_dsn():
    import psycopg
    from gr_data.config import load_postgres, make_pg_dsn
    from gr_db import migrate_postgres
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    base = make_pg_dsn(load_postgres(load_environment()))
    name = f"getrich_diag_daily_{uuid4().hex}"
    try:
        admin = psycopg.connect(base, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PostgreSQL for isolated tests", pytrace=False)
    with admin:
        identifier = sql.Identifier(name)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
        try:
            dsn = make_conninfo(base, dbname=name)
            with psycopg.connect(dsn) as conn:
                migrate_postgres(conn)
            yield dsn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(identifier))


@pytest.fixture
def isolated_replay_pg():
    if os.getenv("GETRICH_TEST_PG") != "1":
        pytest.skip("requires PostgreSQL 18 with TimescaleDB")
    with isolated_dsn() as dsn:
        yield dsn


def seed_replay_days(dsn, root, mp, *, exercise=False, legacy=False):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone
    from functools import partial
    from runpy import run_path
    from time import monotonic, sleep

    import gr_data.diagnosis_daily as daily
    import numpy as np
    import pandas as pd
    import polars as pl
    import psycopg
    from gr_data.cli import build_parser
    from gr_data.common import contracts
    from gr_data.common.ownership import OwnershipManager
    from gr_data.common.paths import RawPaths
    from gr_data.config.ricequant_risk import RiskOptions
    from gr_data.db.postgres import risk_receipts
    from gr_data.db.postgres.sync import PgConfig
    from gr_data.diagnosis_daily import cli, replay_inputs as ri
    from gr_data.diagnosis_daily.evidence import file_hash, write_json
    from gr_data.diagnostic_publication import ENHANCED_BASIC_DATASETS
    from gr_data.ingest.base import IngestContext
    from gr_data.ingest.ricequant.riskmodel import run_risk_ingest
    from gr_data.ingest.tushare.financial import normalize_annual_roe
    from gr_data.ingest.tushare.total_return import TOTAL_RETURN_SYMBOLS
    from gr_data.raw.ricequant.risk_shapes import STYLE_FACTORS
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row

    d1, d2 = date(2024, 6, 3), date(2024, 6, 4)
    base, start = d1 - timedelta(days=3), d1 - timedelta(days=400)
    existing = ("600000.SH", "000001.SZ", "000002.SZ", "000003.SZ")
    retired, expired, ipo = *existing[2:], "000004.SZ"
    listed = dict.fromkeys(existing, d1) | {expired: start, ipo: d2}
    delisted = {expired: base, retired: d2}
    bad = False
    stamp = datetime.now(timezone.utc)
    sha = "a" * 64
    day = d1

    def endpoint(symbol, on):
        return None if symbol == retired and (on < d2 or bad) else delisted.get(symbol)

    days = pd.date_range(start, d2).date
    opens = {d for d in days if d.weekday() < 5}
    previous = {d: max((x for x in opens if x < d), default=None) for d in days}
    ddl = run_path(str(Path(__file__).parents[2] / "gr-db/tests/test_replay_universe_ddl_pg.py"))
    insert, instrument = ddl["_insert"], ddl["_instrument"]

    def baseline(conn, name, day):
        ddl["_publication"].__globals__["DAY"] = day
        ddl["_publication"](conn, name)

    pg = PgConfig.from_dict(conninfo_to_dict(dsn))
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        owner = OwnershipManager(conn)
        for symbol in (*existing, *ddl["CSI"]):
            if symbol in listed:
                exchange = "XSHG" if symbol.endswith(".SH") else "XSHE"
                iid = instrument(conn, symbol, exchange, "stock", listed[symbol])
            else:
                iid = ddl["_index"](conn, symbol)
            insert(conn, "meta.symbol_map", (iid, "tushare", symbol))
        cur.execute("UPDATE meta.instruments SET delist_date=%s WHERE symbol=%s", (base, expired))
        tables = (*ENHANCED_BASIC_DATASETS, "finance.dividend", "finance.dividend_coverage")
        for table in tables if legacy else ENHANCED_BASIC_DATASETS:
            owner.claim(table, "tushare")
        cur.executemany(
            """INSERT INTO meta.trading_calendar (exchange,trading_day,is_open,prev_trading_day)
               VALUES (%s,%s,%s,%s)""",
            [(ex, d, d in opens, previous[d]) for d in days for ex in ("XSHG", "XSHE")],
        )
        cur.executemany(
            """INSERT INTO market.stock_suspend_coverage
               (trading_day,source,raw_sha256,observed_at) VALUES (%s,'tushare',%s,%s)""",
            [(d, sha, stamp) for d in sorted(opens) if d < d1],
        )
        baseline(conn, "base", base)

    def options(day):
        return RiskOptions(
            "v2",
            "sws_2021",
            day,
            day,
            (),
            dict(
                covariance="dec2_annual",
                specific_risk="dec_annual",
                factor_return="dec_daily",
                specific_return="dec_daily",
            ),
            "fixture",
            purpose="production",
            universe_policy="listed_cn_a_v2",
            production_symbol_rules_version="cn_stock_code_intervals_v4",
        )

    def canonical(conn, paths, day, observed):
        with conn.cursor(row_factory=dict_row) as cur:
            stocks = cur.execute(
                """SELECT instrument_id,symbol,asset,exchange,list_date,delist_date,name,status
                   FROM meta.instruments WHERE asset='stock' ORDER BY instrument_id"""
            ).fetchall()
        if day == d2:
            next_id = conn.execute("SELECT max(instrument_id)+1 FROM meta.instruments").fetchone()
            assert next_id is not None
            stocks.append(
                dict(
                    stocks[0], instrument_id=next_id[0], symbol=ipo, exchange="XSHE", list_date=day
                )
            )
        for row in stocks:
            row["delist_date"] = endpoint(row["symbol"], day)
        ids = {r["symbol"]: r["instrument_id"] for r in stocks if r["delist_date"] is None}
        aliases = [
            dict(instrument_id=r["instrument_id"], source="tushare", source_symbol=r["symbol"])
            for r in stocks
        ]

        def empty(contract):
            return pl.DataFrame(schema=dict.fromkeys(contract.columns, pl.Null))

        bar = dict.fromkeys(contracts.bar_1d("stock").columns)
        bar.update(
            dt=day,
            trading_day=day,
            open=10,
            close=10,
            adj_factor=1,
            source="tushare",
            price_limit_status="NO_LIMIT",
        )
        raw = pl.DataFrame(
            dict(ts_code=list(ids), end_date="20231231", ann_date="20240301", roe_waa=10)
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
                    dict(
                        trading_day=[day],
                        source="tushare",
                        raw_sha256=sha,
                        observed_at=observed,
                    )
                ),
                "classify.industry_node": empty(contracts.INDUSTRY_NODE),
                "classify.instrument_industry": pl.DataFrame(schema={"instrument_id": pl.Int64}),
                "industry_closed": pl.DataFrame(),
                "fundamental.indicator_q": normalize_annual_roe(
                    raw, symbol_ids=ids, as_of=day, observed_at=observed
                ),
            }
        )
        write_json(paths.dataset_dir("tushare", "daily_capture") / "audits.json", [])
        metadata = [
            dict(
                r,
                list_date=str(r["list_date"]),
                delist_date=r["delist_date"].isoformat() if r["delist_date"] else None,
            )
            for r in stocks
        ]
        return frames, dict(instruments=metadata, aliases=aliases), ids, start

    rq = run_path(str(Path(__file__).parent / "ingest/test_rq_replay_actions.py"))
    factors = sorted(STYLE_FACTORS["v2"] | {"comovement", "银行"})
    code_map = {s[:6] + (".XSHG" if s.endswith(".SH") else ".XSHE"): s for s in listed}

    class Feed(rq["_Feed"]):
        def risk_reference(self, codes, **kwargs):
            rows = []
            for code in codes:
                symbol = code_map[code]
                end = endpoint(symbol, day)
                rows.append(
                    dict(
                        order_book_id=code,
                        listed_date=str(listed[symbol]),
                        de_listed_date=str(end) if end else "0000-00-00",
                    )
                )
            return dict(sdk_version="fixture", sdk_mapping={c: c for c in codes}, instruments=rows)

        def get_trading_dates(self, start, end):
            return [day]

        def risk_piece(self, piece, d, codes, **kwargs):
            if piece == "covariance":
                return pd.DataFrame(np.eye(len(factors)) * 0.001, columns=factors, index=factors)
            if piece == "factor_return":
                return pd.DataFrame(0.0, index=[d], columns=factors)
            if piece != "exposure":
                value = 0.20 if piece == "specific_risk" else 0.0001
                return pd.DataFrame(value, index=[d], columns=codes)
            index = pd.MultiIndex.from_product(
                [codes, [pd.Timestamp(d)]], names=["order_book_id", "date"]
            )
            return pd.DataFrame(
                {f: float(f in {"comovement", "银行"}) for f in factors}, index=index
            )

    feed = Feed(
        [
            dict(
                rq["CASH"],
                order_book_id="600000.XSHG",
                ex_dividend_date=str(d2),
                declaration_announcement_date=str(d1),
                book_closure_date=str(d1),
                payable_date=str(d2),
                dividend_cash_before_tax=10,
            )
        ]
    )

    def raw_file(path, frame, dataset, scope, **fields):
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(path)
        write_json(
            path.with_suffix(".coverage.json"),
            dict(
                version=1,
                source="tushare",
                dataset=dataset,
                scope=scope,
                observed_at=stamp,
                rows=frame.height,
                empty_page_offset=frame.height,
                sha256=file_hash(path),
                **fields,
            ),
        )
        return path

    def delist(_client, _token, paths):
        rows = [
            dict(ts_code=s, list_status="D", delist_date=f"{dt:%Y%m%d}")
            for s, dt in delisted.items()
            if dt <= day
        ]
        return raw_file(
            paths.root / "delisted.parquet",
            pl.DataFrame(rows),
            "stock_basic",
            "all_delisted",
            list_status="D",
        )

    def quotes(dataset, *, start_date, end_date, ts_code=None, **kw):
        rows = []
        for i, d in enumerate(days):
            key = f"{d:%Y%m%d}"
            if not start_date <= key <= end_date:
                continue
            if dataset == "trade_cal":
                rows.append(
                    dict(
                        exchange="SSE",
                        cal_date=key,
                        is_open=int(d in opens),
                        pretrade_date=f"{previous[d]:%Y%m%d}",
                    )
                )
            elif d in opens:
                rows.append(dict(ts_code=ts_code, trade_date=key, close=100.0 + i))
        return pd.DataFrame(rows)

    ts = Mock(query=quotes, query_all=quotes)
    for mod in (daily, risk_receipts):
        mp.setattr(mod, "get_importer_version", lambda **kw: "1" * 40)
    mp.setattr(daily, "risk_options", lambda conn, day, pub: options(day))
    mp.setattr(daily, "collect_tushare", lambda *args: stamp)
    mp.setattr(daily, "normalize_tushare", canonical)
    mp.setattr(ri, "capture_delistings", delist)
    mp.setattr("gr_data.raw.ricequant.client.RqdatacClient", lambda **kw: feed)
    mp.setattr("gr_data.raw.tushare.client.TushareProClient", lambda _: ts)
    mp.setattr("gr_data.cli._pg", lambda _: pg)
    prepare = partial(daily.prepare, benchmark_starts=dict.fromkeys(TOTAL_RETURN_SYMBOLS, d1))
    mp.setattr(cli, "prepare", prepare)
    prepare_day = partial(prepare, tushare=ts, ricequant=feed, auto_replay=True)
    cfg = Mock(raw_root=root, environment=Mock(values={}))
    cli_root = root / "diagnosis/daily"

    def command(*args):
        return cli.run(build_parser().parse_args(["diagnosis-daily", "run", *args]), cfg)

    def run(day):
        args = ["--day", str(day)]
        if legacy:
            bundle = root / f"legacy-{day}"
            delist(None, "", RawPaths(bundle))
            for symbol in existing[:2]:
                raw_file(
                    bundle / f"dividend_{symbol}.parquet",
                    pl.DataFrame(schema={"ts_code": pl.String}),
                    "dividend",
                    "symbol_full_history",
                    symbol=symbol,
                )
            args += ["--replay-bundle", str(bundle)]
        assert command(*args) == 0, (cli_root / "last-run.json").read_text()
        return cli_root / str(day)

    if legacy:
        assert command("--day", str(d1)) == 1
        assert "own release/set" in (root / "diagnosis/daily/last-run.json").read_text()
    a = run(d1)
    one = json.loads((a / "prepared.json").read_text())["version_id"]
    day = d2
    if exercise:
        (a / "replay/delisting_audit.json").unlink()
        assert command() == 0
        state_file = a.parent / "last-run.json"
        assert json.loads(state_file.read_text())["status"] == "audit_recovered"

        bad = True
        rejected = root / "conflict"
        prepare_day(pg, rejected, d2)
        with pytest.raises(ValueError, match="DS07"):
            apply(pg, rejected)
        bad = False
        a2, b2 = root / "candidate-a", root / "candidate-b"
        doc = prepare_day(pg, a2, d2)
        before = state(pg, doc)
        replay_file = a2 / doc["replay_universe"]["paths"]["delistings"]
        original = daily._apply

        async def swapped(*args, **kwargs):
            content = replay_file.read_bytes()
            replay_file.write_bytes(b"tampered after _load")
            try:
                return await original(*args, **kwargs)
            finally:
                replay_file.write_bytes(content)

        with mp.context() as patch:
            patch.setattr(daily, "_apply", swapped)
            with pytest.raises(ValueError, match="checksum"):
                apply(pg, a2)
        assert state(pg, doc) == before
        seal = ri.seal_replay_universe

        async def corrupt_seal(conn, version, summary, meta, members, bindings, **kw):
            if _fault == "clock":
                meta["batch_observed_at"] = "2099-01-01T00:00:00+00:00"
            else:
                members.pop()
            await seal(conn, version, summary, meta, members, bindings, **kw)

        for _fault in ("clock", "deferred"):
            with mp.context() as patch:
                patch.setattr(daily, "seal_replay_universe", corrupt_seal)
                with pytest.raises(psycopg.errors.CheckViolation):
                    apply(pg, a2)
            assert state(pg, doc) == before
        for fault in ("replay_ownership", "replay_members"):
            with pytest.raises(RuntimeError, match="Injected failure"):
                apply(pg, a2, fail_after=fault)
            assert state(pg, doc) == before and before["valid"]
        prepare_day(pg, b2, d2)

        def compete(path):
            try:
                return apply(pg, path)
            except ValueError as exc:
                assert "Publication changed" in str(exc)
                return None

        with ThreadPoolExecutor(2) as pool:
            winners = [r for r in pool.map(compete, (a2, b2)) if r]
        (winner,) = winners
        b = a2 if winner["version_id"] == doc["version_id"] else b2
    else:
        with psycopg.connect(dsn) as conn:
            baseline(conn, "intervening", d1)
        b = run(d2)
    two = json.loads((b / "prepared.json").read_text())["version_id"]
    if legacy:
        return d1, d2, two
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            """SELECT previous_data_version_id,diag.publication_is_valid(%s),
                diag.verify_replay_universe_seal(%s) FROM diag.replay_universe_manifest
                WHERE data_version_id=%s""",
            (two, two, two),
        ).fetchone() == (one, True, True)
        assert conn.execute(
            """SELECT array_agg(m.event_count ORDER BY m.event_count)
             FROM diag.replay_universe_member m JOIN diag.replay_universe_member p
               USING(instrument_id,dividend_raw_sha256) WHERE m.data_version_id=%s
               AND p.data_version_id=%s""",
            (two, one),
        ).fetchone() == ([0, 1],)
    if exercise:

        def writer(action):
            with psycopg.connect(dsn, autocommit=action != "risk") as conn:
                owner = OwnershipManager(conn)
                if action == "risk":
                    ctx = IngestContext(RawPaths(a / "raw"))
                    assert run_risk_ingest(conn, ctx, options(d1)).rows_written == 0
                elif action == "claim":
                    owner.claim("fixture.claim", "tushare")
                else:
                    owner.release("fixture.release")

        with ThreadPoolExecutor(3) as pool, psycopg.connect(dsn) as holder:
            holder.execute("SELECT pg_advisory_xact_lock(7342061105)")
            futures = [pool.submit(writer, action) for action in ("risk", "claim", "release")]
            waiting = None
            deadline = monotonic() + 5
            while monotonic() < deadline:
                waiting = holder.execute(
                    """SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype='advisory'
                       AND NOT granted AND classid=1 AND objid=3047093809 AND objsubid=1"""
                ).fetchone()
                if waiting == (3,):
                    break
                sleep(0.02)
            assert waiting == (3,)
            holder.execute("LOCK TABLE ops.table_ownership IN SHARE ROW EXCLUSIVE MODE NOWAIT")
            holder.commit()
            for work in futures:
                work.result(timeout=5)
    return d1, d2, two


@pytest.mark.integration
@pytest.mark.parametrize("exercise", [False, True])
def test_two_replay_days(isolated_replay_pg, tmp_path, monkeypatch, exercise):
    seed_replay_days(isolated_replay_pg, tmp_path, monkeypatch, exercise=exercise)
