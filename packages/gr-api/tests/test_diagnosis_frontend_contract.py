"""前端契约回归：区块状态、请求隔离、有限数、报告及 HTTP/SSE 一致性。"""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from gr_api.deps import get_db, require_diagnosis_user
from gr_api.diagnosis_calc.exposure import (
    CalcHolding,
    IndustryAssignment,
    Valuation,
    compute_exposure,
)
from gr_api.diagnosis_calc.history import correlation_view, historical_volatility
from gr_api.diagnosis_calc.metrics import degraded, ok, unavailable
from gr_api.diagnosis_calc.sections import risk_section, structure_section
from gr_api.diagnosis_calc.weights import WEIGHT_UNITS, InputRow, normalize_plan
from gr_api.errors import BadRequest
from gr_api.logging_middleware import RequestIdMiddleware
from gr_api.middleware import SecurityHeadersMiddleware
from gr_api.routers import diagnosis as diagnosis_routes
from gr_api.routers.diagnosis import _stream_sections, router
from gr_api.schemas.diagnosis import RecomputeRequest, SnapshotRequest
from gr_api.schemas.diagnosis_response import (
    CalculationPayload,
    CorrelationMatrix,
    CovarianceSpec,
    DataQualityResponse,
    DiagnosisResult,
    ErrorResponse,
    ExposureMetrics,
    InstrumentFacts,
    MetricValue,
    ReplaySeries,
    ReportResponse,
    SectionResult,
    SharedReportResponse,
    SnapshotMeta,
    SnapshotProgress,
)
from gr_api.services import diagnosis as svc, diagnosis_presentation as view
from gr_db import POSTGRES_DDL_DIR
from pydantic import FiniteFloat, ValidationError
from starlette.types import Message


AS_OF = date(2026, 10, 29)
SPEC = {
    "params": {
        "cov_methods": ["forward", "historical"],
        "mktcap_bands_yi": [100, 500, 1000, 3000],
        "pb_bands": [1, 2, 4, 8],
    }
}
OPTIONS = {
    "industry_scheme": "sw2021",
    "industry_scheme_version": "2021",
    "benchmark_instrument_id": None,
    "benchmark_version": None,
    "correlation_window": {"start": "2025-10-28", "end": "2026-10-29"},
    "beta_window": {"start": "2025-10-28", "end": "2026-10-29"},
    "replay_start": None,
    "stats_window": None,
}


WINDOW = (date(2025, 10, 28), AS_OF)


def synthetic_returns(seed: int, n: int = 150) -> dict[date, float]:
    values = np.random.default_rng(seed).normal(0, 0.02, n)
    return {WINDOW[0] + timedelta(days=i): float(v) for i, v in enumerate(values)}


def history_sections(returns: dict[int, dict[date, float]]) -> dict[str, Any]:
    """用真实的历史计算与区块组装函数构造 B／D 区块。"""
    ids = sorted(returns)
    vols = {i: historical_volatility(returns[i], window=WINDOW, min_samples=120) for i in ids}
    view = correlation_view(returns, window=WINDOW, min_samples=120, high_threshold=0.7)
    return {
        "section_b": {"status": "ready", "value": risk_section(ids, vols)},
        "section_d": {
            "status": "ready",
            "value": structure_section(view, single_instrument=len(ids) == 1),
        },
    }


def fixture_row(*, coverage: float = 1.0, failed: bool = False) -> dict[str, Any]:
    """浦发银行加一行可选的未识别代码，按真实规范化与计算函数构造共享载体。"""
    rows = [
        InputRow(
            0,
            "600000.SH",
            Decimal(str(coverage)),
            "600000.SH",
            {"instrument_id": 1, "symbol": "600000.SH", "name": "浦发银行"},
        )
    ]
    if coverage < 1:
        rows.append(InputRow(1, "UNKNOWN", Decimal(str(1 - coverage)), "UNKNOWN", None))
    plan = normalize_plan(rows)
    metrics, facts = compute_exposure(
        [CalcHolding(i, Decimal(u) / WEIGHT_UNITS) for i, u in plan.quantized.items()],
        as_of=AS_OF,
        params=SPEC["params"],
        industry_scheme="sw2021",
        industry={1: IndustryAssignment("801780", "银行")},
        category={1: {"market": "cn_a", "asset_category": "equity"}},
        valuation={1: Valuation(AS_OF, Decimal("2e11"), Decimal("0.5"))},
    )
    payload = CalculationPayload.model_validate(
        {
            "cov": {"requested": ["forward", "historical"], "primary": None, "computed": []},
            "section_a": {"status": "ready", "value": metrics},
            **history_sections({1: synthetic_returns(1)}),
            **{key: svc._unavailable_section(key) for key in svc.SECTION_REASONS},
        }
    ).model_dump(mode="json")
    return {
        "plan_index": 0,
        "plan_id": "mine",
        "label": "我的方案",
        "weight_mode": plan.weight_mode,
        "input_context": plan.summary,
        "status": "failed" if failed else "partially_succeeded",
        "payload": None if failed else payload,
        "data_quality": None if failed else facts,
    }


def fixture_snapshot() -> dict[str, Any]:
    return {
        "snapshot_id": uuid4(),
        "resolved_spec_version": "v1-model-20261031",
        "resolved_as_of_date": AS_OF,
        "resolved_intent": "single_portfolio",
        "data_fingerprint": "fixture",
        "data_snapshot_at": datetime(2026, 10, 29, 18, tzinfo=ZoneInfo("Asia/Shanghai")),
        "resolved_options": OPTIONS,
        "base_snapshot_id": None,
    }


def fixture_result(*, coverage: float = 1.0, failed: bool = False) -> tuple[dict, dict]:
    row = fixture_row(coverage=coverage, failed=failed)
    shared = deepcopy(row)
    result = view.assemble(
        fixture_snapshot(), SPEC, [row], row["status"], report_mode=svc._report_mode
    )
    return result, shared


def test_all_sections_have_explicit_states_and_input_echo() -> None:
    result, _ = fixture_result()
    DiagnosisResult.model_validate(result)
    plan = result["plans"][0]
    a = plan["section_a"]["value"]
    assert a["hhi"]["value"] == 1
    assert [t["n"] for t in a["topn"]["value"]] == [1, 3, 5]
    assert a["max_industry"]["value"]["industry_name"] == "银行"
    assert plan["input"]["holdings"][0]["name"] == "浦发银行"
    assert plan["input"]["calculation_holdings"][0]["calculation_weight"] == 1
    risk = plan["section_b"]["value"]
    assert risk["instrument_betas"]["value"][0]["historical_volatility"]["status"] == "ok"
    assert risk["volatility"]["by_method"]["forward"]["reason_code"] == "data_not_validated"
    structure = plan["section_d"]["value"]
    assert structure["correlation"]["by_method"]["historical"]["reason_code"] == "not_applicable"
    assert plan["section_c"]["reason_code"] == "feature_not_available"
    assert plan["profile"]["reason_code"] == "spec_not_defined"
    assert all(b["status"] == "unavailable" for b in plan["blindspots"]["value"])
    assert result["comparison"]["reason_code"] == "not_applicable"
    assert plan["cov"] == {
        "requested": ["forward", "historical"],
        "forward_model": None,
        "primary": None,
        "computed": [],
    }
    assert result["options"] == OPTIONS
    assert result["run_status"] == "partially_succeeded"
    assert all(plan[key] is not None for key in view.SECTION_IDS)


