"""T10 外测埋点与队列统计隔离 PG 真库集成测试。

默认跳过，启用方式::

    GETRICH_TEST_PG=1 uv run pytest packages/gr-api/tests/test_telemetry_pg_integration.py -v

每次运行创建独立随机库并应用全部 PG 迁移（含 069），结束自动强制删库，
绝不改动本机 ``getrich`` / ``getrich_v1`` 工作库。
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi.testclient import TestClient
from gr_api.config import load_api_settings
from gr_api.main import create_app
from gr_api.services import diagnosis as diag_svc
from gr_api.services.telemetry import (
    build_telemetry_report,
    list_internal_users,
    open_cli_connection,
    set_user_internal,
)
from gr_data.config import PostgresConfig, load_postgres, make_pg_dsn
from gr_data.db import pg_pool
from gr_db import POSTGRES_DDL_DIR, migrate_postgres
from gr_tools.config import Environment, load_environment
from psycopg import errors, sql
from psycopg.rows import dict_row


if TYPE_CHECKING:
    from collections.abc import Iterator

    from gr_data.db import DictConnection


SH = ZoneInfo("Asia/Shanghai")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("GETRICH_TEST_PG") != "1",
        reason="requires real PostgreSQL; set GETRICH_TEST_PG=1 to enable",
    ),
]


@pytest.fixture
def isolated_pg() -> Iterator[PostgresConfig]:
    """创建一次性随机隔离库并执行全量 PG 迁移（含 069），退出时彻底清理。"""
    base_cfg = load_postgres(load_environment())
    db_name = f"getrich_telemetry_test_{uuid4().hex}"
    admin_dsn = make_pg_dsn(base_cfg)
    ident = sql.Identifier(db_name)
    try:
        admin = psycopg.connect(admin_dsn, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PG for isolated telemetry tests", pytrace=False)

    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        try:
            with psycopg.connect(admin_dsn, dbname=db_name) as sync_conn:
                migrate_postgres(sync_conn, directory=POSTGRES_DDL_DIR)
                # 验证 066 幂等性：重复直接执行 066 不应报错
                ddl_066 = (POSTGRES_DDL_DIR / "066_telemetry_events.sql").read_text(
                    encoding="utf-8"
                )
                sync_conn.execute(cast(Any, ddl_066))
                sync_conn.commit()
            yield replace(base_cfg, database=db_name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))


async def _insert_user(
    conn: DictConnection,
    *,
    email: str,
    created_at: datetime,
    is_internal: bool = False,
    is_guest: bool = False,
) -> UUID:
    uid = uuid4()
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.users (
                id, email, password, name, is_active, is_internal, is_guest, created_at
            )
            VALUES (%s, %s, 'x', %s, TRUE, %s, %s, %s)
            """,
            (uid, email, email.split("@")[0], is_internal, is_guest, created_at),
        )
    return uid


