"""T10 外测埋点请求与响应模型。"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


SERVER_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "auth.register",
        "auth.login",
        "diagnosis.snapshot_created",
        "diagnosis.snapshot_failed",
        "diagnosis.snapshot_recomputed",
        "diagnosis.report_viewed",
        "diagnosis.share_created",
        "diagnosis.share_revoked",
        "diagnosis.share_viewed",
    }
)

CLIENT_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "diagnosis.entry_viewed",
        "diagnosis.input_started",
        "diagnosis.submit_abandoned",
        "diagnosis.result_exported",
    }
)

ClientEventName = Literal[
    "diagnosis.entry_viewed",
    "diagnosis.input_started",
    "diagnosis.submit_abandoned",
    "diagnosis.result_exported",
]

ABANDON_REASONS: frozenset[str] = frozenset(
    {
        "too_complex",
        "search_no_match",
        "weight_error",
        "privacy_concern",
        "switched_page",
        "submit_failed",
        "other",
    }
)

INPUT_MODES: frozenset[str] = frozenset({"manual", "paste", "csv", "example", "other"})

EXPORT_ACTIONS: frozenset[str] = frozenset(
    {"copy_share_link", "download_image", "download_pdf", "switch_pro_view", "other"}
)

USER_LEVELS: frozenset[str] = frozenset({"retail", "pro"})

CLIENT_PROPERTY_ALLOWLIST: dict[str, frozenset[str]] = {
    "diagnosis.entry_viewed": frozenset({"entry_source", "page"}),
    "diagnosis.input_started": frozenset({"input_mode", "holding_count"}),
    "diagnosis.submit_abandoned": frozenset(
        {"step", "abandon_reason", "holding_count", "error_code"}
    ),
    "diagnosis.result_exported": frozenset({"action", "user_level"}),
}

_MAX_PROP_STR_LEN = 64
_MAX_HOLDING_COUNT = 1000

_STRING_PROPERTY_KEYS: frozenset[str] = frozenset(
    {
        "entry_source",
        "page",
        "step",
        "abandon_reason",
        "error_code",
        "input_mode",
        "action",
        "user_level",
    }
)

PropertyScalar = str | int | bool | None


class TelemetryEventIn(BaseModel):
    """前端单条埋点事件（仅放行白名单事件名与低敏扁平属性）。"""

    model_config = ConfigDict(extra="forbid")

    event_name: ClientEventName
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )
    snapshot_id: UUID | None = None
    properties: dict[str, PropertyScalar] = Field(default_factory=dict)

    @field_validator("properties")
    @classmethod
    def _validate_property_scalars(
        cls, value: dict[str, PropertyScalar]
    ) -> dict[str, PropertyScalar]:
        for key, raw in value.items():
            if isinstance(raw, str) and len(raw) > _MAX_PROP_STR_LEN:
                raise ValueError(f"property '{key}' exceeds {_MAX_PROP_STR_LEN} characters")
        return value

    @model_validator(mode="after")
    def _validate_event_properties(self) -> TelemetryEventIn:
        allowed_keys = CLIENT_PROPERTY_ALLOWLIST[self.event_name]
        extra_keys = sorted(set(self.properties) - allowed_keys)
        if extra_keys:
            raise ValueError(
                f"unexpected properties for {self.event_name}: {', '.join(extra_keys)}"
            )

        for key in _STRING_PROPERTY_KEYS:
            raw_val = self.properties.get(key)
            if raw_val is not None and not isinstance(raw_val, str):
                raise ValueError(f"property '{key}' must be a string")

        if "holding_count" in self.properties and self.properties["holding_count"] is not None:
            count = self.properties["holding_count"]
            if isinstance(count, bool) or not isinstance(count, int):
                raise ValueError("property 'holding_count' must be an integer")
            if count < 0 or count > _MAX_HOLDING_COUNT:
                raise ValueError(
                    f"property 'holding_count' must be between 0 and {_MAX_HOLDING_COUNT}"
                )

        if "abandon_reason" in self.properties and self.properties["abandon_reason"] is not None:
            reason = self.properties["abandon_reason"]
            if not isinstance(reason, str) or reason not in ABANDON_REASONS:
                raise ValueError("property 'abandon_reason' is not in allowed enum")

        if "input_mode" in self.properties and self.properties["input_mode"] is not None:
            mode = self.properties["input_mode"]
            if not isinstance(mode, str) or mode not in INPUT_MODES:
                raise ValueError("property 'input_mode' is not in allowed enum")

        if "action" in self.properties and self.properties["action"] is not None:
            action = self.properties["action"]
            if not isinstance(action, str) or action not in EXPORT_ACTIONS:
                raise ValueError("property 'action' is not in allowed enum")

        if "user_level" in self.properties and self.properties["user_level"] is not None:
            level = self.properties["user_level"]
            if not isinstance(level, str) or level not in USER_LEVELS:
                raise ValueError("property 'user_level' must be 'retail' or 'pro'")

        return self


class TelemetryBatchRequest(BaseModel):
    """前端埋点批量上报请求体（单次 1～20 条）。"""

    model_config = ConfigDict(extra="forbid")

    events: list[TelemetryEventIn] = Field(..., min_length=1, max_length=20)


class TelemetryBatchAccepted(BaseModel):
    """前端埋点上报受理结果。"""

    accepted: int = Field(..., ge=1)
