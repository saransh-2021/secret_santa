"""FastAPI JSON API application factory with security headers and stealth route mounting."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Protocol

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError

from backend.api import browser_api, failure
from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_RATE_LIMIT_WINDOW_SECONDS,
    ADMIN_SUBROUTE_EVENTS,
    API_PREFIX,
    HEADER_CACHE_CONTROL,
    ORGANIZER_SSE_HEARTBEAT_SECONDS,
    PBKDF2_ITERATIONS,
    SECURITY_RESPONSE_HEADERS,
)
from backend.database import DatabasePlugin, ManifestStorageError, build_database
from backend.email import EmailPlugin
from backend.routes.admin import build_admin_routers
from backend.routes.email_consumer import build_email_consumer_router
from backend.routes.public import build_probe_router, build_public_api_router
from backend.security.mfa import AdminAuthenticator
from backend.security.rate_limit import SlidingWindowRateLimiter
from backend.services.automation import AutomationSchedulerService
from backend.services.environment_settings import refresh_runtime_settings
from backend.services.guess_game import GuessGameService
from backend.services.keep_alive import SelfPingKeepAliveService
from backend.services.organizer_live import OrganizerLiveHub
from backend.settings import AppSettings, get_settings


class AutomationLifecycle(Protocol):
    """Lifecycle operations owned by an application automation service."""

    async def start(self) -> None:
        """Start automation work."""

    async def stop(self) -> None:
        """Stop automation work."""

    def wake(self) -> None:
        """Wake automation after external state changes."""


def create_app(
    *,
    settings: AppSettings | None = None,
    database: DatabasePlugin | None = None,
    email: EmailPlugin | None = None,
    admin_rate_limiter: SlidingWindowRateLimiter | None = None,
    admin_authenticator: AdminAuthenticator | None = None,
    keep_alive_service: SelfPingKeepAliveService | None = None,
    automation_service: AutomationLifecycle | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    sse_heartbeat_seconds: float = ORGANIZER_SSE_HEARTBEAT_SECONDS,
) -> FastAPI:
    """Create and configure the FastAPI JSON API and download application."""
    active_settings = settings or get_settings()
    active_database = database or build_database(active_settings)
    active_admin_limiter = admin_rate_limiter or SlidingWindowRateLimiter(
        max_attempts=ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=ADMIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    active_authenticator = admin_authenticator or AdminAuthenticator(settings=active_settings)
    active_keep_alive = keep_alive_service or SelfPingKeepAliveService.from_settings(
        active_settings
    )
    organizer_live_hub = OrganizerLiveHub(
        database=active_database,
        settings=active_settings,
    )
    active_automation = automation_service or AutomationSchedulerService(
        active_settings,
        database=active_database,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    guess_game = GuessGameService(
        active_settings,
        repository=active_database.manifests,
        pbkdf2_iterations=pbkdf2_iterations,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        """Connect the database and keep-alive on startup and stop them on shutdown."""
        await active_database.connect()
        try:
            await refresh_runtime_settings(active_settings, active_database)
            await active_automation.start()
            try:
                await active_keep_alive.start()
                try:
                    yield
                finally:
                    await active_keep_alive.stop()
            finally:
                try:
                    await organizer_live_hub.shutdown()
                finally:
                    await active_automation.stop()
        finally:
            await active_database.disconnect()

    app = FastAPI(
        title=active_settings.event_title,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def attach_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """Refresh runtime settings, then add security and session headers."""
        events_path = active_settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_EVENTS
        if request.url.path != events_path:
            try:
                await refresh_runtime_settings(active_settings, active_database)
            except ManifestStorageError:
                return failure(HTTPStatus.SERVICE_UNAVAILABLE, "Runtime settings are unavailable.")
        response = await call_next(request)
        if session := getattr(request.state, "admin_session", None):
            response.headers["X-Session-Seconds"] = str(
                active_authenticator.sessions.remaining_seconds(session)
            )
        for header_name, header_val in SECURITY_RESPONSE_HEADERS.items():
            if header_name == HEADER_CACHE_CONTROL and response.headers.get(
                "content-type", ""
            ).startswith("text/event-stream"):
                continue
            response.headers[header_name] = header_val
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError) -> Response:
        """Return a generic form error without echoing the rejected input."""
        return failure(HTTPStatus.UNPROCESSABLE_ENTITY, "Check your form fields.")

    probes = build_probe_router(settings=active_settings)
    email_consumer = build_email_consumer_router(
        settings=active_settings,
        database=active_database,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    public_api = build_public_api_router(
        settings=active_settings,
        repository=active_database.manifests,
        recovery_queue=active_database.recovery_queue,
        email=email,
        guess_game=guess_game,
        pbkdf2_iterations=pbkdf2_iterations,
        automation_wake=active_automation.wake,
    )
    admin_downloads, admin_api = build_admin_routers(
        settings=active_settings,
        database=active_database,
        repository=active_database.manifests,
        recovery_queue=active_database.recovery_queue,
        authenticator=active_authenticator,
        rate_limiter=active_admin_limiter,
        email=email,
        live_hub=organizer_live_hub,
        guess_game=guess_game,
        pbkdf2_iterations=pbkdf2_iterations,
        sse_heartbeat_seconds=sse_heartbeat_seconds,
        automation_wake=active_automation.wake,
    )
    app.state.guess_game_service = guess_game
    app.include_router(probes)
    app.include_router(email_consumer, prefix=API_PREFIX)
    app.include_router(public_api, prefix=API_PREFIX, dependencies=[Depends(browser_api)])
    app.include_router(admin_downloads, prefix=active_settings.admin_secret_path)
    app.include_router(
        admin_api,
        prefix=active_settings.admin_secret_path + API_PREFIX,
        dependencies=[Depends(browser_api)],
    )
    return app


def get_asgi_app() -> FastAPI:
    """Lazy ASGI entrypoint for the single Uvicorn worker."""
    return create_app()
