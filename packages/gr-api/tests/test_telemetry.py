"""T10 外测埋点校验、服务端钩子、路由安全头与 CLI 离线测试。"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import bcrypt
import psycopg
import pytest
from fastapi.testclient import TestClient
from gr_api import telemetry_cli
from gr_api.auth import create_token
from gr_api.config import load_api_settings
from gr_api.deps import get_db
from gr_api.errors import BadRequest
from gr_api.main import create_app
from gr_api.schemas.telemetry import TelemetryBatchRequest, TelemetryEventIn
from gr_api.services import (
    diagnosis as diag_svc,
    diagnosis_publication as diag_pub,
    telemetry as telemetry_svc,
)
from gr_api.services.telemetry import (
    ActionCountItem,
    CohortRetentionRow,
    InternalUserRecord,
    ReasonBreakdown,
    RegistrationFunnel,
    RetentionMetric,
    TelemetryReport,
    WindowRetentionMetrics,
    is_non_interactive_request,
)
from gr_tools.config import Environment
from pydantic import ValidationError

from .fixture_auth import override_active_user


USER_ID = UUID("00000000-0000-4000-8000-000000000101")
SNAPSHOT_ID = UUID("00000000-0000-4000-8000-000000000202")
RECOMPUTED_ID = UUID("00000000-0000-4000-8000-000000000303")
SECURITY_HEADERS = (
    "Content-Security-Policy",
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Referrer-Policy",
)


# ---------------------------------------------------------------------------
# 1. Schema 白名单校验
# ---------------------------------------------------------------------------


def test_client_telemetry_schema_accepts_valid_events() -> None:
    req = TelemetryBatchRequest.model_validate(
        {
            "events": [
                {
                    "event_name": "diagnosis.entry_viewed",
                    "session_id": "sess-01:abc",
                    "properties": {"entry_source": "nav", "page": "diagnosis"},
                },
                {
                    "event_name": "diagnosis.input_started",
                    "properties": {"input_mode": "paste", "holding_count": 5},
                },
                {
                    "event_name": "diagnosis.submit_abandoned",
                    "snapshot_id": str(SNAPSHOT_ID),
                    "properties": {
                        "step": "weights",
                        "abandon_reason": "weight_error",
                        "holding_count": 3,
                    },
                },
                {
                    "event_name": "diagnosis.result_exported",
                    "snapshot_id": str(SNAPSHOT_ID),
                    "properties": {"action": "copy_share_link", "user_level": "pro"},
                },
            ]
        }
    )
    assert len(req.events) == 4


@pytest.mark.parametrize(
    "payload",
    [
        # 禁止前端伪造服务端事实事件
        {"event_name": "diagnosis.snapshot_created", "properties": {}},
        {"event_name": "auth.register", "properties": {}},
        # 禁止夹带持仓/个人敏感未知字段
        {
            "event_name": "diagnosis.input_started",
            "properties": {"input_mode": "manual", "symbols": "600519.SH"},
        },
        # 禁止嵌套对象/数组
        {
            "event_name": "diagnosis.entry_viewed",
            "properties": {"entry_source": ["a", "b"]},
        },
        # 非法枚举
        {
            "event_name": "diagnosis.submit_abandoned",
            "properties": {"abandon_reason": "random_text"},
        },
        {
            "event_name": "diagnosis.input_started",
            "properties": {"input_mode": "ocr"},
        },
        {
            "event_name": "diagnosis.result_exported",
            "properties": {"action": "hack"},
        },
        # holding_count 拒绝 bool / 负数 / 越界
        {
            "event_name": "diagnosis.input_started",
            "properties": {"holding_count": True},
        },
        {
            "event_name": "diagnosis.input_started",
            "properties": {"holding_count": -1},
        },
        {
            "event_name": "diagnosis.input_started",
            "properties": {"holding_count": 1001},
        },
        # 超长属性
        {
            "event_name": "diagnosis.entry_viewed",
            "properties": {"entry_source": "x" * 65},
        },
        # 非法 session_id
        {
            "event_name": "diagnosis.entry_viewed",
            "session_id": "bad session with space",
        },
        # 拒绝 NaN / Inf 与非字符串值进入字符串白名单键
        {
            "event_name": "diagnosis.entry_viewed",
            "properties": {"entry_source": math.nan},
        },
        {
            "event_name": "diagnosis.entry_viewed",
            "properties": {"entry_source": math.inf},
        },
        {
            "event_name": "diagnosis.submit_abandoned",
            "properties": {"step": 123},
        },
    ],
)
def test_client_telemetry_schema_rejects_disallowed_payloads(payload: dict) -> None:
    with pytest.raises(ValidationError):
        TelemetryEventIn.model_validate(payload)


def test_client_telemetry_batch_size_bounds() -> None:
    with pytest.raises(ValidationError):
        TelemetryBatchRequest.model_validate({"events": []})
    with pytest.raises(ValidationError):
        TelemetryBatchRequest.model_validate(
            {"events": [{"event_name": "diagnosis.entry_viewed"} for _ in range(21)]}
        )


# ---------------------------------------------------------------------------
# 2. 非主动请求头过滤
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, False),
        ({"X-Telemetry-Trigger": "user_click"}, False),
        ({"X-Telemetry-Trigger": "auto_refresh"}, True),
        ({"x-telemetry-trigger": "RETRY"}, True),
        ({"X-Telemetry-Trigger": "prefetch"}, True),
        ({"Purpose": "prefetch"}, True),
        ({"Sec-Purpose": "prefetch;prerender"}, True),
        ({"X-Purpose": "preview"}, True),
    ],
)
def test_is_non_interactive_request(headers: dict[str, str], expected: bool) -> None:
    assert is_non_interactive_request(headers) is expected


# ---------------------------------------------------------------------------
# 3. POST /v1/telemetry/events 路由契约与安全头
# ---------------------------------------------------------------------------


@pytest.fixture
def telemetry_api(tmp_path: Path):
    settings = load_api_settings(
        Environment(
            tmp_path,
            {
                "APP_ENV": "staging",
                "JWT_SECRET": "telemetry-test-secret-key",
                "WEB_CORS_ORIGINS": "https://app.example.com",
                "GETRICH_V1_DIAGNOSIS_ONLY": "true",
            },
        )
    )
    app = create_app(settings)
    override_active_user(app)
    db = MagicMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=None)
    db.transaction.return_value = tx
    cur = MagicMock()
    cur.executemany = AsyncMock()
    cur_cm = MagicMock()
    cur_cm.__aenter__ = AsyncMock(return_value=cur)
    cur_cm.__aexit__ = AsyncMock(return_value=None)
    db.cursor.return_value = cur_cm

    async def fake_db():
        yield db

    app.dependency_overrides[get_db] = fake_db
    token = create_token({"sub": str(USER_ID)}, "telemetry-test-secret-key", expires_in=60)
    return TestClient(app), token, cur


def test_telemetry_endpoint_requires_auth_and_preserves_security_headers(telemetry_api) -> None:
    client, token, cur = telemetry_api
    payload = {
        "events": [
            {
                "event_name": "diagnosis.submit_abandoned",
                "session_id": "s-1",
                "properties": {"step": "input", "abandon_reason": "search_no_match"},
            }
        ]
    }

    unauth = client.post("/v1/telemetry/events", json=payload)
    assert unauth.status_code == 401
    assert all(h in unauth.headers for h in SECURITY_HEADERS)
    cur.executemany.assert_not_awaited()

    resp = client.post(
        "/v1/telemetry/events",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 202
    assert resp.headers["Cache-Control"] == "private, no-store"
    assert all(h in resp.headers for h in SECURITY_HEADERS)
    assert resp.json()["data"] == {"accepted": 1}
    cur.executemany.assert_awaited_once()
    sql, rows = cur.executemany.await_args.args
    assert "INSERT INTO app.product_events" in sql
    assert len(rows) == 1
    assert rows[0][0] == "diagnosis.submit_abandoned"
    assert rows[0][1] == USER_ID
    assert rows[0][2] == "s-1"
    assert json.loads(rows[0][5]) == {"step": "input", "abandon_reason": "search_no_match"}


def test_telemetry_endpoint_rejects_server_event_forging(telemetry_api) -> None:
    client, token, cur = telemetry_api
    resp = client.post(
        "/v1/telemetry/events",
        json={"events": [{"event_name": "diagnosis.snapshot_created"}]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422
    assert all(h in resp.headers for h in SECURITY_HEADERS)
    cur.executemany.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. 服务端事件钩子精确性（排除幂等重放、重复撤销、非主动预取、匿名分享归因）
# ---------------------------------------------------------------------------


def _make_diag_app(tmp_path: Path):
    settings = load_api_settings(Environment(tmp_path, {"JWT_SECRET": "diag-hook-secret"}))
    app = create_app(settings)
    override_active_user(app)
    db = MagicMock()

    async def fake_db():
        yield db

    app.dependency_overrides[get_db] = fake_db
    token = create_token({"sub": str(USER_ID)}, "diag-hook-secret", expires_in=60)
    return TestClient(app), token, db


def test_diagnosis_hooks_record_only_genuine_active_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, token, _ = _make_diag_app(tmp_path)
    recorded: list[dict] = []

    async def capture(**kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(telemetry_svc, "record_server_event_detached", capture)

    base_meta = {
        "snapshot_id": str(SNAPSHOT_ID),
        "schema_version": "diagnosis.v1",
        "spec_version": "v2-full-20261201",
        "as_of_date": "2026-12-15",
        "data_fingerprint": "v4",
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
        "base_snapshot_id": None,
        "historical_result": False,
    }
    accepted_ok = {
        **base_meta,
        "run_status": "succeeded",
        "plans": [
            {
                "plan_id": "p1",
                "label": None,
                "run_status": "succeeded",
                "sections": {},
                "error": None,
            }
        ],
        "links": {
            "result": f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/result",
            "report": f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report",
            "stream": f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/stream",
            "data_quality": f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/data-quality",
        },
    }
    valid_body = {
        "plans": [
            {
                "plan_id": "p1",
                "holdings": [
                    {"symbol": "600519.SH", "weight": 0.6},
                    {"symbol": "000001.SZ", "weight": 0.4},
                ],
            }
        ]
    }
    auth_headers = {"Authorization": f"Bearer {token}"}

    # 1) 201 成功新建 -> 记录 diagnosis.snapshot_created（不含股票代码）
    monkeypatch.setattr(diag_svc, "create_snapshot", AsyncMock(return_value=(accepted_ok, 201)))
    r1 = client.post("/v1/diagnosis/snapshots", json=valid_body, headers=auth_headers)
    assert r1.status_code == 201
    assert len(recorded) == 1
    assert recorded[-1]["event_name"] == "diagnosis.snapshot_created"
    assert recorded[-1]["user_id"] == str(USER_ID)
    assert recorded[-1]["properties"] == {
        "intent": "single_portfolio",
        "plan_count": 1,
        "holding_count": 2,
        "run_status": "succeeded",
    }

    # 2) 200 幂等重放 -> 不记录
    monkeypatch.setattr(diag_svc, "create_snapshot", AsyncMock(return_value=(accepted_ok, 200)))
    r2 = client.post("/v1/diagnosis/snapshots", json=valid_body, headers=auth_headers)
    assert r2.status_code == 200
    assert len(recorded) == 1

    # 3) 201 但 run_status=failed -> 记录 diagnosis.snapshot_failed，绝不记为 created
    accepted_failed = {**accepted_ok, "run_status": "failed"}
    monkeypatch.setattr(diag_svc, "create_snapshot", AsyncMock(return_value=(accepted_failed, 201)))
    r3 = client.post("/v1/diagnosis/snapshots", json=valid_body, headers=auth_headers)
    assert r3.status_code == 201
    assert len(recorded) == 2
    assert recorded[-1]["event_name"] == "diagnosis.snapshot_failed"
    assert recorded[-1]["properties"]["error_code"] == "run_failed"

    # 4) 已登录但参数校验失败 422 -> 记录 diagnosis.snapshot_failed
    r4 = client.post("/v1/diagnosis/snapshots", json={"plans": []}, headers=auth_headers)
    assert r4.status_code == 422
    assert len(recorded) == 3
    assert recorded[-1]["event_name"] == "diagnosis.snapshot_failed"
    assert recorded[-1]["properties"] == {"error_code": "validation_error", "http_status": 422}

    # 5) 未登录 401 -> 不记录
    r5 = client.post("/v1/diagnosis/snapshots", json={"plans": []})
    assert r5.status_code == 401
    assert len(recorded) == 3

    # 6) 重算 201 成功 vs 200 幂等重放
    recomp_ok = {**accepted_ok, "snapshot_id": str(RECOMPUTED_ID)}
    monkeypatch.setattr(diag_svc, "recompute_snapshot", AsyncMock(return_value=(recomp_ok, 201)))
    r6 = client.post(
        f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/recompute", json={}, headers=auth_headers
    )
    assert r6.status_code == 201
    assert len(recorded) == 4
    assert recorded[-1]["event_name"] == "diagnosis.snapshot_recomputed"
    assert recorded[-1]["properties"]["base_snapshot_id"] == str(SNAPSHOT_ID)

    monkeypatch.setattr(diag_svc, "recompute_snapshot", AsyncMock(return_value=(recomp_ok, 200)))
    r6_replay = client.post(
        f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/recompute", json={}, headers=auth_headers
    )
    assert r6_replay.status_code == 200
    assert len(recorded) == 4

    # 7) 报告查看：200 主动记录；prefetch/auto_refresh/202 均不记录
    fake_report = {
        **base_meta,
        "run_status": "succeeded",
        "user_level": "retail",
        "sections": [],
        "disclosures": [],
        "data_quality": {"plans": [], "forced_disclosures": []},
    }
    monkeypatch.setattr(diag_svc, "get_report", AsyncMock(return_value=fake_report))
    assert (
        client.get(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report", headers=auth_headers
        ).status_code
        == 200
    )
    assert len(recorded) == 5
    assert recorded[-1]["event_name"] == "diagnosis.report_viewed"

    assert (
        client.get(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report",
            headers={**auth_headers, "X-Telemetry-Trigger": "auto_refresh"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report",
            headers={**auth_headers, "Sec-Purpose": "prefetch"},
        ).status_code
        == 200
    )
    assert len(recorded) == 5

    pending_report = {
        **base_meta,
        "run_status": "running",
        "plans": [
            {
                "plan_id": "p1",
                "label": None,
                "run_status": "running",
                "sections": {},
                "error": None,
            }
        ],
    }
    monkeypatch.setattr(diag_svc, "get_report", AsyncMock(return_value=pending_report))
    assert (
        client.get(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report", headers=auth_headers
        ).status_code
        == 202
    )
    assert len(recorded) == 5

    # run_status=failed 的错误页返回 200，绝不计入 report_viewed（防止污染广义复访率）
    failed_report = {**fake_report, "run_status": "failed"}
    monkeypatch.setattr(diag_svc, "get_report", AsyncMock(return_value=failed_report))
    assert (
        client.get(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/report", headers=auth_headers
        ).status_code
        == 200
    )
    assert len(recorded) == 5

    # 8) 分享创建与匿名分享访问（user_id 恒为 None；failed 分享页同样不计入）
    monkeypatch.setattr(
        diag_svc,
        "create_share_token",
        AsyncMock(return_value={"token": "tok-1", "expires_at": "2027-01-15T00:00:00Z"}),
    )
    assert (
        client.post(
            f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/share", headers=auth_headers
        ).status_code
        == 201
    )
    assert len(recorded) == 6
    assert recorded[-1]["event_name"] == "diagnosis.share_created"

    monkeypatch.setattr(diag_svc, "get_shared_report", AsyncMock(return_value=fake_report))
    assert client.get("/v1/diagnosis/share/tok-1/report").status_code == 200
    assert len(recorded) == 7
    assert recorded[-1]["event_name"] == "diagnosis.share_viewed"
    assert recorded[-1]["user_id"] is None
    assert recorded[-1]["snapshot_id"] == str(SNAPSHOT_ID)

    monkeypatch.setattr(diag_svc, "get_shared_report", AsyncMock(return_value=failed_report))
    assert client.get("/v1/diagnosis/share/tok-1/report").status_code == 200
    assert len(recorded) == 7

    monkeypatch.setattr(diag_svc, "get_shared_report", AsyncMock(return_value=fake_report))
    assert (
        client.get("/v1/diagnosis/share/tok-1/report", headers={"Purpose": "prefetch"}).status_code
        == 200
    )
    assert len(recorded) == 7


def test_revoke_share_hook_ignores_idempotent_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, token, db = _make_diag_app(tmp_path)
    recorded: list[dict] = []

    async def capture(**kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(telemetry_svc, "record_server_event_detached", capture)

    now = datetime(2026, 12, 16, tzinfo=UTC)
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=None)
    db.transaction.return_value = tx
    cur = MagicMock()
    cur.execute = AsyncMock()
    cur.fetchone = AsyncMock(
        side_effect=[
            {
                "token": "tok-1",
                "snapshot_id": SNAPSHOT_ID,
                "created_by": USER_ID,
                "snapshot_user_id": USER_ID,
                "revoked_at": None,
            },
            {"token": "tok-1", "revoked_at": now},
            {
                "token": "tok-1",
                "snapshot_id": SNAPSHOT_ID,
                "created_by": USER_ID,
                "snapshot_user_id": USER_ID,
                "revoked_at": now,
            },
        ]
    )
    cur_cm = MagicMock()
    cur_cm.__aenter__ = AsyncMock(return_value=cur)
    cur_cm.__aexit__ = AsyncMock(return_value=None)
    db.cursor.return_value = cur_cm

    headers = {"Authorization": f"Bearer {token}"}
    r1 = client.delete("/v1/diagnosis/share/tok-1", headers=headers)
    r2 = client.delete("/v1/diagnosis/share/tok-1", headers=headers)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert len(recorded) == 1
    assert recorded[0]["event_name"] == "diagnosis.share_revoked"
    assert recorded[0]["snapshot_id"] == SNAPSHOT_ID


@pytest.mark.anyio
async def test_record_server_event_detached_swallows_pool_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_pool(*args, **kwargs):
        raise RuntimeError("pool not initialized")

    monkeypatch.setattr(telemetry_svc.pg_pool, "connection", broken_pool)
    await telemetry_svc.record_server_event_detached(
        event_name="auth.login",
        user_id=USER_ID,
    )


# ---------------------------------------------------------------------------
# 5. CLI 离线渲染与参数校验
# ---------------------------------------------------------------------------


def _sample_report() -> TelemetryReport:
    m14 = WindowRetentionMetrics(
        broad_revisit=RetentionMetric.from_counts(retained=3, denominator=4, immature=2),
        deep_reuse=RetentionMetric.from_counts(retained=2, denominator=4, immature=2),
        resubmit=RetentionMetric.from_counts(retained=1, denominator=4, immature=2),
    )
    m28 = WindowRetentionMetrics(
        broad_revisit=RetentionMetric.from_counts(retained=0, denominator=0, immature=6),
        deep_reuse=RetentionMetric.from_counts(retained=0, denominator=0, immature=6),
        resubmit=RetentionMetric.from_counts(retained=0, denominator=0, immature=6),
    )
    overall = CohortRetentionRow(cohort_label="overall", cohort_users=6, d14=m14, d28=m28)
    cohort = CohortRetentionRow(cohort_label="2026-12-01", cohort_users=6, d14=m14, d28=m28)
    return TelemetryReport(
        start_date="2026-12-01",
        end_date="2026-12-15",
        as_of_date="2026-12-16",
        timezone="Asia/Shanghai",
        cohort_by="day",
        include_internal=False,
        excluded_internal_users=2,
        include_guests=False,
        excluded_guest_users=1,
        registration_funnel=RegistrationFunnel(
            registered_users=10,
            entry_viewed_users=8,
            input_started_users=7,
            first_diagnosis_succeeded_users=6,
            conversion_rate=0.6,
            snapshot_failed_reasons=(
                ReasonBreakdown(reason="validation_error", step=None, event_count=3, user_count=2),
            ),
            submit_abandoned_reasons=(
                ReasonBreakdown(reason="weight_error", step="weights", event_count=2, user_count=2),
            ),
        ),
        action_counts=(
            ActionCountItem(event_name="diagnosis.snapshot_created", event_count=9, user_count=6),
            ActionCountItem(event_name="diagnosis.share_viewed", event_count=5, user_count=0),
        ),
        retention_overall=overall,
        retention_cohorts=(cohort,),
    )


def test_cli_report_text_and_json_and_arg_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_env = Environment(tmp_path, {})
    monkeypatch.setattr(telemetry_cli, "load_environment", lambda install=True: fake_env)
    monkeypatch.setattr(telemetry_cli, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(telemetry_cli, "load_postgres", lambda env: SimpleNamespace(dsn=""))

    sample = _sample_report()
    captured_calls: list[dict] = []

    async def fake_run_report(pg, **kwargs):
        captured_calls.append(kwargs)
        if kwargs["include_guests"]:
            return replace(sample, include_guests=True, excluded_guest_users=0)
        return sample

    monkeypatch.setattr(telemetry_cli, "_run_report", fake_run_report)

    rc = telemetry_cli.main(
        [
            "report",
            "--start-date",
            "2026-12-01",
            "--end-date",
            "2026-12-15",
            "--as-of",
            "2026-12-16",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "注册至首次诊断成功转化漏斗" in out
    assert captured_calls[-1]["include_guests"] is False
    assert captured_calls[-1]["include_internal"] is False
    assert "已排除内部账号" in out and "已排除游客账号" in out
    assert "额外排除 1 个" in out
    assert "3/4 (75.0%) [未满窗 2]" in out
    assert "0/0 (N/A) [未满窗 6]" in out
    assert "匿名访问，不归因用户" in out
    assert captured_calls[-1]["start_date"] == date(2026, 12, 1)

    rc_json = telemetry_cli.main(
        ["report", "--days", "14", "--as-of", "2026-12-16", "--include-guests", "--format", "json"]
    )
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert captured_calls[-1]["include_guests"] is True
    assert captured_calls[-1]["include_internal"] is False
    assert parsed["include_guests"] is True
    assert parsed["excluded_guest_users"] == 0
    assert parsed["retention_overall"]["d14"]["broad_revisit"]["rate"] == 0.75
    assert parsed["retention_overall"]["d28"]["broad_revisit"]["rate"] is None

    # --days 与 --start-date 互斥
    rc_bad = telemetry_cli.main(["report", "--days", "7", "--start-date", "2026-12-01"])
    assert rc_bad == 1
    assert "cannot specify both" in capsys.readouterr().err


def test_cli_mark_and_list_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_env = Environment(tmp_path, {})
    monkeypatch.setattr(telemetry_cli, "load_environment", lambda install=True: fake_env)
    monkeypatch.setattr(telemetry_cli, "setup_logging", lambda *a, **kw: None)
    monkeypatch.setattr(telemetry_cli, "load_postgres", lambda env: SimpleNamespace(dsn=""))

    rec = InternalUserRecord(
        id=str(uuid4()),
        email="qa@getrich.io",
        name="QA",
        is_active=True,
        is_internal=True,
    )
    monkeypatch.setattr(telemetry_cli, "_run_mark_internal", AsyncMock(return_value=rec))
    monkeypatch.setattr(telemetry_cli, "_run_list_internal", AsyncMock(return_value=[rec]))

    assert telemetry_cli.main(["mark-internal", "--email", "qa@getrich.io"]) == 0
    assert "is_internal=TRUE" in capsys.readouterr().out

    assert telemetry_cli.main(["list-internal", "--format", "json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert len(items) == 1 and items[0]["email"] == "qa@getrich.io"

    # 数据库异常应返回退出码 1 且不泄露原始 traceback
    monkeypatch.setattr(
        telemetry_cli,
        "_run_list_internal",
        AsyncMock(side_effect=psycopg.OperationalError("secret dsn detail")),
    )
    assert telemetry_cli.main(["list-internal"]) == 1
    err = capsys.readouterr().err
    assert "database error (OperationalError)" in err
    assert "secret dsn detail" not in err


def test_single_slot_release_precedes_background_telemetry_on_ok_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归缺陷 #1：单槽连接池下，路由依赖与 consistent_read 必须先释放连接再运行后台埋点。"""
    settings = load_api_settings(
        Environment(
            tmp_path,
            {
                "JWT_SECRET": "single-slot-order-secret",
                "GETRICH_DIAG_PUBLICATIONS_ENABLED": "true",
            },
        )
    )
    app = create_app(settings)
    override_active_user(app)

    slot = asyncio.Semaphore(1)
    events_log: list[str] = []

    async def single_slot_db():
        await asyncio.wait_for(slot.acquire(), timeout=0.5)
        events_log.append("db_enter")
        try:
            yield MagicMock()
        finally:
            events_log.append("db_exit")
            slot.release()

    @asynccontextmanager
    async def fake_consistent_read(db, *, mutation: bool = False):
        events_log.append(f"cr_enter:{mutation}")
        try:
            yield db
        finally:
            events_log.append(f"cr_exit:{mutation}")

    async def bg_acquire_slot(**kwargs):
        # 若 get_db 未先释放，单槽信号量必然超时失败！
        await asyncio.wait_for(slot.acquire(), timeout=0.5)
        try:
            events_log.append(f"bg:{kwargs['event_name']}")
        finally:
            slot.release()

    app.dependency_overrides[get_db] = single_slot_db
    monkeypatch.setattr(diag_pub, "consistent_read", fake_consistent_read)
    monkeypatch.setattr(
        "gr_api.routers.diagnosis.consistent_read",
        fake_consistent_read,
    )
    monkeypatch.setattr(telemetry_svc, "record_server_event_detached", bg_acquire_slot)

    token = create_token({"sub": str(USER_ID)}, "single-slot-order-secret", expires_in=60)
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(app)

    # 1. 正常路径：POST /v1/diagnosis/snapshots/{id}/share
    monkeypatch.setattr(
        diag_svc,
        "create_share_token",
        AsyncMock(return_value={"token": "tok-single", "expires_at": "2027-01-15T00:00:00Z"}),
    )
    r_ok = client.post(f"/v1/diagnosis/snapshots/{SNAPSHOT_ID}/share", headers=headers)
    assert r_ok.status_code == 201
    assert events_log == [
        "db_enter",
        "cr_enter:True",
        "cr_exit:True",
        "db_exit",
        "bg:diagnosis.share_created",
    ]

    # 2. DiagnosisRoute 异常路径：POST /v1/diagnosis/snapshots 业务校验报错 422
    events_log.clear()
    monkeypatch.setattr(
        diag_svc,
        "create_snapshot",
        AsyncMock(side_effect=BadRequest("unknown symbol", http_status=422)),
    )
    r_err = client.post(
        "/v1/diagnosis/snapshots",
        json={"plans": [{"plan_id": "p1", "holdings": [{"symbol": "999999.SH", "weight": 1.0}]}]},
        headers=headers,
    )
    assert r_err.status_code == 422
    assert events_log == [
        "db_enter",
        "cr_enter:True",
        "cr_exit:True",
        "db_exit",
        "bg:diagnosis.snapshot_failed",
    ]


