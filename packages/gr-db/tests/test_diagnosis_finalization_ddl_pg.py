"""064 的迁移、存量升级及不可变规格校验。"""

from __future__ import annotations

import json
import os
from datetime import date
from typing import LiteralString
from uuid import uuid4

import psycopg
import pytest
from gr_data.config import load_postgres, make_pg_dsn
from gr_db import POSTGRES_DDL_DIR, migrate_postgres
from gr_db.cli import main
from gr_db.ddl_lint import comment_violations
from gr_tools.config import load_environment
from psycopg import errors, sql


DDL = POSTGRES_DDL_DIR
PATH = DDL / "064_diag_v2_finalization.sql"
V1 = "v1-model-20261031"
V2 = "v2-full-20261201"
CUTOVER = date(2026, 12, 1)
STATUSES = ("pending", "running", "succeeded", "partially_succeeded", "failed")
REAL_PG = pytest.mark.skipif(os.getenv("GETRICH_TEST_PG") != "1", reason="requires isolated PG 18")


def test_new_column_comments_are_linted():
    assert comment_violations([PATH], DDL) == []


@pytest.fixture
def isolated_db(monkeypatch):
    config = load_postgres(load_environment())
    name = f"getrich_diag_final_{uuid4().hex}"
    dsn = make_pg_dsn(config)
    monkeypatch.setenv("PG_DB", name)
    identifier = sql.Identifier(name)
    try:
        admin = psycopg.connect(dsn, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PG for isolated 064 tests", pytrace=False)
    with admin:
        assert admin.info.server_version // 10000 == 18
        admin.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
        try:
            with psycopg.connect(dsn, dbname=name) as conn:
                yield conn
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(identifier))


@pytest.fixture
def before_064(isolated_db, tmp_path):
    for path in DDL.glob("*.sql"):
        if path.name < PATH.name:
            (tmp_path / path.name).symlink_to(path)
    plan = migrate_postgres(isolated_db, directory=tmp_path)
    assert [int(m.name[:3]) for m in plan.migrations] == list(range(64))
    return isolated_db


def _specs(conn):
    return {
        row[0]: row[1:]
        for row in conn.execute(
            """SELECT spec_version, factor_model, factor_model_version, params::text,
                      effective_from, effective_to, is_active, created_at
               FROM diag.spec_version"""
        ).fetchall()
    }


def _run_status_length(conn):
    return conn.execute(
        """SELECT character_maximum_length FROM information_schema.columns
           WHERE table_schema='diag' AND table_name='diagnosis_run' AND column_name='status'"""
    ).fetchone()[0]


def _snapshot_columns(conn):
    return conn.execute(
        """SELECT attname, pg_catalog.col_description(attrelid, attnum)
           FROM pg_catalog.pg_attribute
           WHERE attrelid='diag.portfolio_snapshot'::regclass
             AND attname IN ('status', 'result_payload') ORDER BY attname"""
    ).fetchall()


def _dictionary(capsys, *, fail_on_drift=False):
    args = ["docs", "--target", "pg", "--format", "json", "--out", "-"]
    if fail_on_drift:
        args.append("--fail-on-drift")
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    return {tuple(item.items()) for item in report["findings"]}


@REAL_PG
@pytest.mark.integration
def test_fresh_runner_applies_full_chain(isolated_db):
    expected_paths = sorted(DDL.glob("*.sql"))
    plan = migrate_postgres(isolated_db)
    assert [m.name for m in plan.migrations] == [p.name for p in expected_paths]
    assert [int(m.name[:3]) for m in plan.migrations] == list(range(len(expected_paths)))
    assert len(plan.migrations) >= 66
    assert [key for key, row in _specs(isolated_db).items() if row[5]] == [V2]
    assert _run_status_length(isolated_db) == 24
    cols = {
        row[0]: (row[1], row[2])
        for row in isolated_db.execute(
            """SELECT column_name, numeric_precision, numeric_scale
               FROM information_schema.columns
               WHERE table_schema='market' AND table_name='option_greeks_1d'
                 AND column_name IN ('iv', 'delta', 'gamma', 'vega', 'theta', 'rho')"""
        ).fetchall()
    }
    assert cols == {
        "iv": (12, 8),
        "delta": (12, 8),
        "gamma": (12, 8),
        "vega": (20, 8),
        "theta": (20, 8),
        "rho": (20, 8),
    }


