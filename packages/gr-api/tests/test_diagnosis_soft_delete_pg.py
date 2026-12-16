"""P1-2 持仓诊断快照软删除隔离 PG 18 真库与并发锁竞争回归测试。

默认跳过，启用方式::

    GETRICH_TEST_PG=1 uv run pytest packages/gr-api/tests/test_diagnosis_soft_delete_pg.py -v

每次运行创建独立随机库并应用全部 PG 迁移（含 067），结束自动强制删库，
绝不改动本机 ``getrich`` / ``getrich_v1`` 工作库。
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi.testclient import TestClient
from gr_api.auth import create_token
from gr_api.config import load_api_settings
from gr_api.errors import Conflict, Forbidden, NotFound
from gr_api.main import create_app
from gr_api.pagination import make_page_params
from gr_api.schemas.diagnosis import RecomputeRequest
from gr_api.services import diagnosis as diag_svc, diagnosis_publication as diag_pub
from gr_api.services.telemetry import build_telemetry_report, open_cli_connection
from gr_data.config import PostgresConfig, load_postgres, make_pg_dsn
from gr_db import POSTGRES_DDL_DIR, migrate_postgres
from gr_tools.config import Environment, load_environment
from psycopg import IsolationLevel, sql
from psycopg.pq import TransactionStatus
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
    """创建一次性随机隔离库并应用全量 PG 迁移（含 067），退出自动删库。"""
    base_cfg = load_postgres(load_environment())
    db_name = f"getrich_soft_delete_{uuid4().hex}"
    admin_dsn = make_pg_dsn(base_cfg)
    ident = sql.Identifier(db_name)
    try:
        admin = psycopg.connect(admin_dsn, dbname="postgres", autocommit=True)
    except psycopg.OperationalError:
        pytest.fail("unable to connect to PG for isolated soft-delete tests", pytrace=False)

    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        try:
            with psycopg.connect(admin_dsn, dbname=db_name) as sync_conn:
                migrate_postgres(sync_conn, directory=POSTGRES_DDL_DIR)
                # 验证 067 幂等性：重复执行不报错
                ddl_067 = (POSTGRES_DDL_DIR / "067_diag_snapshot_soft_delete.sql").read_text(
                    encoding="utf-8"
                )
                sync_conn.execute(cast(Any, ddl_067))
                sync_conn.commit()
            yield replace(base_cfg, database=db_name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))


def _minimal_frozen_result(
    *,
    snapshot_id: UUID,
    spec_version: str,
    data_fingerprint: str,
    base_snapshot_id: UUID | None = None,
) -> dict[str, Any]:
    """构造满足 DiagnosisResult 契约的最小冻结终态 JSON，避免依赖全市场行情入库。"""
    unavail = {"status": "unavailable", "reason_code": "history_insufficient", "reason": "test"}
    return {
        "publication": None,
        "snapshot_id": str(snapshot_id),
        "schema_version": "diagnosis.v1",
        "spec_version": spec_version,
        "as_of_date": "2026-12-15",
        "data_fingerprint": data_fingerprint,
        "data_snapshot_at": "2026-12-15T18:00:00Z",
        "resolved_intent": "single_portfolio",
        "report_mode": "standard",
        "requested_cov_methods": ["historical"],
        "options": {
            "industry_scheme": "sw2021",
            "industry_scheme_version": "2021",
            "benchmark_instrument_id": None,
            "benchmark_version": None,
            "correlation_window": {"start": "2025-12-15", "end": "2026-12-15"},
            "beta_window": {"start": "2025-12-15", "end": "2026-12-15"},
            "replay_start": None,
            "stats_window": None,
        },
        "base_snapshot_id": str(base_snapshot_id) if base_snapshot_id else None,
        "historical_result": False,
        "run_status": "succeeded",
        "plans": [
            {
                "plan_id": "p1",
                "label": "主组合",
                "run_status": "succeeded",
                "error": None,
                "input": {
                    "weight_mode": "user",
                    "input_weight": 1.0,
                    "resolved_weight": 1.0,
                    "unresolved_weight": 0.0,
                    "calculation_coverage_ratio": 1.0,
                    "normalized_within_resolved_subset": False,
                    "holdings": [
                        {
                            "input_index": 0,
                            "input_symbol": "600519.SH",
                            "input_weight": "1",
                            "normalized_symbol": "600519.SH",
                            "instrument_id": 1,
                            "name": "贵州茅台",
                            "status": "resolved",
                            "merged_into_input_index": None,
                        }
                    ],
                    "calculation_holdings": [
                        {
                            "instrument_id": 1,
                            "symbol": "600519.SH",
                            "name": "贵州茅台",
                            "input_share": 1.0,
                            "calculation_weight": 1.0,
                        }
                    ],
                },
                "cov": {"primary": "historical", "methods": {}},
                "section_a": unavail,
                "section_b": unavail,
                "section_c": unavail,
                "section_d": unavail,
                "stress_scenarios": unavail,
                "blindspots": unavail,
                "profile": unavail,
            }
        ],
        "comparison": unavail,
        "disclosures": ["测试快照，不构成投资建议。"],
        "data_quality": {
            "plans": [
                {
                    "plan_id": "p1",
                    "issues": [],
                    "coverage_summary": {},
                    "forced_disclosures": [],
                }
            ],
            "forced_disclosures": [],
        },
    }


async def _seed_user(
    conn: DictConnection, email: str, *, created_at: datetime | None = None
) -> UUID:
    uid = uuid4()
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.users (id, email, password, name, is_active, created_at)
            VALUES (%s, %s, 'x', %s, TRUE, COALESCE(%s, now()))
            """,
            (uid, email, email.split("@")[0], created_at),
        )
    return uid


