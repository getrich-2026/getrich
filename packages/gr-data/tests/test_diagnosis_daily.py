"""两阶段日更边界回归；真实事务场景另由显式隔离PG用例覆盖。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import polars as pl
import pytest
from gr_data.cli import build_parser
from gr_data.diagnosis_daily import _load, apply, prepare
from gr_data.diagnosis_daily.evidence import digest, file_hash, write_json
from gr_data.ingest.base import IngestContext
from gr_data.ingest.ricequant.riskmodel import run_risk_ingest
from psycopg.pq import TransactionStatus


def test_daily_cli_has_finite_phase_actions():
    parser = build_parser()
    args = parser.parse_args(
        ["diagnosis-daily", "run", "--start", "2026-11-06", "--end", "2026-11-12"]
    )
    assert args.start == date(2026, 11, 6) and args.end == date(2026, 11, 12)
    assert parser.parse_args(
        ["diagnosis-daily", "apply", "--artifact", "/tmp/day"]
    ).artifact == Path("/tmp/day")


def test_phase_a_configuration_failure_never_opens_writer(monkeypatch, tmp_path):
    import gr_data.diagnosis_daily as daily

    def reject(**kwargs):
        raise ValueError("uncommitted source")

    monkeypatch.setattr(daily, "get_importer_version", reject)
    connection = Mock()
    monkeypatch.setattr(daily, "connect", connection)
    with pytest.raises(ValueError, match="uncommitted"):
        prepare(Mock(), tmp_path, date(2026, 11, 6), tushare=Mock(), ricequant=Mock())
    connection.assert_not_called()
    assert json.loads((tmp_path / "status.json").read_text())["phase"] == "A"
    assert not (tmp_path / "prepared.json").exists()


def test_artifact_tampering_is_rejected_before_writer_connection(monkeypatch, tmp_path):
    import gr_data.diagnosis_daily as daily

    monkeypatch.setattr(daily, "get_importer_version", lambda **kwargs: "code")
    raw = tmp_path / "raw"
    raw.mkdir()
    canonical = tmp_path / "canonical"
    canonical.mkdir()
    file = canonical / "meta.symbol_map.parquet"
    pl.DataFrame({"instrument_id": [1]}).write_parquet(file)
    data = {
        "importer_version": "code",
        "day": "2024-01-03",
        "raw_root": str(raw),
        "canonical_files": {"canonical/meta.symbol_map.parquet": file_hash(file)},
        "raw_files": {},
    }
    data["artifact_hash"] = digest(data)
    data["version_id"] = daily._version_id(date.fromisoformat(data["day"]), data["artifact_hash"])
    write_json(tmp_path / "prepared.json", data)
    with pytest.raises(ValueError, match="version ID"):
        write_json(tmp_path / "prepared.json", {**data, "version_id": "forged"})
        daily._load(tmp_path)
    write_json(tmp_path / "prepared.json", data)
    pl.DataFrame({"instrument_id": [2]}).write_parquet(file)
    writer = Mock()
    monkeypatch.setattr(daily, "connect", writer)
    with pytest.raises(ValueError, match="checksum"):
        apply(Mock(), tmp_path)
    writer.assert_not_called()
    data["day"] = "2026-11-07"
    write_json(tmp_path / "prepared.json", data)
    with pytest.raises(ValueError, match="identity changed"):
        _load(tmp_path)


def test_managed_risk_import_requires_outer_transaction(monkeypatch, tmp_path):
    from gr_data.common.paths import RawPaths
    from gr_data.config.ricequant_risk import RiskOptions

    options = RiskOptions(
        "v2",
        "sws_2021",
        date(2026, 11, 6),
        date(2026, 11, 6),
        (),
        {},
        "evidence",
        universe_policy="listed_cn_a_v2",
        purpose="production",
    )
    conn = Mock()
    conn.info.transaction_status = TransactionStatus.IDLE
    with pytest.raises(ValueError, match="transaction boundary"):
        run_risk_ingest(conn, IngestContext(RawPaths(tmp_path)), options, transaction_managed=True)
    conn.commit.assert_not_called()
    conn.rollback.assert_not_called()


def test_expired_verified_alias_is_not_a_production_history_override():
    from gr_data.diagnosis_daily.collect import current_alias_snapshot

    metadata = {
        "instruments": [{"instrument_id": 1, "symbol": "601607.SH"}],
        "aliases": [
            {"instrument_id": 1, "source": "tushare", "source_symbol": "600849.SH"},
            {"instrument_id": 1, "source": "tushare", "source_symbol": "601607.SH"},
            {"instrument_id": 1, "source": "tushare", "source_symbol": "unknown.SH"},
        ],
    }
    snapshot, evidence = current_alias_snapshot(metadata, date(2026, 11, 6))
    assert [r["source_symbol"] for r in snapshot["aliases"]] == ["601607.SH", "unknown.SH"]
    assert evidence["expired_aliases"][0]["source_symbol"] == "600849.SH"
    assert len(metadata["aliases"]) == 3
    old, _ = current_alias_snapshot(metadata, date(2010, 3, 4))
    assert len(old["aliases"]) == 3


@pytest.mark.parametrize("status", ["included", "partial_bundle"])
def test_phase_a_checks_every_risk_identity_including_exclusions(status):
    from gr_data.diagnosis_daily.collect import validate_risk_identities

    metadata = {
        "instruments": [
            {
                "instrument_id": 42,
                "symbol": "688827.SH",
                "list_date": "2026-11-10",
                "delist_date": None,
            }
        ]
    }
    raw = {"coverage": [{"instrument_id": 7, "canonical_symbol": "688827.SH", "status": status}]}
    with pytest.raises(ValueError, match="identities differ"):
        validate_risk_identities(raw, metadata, date(2026, 11, 10))
    raw["coverage"][0]["instrument_id"] = 42
    validate_risk_identities(raw, metadata, date(2026, 11, 10))


@pytest.mark.anyio
async def test_new_code_can_replay_valid_publication_but_cannot_write_old_artifact(
    monkeypatch, tmp_path
):
    import gr_data.diagnosis_daily as daily
    from gr_data.common.paths import RawPaths

    conn = Mock()
    conn.info.transaction_status = TransactionStatus.INTRANS
    data = {
        "day": "2026-11-06",
        "history_start": "2025-10-22",
        "version_id": "published",
        "importer_version": "old",
    }
    monkeypatch.setattr(daily, "get_importer_version", lambda **kwargs: "new")
    monkeypatch.setattr(daily, "_row", lambda *args: {"valid": True})
    result = await daily._apply(conn, data, {}, RawPaths(tmp_path), Mock())
    assert result["replay"] and result["business_rows_written"] == 0
    monkeypatch.setattr(daily, "_row", lambda *args: None)
    with pytest.raises(ValueError, match="Importer changed"):
        await daily._apply(conn, data, {}, RawPaths(tmp_path), Mock())
    assert not any(
        "INSERT" in str(call) or "UPDATE" in str(call) for call in conn.execute.call_args_list
    )


def test_new_listing_bootstraps_annual_source_with_old_announcement(tmp_path):
    from decimal import Decimal

    import pandas as pd
    from gr_data.common.paths import RawPaths
    from gr_data.diagnosis_daily import _annual_bootstrap
    from gr_data.ingest.tushare.financial import normalize_annual_roe

    class Supplier:
        def query_all(self, endpoint, **params):
            assert endpoint == "fina_indicator" and params["ts_code"] == "688827.SH"
            return pd.DataFrame(
                {
                    "ts_code": ["688827.SH"],
                    "end_date": [params["period"]],
                    "ann_date": ["20260430"],
                    "roe_waa": [20.0],
                    "update_flag": ["1"],
                }
            )

    args = RawPaths(tmp_path), ["688827.SH"], date(2026, 11, 10)
    _annual_bootstrap(*args, Supplier(), False)
    raw, observed = _annual_bootstrap(*args, None, True)
    next(tmp_path.rglob("20251231.parquet")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        _annual_bootstrap(*args, None, True)
    frame = normalize_annual_roe(
        raw, symbol_ids={"688827.SH": 42}, as_of=date(2026, 11, 10), observed_at=observed
    )
    assert set(frame["roe"]) == {Decimal(".2")} and frame.height == 2
    latest_announcement = frame["ann_date"].max()
    assert isinstance(latest_announcement, date)
    assert latest_announcement < date(2026, 11, 10)


def test_default_prepare_failure_status_preserves_target_and_failed_stage(monkeypatch, tmp_path):
    from argparse import Namespace
    from types import SimpleNamespace

    from gr_data.diagnosis_daily import cli

    monkeypatch.setattr("gr_data.cli._pg", lambda cfg: Mock())
    monkeypatch.setattr("gr_data.raw.tushare.client.TushareProClient", Mock())
    monkeypatch.setattr("gr_data.raw.ricequant.client.RqdatacClient", Mock())

    def missing(pg, artifact, day, **kwargs):
        write_json(
            artifact / "status.json",
            {"phase": "A", "stage": "ricequant_capture_preflight", "status": "failed"},
        )
        raise ValueError("No complete risk input")

    monkeypatch.setattr(cli, "prepare", missing)
    args = Namespace(
        action="prepare", artifact=None, day=date(2026, 11, 6), start=None, end=None, reuse_raw=None
    )
    cfg = Mock(raw_root=tmp_path, environment=SimpleNamespace(values={}))
    assert cli.run(args, cfg) == 1
    status = json.loads((tmp_path / "diagnosis/daily/last-run.json").read_text())
    assert status["day"] == "2026-11-06" and status["failed_stage"] == "ricequant_capture_preflight"
    assert status["artifact"].endswith("diagnosis/daily/2026-11-06")
    assert status["reason"] == "No complete risk input"


def test_repeated_date_range_skips_completed_dates_without_preparing_or_writing(
    monkeypatch, tmp_path
):
    from argparse import Namespace
    from contextlib import contextmanager
    from types import SimpleNamespace

    from gr_data.diagnosis_daily import cli

    conn = Mock()
    conn.transaction.return_value.__enter__ = Mock()
    conn.transaction.return_value.__exit__ = Mock(return_value=False)
    conn.execute.return_value.fetchall.return_value = [(date(2026, 11, n),) for n in (6, 9, 10)]
    conn.execute.return_value.fetchone.return_value = (5,)

    @contextmanager
    def connection(pg):
        yield conn

    monkeypatch.setattr("gr_data.cli._pg", lambda cfg: Mock())
    monkeypatch.setattr("gr_data.raw.tushare.client.TushareProClient", Mock())
    monkeypatch.setattr("gr_data.raw.ricequant.client.RqdatacClient", Mock())
    monkeypatch.setattr(cli, "connect", connection)
    monkeypatch.setattr(
        cli, "latest_publication", lambda c: {"as_of_date": date(2026, 11, 10), "valid": True}
    )
    prepare_call, apply_call = Mock(), Mock()
    monkeypatch.setattr(cli, "prepare", prepare_call)
    monkeypatch.setattr(cli, "apply", apply_call)
    args = Namespace(
        action="run",
        artifact=None,
        day=None,
        start=date(2026, 11, 6),
        end=date(2026, 11, 10),
        reuse_raw=None,
    )
    cfg = Mock(raw_root=tmp_path, environment=SimpleNamespace(values={}))
    assert cli.run(args, cfg) == 0
    prepare_call.assert_not_called()
    apply_call.assert_not_called()
    state = json.loads((tmp_path / "diagnosis/daily/last-run.json").read_text())
    assert state["result"]["skipped_dates"] == ["2026-11-06", "2026-11-09", "2026-11-10"]


def test_daily_cli_supports_probe_and_probe_upstream_flag():
    parser = build_parser()
    probe_args = parser.parse_args(["diagnosis-daily", "probe", "--day", "2026-11-20"])
    assert probe_args.action == "probe" and probe_args.day == date(2026, 11, 20)
    run_args = parser.parse_args(["diagnosis-daily", "run", "--probe-upstream"])
    assert run_args.action == "run" and run_args.probe_upstream is True


def test_probe_upstream_exposure_distinguishes_pending_and_ready():
    import pandas as pd
    from gr_data.config.ricequant_risk import RiskOptions
    from gr_data.diagnosis_daily.collect import probe_upstream_exposure

    day = date(2026, 11, 20)
    options = RiskOptions(
        "v2",
        "sws_2021",
        day,
        day,
        (),
        {},
        "evidence",
        universe_policy="listed_cn_a_v2",
        purpose="production",
    )
    cursor = Mock()
    cursor.__enter__ = Mock(return_value=cursor)
    cursor.__exit__ = Mock(return_value=False)
    cursor.fetchall.side_effect = [
        [
            (1, "900901.SH", "XSHG", date(1992, 1, 1), None, "listed"),
            (2, "600000.SH", "XSHG", date(1999, 11, 10), None, "listed"),
            (3, "000001.SZ", "XSHE", date(1991, 4, 3), None, "listed"),
        ],
        [],
    ]
    conn = Mock()
    conn.cursor.return_value = cursor
    client = Mock()
    client.get_quota.return_value = {"bytes_limit": 10000, "bytes_used": 100}
    client.risk_piece.return_value = None
    pending = probe_upstream_exposure(conn, client, day, options)
    assert pending == {
        "ready": False,
        "status": "pending_upstream",
        "day": "2026-11-20",
        "reason": "ricequant_v2_exposure_not_ready",
        "probe_code": "000001.XSHE",
    }
    client.risk_piece.assert_called_once_with(
        "exposure", "2026-11-20", ["000001.XSHE"], model="v2", industry_mapping="sws_2021"
    )

    cursor.fetchall.side_effect = [
        [(3, "000001.SZ", "XSHE", date(1991, 4, 3), None, "listed")],
        [],
    ]
    client.risk_piece.return_value = pd.DataFrame()
    assert probe_upstream_exposure(conn, client, day, options)["ready"] is False

    cursor.fetchall.side_effect = [
        [(3, "000001.SZ", "XSHE", date(1991, 4, 3), None, "listed")],
        [],
    ]
    client.risk_piece.return_value = pd.DataFrame(
        {"beta": [1.0]},
        index=pd.MultiIndex.from_tuples(
            [("000001.XSHE", pd.Timestamp("2026-11-20"))], names=["order_book_id", "date"]
        ),
    )
    ready = probe_upstream_exposure(conn, client, day, options)
    assert ready == {
        "ready": True,
        "status": "ready",
        "day": "2026-11-20",
        "probe_code": "000001.XSHE",
    }


def test_cli_probe_upstream_pending_exits_zero_without_archiving_or_fetching(monkeypatch, tmp_path):
    from argparse import Namespace
    from contextlib import contextmanager
    from types import SimpleNamespace

    from gr_data.diagnosis_daily import cli

    day1, day2 = date(2026, 11, 19), date(2026, 11, 20)
    conn = Mock()
    conn.transaction.return_value.__enter__ = Mock()
    conn.transaction.return_value.__exit__ = Mock(return_value=False)
    conn.execute.return_value.fetchall.return_value = [(day1,), (day2,)]
    conn.execute.return_value.fetchone.return_value = (2,)

    @contextmanager
    def connection(pg):
        yield conn

    monkeypatch.setattr("gr_data.cli._pg", lambda cfg: Mock())
    monkeypatch.setattr("gr_data.raw.tushare.client.TushareProClient", Mock())
    monkeypatch.setattr("gr_data.raw.ricequant.client.RqdatacClient", Mock())
    monkeypatch.setattr(cli, "connect", connection)
    monkeypatch.setattr(
        cli, "latest_publication", lambda c: {"as_of_date": date(2026, 11, 18), "valid": True}
    )

    monkeypatch.setattr(cli, "preflight_auto_replay", Mock())
    residual = tmp_path / "diagnosis/daily/2026-11-20/residual.json"
    write_json(residual, {"keep": True})
    monkeypatch.setattr(
        cli,
        "probe_upstream",
        lambda pg, d, **kw: (
            {"ready": True, "status": "ready", "day": str(d), "probe_code": "000001.XSHE"}
            if d == day1
            else {
                "ready": False,
                "status": "pending_upstream",
                "day": str(d),
                "reason": "ricequant_v2_exposure_not_ready",
                "probe_code": "000001.XSHE",
            }
        ),
    )
    prepare_call = Mock(return_value={"version_id": "v-day1"})
    apply_call = Mock(return_value={"version_id": "v-day1", "day": str(day1)})
    monkeypatch.setattr(cli, "prepare", prepare_call)
    monkeypatch.setattr(cli, "apply", apply_call)
    cfg = Mock(raw_root=tmp_path, environment=SimpleNamespace(values={}))

    # 独立 probe 只读检查不覆盖 last-run.json。
    probe_only = Namespace(
        action="probe",
        artifact=None,
        day=day2,
        start=None,
        end=None,
        reuse_raw=None,
        probe_upstream=False,
    )
    assert cli.run(probe_only, cfg) == 0
    assert not (tmp_path / "diagnosis/daily/last-run.json").exists()

    # 单日未就绪：零写退出 0，不归档 _failed，不调用 prepare。
    prep_args = Namespace(
        action="prepare",
        artifact=None,
        day=day2,
        start=None,
        end=None,
        reuse_raw=None,
        probe_upstream=True,
    )
    assert cli.run(prep_args, cfg) == 0
    prepare_call.assert_not_called()
    assert residual.exists() and not (tmp_path / "diagnosis/daily/_failed").exists()
    state = json.loads((tmp_path / "diagnosis/daily/last-run.json").read_text())
    assert state == {
        "status": "pending_upstream",
        "day": "2026-11-20",
        "reason": "ricequant_v2_exposure_not_ready",
    }

    # 多日 run：day1 已就绪正常发布，day2 未就绪干净停步并返回 0。
    run_args = Namespace(
        action="run",
        artifact=None,
        day=None,
        start=day1,
        end=day2,
        reuse_raw=None,
        probe_upstream=True,
    )
    assert cli.run(run_args, cfg) == 0
    assert prepare_call.call_count == 1 and apply_call.call_count == 1
    assert residual.exists() and not (tmp_path / "diagnosis/daily/_failed").exists()
    run_state = json.loads((tmp_path / "diagnosis/daily/last-run.json").read_text())
    assert run_state["status"] == "pending_upstream" and run_state["day"] == "2026-11-20"
    assert run_state["publications"] == [{"version_id": "v-day1", "day": "2026-11-19"}]


def test_collect_risk_reuse_raw_skips_live_sdk_when_bundle_exists(tmp_path):
    from typing import Any, cast

    import numpy as np
    import pandas as pd
    from gr_data.common.paths import RawPaths
    from gr_data.common.ricequant_symbol_intervals import symbol_rule_evidence
    from gr_data.common.ricequant_universe import build_universe_provider
    from gr_data.config.ricequant import RicequantImportOptions
    from gr_data.config.ricequant_risk import RiskOptions
    from gr_data.diagnosis_daily.collect import collect_risk
    from gr_data.raw.base import RawContext
    from gr_data.raw.ricequant.risk_shapes import STYLE_FACTORS
    from gr_data.raw.ricequant.riskmodel import run_risk_raw

    day = date(2026, 11, 20)
    options = RiskOptions(
        "v2",
        "sws_2021",
        day,
        day,
        (),
        {
            "factor_return": "dec_daily",
            "specific_return": "dec_daily",
            "covariance": "dec2_annual",
            "specific_risk": "dec_annual",
        },
        "verified",
        universe_policy="listed_cn_a_v2",
        purpose="production",
        production_symbol_rules_version="cn_stock_code_intervals_v4",
    )
    metadata = {
        "instruments": [
            {
                "instrument_id": 1,
                "symbol": "000001.SZ",
                "exchange": "XSHE",
                "list_date": "1991-04-03",
                "delist_date": None,
                "status": "listed",
            }
        ],
        "aliases": [{"source": "tushare", "source_symbol": "000001.SZ", "instrument_id": 1}],
    }
    reference = {
        "sdk_version": "fixture",
        "instruments": [
            {
                "order_book_id": "000001.XSHE",
                "listed_date": "1991-04-03",
                "de_listed_date": "0000-00-00",
            }
        ],
        "sdk_mapping": {"000001.XSHE": "000001.XSHE"},
    }
    factors = sorted(STYLE_FACTORS["v2"] | {"comovement", "银行"})

    class CaptureClient:
        def get_quota(self):
            return {"bytes_limit": 1000000, "bytes_used": 0}

        def get_trading_dates(self, start, end):
            return [day]

        def risk_piece(self, piece, d, codes, *, model, industry_mapping):
            if piece == "covariance":
                return pd.DataFrame(np.eye(len(factors)) * 0.001, columns=factors, index=factors)
            if piece == "factor_return":
                return pd.DataFrame(
                    [[0.001] * len(factors)], index=pd.DatetimeIndex([d]), columns=factors
                )
            if piece == "exposure":
                row = {f: (1.0 if f in {"comovement", "银行"} else 0.0) for f in factors}
                return pd.DataFrame(
                    [row],
                    index=pd.MultiIndex.from_tuples(
                        [("000001.XSHE", pd.Timestamp(d))], names=["order_book_id", "date"]
                    ),
                )
            return pd.DataFrame([[0.2]], index=pd.DatetimeIndex([d]), columns=["000001.XSHE"])

    paths = RawPaths(tmp_path / "raw")
    provider = build_universe_provider(
        metadata,
        reference,
        universe_policy="listed_cn_a_v2",
        mapping_version="alias_v2",
        symbol_rules=symbol_rule_evidence("cn_stock_code_intervals_v4"),
    )
    run_risk_raw(
        cast(Any, CaptureClient()),
        RawContext(paths),
        options,
        RicequantImportOptions(datasets={"rq_risk_model": options}),
        mode="init",
        universe_provider=provider,
        capture_callback=lambda _: None,
    )

    class OfflineClient:
        def __getattr__(self, name):
            pytest.fail(f"reuse_raw must not call live RiceQuant SDK: {name}")

    result = collect_risk(OfflineClient(), paths, day, options, metadata, reuse_raw=True)
    assert result["security_ids"] == [1]
    assert (paths.dataset_dir("ricequant", "daily_capture") / "manifest.json").exists()
    assert (paths.dataset_dir("ricequant", "daily_capture") / "preflight.json").exists()


def test_quota_expiry_warning_and_snapshot_metadata(caplog):
    import logging

    from gr_data.raw.ricequant.fetchers.supplements import _check_quota
    from gr_data.raw.ricequant.riskmodel import _quota_snapshot

    client = Mock()
    client.get_quota.return_value = {"bytes_limit": 1000, "bytes_used": 100}
    with caplog.at_level(logging.WARNING):
        _check_quota(client, 0.1)
        plain = _quota_snapshot(client)
    assert set(plain) == {"observed_at", "bytes_used", "bytes_limit"}
    assert not caplog.records

    client.get_quota.return_value = {
        "bytes_limit": 1000,
        "bytes_used": 100,
        "remaining_days": 45,
    }
    with caplog.at_level(logging.WARNING):
        ok_snap = _quota_snapshot(client)
    assert ok_snap["remaining_days"] == 45 and not caplog.records

    client.get_quota.return_value = {
        "bytes_limit": 1000,
        "bytes_used": 100,
        "remaining_days": 18,
        "expire_date": "2026-12-11",
        "account_secret": "must-not-persist",
    }
    with caplog.at_level(logging.WARNING):
        _check_quota(client, 0.1)
        warn_snap = _quota_snapshot(client)
    assert warn_snap["remaining_days"] == 18
    assert warn_snap["expire_date"] == "2026-12-11"
    assert "account_secret" not in warn_snap
    assert len(caplog.records) == 2
    assert all("remaining_days=18" in r.message and "30-day" in r.message for r in caplog.records)


def test_v4_daily_contract_and_l4_covariance_preflight(monkeypatch):
    import numpy as np
    from gr_data.diagnosis_daily import (
        CONTRACT,
        METRICS,
        V3_METRICS,
        V4_METRICS,
        collect as daily_collect,
    )
    from gr_data.diagnosis_daily.collect import validate_l4_covariance
    from gr_data.diagnostic_publication import admit_risk_universe, publish_version
    from gr_data.raw.ricequant.risk_shapes import STYLE_FACTORS

    assert CONTRACT == "diag-publication-v4"
    assert METRICS == V4_METRICS
    assert len(V3_METRICS) == 7 and len(V4_METRICS) == 12
    assert set(V3_METRICS) < set(V4_METRICS)

    factors = sorted(STYLE_FACTORS["v2"] | {"comovement", "银行"})
    # 模拟存储层 pct2_annual（非对角相关矩阵，需要真实迭代收敛）
    k = len(factors)
    rng = np.random.default_rng(7)
    a = rng.normal(size=(k, k))
    cov = (a @ a.T / k + np.eye(k) * 0.5) * 100.0
    checked = validate_l4_covariance(cov, factors, model="v2")
    assert checked["l4_orth_verified"] is True
    assert checked["l4_min_corr_eigenvalue"] > 1e-12
    assert checked["l4_max_orth_offdiag"] <= 1e-8
    assert checked["l4_max_conservation_rel_err"] <= 1e-8
    assert checked["l4_torsion_iterations"] >= 1

    # 最小扭转不收敛的协方差矩阵必须被预检拒绝（不能签发 l4_orth_verified=true）。
    monkeypatch.setattr(daily_collect, "_L4_TORSION_MAX_ITER", 1)
    with pytest.raises(ValueError, match="did not converge"):
        validate_l4_covariance(cov, factors, model="v2")
    monkeypatch.undo()

    # 18 维病态反例：矩阵最大元素归一化误差远小于 1e-8 且迭代快速收敛，但低方差单股方向
    # 相对守恒误差 > 1e-8（超 API 阈值）；按原协方差归一化的预检必须拒绝。
    ill_corr = np.eye(k)
    ill_corr[0, 1] = ill_corr[1, 0] = 1.0 - 5e-9
    ill_stds = np.ones(k) * 0.2
    ill_stds[0] = ill_stds[1] = 0.005
    ill_stds[2] = 0.8
    ill_cov = ill_corr * np.outer(ill_stds, ill_stds) * 10000.0
    with pytest.raises(ValueError, match="not conserved"):
        validate_l4_covariance(ill_cov, factors, model="v2")

    # 高条件数边界（~9e7）：即使单次预检误差略低于 1e-8，条件数浮点舍入预算也必须阻断。
    cond_corr = np.eye(k)
    cond_corr[0, 1] = cond_corr[1, 0] = 1.0 - 1e-7
    cond_stds = np.ones(k) * 0.2
    cond_stds[0] = cond_stds[1] = 0.01
    cond_stds[2] = 0.5
    cond_cov = cond_corr * np.outer(cond_stds, cond_stds) * 10000.0
    with pytest.raises(ValueError, match="not conserved"):
        validate_l4_covariance(cond_cov, factors, model="v2")

    # 缺少市场因子或风格因子必须阻断。
    with pytest.raises(ValueError, match="comovement"):
        validate_l4_covariance(
            np.eye(len(factors) - 1), [f for f in factors if f != "comovement"], model="v2"
        )
    with pytest.raises(ValueError, match="style factors missing"):
        validate_l4_covariance(
            np.eye(len(factors) - 1), [f for f in factors if f != "beta"], model="v2"
        )

    # 未知模型或重复因子名必须阻断。
    with pytest.raises(ValueError, match="unsupported risk model"):
        validate_l4_covariance(cov, factors, model="unknown_model")
    with pytest.raises(ValueError, match="duplicate factor codes"):
        validate_l4_covariance(np.eye(2), ["comovement", "comovement"], model="v2")

    # 近奇异因子相关矩阵必须阻断。
    singular = np.eye(k) * 100.0
    singular[0, 1] = singular[1, 0] = 100.0
    with pytest.raises(ValueError, match="near-singular"):
        validate_l4_covariance(singular, factors, model="v2")

    # 通用发布入口拒绝不完整 v4 指标清单（须恰好 12 项）。
    import asyncio
    from uuid import uuid4

    with pytest.raises(ValueError, match="exact 12"):
        asyncio.run(
            admit_risk_universe(
                Mock(),
                run_id=uuid4(),
                receipt_id=uuid4(),
                as_of_date=date(2026, 11, 23),
                instrument_ids=[1],
                factor_order_hash="h",
                units_evidence={"x": 1},
                evidence={"l4_orth_verified": True},
                metrics=V3_METRICS,
                contract_version="diag-publication-v4",
            )
        )
    with pytest.raises(ValueError, match="exact 12"):
        asyncio.run(
            publish_version(
                Mock(),
                version_id="v4-partial",
                as_of_date=date(2026, 11, 23),
                components=[],
                available_options={
                    "publication_scope": {
                        "scope_type": "security_universe",
                        "metrics": V3_METRICS,
                    }
                },
                contract_version="diag-publication-v4",
            )
        )


def test_auto_replay_date_and_run_day_range_gate(monkeypatch, tmp_path, capsys):
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import gr_data.diagnosis_daily as daily
    from gr_data.diagnosis_daily import cli

    class ShanghaiAfternoon(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 3, 17, tzinfo=tz)

    monkeypatch.setattr(cli, "datetime", ShanghaiAfternoon)
    monkeypatch.setattr("gr_data.cli._pg", lambda cfg: Mock())
    ts, rq = Mock(), Mock()
    monkeypatch.setattr("gr_data.raw.tushare.client.TushareProClient", ts)
    monkeypatch.setattr("gr_data.raw.ricequant.client.RqdatacClient", rq)
    cfg = Mock(raw_root=tmp_path, environment=SimpleNamespace(values={}))
    parser = build_parser()
    args = parser.parse_args(["diagnosis-daily", "run", "--day", "2026-12-03", "--probe-upstream"])
    assert cli.run(args, cfg) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending_upstream"
    args.start = date(2026, 12, 2)
    assert cli.run(args, cfg) == 1
    args.day, args.end = None, date(2026, 12, 3)
    assert cli.run(args, cfg) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending_upstream"
    ts.assert_not_called()
    rq.assert_not_called()

    # 默认上界是上海昨日，省略 --end 仍应执行补跑。
    yesterday = date(2026, 12, 2)
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = [(yesterday,)]
    conn.execute.return_value.fetchone.return_value = (1,)
    connection = MagicMock()
    connection.return_value.__enter__.return_value = conn
    monkeypatch.setattr(cli, "connect", connection)
    monkeypatch.setattr(
        cli,
        "latest_publication",
        lambda _: {
            "as_of_date": date(2026, 12, 1),
            "valid": True,
        },
    )
    prepare_day = Mock(return_value={"version_id": "v1"})
    apply_day = Mock(return_value={"version_id": "v1"})
    monkeypatch.setattr(cli, "prepare", prepare_day)
    monkeypatch.setattr(cli, "apply", apply_day)
    args = parser.parse_args(["diagnosis-daily", "run", "--start", str(yesterday)])
    assert cli.run(args, cfg) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert prepare_day.call_args.args[2] == yesterday
    assert prepare_day.call_args.kwargs["auto_replay"] is True
    apply_day.assert_called_once()

    future = date(2026, 12, 8)
    args = parser.parse_args(["diagnosis-daily", "run", "--day", str(future)])
    assert cli.run(args, cfg) == 1
    previous = json.loads((tmp_path / "diagnosis/daily/last-run.json").read_text())
    assert previous["status"] == "failed"
    assert previous["reason"] == "Invalid completed trading-day range"
    prepare_day.assert_called_once()
    apply_day.assert_called_once()

    monkeypatch.setattr(daily, "datetime", ShanghaiAfternoon)
    direct_connect = Mock()
    monkeypatch.setattr(daily, "connect", direct_connect)
    with pytest.raises(ValueError, match="future"):
        prepare(Mock(), tmp_path / "future", future, tushare=ts, ricequant=rq, auto_replay=True)
    direct_connect.assert_not_called()


def test_reverify_existing_benchmarks_requires_legacy_prefix():
    from gr_data.common.benchmark import benchmark_version
    from gr_data.diagnosis_daily.replay_inputs import reverify_existing_benchmarks

    day, symbol = date(2026, 12, 2), "H00300.CSI"
    version = benchmark_version(symbol, {day: 0.01})
    legacy = {"instrument_id": 1, "symbol": symbol, "version": version}
    bare = {**legacy, "version": version.removeprefix("tushare-tr-")}
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [(day, 0.01)]
    assert reverify_existing_benchmarks(conn, [legacy, bare], day=day) == [legacy]


def test_cli_refresh_empty_roe_flag_parses_and_forwards(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from gr_data.diagnosis_daily import cli

    parser = build_parser()
    args = parser.parse_args(
        [
            "diagnosis-daily",
            "prepare",
            "--day",
            "2026-11-06",
            "--no-auto-replay",
            "--refresh-empty-roe",
        ]
    )
    assert args.refresh_empty_roe is True

    monkeypatch.setattr("gr_data.cli._pg", lambda cfg: Mock())
    monkeypatch.setattr("gr_data.raw.tushare.client.TushareProClient", Mock())
    monkeypatch.setattr("gr_data.raw.ricequant.client.RqdatacClient", Mock())
    captured: dict[str, object] = {}

    def fake_prepare(pg, artifact, day, **kwargs):
        captured.update(kwargs)
        return {"version_id": "diag-v4-test"}

    monkeypatch.setattr(cli, "prepare", fake_prepare)
    cfg = Mock(raw_root=tmp_path, environment=SimpleNamespace(values={}))
    assert cli.run(args, cfg) == 0
    assert captured["refresh_empty_roe"] is True


def test_annual_bootstrap_targets_distinguishes_true_empty_from_future_announcement(tmp_path):
    import pandas as pd
    from gr_data.common.paths import RawPaths
    from gr_data.diagnosis_daily import _annual_bootstrap_targets

    calls: list[tuple[str, str]] = []

    class Supplier:
        def query_all(self, endpoint, **params):
            assert endpoint == "fina_indicator"
            calls.append((params["ts_code"], params["period"]))
            if params["ts_code"] == "688999.SH":
                return pd.DataFrame()
            # 供应商已有记录但公告日晚于目标日：不应归类为供应商空观察
            return pd.DataFrame(
                {
                    "ts_code": [params["ts_code"]],
                    "end_date": [params["period"]],
                    "ann_date": ["20261201"],
                    "roe_waa": [15.0],
                    "update_flag": ["0"],
                }
            )

    paths = RawPaths(tmp_path)
    targets = [
        ("688999.SH", date(2025, 12, 31)),
        ("688999.SH", date(2024, 12, 31)),
        ("688888.SH", date(2025, 12, 31)),
    ]
    frame, observed, empty_targets = _annual_bootstrap_targets(
        paths, targets, date(2026, 11, 10), Supplier(), False
    )
    assert len(calls) == 3
    assert empty_targets == [
        ("688999.SH", date(2025, 12, 31)),
        ("688999.SH", date(2024, 12, 31)),
    ]
    assert frame.height == 1 and observed.utcoffset() is not None

    # reuse=True 须校验收据范围与 empty_targets 一致
    reuse_frame, _, reuse_empty = _annual_bootstrap_targets(
        paths, targets, date(2026, 11, 10), None, True
    )
    assert reuse_frame.height == 1 and reuse_empty == empty_targets

    receipt = paths.dataset_dir("tushare", "daily_capture") / "annual-bootstrap.json"
    tampered = json.loads(receipt.read_text())
    tampered["empty_targets"] = []
    write_json(receipt, tampered)
    with pytest.raises(ValueError, match="empty observation receipt"):
        _annual_bootstrap_targets(paths, targets, date(2026, 11, 10), None, True)


def test_prepare_filters_cooled_empty_roe_and_supports_refresh_bypass(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    import gr_data.diagnosis_daily as daily
    import pandas as pd
    from gr_data.config.ricequant_risk import RiskOptions
    from gr_data.diagnostic_publication import ENHANCED_BASIC_DATASETS

    day = date(2025, 1, 2)
    cooled_rows = [(2, date(2023, 12, 31))]  # 2023-12-31 冷却中，跨年新报告期 2024-12-31 未冷却

    class ReadOnlyConn:
        @contextmanager
        def transaction(self):
            yield

        def execute(self, query, args=None):
            assert query.startswith(("SET ", "SELECT "))
            rows: list[tuple[object, ...]] = []
            if "SELECT target,provider" in query:
                rows = [(table, "tushare") for table in ENHANCED_BASIC_DATASETS]
            elif "SELECT DISTINCT instrument_id" in query:
                rows = [(1,)]  # 标的 1 已有年报，标的 2 缺失年报
            elif "FROM ops.annual_roe_empty_observation" in query:
                rows = list(cooled_rows)
            return SimpleNamespace(fetchone=lambda: (1,), fetchall=lambda: rows)

    @contextmanager
    def fake_connect(pg):
        yield ReadOnlyConn()

    previous = {"as_of_date": day - timedelta(days=1), "data_version_id": "prev", "valid": True}
    options = RiskOptions("v2", "sws_2021", day, day, (), {}, "verified")
    monkeypatch.setattr(daily, "connect", fake_connect)
    monkeypatch.setattr(daily, "latest_publication", lambda c: previous)
    monkeypatch.setattr(daily, "get_importer_version", lambda **kwargs: "code")
    monkeypatch.setattr(daily, "risk_options", lambda *args: options)
    monkeypatch.setattr(daily, "fingerprints", lambda *args: {"ok": "baseline"})
    monkeypatch.setattr(daily, "collect_tushare", lambda *args: datetime.now(timezone.utc))
    monkeypatch.setattr(
        daily,
        "collect_risk",
        lambda *args, **kwargs: {
            "security_ids": [1, 2],
            "quality": {"publication_eligible": True, "l4_orth_verified": True},
            "manifest": {"observation_id": "obs-1"},
        },
    )

    def fake_normalize(conn, paths, target_day, observed):
        empty_indicator = pl.DataFrame(
            schema={
                "instrument_id": pl.Int64,
                "end_date": pl.Date,
                "ann_date": pl.Date,
                "roe": pl.Decimal(precision=12, scale=6),
                "source": pl.String,
                "source_revision": pl.String,
                "available_at": pl.Datetime(time_unit="us", time_zone="UTC"),
            }
        )
        frames = {
            "classify.instrument_industry": pl.DataFrame({"instrument_id": [1, 2]}),
            "fundamental.indicator_q": empty_indicator,
        }
        return (
            frames,
            {"instruments": [{"instrument_id": 1}, {"instrument_id": 2}]},
            {"600000.SH": 1, "688999.SH": 2},
            target_day - timedelta(days=30),
        )

    monkeypatch.setattr(daily, "normalize_tushare", fake_normalize)

    probed: list[tuple[str, str]] = []

    class EmptyTushare:
        def query_all(self, endpoint, **params):
            assert endpoint == "fina_indicator"
            probed.append((params["ts_code"], params["period"]))
            return pd.DataFrame()

    # 默认模式：跳过冷却中的 20231231，仅探测跨年新报告期 20241231
    ev1 = prepare(
        Mock(),
        tmp_path / "run-cached",
        day,
        tushare=EmptyTushare(),
        ricequant=Mock(),
        auto_replay=False,
    )
    assert probed == [("688999.SH", "20241231")]
    empty_obs = ev1["annual_roe_empty_observations"]
    assert empty_obs["observed_day"] == "2025-01-02"
    assert empty_obs["next_probe_day"] == "2025-01-16"
    assert empty_obs["entries"] == [{"instrument_id": 2, "period": "2024-12-31"}]

    # refresh_empty_roe=True：忽略冷却，强制重探两年报告期
    probed.clear()
    ev2 = prepare(
        Mock(),
        tmp_path / "run-refresh",
        day,
        tushare=EmptyTushare(),
        ricequant=Mock(),
        auto_replay=False,
        refresh_empty_roe=True,
    )
    assert probed == [("688999.SH", "20241231"), ("688999.SH", "20231231")]
    assert len(ev2["annual_roe_empty_observations"]["entries"]) == 2


def test_sync_annual_roe_empty_observations_clears_arrived_and_skips_reinsert():
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from decimal import Decimal
    from typing import Any, cast

    from gr_data.diagnosis_daily import _sync_annual_roe_empty_observations

    executed: list[tuple[str, Any]] = []

    class FakeCursor:
        def __init__(self) -> None:
            self.rowcount = 0

        def execute(self, sql_text, params=None):
            executed.append((sql_text, params))
            self.rowcount = 2

        def executemany(self, sql_text, params):
            rows = list(params)
            executed.append((sql_text, rows))
            self.rowcount = len(rows)

    class FakeConn:
        @contextmanager
        def cursor(self):
            yield FakeCursor()

    # 标的 1 与标的 2 均已到达 12-31 年报，标的 3 探测为空
    indicator_frame = pl.DataFrame(
        {
            "instrument_id": [1, 2],
            "end_date": [date(2025, 12, 31), date(2025, 12, 31)],
            "ann_date": [date(2026, 4, 20), date(2026, 4, 21)],
            "roe": [Decimal("0.12"), Decimal("0.15")],
            "source": ["tushare", "tushare"],
            "source_revision": ["0", "0"],
            "available_at": [datetime.now(timezone.utc), datetime.now(timezone.utc)],
        }
    )
    empty_evidence = {
        "source": "tushare",
        "observed_day": "2026-04-22",
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "next_probe_day": "2026-05-06",
        "entries": [
            {"instrument_id": 2, "period": "2024-12-31"},  # 已到 2025 年报，不得再写空观察
            {"instrument_id": 3, "period": "2025-12-31"},
        ],
    }
    stats = _sync_annual_roe_empty_observations(
        cast("Any", FakeConn()), indicator_frame, empty_evidence
    )
    assert stats == {"cleared": 2, "recorded": 1}
    assert executed[0][0].startswith("DELETE FROM ops.annual_roe_empty_observation")
    assert executed[0][1] == ("tushare", [1, 2])
    assert len(executed[1][1]) == 1 and executed[1][1][0][1] == 3


def test_calibrated_risk_options_variant_isolation_and_guard():
    from gr_data.common.ricequant_specs import RqConfigurationError
    from gr_data.config.ricequant_risk import (
        CALIBRATED_V2_SWS2021_EVIDENCE,
        CALIBRATED_V2_SWS2021_SOURCE_UNITS,
        TUSHARE_UNIVERSE_POLICY,
        RiskOptions,
        parse_risk_options,
    )

    base_cfg = {
        "selected": True,
        "permission_confirmed": True,
        "model": "v2",
        "industry_mapping": "sws_2021",
        "start_date": "2026-10-16",
        "end_date": "2026-10-16",
        "universe_policy": TUSHARE_UNIVERSE_POLICY,
        "purpose": "production",
        "source_units": dict(CALIBRATED_V2_SWS2021_SOURCE_UNITS),
        "units_evidence": CALIBRATED_V2_SWS2021_EVIDENCE,
    }
    uncal = parse_risk_options(base_cfg)
    cal = parse_risk_options({**base_cfg, "calibrated": True})

    assert uncal.calibrated is False
    assert "calibrated" not in uncal.identity
    assert cal.calibrated is True
    assert cal.identity["calibrated"] is True
    assert cal.variant_id != uncal.variant_id

    # 与旧版直接构造（不传 calibrated）保持逐字节同 variant_id
    legacy = RiskOptions(
        model="v2",
        industry_mapping="sws_2021",
        start_date=date(2026, 10, 16),
        end_date=date(2026, 10, 16),
        order_book_ids=(),
        source_units=dict(CALIBRATED_V2_SWS2021_SOURCE_UNITS),
        units_evidence=CALIBRATED_V2_SWS2021_EVIDENCE,
        universe_policy=TUSHARE_UNIVERSE_POLICY,
        purpose="production",
    )
    assert legacy.variant_id == uncal.variant_id

    # 非 v2 / 非 sws_2021 / 非 production / 非标准单位 / 非布尔均拒绝 calibrated=True
    for bad in (
        {**base_cfg, "calibrated": "true"},
        {**base_cfg, "calibrated": True, "purpose": "validation"},
        {**base_cfg, "calibrated": True, "model": "v1"},
        {**base_cfg, "calibrated": True, "industry_mapping": "citics_2019"},
        {
            **base_cfg,
            "calibrated": True,
            "source_units": {**CALIBRATED_V2_SWS2021_SOURCE_UNITS, "covariance": "pct2_annual"},
        },
    ):
        with pytest.raises(RqConfigurationError):
            parse_risk_options(bad)


def test_diagnosis_daily_risk_options_enables_calibrated_only_for_v2_sws2021(monkeypatch):
    from typing import Any, cast

    from gr_data import diagnosis_daily as daily
    from gr_data.config.ricequant_risk import (
        CALIBRATED_V2_SWS2021_EVIDENCE,
        CALIBRATED_V2_SWS2021_SOURCE_UNITS,
        TUSHARE_UNIVERSE_POLICY,
    )

    pub = {"available_options": {"publication_scope": {"run_id": "run-1"}}}
    base_units = {
        "purpose": "production",
        "model": "v2",
        "industry_mapping": "sws_2021",
        "universe_policy": TUSHARE_UNIVERSE_POLICY,
        "source_units": dict(CALIBRATED_V2_SWS2021_SOURCE_UNITS),
        "units_evidence": "legacy-evidence",
        "universe_evidence": {"symbol_rules_version": "cn_stock_code_intervals_v4"},
    }

    monkeypatch.setattr(daily, "_row", lambda _conn, _sql, _params: {"units": base_units})
    opts_cal = daily.risk_options(cast("Any", object()), date(2026, 12, 22), pub)
    assert opts_cal.calibrated is True
    assert opts_cal.units_evidence == CALIBRATED_V2_SWS2021_EVIDENCE

    non_sws = {**base_units, "industry_mapping": "citics_2019"}
    monkeypatch.setattr(daily, "_row", lambda _conn, _sql, _params: {"units": non_sws})
    opts_uncal = daily.risk_options(cast("Any", object()), date(2026, 12, 22), pub)
    assert opts_uncal.calibrated is False
    assert opts_uncal.units_evidence == "legacy-evidence"


def test_ricequant_run_metadata_persists_options_calibrated_flag(monkeypatch):
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from typing import Any, cast

    from gr_data.config.ricequant_risk import (
        CALIBRATED_V2_SWS2021_EVIDENCE,
        CALIBRATED_V2_SWS2021_SOURCE_UNITS,
        TUSHARE_UNIVERSE_POLICY,
        RiskOptions,
    )
    from gr_data.ingest.ricequant import riskmodel

    inserted_payloads: list[tuple[Any, ...]] = []
    monkeypatch.setattr(riskmodel, "upsert_rows", lambda *_a, **_kw: 0)

    class FakeCursor:
        def __init__(self) -> None:
            self._last_row: tuple[Any, ...] | None = None

        def execute(self, sql_text: str, params: tuple[Any, ...]) -> None:
            if sql_text.startswith("INSERT INTO factor.model_run"):
                inserted_payloads.append(params)
                self._last_row = (*params[:8], params[8].obj, *params[9:])

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._last_row

    class FakeConn:
        @contextmanager
        def cursor(self):
            yield FakeCursor()

    opts = RiskOptions(
        model="v2",
        industry_mapping="sws_2021",
        start_date=date(2026, 12, 22),
        end_date=date(2026, 12, 22),
        order_book_ids=(),
        source_units=dict(CALIBRATED_V2_SWS2021_SOURCE_UNITS),
        units_evidence=CALIBRATED_V2_SWS2021_EVIDENCE,
        universe_policy=TUSHARE_UNIVERSE_POLICY,
        purpose="production",
        calibrated=True,
    )
    manifest = {
        "day": "2026-12-22",
        "observation_id": "obs-cal-1",
        "purpose": "production",
        "universe_hash": "u",
        "coverage_hash": "c",
        "coverage_counts": {"candidate": 1, "complete": 1, "included": 1},
        "files": {},
        "universe": {
            "metadata_hash": "m",
            "reference": {
                "snapshot_hash": "s",
                "sdk_version": "3.8.3",
                "boundary_rule": "r",
                "alias_selection_rule": "a",
            },
        },
    }
    riskmodel._run_metadata(
        cast("Any", FakeConn()),
        opts,
        manifest,
        ["comovement"],
        datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
    )
    opts_uncal = RiskOptions(
        model="v2",
        industry_mapping="sws_2021",
        start_date=date(2026, 12, 22),
        end_date=date(2026, 12, 22),
        order_book_ids=(),
        source_units=dict(CALIBRATED_V2_SWS2021_SOURCE_UNITS),
        units_evidence="legacy",
        universe_policy=TUSHARE_UNIVERSE_POLICY,
        purpose="production",
        calibrated=False,
    )
    riskmodel._run_metadata(
        cast("Any", FakeConn()),
        opts_uncal,
        manifest,
        ["comovement"],
        datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
    )
    assert len(inserted_payloads) == 2
    assert inserted_payloads[0][9] is True
    assert inserted_payloads[1][9] is False