@REAL_PG
@pytest.mark.integration
def test_upgrade_preserves_old_rows_and_is_idempotent(before_064, capsys):
    conn = before_064
    warnings_before = _dictionary(capsys)
    specs_before = _specs(conn)
    assert _run_status_length(conn) == 16
    snapshot, run = uuid4(), uuid4()
    conn.execute(
        """INSERT INTO diag.data_version (data_version_id,snapshot_at,schemas_covered)
           VALUES ('test-064',now(),ARRAY['diag'])"""
    )
    conn.execute(
        """INSERT INTO diag.portfolio_snapshot
               (snapshot_id,request_hash,resolved_intent,resolved_as_of_date,resolved_spec_version,
                requested_payload,data_fingerprint,resolved_options)
           VALUES (%s,'old','single_portfolio',DATE '2026-11-30',%s,'{}','test-064','{}')""",
        (snapshot, V1),
    )
    conn.execute(
        """INSERT INTO diag.diagnosis_run
               (run_id,calculation_hash,spec_version,data_fingerprint,payload_schema_version)
           VALUES (%s,'old',%s,'test-064','7.5')""",
        (run, V1),
    )
    with pytest.raises(errors.StringDataRightTruncation), conn.transaction():
        conn.execute(
            "UPDATE diag.diagnosis_run SET status='partially_succeeded' WHERE run_id=%s", (run,)
        )
    conn.commit()

    expected_upgrade = [p.name for p in sorted(DDL.glob("*.sql")) if p.name >= PATH.name]
    plan = migrate_postgres(conn)
    assert [m.name for m in plan.migrations] == expected_upgrade
    assert expected_upgrade[:2] == [PATH.name, "065_option_greeks_precision.sql"]
    assert _run_status_length(conn) == 24
    assert conn.execute(
        "SELECT status,result_payload FROM diag.portfolio_snapshot WHERE snapshot_id=%s",
        (snapshot,),
    ).fetchone() == (None, None)
    comments = dict(_snapshot_columns(conn))
    assert comments.keys() == {"status", "result_payload"} and all(comments.values())
    after = _specs(conn)
    assert after[V1][2] == specs_before[V1][2]
    assert after[V1][4:6] == (CUTOVER, False)
    assert after[V2][:2] == (None, None)
    assert after[V2][3:6] == (CUTOVER, None, True)
    params = json.loads(after[V2][2])
    assert params["enabled_features"] == ["core_diagnosis", "qualitative_diagnosis"]
    assert params["blindspot_thresholds"]["concentration"]["top1_high"] == 0.40
    assert params["profile_thresholds"] == {
        "min_resolved_weight_for_medium": 0.80,
        "max_findings": 3,
    }
    inherited = {
        k: v
        for k, v in params.items()
        if k not in ("blindspot_thresholds", "profile_thresholds", "enabled_features")
    }
    assert inherited == {
        k: v for k, v in json.loads(after[V1][2]).items() if k != "enabled_features"
    }

    for status in STATUSES:
        assert conn.execute(
            "UPDATE diag.portfolio_snapshot SET status=%s WHERE snapshot_id=%s RETURNING status",
            (status, snapshot),
        ).fetchone() == (status,)
        assert conn.execute(
            "UPDATE diag.diagnosis_run SET status=%s WHERE run_id=%s RETURNING status",
            (status, run),
        ).fetchone() == (status,)
    with (
        pytest.raises(errors.CheckViolation, match="chk_portfolio_snapshot_status"),
        conn.transaction(),
    ):
        conn.execute(
            "UPDATE diag.portfolio_snapshot SET status='bad' WHERE snapshot_id=%s", (snapshot,)
        )
    with pytest.raises(errors.CheckViolation, match="chk_run_status"), conn.transaction():
        conn.execute("UPDATE diag.diagnosis_run SET status='bad' WHERE run_id=%s", (run,))
    conn.execute(
        "UPDATE diag.diagnosis_run SET status='partially_succeeded' WHERE run_id=%s", (run,)
    )
    for status in ("failed", "succeeded"):
        query = """INSERT INTO diag.diagnosis_run
                       (run_id,calculation_hash,spec_version,data_fingerprint,payload_schema_version,status)
                   VALUES (%s,'old',%s,'test-064','7.6',%s)"""
        if status == "failed":
            conn.execute(query, (uuid4(), V1, status))
        else:
            with (
                pytest.raises(errors.UniqueViolation, match="uq_calculation_hash_succeeded"),
                conn.transaction(),
            ):
                conn.execute(query, (uuid4(), V1, status))
    conn.execute(PATH.read_text(encoding="utf-8"))
    assert _specs(conn) == after
    assert _snapshot_columns(conn) == list(comments.items())
    conn.commit()

    warnings_after = _dictionary(capsys, fail_on_drift=True)
    assert warnings_after - warnings_before == set()
    print(
        f"PG 数据字典 063 findings={len(warnings_before)}，"
        f"064 findings={len(warnings_after)}，新增=0"
    )