async def _seed_snapshot(
    conn: DictConnection,
    *,
    user_id: UUID | None,
    idempotency_key: str | None = None,
    requested_payload: dict[str, Any] | None = None,
    base_snapshot_id: UUID | None = None,
) -> tuple[UUID, UUID]:
    """写入一条已固化终态的真实快照（含 portfolio_plan / diagnosis_run / snapshot_run）。"""
    async with conn.cursor() as cur:
        await cur.execute("SELECT spec_version FROM diag.spec_version WHERE is_active LIMIT 1")
        spec_row = await cur.fetchone()
        assert spec_row is not None
        spec_version = str(spec_row["spec_version"])

        await cur.execute(
            "SELECT data_version_id FROM diag.data_version ORDER BY snapshot_at DESC LIMIT 1"
        )
        dv_row = await cur.fetchone()
        assert dv_row is not None
        data_fingerprint = str(dv_row["data_version_id"])

        snap_id = uuid4()
        run_id = uuid4()
        scope = str(user_id) if user_id else "anonymous"
        key_hash = diag_svc._sha256(f"diagnosis.v1:{scope}:{idempotency_key or uuid4()}")
        payload_obj = requested_payload or {
            "plans": [{"plan_id": "p1", "holdings": [{"symbol": "600519.SH", "weight": "1"}]}]
        }
        frozen = _minimal_frozen_result(
            snapshot_id=snap_id,
            spec_version=spec_version,
            data_fingerprint=data_fingerprint,
            base_snapshot_id=base_snapshot_id,
        )

        await cur.execute(
            """
            INSERT INTO diag.portfolio_snapshot (
                snapshot_id, user_id, request_hash, idempotency_key,
                resolved_intent, resolved_as_of_date, resolved_spec_version,
                requested_payload, data_fingerprint, resolved_options,
                base_snapshot_id, status, result_payload
            )
            VALUES (
                %s, %s, %s, %s,
                'single_portfolio', DATE '2026-12-15', %s,
                %s::jsonb, %s, %s::jsonb,
                %s, 'succeeded', %s::jsonb
            )
            """,
            (
                snap_id,
                user_id,
                key_hash,
                idempotency_key,
                spec_version,
                json.dumps(payload_obj),
                data_fingerprint,
                json.dumps(frozen["options"]),
                base_snapshot_id,
                json.dumps(frozen),
            ),
        )
        await cur.execute(
            """
            INSERT INTO diag.portfolio_plan (
                snapshot_id, plan_index, plan_id, label, weight_mode,
                requested_holdings, resolved_holdings, input_context
            )
            VALUES (%s, 0, 'p1', '主组合', 'user', %s::jsonb, %s::jsonb, %s::jsonb)
            """,
            (
                snap_id,
                json.dumps([{"symbol": "600519.SH", "weight": "1"}]),
                json.dumps([{"instrument_id": 1, "weight_units": 1000000}]),
                json.dumps(frozen["plans"][0]["input"]),
            ),
        )
        await cur.execute(
            """
            INSERT INTO diag.diagnosis_run (
                run_id, calculation_hash, spec_version, data_fingerprint,
                status, payload, payload_schema_version, data_quality, computed_at
            )
            VALUES (%s, %s, %s, %s, 'succeeded', %s::jsonb, '7.6', '{}'::jsonb, now())
            """,
            (
                run_id,
                diag_svc._sha256(f"calc:{snap_id}"),
                spec_version,
                data_fingerprint,
                json.dumps(frozen["plans"][0]),
            ),
        )
        await cur.execute(
            """
            INSERT INTO diag.snapshot_run (snapshot_id, plan_index, run_id)
            VALUES (%s, 0, %s)
            """,
            (snap_id, run_id),
        )
    return snap_id, run_id