def test_missing_input_changes_metrics_without_mutating_cache() -> None:
    result, shared = fixture_result(coverage=0.5)
    plan = result["plans"][0]
    a = plan["section_a"]["value"]
    assert plan["input"]["resolved_weight"] == 0.5
    assert a["hhi"]["status"] == "unavailable"
    assert "value" not in a["hhi"]
    assert a["topn"]["status"] == "unavailable"
    # 带缺失档的分布只降级，不判不可用（PA-13）
    assert a["industry_distribution"]["status"] == "degraded"
    assert shared["payload"]["section_a"]["value"]["hhi"]["status"] == "ok"
    issues = result["data_quality"]["plans"][0]["issues"]
    assert any(i["paths"] == ["/holdings/1"] and i["code"] == "unresolved" for i in issues)
    assert result["data_quality"]["plans"][0]["coverage_summary"]["symbol_resolution"] == 0.5


def test_degraded_coverage_remains_visible_in_both_report_levels() -> None:
    result, _ = fixture_result(coverage=0.9)
    assert result["plans"][0]["section_a"]["value"]["hhi"]["status"] == "degraded"
    for level in ("retail", "pro"):
        report = view.report(result, level, industry_labels={"801780": "银行"})
        ReportResponse.model_validate(report)
        assert report["disclosures"] == result["disclosures"]
        assert report["data_quality"] == result["data_quality"]
        sections = {s["section_id"]: s for s in report["sections"]}
        risk_blocks = sections["mine:risk"]["content"]["value"]
        vol_card = next(b for b in risk_blocks if b["type"] == "metric_cards")["items"][0]
        assert vol_card["label"] == "浦发银行 历史年化波动率"
        assert vol_card["value"]["status"] == "ok"
        assert sections["mine:history"]["content"]["reason_code"] == "feature_not_available"
        assert sections["mine:instrument"]["content"]["value"][0]["input"][
            "unresolved_weight"
        ] == pytest.approx(0.1)
        blocks = sections["mine:exposure"]["content"]["value"]
        cards = blocks[0]["items"]
        top1 = next(c for c in cards if c["metric_id"] == "top1")
        assert top1["value"]["status"] == "degraded"
        assert top1["value"]["value"] == pytest.approx(0.9)
        assert ("hhi" in {c["metric_id"] for c in cards}) == (level == "pro")
        industry = next(b for b in blocks if b.get("metric_id") == "industry_distribution")
        assert industry["labels"] == {"801780": "银行"}
        cap = next(b for b in blocks if b.get("metric_id") == "mktcap_distribution")
        assert cap["labels"]["1000_3000"] == "1000–3000 亿元"
        assert cap["labels"]["missing_or_invalid"] == "缺失或异常"


def test_failed_plan_is_preserved_with_safe_error_and_input() -> None:
    result, _ = fixture_result(failed=True)
    assert result["run_status"] == "failed"
    plan = result["plans"][0]
    assert plan["plan_id"] == "mine"
    assert plan["error"]["retryable"]
    assert all(plan[key]["status"] == "failed" for key in view.SECTION_IDS)
    ReportResponse.model_validate(view.report(result))


@pytest.mark.parametrize(
    "body",
    [
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": " "}]}]},
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": "A"}]}] * 2},
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": "A"}]}], "intent": "rebalance_amount"},
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": "A"}]}], "user_level": "pro"},
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": "A", "weight": "NaN"}]}]},
        {
            "plans": [{"plan_id": "p", "holdings": [{"symbol": "A"}]}],
            "options": {"correlation_window": {"start": "2026-01-02", "end": "2026-01-02"}},
        },
        {"plans": [{"plan_id": "p", "holdings": [{"symbol": "A"}]}], "options": {"bogus": 1}},
    ],
)
def test_requests_reject_ambiguous_or_nonfinite_input(body: dict) -> None:
    with pytest.raises(ValidationError):
        SnapshotRequest.model_validate(body)


@pytest.mark.parametrize(
    "body",
    [
        {"reset_to_default": ["benchmark", "benchmark"]},
        {"options": {"benchmark": "000300.SH"}, "reset_to_default": ["benchmark"]},
        {"reset_to_default": ["unknown"]},
    ],
)
def test_recompute_request_rejects_conflicting_reset(body: dict) -> None:
    with pytest.raises(ValidationError):
        RecomputeRequest.model_validate(body)


@pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
def test_finite_metric_rejects_invalid_value(value: float | None) -> None:
    with pytest.raises(ValidationError):
        MetricValue[FiniteFloat].model_validate({"status": "ok", "method": "exact", "value": value})


def test_unavailable_cannot_carry_a_number_or_null_section() -> None:
    with pytest.raises(ValidationError):
        MetricValue[FiniteFloat].model_validate(
            {**view.unavailable("spec_not_defined", "未定"), "value": 0}
        )
    with pytest.raises(ValidationError):
        SectionResult[FiniteFloat].model_validate(None)


def test_topn_must_contain_one_three_and_five_exactly_once() -> None:
    result, _ = fixture_result()
    metrics = deepcopy(result["plans"][0]["section_a"]["value"])
    metrics["topn"]["value"] = metrics["topn"]["value"][:2]
    with pytest.raises(ValidationError, match="n=1, 3 and 5"):
        ExposureMetrics.model_validate(metrics)


def test_roe_with_value_requires_report_year_and_announcement_date() -> None:
    facts = {
        "total_mv_yi": {
            "status": "unavailable",
            "reason_code": "data_not_validated",
            "reason": "x",
        },
        "pb": {"status": "unavailable", "reason_code": "data_not_validated", "reason": "x"},
        "valuation_date": None,
        "roe": {"status": "ok", "value": 0.12, "method": "exact"},
        "roe_report_year": None,
        "roe_ann_date": None,
    }
    with pytest.raises(ValidationError, match="roe_report_year"):
        InstrumentFacts.model_validate(facts)


def test_replay_nav_must_be_positive_and_truncation_consistent() -> None:
    base = {
        "build_start": "2026-01-05",
        "dates": ["2026-01-05", "2026-01-06"],
        "nav": [1.0, 0.0],
        "stock_position": [1.0, 1.0],
        "unexecuted": [],
        "limiting_instrument_ids": [],
    }
    with pytest.raises(ValidationError):
        ReplaySeries.model_validate(base)
    with pytest.raises(ValidationError, match="together"):
        ReplaySeries.model_validate({**base, "nav": [1.0, 1.1], "truncated_at": "2026-01-06"})


def test_forward_model_is_required_exactly_when_forward_was_computed() -> None:
    with pytest.raises(ValidationError, match="forward_model"):
        CovarianceSpec.model_validate(
            {"requested": ["forward"], "primary": "forward", "computed": ["forward"]}
        )
    # historical 已算出而 forward 未算出时，primary 保持 null，不以历史口径顶替
    CovarianceSpec.model_validate(
        {"requested": ["forward", "historical"], "primary": None, "computed": ["historical"]}
    )


@pytest.mark.anyio
async def test_late_sse_complete_is_exact_result() -> None:
    result, _ = fixture_result()

    class Connected:
        async def is_disconnected(self) -> bool:
            return False

    frames = [f async for f in _stream_sections(UUID(result["snapshot_id"]), result, Connected())]
    assert len(frames) == 2
    assert b"event: meta" in frames[0]
    assert b"event: complete" in frames[1]
    complete = next(
        line[6:] for line in frames[1].decode().splitlines() if line.startswith("data: ")
    )
    assert json.loads(complete) == result


def test_matrix_rejects_wrong_dimensions() -> None:
    with pytest.raises(ValidationError):
        CorrelationMatrix(instrument_ids=[1, 2], matrix=[[1]])


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware, csp_policy="default-src 'none'")
    app.include_router(router, prefix="/v1")

    async def db():
        yield object()

    async def user():
        return "11111111-1111-1111-1111-111111111111"

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[require_diagnosis_user] = user
    result, _ = fixture_result()

    async def get_result(*args, **kwargs):
        return deepcopy(result)

    async def create(*args, **kwargs):
        return view.accepted(result), 201

    async def report(*args, **kwargs):
        return view.report(result, kwargs.get("user_level") or "retail")

    async def recompute(*args, **kwargs):
        raise svc.BaseDataVersionUnavailableError("the original data version cannot be reproduced")

    monkeypatch.setattr(svc, "get_result", get_result)
    monkeypatch.setattr(svc, "create_snapshot", create)
    monkeypatch.setattr(svc, "get_report", report)
    monkeypatch.setattr(svc, "recompute_snapshot", recompute)
    with TestClient(app) as client:
        yield client, result


