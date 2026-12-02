"""063 的 PG 18 隔离测试。"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from gr_data.common.replay_evidence import (
    compute_dividend_event_digest,
    compute_replay_members_hash,
    replay_hash,
)
from gr_data.config import load_postgres, make_pg_dsn
from gr_data.diagnostic_publication import BASIC_DATASETS, V4_REQUIRED_METRICS
from gr_data.ingest.tushare.total_return import _write_total_returns
from gr_data.raw.ricequant.risk_shapes import STYLE_FACTORS
from gr_db import POSTGRES_DDL_DIR, migrate_postgres
from gr_tools.config import load_environment
from psycopg import errors, sql
from psycopg.types.json import Jsonb


pytestmark = [
    pytest.mark.integration,
    pytest.mark.xdist_group("replay_universe_ddl"),
    pytest.mark.skipif(os.environ.get("GETRICH_TEST_PG") != "1", reason="requires PG 18 isolation"),
]
SEAL_TABLES = ("replay_universe_manifest", "replay_universe_member", "benchmark_version_binding")
DAY = date(2024, 6, 3)
STAMP = "2024-06-04T00:00:00+00:00"
START = "2018-01-01"
KEY, OTHER = "a" * 64, "b" * 64
EMPTY = compute_dividend_event_digest([])
EVENT = (
    date(2023, 12, 31),
    date(2024, 6, 1),
    None,
    date(2024, 6, 7),
    None,
    None,
    Decimal("5.028"),
    None,
)
CSI = ("H00300.CSI", "H00905.CSI", "H00852.CSI")
VALIDITY = "SELECT diag.publication_is_valid('verify'), diag.verify_replay_universe_seal('verify')"
CHUNKS = "SELECT show_chunks('market.index_total_return_1d')::text"


@pytest.fixture
def db():
    cfg = load_postgres(load_environment())
    assert cfg.database.startswith("getrich_diag_") and cfg.database == os.environ["PG_DB"]
    name = f"getrich_diag_{uuid4().hex}"
    dsn = make_pg_dsn(cfg)
    with psycopg.connect(dsn, dbname="postgres", autocommit=True) as admin:
        assert admin.info.server_version // 10000 == 18
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(dsn, dbname=name) as conn:
                migrate_postgres(conn)
            yield lambda: psycopg.connect(dsn, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _insert(conn, target, values, columns=()):
    query = sql.SQL("INSERT INTO {}").format(sql.Identifier(*target.split(".")))
    if columns:
        query += sql.SQL(" ({})").format(sql.SQL(",").join(map(sql.Identifier, columns)))
    query += sql.SQL(" VALUES ({})").format(sql.SQL(",").join(sql.Placeholder() for _ in values))
    conn.execute(query, values)


def _instrument(conn, symbol, exchange, asset, listed=None):
    return conn.execute(
        """INSERT INTO meta.instruments (symbol,exchange,asset,list_date)
           VALUES (%s,%s,%s,%s) RETURNING instrument_id""",
        (symbol, exchange, asset, listed),
    ).fetchone()[0]


def _stock(conn, symbol="000001.SZ", listed=None):
    return _instrument(conn, symbol, "XSHE", "stock", listed)


def _index(conn, symbol):
    return _instrument(conn, symbol, "CSI", "index")


def _component(conn, version, target, run=None, receipt=None):
    basic = None if run else uuid4()
    if basic:
        key = basic, target, version, "test", KEY, "test"
        proof = Jsonb({"accepted": True}), Jsonb({})
        _insert(conn, "ops.diag_input_receipt", (*key, DAY, DAY, *proof, STAMP))
    head = target, version, basic, receipt, run
    _insert(conn, "ops.diag_input_head", (*head, 1, False))
    _insert(conn, "diag.data_version_component", (version, *head, DAY, DAY, 1))


def _publication(conn, version, options=None, legacy=1):
    columns = ("data_version_id", "snapshot_at", "schemas_covered", "available_options")
    _insert(conn, "diag.data_version", (version, STAMP, ["meta"], Jsonb(options or {})), columns)
    parts = ("data_version_id", "as_of_date", "published_at", "manifest_hash", "contract_version")
    values = version, DAY, STAMP, KEY, f"diag-publication-v{legacy}"
    _insert(conn, "diag.data_publication", values, parts)
    for target in BASIC_DATASETS:
        _component(conn, version, target)


def _coverage(conn, iid, key):
    _insert(conn, "finance.dividend_coverage", (iid, DAY, STAMP, "ricequant", key))


def _benchmark(conn, iid, key=KEY, day=DAY):
    _insert(conn, "market.index_total_return_1d", (iid, key, day, 0.01, "tushare"))


def _event(conn, iid, key=KEY, period=EVENT[0]):
    _insert(conn, "finance.dividend", (iid, period, *EVENT[1:], "ricequant", key))


def _manifest(
    conn, version, start=START, universe=KEY, root=KEY, delisting=KEY, count=1, batch=KEY
):
    head = version, None, "rq-full-daily-v1", "ricequant", start, DAY, STAMP
    hashes = universe, root, batch, delisting, KEY
    _insert(conn, "diag.replay_universe_manifest", (*head, *hashes, count, 0))


def _member(conn, version, member):
    _insert(conn, "diag.replay_universe_member", (version, *member, 0))


def _bind(conn, version, iid, symbol, digest=KEY):
    _insert(conn, "diag.benchmark_version_binding", (version, iid, symbol, digest, 0))


def _reject(conn, action, *args, match="sealed|immutable"):
    with pytest.raises(errors.CheckViolation, match=match), conn.transaction():
        action(conn, *args)


def _reject_sql(conn, statement, *args):
    _reject(conn, psycopg.Connection.execute, statement, *args)


def _immediate(conn):
    conn.execute("SET CONSTRAINTS ALL IMMEDIATE")


def _replay_options(members, benchmarks, start=START):
    replay = dict(
        version="pa12-universe-v2",
        coverage_start=start,
        through_date=str(DAY),
        policy_version="rq-full-daily-v1",
        covered_count=len(members),
        universe_hash=replay_hash(sorted(row[0] for row in members)),
        members_hash=compute_replay_members_hash(members),
    )
    return {"replay": replay, "benchmarks": benchmarks}


def _bind_all(conn, label, benchmarks):
    for row in benchmarks:
        _bind(conn, label, row["instrument_id"], row["symbol"], row["version"])


SEAL_FAILURES = "universe members event delist missing_delist benchmark start chunk false_when"


@pytest.mark.parametrize("bad", [*SEAL_FAILURES.split(), "append", None])
def test_replay_seal(db, bad):
    with db() as conn:
        iid = _stock(conn, listed="2010-01-01")
        extra = _stock(conn, "000002.SZ")
        indexes = {symbol: _index(conn, symbol) for symbol in CSI}
        for symbol, index in indexes.items():
            _insert(conn, "meta.symbol_map", (index, "tushare", symbol))
        snapshots = {symbol: {DAY: 0.01} for symbol in indexes}
        installed = _write_total_returns(conn, snapshots, strict=True)
        versions = {symbol: sha for symbol, sha, _ in installed}
        if bad == "benchmark":
            del indexes[CSI[-1]]
        for stock in (iid, extra):
            _coverage(conn, stock, KEY)
        _event(conn, iid)
        delisted = date(2025, 1, 1)
        _insert(conn, "market.stock_delisting", (iid, delisted, "tushare", KEY))
        member = (
            iid,
            KEY,
            1,
            EMPTY if bad == "event" else compute_dividend_event_digest([EVENT]),
            None if bad in {"delist", "missing_delist"} else delisted,
        )
        start = "2019-01-01" if bad == "start" else START
        benchmarks = [
            dict(instrument_id=i, symbol=k, version=versions[k]) for k, i in indexes.items()
        ]
        options = _replay_options([member], benchmarks, start)
        replay = options["replay"]
        if bad in ("universe", "members"):
            replay[f"{bad}_hash"] = EMPTY
        _publication(conn, "verify", options)
        if bad == "append":
            conn.execute(
                "SELECT pg_advisory_xact_lock(-publication_seq) FROM diag.data_publication"
            )
        _manifest(
            conn,
            "verify",
            start,
            replay["universe_hash"],
            replay["members_hash"],
            "c" * 64 if bad == "missing_delist" else KEY,
        )
        _member(conn, "verify", member)
        if bad is None:
            first, second, _ = CSI
            args = "verify", indexes[first], second, versions[first]
            _reject(conn, _bind, *args, match="benchmark identity")
        _bind_all(conn, "verify", benchmarks)
        if bad is None:
            assert _write_total_returns(conn, snapshots, strict=True) == installed
            query = sql.SQL("SELECT DISTINCT created_xid=txid_current() FROM diag.{}")
            for table in SEAL_TABLES:
                assert conn.execute(query.format(sql.Identifier(table))).fetchall() == [(True,)]
        if bad in {"chunk", "false_when"}:
            name = conn.execute(CHUNKS).fetchone()[0]
            chunk = sql.Identifier(*name.split("."))
            trigger = sql.Identifier("diag_00_replay_reject_truncate")
            if bad == "chunk":
                conn.execute(sql.SQL("DROP TRIGGER {} ON {}").format(trigger, chunk))
            else:
                conn.execute(
                    sql.SQL(
                        "CREATE OR REPLACE TRIGGER {} BEFORE TRUNCATE ON {} "
                        "FOR EACH STATEMENT WHEN (false) EXECUTE FUNCTION "
                        "diag.reject_publication_change()"
                    ).format(trigger, chunk)
                )
        if bad in SEAL_FAILURES.split():
            valid = bad not in {"start", "chunk", "false_when"}
            assert conn.execute(VALIDITY).fetchone() == (valid, False)
            _reject(conn, _immediate, match="invalid|failed verification")
            conn.rollback()
            return
        assert conn.execute(VALIDITY).fetchone() == (True, True)
        if bad == "append":
            _immediate(conn)
            match = "already validated"
            _reject(conn, _member, "verify", (extra, KEY, 0, EMPTY, None), match=match)
            conn.execute("SET CONSTRAINTS ALL DEFERRED")
            _publication(conn, "late")
            _immediate(conn)
            index = CSI[0]
            _reject(conn, _bind, "late", indexes[index], index, versions[index], match=match)
            _reject(conn, _manifest, "late", match=match)
    with db() as conn:
        assert conn.execute(VALIDITY).fetchone() == (True, True)
        conn.execute("UPDATE meta.instruments SET symbol='H00002.CSI' WHERE symbol='H00300.CSI'")
        assert conn.execute(VALIDITY).fetchone() == (False, False)
        conn.rollback()


def test_sealed_keys_and_chunks(db):
    with db() as conn, conn.transaction(force_rollback=True):
        iid, bid = _stock(conn), _index(conn, CSI[0])
        _benchmark(conn, bid, day=date(2015, 1, 1))
        existing = conn.execute(CHUNKS).fetchone()[0]
        drop_guard = sql.SQL("DROP TRIGGER diag_00_replay_reject_truncate ON {}")
        conn.execute(drop_guard.format(sql.Identifier(*existing.split("."))))
        ddl = (POSTGRES_DDL_DIR / "063_diag_replay_universe.sql").read_text()
        conn.execute(cast(LiteralString, ddl))
        _benchmark(conn, bid, OTHER, date(2030, 1, 1))
        for key, period in ((KEY, EVENT[0]), (OTHER, date(2022, 12, 31))):
            _coverage(conn, iid, key)
            _event(conn, iid, key, period)
            _insert(conn, "market.stock_delisting", (iid, period, "tushare", key))
        _publication(conn, "guard")
        _manifest(conn, "guard")
        _member(conn, "guard", (iid, KEY, 1, EMPTY, None))
        _bind(conn, "guard", bid, CSI[0])
        for table, column in (
            ("finance.dividend", "raw_sha256"),
            ("finance.dividend_coverage", "raw_sha256"),
            ("market.stock_delisting", "raw_sha256"),
            ("market.index_total_return_1d", "version"),
        ):
            for args in ((KEY, OTHER), (OTHER, KEY)):
                _reject_sql(conn, f"UPDATE {table} SET {column}=%s WHERE {column}=%s", args)
            _reject_sql(conn, f"DELETE FROM {table} WHERE {column}=%s", (KEY,))
            _reject_sql(conn, f"TRUNCATE {table} CASCADE")
        _reject(conn, _event, iid, KEY, date(2021, 12, 31))
        _reject(conn, _benchmark, bid, KEY, DAY)
        _reject(conn, _insert, "market.stock_delisting", (iid, DAY, "tushare", KEY))
        for table in SEAL_TABLES:
            for statement in (
                f"UPDATE diag.{table} SET created_xid=0",
                f"DELETE FROM diag.{table}",
                f"TRUNCATE diag.{table} CASCADE",
            ):
                _reject_sql(conn, statement)
        chunks = conn.execute(CHUNKS).fetchall()
        assert len(chunks) >= 2
        truncate = sql.SQL("TRUNCATE {}")
        for (chunk,) in chunks:
            _reject_sql(conn, truncate.format(sql.Identifier(*chunk.split("."))))


@pytest.mark.parametrize("legacy", [3, 4])
def test_committed_legacy_publication(db, legacy):
    run, receipt, admission = uuid4(), uuid4(), uuid4()
    contract = f"diag-publication-v{legacy}"
    axis = KEY[:32]
    factors = ["comovement", *sorted(STYLE_FACTORS["v2"])]
    identity = dict(purpose="production", model="v2", industry_mapping="sws_2021", horizon="daily")
    units = dict(
        identity,
        variant_id=KEY,
        observation_id=axis,
        trading_day=str(DAY),
        covariance="pct2_annual",
        specific_risk="pct2_annual",
    )
    with db() as conn:
        iid = _stock(conn, listed="2010-01-01")
        _insert(conn, "factor.model", ("legacy", "legacy", "ricequant"))
        for n, factor in enumerate(factors):
            kind = "style" if n else "market"
            _insert(conn, "factor.definition", ("legacy", factor, None, kind, n))
        n = len(factors)
        codes = ["000001.XSHE"]
        coverage = run, iid, DAY, codes, codes[0]
        pieces = Jsonb(dict.fromkeys(("exposure", "specific_risk", "specific_return"), True))
        metrics = sorted(V4_REQUIRED_METRICS) if legacy == 4 else ["volatility"]
        universe = replay_hash([iid])
        model = (run, "legacy", "1", factors, n, axis, None, "annual_252")
        recorded = (receipt, "factor.risk_bundle", KEY, KEY, "test", axis, DAY, 1)
        admission_key = (admission, run, receipt, DAY, [iid], universe, metrics, axis)
        evidence = Jsonb({"l4_orth_verified": True})
        for table, values in (
            ("model_run", (*model, Jsonb(units), False, STAMP, None, None, "ricequant")),
            ("dataset_variant", (KEY, "ricequant", "rq_risk_model", "production", Jsonb(identity))),
            ("import_receipt", (*recorded, Jsonb({"publication_eligible": True}), STAMP)),
            ("model_run_binding", (run, receipt, KEY, axis, DAY)),
            ("covariance", (run, DAY, [1.0] * (n * (n + 1) // 2), n)),
            ("exposure", (run, iid, DAY, [1.0] * n, n)),
            ("specific_risk", (run, iid, DAY, 1.0, "ricequant")),
            ("model_run_coverage", (*coverage, "included", pieces, Jsonb({}), STAMP)),
            ("risk_universe_admission", (*admission_key, evidence, evidence, 0, contract)),
            ("risk_universe_member", (admission, iid)),
        ):
            _insert(conn, f"factor.{table}", values)
        scope = dict(
            scope_type="security_universe",
            as_of=str(DAY),
            model="v2",
            run_id=str(run),
            receipt_id=str(receipt),
            metrics=metrics,
            security_ids=[iid],
            security_hash=universe,
            universe_admission_id=str(admission),
            calibrated=False,
        )
        _publication(conn, "legacy", {"publication_scope": scope}, legacy)
        _component(conn, "legacy", "fundamental.indicator_q")
        _component(conn, "legacy", "factor.risk_bundle", run, receipt)
    with db() as conn:
        assert conn.execute("SELECT diag.publication_is_valid('legacy')").fetchone() == (True,)


def test_concurrent_writer_observes_committed_seal(db):
    with db() as sealing, db() as writer, ThreadPoolExecutor(1) as pool:
        iid, bid = _stock(sealing), _index(sealing, CSI[0])
        _coverage(sealing, iid, KEY)
        _benchmark(sealing, bid)
        sealing.commit()
        writer.execute("SET statement_timeout='12s'")
        _publication(sealing, "race")
        _manifest(sealing, "race")
        member = (iid, KEY, 0, EMPTY, None)
        _member(sealing, "race", member)
        pending = pool.submit(_event, writer, iid)
        try:
            deadline = time.monotonic() + 5
            query = "SELECT 1 FROM pg_locks WHERE pid=%s AND NOT granted AND locktype='advisory'"
            while sealing.execute(query, (writer.info.backend_pid,)).fetchone() is None:
                assert time.monotonic() < deadline, "writer did not wait"
                time.sleep(0.02)
            sealing.commit()
            with pytest.raises(errors.CheckViolation, match="sealed"):
                pending.result(timeout=5)
        finally:
            sealing.rollback()
        writer.rollback()
        _reject(writer, _member, "race", member, match="same-transaction manifest")
        _reject(writer, _manifest, "race", match="same-transaction publication")
        _reject(writer, _bind, "race", bid, CSI[0], match="same-transaction publication")
