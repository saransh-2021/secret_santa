"""TDD tests for GET /ping and the 10-minute Render keep-alive self-ping service."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from backend.constants import (
    PING_RESPONSE_TEXT,
    ROUTE_PING,
    SELF_PING_INTERVAL_SECONDS,
    AppEnv,
)
from backend.main import create_app
from backend.models.domain import DrawManifest, ParticipantInput
from backend.services.keep_alive import (
    SelfPingKeepAliveService,
    resolve_validated_ping_url,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryCommittedStore, InMemoryDatabasePlugin, InMemoryDriver


class _ReadCountingStore(InMemoryCommittedStore):
    """Committed store double that counts how many reads it serves."""

    def __init__(self) -> None:
        """Start with a zero read count."""
        super().__init__()
        self.reads = 0

    async def read_active_draw(self) -> DrawManifest | None:
        """Count the focused draw read, then return the stored draw."""
        self.reads += 1
        return await super().read_active_draw()

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Count the focused signup read, then return stored registrations."""
        self.reads += 1
        return await super().read_registrations()


def test_ping_constants_and_url_validation_anti_ssrf() -> None:
    """Validate APP_URL protocol/credential checks and canonical /ping target normalization."""
    assert ROUTE_PING == "/ping"
    assert PING_RESPONSE_TEXT == "pong"
    assert SELF_PING_INTERVAL_SECONDS == 600.0

    # Empty URL disables self-ping cleanly (local dev)
    assert resolve_validated_ping_url("") is None
    assert resolve_validated_ping_url("   ") is None

    # Valid URLs normalize path/query/trailing slashes strictly to <origin>/ping
    assert (
        resolve_validated_ping_url("https://secret-santa-portal.onrender.com/")
        == "https://secret-santa-portal.onrender.com/ping"
    )
    assert (
        resolve_validated_ping_url("https://secret-santa-portal.onrender.com/some/extra?x=1")
        == "https://secret-santa-portal.onrender.com/ping"
    )
    assert (
        resolve_validated_ping_url("http://127.0.0.1:8000", require_https=False)
        == "http://127.0.0.1:8000/ping"
    )

    # LIVE mode requires https://
    assert (
        resolve_validated_ping_url("http://secret-santa.onrender.com", require_https=True) is None
    )

    # Invalid schemes, missing hosts, or embedded credentials fail closed (return None)
    for invalid_url in (
        "ftp://secret-santa.onrender.com",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "not-a-url",
        "https://",
        "https://user:secretpass@secret-santa.onrender.com",
    ):
        assert resolve_validated_ping_url(invalid_url) is None


async def test_public_ping_endpoint_returns_pong_and_forbids_admin_collision() -> None:
    """GET /ping returns 200 'pong' with security headers, and ADMIN_SECRET_PATH rejects /ping."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AppSettings(admin_secret_path="/ping")

    store = _ReadCountingStore()
    settings = AppSettings(app_env=AppEnv.TEST)
    app = create_app(
        settings=settings, database=InMemoryDatabasePlugin(driver=InMemoryDriver(store=store))
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/ping")
        assert resp.status_code == 200
        assert resp.text == "pong"
        assert resp.headers["x-content-type-options"] == "nosniff"
        # GET /ping must never touch storage
        assert store.reads == 0
        assert store.manifest_writes + store.registration_writes == 0


async def test_self_ping_service_disabled_when_app_url_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When neither APP_URL nor RENDER_EXTERNAL_URL is set, no background task is spawned."""
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    settings = AppSettings(app_env=AppEnv.TEST, app_url="")
    service = SelfPingKeepAliveService.from_settings(settings)
    assert service.ping_url is None

    await service.start()
    try:
        assert service.is_running is False
    finally:
        await service.stop()


async def test_app_lifespan_starts_and_stops_automation_service() -> None:
    """Automation uses the application lifespan and is always stopped on shutdown."""

    class _Automation:
        def __init__(self) -> None:
            self.started = 0
            self.stopped = 0

        async def start(self) -> None:
            self.started += 1

        async def stop(self) -> None:
            self.stopped += 1

        def wake(self) -> None:
            return None

    automation = _Automation()
    app = create_app(
        settings=AppSettings(app_env=AppEnv.TEST),
        database=InMemoryDatabasePlugin(),
        automation_service=automation,
    )

    async with app.router.lifespan_context(app):
        assert automation.started == 1
        assert automation.stopped == 0
    assert automation.stopped == 1


async def test_self_ping_periodic_loop_render_fallback_and_fault_tolerance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic worker pings <RENDER_EXTERNAL_URL>/ping, survives errors, and stops cleanly."""
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://santa-render-auto.onrender.com")
    settings = AppSettings(
        app_env=AppEnv.TEST,
        app_url="",
        self_ping_interval_seconds=0.03,
    )

    ping_hits: list[str] = []
    fail_first = True

    def mock_ping_handler(request: httpx.Request) -> httpx.Response:
        """Record each ping, failing the first one with a network error."""
        nonlocal fail_first
        ping_hits.append(str(request.url))
        if fail_first:
            fail_first = False
            raise httpx.ConnectError("Simulated transient network hiccup")
        return httpx.Response(200, text="pong")

    service = SelfPingKeepAliveService.from_settings(
        settings,
        transport=httpx.MockTransport(mock_ping_handler),
    )
    assert service.ping_url == "https://santa-render-auto.onrender.com/ping"

    app = create_app(
        settings=settings,
        database=InMemoryDatabasePlugin(),
        keep_alive_service=service,
    )

    async with app.router.lifespan_context(app):
        assert service.is_running is True
        for _ in range(30):
            if len(ping_hits) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(ping_hits) >= 2
        assert all(url == "https://santa-render-auto.onrender.com/ping" for url in ping_hits)
        pooled_client = service._client
        assert pooled_client is not None
        assert pooled_client.is_closed is False

    # Lifespan exit stops background task and closes pooled HTTP client cleanly
    assert service.is_running is False
    assert pooled_client.is_closed is True
    assert service._client is None