SECURITY_HEADERS = (
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
)


def test_http_contract_links_headers_and_report(api_client) -> None:
    client, result = api_client
    response = client.post(
        "/v1/diagnosis/snapshots",
        json={"plans": [{"plan_id": "p", "holdings": [{"symbol": "600000.SH"}]}]},
    )
    assert response.status_code == 201
    links = response.json()["data"]["links"]
    assert response.headers["location"] == links["result"]
    assert client.get(links["result"]).json()["data"] == result
    report = client.get(links["report"], params={"user_level": "pro"})
    assert report.status_code == 200
    assert report.json()["data"]["user_level"] == "pro"
    instrument = next(s for s in report.json()["data"]["sections"] if s["kind"] == "instrument")
    holdings, facts = instrument["content"]["value"]
    assert holdings == {"type": "holdings", "input": result["plans"][0]["input"]}
    assert facts == {
        "type": "instrument_facts",
        "items": [
            {
                "instrument_id": 1,
                "symbol": "600000.SH",
                "name": "浦发银行",
                "facts": result["plans"][0]["section_a"]["value"]["instrument_facts"]["value"]["1"],
            }
        ],
    }
    assert report.headers["cache-control"] == "private, no-store"
    for name in SECURITY_HEADERS:
        assert name in report.headers


def test_recompute_conflict_has_stable_code_and_security_headers(api_client) -> None:
    client, result = api_client
    response = client.post(
        f"/v1/diagnosis/snapshots/{result['snapshot_id']}/recompute",
        json={"options": {"correlation_window": {"start": "2026-01-05", "end": "2026-06-30"}}},
    )
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "BASE_DATA_VERSION_UNAVAILABLE"
    assert error["retryable"] is False
    for name in SECURITY_HEADERS:
        assert name in response.headers


def test_recompute_validates_body_and_idempotency_key(api_client) -> None:
    client, result = api_client
    url = f"/v1/diagnosis/snapshots/{result['snapshot_id']}/recompute"
    response = client.post(url, json={"reset_to_default": ["benchmark", "benchmark"]})
    assert response.status_code == 422
    response = client.post(url, headers={"Idempotency-Key": "invalid"}, json={})
    assert response.status_code == 422
    assert response.json()["error"]["issues"][0]["path"] == "/headers/Idempotency-Key"


