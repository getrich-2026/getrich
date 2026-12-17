"""T10 外测埋点采集、内部账号隔离与队列统计服务。

职责：
- 服务端事件尽力而为（best-effort）异步落库，使用独立短连接，不干扰主业务与诊断发布锁。
- 前端白名单事件批量入库。
- 团队/开发/测试账号隔离标记（``app.users.is_internal``）读写。
- 转化漏斗、动作频次与 14/28 日累计窗口留存队列（广义复访 / 深度复用 / 再次提交）查询。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from gr_api.errors import BadRequest, NotFound
from gr_api.schemas.telemetry import SERVER_EVENT_NAMES, TelemetryEventIn
from gr_data.config import PostgresConfig, make_pg_dsn
from gr_data.db import DictConnection, pg_pool
from psycopg.rows import dict_row
from psycopg_pool import PoolTimeout


logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

CohortGranularity = Literal["day", "week"]

_NON_INTERACTIVE_TRIGGERS: frozenset[str] = frozenset(
    {"auto_refresh", "prefetch", "preload", "retry", "polling", "background"}
)

_TELEMETRY_WRITE_ERRORS = (PoolTimeout, psycopg.Error, TimeoutError, OSError)

_BROAD_REVISIT_EVENTS: tuple[str, ...] = (
    "diagnosis.snapshot_created",
    "diagnosis.snapshot_recomputed",
    "diagnosis.report_viewed",
    "diagnosis.share_created",
)

_DEEP_REUSE_EVENTS: tuple[str, ...] = (
    "diagnosis.snapshot_created",
    "diagnosis.snapshot_recomputed",
)


# ---------------------------------------------------------------------------
# 请求头过滤：排除自动刷新、预加载、接口重试等非主动行为
# ---------------------------------------------------------------------------


def is_non_interactive_request(headers: Mapping[str, str]) -> bool:
    """判断 HTTP 请求是否由自动刷新、浏览器预加载或客户端重试触发。

    前端在轮询、静默刷新或自动重试时可附带 ``X-Telemetry-Trigger: auto_refresh|retry|prefetch``；
    浏览器预取会附带 ``Purpose`` / ``Sec-Purpose`` / ``X-Purpose`` 头。命中时跳过主动回看埋点。
    """
    normalized = {k.lower(): v.strip().lower() for k, v in headers.items()}
    trigger = normalized.get("x-telemetry-trigger", "")
    if trigger in _NON_INTERACTIVE_TRIGGERS:
        return True
    for key in ("purpose", "sec-purpose", "x-purpose"):
        val = normalized.get(key, "")
        if any(token in val for token in ("prefetch", "prerender", "preview")):
            return True
    return False


# ---------------------------------------------------------------------------
# 写入：服务端独立短连接（best-effort）与前端批量上报
# ---------------------------------------------------------------------------


def _normalize_uuid(value: UUID | str | None) -> UUID | None:
    if value is None:
        return None
    return value if isinstance(value, UUID) else UUID(str(value))


async def insert_server_event(
    db: DictConnection,
    *,
    event_name: str,
    user_id: UUID | str | None,
    snapshot_id: UUID | str | None = None,
    request_id: str | None = None,
    properties: Mapping[str, Any] | None = None,
) -> None:
    """在指定连接上插入单条服务端事件（调用方负责事务边界）。"""
    if event_name not in SERVER_EVENT_NAMES:
        raise ValueError(f"unsupported server telemetry event: {event_name}")

    parsed_user = _normalize_uuid(user_id)
    if event_name == "diagnosis.share_viewed":
        parsed_user = None
    elif parsed_user is None:
        raise ValueError(f"server telemetry event '{event_name}' requires user_id")

    parsed_snapshot = _normalize_uuid(snapshot_id)
    payload = dict(properties) if properties else {}

    async with db.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.product_events (
                event_name, source, user_id, session_id, snapshot_id, request_id, properties
            )
            VALUES (%s, 'server', %s, NULL, %s, %s, %s::jsonb)
            """,
            (
                event_name,
                parsed_user,
                parsed_snapshot,
                request_id[:64] if request_id else None,
                json.dumps(payload, ensure_ascii=False, allow_nan=False),
            ),
        )


