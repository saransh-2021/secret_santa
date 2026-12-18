"""Shared limits for outbound HTTP calls made by the backend."""

import httpx

from backend.constants import (
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
)


def outbound_timeout(read: float = HTTP_READ_TIMEOUT) -> httpx.Timeout:
    """Bound every outbound call by the shared connect, write and pool limits."""
    return httpx.Timeout(
        connect=HTTP_CONNECT_TIMEOUT, read=read, write=HTTP_WRITE_TIMEOUT, pool=HTTP_POOL_TIMEOUT
    )