@pytest.mark.anyio
async def test_067_soft_delete_end_to_end_idempotency_and_derived(
    isolated_pg: PostgresConfig,
) -> None:
    """验收软删除、权限隔离、重复幂等、分享联动双校验、旧幂等键不复活与派生快照独立性。"""
    conn = await open_cli_connection(isolated_pg)
    try:
        # 确认 067 部分索引已落地
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT indexdef FROM pg_indexes
                WHERE schemaname = 'diag'
                  AND tablename = 'portfolio_snapshot'
                  AND indexname = 'idx_snapshot_user_active'
                """
            )
            idx = await cur.fetchone()
            assert idx is not None and "deleted_at IS NULL" in str(idx["indexdef"])

        owner = await _seed_user(conn, "owner@ext.test")
        other = await _seed_user(conn, "other@ext.test")
        idem_key = str(uuid4())
        req_payload = {
            "plans": [{"plan_id": "p1", "holdings": [{"symbol": "600519.SH", "weight": "1"}]}]
        }
        snap_a, run_a = await _seed_snapshot(
            conn, user_id=owner, idempotency_key=idem_key, requested_payload=req_payload
        )
        snap_b, _ = await _seed_snapshot(conn, user_id=owner, base_snapshot_id=snap_a)
        snap_anon, _ = await _seed_snapshot(conn, user_id=None)
        await conn.commit()

        # 权限隔离：他人 403、匿名 403、不存在 404
        with pytest.raises(Forbidden):
            await diag_svc.delete_snapshot(conn, snap_a, user_id=str(other))
        with pytest.raises(Forbidden):
            await diag_svc.delete_snapshot(conn, snap_anon, user_id=str(owner))
        with pytest.raises(NotFound):
            await diag_svc.delete_snapshot(conn, uuid4(), user_id=str(owner))

        # 建分享 T1 并确认删除前可读
        t1 = (await diag_svc.create_share_token(conn, snap_a, user_id=str(owner)))["token"]
        shared_before = await diag_svc.get_shared_report(conn, t1)
        assert shared_before["snapshot_id"] == str(snap_a)
        # 结束裸读隐式事务，模拟新请求借到空闲连接
        await conn.rollback()

        # 首次软删 A + 重复软删 A（幂等沿用首次 deleted_at）
        deleted_1 = await diag_svc.delete_snapshot(conn, snap_a, user_id=str(owner))
        deleted_2 = await diag_svc.delete_snapshot(conn, snap_a, user_id=str(owner))
        assert deleted_1 == deleted_2
        assert set(deleted_1) == {"snapshot_id", "deleted_at"}

        # 他人对已删快照调 DELETE 仍返 403（不暴露已删与否的探测侧信道）
        with pytest.raises(Forbidden):
            await diag_svc.delete_snapshot(conn, snap_a, user_id=str(other))

        # 列表过滤：仅剩派生快照 B，不含 A
        listed = await diag_svc.list_snapshots(conn, user_id=str(owner), page=make_page_params())
        assert listed["pagination"]["total"] == 1
        assert [item["snapshot_id"] for item in listed["items"]] == [snap_b]

        # A 的所有读/写路径均返 404
        with pytest.raises(NotFound):
            await diag_svc.get_result(conn, snap_a, user_id=str(owner))
        with pytest.raises(NotFound):
            await diag_svc.get_report(conn, snap_a, user_id=str(owner))
        with pytest.raises(NotFound):
            await diag_svc.get_data_quality(conn, snap_a, user_id=str(owner))
        with pytest.raises(NotFound):
            await diag_svc.create_share_token(conn, snap_a, user_id=str(owner))
        with pytest.raises(NotFound):
            await diag_svc.recompute_snapshot(conn, snap_a, RecomputeRequest(), user_id=str(owner))

        # T1 已被联动撤销 -> 公开分享访问 404
        with pytest.raises(NotFound, match="revoked"):
            await diag_svc.get_shared_report(conn, t1)

        # 双重防线：即使库内存在未撤销的孤立 token T2 指向已删快照 A，get_shared_report 仍 404
        t2 = uuid4().hex + uuid4().hex[:16]
        async with conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO diag.share_token (token, snapshot_id, created_by, expires_at)
                VALUES (%s, %s, %s, now() + interval '7 days')
                """,
                (t2, snap_a, owner),
            )
        with pytest.raises(NotFound):
            await diag_svc.get_shared_report(conn, t2)

        # 旧 Idempotency-Key 重放：同键异体 409，同键同体 404（绝不复活已删快照）
        async def never_called(_: str) -> UUID:
            raise AssertionError("create callback must not run on deleted idempotency replay")

        with pytest.raises(Conflict):
            await diag_svc._with_idempotency(
                conn,
                user_id=str(owner),
                idempotency_key=idem_key,
                requested_payload={"plans": [{"plan_id": "diff", "holdings": []}]},
                create=never_called,
            )
        with pytest.raises(NotFound, match="deleted"):
            await diag_svc._with_idempotency(
                conn,
                user_id=str(owner),
                idempotency_key=idem_key,
                requested_payload=req_payload,
                create=never_called,
            )

        # diag.diagnosis_run 计算缓存保留
        async with conn.cursor() as cur:
            await cur.execute("SELECT run_id FROM diag.diagnosis_run WHERE run_id = %s", (run_a,))
            assert await cur.fetchone() is not None

        # 派生快照 B 独立保留，可读可分享
        res_b = await diag_svc.get_result(conn, snap_b, user_id=str(owner))
        assert res_b["snapshot_id"] == str(snap_b)
        tb = (await diag_svc.create_share_token(conn, snap_b, user_id=str(owner)))["token"]
        assert (await diag_svc.get_shared_report(conn, tb))["snapshot_id"] == str(snap_b)
    finally:
        await conn.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "share_isolation", [IsolationLevel.READ_COMMITTED, IsolationLevel.REPEATABLE_READ]
)
async def test_concurrent_delete_vs_create_share_both_orders(
    isolated_pg: PostgresConfig, share_isolation: IsolationLevel
) -> None:
    """真实双连接行锁竞争：验证 delete 与 create_share 两种先后交错均满足严格不变量。"""
    setup = await open_cli_connection(isolated_pg)
    try:
        owner = await _seed_user(setup, f"race-share-{share_isolation.name}@ext.test")
        snap_del_first, _ = await _seed_snapshot(setup, user_id=owner)
        snap_share_first, _ = await _seed_snapshot(setup, user_id=owner)
        await setup.commit()
    finally:
        await setup.close()

    # --- 时序 1：delete 先持 FOR UPDATE -> create_share 阻塞 -> delete 提交 -> create_share 404 ---
    conn_del = await open_cli_connection(isolated_pg)
    conn_share = await open_cli_connection(isolated_pg)
    try:
        await conn_share.set_isolation_level(share_isolation)
        locked = asyncio.Event()
        release_del = asyncio.Event()

        async def run_delete_first() -> None:
            async with conn_del.transaction(), conn_del.cursor() as cur:
                await cur.execute(
                    "SELECT snapshot_id FROM diag.portfolio_snapshot "
                    "WHERE snapshot_id = %s FOR UPDATE",
                    (snap_del_first,),
                )
                locked.set()
                await release_del.wait()
                await cur.execute(
                    "UPDATE diag.portfolio_snapshot SET deleted_at = now() WHERE snapshot_id = %s",
                    (snap_del_first,),
                )
                await cur.execute(
                    "UPDATE diag.share_token SET revoked_at = now() "
                    "WHERE snapshot_id = %s AND revoked_at IS NULL",
                    (snap_del_first,),
                )

        del_task = asyncio.create_task(run_delete_first())
        await locked.wait()

        share_task = asyncio.create_task(
            diag_svc.create_share_token(conn_share, snap_del_first, user_id=str(owner))
        )
        # 短暂让出事件循环，确认 create_share 真正阻塞在行锁上未提前完成
        await asyncio.sleep(0.15)
        assert not share_task.done()

        release_del.set()
        await del_task
        with pytest.raises(NotFound):
            await share_task
    finally:
        await conn_del.close()
        await conn_share.close()

    # --- 时序 2：create_share 先持 FOR SHARE -> delete 阻塞 -> share 提交 -> delete 一并撤销 ---
    conn_share2 = await open_cli_connection(isolated_pg)
    conn_del2 = await open_cli_connection(isolated_pg)
    try:
        await conn_share2.set_isolation_level(share_isolation)
        share_locked = asyncio.Event()
        release_share = asyncio.Event()
        created_token: list[str] = []

        async def run_share_first() -> None:
            async with conn_share2.transaction():
                await diag_svc._load_snapshot(
                    conn_share2, snap_share_first, user_id=str(owner), lock="share"
                )
                share_locked.set()
                await release_share.wait()
                tok = uuid4().hex + uuid4().hex[:16]
                async with conn_share2.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO diag.share_token (token, snapshot_id, created_by, expires_at)
                        VALUES (%s, %s, %s, now() + interval '7 days')
                        """,
                        (tok, snap_share_first, owner),
                    )
                created_token.append(tok)

        share_task2 = asyncio.create_task(run_share_first())
        await share_locked.wait()

        del_task2 = asyncio.create_task(
            diag_svc.delete_snapshot(conn_del2, snap_share_first, user_id=str(owner))
        )
        await asyncio.sleep(0.15)
        assert not del_task2.done()

        release_share.set()
        await share_task2
        await del_task2

        # 终态校验：快照已软删且刚新建的 share_token 已被联动撤销（有效分享数 = 0）
        async with conn_del2.cursor() as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS active_shares
                FROM diag.share_token
                WHERE snapshot_id = %s AND revoked_at IS NULL
                """,
                (snap_share_first,),
            )
            row = await cur.fetchone()
            assert row is not None and row["active_shares"] == 0
        with pytest.raises(NotFound):
            await diag_svc.get_shared_report(conn_del2, created_token[0])
    finally:
        await conn_share2.close()
        await conn_del2.close()


