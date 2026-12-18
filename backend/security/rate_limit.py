"""Bounded sliding-window rate limiter protecting stealth admin login."""

from __future__ import annotations

import ipaddress
import time
from collections import deque
from collections.abc import Callable

from fastapi import Request

from backend.constants import DEFAULT_RATE_LIMIT_MAX_KEYS, MAX_CLIENT_IP_LENGTH


class SlidingWindowRateLimiter:
    """In-memory bounded sliding-window rate limiter keyed by IP and/or account ID."""

    def __init__(
        self,
        *,
        max_attempts: int,
        window_seconds: float,
        max_tracked_keys: int = DEFAULT_RATE_LIMIT_MAX_KEYS,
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

    def configure(self, *, max_attempts: int, window_seconds: float) -> None:
        """Apply validated runtime limits without discarding tracked request history."""
        if max_attempts < 1 or window_seconds <= 0:
            raise ValueError("Rate limits must be positive.")
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds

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


def extract_client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool = False,
) -> str:
    """Extract normalized client IP safely without trusting spoofable headers by default."""
    if trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "").strip()
        if forwarded:
            for raw_hop in reversed(forwarded.split(",")):
                candidate = raw_hop.strip()
                if not candidate:
                    continue
                try:
                    normalized = str(ipaddress.ip_address(candidate))
                    return normalized[:MAX_CLIENT_IP_LENGTH]
                except ValueError:
                    continue
    if request.client is not None and request.client.host:
        return request.client.host[:MAX_CLIENT_IP_LENGTH]
    return "unknown"