def test_auth_http_routes_trigger_register_login_and_skip_refresh_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证注册与登录触发后台埋点，续期和游客签发不产生埋点。"""
    settings = load_api_settings(
        Environment(
            tmp_path, {"JWT_SECRET": "auth-hook-secret", "GETRICH_ALLOW_GUEST_AUTH": "true"}
        )
    )
    app = create_app(settings)
    recorded: list[dict] = []

    async def capture(**kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(telemetry_svc, "record_server_event_detached", capture)

    pw_hash = bcrypt.hashpw(b"password-1234", bcrypt.gensalt(rounds=4)).decode("utf-8")
    db = MagicMock()
    db.commit = AsyncMock()
    cur = MagicMock()
    cur.execute = AsyncMock()
    cur_cm = MagicMock()
    cur_cm.__aenter__ = AsyncMock(return_value=cur)
    cur_cm.__aexit__ = AsyncMock(return_value=None)
    db.cursor.return_value = cur_cm

    async def fake_db():
        yield db

    app.dependency_overrides[get_db] = fake_db
    client = TestClient(app)

    # 1. register
    cur.fetchone = AsyncMock(side_effect=[None, None, {"id": USER_ID}])
    reg = client.post(
        "/v1/auth/register",
        json={"email": "new@ext.test", "password": "password-1234", "name": "New"},
    )
    assert reg.status_code == 200
    assert [e["event_name"] for e in recorded] == ["auth.register"]
    assert recorded[-1]["user_id"] == str(USER_ID)

    # 2. login
    cur.fetchone = AsyncMock(
        return_value={"user_id": USER_ID, "credential": pw_hash, "name": "New"}
    )
    logged = client.post(
        "/v1/auth/login",
        json={"email": "new@ext.test", "password": "password-1234"},
    )
    assert logged.status_code == 200
    assert [e["event_name"] for e in recorded] == ["auth.register", "auth.login"]

    # 3. refresh -> 绝不产生任何埋点事件
    cur.fetchone = AsyncMock(
        return_value={
            "rt_id": 1,
            "expires_at": datetime(2099, 1, 1, tzinfo=UTC),
            "is_active": True,
            "is_guest": False,
            "user_id": USER_ID,
            "name": "New",
        }
    )
    ref = client.post("/v1/auth/refresh", json={"refresh_token": "raw-refresh-token"})
    assert ref.status_code == 200
    assert [e["event_name"] for e in recorded] == ["auth.register", "auth.login"]

    guest = client.post("/v1/auth/guest")
    assert guest.status_code == 200
    assert [e["event_name"] for e in recorded] == ["auth.register", "auth.login"]