@pytest.mark.anyio
async def test_concurrent_delete_vs_recompute_repeatable_read_both_orders(
    isolated_pg: PostgresConfig,
) -> None:
    """真实双连接行锁竞争（REPEATABLE READ）：delete 与 recompute 两种交错顺序语义严格一致。"""
    setup = await open_cli_connection(isolated_pg)
    try:
        owner = await _seed_user(setup, "race-recompute@ext.test")
        snap_del_first, _ = await _seed_snapshot(setup, user_id=owner)
        snap_recomp_first, _ = await _seed_snapshot(setup, user_id=owner)
        await setup.commit()
    finally:
        await setup.close()

    # --- 时序 1：delete 先持 FOR UPDATE -> 真实 consistent_read(mutation=True) 嵌套 SAVEPOINT 下
    # recompute 阻塞 -> 提交后返 404，且外层事务回滚、连接归回 IDLE、发布锁完整释放 ---
    conn_del = await open_cli_connection(isolated_pg)
    conn_rec = await open_cli_connection(isolated_pg)
    try:
        locked = asyncio.Event()
        release_del = asyncio.Event()

        async def run_delete_first() -> None:
            async with conn_del.transaction(), conn_del.cursor() as cur:
                await cur.execute(
                    "SELECT snapshot_id FROM diag.portfolio_snapshot "
                    "WHERE snapshot_id = %s FOR UPDATE",
                    (snap_del_first,),
                )
                locked.set()
                await release_del.wait()
                await cur.execute(
                    "UPDATE diag.portfolio_snapshot SET deleted_at = now() WHERE snapshot_id = %s",
                    (snap_del_first,),
                )

        async def run_recompute_under_consistent_read() -> None:
            async with diag_pub.consistent_read(conn_rec, mutation=True):
                await diag_svc.recompute_snapshot(
                    conn_rec, snap_del_first, RecomputeRequest(), user_id=str(owner)
                )

        del_task = asyncio.create_task(run_delete_first())
        await locked.wait()

        rec_task = asyncio.create_task(run_recompute_under_consistent_read())
        await asyncio.sleep(0.15)
        assert not rec_task.done()

        release_del.set()
        await del_task
        with pytest.raises(NotFound):
            await rec_task

        # consistent_read 退出后连接必须干净回滚到 IDLE 且两把发布 advisory lock 已释放
        assert conn_rec.info.transaction_status == TransactionStatus.IDLE
        async with diag_pub.consistent_read(conn_rec, mutation=True):
            pass

        async with conn_del.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) AS derived FROM diag.portfolio_snapshot "
                "WHERE base_snapshot_id = %s",
                (snap_del_first,),
            )
            row = await cur.fetchone()
            assert row is not None and row["derived"] == 0
    finally:
        await conn_del.close()
        await conn_rec.close()

    # --- 时序 2：recompute 先持 FOR SHARE -> delete 阻塞 -> 派生提交后源快照软删，派生保留 ---
    conn_rec2 = await open_cli_connection(isolated_pg)
    conn_del2 = await open_cli_connection(isolated_pg)
    try:
        await conn_rec2.set_isolation_level(IsolationLevel.REPEATABLE_READ)
        rec_locked = asyncio.Event()
        release_rec = asyncio.Event()
        derived_ids: list[UUID] = []

        async def run_recompute_first() -> None:
            async with conn_rec2.transaction():
                await diag_svc._load_snapshot(
                    conn_rec2, snap_recomp_first, user_id=str(owner), lock="share"
                )
                rec_locked.set()
                await release_rec.wait()
                derived_id, _ = await _seed_snapshot(
                    conn_rec2, user_id=owner, base_snapshot_id=snap_recomp_first
                )
                derived_ids.append(derived_id)

        rec_task2 = asyncio.create_task(run_recompute_first())
        await rec_locked.wait()

        del_task2 = asyncio.create_task(
            diag_svc.delete_snapshot(conn_del2, snap_recomp_first, user_id=str(owner))
        )
        await asyncio.sleep(0.15)
        assert not del_task2.done()

        release_rec.set()
        await rec_task2
        await del_task2

        # 源快照已删，派生快照独立完好
        with pytest.raises(NotFound):
            await diag_svc.get_result(conn_del2, snap_recomp_first, user_id=str(owner))
        res_derived = await diag_svc.get_result(conn_del2, derived_ids[0], user_id=str(owner))
        assert res_derived["snapshot_id"] == str(derived_ids[0])
        assert res_derived["base_snapshot_id"] == str(snap_recomp_first)
    finally:
        await conn_rec2.close()
        await conn_del2.close()