async def record_server_event_detached(
    *,
    event_name: str,
    user_id: UUID | str | None,
    snapshot_id: UUID | str | None = None,
    request_id: str | None = None,
    properties: Mapping[str, Any] | None = None,
) -> None:
    """使用独立短连接记录服务端事件；任何故障只记日志，绝不向业务调用方抛错。

    预期挂载在 FastAPI ``BackgroundTasks`` 中运行：此时路由依赖已释放连接，
    单槽连接池下也不会产生自锁，且不延长主接口响应耗时。
    """
    try:
        async with asyncio.timeout(2.0):
            async with pg_pool.connection() as conn, conn.transaction():
                await conn.execute("SET LOCAL statement_timeout = '2s'")
                await insert_server_event(
                    conn,
                    event_name=event_name,
                    user_id=user_id,
                    snapshot_id=snapshot_id,
                    request_id=request_id,
                    properties=properties,
                )
    except RuntimeError:
        # 离线单元测试未初始化全局 pg_pool，静默跳过。
        logger.debug("telemetry skipped: pg_pool not initialized (event=%s)", event_name)
    except (*_TELEMETRY_WRITE_ERRORS, ValueError) as exc:
        logger.warning(
            "telemetry server event write failed: event=%s error_type=%s",
            event_name,
            type(exc).__name__,
        )


async def ingest_client_events(
    db: DictConnection,
    *,
    user_id: UUID | str,
    request_id: str | None,
    events: Sequence[TelemetryEventIn],
) -> int:
    """批量写入经白名单校验的前端埋点事件，返回写入条数。"""
    parsed_user = _normalize_uuid(user_id)
    if parsed_user is None:
        raise ValueError("client telemetry events require user_id")

    rows = [
        (
            event.event_name,
            parsed_user,
            event.session_id,
            event.snapshot_id,
            request_id[:64] if request_id else None,
            json.dumps(event.properties, ensure_ascii=False, allow_nan=False),
        )
        for event in events
    ]
    if not rows:
        return 0

    async with db.transaction(), db.cursor() as cur:
        await cur.executemany(
            """
                INSERT INTO app.product_events (
                    event_name, source, user_id, session_id, snapshot_id, request_id, properties
                )
                VALUES (%s, 'client', %s, %s, %s, %s, %s::jsonb)
                """,
            rows,
        )
    return len(rows)


# ---------------------------------------------------------------------------
# 内部账号隔离管理
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InternalUserRecord:
    """内部/测试账号摘要记录。"""

    id: str
    email: str
    name: str
    is_active: bool
    is_internal: bool


async def set_user_internal(
    db: DictConnection,
    *,
    email: str | None = None,
    user_id: UUID | str | None = None,
    is_internal: bool = True,
) -> InternalUserRecord:
    """按邮箱或 UUID 设置 ``app.users.is_internal`` 标记。"""
    if bool(email) == bool(user_id):
        raise BadRequest("specify exactly one of email or user_id")

    async with db.transaction(), db.cursor() as cur:
        if user_id is not None:
            parsed_id = _normalize_uuid(user_id)
            await cur.execute(
                """
                UPDATE app.users
                SET is_internal = %(is_internal)s, updated_at = now()
                WHERE id = %(user_id)s
                RETURNING id, email, COALESCE(display_name, name, '') AS name,
                          is_active, is_internal
                """,
                {"user_id": parsed_id, "is_internal": is_internal},
            )
        else:
            assert email is not None
            normalized_email = email.strip().lower()
            await cur.execute(
                """
                UPDATE app.users
                SET is_internal = %(is_internal)s, updated_at = now()
                WHERE lower(email) = %(email)s
                   OR id IN (
                       SELECT ua.user_id
                       FROM app.user_auth ua
                       WHERE ua.auth_type = 'email'
                         AND lower(ua.identifier) = %(email)s
                   )
                RETURNING id, email, COALESCE(display_name, name, '') AS name,
                          is_active, is_internal
                """,
                {"email": normalized_email, "is_internal": is_internal},
            )
        row = await cur.fetchone()

    if row is None:
        raise NotFound("user not found")

    return InternalUserRecord(
        id=str(row["id"]),
        email=str(row["email"]),
        name=str(row["name"]),
        is_active=bool(row["is_active"]),
        is_internal=bool(row["is_internal"]),
    )


