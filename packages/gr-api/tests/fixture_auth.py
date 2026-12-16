"""离线测试按应用显式替换活跃状态查询，保留 JWT 校验和依赖缓存。"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

from gr_api.deps import get_active_user_checker


if TYPE_CHECKING:
    from fastapi import FastAPI
    from gr_api.deps import ActiveUserChecker


def override_active_user(app: FastAPI, *, active: bool = True) -> AsyncMock:
    checker = AsyncMock(return_value=active)

    async def factory() -> ActiveUserChecker:
        return checker

    app.dependency_overrides[get_active_user_checker] = factory
    return checker
