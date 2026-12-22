"""米筐标准风险模型：显式范围、权限和源单位，不沿用通联的口径。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from gr_data.common.ricequant_specs import RqConfigurationError, semantic_hash


MAPPING_VERSION = "alias_v1"
DYNAMIC_UNIVERSE_POLICY = "listed_cn_a_v1"
TUSHARE_UNIVERSE_POLICY = "listed_cn_a_v2"
CALIBRATED_V2_SWS2021_SOURCE_UNITS: dict[str, str] = {
    "factor_return": "dec_daily",
    "specific_return": "dec_daily",
    "covariance": "dec2_annual",
    "specific_risk": "dec_annual",
}
CALIBRATED_V2_SWS2021_EVIDENCE = (
    "docs/history/2026-12-22-rq-v2-p6-calibration.md；"
    "2026-12-22 米筐书面确认 v2+sws_2021 输出单位、T-1 暴露时点、"
    "后复权 get_price_change_rate（2025-09-25 前后复权收盘价先保留 4 位小数，"
    "2025-09-26 起完整精度）、停牌特异收益置 0 及中债 3M 国债复利日化无风险利率；"
    "全区间 2011-04-28~2026-12-21（3,803 个交易日）协方差正定/量纲/特异风险与 P6 收益分解复算通过。"
)


@dataclass(frozen=True)
class RiskOptions:
    """日度五件套参数；固定名单或版本化历史在市策略，两者身份隔离。"""

    model: str
    industry_mapping: str
    start_date: date
    end_date: date
    order_book_ids: tuple[str, ...]
    source_units: dict[str, str]
    units_evidence: str
    batch_size: int = 200
    enable_bjse: bool = False
    universe_policy: str = "fixed"
    purpose: str = "validation"
    historical_probe: bool = False
    approved_history_raw: bool = False
    production_symbol_rules_version: str | None = None
    calibrated: bool = False

    @property
    def mapping_version(self) -> str:
        return "alias_v2" if self.universe_policy == TUSHARE_UNIVERSE_POLICY else MAPPING_VERSION

    @property
    def symbol_rules_version(self) -> str | None:
        if self.universe_policy != TUSHARE_UNIVERSE_POLICY:
            return None
        from gr_data.common.ricequant_symbol_intervals import (
            APPROVED_HISTORY_SYMBOL_RULES_VERSION,
            HISTORY_SYMBOL_RULES_VERSION,
            SYMBOL_RULES_VERSION,
        )

        if self.approved_history_raw:
            return APPROVED_HISTORY_SYMBOL_RULES_VERSION
        if self.production_symbol_rules_version is not None:
            return self.production_symbol_rules_version
        return HISTORY_SYMBOL_RULES_VERSION if self.historical_probe else SYMBOL_RULES_VERSION

    @property
    def symbol_rules_hash(self) -> str | None:
        if self.universe_policy != TUSHARE_UNIVERSE_POLICY:
            return None
        from gr_data.common.ricequant_symbol_intervals import symbol_rule_hash

        version = self.symbol_rules_version
        assert version is not None
        return symbol_rule_hash(version)

    @property
    def contract_version(self) -> str:
        return "v1" if self.universe_policy == "fixed" else "v2"

    @property
    def variant_id(self) -> str:
        return semantic_hash(self.identity)

    @property
    def identity(self) -> dict[str, object]:
        """落盘和入库共用的身份，不含可扩展的日期范围。"""
        identity: dict[str, object] = {
            "contract": "rq_risk_model_v1",
            "model": self.model,
            "industry_mapping": self.industry_mapping,
            "horizon": "daily",
            "order_book_ids": list(self.order_book_ids),
            "source_units": self.source_units,
            "units_evidence": self.units_evidence,
            "universe": "whole_market",
            "method": "implicit",
        }
        if self.universe_policy != "fixed":
            identity.pop("order_book_ids")
            identity.update(
                contract="rq_risk_model_v2",
                universe_policy=self.universe_policy,
                mapping_version=self.mapping_version,
                purpose=self.purpose,
            )
        if self.universe_policy == TUSHARE_UNIVERSE_POLICY:
            identity.update(
                symbol_rules_version=self.symbol_rules_version,
                symbol_rules_hash=self.symbol_rules_hash,
            )
        if self.historical_probe:
            identity["historical_probe"] = "pre2024_v1"
        if self.approved_history_raw:
            identity["approved_history_raw"] = "pre2024_v3"
        if self.calibrated:
            identity["calibrated"] = True
        return identity


def parse_risk_options(
    data: Any,
    *,
    historical_probe: bool = False,
    approved_history_raw: bool = False,
    approved_history_lookahead: bool = False,
) -> RiskOptions:
    """拒绝缺失、猜测单位和未确认权限；真实值不从样例自动填充。

    Args:
        data: 显式日期、名单策略、用途和源单位配置。
        historical_probe: 只供独立探测器显式开启，允许 2010-01-04 起的 validation；
            生成独立探测身份，不扩大普通 CLI 或 production 的日期范围。
        approved_history_raw: 用户批准的独立历史 raw 入口，绑定 v3 身份；
            v2/v2trd production 须由调用方冻结的逐月验收账本先行准入，
            此参数不授权业务入库或模型发布。
        approved_history_lookahead: 仅配合已批准入口取 2024-01-02 单日末端恢复证据；
            不改变 variant，不授权该日成为历史正式目标。

    Returns:
        已校验且日期为闭区间的不可变风险采集选项。

    Raises:
        RqConfigurationError: 用途、日期、身份或单位声明超出获批边界。
    """
    if type(approved_history_raw) is not bool or (historical_probe and approved_history_raw):
        raise RqConfigurationError("历史探测与已批准历史 raw 入口不能混用")
    if type(approved_history_lookahead) is not bool or (
        approved_history_lookahead and not approved_history_raw
    ):
        raise RqConfigurationError("历史末端恢复证据必须显式启用已批准历史 raw 入口")
    keys = {
        "selected",
        "model",
        "industry_mapping",
        "start_date",
        "end_date",
        "order_book_ids",
        "source_units",
        "units_evidence",
        "permission_confirmed",
        "batch_size",
        "universe_policy",
        "purpose",
        "symbol_rules_version",
        "calibrated",
    }
    if not isinstance(data, dict) or set(data) - keys:
        raise RqConfigurationError("risk_model 配置字段错误")
    if data.get("selected") is not True or data.get("permission_confirmed") is not True:
        raise RqConfigurationError("risk_model 必须显式启用并确认模块权限")
    if data.get("model") not in {"v1", "v2", "v2trd"}:
        raise RqConfigurationError("risk_model 仅支持标准 v1/v2/v2trd")
    if data.get("industry_mapping") not in {"sws_2021", "citics_2019"}:
        raise RqConfigurationError("risk_model 必须指定 sws_2021 或 citics_2019")
    try:
        start, end = (date.fromisoformat(str(data.get(k))) for k in ("start_date", "end_date"))
    except ValueError:
        raise RqConfigurationError("risk_model 必须填写 ISO 起止日期") from None
    if start > end or end >= date.today():
        raise RqConfigurationError("risk_model 日期倒置或包含尚未结束的日期")
    policy = data.get("universe_policy", "fixed")
    purpose = data.get("purpose", "validation")
    if (
        policy not in {"fixed", DYNAMIC_UNIVERSE_POLICY, TUSHARE_UNIVERSE_POLICY}
        or purpose not in {"validation", "production"}
        or (purpose == "production" and policy != TUSHARE_UNIVERSE_POLICY)
    ):
        raise RqConfigurationError(
            "risk_model production 仅支持 listed_cn_a_v2；旧策略仅可用于 validation"
        )
    if historical_probe and (
        purpose != "validation"
        or policy != TUSHARE_UNIVERSE_POLICY
        or start < date(2010, 1, 4)
        or end >= date(2024, 1, 1)
    ):
        raise RqConfigurationError("历史探测仅允许 2010-01-04 至 2023-12-31 的动态 validation")
    production_rules = data.get("symbol_rules_version")
    if "symbol_rules_version" in data:
        from gr_data.common.ricequant_symbol_intervals import PRODUCTION_SYMBOL_RULES_VERSION

        if (
            production_rules != PRODUCTION_SYMBOL_RULES_VERSION
            or purpose != "production"
            or policy != TUSHARE_UNIVERSE_POLICY
            or historical_probe
            or approved_history_raw
        ):
            raise RqConfigurationError("生产代码区间升级仅允许显式 v4 的普通 production 入口")
    if approved_history_lookahead and not (start == end == date(2024, 1, 2)):
        raise RqConfigurationError("历史末端恢复证据仅允许 2024-01-02 单日")
    if approved_history_raw and (
        policy != TUSHARE_UNIVERSE_POLICY
        or start < (date(2010, 1, 4) if data["model"] == "v1" else date(2011, 4, 28))
        or (end >= date(2024, 1, 1) and not approved_history_lookahead)
    ):
        raise RqConfigurationError("已批准历史 raw 超出模型候选起点或 2023 年末")
    lower_bound = date(2010, 1, 4) if historical_probe or approved_history_raw else date(2024, 1, 1)
    if policy != "fixed" and ("order_book_ids" in data or start < lower_bound):
        raise RqConfigurationError("动态名单禁止固定代码且起点不得早于已授权范围")
    codes = data.get("order_book_ids") if policy == "fixed" else []
    if policy == "fixed" and (
        not isinstance(codes, list)
        or not codes
        or len(codes) > 10000
        or any(
            not isinstance(c, str) or not re.fullmatch(r"[0-9]{6}\.(XSHG|XSHE)", c) for c in codes
        )
        or len(codes) != len(set(codes))
    ):
        raise RqConfigurationError("risk_model 需要不重复的沪深股票代码列表，最多 10000 个")
    allowed = {
        "factor_return": {"dec_daily", "pct_daily"},
        "specific_return": {"dec_daily", "pct_daily"},
        "covariance": {"dec2_daily", "pct2_daily", "dec2_annual", "pct2_annual"},
        "specific_risk": {"dec_daily", "pct_daily", "dec_annual", "pct_annual"},
    }
    units = data.get("source_units")
    if (
        not isinstance(units, dict)
        or set(units) != set(allowed)
        or any(not isinstance(units[k], str) or units[k] not in v for k, v in allowed.items())
    ):
        raise RqConfigurationError("risk_model 四项源单位必须显式声明；特异风险为标准差")
    evidence = data.get("units_evidence")
    if not isinstance(evidence, str) or not evidence.strip():
        raise RqConfigurationError("risk_model 必须记录源单位的核对依据")
    batch = data.get("batch_size", 200)
    if type(batch) is not int or not 1 <= batch <= 1000:
        raise RqConfigurationError("risk_model batch_size 必须在 1–1000 内")
    calibrated = data.get("calibrated", False)
    if type(calibrated) is not bool:
        raise RqConfigurationError("risk_model calibrated 必须为布尔值")
    if calibrated and (
        purpose != "production"
        or data["model"] != "v2"
        or data["industry_mapping"] != "sws_2021"
        or historical_probe
        or approved_history_raw
        or units != CALIBRATED_V2_SWS2021_SOURCE_UNITS
    ):
        raise RqConfigurationError(
            "risk_model calibrated=true 仅允许已通过全区间 P6 验收的 "
            "production v2+sws_2021 标准单位口径"
        )
    assert isinstance(codes, list)
    return RiskOptions(
        data["model"],
        data["industry_mapping"],
        start,
        end,
        tuple(sorted(codes)),
        dict(units),
        evidence,
        batch,
        universe_policy=policy,
        purpose=purpose,
        historical_probe=historical_probe,
        approved_history_raw=approved_history_raw,
        production_symbol_rules_version=production_rules,
        calibrated=calibrated,
    )
