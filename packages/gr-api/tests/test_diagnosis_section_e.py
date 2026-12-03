"""M11 盲点和画像的整点阈值、缺数与固定文案。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from math import inf, nextafter
from pathlib import Path
from runpy import run_path

import pytest
from gr_api.diagnosis_calc.blindspots import HEDGE_NOTICE, REASON_CODES, detect_blindspots
from gr_api.diagnosis_calc.exposure import CalcHolding, IndustryAssignment, compute_exposure
from gr_api.diagnosis_calc.metrics import degraded, ok, unavailable
from gr_api.diagnosis_calc.profile import build_profile
from gr_api.diagnosis_calc.replay import ReplayPoint, ReplayResult
from gr_api.diagnosis_calc.replay_section import history_section
from gr_api.schemas.diagnosis_response import BlindspotHit, DataQualityResponse, ReasonCode
from gr_api.services import diagnosis_presentation as view


CONCENTRATION = "concentration"
INDUSTRY = "industry_concentration"
PSEUDO = "pseudo_diversification"
STYLE = "style_bet"
DETECTORS = (CONCENTRATION, INDUSTRY, PSEUDO, STYLE)
GAP = unavailable(reason_code="data_not_validated", reason="私密上游原因")
LEVELS = ("low", "medium", "high")


@pytest.fixture(scope="module")
def contract():
    return run_path(str(Path(__file__).with_name("test_diagnosis_frontend_contract.py")))


@pytest.fixture
def params(contract):
    return contract["v2_spec"]()["params"]


def _sections(plan, keys):
    return tuple(plan[f"section_{key}"]["value"] for key in keys)


def _corr(structure):
    return structure["avg_pairwise_correlation"]["by_method"]


def _edge(value, delta):
    return nextafter(value, delta * inf) if delta else value


@pytest.fixture
def plan(contract):
    row = contract["green_row"]()
    plan = {"input": row["input_context"], **row["payload"]}
    a, b, d = _sections(plan, "abd")
    a.update(
        topn=ok([dict(n=n, weight=n / 10) for n in (1, 3)]),
        l1_count=ok(5),
        l2_effective_count=ok(3),
        max_industry=ok({"industry_code": "test", "industry_name": "私密行业", "weight": 0.1}),
    )
    b.update(
        risk_contribution_ratio=ok({"998877": 0.5, "776655": 0.5}),
        l3_effective_count=ok(3),
        l4_largest_source=ok({"kind": "factor", "factor_code": "size", "share": 0.1}),
    )
    d["style_exposure"] = ok({"size": 0})
    _corr(d)["forward"] = ok(0.1)
    d["high_correlation_pairs"]["by_method"]["forward"] = ok([])
    return plan


def _detect(plan, params, detector):
    hits = detect_blindspots(plan, params)
    assert [hit["detector"] for hit in hits] == list(DETECTORS)
    for hit in hits:
        BlindspotHit.model_validate(hit)
    return hits[DETECTORS.index(detector)]


def test_reason_codes_agree_with_contract():
    assert {code.value for code in ReasonCode} == REASON_CODES


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize(
    ("detector", "signal", "path"),
    [
        (CONCENTRATION, "top1", ("a", "topn", "value", 0, "weight")),
        (INDUSTRY, "", ("a", "max_industry", "value", "weight")),
        (PSEUDO, "avg_corr", ("d", "avg_pairwise_correlation", "by_method", "forward", "value")),
        (STYLE, "abs_z", ("d", "style_exposure", "value", "size")),
        (STYLE, "factor_share", ("b", "l4_largest_source", "value", "share")),
    ],
)
def test_ge_boundaries(plan, params, delta, level, detector, signal, path):
    limits = params["blindspot_thresholds"][detector]
    key = f"{signal}_{level}" if signal else level
    edge = limits[key]
    point = _edge(edge, delta)
    section, *leaf = path
    (metric,) = _sections(plan, section)
    for field in leaf[:-1]:
        metric = metric[field]
    metric[leaf[-1]] = -point if signal == "abs_z" else point
    below = (None, *LEVELS)[LEVELS.index(level)]
    assert _detect(plan, params, detector)["severity"] == (level if delta >= 0 else below)
    if delta == 0:
        limits[key] = nextafter(edge, inf)
        assert _detect(plan, params, detector)["severity"] != level


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("level", ["high", "medium"])
def test_top3_weight_and_count_guards(plan, params, delta, level):
    (a,) = _sections(plan, "a")
    limits = params["blindspot_thresholds"][CONCENTRATION]
    edge = limits[f"top3_{level}"]
    count = limits[f"top3_min_count_{level}"]
    a["l1_count"] = ok(count)
    row = a["topn"]["value"][1]
    row["weight"] = _edge(edge, delta)
    assert _detect(plan, params, CONCENTRATION)["severity"] == (level if delta >= 0 else None)
    row["weight"] = edge
    for offset in (-1, 0, 1):
        a["l1_count"] = ok(count + offset)
        assert _detect(plan, params, CONCENTRATION)["severity"] == (level if offset >= 0 else None)


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("level", ["high", "medium"])
def test_ratio_at_and_around_upper_bound(plan, params, delta, level):
    limits = params["blindspot_thresholds"][PSEUDO]
    edge = limits[f"l3_l2_ratio_{level}"]
    ratio = _edge(edge, delta)
    a, b = _sections(plan, "ab")
    a["l2_effective_count"] = ok(4)
    b["l3_effective_count"] = ok(4 * ratio)
    expected = level if delta <= 0 else ("medium" if level == "high" else None)
    assert _detect(plan, params, PSEUDO)["severity"] == expected


@pytest.mark.parametrize(
    ("field", "value", "severity", "hedged"),
    [
        ("l2", 4, "high", False),
        ("l2", nextafter(4, 0), None, False),
        ("l2", 0, None, False),
        ("l2", None, None, False),
        ("l2", inf, None, False),
        ("l3", None, None, False),
        ("l3", float("nan"), None, False),
        ("rc", {}, None, False),
        ("rc", None, None, False),
        ("rc", {"x": -0.2, "y": 1.2}, None, True),
        ("rc", {"x": inf, "y": 0.0}, None, False),
        ("rc", {"x": 0.0, "y": 1.0}, "high", False),
    ],
)
def test_ratio_guards_and_observed_hedge(plan, params, field, value, severity, hedged):
    a, b = _sections(plan, "ab")
    a["l2_effective_count"] = ok(4)
    b["l3_effective_count"] = ok(1.2)
    target, key = {
        "l2": (a, "l2_effective_count"),
        "l3": (b, "l3_effective_count"),
        "rc": (b, "risk_contribution_ratio"),
    }[field]
    target[key] = ok(value) if value is not None else GAP
    hit = _detect(plan, params, PSEUDO)
    assert hit["severity"] == severity
    assert (HEDGE_NOTICE in hit["message"]) is hedged


@pytest.mark.parametrize(
    ("corr", "count", "expected"),
    [
        (0.399, 0, None),
        (0.399, 1, "low"),
        (0.4, 0, "low"),
        (0.4, 1, "medium"),
        (0.499, 1, "medium"),
        (0.5, 0, "medium"),
        (0.65, 0, "high"),
    ],
)
def test_pair_count_and_correlation(plan, params, corr, count, expected):
    (d,) = _sections(plan, "d")
    _corr(d)["forward"] = ok(corr)
    d["high_correlation_pairs"]["by_method"]["forward"] = ok([{}] * count)
    assert _detect(plan, params, PSEUDO)["severity"] == expected


@pytest.mark.parametrize(
    "code", ["zero_variance", "factor_model_unavailable", "model_not_available"]
)
def test_forward_required_even_if_historical_is_high(plan, params, code):
    (d,) = _sections(plan, "d")
    _corr(d).update(
        forward=unavailable(reason_code=code, reason="私密原因"),
        historical=ok(0.99),
    )
    hit = _detect(plan, params, PSEUDO)
    assert hit["reason_code"] == (code if code in REASON_CODES else "data_not_validated")
    assert "私密" not in hit["message"]


@pytest.mark.parametrize(
    ("style", "kind", "factor", "expected"),
    [
        (ok({"size": 0.0}), "factor", "comovement", None),
        (ok({}), "factor", "size", "high"),
        (ok({}), "factor", "comovement", "data_not_validated"),
        (ok({}), "idiosyncratic", None, "data_not_validated"),
        (
            unavailable(reason_code="factor_model_unavailable", reason="私密原因"),
            "idiosyncratic",
            None,
            "factor_model_unavailable",
        ),
        (ok({"size": float("nan")}), "factor", "comovement", "data_not_validated"),
        (ok({"size": float("nan"), "value": -1.5}), "factor", "comovement", "high"),
    ],
)
def test_style_signals(plan, params, style, kind, factor, expected):
    b, d = _sections(plan, "bd")
    d["style_exposure"] = style
    b["l4_largest_source"] = ok(dict(kind=kind, factor_code=factor, share=0.9))
    hit = _detect(plan, params, STYLE)
    assert (hit["severity"] or hit["reason_code"]) == expected
    assert hit["status"] == (
        "triggered" if expected == "high" else ("unavailable" if expected else "not_triggered")
    )


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ("mixed", None),
        ("all_unclassified", "coverage_below_threshold"),
        ("legacy_reserved", "coverage_below_threshold"),
    ],
)
def test_industry_reserved_bucket(plan, params, shape, expected):
    a, _ = compute_exposure(
        [CalcHolding(1, Decimal("0.7")), CalcHolding(2, Decimal("0.3"))],
        as_of=date(2026, 12, 1),
        params=params,
        industry_scheme="sw2021",
        industry={2: IndustryAssignment("valid", "真实行业")} if shape == "mixed" else {},
        category={},
        valuation={},
    )
    if shape == "mixed":
        largest = a["max_industry"]["value"]
        assert a["industry_distribution"]["value"]["unclassified"] > largest["weight"]
        assert largest["industry_code"] == "valid"
    if shape == "legacy_reserved":
        a["max_industry"] = ok(dict(industry_code="unclassified", industry_name="未分类", weight=1))
    plan["section_a"]["value"] = a
    assert _detect(plan, params, INDUSTRY)["reason_code"] == expected


@pytest.mark.parametrize("unresolved", [0, 1e-17])
def test_true_single_stock_uses_exact_unresolved_weight(plan, params, unresolved):
    plan["input"]["calculation_holdings"] = plan["input"]["calculation_holdings"][:1]
    plan["input"]["unresolved_weight"] = unresolved
    hits = detect_blindspots(plan, params)
    assert all(hit["reason_code"] == "not_applicable" for hit in hits) is (unresolved == 0)
    plan["blindspots"] = view.ready(hits)
    profile = build_profile(plan, params, has_gaps=False, core_metrics=[])
    assert (profile["value"]["label"] == "单一标的持仓") is (unresolved == 0)


@pytest.mark.parametrize(
    ("detector", "key", "bad"),
    [
        (CONCENTRATION, "top1_high", None),
        (CONCENTRATION, "top3_min_count_high", True),
        (INDUSTRY, "high", "0.5"),
        (INDUSTRY, "high", float("nan")),
        (PSEUDO, "avg_corr_medium", inf),
        (PSEUDO, "l3_l2_ratio_high", 0.70),
        (STYLE, "abs_z_high", 0.50),
        ("profile", "max_findings", True),
        ("profile", "max_findings", 0),
        ("profile", "max_findings", 4),
        ("profile", "max_findings", 1.0),
        ("profile", "min_resolved_weight_for_medium", inf),
        (None, "blindspot_thresholds", None),
        (None, "profile_thresholds", None),
    ],
)
def test_invalid_thresholds_report_gaps(contract, detector, key, bad):
    spec = contract["v2_spec"]()
    params = spec["params"]
    if detector is None:
        del params[key]
    else:
        values = params["profile_thresholds" if detector == "profile" else "blindspot_thresholds"]
        if detector != "profile":
            values = values[detector]
        if bad is None:
            del values[key]
        else:
            values[key] = bad
    result = contract["v2_result"]([contract["green_row"]()], spec=spec)
    assert result["run_status"] == result["plans"][0]["run_status"] == "partially_succeeded"
    quality = view.data_quality(result)
    DataQualityResponse.model_validate(quality)
    issues = [
        i for i in quality["data_quality"]["plans"][0]["issues"] if i["code"] == "spec_not_defined"
    ]
    if detector == "profile" or key == "profile_thresholds":
        paths = ["/profile"]
    else:
        indices = range(4) if detector is None else (DETECTORS.index(detector),)
        paths = [f"/blindspots/value/{i}" for i in indices]
    assert [i["paths"] for i in issues] == [[path] for path in paths]
    assert all(i.keys() == {"code", "reason", "paths"} for i in issues)


@pytest.mark.parametrize(
    ("max_findings", "high", "expected_count"), [(3, True, 3), (1, True, 1), (1, False, 1)]
)
def test_profile_keeps_limitations(plan, params, max_findings, high, expected_count):
    params["profile_thresholds"]["max_findings"] = max_findings
    a, b, d = _sections(plan, "abd")
    a["topn"]["value"][0]["weight"] = 0.41 if high else 0.20
    a["max_industry"]["value"]["weight"] = 0.51 if high else 0.26
    _corr(d)["forward"] = ok(0.66 if high else 0.41)
    b.update(calibrated=False, risk_contribution_ratio=ok({"x": -0.1, "y": 1.1}))
    plan["blindspots"] = view.ready(detect_blindspots(plan, params))
    assert sum(hit["status"] == "triggered" for hit in plan["blindspots"]["value"]) == 3
    profile = build_profile(plan, params, has_gaps=True, core_metrics=[])["value"]
    assert profile["label"] == ("持仓集中组合" if high else "部分指标受限组合")
    findings = profile["top_findings"]
    assert len(findings) == expected_count
    assert all(text in findings[-1] for text in ("指标受限", "校准", "对冲"))
    if max_findings == 1:
        assert ("显著的持仓集中" in findings[0]) is high
        assert findings[0].count("。") == 1


@pytest.mark.parametrize(
    ("replay", "expected"),
    [
        ("disabled", ("succeeded", "degraded", "medium")),
        ("truncated_after_window", ("succeeded", "degraded", "medium")),
        ("truncated_in_window", ("partially_succeeded", "partial", "low")),
        ("valuation_lagged", ("succeeded", "degraded", "medium")),
    ],
)
def test_profile_uses_core_replay_window_and_calibration(contract, replay, expected):
    row = contract["green_row"](calibrated=replay == "valuation_lagged")
    options = {}
    if replay == "valuation_lagged":
        a = row["payload"]["section_a"]["value"]
        a["pb_distribution"] = degraded(
            a["pb_distribution"]["value"], reason_code="valuation_lagged", reason="估值日期滞后。"
        )
    elif replay != "disabled":
        start = date(2026, 1, 1)
        zero = Decimal(0)
        points = tuple(
            ReplayPoint(start + timedelta(days=i), 1 + Decimal(i % 3 + i) / 1000, zero, zero)
            for i in range(125)
        )
        stop = points[-1].day + timedelta(days=1)
        end = stop if replay == "truncated_in_window" else points[-1].day
        options = {"replay_start": start, "stats_window": {"start": start, "end": end}}
        row["payload"]["section_c"] = history_section(
            ReplayResult(points, stop, "execution_undetermined", 1),
            window=(start, end),
            benchmark_returns={p.day: 0.002 + (i % 4) / 1000 for i, p in enumerate(points)},
            trading_days=[p.day for p in points],
        )
    result = contract["v2_result"]([row], options=options)
    profile = result["plans"][0]["profile"]["value"]
    assert (result["run_status"], profile["data_status"], profile["confidence"]) == expected
