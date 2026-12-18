"""In-process rate limiting (one Render worker) built on the `limits` library used by slowapi."""
from __future__ import annotations

from limits import parse
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter

from app.core.config import get_settings
from app.core.errors import AppError

_storage = MemoryStorage()
_limiter = MovingWindowRateLimiter(_storage)


def hit(bucket: str, key: str, rate: str) -> None:
    if not get_settings().RATE_LIMIT_ENABLED:
        return
    item = parse(rate)
    if not _limiter.hit(item, bucket, key):
        raise AppError("RATE_LIMITED", "Too many requests, slow down")


def reset() -> None:
    _storage.reset()
