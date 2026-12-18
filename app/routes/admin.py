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
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    PBKDF2_ITERATIONS,
    ParticipantStatus,
)
from app.models.domain import DrawManifest
from app.repositories.gist_store import BaseManifestRepository, ManifestStorageError
from app.routes.templating import create_jinja_templates
from app.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.security.mfa import AdminAuthenticator
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.services.excel_io import (
    export_pairings_excel_bytes,
    export_undispatched_excel_bytes,
    export_unrevealed_excel_bytes,
)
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
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> APIRouter:
    """Create stealth admin router mounted at settings.admin_secret_path."""
    router = APIRouter(prefix=settings.admin_secret_path)
    templates = create_jinja_templates()
    download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}"
    undispatched_download_url = (
        f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}"
    )
    pairings_page_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"
    pairings_download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"
    logout_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_LOGOUT}"
    cached_pairings: dict[str, dict[str, tuple[str, str]]] = {}

    def _decrypt_pairings_sync(manifest: DrawManifest) -> dict[str, tuple[str, str]]:
        master_key = settings.master_encryption_key.get_secret_value()
        resolved: dict[str, tuple[str, str]] = {}
        for entry in manifest.entries:
            aad = build_entry_aad(manifest.draw_id, entry.giver_id)
            payload = decrypt_recipient_payload(
                entry.fallback_encrypted_blob,
                master_key,
                iterations=pbkdf2_iterations,
                associated_data=aad,
            )
            if not verify_match_commitment_hash(
                expected_hash=entry.match_commitment_hash,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                payload=payload,
                salt_hex=entry.commitment_salt_hex,
            ):
                msg = f"Commitment verification failed for giver '{entry.giver_id}'."
                raise CryptoDecryptionError(msg)
            resolved[entry.giver_id] = (payload.name, payload.email)
        return resolved

    async def _resolve_pairings(manifest: DrawManifest) -> dict[str, tuple[str, str]]:
        existing = cached_pairings.get(manifest.manifest_hash)
        if existing is not None:
            return existing
        decrypted = await asyncio.to_thread(_decrypt_pairings_sync, manifest)
        if len(cached_pairings) >= 4:
            cached_pairings.clear()
        cached_pairings[manifest.manifest_hash] = decrypted
        return decrypted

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
                "dispatched_yes_count": sum(
                    1 for entry in manifest.entries if entry.dispatched is True
                )
                if manifest
                else 0,
                "not_dispatched_count": sum(
                    1 for entry in manifest.entries if entry.dispatched is not True
                )
                if manifest
                else 0,
                "integrity_ok": integrity_ok,
                "download_url": download_url,
                "undispatched_download_url": undispatched_download_url,
                "pairings_page_url": pairings_page_url,
                "pairings_download_url": pairings_download_url,
                "logout_url": logout_url,
            },
        )

    @router.get(ADMIN_SUBROUTE_PAIRINGS_PAGE, response_class=HTMLResponse)
    async def admin_pairings_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        if not settings.reveal_day_pairings_enabled:
            return JSONResponse(
                status_code=403,
                content={"detail": "Reveal day pairings feature flag is disabled"},
            )

        manifest = await _sync_and_get_live_manifest()
        total_count = len(manifest.entries) if manifest else 0
        reveal_pairs: list[dict[str, str]] = []
        if manifest is not None:
            pairings_by_giver_id = await _resolve_pairings(manifest)
            reveal_pairs = [
                {
                    "recipient_name": pairings_by_giver_id[entry.giver_id][0],
                    "recipient_email": pairings_by_giver_id[entry.giver_id][1],
                    "santa_name": entry.giver_name,
                    "santa_email": entry.giver_email,
                    "santa_id": entry.giver_id,
                }
                for entry in manifest.entries
            ]
            reveal_pairs.sort(key=lambda pairing: pairing["santa_id"])

        return templates.TemplateResponse(
            request=request,
            name="admin_pairings.html",
            status_code=200,
            context={
                "settings": settings,
                "manifest": manifest,
                "total_count": total_count,
                "reveal_pairs": reveal_pairs,
                "dashboard_url": settings.admin_secret_path,
                "pairings_download_url": pairings_download_url,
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

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED)
    async def download_undispatched_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(status_code=404, content={"detail": "No active draw manifest"})
        xlsx_bytes = await asyncio.to_thread(export_undispatched_excel_bytes, manifest)
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:48]
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="undispatched_{safe_draw}.xlsx"'
            },
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS)
    async def download_pairings_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        if not settings.reveal_day_pairings_enabled:
            return JSONResponse(
                status_code=403,
                content={"detail": "Reveal day pairings feature flag is disabled"},
            )

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(status_code=404, content={"detail": "No active draw manifest"})

        pairings_by_giver_id = await _resolve_pairings(manifest)
        xlsx_bytes = await asyncio.to_thread(
            export_pairings_excel_bytes,
            manifest,
            {giver_id: recipient[0] for giver_id, recipient in pairings_by_giver_id.items()},
        )
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:48]
        filename = f"pairings_{safe_draw}.xlsx"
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