def test_soft_delete_preserves_t10_telemetry_and_cohorts(
    isolated_pg: PostgresConfig, tmp_path: Path
) -> None:
    """软删除及其联动撤销分享绝不改写 T10 历史事件、复访队列与内部账号排除口径。"""
    single_pg = replace(isolated_pg, min_size=1, max_size=1)
    env = Environment(
        tmp_path,
        {
            "APP_ENV": "staging",
            "JWT_SECRET": "soft-delete-t10-secret",
            "WEB_CORS_ORIGINS": "https://app.example.com",
            "GETRICH_V1_DIAGNOSIS_ONLY": "true",
            "PG_HOST": single_pg.host,
            "PG_PORT": str(single_pg.port),
            "PG_USER": single_pg.user,
            "PG_PASSWORD": single_pg.password,
            "PG_DB": single_pg.database,
            "PG_POOL_MIN": "1",
            "PG_POOL_MAX": "1",
        },
    )

    async def prepare_and_read_baseline() -> tuple[UUID, UUID, dict[str, Any]]:
        conn = await open_cli_connection(single_pg)
        try:
            u = await _seed_user(
                conn,
                "t10-owner@ext.test",
                created_at=datetime(2026, 11, 1, 9, 0, tzinfo=SH),
            )
            snap, _ = await _seed_snapshot(conn, user_id=u)
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO diag.share_token (token, snapshot_id, created_by, expires_at)
                    VALUES ('tok-t10-linked', %s, %s, now() + interval '7 days')
                    """,
                    (snap, u),
                )
                await cur.execute(
                    """
                    INSERT INTO app.product_events (
                        event_name, source, user_id, snapshot_id, properties, occurred_at
                    )
                    VALUES
                        ('diagnosis.snapshot_created', 'server', %s, %s, '{}'::jsonb, %s),
                        ('diagnosis.share_created', 'server', %s, %s, '{}'::jsonb, %s),
                        ('diagnosis.share_viewed', 'server', NULL, %s, '{}'::jsonb, %s)
                    """,
                    (
                        u,
                        snap,
                        datetime(2026, 11, 1, 9, 5, tzinfo=SH),
                        u,
                        snap,
                        datetime(2026, 11, 4, 10, 0, tzinfo=SH),
                        snap,
                        datetime(2026, 11, 5, 11, 0, tzinfo=SH),
                    ),
                )
            await conn.commit()
            rep = await build_telemetry_report(
                conn,
                start_date=date(2026, 11, 1),
                end_date=date(2026, 11, 30),
                as_of_date=date(2026, 12, 1),
                cohort_by="day",
                include_internal=False,
            )
            return u, snap, rep.to_dict()
        finally:
            await conn.close()

    uid, snap_id, before_report = asyncio.run(prepare_and_read_baseline())
    token = create_token({"sub": str(uid)}, "soft-delete-t10-secret", expires_in=60)
    app = create_app(load_api_settings(env))

    with TestClient(app) as client:
        auth_headers = {"Authorization": f"Bearer {token}"}
        resp = client.delete(
            f"/v1/diagnosis/snapshots/{snap_id}",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert set(resp.json()["data"]) == {"snapshot_id", "deleted_at"}

        # 已删快照访问 SSE stream 开流前直接返 404
        stream_resp = client.get(
            f"/v1/diagnosis/snapshots/{snap_id}/stream",
            headers=auth_headers,
        )
        assert stream_resp.status_code == 404

        # 软删已联动撤销的分享 token，所有者再次调用 DELETE /share/{token} 幂等 200 且不补发埋点
        revoke_resp = client.delete(
            "/v1/diagnosis/share/tok-t10-linked",
            headers=auth_headers,
        )
        assert revoke_resp.status_code == 200

    async def read_after() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        conn = await open_cli_connection(single_pg)
        try:
            rep = await build_telemetry_report(
                conn,
                start_date=date(2026, 11, 1),
                end_date=date(2026, 11, 30),
                as_of_date=date(2026, 12, 1),
                cohort_by="day",
                include_internal=False,
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT event_name, source FROM app.product_events ORDER BY id ASC"
                )
                events = list(await cur.fetchall())
            return rep.to_dict(), events
        finally:
            await conn.close()

    after_report, events = asyncio.run(read_after())
    assert after_report == before_report
    assert [(e["event_name"], e["source"]) for e in events] == [
        ("diagnosis.snapshot_created", "server"),
        ("diagnosis.share_created", "server"),
        ("diagnosis.share_viewed", "server"),
    ]
    # 同时确认关联分享在库内确实已撤销
    with psycopg.connect(make_pg_dsn(single_pg), row_factory=cast(Any, dict_row)) as check_conn:
        row = cast(
            dict[str, Any] | None,
            check_conn.execute(
                "SELECT revoked_at FROM diag.share_token WHERE token = 'tok-t10-linked'"
            ).fetchone(),
        )
        assert row is not None and row["revoked_at"] is not None