async def _insert_snapshot(conn: DictConnection, user_id: UUID) -> UUID:
    snapshot_id = uuid4()
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO diag.portfolio_snapshot (
                snapshot_id, user_id, request_hash, resolved_intent,
                resolved_as_of_date, resolved_spec_version, requested_payload,
                data_fingerprint, resolved_options
            )
            VALUES (
                %s, %s, %s, 'single_portfolio', DATE '2026-11-01',
                (SELECT spec_version FROM diag.spec_version WHERE is_active LIMIT 1),
                '{}'::jsonb,
                (
                    SELECT data_version_id
                    FROM diag.data_version
                    ORDER BY snapshot_at DESC
                    LIMIT 1
                ),
                '{}'::jsonb
            )
            """,
            (snapshot_id, user_id, f"hash-{snapshot_id.hex}"),
        )
    return snapshot_id


async def _insert_event(
    conn: DictConnection,
    *,
    event_name: str,
    source: str,
    user_id: UUID | None,
    occurred_at: datetime,
    snapshot_id: UUID | None = None,
    properties: dict | None = None,
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.product_events (
                event_name, source, user_id, snapshot_id, properties, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                event_name,
                source,
                user_id,
                snapshot_id,
                json.dumps(properties or {}),
                occurred_at,
            ),
        )


@pytest.mark.anyio
async def test_066_constraints_and_internal_user_management(isolated_pg: PostgresConfig) -> None:
    conn = await open_cli_connection(isolated_pg)
    try:
        # 1. demo@getrich.io 默认标记为内部账号
        internals = await list_internal_users(conn)
        assert [u.email for u in internals] == ["demo@getrich.io"]

        # 2. 新建普通用户并测试 CHECK 约束
        uid = await _insert_user(
            conn,
            email="qa@example.com",
            created_at=datetime(2026, 11, 1, 10, 0, tzinfo=SH),
        )
        await conn.commit()

        # 2a. 禁止 client 写服务端事件
        with pytest.raises(errors.CheckViolation):
            async with conn.transaction():
                await _insert_event(
                    conn,
                    event_name="diagnosis.snapshot_created",
                    source="client",
                    user_id=uid,
                    occurred_at=datetime(2026, 11, 1, 10, 5, tzinfo=SH),
                )

        # 2b. 禁止 diagnosis.share_viewed 带非空 user_id
        with pytest.raises(errors.CheckViolation):
            async with conn.transaction():
                await _insert_event(
                    conn,
                    event_name="diagnosis.share_viewed",
                    source="server",
                    user_id=uid,
                    occurred_at=datetime(2026, 11, 1, 10, 5, tzinfo=SH),
                )

        # 2c. 禁止其他事件缺 user_id
        with pytest.raises(errors.CheckViolation):
            async with conn.transaction():
                await _insert_event(
                    conn,
                    event_name="diagnosis.report_viewed",
                    source="server",
                    user_id=None,
                    occurred_at=datetime(2026, 11, 1, 10, 5, tzinfo=SH),
                )

        # 3. 标记 / 取消标记内部账号
        marked = await set_user_internal(conn, email="  QA@EXAMPLE.COM ", is_internal=True)
        assert marked.is_internal is True
        assert {u.email for u in await list_internal_users(conn)} == {
            "demo@getrich.io",
            "qa@example.com",
        }

        unmarked = await set_user_internal(conn, user_id=uid, is_internal=False)
        assert unmarked.is_internal is False
        assert [u.email for u in await list_internal_users(conn)] == ["demo@getrich.io"]
    finally:
        await conn.close()


@pytest.mark.anyio
async def test_telemetry_report_funnel_and_three_retention_metrics(
    isolated_pg: PostgresConfig,
) -> None:
    """精确验收注册漏斗、动作频次与 14/28 日三种留存口径及边界条件。"""
    conn = await open_cli_connection(isolated_pg)
    try:
        as_of = date(2026, 12, 1)

        # 0. 空表/零分母查询边界（除零保护，rate 与 conversion_rate 返回 None）
        empty_report = await build_telemetry_report(
            conn,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            as_of_date=as_of,
            cohort_by="day",
            include_internal=False,
        )
        assert empty_report.registration_funnel.registered_users == 0
        assert empty_report.registration_funnel.conversion_rate is None
        assert empty_report.retention_overall.cohort_users == 0
        assert empty_report.retention_overall.d14.broad_revisit.rate is None
        assert empty_report.retention_overall.d28.resubmit.rate is None

        # --- D0 = 2026-11-01（满 14 天且满 28 天：11-01+28=11-29 <= 12-01）---
        # U1: D+5 再次新建诊断 -> 命中 14/28 广义、深度、再提
        u1 = await _insert_user(
            conn, email="u1@ext.test", created_at=datetime(2026, 11, 1, 9, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.entry_viewed",
            source="client",
            user_id=u1,
            occurred_at=datetime(2026, 11, 1, 9, 1, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.input_started",
            source="client",
            user_id=u1,
            occurred_at=datetime(2026, 11, 1, 9, 2, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u1,
            occurred_at=datetime(2026, 11, 1, 9, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u1,
            occurred_at=datetime(2026, 11, 6, 10, 0, tzinfo=SH),
        )

        # U2: D+10 重算（无再次新建）-> 命中 14/28 广义、深度；不命中再提
        u2 = await _insert_user(
            conn, email="u2@ext.test", created_at=datetime(2026, 11, 1, 10, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u2,
            occurred_at=datetime(2026, 11, 1, 10, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_recomputed",
            source="server",
            user_id=u2,
            occurred_at=datetime(2026, 11, 11, 10, 0, tzinfo=SH),
        )

        # U3: 跨 UTC 日边界（00:30+08:00 = UTC 前一日 16:30）建 D0=11-01，
        # D+14 晚 23:30+08:00 主动回看报告 -> 仅命中 14/28 广义；不命中深度、再提
        u3 = await _insert_user(
            conn, email="u3@ext.test", created_at=datetime(2026, 11, 1, 0, 15, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u3,
            occurred_at=datetime(2026, 11, 1, 0, 30, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.report_viewed",
            source="server",
            user_id=u3,
            occurred_at=datetime(2026, 11, 15, 23, 30, tzinfo=SH),
        )

        # U3b: D0=11-01，仅在 D+6 主动创建分享 -> 单独命中 14/28 广义；不命中深度、再提
        u3b = await _insert_user(
            conn, email="u3b@ext.test", created_at=datetime(2026, 11, 1, 11, 30, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u3b,
            occurred_at=datetime(2026, 11, 1, 11, 35, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.share_created",
            source="server",
            user_id=u3b,
            occurred_at=datetime(2026, 11, 7, 10, 0, tzinfo=SH),
        )

        # U4: D+0 当天再提交（不算复访）+ D+20 再提交 -> 14 日全不命中，28 日广义/深度/再提全命中
        u4 = await _insert_user(
            conn, email="u4@ext.test", created_at=datetime(2026, 11, 1, 12, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u4,
            occurred_at=datetime(2026, 11, 1, 12, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u4,
            occurred_at=datetime(2026, 11, 1, 20, 0, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u4,
            occurred_at=datetime(2026, 11, 21, 9, 0, tzinfo=SH),
        )

        # U5: D0=11-01，仅有人在 D+3 匿名访问其分享链接 -> 绝不能算分享者复访！
        u5 = await _insert_user(
            conn, email="u5@ext.test", created_at=datetime(2026, 11, 1, 13, 0, tzinfo=SH)
        )
        u5_snap = uuid4()
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u5,
            snapshot_id=u5_snap,
            occurred_at=datetime(2026, 11, 1, 13, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.share_viewed",
            source="server",
            user_id=None,
            snapshot_id=u5_snap,
            occurred_at=datetime(2026, 11, 4, 15, 0, tzinfo=SH),
        )

        # --- D0 = 2026-11-15（满 14 天：11-29<=12-01；未满 28 天：12-13>12-01）---
        # U6: D+3 再提交 -> 进 14 日分母和分子，进 28 日未满窗（不进 28 日分母）
        u6 = await _insert_user(
            conn, email="u6@ext.test", created_at=datetime(2026, 11, 15, 10, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u6,
            occurred_at=datetime(2026, 11, 15, 10, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u6,
            occurred_at=datetime(2026, 11, 18, 10, 0, tzinfo=SH),
        )

        # --- D0 = 2026-11-25（14/28 均未满窗）---
        # U7: 即便 D+2 再提交，也只能计入 14/28 日 immature_users，不能进分母或分子
        u7 = await _insert_user(
            conn, email="u7@ext.test", created_at=datetime(2026, 11, 25, 10, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u7,
            occurred_at=datetime(2026, 11, 25, 10, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u7,
            occurred_at=datetime(2026, 11, 27, 10, 0, tzinfo=SH),
        )

        # --- 老用户：真实 D0 = 2026-10-20，11-02 再次提交 -> 绝不能被误算为 11 月新入组 D0 ---
        u_prior = await _insert_user(
            conn, email="prior@ext.test", created_at=datetime(2026, 10, 20, 9, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u_prior,
            occurred_at=datetime(2026, 10, 20, 9, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u_prior,
            occurred_at=datetime(2026, 11, 2, 9, 5, tzinfo=SH),
        )

        # --- 注册但未成功诊断的流失用户 ---
        u_drop = await _insert_user(
            conn, email="drop@ext.test", created_at=datetime(2026, 11, 10, 10, 0, tzinfo=SH)
        )
        await _insert_event(
            conn,
            event_name="diagnosis.entry_viewed",
            source="client",
            user_id=u_drop,
            occurred_at=datetime(2026, 11, 10, 10, 1, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.input_started",
            source="client",
            user_id=u_drop,
            occurred_at=datetime(2026, 11, 10, 10, 2, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_failed",
            source="server",
            user_id=u_drop,
            occurred_at=datetime(2026, 11, 10, 10, 3, tzinfo=SH),
            properties={"error_code": "validation_error", "http_status": 422},
        )
        await _insert_event(
            conn,
            event_name="diagnosis.submit_abandoned",
            source="client",
            user_id=u_drop,
            occurred_at=datetime(2026, 11, 10, 10, 4, tzinfo=SH),
            properties={"step": "weights", "abandon_reason": "weight_error"},
        )

        # --- 内部测试账号（默认排除，含其快照的匿名分享浏览）---
        u_int = await _insert_user(
            conn,
            email="dev@getrich.io",
            created_at=datetime(2026, 11, 1, 8, 0, tzinfo=SH),
            is_internal=True,
        )
        int_snap = await _insert_snapshot(conn, u_int)
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u_int,
            snapshot_id=int_snap,
            occurred_at=datetime(2026, 11, 1, 8, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u_int,
            occurred_at=datetime(2026, 11, 3, 8, 5, tzinfo=SH),
        )
        await _insert_event(
            conn,
            event_name="diagnosis.share_viewed",
            source="server",
            user_id=None,
            snapshot_id=int_snap,
            occurred_at=datetime(2026, 11, 4, 9, 0, tzinfo=SH),
        )

        # --- 未来事件（occurred_at = as_of + 1 00:30+08）不得泄漏进 as_of 报告 ---
        await _insert_event(
            conn,
            event_name="diagnosis.snapshot_created",
            source="server",
            user_id=u_drop,
            occurred_at=datetime(2026, 12, 2, 0, 30, tzinfo=SH),
        )
        await conn.commit()

        report = await build_telemetry_report(
            conn,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            as_of_date=as_of,
            cohort_by="day",
            include_internal=False,
        )

        # 排除 demo@getrich.io + dev@getrich.io 共 2 个内部账号
        assert report.excluded_internal_users == 2

        # 独立漏斗：11 月注册外部用户 = U1..U7 + U3b + u_drop = 9 人（u_drop 12-02 未来事件不计入）
        f = report.registration_funnel
        assert f.registered_users == 9
        assert f.entry_viewed_users == 2
        assert f.input_started_users == 2
        assert f.first_diagnosis_succeeded_users == 8
        assert f.conversion_rate == pytest.approx(8 / 9)
        assert f.snapshot_failed_reasons[0].reason == "validation_error"
        assert f.submit_abandoned_reasons[0].reason == "weight_error"
        assert f.submit_abandoned_reasons[0].step == "weights"

        # 内部账号快照的匿名分享浏览在默认口径下被排除，仅保留 U5 的 1 次
        action_map = {item.event_name: item.event_count for item in report.action_counts}
        assert action_map["diagnosis.share_viewed"] == 1

        # 队列入组总人数：U1..U7 + U3b = 8 人（u_prior D0=10-20 排除，u_int 内部排除，u_drop 排除）
        ov = report.retention_overall
        assert ov.cohort_users == 8

        # 14 日窗口：满窗分母 = U1..U6 + U3b = 7 人；未满窗 = U7 = 1 人
        # - 广义复访：U1, U2, U3, U3b, U6 = 5/7
        # - 深度复用：U1, U2, U6 = 3/7
        # - 再次提交：U1, U6 = 2/7
        assert ov.d14.broad_revisit.denominator == 7
        assert ov.d14.broad_revisit.immature_users == 1
        assert ov.d14.broad_revisit.retained_users == 5
        assert ov.d14.deep_reuse.retained_users == 3
        assert ov.d14.resubmit.retained_users == 2

        # 28 日窗口：满窗分母 = U1..U5 + U3b = 6 人；未满窗 = U6, U7 = 2 人
        # - 广义复访：U1, U2, U3, U3b, U4 = 5/6（U5 仅匿名分享访问，绝不计入！）
        # - 深度复用：U1, U2, U4 = 3/6
        # - 再次提交：U1, U4 = 2/6
        assert ov.d28.broad_revisit.denominator == 6
        assert ov.d28.broad_revisit.immature_users == 2
        assert ov.d28.broad_revisit.retained_users == 5
        assert ov.d28.deep_reuse.retained_users == 3
        assert ov.d28.resubmit.retained_users == 2

        # include_internal=True 时把 u_int 及其匿名分享浏览纳入，且 excluded_internal_users 归 0
        report_with_internal = await build_telemetry_report(
            conn,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            as_of_date=as_of,
            cohort_by="week",
            include_internal=True,
        )
        assert report_with_internal.excluded_internal_users == 0
        assert report_with_internal.retention_overall.cohort_users == 9
        assert report_with_internal.retention_overall.d14.resubmit.denominator == 8
        assert report_with_internal.retention_overall.d14.resubmit.retained_users == 3
        action_map_all = {
            item.event_name: item.event_count for item in report_with_internal.action_counts
        }
        assert action_map_all["diagnosis.share_viewed"] == 2
    finally:
        await conn.close()


def test_single_slot_pool_end_to_end_background_telemetry(
    isolated_pg: PostgresConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """单槽连接池（max_size=1）含 consistent_read 下验证全链路零死锁并真实落表。"""
    single_slot_pg = replace(isolated_pg, min_size=1, max_size=1)
    env = Environment(
        tmp_path,
        {
            "APP_ENV": "staging",
            "JWT_SECRET": "pg-single-slot-telemetry-secret",
            "WEB_CORS_ORIGINS": "https://app.example.com",
            "GETRICH_V1_DIAGNOSIS_ONLY": "true",
            "GETRICH_DIAG_PUBLICATIONS_ENABLED": "true",
            "PG_HOST": single_slot_pg.host,
            "PG_PORT": str(single_slot_pg.port),
            "PG_USER": single_slot_pg.user,
            "PG_PASSWORD": single_slot_pg.password,
            "PG_DB": single_slot_pg.database,
            "PG_POOL_MIN": "1",
            "PG_POOL_MAX": "1",
        },
    )
    settings = load_api_settings(env)
    app = create_app(settings)

    snap_id = uuid4()
    fake_shared_report = {
        "snapshot_id": str(snap_id),
        "run_status": "succeeded",
        "report_mode": "standard",
        "sections": [],
        "disclosures": [],
    }
    monkeypatch.setattr(diag_svc, "get_shared_report", AsyncMock(return_value=fake_shared_report))

    with TestClient(app) as client:
        assert pg_pool._pool is not None and pg_pool._pool.max_size == 1

        # 1. 注册 -> 触发后台写入 auth.register
        reg = client.post(
            "/v1/auth/register",
            json={
                "email": "single-slot@ext.test",
                "password": "password-1234",
                "name": "单槽测试",
            },
        )
        assert reg.status_code == 200
        token = reg.json()["data"]["access_token"]
        uid = reg.json()["data"]["user"]["id"]

        # 2. 登录 -> 触发后台写入 auth.login
        logged = client.post(
            "/v1/auth/login",
            json={"email": "single-slot@ext.test", "password": "password-1234"},
        )
        assert logged.status_code == 200

        # 3. 前端埋点上报 -> 写入 client 事件（先过单槽 require_diagnosis_user，再过 get_db）
        ing = client.post(
            "/v1/telemetry/events",
            json={
                "events": [
                    {
                        "event_name": "diagnosis.entry_viewed",
                        "session_id": "sess-single-1",
                        "properties": {"entry_source": "home"},
                    },
                    {
                        "event_name": "diagnosis.submit_abandoned",
                        "session_id": "sess-single-1",
                        "properties": {"step": "input", "abandon_reason": "too_complex"},
                    },
                ]
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert ing.status_code == 202
        assert ing.json()["data"] == {"accepted": 2}

        # 4. 匿名访问分享页（经 consistent_read 共享锁）-> 写 share_viewed 且 user_id IS NULL
        shared = client.get("/v1/diagnosis/share/fake-token/report")
        assert shared.status_code == 200

        # 5. DiagnosisRoute 校验错误路径（经 consistent_read 排他锁释放后）-> 写入 snapshot_failed
        bad_snap = client.post(
            "/v1/diagnosis/snapshots",
            json={"plans": []},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert bad_snap.status_code == 422

    # 用直连检查全部 6 条事件是否真实、准确落入 app.product_events
    with psycopg.connect(
        make_pg_dsn(single_slot_pg), row_factory=cast(Any, dict_row)
    ) as check_conn:
        rows = cast(
            list[dict[str, Any]],
            check_conn.execute(
                """
                SELECT event_name, source, user_id, snapshot_id, properties
                FROM app.product_events
                ORDER BY id ASC
                """
            ).fetchall(),
        )

    names = [(r["event_name"], r["source"]) for r in rows]
    assert names == [
        ("auth.register", "server"),
        ("auth.login", "server"),
        ("diagnosis.entry_viewed", "client"),
        ("diagnosis.submit_abandoned", "client"),
        ("diagnosis.share_viewed", "server"),
        ("diagnosis.snapshot_failed", "server"),
    ]
    assert str(rows[0]["user_id"]) == uid
    assert rows[4]["user_id"] is None
    assert rows[4]["snapshot_id"] == snap_id
    assert rows[5]["properties"]["error_code"] == "validation_error"
    # 确认全局连接池在 TestClient 退出后已干净关闭
    assert pg_pool._pool is None


@pytest.mark.anyio
async def test_internal_and_guest_filter_matrix(isolated_pg: PostgresConfig) -> None:
    """四类账号各有独立原因和不同分享次数，避免相同人数掩盖错选账号。"""
    async with await open_cli_connection(isolated_pg) as conn:
        # 将迁移内置账号移出样本日期和内部账号计数，仅影响本用例的隔离库。
        await conn.execute(
            """UPDATE app.users SET is_internal = FALSE, created_at = '2026-10-01 00:00:00+08'
               WHERE email = 'demo@getrich.io'"""
        )
        day_zero = datetime(2026, 11, 1, 9, tzinfo=SH)
        day_one = datetime(2026, 11, 2, 9, tzinfo=SH)
        accounts = [
            ("regular", False, False),
            ("internal", True, False),
            ("guest", False, True),
            ("both", True, True),
        ]
        for count, (label, internal, guest) in enumerate(accounts, start=1):
            uid = await _insert_user(
                conn,
                email=f"{label}@example.org",
                created_at=day_zero,
                is_internal=internal,
                is_guest=guest,
            )
            snapshot_id = await _insert_snapshot(conn, uid)
            for event, source, properties in (
                ("entry_viewed", "client", {}),
                ("input_started", "client", {}),
                ("submit_abandoned", "client", {"abandon_reason": label}),
                ("snapshot_failed", "server", {"error_code": label}),
                ("snapshot_created", "server", {}),
            ):
                await _insert_event(
                    conn,
                    event_name=f"diagnosis.{event}",
                    source=source,
                    user_id=uid,
                    occurred_at=day_zero,
                    properties=properties,
                )
            for _ in range(count):
                await _insert_event(
                    conn,
                    event_name="diagnosis.share_viewed",
                    source="server",
                    user_id=None,
                    occurred_at=day_one,
                    snapshot_id=snapshot_id,
                )
        # 快照归属缺失时仍统计匿名动作。
        await _insert_event(
            conn,
            event_name="diagnosis.share_viewed",
            source="server",
            user_id=None,
            occurred_at=day_one,
            snapshot_id=uuid4(),
        )

        for internal, guests, labels, excluded_internal, excluded_guests, shares in (
            (False, False, {"regular"}, 2, 1, 2),
            (False, True, {"regular", "guest"}, 2, 0, 5),
            (True, False, {"regular", "internal"}, 0, 2, 4),
            (True, True, {"regular", "internal", "guest", "both"}, 0, 0, 11),
        ):
            report = await build_telemetry_report(
                conn,
                start_date=day_zero.date(),
                end_date=date(2026, 11, 30),
                as_of_date=date(2026, 12, 1),
                include_internal=internal,
                include_guests=guests,
            )
            assert report.include_internal is internal
            assert report.include_guests is guests
            assert report.excluded_internal_users == excluded_internal
            assert report.excluded_guest_users == excluded_guests
            funnel = report.registration_funnel
            assert funnel.registered_users == len(labels)
            assert funnel.entry_viewed_users == funnel.input_started_users == len(labels)
            assert funnel.first_diagnosis_succeeded_users == len(labels)
            assert {r.reason for r in funnel.snapshot_failed_reasons} == labels
            assert {r.reason for r in funnel.submit_abandoned_reasons} == labels
            actions = {a.event_name: a for a in report.action_counts}
            assert actions["diagnosis.snapshot_created"].event_count == len(labels)
            assert actions["diagnosis.share_viewed"].event_count == shares
            assert actions["diagnosis.share_viewed"].user_count == 0
            overall = report.retention_overall
            assert overall.cohort_users == len(labels)
            for window in (overall.d14, overall.d28):
                assert window.broad_revisit.denominator == len(labels)
                assert window.broad_revisit.retained_users == 0