def test_http_validation_is_structured_without_input_leak(api_client) -> None:
    client, _ = api_client
    response = client.post("/v1/diagnosis/snapshots", json={"plans": []})
    assert response.status_code == 422
    assert response.json()["error"]["issues"][0]["path"] == "/plans"
    response = client.post(
        "/v1/diagnosis/snapshots",
        headers={"Idempotency-Key": "invalid"},
        json={"plans": [{"plan_id": "p", "holdings": [{"symbol": "600000.SH"}]}]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["issues"][0]["path"] == "/headers/Idempotency-Key"


def test_openapi_exposes_sections_options_and_success_statuses(api_client) -> None:
    client, _ = api_client
    schema = client.get("/openapi.json").json()
    submit = schema["paths"]["/v1/diagnosis/snapshots"]["post"]
    assert {"200", "201", "202", "422", "409"} <= submit["responses"].keys()
    assert any(p["name"] == "Idempotency-Key" for p in submit["parameters"])
    request = schema["components"]["schemas"]["SnapshotRequest"]["properties"]
    assert "user_level" not in request
    assert "options" in request
    assert "/v1/diagnosis/snapshots/{snapshot_id}/recompute" in schema["paths"]
    # Pydantic 可按输入/输出模式拆分组件名称，断言实际模型而非自动生成的键名。
    results = [
        model
        for model in schema["components"]["schemas"].values()
        if model.get("title") == "DiagnosisResult"
    ]
    assert results and all(
        {"comparison", "options", "base_snapshot_id"} <= model["properties"].keys()
        for model in results
    )


def test_pending_result_report_and_quality_share_progress_contract(api_client, monkeypatch) -> None:
    client, result = api_client
    progress = {k: result[k] for k in SnapshotMeta.model_fields}
    progress.update(
        run_status="running",
        plans=[
            {
                "plan_id": "mine",
                "label": "我的方案",
                "run_status": "running",
                "sections": dict.fromkeys(view.SECTION_IDS, "pending"),
                "error": None,
            }
        ],
    )

    async def pending(*args, **kwargs):
        return progress

    monkeypatch.setattr(svc, "get_result", pending)
    monkeypatch.setattr(svc, "get_report", pending)
    base = f"/v1/diagnosis/snapshots/{result['snapshot_id']}"
    for endpoint in ("result", "report", "data-quality"):
        response = client.get(f"{base}/{endpoint}")
        assert response.status_code == 202
        assert response.headers["retry-after"] == "1"
        assert response.json()["data"] == progress


def test_valuation_lag_is_listed_in_data_quality() -> None:
    row = fixture_row()
    row["data_quality"]["valuation_lagged"] = [1]
    row["data_quality"]["valuation_lagged_weight"] = 1.0
    result = view.assemble(
        fixture_snapshot(), SPEC, [row], row["status"], report_mode=svc._report_mode
    )
    issues = result["data_quality"]["plans"][0]["issues"]
    lag = next(i for i in issues if i["code"] == "valuation_lagged")
    assert "600000.SH" in lag["reason"]
    assert "100.0%" in lag["reason"]


def test_two_stock_structure_report_shows_matrix_average_and_pairs() -> None:
    row = fixture_row()
    a = synthetic_returns(1)
    payload = deepcopy(row["payload"])
    payload.update(
        CalculationPayload.model_validate(
            {**payload, **history_sections({1: a, 2: {d: 2 * v for d, v in a.items()}})}
        ).model_dump(mode="json")
    )
    holdings = row["input_context"]["calculation_holdings"]
    holdings[0]["calculation_weight"] = 0.5
    holdings[0]["input_share"] = 0.5
    holdings.append(
        {
            "instrument_id": 2,
            "symbol": "600036.SH",
            "name": "招商银行",
            "input_share": 0.5,
            "calculation_weight": 0.5,
        }
    )
    row["payload"] = payload
    result = view.assemble(
        fixture_snapshot(), SPEC, [row], row["status"], report_mode=svc._report_mode
    )
    report = view.report(result, "retail")
    ReportResponse.model_validate(report)
    blocks = {s["section_id"]: s for s in report["sections"]}["mine:diversification"]["content"][
        "value"
    ]
    matrix = blocks[0]
    assert matrix["type"] == "correlation_matrix"
    assert matrix["labels"] == {"1": "浦发银行", "2": "招商银行"}
    assert matrix["values"]["by_method"]["historical"]["status"] == "ok"
    averages = {c["metric_id"]: c for c in blocks[1]["items"]}
    assert averages["avg_pairwise_correlation.historical"]["value"]["value"] == pytest.approx(1.0)
    assert averages["avg_pairwise_correlation.forward"]["value"]["reason_code"] == (
        "data_not_validated"
    )
    assert "浦发银行 与 招商银行：1.00" in blocks[2]["text"]


def test_report_filters_model_placeholders_by_snapshot_admission() -> None:
    result, _ = fixture_result()
    result["publication"] = {
        "status": "available",
        "recomputable": True,
        "declared_metrics": ["annual_variance", "volatility", "daily_prediction_volatility"],
    }
    report = view.report(result, "pro")
    serialized = json.dumps(report, ensure_ascii=False)
    assert "L4" not in serialized
    assert "风险贡献：" not in serialized


def test_old_payload_defaults_industry_display_fields() -> None:
    row = fixture_row()
    metrics = row["payload"]["section_a"]["value"]
    metrics.pop("industry_labels", None)
    if metrics["instrument_facts"]["status"] != "unavailable":
        for facts in metrics["instrument_facts"]["value"].values():
            facts.pop("industry_code", None)
            facts.pop("industry_name", None)
    result = view.assemble(
        fixture_snapshot(), SPEC, [row], row["status"], report_mode=svc._report_mode
    )
    assert result["plans"][0]["section_a"]["value"]["industry_labels"] == {}
    assert view.report(result, "pro")["sections"]


def test_unpublished_report_keeps_model_unavailable_reason() -> None:
    result, _ = fixture_result()
    result["publication"] = {"status": "unpublished", "recomputable": False, "declared_metrics": []}
    risk = result["plans"][0]["section_b"]["value"]
    reason = risk["volatility"]["by_method"]["forward"]["reason"]
    report = json.dumps(view.report(result, "pro"), ensure_ascii=False)
    assert f"模型风险：{reason}" in report


@pytest.mark.anyio
@pytest.mark.parametrize("enhanced", [False, True])
async def test_loaded_snapshot_disclosures_match_result_report_and_quality(monkeypatch, enhanced):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from gr_api.services import diagnosis_publication as publication

    declared = ["annual_variance", "volatility", "daily_prediction_volatility"]
    if enhanced:
        declared += [
            "risk_contribution",
            "risk_contribution_ratio",
            "marginal_risk_contribution",
            "l3_effective_count",
        ]
    assembled, _ = fixture_result()
    stored = fixture_row()
    stored["data_quality"]["model"] = {"calibrated": False}

    class Db:
        query = ""

        @asynccontextmanager
        async def cursor(self):
            yield self

        async def execute(self, query, args=None):
            self.query = query

        async def fetchall(self):
            return [stored] if "DISTINCT ON" in self.query else []

        async def fetchone(self):
            if "publication_is_valid" in self.query:
                return {"valid": True, "published": True}
            return {
                "available_options": {
                    "publication_scope": {"scope_type": "security_universe", "metrics": declared}
                }
            }

    monkeypatch.setattr(
        svc,
        "_load_snapshot",
        AsyncMock(
            return_value={
                "snapshot_id": uuid4(),
                "resolved_spec_version": "spec",
                "data_fingerprint": "version",
            }
        ),
    )
    monkeypatch.setattr(svc, "get_active_spec_version", AsyncMock(return_value={}))
    monkeypatch.setattr(svc.presentation, "assemble", lambda *args, **kwargs: deepcopy(assembled))
    token = publication.enabled.set(True)
    db: Any = Db()
    try:
        result = await svc.get_result(db, uuid4(), user_id="user")
        quality = await svc.get_data_quality(db, uuid4(), user_id="user")
        report = view.report(result, "retail", industry_labels={})
    finally:
        publication.enabled.reset(token)
    disclosure = next(d for d in result["disclosures"] if "calibrated=false" in d)
    assert "年化方差" in disclosure and "单日预测波动率" in disclosure
    assert ("风险有效持仓数 L3" in disclosure) is enhanced
    assert disclosure in quality["data_quality"]["forced_disclosures"]
    assert report["disclosures"] == result["disclosures"]
    assert (
        report["data_quality"]["forced_disclosures"]
        == quality["data_quality"]["forced_disclosures"]
    )


def test_ready_replay_renders_chart_and_numeric_drawdown() -> None:
    from gr_api.diagnosis_calc.replay import ReplayPoint, ReplayResult
    from gr_api.diagnosis_calc.replay_section import history_section

    result, _ = fixture_result()
    points = tuple(
        ReplayPoint(AS_OF - timedelta(days=d), Decimal(v), Decimal(0), Decimal(0))
        for d, v in [(1, "1"), (0, "0.9")]
    )
    section = history_section(
        ReplayResult(points, None, None, None),
        window=(points[0].day, AS_OF),
        benchmark_returns={},
    )
    result["plans"][0]["section_c"] = section
    result["options"]["stats_window"] = {"start": points[0].day, "end": AS_OF}
    report = view.report(result, "retail")
    ReportResponse.model_validate(report)
    history = next(x for x in report["sections"] if x["section_id"] == "mine:history")
    blocks = history["content"]["value"]
    chart = next(b for b in blocks if b["type"] == "replay_chart")
    cards = next(b for b in blocks if b["type"] == "metric_cards")
    texts = [b["text"] for b in blocks if b["type"] == "text"]
    assert chart["values"]["value"]["nav"] == [1.0, 0.9]
    drawdown = next(x for x in cards["items"] if x["metric_id"] == "max_drawdown")
    assert drawdown["value"]["value"] == -0.1
    assert any("这篮子股票的假设历史回放" in t for t in texts)
    assert any("最大回撤路径" in t for t in texts)


def test_private_detail_holdings_report_keeps_default_compatible_and_supports_signed_rows(
    api_client,
) -> None:
    """默认 /report 不含新块；detail=holdings 输出有符号对照块，非法 detail 返回 422。"""
    result, _ = fixture_result()
    default_report = view.report(result, "retail")
    ReportResponse.model_validate(default_report)
    assert all(
        block["type"] != "holding_risk_comparison"
        for sec in default_report["sections"]
        if sec["content"]["status"] == "ready"
        for block in sec["content"]["value"]
    )

    detail_report = view.report(result, "retail", detail="holdings")
    ReportResponse.model_validate(detail_report)
    risk_sec = next(x for x in detail_report["sections"] if x["section_id"] == "mine:risk")
    assert risk_sec["content"]["status"] == "ready"
    comp = risk_sec["content"]["value"][0]
    assert comp["type"] == "holding_risk_comparison"
    # fixture_result 无模型数据时给出明确不可用原因
    assert comp["stocks"]["status"] == "unavailable"
    assert comp["industries"]["status"] == "unavailable"

    # HTTP 路由校验 detail 参数和 422 拒绝
    client, _ = api_client
    res_ok = client.get(f"/v1/diagnosis/snapshots/{uuid4()}/report?detail=holdings")
    assert res_ok.status_code == 200
    res_bad = client.get(f"/v1/diagnosis/snapshots/{uuid4()}/report?detail=unknown")
    assert res_bad.status_code == 422


def test_private_detail_holdings_multi_plan_signed_and_shared_projection() -> None:
    """多方案各自独立生成 holding_risk_comparison，且分享投影严格剥除一切私有信息。"""
    from gr_api.diagnosis_calc.metrics import degraded as metric_degraded, ok as metric_ok

    def _two_stock_row(plan_index: int, plan_id: str, w1: str, w2: str) -> dict[str, Any]:
        plan_norm = normalize_plan(
            [
                InputRow(
                    0,
                    "600519.SH",
                    Decimal(w1),
                    "600519.SH",
                    {"instrument_id": 1, "symbol": "600519.SH", "name": "贵州茅台"},
                ),
                InputRow(
                    1,
                    "600000.SH",
                    Decimal(w2),
                    "600000.SH",
                    {"instrument_id": 2, "symbol": "600000.SH", "name": "浦发银行"},
                ),
            ]
        )
        metrics, facts = compute_exposure(
            [CalcHolding(i, Decimal(u) / WEIGHT_UNITS) for i, u in plan_norm.quantized.items()],
            as_of=AS_OF,
            params=SPEC["params"],
            industry_scheme="sw2021",
            industry={
                1: IndustryAssignment("801120.SI", "食品饮料"),
                2: IndustryAssignment("801780.SI", "银行"),
            },
            category={
                1: {"market": "cn_a", "asset_category": "equity"},
                2: {"market": "cn_a", "asset_category": "equity"},
            },
            valuation={
                1: Valuation(AS_OF, Decimal("2e12"), Decimal("8.0")),
                2: Valuation(AS_OF, Decimal("2e11"), Decimal("0.5")),
            },
        )
        payload = CalculationPayload.model_validate(
            {
                "cov": {"requested": ["forward", "historical"], "primary": None, "computed": []},
                "section_a": {"status": "ready", "value": metrics},
                **history_sections({1: synthetic_returns(1), 2: synthetic_returns(2)}),
                **{key: svc._unavailable_section(key) for key in svc.SECTION_REASONS},
            }
        ).model_dump(mode="json")
        return {
            "plan_index": plan_index,
            "plan_id": plan_id,
            "label": f"方案-{plan_id}",
            "status": "succeeded",
            "input_context": plan_norm.summary,
            "payload": payload,
            "data_quality": facts,
        }

    result = view.assemble(
        {**fixture_snapshot(), "resolved_intent": "multi_portfolio"},
        SPEC,
        [_two_stock_row(0, "p1", "60", "40"), _two_stock_row(1, "p2", "30", "70")],
        "partially_succeeded",
        report_mode=svc._report_mode,
    )
    result["publication"] = {
        "scope_type": "security_universe",
        "scope_id": "test-scope",
        "declared_metrics": ["volatility", "risk_contribution_ratio"],
        "status": "available",
        "recomputable": True,
        "invalidation_reasons": [],
        "model_run_id": "run-a3-test",
        "calibrated": False,
        "units_evidence": None,
    }
    for plan, ratios in zip(
        result["plans"],
        [{"1": 1.15, "2": -0.15}, {"1": 0.45, "2": 0.55}],
        strict=True,
    ):
        plan["section_b"]["value"]["model_id"] = "rq_v2"
        plan["section_b"]["value"]["model_date"] = str(AS_OF)
        plan["section_b"]["value"]["model_run_id"] = "run-a3-test"
        plan["section_b"]["value"]["calibrated"] = False
        plan["section_b"]["value"]["model_coverage"] = {
            "status": "complete",
            "scope_type": "security_universe",
            "total_count": 2,
            "covered_count": 2,
            "total_weight": "1",
            "covered_weight": "1",
            "missing": [],
            "metrics": ["volatility", "risk_contribution_ratio"],
            "reason": None,
        }
        plan["section_b"]["value"]["annual_variance"] = metric_degraded(
            0.04,
            method="forward",
            reason_code="not_calibrated",
            reason="未校准",
            confidence="low",
        )
        plan["section_b"]["value"]["volatility"]["by_method"]["forward"] = metric_degraded(
            0.20,
            method="forward",
            reason_code="not_calibrated",
            reason="未校准",
            confidence="low",
        )
        plan["section_b"]["value"]["risk_contribution_ratio"] = metric_degraded(
            ratios,
            method="forward",
            reason_code="not_calibrated",
            reason="未校准",
            confidence="low",
        )
        plan["section_b"]["value"]["risk_contribution"] = metric_ok(
            {k: v * 0.2 for k, v in ratios.items()}, method="forward"
        )
        plan["section_b"]["value"]["marginal_risk_contribution"] = metric_ok(
            {k: v * 0.3 for k, v in ratios.items()}, method="forward"
        )

    detail_rep = view.report(result, "retail", detail="holdings")
    ReportResponse.model_validate(detail_rep)
    p1_risk = next(x for x in detail_rep["sections"] if x["section_id"] == "p1:risk")
    p2_risk = next(x for x in detail_rep["sections"] if x["section_id"] == "p2:risk")
    c1 = p1_risk["content"]["value"][0]
    c2 = p2_risk["content"]["value"][0]
    assert c1["type"] == "holding_risk_comparison"
    assert c2["type"] == "holding_risk_comparison"
    assert c1["stocks"]["status"] == "degraded"
    assert c1["industries"]["status"] == "degraded"
    assert c1["stocks"]["value"][0]["risk_share"] == pytest.approx(1.15)
    assert c1["stocks"]["value"][1]["risk_share"] == pytest.approx(-0.15)
    assert c1["stocks"]["value"][1]["risk_share_minus_weight"] == pytest.approx(-0.55)
    # 两个方案完全独立
    assert c2["stocks"]["value"][0]["symbol"] == "600519.SH"
    assert c2["stocks"]["value"][0]["risk_share_minus_weight"] == pytest.approx(0.15)
    assert c1["headline"] != c2["headline"]

    # 即使把带 holding_risk_comparison 的报告传给分享投影，私有块与逐股信息也必须全部滤除
    shared = view.project_shared_report(detail_rep)
    assert shared["disclosures"] == detail_rep["disclosures"]
    serialized = str(shared)
    for token in ("600519.SH", "600000.SH", "贵州茅台", "浦发银行"):
        assert token not in serialized
    assert "holding_risk_comparison" not in serialized
    assert "holdings" not in serialized
    assert "correlation_matrix" not in serialized
    assert any(s["title"] == "构成与敞口" for s in shared["sections"])
    assert any(s["title"] == "方法与数据局限" for s in shared["sections"])


def test_public_options_projection_strips_per_stock_replay_hashes_and_scales_o1() -> None:
    """B2: /options 白名单投影剥除逐股哈希且回放摘要字节数不随股票数增长。"""
    import json

    scope_obj = {
        "scope_type": "security_universe",
        "as_of": "2026-11-24",
        "model": "v2",
        "run_id": "run-1",
        "metrics": ["volatility", "risk_contribution_ratio"],
        "security_ids": [1, 2, 3],
        "calibrated": False,
    }

    def _raw_options(n_stocks: int) -> dict[str, Any]:
        return {
            "publication_scope": scope_obj,
            "industry_schemes": ["sw2021"],
            "benchmarks": [
                {
                    "instrument_id": 40756,
                    "symbol": "H00300.CSI",
                    "version": "tushare-tr-" + "a" * 64,
                    "internal_path": "/private/secret/path",
                }
            ],
            "replay": {
                "version": "pa12-local-v1",
                "through_date": "2026-11-24",
                "delisting_sha256": "b" * 64,
                "dividend_sha256": {str(i): f"{i:064x}" for i in range(1, n_stocks + 1)},
                "dividend_signatures": {str(i): [10, f"{i:064x}"] for i in range(1, n_stocks + 1)},
                "delist_dates": {str(i): None for i in range(1, n_stocks + 1)},
            },
            "private_trial_portfolios": [{"owner": "secret"}],
        }

    small = view.project_public_options(_raw_options(3), scope_obj)
    large = view.project_public_options(_raw_options(1000), scope_obj)
    small_json = json.dumps(small, ensure_ascii=False)
    large_json = json.dumps(large, ensure_ascii=False)

    for forbidden in (
        "dividend_sha256",
        "dividend_signatures",
        "delist_dates",
        "delisting_sha256",
        "internal_path",
        "private_trial_portfolios",
    ):
        assert forbidden not in small_json
        assert forbidden not in large_json

    assert small["replay"] == {
        "available": True,
        "version": "pa12-local-v1",
        "through_date": "2026-11-24",
        "covered_count": 3,
    }
    assert large["replay"]["covered_count"] == 1000
    # 1000 股的 replay 摘要仅比 3 股多几个数字字符，绝不膨胀至百 KB 级
    assert abs(len(large_json) - len(small_json)) < 16

    replay = dict(small["replay"], version="pa12-universe-v2", coverage_start="2018-01-01")
    assert view.project_public_options({"replay": replay}, {})["replay"] == replay
    assert small["industry_schemes"] == [{"code": "sw2021", "version": None}]


def v2_spec() -> dict[str, Any]:
    ddl = (POSTGRES_DDL_DIR / "064_diag_v2_finalization.sql").read_text(encoding="utf-8")
    thresholds = {
        name: json.loads(body)
        for name, body in re.findall(
            r"'(blindspot_thresholds|profile_thresholds)', '(.*?)'::jsonb", ddl, re.S
        )
    }
    assert len(thresholds) == 2
    return {
        "params": {**SPEC["params"], **thresholds, "enabled_features": ["qualitative_diagnosis"]}
    }


@cache
def _model_fixture():
    return run_path(str(Path(__file__).with_name("test_diagnosis_v2_2a.py")))["_build_plan_row"]


def green_row(plan_id="v2", *, calibrated=True, ids=(1, 2), coverage="1") -> dict[str, Any]:
    weight = Decimal(coverage) / len(ids)
    unresolved = Decimal(1) - Decimal(coverage)
    row = _model_fixture()(
        0,
        plan_id,
        "用户私密标签",
        [(iid, weight) for iid in ids],
        calibrated=calibrated is True,
        unresolved_symbol=("UNKNOWN", unresolved) if unresolved else None,
    )
    risk = row["payload"]["section_b"]["value"]
    risk["calibrated"] = calibrated
    for item in risk["instrument_betas"]["value"]:
        item["historical_volatility"] = ok(0.1)
    return row


def v2_result(rows, *, spec=None, options=None, intent="single_portfolio", admitted=None):
    snapshot = fixture_snapshot()
    snapshot.update(
        resolved_spec_version="v2-full-20261201",
        resolved_intent=intent,
        resolved_options={**OPTIONS, **(options or {})},
    )
    return view.assemble(
        snapshot,
        spec or v2_spec(),
        rows,
        "succeeded",
        report_mode=svc._report_mode,
        admitted=admitted,
    )


@pytest.mark.parametrize(
    ("calibrated", "expected"),
    [(True, ("complete", "high")), (False, ("degraded", "medium")), (None, ("degraded", "medium"))],
)
def test_v2_green_terminal_is_succeeded(calibrated, expected):
    result = v2_result([green_row(calibrated=calibrated)])
    plan = result["plans"][0]
    assert result["run_status"] == plan["run_status"] == "succeeded"
    profile = plan["profile"]["value"]
    assert (profile["data_status"], profile["confidence"]) == expected


@pytest.mark.parametrize("leaf", ["beta", "benchmark_correlation", "historical_volatility"])
@pytest.mark.parametrize("bound", [True, False])
def test_v2_per_instrument_beta_applicability(leaf, bound):
    row = green_row()
    items = row["payload"]["section_b"]["value"]["instrument_betas"]["value"]
    for item in items:
        item.update(beta=ok(0.2), benchmark_correlation=ok(0.1))
    items[0][leaf] = unavailable(
        reason_code="history_insufficient"
        if bound or leaf == "historical_volatility"
        else "benchmark_missing",
        reason="缺样本。",
    )
    result = v2_result([row], options={"benchmark_instrument_id": 9 if bound else None})
    required = bound or leaf == "historical_volatility"
    status = "partially_succeeded" if required else "succeeded"
    assert result["plans"][0]["run_status"] == status
    quality = DataQualityResponse.model_validate(view.data_quality(result))
    path = f"/section_b/value/instrument_betas/value/0/{leaf}"
    issues = quality.data_quality.plans[0].issues
    assert any(path in issue.paths for issue in issues) is required


@pytest.mark.parametrize("admitted", [None, {"volatility"}, {"volatility", "annual_variance"}])
def test_v2_model_metric_admission(admitted):
    row = green_row()
    row["payload"]["section_b"]["value"]["annual_variance"] = None
    result = v2_result([row], admitted=admitted)
    assert result["run_status"] == (
        "succeeded" if admitted == {"volatility"} else "partially_succeeded"
    )


@pytest.mark.parametrize(
    ("leaf", "code", "new_holdings"),
    [
        (None, None, False),
        ("deltas/hhi", "history_insufficient", False),
        ("marginal_impact", "not_applicable", False),
        ("overlap_with_new", "data_not_validated", False),
        ("overlap_with_new", "not_applicable", True),
    ],
)
def test_v2_comparison_uses_real_leaves(monkeypatch, leaf, code, new_holdings):
    original = view.compute_rebalance_comparison

    def compare(*args, **kwargs):
        pair = original(*args, **kwargs)
        if leaf:
            target, key = (pair["deltas"], "hhi") if leaf == "deltas/hhi" else (pair, leaf)
            target[key] = view.unavailable(code, "缺少比较数据。")
        return pair

    monkeypatch.setattr(view, "compute_rebalance_comparison", compare)
    rows = [green_row("before"), green_row("after", ids=(1, 2, 3) if new_holdings else (1, 2))]
    result = v2_result(rows, intent="rebalance_holding")
    assert [plan["run_status"] for plan in result["plans"]] == ["succeeded", "succeeded"]
    assert result["run_status"] == ("partially_succeeded" if leaf else "succeeded")
    quality = DataQualityResponse.model_validate(view.data_quality(result))
    if leaf:
        assert all(
            any(f"/comparison/value/pairs/0/{leaf}" in issue.paths for issue in plan.issues)
            for plan in quality.data_quality.plans
        )
    else:
        (pair,) = result["comparison"]["value"]["pairs"]
        assert pair["overlap_with_new"]["reason_code"] == "not_applicable"


@pytest.mark.parametrize(
    ("coverage", "model_missing", "expected_a"),
    [
        ("0.79", False, "unavailable"),
        ("0.80", False, "degraded"),
        ("0.95", False, "ok"),
        ("0.98", True, "ok"),
    ],
)
def test_v2_coverage_keeps_model_and_exposure_independent(coverage, model_missing, expected_a):
    row = green_row(coverage=coverage)
    if model_missing:
        row["data_quality"]["model"].update(missing=[2], coverage=0.49)
        risk = row["payload"]["section_b"]["value"]
        risk["l4_largest_source"] = unavailable(
            reason_code="coverage_below_threshold", reason="缺模型。"
        )
    plan = v2_result([row])["plans"][0]
    assert plan["section_a"]["value"]["topn"]["status"] == expected_a
    hits = {hit["detector"]: hit for hit in plan["blindspots"]["value"]}
    assert (hits["concentration"]["status"] == "unavailable") is (expected_a == "unavailable")
    assert hits["style_bet"]["status"] == "unavailable"
    assert (hits["pseudo_diversification"]["status"] == "unavailable") is (
        expected_a == "unavailable" or model_missing
    )
    profile = plan["profile"]["value"]
    assert (profile["data_status"], profile["confidence"]) == ("partial", "low")


def test_instrument_facts_follow_each_plans_calculation_order():
    result = v2_result(
        [green_row("first", ids=(1, 2, 3)), green_row("second", ids=(1,))],
        intent="multi_portfolio",
    )
    plan = result["plans"][0]
    plan["input"]["calculation_holdings"].reverse()
    facts = plan["section_a"]["value"]["instrument_facts"]["value"]
    facts.pop("2")
    facts["3"] = InstrumentFacts.model_validate(
        {
            **facts["3"],
            "total_mv_yi": ok(1234.5678),
            "pb": degraded(-1.21, reason_code="data_not_validated", reason="估值日期滞后"),
            "roe": ok(-0.03123456),
            "roe_report_year": 2025,
            "roe_ann_date": "2026-03-27",
        }
    ).model_dump(mode="json")
    plan["section_a"]["value"]["instrument_facts"] = degraded(
        facts, reason_code="data_not_validated", reason="个股覆盖不完整"
    )
    report = view.report(result)
    ReportResponse.model_validate(report)
    first, second = [s["content"]["value"] for s in report["sections"] if s["kind"] == "instrument"]
    assert first[0]["type"] == second[0]["type"] == "holdings"
    assert first[1]["type"] == second[1]["type"] == "instrument_facts"
    assert first[1]["items"] == [
        {**{k: h[k] for k in ("instrument_id", "symbol", "name")}, "facts": facts[key]}
        for h, key in zip(plan["input"]["calculation_holdings"][::2], ("3", "1"), strict=True)
    ]
    second_facts = result["plans"][1]["section_a"]["value"]["instrument_facts"]["value"]
    assert second[1]["items"][0]["facts"] == second_facts["1"]
    assert len(second[1]["items"]) == 1


@pytest.mark.parametrize("missing", ["section", "facts", "old_payload", "key", "empty"])
def test_instrument_facts_omit_empty_block(missing):
    result, _ = fixture_result()
    plan = result["plans"][0]
    gap = unavailable(reason_code="not_applicable", reason="缺少个股事实")
    if missing == "section":
        plan["section_a"] = gap
    elif missing == "facts":
        plan["section_a"]["value"]["instrument_facts"] = gap
    elif missing == "old_payload":
        del plan["section_a"]["value"]["instrument_facts"]
    else:
        facts = plan["section_a"]["value"]["instrument_facts"]["value"]
        if missing == "key":
            facts["999"] = facts["1"]
        del facts["1"]
    report = view.report(result)
    ReportResponse.model_validate(report)
    section = next(s for s in report["sections"] if s["kind"] == "instrument")
    assert section["content"]["value"] == [{"type": "holdings", "input": plan["input"]}]


def test_v2_report_and_public_share_drop_section_e_sentinels(api_client, monkeypatch):
    row = green_row(calibrated=False)
    plan_input = row["input_context"]
    original_id = plan_input["calculation_holdings"][0]["instrument_id"]
    for holding in [*plan_input["holdings"], *plan_input["calculation_holdings"]]:
        if holding["instrument_id"] == original_id:
            holding["instrument_id"] = 99887766
    # 精确权重只进入私有回显。
    for holding, weight in zip(
        plan_input["calculation_holdings"], (0.55331987, 0.44668013), strict=True
    ):
        holding.update(input_share=weight, calculation_weight=weight)
    structure = row["payload"]["section_d"]["value"]
    structure["avg_pairwise_correlation"]["by_method"]["forward"] = unavailable(
        reason_code="zero_variance", reason="私密原因_99887766"
    )
    exposure = row["payload"]["section_a"]["value"]
    facts = exposure["instrument_facts"]["value"]
    facts["99887766"] = facts.pop(str(original_id))
    result = v2_result([row])
    assert result["plans"][0]["blindspots"]["value"][2]["reason_code"] == "zero_variance"

    async def get_report(*args, **kwargs):
        return view.report(
            result, kwargs.get("user_level") or "retail", detail=kwargs.get("detail")
        )

    monkeypatch.setattr(svc, "get_report", get_report)
    monkeypatch.setattr(svc, "get_shared_report", get_report)
    client, _ = api_client
    for level in ("retail", "pro"):
        response = client.get(
            f"/v1/diagnosis/snapshots/{result['snapshot_id']}/report",
            params={"detail": "holdings", "user_level": level},
        )
        assert response.status_code == 200
        report = ReportResponse.model_validate(response.json()["data"])
        assert report.user_level == level
        instrument = next(
            s for s in response.json()["data"]["sections"] if s["kind"] == "instrument"
        )
        assert [b["type"] for b in instrument["content"]["value"]] == [
            "holdings",
            "instrument_facts",
        ]
    response = client.get("/v1/diagnosis/share/fixture-token/report")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    projected = view.project_shared_report(view.report(result, detail="holdings"))
    assert response.json()["data"] == projected
    assert all(s["title"] != "输入持仓与解析结果" for s in projected["sections"])
    raw = json.dumps(projected, ensure_ascii=False)
    for secret in (
        "600036.SH",
        "招商银行",
        "600519.SH",
        "贵州茅台",
        "99887766",
        "instrument_id",
        "instrument_facts",
        "用户私密标签",
        "私密原因",
    ):
        assert secret not in raw
    blocks = [
        block
        for section in projected["sections"]
        if section["content"]["status"] == "ready"
        for block in section["content"]["value"]
    ]
    assert any(b["type"] == "distribution" for b in blocks)
    assert any(
        card["metric_id"] == "top1"
        for b in blocks
        if b["type"] == "metric_cards"
        for card in b["items"]
    )
    share = SharedReportResponse.model_validate(response.json()["data"])
    selected = [s for s in share.sections if s.title in ("整体判断", "盲点检查", "方法与数据局限")]
    assert len(selected) == 3 and all(s.content.root.status == "ready" for s in selected)
    plan = result["plans"][0]
    for part in (plan["blindspots"], plan["profile"], selected):
        secrets = (
            "600036.SH",
            "招商银行",
            "99887766",
            "0.55331987",
            "0.44668013",
            "用户私密标签",
            "私密原因",
        )
        assert all(secret not in str(part) for secret in secrets)


STREAM_PATH = "/v1/diagnosis/snapshots/{snapshot_id}/stream"
STREAM_USER = "11111111-1111-4111-8111-111111111111"
STREAM_AUTH = {"X-User-Id": STREAM_USER}
SNAPSHOT_DEFAULTS = {"historical_result": False, "publication": None, "base_snapshot_id": None}


@pytest.fixture
def stream_client(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    app.state.settings = SimpleNamespace(
        web=SimpleNamespace(allow_mock_auth=True, diagnosis_publications_enabled=False)
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(SecurityHeadersMiddleware, csp_policy="default-src 'none'")
    app.include_router(router, prefix="/v1")
    db = MagicMock()

    @asynccontextmanager
    async def connection():
        yield db

    async def db_dependency():
        yield db

    monkeypatch.setattr(diagnosis_routes.pg_pool, "connection", connection)
    app.dependency_overrides[get_db] = db_dependency
    with TestClient(app) as client:
        yield client, db


def _sse_frames(body: str) -> list[tuple[str, str, dict]]:
    frames = []
    for frame in body.rstrip("\n").split("\n\n"):
        event, event_id, data = frame.splitlines()
        assert (
            event.startswith("event: ")
            and event_id.startswith("id: ")
            and data.startswith("data: ")
        )
        frames.append((event[7:], event_id[4:], json.loads(data[6:])))
    return frames


@pytest.mark.parametrize("status", ["pending", "running"])
@pytest.mark.parametrize("inbound_id", [None, "", "client-request-id"])
def test_stream_progress_request_id(stream_client, monkeypatch, status, inbound_id) -> None:
    client, _ = stream_client
    result, _ = fixture_result()
    progress = SnapshotProgress.model_validate(
        {
            **{key: result[key] for key in SnapshotMeta.model_fields},
            "run_status": status,
            "plans": [
                {
                    "plan_id": "mine",
                    "label": None,
                    "run_status": status,
                    "sections": dict.fromkeys(view.SECTION_IDS, status),
                    "error": None,
                }
            ],
        }
    ).model_dump(mode="json")
    monkeypatch.setattr(svc, "get_result", AsyncMock(return_value=progress))
    headers = STREAM_AUTH.copy()
    if inbound_id is not None:
        headers["X-Request-Id"] = inbound_id

    response = client.get(STREAM_PATH.format(snapshot_id=result["snapshot_id"]), headers=headers)

    assert response.status_code == 202
    assert response.headers["content-type"] == "application/json"
    assert response.headers["retry-after"] == "1"
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["code"] == 0
    assert body["data"] == progress
    assert response.headers["x-request-id"] == body["request_id"]
    if inbound_id:
        assert body["request_id"] == inbound_id
    else:
        assert UUID(body["request_id"]).version == 4
    assert set(SECURITY_HEADERS) <= response.headers.keys()


def test_stream_openapi_responses(stream_client) -> None:
    client, _ = stream_client
    schema = client.get("/openapi.json").json()
    responses = schema["paths"][STREAM_PATH]["get"]["responses"]
    models = schema["components"]["schemas"]
    assert responses["200"]["content"] == {"text/event-stream": {"schema": {"type": "string"}}}
    progress = responses["202"]
    retry_after = progress["headers"]["Retry-After"]
    assert retry_after["schema"]["type"] == "integer"
    assert retry_after["description"]
    envelope_ref = progress["content"]["application/json"]["schema"]["$ref"]
    envelope = models[envelope_ref.rsplit("/", 1)[-1]]
    assert envelope["title"] == "ApiResponse[SnapshotProgress]"
    data_ref = envelope["properties"]["data"]["$ref"]
    assert models[data_ref.rsplit("/", 1)[-1]]["title"] == "SnapshotProgress"
    for code in ("401", "403", "404", "409", "422", "503"):
        error = responses[code]["content"]["application/json"]["schema"]
        assert error["$ref"] == "#/components/schemas/ErrorResponse"


@pytest.mark.parametrize(
    ("status", "omit_defaults"),
    [
        ("succeeded", False),
        ("partially_succeeded", False),
        ("failed", False),
        ("partially_succeeded", True),
    ],
)
def test_stream_terminal_matches_result(stream_client, monkeypatch, status, omit_defaults) -> None:
    client, _ = stream_client
    if status == "succeeded":
        result = v2_result([green_row()])
    else:
        result, _ = fixture_result(failed=status == "failed")
    if omit_defaults:
        for field in SNAPSHOT_DEFAULTS:
            del result[field]
    monkeypatch.setattr(svc, "get_result", AsyncMock(return_value=result))
    url = STREAM_PATH.format(snapshot_id=result["snapshot_id"])

    response = client.get(url, headers=STREAM_AUTH)
    result_response = client.get(url.removesuffix("/stream") + "/result", headers=STREAM_AUTH)

    assert response.status_code == result_response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "text/event-stream"
    frames = _sse_frames(response.text)
    assert [(event, event_id) for event, event_id, _ in frames] == [
        ("meta", "0"),
        ("complete", "1"),
    ]
    meta, complete = frames[0][2], frames[1][2]
    assert complete == result_response.json()["data"]
    assert meta["run_status"] == complete["run_status"] == status
    assert {key: meta[key] for key in SnapshotMeta.model_fields} == {
        key: complete[key] for key in SnapshotMeta.model_fields
    }
    if omit_defaults:
        assert {key: complete[key] for key in SNAPSHOT_DEFAULTS} == SNAPSHOT_DEFAULTS


@pytest.mark.parametrize(
    ("field", "value"), [("data_quality", None), ("run_status", None), ("run_status", "bad")]
)
def test_stream_invalid_terminal_fails_before_opening(
    stream_client, monkeypatch, field, value
) -> None:
    client, _ = stream_client
    result, _ = fixture_result()
    if value is None:
        del result[field]
    else:
        result[field] = value
    monkeypatch.setattr(svc, "get_result", AsyncMock(return_value=result))
    streaming_response = MagicMock(wraps=diagnosis_routes.StreamingResponse)
    monkeypatch.setattr(diagnosis_routes, "StreamingResponse", streaming_response)

    with pytest.raises(ValidationError, match=field):
        client.get(STREAM_PATH.format(snapshot_id=result["snapshot_id"]), headers=STREAM_AUTH)

    streaming_response.assert_not_called()


@pytest.mark.parametrize("publications_enabled", [False, True])
def test_stream_releases_read_contexts_before_first_frame(
    stream_client, monkeypatch, publications_enabled
) -> None:
    client, db = stream_client
    client.app.state.settings.web.diagnosis_publications_enabled = publications_enabled
    events: list[str] = []
    result, _ = fixture_result()
    encode_frame = diagnosis_routes.sse_frame

    @asynccontextmanager
    async def connection():
        events.append("connection entered")
        yield db
        events.append("connection exited")

    @asynccontextmanager
    async def consistent_read(connection_db):
        assert connection_db is db
        events.append("consistent read entered")
        yield
        events.append("consistent read exited")

    async def get_result(connection_db, snapshot_id, *, user_id):
        assert connection_db is db
        assert str(snapshot_id) == result["snapshot_id"]
        assert user_id == STREAM_USER
        events.append("result read")
        return result

    def sse_frame(event, data, *, event_id):
        events.append(event)
        return encode_frame(event, data, event_id=event_id)

    monkeypatch.setattr(diagnosis_routes.pg_pool, "connection", connection)
    monkeypatch.setattr(diagnosis_routes, "consistent_read", consistent_read)
    monkeypatch.setattr(svc, "get_result", get_result)
    monkeypatch.setattr(diagnosis_routes, "sse_frame", sse_frame)

    response = client.get(
        STREAM_PATH.format(snapshot_id=result["snapshot_id"]), headers=STREAM_AUTH
    )

    assert response.status_code == 200
    read_events = ["result read"]
    if publications_enabled:
        read_events = ["consistent read entered", *read_events, "consistent read exited"]
    assert events == ["connection entered", *read_events, "connection exited", "meta", "complete"]


@pytest.mark.anyio
@pytest.mark.parametrize("disconnected", [False, True])
async def test_stream_sections_handles_missing_defaults_and_disconnect(disconnected: bool) -> None:
    result, _ = fixture_result()
    for field in SNAPSHOT_DEFAULTS:
        del result[field]
    probes: list[bool] = []

    async def receive() -> Message:
        probes.append(disconnected)
        if disconnected:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http"}, receive=receive)
    frames = _stream_sections(UUID(result["snapshot_id"]), result, request)
    meta = _sse_frames((await anext(frames)).decode())
    assert probes == []
    assert [(event, event_id) for event, event_id, _ in meta] == [("meta", "0")]
    assert {key: meta[0][2][key] for key in SNAPSHOT_DEFAULTS} == SNAPSHOT_DEFAULTS
    remaining = [frame async for frame in frames]
    assert probes == [disconnected]
    if disconnected:
        assert remaining == []
    else:
        assert len(remaining) == 1
        assert _sse_frames(remaining[0].decode()) == [
            ("complete", "1", {**result, **SNAPSHOT_DEFAULTS})
        ]


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (422, "validation_error"),
        (503, "data_unavailable"),
    ],
)
def test_stream_error_boundaries(stream_client, monkeypatch, status, error_code) -> None:
    client, db = stream_client
    snapshot_id = "invalid" if status == 422 else str(uuid4())
    headers = {} if status == 401 else STREAM_AUTH
    cursor = db.cursor.return_value.__aenter__.return_value
    cursor.execute = AsyncMock()
    cursor.fetchone = AsyncMock(return_value={"user_id": str(uuid4())} if status == 403 else None)
    if status == 503:
        monkeypatch.setattr(
            svc,
            "get_result",
            AsyncMock(
                side_effect=BadRequest("diagnostic input barrier timed out", http_status=503)
            ),
        )

    response = client.get(STREAM_PATH.format(snapshot_id=snapshot_id), headers=headers)

    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = ErrorResponse.model_validate(response.json())
    assert body.request_id == response.headers["x-request-id"]
    assert UUID(body.request_id).version == 4
    assert body.error.code == error_code
    assert body.error.retryable is (status == 503)
    assert set(SECURITY_HEADERS) <= response.headers.keys()
    if status == 422:
        assert [issue.path for issue in body.error.issues] == ["/path/snapshot_id"]
    if status in (401, 422):
        db.cursor.assert_not_called()
