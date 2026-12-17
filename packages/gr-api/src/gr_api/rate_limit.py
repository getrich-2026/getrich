"""内测单进程、单实例限流。重启丢失计数，多实例需迁至 Redis 原子限流。"""

from __future__ import annotations

import math
import time
from collections import deque
from ipaddress import ip_address
from threading import Lock

from fastapi import Request


class SlidingWindowRateLimiter:
    """按 IP 记录单调时钟秒数。空间上限为 max_keys × limit。"""

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 10000) -> None:
        if limit <= 0 or window_seconds <= 0 or max_keys <= 0:
            raise ValueError("rate limiter parameters must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check_and_record(self, ip: str) -> int | None:
        """放行返回 None，拒绝返回至少一秒的等待时间。仅满容量新键需扫描全部桶。"""
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            if ip not in self._buckets and len(self._buckets) >= self.max_keys:
                expired = [k for k, hits in self._buckets.items() if hits[-1] <= cutoff]
                for key in expired:
                    del self._buckets[key]
                if not expired:
                    # 新地址必须等到至少一个桶的最后一条记录过期。
                    earliest = min(hits[-1] for hits in self._buckets.values())
                    return max(1, math.ceil(earliest + self.window_seconds - now))
            hits = self._buckets.setdefault(ip, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, math.ceil(hits[0] + self.window_seconds - now))
            hits.append(now)
            return None


def resolve_client_ip(request: Request, trust_proxy_headers: bool) -> str:
    """仅在可信代理覆盖客户端自带头时启用解析，否则使用 ASGI 提供的地址。"""
    candidates: list[str] = []
    if trust_proxy_headers:
        candidates.extend(
            [
                request.headers.get("x-real-ip", ""),
                request.headers.get("x-forwarded-for", "").partition(",")[0],
            ]
        )
    if request.client:
        candidates.append(request.client.host)
    for raw in candidates:
        if "%" in raw:  # 禁止用可任意变化的 IPv6 区域标识分桶。
            continue
        try:
            address = ip_address(raw.strip())
        except ValueError:
            continue
        return str(address.ipv4_mapped or address) if address.version == 6 else str(address)
    return "unknown"
