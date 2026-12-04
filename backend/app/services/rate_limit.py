"""Tiny in-process, per-user sliding-window rate limiter.

Sized for a single-process deployment with a handful of users. It protects the
paid OpenAI/Tavily/Unsplash calls from runaway clients; it is not a substitute
for edge rate limiting if the service is ever scaled to several workers.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import Depends, HTTPException

from app.services.auth import AuthUser, require_user

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def check_rate(bucket: str, user_id: str, limit: int, window_s: float) -> None:
    now = time.monotonic()
    with _lock:
        q = _hits[(bucket, user_id)]
        while q and now - q[0] > window_s:
            q.popleft()
        if len(q) >= limit:
            retry = max(1, int(window_s - (now - q[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please slow down and try again shortly.",
                headers={"Retry-After": str(retry)},
            )
        q.append(now)


def reset_rate_limits() -> None:
    with _lock:
        _hits.clear()


def rate_limited(bucket: str, limit: int, window_s: float = 60.0) -> Callable[..., AuthUser]:
    """FastAPI dependency: authenticates the caller and enforces `limit` per window."""

    def _dep(user: AuthUser = Depends(require_user)) -> AuthUser:
        check_rate(bucket, user.user_id, limit, window_s)
        return user

    return _dep
