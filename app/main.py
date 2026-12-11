"""FastAPI SSR application factory with security headers and stealth route mounting."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from app.constants import (
    ADMIN_RATE_LIMIT_MAX_ATTEMPTS,
    ADMIN_RATE_LIMIT_WINDOW_SECONDS,
    PBKDF2_ITERATIONS,
    REVEAL_RATE_LIMIT_MAX_ATTEMPTS,
    REVEAL_RATE_LIMIT_WINDOW_SECONDS,
    SECURITY_RESPONSE_HEADERS,
)
from app.repositories.gist_store import BaseManifestRepository, build_manifest_repository
from app.routes.admin import build_admin_router
from app.routes.public import build_public_router
from app.security.mfa import AdminAuthenticator
from app.security.rate_limit import SlidingWindowRateLimiter
from app.services.keep_alive import SelfPingKeepAliveService
from app.settings import AppSettings, get_settings


def create_app(
    *,
    settings: AppSettings | None = None,
    repository: BaseManifestRepository | None = None,
    reveal_rate_limiter: SlidingWindowRateLimiter | None = None,
    admin_rate_limiter: SlidingWindowRateLimiter | None = None,
    admin_authenticator: AdminAuthenticator | None = None,
    keep_alive_service: SelfPingKeepAliveService | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> FastAPI:
    """Create and configure the FastAPI SSR application."""
    active_settings = settings or get_settings()
    active_repo = repository or build_manifest_repository(active_settings)
    active_reveal_limiter = reveal_rate_limiter or SlidingWindowRateLimiter(
        max_attempts=REVEAL_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=REVEAL_RATE_LIMIT_WINDOW_SECONDS,
    )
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
        await active_keep_alive.start()
        try:
            yield
        finally:
            await active_keep_alive.stop()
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
        for header_name, header_val in SECURITY_RESPONSE_HEADERS.items():
            response.headers[header_name] = header_val
        return response

    app.include_router(
        build_public_router(
            settings=active_settings,
            repository=active_repo,
            rate_limiter=active_reveal_limiter,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    )
    app.include_router(
        build_admin_router(
            settings=active_settings,
            repository=active_repo,
            authenticator=active_authenticator,
            rate_limiter=active_admin_limiter,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    )
    return app


def get_asgi_app() -> FastAPI:
    """Lazy ASGI entrypoint for uvicorn (`uvicorn app.main:get_asgi_app --factory`)."""
    return create_app()
