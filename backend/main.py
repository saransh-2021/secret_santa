"""FastAPI SSR application factory with security headers and stealth route mounting."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http import HTTPStatus

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError

from backend.api import api_request, browser_api, failure
from backend.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_RATE_LIMIT_WINDOW_SECONDS,
    API_PREFIX,
    PBKDF2_ITERATIONS,
    SECURITY_RESPONSE_HEADERS,
)
from backend.repositories.base import BaseManifestRepository
from backend.repositories.factory import build_manifest_repository
from backend.security.mfa import AdminAuthenticator
from backend.security.rate_limit import SlidingWindowRateLimiter
from backend.services.keep_alive import SelfPingKeepAliveService
from backend.settings import AppSettings, get_settings
from legacy.routes.admin import build_admin_router
from legacy.routes.public import build_public_router


def create_app(
    *,
    settings: AppSettings | None = None,
    repository: BaseManifestRepository | None = None,
    admin_rate_limiter: SlidingWindowRateLimiter | None = None,
    admin_authenticator: AdminAuthenticator | None = None,
    keep_alive_service: SelfPingKeepAliveService | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> FastAPI:
    """Create and configure the FastAPI SSR application."""
    active_settings = settings or get_settings()
    active_repo = repository or build_manifest_repository(active_settings)
    active_admin_limiter = admin_rate_limiter or SlidingWindowRateLimiter(
        max_attempts=ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=ADMIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    active_authenticator = admin_authenticator or AdminAuthenticator(settings=active_settings)
    active_keep_alive = keep_alive_service or SelfPingKeepAliveService.from_settings(
        active_settings
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await active_repo.start_background_sync()
        try:
            await active_keep_alive.start()
            try:
                yield
            finally:
                await active_keep_alive.stop()
        finally:
            await active_repo.stop_background_sync()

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
        response = await call_next(request)
        if session := getattr(request.state, "admin_session", None):
            response.headers["X-Session-Seconds"] = str(
                active_authenticator.sessions.remaining_seconds(session)
            )
        for header_name, header_val in SECURITY_RESPONSE_HEADERS.items():
            response.headers[header_name] = header_val
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if api_request(request):
            return failure(HTTPStatus.UNPROCESSABLE_ENTITY, "Check your form fields.")
        return await request_validation_exception_handler(request, exc)

    public = build_public_router(
        settings=active_settings,
        repository=active_repo,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    organizer = build_admin_router(
        settings=active_settings,
        repository=active_repo,
        authenticator=active_authenticator,
        rate_limiter=active_admin_limiter,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    for router, root in ((public, ""), (organizer, active_settings.admin_secret_path)):
        app.include_router(router, prefix=root)
        app.include_router(router, prefix=root + API_PREFIX, dependencies=[Depends(browser_api)])
    return app


def get_asgi_app() -> FastAPI:
    """Lazy ASGI entrypoint for the single Uvicorn worker."""
    return create_app()