@REAL_PG
@pytest.mark.integration
@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("custom_with_v1", None),
        ("custom_without_v1", None),
        ("newer_with_retired_v2", None),
        ("no_active", "no active"),
        ("missing_source", "immutable"),
        ("v1_with_retired_v2", "cannot activate retired"),
        ("changed_value", "immutable"),
        ("changed_model", "immutable"),
        ("changed_model_version", "immutable"),
        ("changed_effective_from", "immutable"),
    ],
)
def test_spec_state_matrix_rolls_back_atomically(before_064, scenario, error):
    conn = before_064
    raw = PATH.read_text(encoding="utf-8")
    with conn.transaction(force_rollback=True):
        conn.execute(raw)
        v2_params = _specs(conn)[V2][2]

    if scenario not in {"v1_with_retired_v2"}:
        conn.execute("UPDATE diag.spec_version SET is_active=false WHERE is_active")
    if scenario in {"custom_without_v1", "missing_source"}:
        conn.execute("DELETE FROM diag.spec_version WHERE spec_version=%s", (V1,))
    if scenario.startswith("custom") or scenario in {"newer_with_retired_v2", "missing_source"}:
        conn.execute(
            """INSERT INTO diag.spec_version (spec_version,params,effective_from)
               VALUES ('custom','{}',DATE '2026-12-05')"""
        )
    if scenario not in {"custom_with_v1", "custom_without_v1", "no_active"}:
        active = scenario.startswith("changed_")
        conn.execute(
            """INSERT INTO diag.spec_version
                   (spec_version,params,effective_from,effective_to,is_active)
               VALUES (%s,%s::jsonb,%s,%s,%s)""",
            (V2, v2_params, CUTOVER, None if active else date(2026, 12, 5), active),
        )
        updates: dict[str, LiteralString] = {
            "changed_value": (
                "params=jsonb_set(params, '{blindspot_thresholds,concentration,top1_high}', '0.41')"
            ),
            "changed_model": "factor_model='other'",
            "changed_model_version": "factor_model_version='other'",
            "changed_effective_from": "effective_from=DATE '2026-12-02'",
        }
        if scenario in updates:
            conn.execute(
                sql.SQL("UPDATE diag.spec_version SET {} WHERE spec_version=%s").format(
                    sql.SQL(updates[scenario])
                ),
                (V2,),
            )
    before = _specs(conn)
    if error:
        with pytest.raises(errors.RaiseException, match=error), conn.transaction():
            conn.execute(raw)
        assert _snapshot_columns(conn) == []
        assert _run_status_length(conn) == 16
    else:
        conn.execute(raw)
        assert _run_status_length(conn) == 24
        assert len(_snapshot_columns(conn)) == 2
        assert [key for key, row in _specs(conn).items() if row[5]] == ["custom"]
    assert _specs(conn) == before
