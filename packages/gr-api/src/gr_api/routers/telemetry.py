"""T10 外测埋点上报路由（``POST /v1/telemetry/events``）。

仅允许已登录用户上报白名单前端交互事件（如录入页打开、开始录入、提交前放弃原因、结果导出），
不暴露匿名写入入口，避免公网刷写数据库；匿名分享页访问由诊断路由在服务端自动采集。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Response
from gr_api.deps import get_db, request_id, require_diagnosis_user
from gr_api.response import success
from gr_api.schemas.diagnosis import ApiResponse
from gr_api.schemas.telemetry import TelemetryBatchAccepted, TelemetryBatchRequest
from gr_api.services import telemetry as telemetry_svc


if TYPE_CHECKING:
    from gr_data.db import DictConnection


router = APIRouter(prefix="/telemetry", tags=["telemetry"])


@router.post(
    "/events",
    status_code=202,
    response_model=ApiResponse[TelemetryBatchAccepted],
)
async def ingest_events(
    body: TelemetryBatchRequest,
    response: Response,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_db),
    rid: str = Depends(request_id),
) -> dict[str, Any]:
    """批量上报前端白名单埋点事件（1～20 条），写入后返回 202 Accepted。"""
    response.headers["Cache-Control"] = "private, no-store"
    accepted = await telemetry_svc.ingest_client_events(
        db,
        user_id=user_id,
        request_id=rid,
        events=body.events,
    )
    return success({"accepted": accepted}, rid)
