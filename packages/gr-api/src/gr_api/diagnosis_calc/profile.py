"""按适用指标和盲点生成组合画像，文本只使用组合级固定模板。"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from gr_api.diagnosis_calc.blindspots import (
    HEDGE_NOTICE,
    SEVERITIES,
    TOPICS,
    finite_number,
    has_negative_contribution,
    is_true_single_stock,
)
from gr_api.diagnosis_calc.metrics import has_value, unavailable


_PRIORITY = ("concentration", "pseudo_diversification", "industry_concentration", "style_bet")
_LIMITATIONS = {
    "partial": "部分诊断指标受限",
    "uncalibrated": "风险模型尚未完成校准",
    "hedge": HEDGE_NOTICE.removesuffix("。"),
}


def build_profile(
    plan: dict[str, Any],
    params: dict[str, Any],
    *,
    has_gaps: bool,
    core_metrics: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """以调用方给出的适用指标及缺口判断数据状态和画像信心。"""
    thresholds = params.get("profile_thresholds")
    if isinstance(thresholds, dict):
        resolved_min = thresholds.get("min_resolved_weight_for_medium")
        max_findings = thresholds.get("max_findings")
    else:
        resolved_min = max_findings = None
    if (
        not finite_number(resolved_min)
        or type(max_findings) is not int
        or not 1 <= max_findings <= 3
    ):
        return unavailable(reason_code="spec_not_defined", reason="组合画像的定性规则尚未就绪。")

    risk = plan["section_b"].get("value") or {}
    calibrated = risk.get("calibrated")
    forward = risk.get("volatility", {}).get("by_method", {}).get("forward") or {}
    partial = has_gaps or Decimal(str(plan["input"]["resolved_weight"])) < Decimal(
        str(resolved_min)
    )
    degraded = calibrated is not True or any(m.get("status") == "degraded" for m in core_metrics)
    data_status = "partial" if partial else ("degraded" if degraded else "complete")
    confidence = "low" if partial or not has_value(forward) else ("medium" if degraded else "high")

    hits = sorted(
        (hit for hit in plan["blindspots"]["value"] if hit["status"] == "triggered"),
        key=lambda hit: (SEVERITIES.index(hit["severity"]), _PRIORITY.index(hit["detector"])),
    )
    if is_true_single_stock(plan):
        label = "单一标的持仓"
    elif hits and hits[0]["severity"] in ("high", "medium"):
        label = f"{TOPICS[hits[0]['detector']]}组合"
    else:
        label = "部分指标受限组合" if partial else "结构相对均衡组合"

    findings = [hit["message"].removesuffix(HEDGE_NOTICE) for hit in hits[:max_findings]]
    limitations = [
        text
        for condition, text in zip(
            (partial, calibrated is False, has_negative_contribution(plan)),
            _LIMITATIONS.values(),
            strict=True,
        )
        if condition
    ]
    if limitations:
        notice = "，".join(limitations) + "。"
        if max_findings == 1 and hits and hits[0]["severity"] == "high":
            findings = [findings[0].removesuffix("。") + "，" + notice]
        else:
            findings = [*findings[: max_findings - 1], notice]

    return {
        "status": "ready",
        "value": {
            "label": label,
            "top_findings": findings,
            "confidence": confidence,
            "data_status": data_status,
        },
    }
