"""使用覆盖率处理后的组合指标检测盲点。"""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import Any, TypeGuard

from gr_api.diagnosis_calc.metrics import has_value


SEVERITIES = ("high", "medium", "low")
TOPICS = {
    "concentration": "持仓集中",
    "industry_concentration": "行业集中",
    "pseudo_diversification": "分散不足",
    "style_bet": "风格偏向",
}
HEDGE_NOTICE = "组合存在负风险贡献，可能具有对冲作用。"

# 计算层只依赖字典。测试与 API 的 ReasonCode 对照。
REASON_CODES = frozenset(
    [
        "factor_model_unavailable",
        "history_insufficient",
        "coverage_below_threshold",
        "spec_not_defined",
        "lookthrough_incomplete",
        "benchmark_missing",
        "new_listing_short_window",
        "feature_not_available",
        "not_applicable",
        "not_calibrated",
        "data_not_validated",
        "data_stale",
        "execution_undetermined",
        "zero_variance",
        "replay_terminated",
        "valuation_lagged",
    ]
)

# 每个序列内的阈值严格递减，比例阈值按 medium、high 排列。
_THRESHOLD_GROUPS = {
    "concentration": (
        ("top1_high", "top1_medium", "top1_low"),
        ("top3_high", "top3_medium"),
        ("top3_min_count_medium", "top3_min_count_high"),
    ),
    "industry_concentration": (SEVERITIES,),
    "pseudo_diversification": (
        ("avg_corr_high", "avg_corr_medium", "avg_corr_low"),
        ("l3_l2_ratio_medium", "l3_l2_ratio_high"),
        ("l2_min_for_ratio",),
        ("high_pair_min_count",),
    ),
    "style_bet": (
        ("abs_z_high", "abs_z_medium", "abs_z_low"),
        ("factor_share_high", "factor_share_medium", "factor_share_low"),
    ),
}


def qualitative_enabled(params: dict[str, Any]) -> bool:
    return "qualitative_diagnosis" in (params.get("enabled_features") or [])


def is_true_single_stock(plan: dict[str, Any]) -> bool:
    summary = plan["input"]
    return (
        len(summary["calculation_holdings"]) == 1
        and Decimal(str(summary["unresolved_weight"])) == 0
    )


def finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _valid_thresholds(
    thresholds: Any,
    groups: tuple[tuple[str, ...], ...],
) -> TypeGuard[dict[str, Any]]:
    if not isinstance(thresholds, dict):
        return False
    for group in groups:
        if not all(finite_number(thresholds.get(key)) for key in group):
            return False
        if any(thresholds[left] <= thresholds[right] for left, right in pairwise(group)):
            return False
    return True


def _metric(
    plan: dict[str, Any], section: str, key: str, *, forward: bool = False
) -> dict[str, Any]:
    block = plan[section]
    if block["status"] != "ready":
        return block
    metric = block["value"].get(key) or {}
    if forward:
        return metric.get("by_method", {}).get("forward") or {}
    return metric


def _value(metric: dict[str, Any]) -> Any:
    return metric.get("value") if has_value(metric) else None


def _reason(*metrics: dict[str, Any]) -> str:
    for metric in metrics:
        code = metric.get("reason_code")
        if isinstance(code, str) and code in REASON_CODES:
            return code
    return "data_not_validated"


def _hit(
    detector: str, *, severity: str | None = None, code: str | None = None, hedge: bool = False
) -> dict[str, Any]:
    topic = TOPICS[detector]
    if code:
        status = "unavailable"
        if code == "not_applicable":
            message = f"当前组合不适用{topic}检查。"
        elif code == "spec_not_defined":
            message = f"{topic}检查的定性规则尚未就绪。"
        else:
            message = f"当前数据不足以判断组合是否存在{topic}。"
    elif severity:
        status = "triggered"
        level = {"high": "显著", "medium": "较明显", "low": "轻度"}[severity]
        message = f"组合存在{level}的{topic}风险。"
    else:
        status = "not_triggered"
        message = f"组合未达到{topic}的提示阈值。"
    return {
        "detector": detector,
        "status": status,
        "severity": severity,
        "message": message + (HEDGE_NOTICE if hedge else ""),
        "reason_code": code,
    }


def _concentration(plan: dict[str, Any], thresholds: dict[str, Any]) -> dict[str, Any]:
    detector = "concentration"
    topn = _metric(plan, "section_a", "topn")
    weights = {row["n"]: row["weight"] for row in _value(topn) or []}
    if not all(finite_number(weights.get(n)) for n in (1, 3)):
        return _hit(detector, code=_reason(topn))
    count = _value(_metric(plan, "section_a", "l1_count"))
    for level in SEVERITIES:
        if weights[1] >= thresholds[f"top1_{level}"] or (
            level != "low"
            and finite_number(count)
            and count >= thresholds[f"top3_min_count_{level}"]
            and weights[3] >= thresholds[f"top3_{level}"]
        ):
            return _hit(detector, severity=level)
    return _hit(detector)


