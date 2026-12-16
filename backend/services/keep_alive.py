"""Periodic Render keep-alive self-ping service targeting GET /ping every 10 minutes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from http import HTTPStatus
from urllib.parse import urlsplit

import httpx

from backend.constants import (
    HTTP_CONNECT_TIMEOUT,
    HTTP_POOL_TIMEOUT,
    HTTP_READ_TIMEOUT,
    HTTP_WRITE_TIMEOUT,
    ROUTE_PING,
    SELF_PING_INTERVAL_SECONDS,
)
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


def resolve_validated_ping_url(
    raw_base_url: str,
    *,
    require_https: bool = False,
) -> str | None:
    """Validate APP_URL against SSRF/credential leaks and build canonical <origin>/ping URL."""
    cleaned = raw_base_url.strip()
    if not cleaned:
        return None
    if any(ch in cleaned for ch in ("\r", "\n", "\t", " ")):
        logger.warning("Invalid APP_URL containing whitespace/control characters; self-ping off.")
        return None

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        logger.warning("Malformed APP_URL; keep-alive self-ping disabled.", exc_info=True)
        return None

    scheme = parsed.scheme.lower()
    allowed_schemes = ("https",) if require_https else ("https", "http")
    if scheme not in allowed_schemes:
        logger.warning("Invalid APP_URL protocol '%s'; keep-alive self-ping disabled.", scheme)
        return None

    if parsed.username is not None or parsed.password is not None:
        logger.warning("APP_URL must not contain credentials; keep-alive self-ping disabled.")
        return None

    if not parsed.hostname or not parsed.netloc:
        logger.warning("APP_URL missing hostname; keep-alive self-ping disabled.")
        return None

    try:
        _ = parsed.port
    except ValueError:
        logger.warning(
            "APP_URL contains invalid port; keep-alive self-ping disabled.", exc_info=True
        )
        return None

    return f"{scheme}://{parsed.netloc}{ROUTE_PING}"


class SelfPingKeepAliveService:
    """Async background task pinging <APP_URL>/ping on a fixed interval to prevent Render sleep."""

    def __init__(
        self,
        *,
        ping_url: str | None,
        interval_seconds: float = SELF_PING_INTERVAL_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._ping_url = ping_url
        self._interval_seconds = interval_seconds
        self._transport = transport
        self._timeout = httpx.Timeout(
            connect=HTTP_CONNECT_TIMEOUT,
            read=HTTP_READ_TIMEOUT,
            write=HTTP_WRITE_TIMEOUT,
            pool=HTTP_POOL_TIMEOUT,
        )
        self._client: httpx.AsyncClient | None = None
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
                follow_redirects=False,
            )
        return self._client

    @classmethod
    def from_settings(
        cls,
        settings: AppSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> SelfPingKeepAliveService:
        """Build keep-alive service from typed AppSettings (auto-detecting Render URL)."""
        ping_url = resolve_validated_ping_url(
            settings.effective_self_ping_base_url,
            require_https=settings.is_live,
        )
        return cls(
            ping_url=ping_url,
            interval_seconds=settings.self_ping_interval_seconds,
            transport=transport,
        )

    @property
    def ping_url(self) -> str | None:
        """Return validated target /ping URL or None when disabled."""
        return self._ping_url

    @property
    def is_running(self) -> bool:
        """Return True while the periodic self-ping task is active."""
        return self._task is not None and not self._task.done()

    async def ping_once(self) -> bool:
        """Dispatch a single bounded GET request to /ping without following redirects."""
        if self._ping_url is None:
            return False
        client = self._get_client()
        try:
            response = await client.get(self._ping_url)
            if response.status_code == HTTPStatus.OK:
                logger.info("Pinged %s — keep-alive active", self._ping_url)
                return True
            logger.warning(
                "Keep-alive ping to %s returned HTTP %s",
                self._ping_url,
                response.status_code,
            )
            return False
        except httpx.HTTPError as exc:
            logger.warning("Keep-alive self-ping failed (%s)", type(exc).__name__, exc_info=True)
            return False

    async def _worker(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._interval_seconds,
                )
            if stop_event.is_set():
                break
            await self.ping_once()

    async def start(self) -> None:
        """Start periodic keep-alive task if a valid APP_URL / RENDER_EXTERNAL_URL is present."""
        if self._ping_url is None:
            logger.info("APP_URL not set — keep-alive self-ping disabled (fine for local dev)")
            return
        if self.is_running:
            return
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        self._task = asyncio.create_task(self._worker(stop_event))
        logger.info(
            "Self-ping keep-alive scheduled every %.0fs -> %s",
            self._interval_seconds,
            self._ping_url,
        )

    async def close(self) -> None:
        """Close persistent pooled HTTP client if initialized."""
        client = self._client
        if client is not None:
            try:
                await client.aclose()
            finally:
                self._client = None

    async def stop(self) -> None:
        """Cleanly cancel periodic keep-alive task and close HTTP client in finally."""
        try:
            if self._stop_event is not None:
                self._stop_event.set()
            if self._task is not None:
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._task
                finally:
                    self._task = None
            self._stop_event = None
        finally:
            await self.close()
