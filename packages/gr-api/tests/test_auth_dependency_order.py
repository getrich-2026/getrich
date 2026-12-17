"""A09：认证必须先于业务连接，避免在单槽池里等待自己持有的连接。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from gr_api.config import load_api_settings
from gr_api.deps import (
    get_current_user,
    get_db,
    require_admin,
    require_diagnosis_user,
    require_user,
)
from gr_api.main import create_app
from gr_api.routers.diagnosis import get_diagnosis_db
from gr_tools.config import Environment


# 既有回测 SSE 在流内另借连接，生命周期不属于本批次。仅排除这三条历史路径。
_BACKTEST_STREAMS = {
    "/v1/backtest-jobs/{job_id}/events",
    "/v1/backtest-sweeps/{sweep_id}/events",
    "/v1/backtest-walk-forwards/{walk_forward_id}/events",
}


def _execution_order(node: Dependant) -> Iterator[object]:
    for child in node.dependencies:
        yield from _execution_order(child)
    yield node.call


def _check_order(app: FastAPI) -> set[str]:
    checked = set()
    # 展开 include_router 的惰性路由，保留挂载前缀与路由级依赖。
    for context in iter_route_contexts(app.routes):
        path = context.path
        if not isinstance(context.route, APIRoute) or not path or path in _BACKTEST_STREAMS:
            continue
        order = list(_execution_order(context.dependant))
        # 同一个子依赖会由 FastAPI 缓存。每类认证首次执行都应早于首次借连接。
        auth = [
            order.index(fn)
            for fn in (get_current_user, require_diagnosis_user, require_user, require_admin)
            if fn in order
        ]
        db = [order.index(fn) for fn in (get_db, get_diagnosis_db) if fn in order]
        if auth and db:
            assert max(auth) < min(db), (
                f"{context.methods} {path} borrows a connection before authentication"
            )
            checked.add(path)
    return checked


@pytest.mark.parametrize("only", [True, False])
def test_auth_before_business_db(tmp_path: Path, only: bool) -> None:
    env = Environment(tmp_path, {"GETRICH_V1_DIAGNOSIS_ONLY": str(only).lower()})
    checked = _check_order(create_app(load_api_settings(env)))
    assert {
        "/v1/diagnosis/snapshots",
        "/v1/diagnosis/snapshots/{snapshot_id}",
        "/v1/diagnosis/share/{token}",
        "/v1/telemetry/events",
        "/v1/user/orders",
    } <= checked
    assert ("/v1/backtest-jobs" in checked) is not only


def test_guard_rejects_nested_db_before_auth() -> None:
    app = FastAPI()

    async def nested(db: object = Depends(get_diagnosis_db, scope="function")) -> None:
        return None

    @app.get("/bad-order", dependencies=[Depends(nested, scope="function")])
    async def broken(uid: str = Depends(require_admin)) -> str:
        return uid

    with pytest.raises(AssertionError, match="/bad-order"):
        _check_order(app)


def test_guest_allowlist_is_explicit(tmp_path: Path) -> None:
    """遍历完整业务路由，确保流式与无业务连接端点也遵守游客白名单。"""
    app = create_app(
        load_api_settings(Environment(tmp_path, {"GETRICH_V1_DIAGNOSIS_ONLY": "false"}))
    )
    for context in iter_route_contexts(app.routes):
        path = context.path
        if not isinstance(context.route, APIRoute) or not path:
            continue
        dependencies = list(_execution_order(context.dependant))
        if path == "/v1/diagnosis/share/{token}/report":
            assert not any(fn in dependencies for fn in (require_diagnosis_user, get_current_user))
        elif path.startswith("/v1/diagnosis/") or path == "/v1/telemetry/events":
            assert require_diagnosis_user in dependencies, path
            assert get_current_user not in dependencies, path
        else:
            assert require_diagnosis_user not in dependencies, path