def _industry(plan: dict[str, Any], thresholds: dict[str, Any]) -> dict[str, Any]:
    detector = "industry_concentration"
    metric = _metric(plan, "section_a", "max_industry")
    industry = _value(metric) or {}
    if industry.get("industry_code") == "unclassified":
        return _hit(detector, code="coverage_below_threshold")
    weight = industry.get("weight")
    if not finite_number(weight):
        return _hit(detector, code=_reason(metric))
    severity = next((level for level in SEVERITIES if weight >= thresholds[level]), None)
    return _hit(detector, severity=severity)


def _contributions(plan: dict[str, Any]) -> list[Any]:
    values = _value(_metric(plan, "section_b", "risk_contribution_ratio"))
    return list(values.values()) if isinstance(values, dict) else []


def has_negative_contribution(plan: dict[str, Any]) -> bool:
    return any(finite_number(value) and value < 0 for value in _contributions(plan))


def _pseudo(plan: dict[str, Any], thresholds: dict[str, Any]) -> dict[str, Any]:
    detector = "pseudo_diversification"
    hedge = has_negative_contribution(plan)
    avg = _metric(plan, "section_d", "avg_pairwise_correlation", forward=True)
    corr = _value(avg)
    if not finite_number(corr):
        return _hit(detector, code=_reason(avg), hedge=hedge)
    pairs = _value(_metric(plan, "section_d", "high_correlation_pairs", forward=True))
    many_pairs = isinstance(pairs, list) and len(pairs) >= thresholds["high_pair_min_count"]
    l2 = _value(_metric(plan, "section_a", "l2_effective_count"))
    l3 = _value(_metric(plan, "section_b", "l3_effective_count"))
    contributions = _contributions(plan)
    ratio = (
        l3 / l2
        if finite_number(l2)
        and finite_number(l3)
        and l2 > 0
        and l2 >= thresholds["l2_min_for_ratio"]
        and contributions
        and all(finite_number(value) and value >= 0 for value in contributions)
        else None
    )
    if corr >= thresholds["avg_corr_high"] or (
        ratio is not None and ratio <= thresholds["l3_l2_ratio_high"]
    ):
        severity = "high"
    elif (
        corr >= thresholds["avg_corr_medium"]
        or (many_pairs and corr >= thresholds["avg_corr_low"])
        or (ratio is not None and ratio <= thresholds["l3_l2_ratio_medium"])
    ):
        severity = "medium"
    elif corr >= thresholds["avg_corr_low"] or many_pairs:
        severity = "low"
    else:
        severity = None
    return _hit(detector, severity=severity, hedge=hedge)


def _style(plan: dict[str, Any], thresholds: dict[str, Any]) -> dict[str, Any]:
    detector = "style_bet"
    style = _metric(plan, "section_d", "style_exposure")
    exposures = _value(style)
    abs_z = (
        max((abs(value) for value in exposures.values() if finite_number(value)), default=None)
        if isinstance(exposures, dict)
        else None
    )
    source = _metric(plan, "section_b", "l4_largest_source")
    largest = _value(source) or {}
    share = largest.get("share")
    if (
        largest.get("kind") != "factor"
        or largest.get("factor_code") in (None, "comovement")
        or not finite_number(share)
    ):
        share = None
    if abs_z is None and share is None:
        return _hit(detector, code=_reason(style, source))
    for level in SEVERITIES:
        if (abs_z is not None and abs_z >= thresholds[f"abs_z_{level}"]) or (
            share is not None and share >= thresholds[f"factor_share_{level}"]
        ):
            return _hit(detector, severity=level)
    return _hit(detector)


def detect_blindspots(plan: dict[str, Any], params: dict[str, Any]) -> list[dict[str, Any]]:
    """计算四项定性检查，调用方已应用覆盖率及特性门控。"""
    configured = params.get("blindspot_thresholds")
    single = is_true_single_stock(plan)
    hits = []
    for detector, evaluate in zip(
        TOPICS, (_concentration, _industry, _pseudo, _style), strict=True
    ):
        thresholds = configured.get(detector) if isinstance(configured, dict) else None
        if not _valid_thresholds(thresholds, _THRESHOLD_GROUPS[detector]):
            hit = _hit(detector, code="spec_not_defined")
        elif single:
            hit = _hit(detector, code="not_applicable")
        else:
            hit = evaluate(plan, thresholds)
        hits.append(hit)
    return hits
