"""持仓诊断路由（``main.py`` 里统一加 ``/v1`` 前缀）。

契约见 ``getrich-design/portfolio-analysis/持仓诊断_表与接口设计.md`` §7.1。
**实际路径是 ``/v1/diagnosis/...``**，不是设计文档写的 ``/api/v1/...`` ——
本仓所有路由都挂在 ``/v1`` 下，没有 ``/api`` 段。

路由层只做参数校验、鉴权与响应包壳，计算与 SQL 全在 ``services/diagnosis.py``。

**计算结果与渲染报告分成两个端点**是架构篇 §3.2「表现层无领域逻辑」的接口体现：
``/result`` 是全量指标（pro 用），``/report`` 是裁剪后的 Section 数组（前端直接渲染）。
同一份 ``diagnosis_run.payload`` 服务两者，``user_level`` 不参与计算缓存键。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from gr_api.deps import get_db, page_dep, request_id, require_diagnosis_user
from gr_api.errors import ApiError
from gr_api.logging_middleware import get_current_request_id
from gr_api.pagination import PageParams
from gr_api.response import success
from gr_api.schemas.diagnosis import (
    ApiResponse,
    RecomputeRequest,
    ShareTokenCreated,
    SnapshotRequest,
)
from gr_api.schemas.diagnosis_response import (
    DataQualityResponse,
    DiagnosisResult,
    ErrorInfo,
    ErrorIssue,
    ErrorResponse,
    InstrumentSearchResponse,
    PublishedOptionsResponse,
    ReportResponse,
    SharedReportResponse,
    ShareTokenRevoked,
    SnapshotAccepted,
    SnapshotDeleted,
    SnapshotListResponse,
    SnapshotMeta,
    SnapshotProgress,
    SpecVersionInfo,
    SpecVersionList,
)
from gr_api.services import diagnosis as diag_svc, telemetry as telemetry_svc
from gr_api.services.diagnosis_publication import consistent_read
from gr_api.services.sse import sse_frame
from gr_data.db import pg_pool
from starlette.background import BackgroundTask


if TYPE_CHECKING:
    from gr_data.db import DictConnection


async def get_diagnosis_db(
    request: Request, db: DictConnection = Depends(get_db, scope="function")
) -> AsyncIterator[DictConnection]:
    """诊断借用独占连接；不复用认证事务，handler 退出即释放连接与发布锁。"""
    settings = getattr(request.app.state, "settings", None)
    if settings and settings.web.diagnosis_publications_enabled:
        async with consistent_read(db, mutation=request.method == "POST"):
            yield db
    else:
        yield db


class DiagnosisRoute(APIRoute):
    """诊断专属错误契约，不改变其他业务路由的信封。"""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def wrapped(request: Request):
            try:
                return await handler(request)
            except (RequestValidationError, ApiError) as exc:
                if isinstance(exc, RequestValidationError):
                    status_code, code, message = (
                        422,
                        "validation_error",
                        "请求参数不符合诊断接口约束。",
                    )
                    issues = [
                        {
                            "path": "/"
                            + "/".join(
                                str(v).replace("~", "~0").replace("/", "~1")
                                for v in error["loc"]
                                if v != "body"
                            ),
                            "code": error["type"],
                            "message": error["msg"],
                        }
                        for error in exc.errors()
                    ]
                else:
                    status_code, message, issues = exc.http_status, exc.message, exc.issues
                    code = exc.error_code or {
                        401: "unauthorized",
                        403: "forbidden",
                        404: "not_found",
                        409: "idempotency_conflict",
                        422: "validation_error",
                        503: "data_unavailable",
                    }.get(status_code, "request_failed")
                payload = ErrorResponse(
                    request_id=(
                        get_current_request_id()
                        if get_current_request_id() != "-"
                        else request.headers.get("X-Request-Id") or uuid4().hex
                    ),
                    error=ErrorInfo(
                        code=code,
                        message=message,
                        retryable=status_code >= 500,
                        issues=[ErrorIssue.model_validate(issue) for issue in issues],
                    ),
                )
                background: BackgroundTask | None = None
                if (
                    request.method == "POST"
                    and request.url.path.rstrip("/").endswith("/diagnosis/snapshots")
                    and status_code != 401
                ):
                    auth_uid = getattr(request.state, "authenticated_user_id", None)
                    if auth_uid:
                        background = BackgroundTask(
                            telemetry_svc.record_server_event_detached,
                            event_name="diagnosis.snapshot_failed",
                            user_id=auth_uid,
                            request_id=payload.request_id,
                            properties={"error_code": code, "http_status": status_code},
                        )
                return JSONResponse(
                    payload.model_dump(mode="json"),
                    status_code=status_code,
                    background=background,
                )

        return wrapped


router = APIRouter(
    prefix="/diagnosis",
    tags=["组合诊断"],
    route_class=DiagnosisRoute,
    responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 503)},
)


def _response_headers(response: Response, data: dict) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    if data["run_status"] in ("pending", "running"):
        response.status_code = 202
        response.headers["Retry-After"] = "1"


# ---------------------------------------------------------------- 提交与读取


def _idempotency_key(raw: str | None) -> str | None:
    """幂等键必须是 UUIDv4；传入就必须兑现，格式不对按请求头校验错误返回。"""
    if raw is None:
        return None
    try:
        parsed = UUID(raw)
        if parsed.version != 4:
            raise ValueError("not UUIDv4")
    except ValueError:
        raise RequestValidationError(
            [
                {
                    "loc": ("headers", "Idempotency-Key"),
                    "type": "uuid4",
                    "msg": "Idempotency-Key must be a UUIDv4",
                }
            ]
        ) from None
    return str(parsed)


@router.get("/snapshots", response_model=ApiResponse[SnapshotListResponse])
async def list_snapshots(
    response: Response,
    user_id: str = Depends(require_diagnosis_user),
    page: PageParams = Depends(page_dep),
    db: DictConnection = Depends(get_db),
    rid: str = Depends(request_id),
) -> dict[str, Any]:
    """分页列出当前用户未删除的快照元数据。"""
    response.headers["Cache-Control"] = "private, no-store"
    return success(await diag_svc.list_snapshots(db, user_id=user_id, page=page), rid)


@router.delete("/snapshots/{snapshot_id}", response_model=ApiResponse[SnapshotDeleted])
async def delete_snapshot(
    snapshot_id: UUID,
    response: Response,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
) -> dict[str, Any]:
    """软删除当前用户拥有的历史快照，并在同事务内撤销全部关联有效分享。

    本人重复删除幂等返回首次 ``deleted_at``；联动撤销不计入用户主动撤销埋点。
    """
    response.headers["Cache-Control"] = "private, no-store"
    return success(await diag_svc.delete_snapshot(db, snapshot_id, user_id=user_id), rid)


@router.post(
    "/snapshots",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[SnapshotAccepted],
    responses={
        201: {"model": ApiResponse[SnapshotAccepted]},
        202: {"model": ApiResponse[SnapshotAccepted]},
    },
)
async def create_snapshot(
    body: SnapshotRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """提交持仓 + 意图。

    * ``200`` —— ``Idempotency-Key`` 重放，返回原 snapshot
    * ``201`` —— 新建 snapshot，计算已完成

    一期计算同步执行（架构篇 §6.1/§6.5：毫秒量级，请求路径不引入队列），
    因此不会返回 202；``202`` 的分支保留在 ``/result`` 侧，等将来计算转异步时
    前端不需要改。
    """
    data, status_code = await diag_svc.create_snapshot(
        db, body, user_id=user_id, idempotency_key=_idempotency_key(idempotency_key)
    )
    response.status_code = status_code
    response.headers["Location"] = data["links"]["result"]
    _response_headers(response, data)
    # 仅记录 201 真实新建；200 幂等重放不计入再次提交，run_status=failed 记为提交失败。
    if status_code == 201:
        run_status = data.get("run_status")
        if run_status in ("succeeded", "partially_succeeded"):
            background_tasks.add_task(
                telemetry_svc.record_server_event_detached,
                event_name="diagnosis.snapshot_created",
                user_id=user_id,
                snapshot_id=data.get("snapshot_id"),
                request_id=rid,
                properties={
                    "intent": data.get("resolved_intent"),
                    "plan_count": len(body.plans),
                    "holding_count": sum(len(plan.holdings) for plan in body.plans),
                    "run_status": run_status,
                },
            )
        elif run_status == "failed":
            background_tasks.add_task(
                telemetry_svc.record_server_event_detached,
                event_name="diagnosis.snapshot_failed",
                user_id=user_id,
                snapshot_id=data.get("snapshot_id"),
                request_id=rid,
                properties={"error_code": "run_failed", "http_status": status_code},
            )
    return success(data, rid)


@router.post(
    "/snapshots/{snapshot_id}/recompute",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[SnapshotAccepted],
    responses={
        201: {"model": ApiResponse[SnapshotAccepted]},
        202: {"model": ApiResponse[SnapshotAccepted]},
    },
)
async def recompute_snapshot(
    snapshot_id: UUID,
    body: RecomputeRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """按新的 ``options`` 基于原快照创建新快照，原快照不变（PA-14、PA-15）。

    原数据版本不可取得时返回 ``409 BASE_DATA_VERSION_UNAVAILABLE``（``retryable=false``）；
    D-022 2b 发布清单落地前，相关性、Beta 等需要原始数据的重算都会走这个分支。
    """
    data, status_code = await diag_svc.recompute_snapshot(
        db,
        snapshot_id,
        body,
        user_id=user_id,
        idempotency_key=_idempotency_key(idempotency_key),
    )
    response.status_code = status_code
    response.headers["Location"] = data["links"]["result"]
    _response_headers(response, data)
    if status_code == 201 and data.get("run_status") in ("succeeded", "partially_succeeded"):
        background_tasks.add_task(
            telemetry_svc.record_server_event_detached,
            event_name="diagnosis.snapshot_recomputed",
            user_id=user_id,
            snapshot_id=data.get("snapshot_id"),
            request_id=rid,
            properties={
                "base_snapshot_id": str(snapshot_id),
                "run_status": data.get("run_status"),
            },
        )
    return success(data, rid)


@router.get(
    "/snapshots/{snapshot_id}/result",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[DiagnosisResult | SnapshotProgress],
    responses={202: {"model": ApiResponse[SnapshotProgress]}},
)
async def get_result(
    snapshot_id: UUID,
    response: Response,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """一次性取全量结果。

    计算未完成时返回 ``202 + Retry-After``（§7.4）。注意 ``run_status=failed``
    走的是 **200**：那是「计算失败」这一业务事实，与 5xx 的「系统故障」严格
    分离，否则运维无法用状态码区分「要排查系统」还是「这是正常的数据缺口」。
    """
    data = await diag_svc.get_result(db, snapshot_id, user_id=user_id)
    _response_headers(response, data)
    return success(data, rid)


@router.get(
    "/snapshots/{snapshot_id}/report",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[ReportResponse | SnapshotProgress],
    responses={202: {"model": ApiResponse[SnapshotProgress]}},
)
async def get_report(
    snapshot_id: UUID,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    user_level: str | None = Query(default=None, pattern=r"^(retail|pro)$"),
    detail: str | None = Query(default=None, pattern=r"^holdings$"),
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """取渲染后报告，按**访问时**的 ``user_level`` 与可选 ``detail`` 裁剪。

    缺省为 retail；浏览器不缓存私有报告，切换偏好不触发计算。
    """
    data = await diag_svc.get_report(
        db, snapshot_id, user_id=user_id, user_level=user_level, detail=detail
    )
    _response_headers(response, data)
    # 仅在有效终态且主动访问时记录：排除 202 轮询、failed 错误页及自动刷新/预取/重试。
    if data.get("run_status") in (
        "succeeded",
        "partially_succeeded",
    ) and not telemetry_svc.is_non_interactive_request(request.headers):
        background_tasks.add_task(
            telemetry_svc.record_server_event_detached,
            event_name="diagnosis.report_viewed",
            user_id=user_id,
            snapshot_id=snapshot_id,
            request_id=rid,
            properties={"user_level": user_level or "retail", "detail": detail},
        )
    return success(data, rid)


@router.get(
    "/snapshots/{snapshot_id}/data-quality",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[DataQualityResponse | SnapshotProgress],
    responses={202: {"model": ApiResponse[SnapshotProgress]}},
)
async def get_data_quality(
    snapshot_id: UUID,
    response: Response,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """单独取降级清单与强制声明。"""
    data = await diag_svc.get_data_quality(db, snapshot_id, user_id=user_id)
    _response_headers(response, data)
    return success(data, rid)


# ---------------------------------------------------------------- 同步期终态 SSE 与轮询回退


def _stream_sections(snapshot_id: UUID, result: dict, request: Request) -> AsyncIterator[bytes]:
    """开流前校验终态并准备两帧使用的载荷。"""
    result = DiagnosisResult.model_validate(result).model_dump(mode="json")
    meta = {k: result[k] for k in SnapshotMeta.model_fields}
    meta.update(
        run_status=result["run_status"],
        disclosures=result.get("disclosures", []),
        plans=[
            {
                "plan_id": p["plan_id"],
                "label": p["label"],
                "input": p["input"],
                "disclosures": next(
                    (
                        q["forced_disclosures"]
                        for q in result["data_quality"]["plans"]
                        if q["plan_id"] == p["plan_id"]
                    ),
                    [],
                ),
            }
            for p in result["plans"]
        ],
    )

    async def frames() -> AsyncIterator[bytes]:
        yield sse_frame("meta", meta, event_id="0")
        if not await request.is_disconnected():
            yield sse_frame("complete", result, event_id="1")

    return frames()


@router.get(
    "/snapshots/{snapshot_id}/stream",
    dependencies=[Depends(require_diagnosis_user)],
    response_class=Response,
    responses={
        200: {
            "description": "终态 SSE，依次发送 meta 和完整的 complete。",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        202: {
            "model": ApiResponse[SnapshotProgress],
            "headers": {
                "Retry-After": {
                    "description": "轮询 /result 前等待的秒数。",
                    "schema": {"type": "integer", "example": 1},
                },
            },
        },
    },
)
async def stream_snapshot(
    snapshot_id: UUID,
    request: Request,
    user_id: str = Depends(require_diagnosis_user),
    rid: str = Depends(request_id),
) -> Response:
    """同步期的终态订阅仅发送 meta 与完整的 complete 两帧。

    pending 或 running 返回 202 和 Retry-After: 1，客户端可据此轮询 /result。
    开流前完成归属校验、释放数据库连接并准备终态载荷。
    """
    # yield 型 FastAPI 依赖会等流结束才清理，不能把 get_db 挂在 SSE 路由上；
    # 在返回 StreamingResponse 前显式退出连接上下文，流只消费内存中的 result。
    async with pg_pool.connection() as db:
        settings = getattr(request.app.state, "settings", None)
        if settings and settings.web.diagnosis_publications_enabled:
            async with consistent_read(db):
                result = await diag_svc.get_result(db, snapshot_id, user_id=user_id)
        else:
            result = await diag_svc.get_result(db, snapshot_id, user_id=user_id)

    if result.get("run_status") in ("pending", "running"):
        return JSONResponse(
            success(result, rid),
            status_code=202,
            headers={"Retry-After": "1", "Cache-Control": "private, no-store"},
        )

    frames = _stream_sections(snapshot_id, result, request)
    return StreamingResponse(
        frames,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",  # 关闭 nginx 缓冲，让客户端及时收到 SSE 帧
            "Connection": "keep-alive",
        },
    )


# ---------------------------------------------------------------- 口径版本


@router.get(
    "/spec-versions",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[SpecVersionList],
)
async def list_spec_versions(
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """口径版本列表。"""
    rows = await diag_svc.list_spec_versions(db)
    return success(
        {"items": [{k: row[k] for k in SpecVersionInfo.model_fields} for row in rows]}, rid
    )


@router.get(
    "/spec-versions/current",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[SpecVersionInfo],
)
async def get_current_spec_version(
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """当前生效口径、阈值与协方差方法配置。

    前端不该把阈值抄成自己的常量：阈值是 ``spec_version.params`` 的内容，
    版本化后调整不需要改代码，抄一份就会在下次调参时静默失配。
    """
    row = await diag_svc.get_active_spec_version(db)
    return success({k: row[k] for k in SpecVersionInfo.model_fields}, rid)


# ---------------------------------------------------------------- 分享


@router.post(
    "/snapshots/{snapshot_id}/share",
    dependencies=[Depends(require_diagnosis_user)],
    status_code=201,
    response_model=ApiResponse[ShareTokenCreated],
)
async def create_share(
    snapshot_id: UUID,
    background_tasks: BackgroundTasks,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """创建分享 token。"""
    data = await diag_svc.create_share_token(db, snapshot_id, user_id=user_id)
    background_tasks.add_task(
        telemetry_svc.record_server_event_detached,
        event_name="diagnosis.share_created",
        user_id=user_id,
        snapshot_id=snapshot_id,
        request_id=rid,
    )
    return success(data, rid)


@router.get("/share/{token}/report", response_model=ApiResponse[SharedReportResponse])
async def get_shared_report(
    token: str,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
) -> dict[str, Any]:
    """分享链接专用：只暴露渲染后报告，**不暴露 /result 全量数据**。"""
    data = await diag_svc.get_shared_report(db, token)
    if data["run_status"] in ("pending", "running"):
        from gr_api.errors import BadRequest

        raise BadRequest("shared report is not ready", http_status=503)
    # 分享 DTO 双层白名单投影：不带 snapshot、plan、输入持仓、逐股卡片或私有块。
    from gr_api.services import diagnosis_presentation as presentation

    response.headers["Cache-Control"] = "no-store"
    # 匿名分享浏览统一 user_id=None，绝不计入分享者复访；仅记录有效报告且非预取访问。
    if data.get("run_status") in (
        "succeeded",
        "partially_succeeded",
    ) and not telemetry_svc.is_non_interactive_request(request.headers):
        background_tasks.add_task(
            telemetry_svc.record_server_event_detached,
            event_name="diagnosis.share_viewed",
            user_id=None,
            snapshot_id=data.get("snapshot_id"),
            request_id=rid,
        )
    return success(presentation.project_shared_report(data), rid)


@router.delete("/share/{token}", response_model=ApiResponse[ShareTokenRevoked])
async def revoke_share(
    token: str,
    response: Response,
    background_tasks: BackgroundTasks,
    user_id: str = Depends(require_diagnosis_user),
    db: DictConnection = Depends(get_db, scope="function"),
    rid: str = Depends(request_id),
) -> dict[str, Any]:
    """撤销当前用户拥有的分享 token。"""
    response.headers["Cache-Control"] = "private, no-store"
    diag_svc.reset_last_revoked_share_meta()
    result = await diag_svc.revoke_share_token(db, token, user_id=user_id)
    meta = diag_svc.consume_last_revoked_share_meta()
    if meta is not None:
        revoked_snapshot_id, newly_revoked = meta
        if newly_revoked:
            background_tasks.add_task(
                telemetry_svc.record_server_event_detached,
                event_name="diagnosis.share_revoked",
                user_id=user_id,
                snapshot_id=revoked_snapshot_id,
                request_id=rid,
            )
    return success(result, rid)


@router.get(
    "/options",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[PublishedOptionsResponse],
)
async def get_options(
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """返回最新可用发布的声明；组合风险还需精确持仓范围准入。"""
    from gr_api.errors import BadRequest
    from gr_api.services import diagnosis_publication as publication

    if not publication.enabled.get():
        raise BadRequest("diagnostic publication reading is disabled", http_status=503)
    version = await publication.require_publication(db)
    from gr_api.services import diagnosis_presentation as presentation
    from gr_api.services.diagnosis_scope import scope

    declared = scope(version)
    metrics = declared["metrics"]
    return success(
        {
            "data_version_id": version["data_version_id"],
            "as_of_date": version["as_of_date"],
            "published_at": version["published_at"],
            "available_options": presentation.project_public_options(
                version["available_options"], declared
            ),
            "declared_metrics": metrics,
            "publication_scope": declared,
        },
        rid,
    )


# ---------------------------------------------------------------- 标的模糊搜索


@router.get(
    "/instruments/search",
    dependencies=[Depends(require_diagnosis_user)],
    response_model=ApiResponse[InstrumentSearchResponse],
)
async def search_instruments(
    response: Response,
    q: str = Query(
        default="",
        max_length=64,
        description="搜索关键词：股票代码前缀/片段（如 6、600、600519、600519.SH）或中文简称",
    ),
    limit: int = Query(default=10, ge=1, le=50, description="最多返回条数，默认 10，上限 50"),
    db: DictConnection = Depends(get_diagnosis_db, scope="function"),
    rid: str = Depends(request_id),
):
    """持仓录入搜索框：按代码前缀优先、名称前缀次之、模糊子串兜底查询在市沪深 A 股。"""
    response.headers["Cache-Control"] = "private, no-store"
    items = await diag_svc.search_instruments(db, q, limit=limit)
    return success({"items": items}, rid)
