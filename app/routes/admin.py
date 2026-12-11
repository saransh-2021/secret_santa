"""Stealth Admin Portal routes mounted strictly at settings.admin_secret_path."""

from __future__ import annotations

import asyncio
import logging
import re

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_LOGOUT,
    ParticipantStatus,
)
from app.models.domain import DrawManifest
from app.repositories.gist_store import BaseManifestRepository, ManifestStorageError
from app.routes.templating import create_jinja_templates
from app.security.mfa import AdminAuthenticator
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.services.excel_io import export_unrevealed_excel_bytes
from app.settings import AppSettings

logger = logging.getLogger(__name__)
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_SAFE_DRAW_RE = re.compile(r"[^A-Za-z0-9_-]+")


def build_admin_router(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    authenticator: AdminAuthenticator,
    rate_limiter: SlidingWindowRateLimiter,
) -> APIRouter:
    """Create stealth admin router mounted at settings.admin_secret_path."""
    router = APIRouter(prefix=settings.admin_secret_path)
    templates = create_jinja_templates()
    download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}"
    logout_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_LOGOUT}"

    def _is_authenticated(request: Request) -> bool:
        cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        return authenticator.sessions.verify_session_token(cookie_val)

    async def _sync_and_get_live_manifest() -> DrawManifest | None:
        if repository.is_dirty:
            manifest = await repository.fetch_manifest()
            try:
                await repository.flush()
            except ManifestStorageError:
                logger.warning("Transient Gist error during admin flush; serving cached state.")
            return manifest
        return await repository.refresh_if_clean()

    @router.get("", response_class=HTMLResponse)
    async def admin_entry(request: Request) -> Response:
        if not _is_authenticated(request):
            return templates.TemplateResponse(
                request=request,
                name="admin_login.html",
                status_code=200,
                context={
                    "settings": settings,
                    "error_message": None,
                },
            )
        manifest = await _sync_and_get_live_manifest()
        total_count = len(manifest.entries) if manifest else 0
        revealed_count = (
            sum(1 for e in manifest.entries if e.status == ParticipantStatus.REVEALED)
            if manifest
            else 0
        )
        pending_count = (
            sum(1 for e in manifest.entries if e.status == ParticipantStatus.PENDING)
            if manifest
            else 0
        )
        fallback_count = (
            sum(1 for e in manifest.entries if e.status == ParticipantStatus.FALLBACK_SENT)
            if manifest
            else 0
        )
        integrity_ok = manifest.verify_integrity() if manifest else False

        return templates.TemplateResponse(
            request=request,
            name="admin_dashboard.html",
            status_code=200,
            context={
                "settings": settings,
                "manifest": manifest,
                "total_count": total_count,
                "revealed_count": revealed_count,
                "pending_count": pending_count,
                "fallback_count": fallback_count,
                "integrity_ok": integrity_ok,
                "download_url": download_url,
                "logout_url": logout_url,
            },
        )

    @router.post("", response_class=HTMLResponse)
    async def admin_login(
        request: Request,
        admin_pin: str = Form(default=""),
        totp_code: str = Form(default=""),
    ) -> Response:
        client_ip = extract_client_ip(request)
        rate_key = f"admin_login_ip:{client_ip}"
        if rate_limiter.is_limited(rate_key):
            return templates.TemplateResponse(
                request=request,
                name="admin_login.html",
                status_code=429,
                context={
                    "settings": settings,
                    "error_message": ("Too many failed organizer login attempts. Try again later."),
                },
            )

        if not authenticator.authenticate(
            candidate_pin=admin_pin,
            candidate_totp=totp_code,
        ):
            rate_limiter.record_failure(rate_key)
            return templates.TemplateResponse(
                request=request,
                name="admin_login.html",
                status_code=401,
                context={
                    "settings": settings,
                    "error_message": "Invalid Admin PIN or Authenticator TOTP code.",
                },
            )

        session_token = authenticator.sessions.create_session_token()
        redirect = RedirectResponse(url=settings.admin_secret_path, status_code=303)
        redirect.set_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            value=session_token,
            max_age=ADMIN_SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="strict",
            secure=settings.is_live,
            path=settings.admin_secret_path,
        )
        return redirect

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED)
    async def download_unrevealed_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(status_code=404, content={"detail": "No active draw manifest"})

        xlsx_bytes = await asyncio.to_thread(export_unrevealed_excel_bytes, manifest)
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:48]
        filename = f"unrevealed_{safe_draw}.xlsx"
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    @router.post(ADMIN_SUBROUTE_LOGOUT)
    async def admin_logout() -> Response:
        redirect = RedirectResponse(url=settings.admin_secret_path, status_code=303)
        redirect.delete_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            path=settings.admin_secret_path,
        )
        return redirect

    return router
