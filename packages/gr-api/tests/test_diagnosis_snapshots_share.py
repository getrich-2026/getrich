"""快照列表与分享撤销的离线路由及 SQL 契约。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from gr_api.auth import create_token
from gr_api.config import load_api_settings
from gr_api.deps import get_db
from gr_api.main import create_app
from gr_tools.config import Environment

from .fixture_auth import override_active_user


OWNER = UUID(int=1)
OTHER = UUID(int=2)
NEW = UUID(int=3)
OLD = UUID(int=4)
NOW = datetime(2026, 12, 3, tzinfo=UTC)
SECURITY_HEADERS = (
    "Content-Security-Policy",
    "X-Frame-Options",
    "X-Content-Type-Options",
    "Referrer-Policy",
)


@pytest.fixture
def api(tmp_path: Path):
    settings = load_api_settings(
        Environment(
            tmp_path, {"JWT_SECRET": "fixture-key", "GETRICH_DIAG_PUBLICATIONS_ENABLED": "true"}
        )
    )
    app = create_app(settings)
    override_active_user(app)
    db = MagicMock()
    cur = db.cursor.return_value.__aenter__.return_value

    async def connection():
        yield db

    app.dependency_overrides[get_db] = connection
    token = create_token({"sub": str(OWNER)}, "fixture-key", expires_in=60)
    return TestClient(app, headers={"Authorization": f"Bearer {token}"}), db, cur


def _snapshot(snapshot_id: UUID, intent: str, status: str | None) -> dict:
    return {
        "snapshot_id": snapshot_id,
        "created_at": NOW,
        "as_of_date": date(2026, 12, 2),
        "resolved_intent": intent,
        "spec_version": "fixture-spec",
        "data_fingerprint": "fixture-data",
        "status": status,
        "base_snapshot_id": None,
    }


def test_snapshot_list_batches_only_page_metadata_and_legacy_runs(api):
    client, db, cur = api
    cur.fetchone.return_value = {"total": 3}
    cur.fetchall.side_effect = [
        [
            _snapshot(NEW, "rebalance_holding", "succeeded"),
            _snapshot(OLD, "single_instrument", None),
        ],
        [
            {
                "snapshot_id": NEW,
                "plan_index": 0,
                "plan_id": "z",
                "label": "原组合",
                "holding_count": 2,
            },
            {
                "snapshot_id": NEW,
                "plan_index": 1,
                "plan_id": "a",
                "label": None,
                "holding_count": 1,
            },
        ],
        [{"snapshot_id": OLD, "status": "succeeded"}],
    ]
    response = client.get("/v1/diagnosis/snapshots?page_size=20&limit=2")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert all(header in response.headers for header in SECURITY_HEADERS)
    data = response.json()["data"]
    assert data["pagination"] == {
        "page": 1,
        "page_size": 2,
        "total": 3,
        "total_pages": 2,
        "has_more": True,
    }
    new, old = data["items"]
    assert new == {
        "snapshot_id": str(NEW),
        "created_at": "2026-12-03T00:00:00Z",
        "as_of_date": "2026-12-02",
        "resolved_intent": "rebalance_holding",
        "report_mode": "compare",
        "spec_version": "fixture-spec",
        "data_fingerprint": "fixture-data",
        "run_status": "succeeded",
        "base_snapshot_id": None,
        "plans": [
            {"plan_id": "z", "label": "原组合", "holding_count": 2},
            {"plan_id": "a", "label": None, "holding_count": 1},
        ],
    }
    assert old["report_mode"] == "single_instrument"
    assert old["run_status"] == "partially_succeeded"

    (
        (tx_sql,),
        (count_sql, count_params),
        (page_sql, page_params),
        (plans_sql, plans_params),
        (
            runs_sql,
            runs_params,
        ),
    ) = [call.args for call in cur.execute.await_args_list]
    assert tx_sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
    assert "WHERE s.user_id = %s AND s.deleted_at IS NULL" in count_sql
    assert "WHERE s.user_id = %s" in page_sql and "AND s.deleted_at IS NULL" in page_sql
    assert count_params == (str(OWNER),) and page_params == (str(OWNER), 2, 0)
    assert "ORDER BY s.created_at DESC, s.snapshot_id DESC" in page_sql
    assert "jsonb_array_length(resolved_holdings)" in plans_sql
    assert "ORDER BY snapshot_id, plan_index" in plans_sql
    assert plans_params == ([NEW, OLD],)
    assert "DISTINCT ON (p.snapshot_id, p.plan_index)" in runs_sql
    assert "sr.created_at DESC NULLS LAST, sr.run_id DESC NULLS LAST" in runs_sql
    assert runs_params == ([OLD],)
    for query in (count_sql, page_sql, plans_sql, runs_sql):
        assert "payload" not in query
    db.transaction.assert_called_once_with()


def test_snapshot_list_out_of_range_keeps_total(api):
    client, db, cur = api
    cur.fetchone.return_value = {"total": 2}
    response = client.get("/v1/diagnosis/snapshots?page=4")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "items": [],
        "pagination": {"page": 4, "page_size": 20, "total": 2, "total_pages": 1, "has_more": False},
    }
    assert [call.args[0] for call in cur.execute.await_args_list] == [
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "SELECT count(*) AS total FROM diag.portfolio_snapshot s "
        "WHERE s.user_id = %s AND s.deleted_at IS NULL",
    ]
    db.transaction.assert_called_once_with()


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], "pending"),
        (["failed", None], "pending"),
        (["succeeded", "pending"], "pending"),
        ([None, "pending", "running"], "running"),
        (["failed", "failed"], "failed"),
        (["succeeded", "failed"], "partially_succeeded"),
    ],
)
def test_snapshot_list_derives_legacy_status_from_latest_plan_rows(api, runs, expected):
    client, _, cur = api
    cur.fetchone.return_value = {"total": 1}
    cur.fetchall.side_effect = [
        [_snapshot(OLD, "single_portfolio", None)],
        [
            {"snapshot_id": OLD, "plan_id": f"p{index}", "label": None, "holding_count": 1}
            for index in range(len(runs))
        ],
        [{"snapshot_id": OLD, "status": status} for status in runs],
    ]
    response = client.get("/v1/diagnosis/snapshots")
    assert response.status_code == 200
    assert response.json()["data"]["items"][0]["run_status"] == expected


@pytest.mark.parametrize("query", ["page=0", "page_size=101", "limit=101", "limit=bad"])
def test_snapshot_list_invalid_page_has_diagnosis_envelope(api, query):
    client, _, cur = api
    response = client.get(f"/v1/diagnosis/snapshots?{query}")
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["issues"][0]["path"] == f"/query/{query.split('=')[0]}"
    cur.execute.assert_not_called()


@pytest.mark.parametrize(
    ("snapshot_owner", "creator", "expected"),
    [
        (OWNER, OTHER, 200),
        (OTHER, OWNER, 403),
        (None, OWNER, 200),
        (None, OTHER, 403),
        (None, None, 403),
    ],
)
def test_revoke_owner_precedes_creator_with_anonymous_fallback(
    api, snapshot_owner, creator, expected
):
    client, db, cur = api
    first_read = {
        "snapshot_user_id": snapshot_owner,
        "created_by": creator,
        "token": "fixture",
        "revoked_at": None,
    }
    saved = {"token": "fixture", "revoked_at": NOW}
    cur.fetchone.side_effect = [first_read, saved, {**first_read, **saved}]
    response = client.delete("/v1/diagnosis/share/fixture")
    assert response.status_code == expected
    assert all(header in response.headers for header in SECURITY_HEADERS)
    assert "FOR UPDATE OF t" in cur.execute.await_args_list[0].args[0]
    db.transaction.assert_called_once_with()
    if expected == 403:
        assert response.json()["error"]["code"] == "forbidden"
        cur.execute.assert_awaited_once()
        return

    repeated = client.delete("/v1/diagnosis/share/fixture")
    assert repeated.status_code == 200
    assert (
        response.json()["data"]
        == repeated.json()["data"]
        == {
            "token": "fixture",
            "revoked_at": "2026-12-03T00:00:00Z",
        }
    )
    assert (
        repeated.headers["Cache-Control"]
        == response.headers["Cache-Control"]
        == "private, no-store"
    )
    assert (
        sum("UPDATE diag.share_token" in call.args[0] for call in cur.execute.await_args_list) == 1
    )


def test_revoke_missing_token(api):
    client, _, cur = api
    cur.fetchone.return_value = None
    response = client.delete("/v1/diagnosis/share/missing")
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "share token not found"
    cur.execute.assert_awaited_once()


@pytest.mark.parametrize(
    ("snapshot_owner", "expected"),
    [
        (OWNER, 200),
        (OTHER, 403),
        (None, 403),
    ],
)
def test_soft_delete_snapshot_ownership_idempotency_and_no_telemetry(
    api, monkeypatch: pytest.MonkeyPatch, snapshot_owner, expected
):
    """软删除校验归属、同事务联动撤销分享、重复删除幂等 200 且不写主动撤销埋点。"""
    from unittest.mock import AsyncMock

    from gr_api.services import telemetry as telemetry_svc

    recorded: list[dict] = []
    monkeypatch.setattr(
        telemetry_svc,
        "record_server_event_detached",
        AsyncMock(side_effect=lambda **kw: recorded.append(kw)),
    )

    client, db, cur = api
    first_read = {
        "snapshot_id": NEW,
        "user_id": snapshot_owner,
        "deleted_at": None,
    }
    saved = {"snapshot_id": NEW, "deleted_at": NOW}
    cur.fetchone.side_effect = [first_read, saved, {**first_read, **saved}]

    response = client.delete(f"/v1/diagnosis/snapshots/{NEW}")
    assert response.status_code == expected
    assert all(header in response.headers for header in SECURITY_HEADERS)
    assert "FOR UPDATE" in cur.execute.await_args_list[0].args[0]
    db.transaction.assert_called_once_with()

    if expected == 403:
        assert response.json()["error"]["code"] == "forbidden"
        cur.execute.assert_awaited_once()
        assert recorded == []
        return

    repeated = client.delete(f"/v1/diagnosis/snapshots/{NEW}")
    assert repeated.status_code == 200
    assert (
        response.json()["data"]
        == repeated.json()["data"]
        == {
            "snapshot_id": str(NEW),
            "deleted_at": "2026-12-03T00:00:00Z",
        }
    )
    assert set(response.json()["data"]) == {"snapshot_id", "deleted_at"}
    assert (
        repeated.headers["Cache-Control"]
        == response.headers["Cache-Control"]
        == "private, no-store"
    )
    sqls = [call.args[0] for call in cur.execute.await_args_list]
    assert sum("UPDATE diag.portfolio_snapshot" in s for s in sqls) == 1
    assert sum("UPDATE diag.share_token" in s for s in sqls) == 1
    assert recorded == []


def test_soft_delete_missing_snapshot(api):
    client, _, cur = api
    cur.fetchone.return_value = None
    response = client.delete(f"/v1/diagnosis/snapshots/{NEW}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert all(header in response.headers for header in SECURITY_HEADERS)
    cur.execute.assert_awaited_once()
