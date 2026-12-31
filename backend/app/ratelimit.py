"""Per-workspace rate limiting for the LLM routes (G6, ADR-012).

Token bucket per workspace, in memory: one process = one limiter (not
distributed, not persisted — a restart resets the buckets). Fail-open: an
admission control must never be the reason a request fails.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException

from app import audit
from app.config import get_settings
from app.tenancy import TenantContext, require_tenant


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(self, rate_per_minute: float, burst: int, clock=time.monotonic) -> None:
        self.rate = max(float(rate_per_minute), 0.0) / 60.0  # tokens per second
        self.burst = max(int(burst), 1)
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
        """(allowed, retry_after_seconds). rate == 0 disables the limiter."""
        if self.rate <= 0:
            return True, 0.0
        now = self._clock()
        with self._lock:
            b = self._buckets.get(key)
            if b is None:
                b = _Bucket(float(self.burst), now)
                self._buckets[key] = b
            b.tokens = min(float(self.burst), b.tokens + (now - b.updated) * self.rate)
            b.updated = now
            if b.tokens >= cost:
                b.tokens -= cost
                return True, 0.0
            return False, (cost - b.tokens) / self.rate


_limiter: RateLimiter | None = None


def get_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        s = get_settings()
        _limiter = RateLimiter(s.ratelimit_chat_per_minute, s.ratelimit_burst)
    return _limiter


def reset_for_testing() -> None:
    global _limiter
    _limiter = None


def require_chat_capacity(ctx: TenantContext = Depends(require_tenant)) -> TenantContext:
    """Drop-in replacement of ``require_tenant`` on the LLM routes."""
    try:
        allowed, retry_after = get_limiter().allow(ctx.workspace_id)
    except Exception:  # noqa: BLE001 — fail-open
        return ctx
    if allowed:
        return ctx
    wait = int(retry_after) + 1
    audit.record("chat.rate_limited", workspace_id=ctx.workspace_id, user_id=ctx.user,
                 status="denied", retry_after_s=wait)
    raise HTTPException(status_code=429, detail="Too many requests, retry later",
                        headers={"Retry-After": str(wait)})
