"""Bounded sliding-window rate limiter protecting /reveal and stealth admin login."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable

from fastapi import Request


class SlidingWindowRateLimiter:
    """In-memory bounded sliding-window rate limiter keyed by IP and/or account ID."""

    def __init__(
        self,
        *,
        max_attempts: int,
        window_seconds: float,
        max_tracked_keys: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_attempts < 1 or window_seconds <= 0:
            msg = "max_attempts must be >= 1 and window_seconds must be > 0."
            raise ValueError(msg)
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._max_tracked_keys = max_tracked_keys
        self._clock = clock
        self._buckets: dict[str, deque[float]] = {}

    def _prune_bucket(self, key: str, now: float) -> deque[float]:
        bucket = self._buckets.get(key)
        if bucket is None:
            return deque()
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._buckets.pop(key, None)
        return bucket

    def _evict_if_full(self, now: float) -> None:
        if len(self._buckets) < self._max_tracked_keys:
            return
        expired_keys = [
            key
            for key, bucket in self._buckets.items()
            if not bucket or bucket[-1] <= now - self._window_seconds
        ]
        for key in expired_keys:
            self._buckets.pop(key, None)
        if len(self._buckets) >= self._max_tracked_keys:
            oldest_key = next(iter(self._buckets))
            self._buckets.pop(oldest_key, None)

    def is_limited(self, key: str) -> bool:
        """Return True if key has already reached max_attempts within the active window."""
        now = self._clock()
        bucket = self._prune_bucket(key, now)
        return len(bucket) >= self._max_attempts

    def record_failure(self, key: str) -> None:
        """Record a failed authentication attempt against key."""
        now = self._clock()
        self._evict_if_full(now)
        bucket = self._prune_bucket(key, now)
        bucket.append(now)
        self._buckets[key] = bucket

    def reset(self, key: str) -> None:
        """Clear accumulated failures for key after a valid authentication if desired."""
        self._buckets.pop(key, None)


def extract_client_ip(request: Request) -> str:
    """Extract normalized client IP safely with bounded length."""
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        first_hop = forwarded.split(",")[0].strip()
        if first_hop:
            return first_hop[:64]
    if request.client is not None and request.client.host:
        return request.client.host[:64]
    return "unknown"