async def list_internal_users(db: DictConnection) -> list[InternalUserRecord]:
    """列出全部已标记为内部/测试的账号（按邮箱升序）。"""
    async with db.cursor() as cur:
        await cur.execute(
            """
            SELECT id, email, COALESCE(display_name, name, '') AS name,
                   is_active, is_internal
            FROM app.users
            WHERE is_internal = TRUE
            ORDER BY email ASC
            """
        )
        rows = await cur.fetchall()
    return [
        InternalUserRecord(
            id=str(r["id"]),
            email=str(r["email"]),
            name=str(r["name"]),
            is_active=bool(r["is_active"]),
            is_internal=bool(r["is_internal"]),
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 统计报表数据结构与查询（漏斗 / 动作频次 / 14&28 日队列）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetentionMetric:
    """单窗口留存指标：仅将完整观察窗口用户纳入分母，未满窗口单列。"""

    retained_users: int
    denominator: int
    rate: float | None
    immature_users: int

    @classmethod
    def from_counts(cls, *, retained: int, denominator: int, immature: int) -> RetentionMetric:
        rate = (retained / denominator) if denominator > 0 else None
        return cls(
            retained_users=retained,
            denominator=denominator,
            rate=rate,
            immature_users=immature,
        )


@dataclass(frozen=True)
class WindowRetentionMetrics:
    """同一观察窗口（14 日或 28 日）下的三种累计留存口径。"""

    broad_revisit: RetentionMetric
    deep_reuse: RetentionMetric
    resubmit: RetentionMetric


@dataclass(frozen=True)
class CohortRetentionRow:
    """单个队列分组（按 D0 自然日或自然周）或总体汇总的留存行。"""

    cohort_label: str
    cohort_users: int
    d14: WindowRetentionMetrics
    d28: WindowRetentionMetrics


@dataclass(frozen=True)
class ReasonBreakdown:
    """失败或放弃原因分布项。"""

    reason: str
    step: str | None
    event_count: int
    user_count: int


@dataclass(frozen=True)
class RegistrationFunnel:
    """独立统计：注册至首次诊断成功的转化漏斗与失败/放弃分布。"""

    registered_users: int
    entry_viewed_users: int
    input_started_users: int
    first_diagnosis_succeeded_users: int
    conversion_rate: float | None
    snapshot_failed_reasons: tuple[ReasonBreakdown, ...]
    submit_abandoned_reasons: tuple[ReasonBreakdown, ...]


@dataclass(frozen=True)
class ActionCountItem:
    """区间内单类核心动作的次数与去重用户数。"""

    event_name: str
    event_count: int
    user_count: int


@dataclass(frozen=True)
class TelemetryReport:
    """T10 外测观测总报。"""

    start_date: str
    end_date: str
    as_of_date: str
    timezone: str
    cohort_by: CohortGranularity
    include_internal: bool
    excluded_internal_users: int
    include_guests: bool
    excluded_guest_users: int
    registration_funnel: RegistrationFunnel
    action_counts: tuple[ActionCountItem, ...]
    retention_overall: CohortRetentionRow
    retention_cohorts: tuple[CohortRetentionRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _shanghai_day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=SHANGHAI_TZ)


def _build_retention_row(label: str, row: Mapping[str, Any]) -> CohortRetentionRow:
    d14 = WindowRetentionMetrics(
        broad_revisit=RetentionMetric.from_counts(
            retained=int(row["broad_14"]),
            denominator=int(row["denom_14"]),
            immature=int(row["immature_14"]),
        ),
        deep_reuse=RetentionMetric.from_counts(
            retained=int(row["deep_14"]),
            denominator=int(row["denom_14"]),
            immature=int(row["immature_14"]),
        ),
        resubmit=RetentionMetric.from_counts(
            retained=int(row["resubmit_14"]),
            denominator=int(row["denom_14"]),
            immature=int(row["immature_14"]),
        ),
    )
    d28 = WindowRetentionMetrics(
        broad_revisit=RetentionMetric.from_counts(
            retained=int(row["broad_28"]),
            denominator=int(row["denom_28"]),
            immature=int(row["immature_28"]),
        ),
        deep_reuse=RetentionMetric.from_counts(
            retained=int(row["deep_28"]),
            denominator=int(row["denom_28"]),
            immature=int(row["immature_28"]),
        ),
        resubmit=RetentionMetric.from_counts(
            retained=int(row["resubmit_28"]),
            denominator=int(row["denom_28"]),
            immature=int(row["immature_28"]),
        ),
    )
    return CohortRetentionRow(
        cohort_label=label,
        cohort_users=int(row["cohort_users"]),
        d14=d14,
        d28=d28,
    )


async def build_telemetry_report(
    db: DictConnection,
    *,
    start_date: date,
    end_date: date,
    as_of_date: date | None = None,
    cohort_by: CohortGranularity = "day",
    include_internal: bool = False,
    include_guests: bool = False,
) -> TelemetryReport:
    """按 Asia/Shanghai 自然日生成 T10 外测观测报告。

    Args:
        db: PostgreSQL 连接（``dict_row``）。
        start_date: 统计窗口起始自然日（含）。
        end_date: 统计窗口结束自然日（含）。
        as_of_date: 观察截止自然日（默认 Asia/Shanghai 昨日，即最新已完结自然日，
            避免盘中未完结自然日被判满窗导致留存低估）。
        cohort_by: 留存队列分组粒度（``day`` 或 ``week``）。
        include_internal: 是否包含 ``app.users.is_internal = TRUE`` 的账号（默认排除）。
        include_guests: 是否纳入游客。默认排除经内部账号过滤后剩余的游客。

    Raises:
        ValueError: 日期范围非法或分组参数不受支持。
    """
    resolved_as_of = as_of_date or (datetime.now(SHANGHAI_TZ).date() - timedelta(days=1))
    if start_date > end_date:
        raise ValueError("start_date must be <= end_date")
    if end_date > resolved_as_of:
        raise ValueError("end_date must be <= as_of_date")
    if cohort_by not in ("day", "week"):
        raise ValueError("cohort_by must be 'day' or 'week'")

    start_ts = _shanghai_day_start(start_date)
    end_exclusive_ts = _shanghai_day_start(end_date + timedelta(days=1))
    as_of_exclusive_ts = _shanghai_day_start(resolved_as_of + timedelta(days=1))

    params: dict[str, Any] = {
        "start_date": start_date,
        "end_date": end_date,
        "as_of_date": resolved_as_of,
        "start_ts": start_ts,
        "end_exclusive_ts": end_exclusive_ts,
        "as_of_exclusive_ts": as_of_exclusive_ts,
        "cohort_by": cohort_by,
        "include_internal": include_internal,
        "include_guests": include_guests,
    }

    async with db.cursor() as cur:
        # 0. 按全库当前标记计数。先排内部账号，再排游客，双重标记不重复计数。
        await cur.execute(
            """
            SELECT
                COUNT(*) FILTER (
                    WHERE NOT %(include_internal)s AND is_internal = TRUE
                ) AS excluded_internal,
                COUNT(*) FILTER (
                    WHERE NOT %(include_guests)s AND is_guest = TRUE
                      AND (%(include_internal)s OR is_internal = FALSE)
                ) AS excluded_guests
            FROM app.users
            WHERE is_internal = TRUE OR is_guest = TRUE
            """,
            params,
        )
        excluded = await cur.fetchone()
        assert excluded is not None

        # 1. 独立统计：注册至首次诊断成功的转化漏斗
        await cur.execute(
            """
            WITH reg_users AS (
                SELECT id
                FROM app.users
                WHERE created_at >= %(start_ts)s
                  AND created_at < %(end_exclusive_ts)s
                  AND (%(include_internal)s OR is_internal = FALSE)
                  AND (%(include_guests)s OR is_guest = FALSE)
            ),
            user_steps AS (
                SELECT
                    r.id AS user_id,
                    BOOL_OR(
                        e.source = 'client' AND e.event_name = 'diagnosis.entry_viewed'
                    ) AS has_entry,
                    BOOL_OR(
                        e.source = 'client' AND e.event_name = 'diagnosis.input_started'
                    ) AS has_input,
                    BOOL_OR(
                        e.source = 'server' AND e.event_name = 'diagnosis.snapshot_created'
                    ) AS has_first_diag
                FROM reg_users r
                LEFT JOIN app.product_events e
                  ON e.user_id = r.id
                 AND e.occurred_at < %(as_of_exclusive_ts)s
                 AND e.event_name IN (
                     'diagnosis.entry_viewed',
                     'diagnosis.input_started',
                     'diagnosis.snapshot_created'
                 )
                GROUP BY r.id
            )
            SELECT
                COUNT(*) AS registered_users,
                COUNT(*) FILTER (WHERE COALESCE(has_entry, FALSE)) AS entry_viewed_users,
                COUNT(*) FILTER (WHERE COALESCE(has_input, FALSE)) AS input_started_users,
                COUNT(*) FILTER (WHERE COALESCE(has_first_diag, FALSE)) AS first_diag_users
            FROM user_steps
            """,
            params,
        )
        funnel_row = await cur.fetchone()
        assert funnel_row is not None
        reg_cnt = int(funnel_row["registered_users"])
        first_diag_cnt = int(funnel_row["first_diag_users"])

        # 1b. 注册漏斗同期用户的提交失败原因分布（服务端，与主漏斗同用户集合/截止日）
        await cur.execute(
            """
            WITH reg_users AS (
                SELECT id
                FROM app.users
                WHERE created_at >= %(start_ts)s
                  AND created_at < %(end_exclusive_ts)s
                  AND (%(include_internal)s OR is_internal = FALSE)
                  AND (%(include_guests)s OR is_guest = FALSE)
            )
            SELECT
                COALESCE(NULLIF(e.properties->>'error_code', ''), 'unknown') AS reason,
                COUNT(*) AS event_count,
                COUNT(DISTINCT e.user_id) AS user_count
            FROM app.product_events e
            JOIN reg_users r ON r.id = e.user_id
            WHERE e.source = 'server'
              AND e.event_name = 'diagnosis.snapshot_failed'
              AND e.occurred_at < %(as_of_exclusive_ts)s
            GROUP BY 1
            ORDER BY event_count DESC, reason ASC
            """,
            params,
        )
        failed_reasons = tuple(
            ReasonBreakdown(
                reason=str(r["reason"]),
                step=None,
                event_count=int(r["event_count"]),
                user_count=int(r["user_count"]),
            )
            for r in await cur.fetchall()
        )

        # 1c. 注册漏斗同期用户的提交前放弃原因分布（前端上报，与主漏斗同用户集合/截止日）
        await cur.execute(
            """
            WITH reg_users AS (
                SELECT id
                FROM app.users
                WHERE created_at >= %(start_ts)s
                  AND created_at < %(end_exclusive_ts)s
                  AND (%(include_internal)s OR is_internal = FALSE)
                  AND (%(include_guests)s OR is_guest = FALSE)
            )
            SELECT
                COALESCE(NULLIF(e.properties->>'abandon_reason', ''), 'unspecified') AS reason,
                NULLIF(e.properties->>'step', '') AS step,
                COUNT(*) AS event_count,
                COUNT(DISTINCT e.user_id) AS user_count
            FROM app.product_events e
            JOIN reg_users r ON r.id = e.user_id
            WHERE e.source = 'client'
              AND e.event_name = 'diagnosis.submit_abandoned'
              AND e.occurred_at < %(as_of_exclusive_ts)s
            GROUP BY 1, 2
            ORDER BY event_count DESC, reason ASC, step ASC NULLS LAST
            """,
            params,
        )
        abandoned_reasons = tuple(
            ReasonBreakdown(
                reason=str(r["reason"]),
                step=str(r["step"]) if r["step"] is not None else None,
                event_count=int(r["event_count"]),
                user_count=int(r["user_count"]),
            )
            for r in await cur.fetchall()
        )

        # 2. 核心动作频次（区分带 user_id 动作与匿名分享访问）
        await cur.execute(
            """
            SELECT
                e.event_name,
                COUNT(*) AS event_count,
                COUNT(DISTINCT e.user_id) AS user_count
            FROM app.product_events e
            LEFT JOIN app.users u ON u.id = e.user_id
            LEFT JOIN diag.portfolio_snapshot s
              ON e.event_name = 'diagnosis.share_viewed'
             AND s.snapshot_id = e.snapshot_id
            LEFT JOIN app.users share_owner
              ON share_owner.id = s.user_id
            WHERE e.occurred_at >= %(start_ts)s
              AND e.occurred_at < %(end_exclusive_ts)s
              AND e.event_name IN (
                  'diagnosis.snapshot_created',
                  'diagnosis.snapshot_failed',
                  'diagnosis.snapshot_recomputed',
                  'diagnosis.report_viewed',
                  'diagnosis.share_created',
                  'diagnosis.share_revoked',
                  'diagnosis.share_viewed',
                  'diagnosis.result_exported'
              )
              AND (
                  (
                      e.event_name = 'diagnosis.share_viewed'
                      AND (%(include_internal)s OR COALESCE(share_owner.is_internal, FALSE) = FALSE)
                      AND (%(include_guests)s OR COALESCE(share_owner.is_guest, FALSE) = FALSE)
                  )
                  OR (
                      e.event_name <> 'diagnosis.share_viewed'
                      AND (%(include_internal)s OR u.is_internal = FALSE)
                      AND (%(include_guests)s OR u.is_guest = FALSE)
                  )
              )
            GROUP BY e.event_name
            """,
            params,
        )
        counts_by_name = {
            str(r["event_name"]): (int(r["event_count"]), int(r["user_count"]))
            for r in await cur.fetchall()
        }
        ordered_actions = (
            "diagnosis.snapshot_created",
            "diagnosis.snapshot_failed",
            "diagnosis.snapshot_recomputed",
            "diagnosis.report_viewed",
            "diagnosis.share_created",
            "diagnosis.share_revoked",
            "diagnosis.share_viewed",
            "diagnosis.result_exported",
        )
        action_counts = tuple(
            ActionCountItem(
                event_name=name,
                event_count=counts_by_name.get(name, (0, 0))[0],
                user_count=counts_by_name.get(name, (0, 0))[1],
            )
            for name in ordered_actions
        )

        # 3. 14 / 28 日累计窗口留存队列（D0 = 全历史首次成功诊断自然日）
        await cur.execute(
            """
            WITH eligible_users AS (
                SELECT id
                FROM app.users
                WHERE (%(include_internal)s OR is_internal = FALSE)
                  AND (%(include_guests)s OR is_guest = FALSE)
            ),
            user_d0 AS (
                SELECT
                    e.user_id,
                    MIN((e.occurred_at AT TIME ZONE 'Asia/Shanghai')::date) AS d0
                FROM app.product_events e
                JOIN eligible_users u ON u.id = e.user_id
                WHERE e.source = 'server'
                  AND e.event_name = 'diagnosis.snapshot_created'
                  AND e.occurred_at < %(as_of_exclusive_ts)s
                GROUP BY e.user_id
            ),
            cohort_users AS (
                SELECT
                    user_id,
                    d0,
                    CASE
                        WHEN %(cohort_by)s = 'week'
                        THEN date_trunc('week', d0::timestamp)::date
                        ELSE d0
                    END AS cohort_bucket,
                    (d0 + 14 <= %(as_of_date)s) AS mature_14,
                    (d0 + 28 <= %(as_of_date)s) AS mature_28
                FROM user_d0
                WHERE d0 >= %(start_date)s
                  AND d0 <= %(end_date)s
            ),
            followup_events AS (
                SELECT
                    e.user_id,
                    e.event_name,
                    (e.occurred_at AT TIME ZONE 'Asia/Shanghai')::date AS event_day
                FROM app.product_events e
                JOIN cohort_users c ON c.user_id = e.user_id
                WHERE e.source = 'server'
                  AND e.event_name = ANY(%(broad_events)s)
                  AND e.occurred_at < %(as_of_exclusive_ts)s
            ),
            user_flags AS (
                SELECT
                    c.user_id,
                    c.cohort_bucket,
                    c.mature_14,
                    c.mature_28,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 14
                        AND f.event_name = ANY(%(broad_events)s)
                    ) AS broad_14,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 14
                        AND f.event_name = ANY(%(deep_events)s)
                    ) AS deep_14,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 14
                        AND f.event_name = 'diagnosis.snapshot_created'
                    ) AS resubmit_14,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 28
                        AND f.event_name = ANY(%(broad_events)s)
                    ) AS broad_28,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 28
                        AND f.event_name = ANY(%(deep_events)s)
                    ) AS deep_28,
                    BOOL_OR(
                        f.event_day BETWEEN c.d0 + 1 AND c.d0 + 28
                        AND f.event_name = 'diagnosis.snapshot_created'
                    ) AS resubmit_28
                FROM cohort_users c
                LEFT JOIN followup_events f
                  ON f.user_id = c.user_id
                 AND f.event_day >= c.d0 + 1
                 AND f.event_day <= c.d0 + 28
                GROUP BY c.user_id, c.cohort_bucket, c.mature_14, c.mature_28
            )
            SELECT
                cohort_bucket,
                COUNT(*) AS cohort_users,
                COUNT(*) FILTER (WHERE mature_14) AS denom_14,
                COUNT(*) FILTER (WHERE NOT mature_14) AS immature_14,
                COUNT(*) FILTER (WHERE mature_14 AND COALESCE(broad_14, FALSE)) AS broad_14,
                COUNT(*) FILTER (WHERE mature_14 AND COALESCE(deep_14, FALSE)) AS deep_14,
                COUNT(*) FILTER (WHERE mature_14 AND COALESCE(resubmit_14, FALSE)) AS resubmit_14,
                COUNT(*) FILTER (WHERE mature_28) AS denom_28,
                COUNT(*) FILTER (WHERE NOT mature_28) AS immature_28,
                COUNT(*) FILTER (WHERE mature_28 AND COALESCE(broad_28, FALSE)) AS broad_28,
                COUNT(*) FILTER (WHERE mature_28 AND COALESCE(deep_28, FALSE)) AS deep_28,
                COUNT(*) FILTER (WHERE mature_28 AND COALESCE(resubmit_28, FALSE)) AS resubmit_28
            FROM user_flags
            GROUP BY cohort_bucket
            ORDER BY cohort_bucket ASC
            """,
            {
                **params,
                "broad_events": list(_BROAD_REVISIT_EVENTS),
                "deep_events": list(_DEEP_REUSE_EVENTS),
            },
        )
        cohort_rows_raw = list(await cur.fetchall())

    cohorts = tuple(
        _build_retention_row(r["cohort_bucket"].isoformat(), r) for r in cohort_rows_raw
    )
    overall_totals = {
        key: sum(int(r[key]) for r in cohort_rows_raw)
        for key in (
            "cohort_users",
            "denom_14",
            "immature_14",
            "broad_14",
            "deep_14",
            "resubmit_14",
            "denom_28",
            "immature_28",
            "broad_28",
            "deep_28",
            "resubmit_28",
        )
    }
    overall = _build_retention_row("overall", overall_totals)

    funnel = RegistrationFunnel(
        registered_users=reg_cnt,
        entry_viewed_users=int(funnel_row["entry_viewed_users"]),
        input_started_users=int(funnel_row["input_started_users"]),
        first_diagnosis_succeeded_users=first_diag_cnt,
        conversion_rate=(first_diag_cnt / reg_cnt) if reg_cnt > 0 else None,
        snapshot_failed_reasons=failed_reasons,
        submit_abandoned_reasons=abandoned_reasons,
    )

    return TelemetryReport(
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        as_of_date=resolved_as_of.isoformat(),
        timezone="Asia/Shanghai",
        cohort_by=cohort_by,
        include_internal=include_internal,
        excluded_internal_users=int(excluded["excluded_internal"]),
        include_guests=include_guests,
        excluded_guest_users=int(excluded["excluded_guests"]),
        registration_funnel=funnel,
        action_counts=action_counts,
        retention_overall=overall,
        retention_cohorts=cohorts,
    )


async def open_cli_connection(postgres: PostgresConfig) -> DictConnection:
    """为 CLI 打开单条 PostgreSQL 异步连接，保持与 API 池一致的时区与行工厂。"""
    conn = cast(
        DictConnection,
        await psycopg.AsyncConnection.connect(
            make_pg_dsn(postgres),
            row_factory=cast(Any, dict_row),
        ),
    )
    await conn.execute("SET timezone = 'Asia/Shanghai'")
    await conn.commit()
    return conn
