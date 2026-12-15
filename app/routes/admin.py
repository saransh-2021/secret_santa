"""Stealth Admin Portal routes mounted strictly at settings.admin_secret_path."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from http import HTTPStatus

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    MAX_PAIRINGS_CACHE_ENTRIES,
    PBKDF2_ITERATIONS,
    TRUTHY_FORM_VALUES,
    EmailCampaignKind,
    EmailDeliveryMode,
    ParticipantStatus,
    RegistrationAction,
    ResetScope,
)
from app.models.domain import DrawManifest, ParticipantInput
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import (
    ManifestOverwriteError,
    ManifestStorageError,
)
from app.routes.templating import create_jinja_templates
from app.security.crypto import CryptoDecryptionError
from app.security.mfa import AdminAuthenticator
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.services.campaigns import build_campaign_batch, decrypt_pairings_map
from app.services.excel_io import (
    ExcelValidationError,
    export_pairings_excel_bytes,
    export_registrations_excel_bytes,
    export_undispatched_excel_bytes,
    export_unrevealed_excel_bytes,
    generate_sample_template_bytes,
    read_participants_tabular_bytes,
)
from app.services.mailer import (
    build_eml_zip_bytes,
    dispatch_messages_via_google_script,
    safe_filename_slug,
)
from app.services.matcher import ZeroKnowledgeProofError, generate_verified_draw
from app.settings import AppSettings

logger = logging.getLogger(__name__)
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ZIP_MEDIA_TYPE = "application/zip"


def _unauthorized_json() -> JSONResponse:
    return JSONResponse(status_code=HTTPStatus.UNAUTHORIZED, content={"detail": "Unauthorized"})


def _no_manifest_json() -> JSONResponse:
    return JSONResponse(
        status_code=HTTPStatus.NOT_FOUND,
        content={"detail": "No active draw manifest"},
    )


def _pairings_disabled_json() -> JSONResponse:
    return JSONResponse(
        status_code=HTTPStatus.FORBIDDEN,
        content={"detail": "Reveal day pairings feature flag is disabled"},
    )


def _attachment_response(
    payload: bytes,
    *,
    filename: str,
    media_type: str = _XLSX_MEDIA_TYPE,
) -> Response:
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _manifest_counts(manifest: DrawManifest | None) -> dict[str, int]:
    if manifest is None:
        return {
            "total_count": 0,
            "revealed_count": 0,
            "pending_count": 0,
            "fallback_count": 0,
            "dispatched_yes_count": 0,
            "dispatched_no_count": 0,
            "not_dispatched_count": 0,
        }
    entries = manifest.entries
    return {
        "total_count": len(entries),
        "revealed_count": sum(1 for e in entries if e.status == ParticipantStatus.REVEALED),
        "pending_count": sum(1 for e in entries if e.status == ParticipantStatus.PENDING),
        "fallback_count": sum(1 for e in entries if e.status == ParticipantStatus.FALLBACK_SENT),
        "dispatched_yes_count": sum(1 for e in entries if e.dispatched is True),
        "dispatched_no_count": sum(1 for e in entries if e.dispatched is False),
        "not_dispatched_count": sum(1 for e in entries if e.dispatched is not True),
    }


def _build_admin_nav_urls(base_path: str) -> dict[str, str]:
    return {
        "dashboard_url": base_path,
        "setup_page_url": f"{base_path}{ADMIN_SUBROUTE_SETUP_PAGE}",
        "actions_page_url": f"{base_path}{ADMIN_SUBROUTE_ACTIONS_PAGE}",
        "unrevealed_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}",
        "undispatched_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}",
        "pairings_page_url": f"{base_path}{ADMIN_SUBROUTE_PAIRINGS_PAGE}",
        "pairings_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}",
        "registrations_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}",
        "template_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}",
        "init_draw_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW}",
        "init_from_reg_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
        "toggle_registration_url": f"{base_path}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}",
        "email_action_url": f"{base_path}{ADMIN_SUBROUTE_EMAIL_ACTION}",
        "reset_status_url": f"{base_path}{ADMIN_SUBROUTE_RESET_STATUS}",
        "logout_url": f"{base_path}{ADMIN_SUBROUTE_LOGOUT}",
    }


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
    nav_urls = _build_admin_nav_urls(settings.admin_secret_path)
    cached_pairings: dict[str, dict[str, str]] = {}

    async def _resolve_pairings(manifest: DrawManifest) -> dict[str, str]:
        existing = cached_pairings.get(manifest.manifest_hash)
        if existing is not None:
            return existing
        decrypted = await decrypt_pairings_map(
            manifest,
            master_key=settings.master_encryption_key.get_secret_value(),
            pbkdf2_iterations=pbkdf2_iterations,
        )
        if len(cached_pairings) >= MAX_PAIRINGS_CACHE_ENTRIES:
            cached_pairings.clear()
        cached_pairings[manifest.manifest_hash] = decrypted
        return decrypted

    def _is_authenticated(request: Request) -> bool:
        cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        return authenticator.sessions.verify_session_token(cookie_val)

    def _render_login(
        request: Request,
        *,
        status_code: int = HTTPStatus.OK,
        error_message: str | None = None,
    ) -> Response:
        return templates.TemplateResponse(
            request=request,
            name="admin_login.html",
            status_code=status_code,
            context={"settings": settings, "error_message": error_message},
        )

    async def _sync_and_get_live_manifest() -> DrawManifest | None:
        if repository.is_dirty:
            manifest = await repository.fetch_manifest()
            try:
                await repository.flush()
            except ManifestStorageError:
                logger.warning("Transient storage error during admin flush; serving cached state.")
            return manifest
        return await repository.refresh_if_clean()

    async def _render_dashboard(
        request: Request,
        *,
        template_name: str = "admin_dashboard.html",
        status_code: int = HTTPStatus.OK,
        flash_message: str | None = None,
        error_message: str | None = None,
    ) -> Response:
        manifest = await _sync_and_get_live_manifest()
        try:
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            registrations = []
            registration_open = True

        return templates.TemplateResponse(
            request=request,
            name=template_name,
            status_code=status_code,
            context={
                "settings": settings,
                "manifest": manifest,
                "registrations": registrations,
                "registered_count": len(registrations),
                "registration_open": registration_open,
                "integrity_ok": manifest.verify_integrity() if manifest else False,
                "flash_message": flash_message,
                "error_message": error_message,
                **_manifest_counts(manifest),
                **nav_urls,
            },
        )

    async def _initialize_draw_and_render(
        request: Request,
        participants: Sequence[ParticipantInput],
        *,
        force_flag: bool,
        source_label: str,
    ) -> Response:
        try:
            bundle = await asyncio.to_thread(
                generate_verified_draw,
                participants,
                settings,
                pbkdf2_iterations=pbkdf2_iterations,
            )
            await repository.initialize_manifest(
                bundle.manifest,
                force_reinitialize=force_flag,
            )
        except ManifestOverwriteError as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.CONFLICT,
                error_message=str(exc),
            )
        except (ExcelValidationError, ValueError, RuntimeError) as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )
        return await _render_dashboard(
            request,
            flash_message=(
                f"Initialized draw '{bundle.manifest.draw_id}' {source_label} "
                "(Zero-Knowledge Self-Test: VERIFIED)."
            ),
        )

    @router.get("", response_class=HTMLResponse)
    async def admin_entry(request: Request) -> Response:
        if not _is_authenticated(request):
            return _render_login(request)
        return await _render_dashboard(request)

    @router.get(ADMIN_SUBROUTE_SETUP_PAGE, response_class=HTMLResponse)
    async def admin_setup_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        return await _render_dashboard(request, template_name="admin_setup.html")

    @router.get(ADMIN_SUBROUTE_ACTIONS_PAGE, response_class=HTMLResponse)
    async def admin_actions_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        return await _render_dashboard(request, template_name="admin_actions.html")

    @router.get(ADMIN_SUBROUTE_PAIRINGS_PAGE, response_class=HTMLResponse)
    async def admin_pairings_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        if not settings.reveal_day_pairings_enabled:
            return _pairings_disabled_json()

        manifest = await _sync_and_get_live_manifest()
        pairings_by_giver_id = await _resolve_pairings(manifest) if manifest is not None else {}

        return templates.TemplateResponse(
            request=request,
            name="admin_pairings.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings,
                "manifest": manifest,
                "total_count": len(manifest.entries) if manifest else 0,
                "pairings_by_giver_id": pairings_by_giver_id,
                "flash_message": None,
                "error_message": None,
                **nav_urls,
            },
        )

    @router.post("", response_class=HTMLResponse)
    async def admin_login(
        request: Request,
        admin_pin: str = Form(default=""),
        totp_code: str = Form(default=""),
    ) -> Response:
        rate_key = f"admin_login_ip:{extract_client_ip(request)}"
        if rate_limiter.is_limited(rate_key):
            return _render_login(
                request,
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
                error_message="Too many failed organizer login attempts. Try again later.",
            )

        if not authenticator.authenticate(candidate_pin=admin_pin, candidate_totp=totp_code):
            rate_limiter.record_failure(rate_key)
            return _render_login(
                request,
                status_code=HTTPStatus.UNAUTHORIZED,
                error_message="Invalid Admin PIN or Authenticator TOTP code.",
            )

        redirect = RedirectResponse(
            url=settings.admin_secret_path, status_code=HTTPStatus.SEE_OTHER
        )
        redirect.set_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            value=authenticator.sessions.create_session_token(),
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
            return _unauthorized_json()
        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return _no_manifest_json()
        xlsx_bytes = await asyncio.to_thread(export_unrevealed_excel_bytes, manifest)
        return _attachment_response(
            xlsx_bytes,
            filename=f"unrevealed_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED)
    async def download_undispatched_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return _no_manifest_json()
        xlsx_bytes = await asyncio.to_thread(export_undispatched_excel_bytes, manifest)
        return _attachment_response(
            xlsx_bytes,
            filename=f"undispatched_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS)
    async def download_pairings_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        if not settings.reveal_day_pairings_enabled:
            return _pairings_disabled_json()
        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return _no_manifest_json()

        pairings_by_giver_id = await _resolve_pairings(manifest)
        xlsx_bytes = await asyncio.to_thread(
            export_pairings_excel_bytes,
            manifest,
            pairings_by_giver_id,
        )
        return _attachment_response(
            xlsx_bytes,
            filename=f"pairings_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE)
    async def download_sample_template(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        xlsx_bytes = await asyncio.to_thread(generate_sample_template_bytes)
        return _attachment_response(xlsx_bytes, filename="sample_participants.xlsx")

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS)
    async def download_registrations_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        registrations = await repository.fetch_registrations()
        xlsx_bytes = await asyncio.to_thread(export_registrations_excel_bytes, registrations)
        return _attachment_response(xlsx_bytes, filename="registered_participants.xlsx")

    @router.post(ADMIN_SUBROUTE_TOGGLE_REGISTRATION, response_class=HTMLResponse)
    async def admin_toggle_registration(
        request: Request,
        action: str = Form(default=RegistrationAction.CLOSE),
    ) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        want_open = action.strip().lower() == RegistrationAction.OPEN
        try:
            is_open = await repository.set_registration_open(want_open)
        except ManifestStorageError as exc:
            return await _render_dashboard(
                request,
                template_name="admin_setup.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=str(exc),
            )
        state_msg = (
            "Participant registration is now OPEN (/register is accepting signups)."
            if is_open
            else "Participant registration is now CLOSED (roster locked for the draw)."
        )
        return await _render_dashboard(
            request,
            template_name="admin_setup.html",
            flash_message=state_msg,
        )

    @router.post(ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS, response_class=HTMLResponse)
    async def admin_init_draw_from_registrations(
        request: Request,
        force_reinitialize: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        force_flag = force_reinitialize.strip().lower() in TRUTHY_FORM_VALUES
        try:
            registrations = await repository.fetch_registrations()
        except ManifestStorageError as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )
        return await _initialize_draw_and_render(
            request,
            registrations,
            force_flag=force_flag,
            source_label=f"from {len(registrations)} self-service form signups",
        )

    @router.post(ADMIN_SUBROUTE_INIT_DRAW, response_class=HTMLResponse)
    async def admin_init_draw(
        request: Request,
        excel_file: UploadFile | None = File(default=None),  # noqa: B008
        sheet_name: str = Form(default=""),
        force_reinitialize: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        if excel_file is None:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Please select a valid .xlsx or .csv team file to upload.",
            )

        raw_bytes = await excel_file.read()
        cleaned_sheet = sheet_name.strip() or None
        force_flag = force_reinitialize.strip().lower() in TRUTHY_FORM_VALUES

        try:
            participants = await asyncio.to_thread(
                read_participants_tabular_bytes,
                raw_bytes,
                filename=excel_file.filename or "",
                sheet_name=cleaned_sheet,
            )
        except ExcelValidationError as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )

        return await _initialize_draw_and_render(
            request,
            participants,
            force_flag=force_flag,
            source_label=f"for {len(participants)} participants",
        )

    @router.post(ADMIN_SUBROUTE_EMAIL_ACTION)
    async def admin_email_action(
        request: Request,
        email_kind: str = Form(default=EmailCampaignKind.INVITES),
        delivery_mode: str = Form(default=EmailDeliveryMode.ZIP),
        arrival_date: str = Form(default=""),
        include_revealed: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.NOT_FOUND,
                error_message="No active DrawManifest found.",
            )

        try:
            parsed_kind = EmailCampaignKind(email_kind.strip())
        except ValueError:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Unsupported email_kind.",
            )

        include_rev_flag = include_revealed.strip().lower() in TRUTHY_FORM_VALUES
        try:
            batch = await build_campaign_batch(
                manifest=manifest,
                kind=parsed_kind,
                settings=settings,
                arrival_date_label=arrival_date,
                include_revealed=include_rev_flag,
                pbkdf2_iterations=pbkdf2_iterations,
            )
        except (ValueError, CryptoDecryptionError, ZeroKnowledgeProofError) as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )

        if delivery_mode == EmailDeliveryMode.WEBHOOK:
            try:
                sent_count = await dispatch_messages_via_google_script(
                    [prepared for _, prepared in batch.named_emails],
                    webhook_url=settings.google_script_webhook_url,
                    webhook_secret=settings.google_script_secret.get_secret_value(),
                )
            except RuntimeError as exc:
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.BAD_REQUEST,
                    error_message=str(exc),
                )
            if batch.pending_fallback_ids:
                await repository.mark_fallback_sent(
                    giver_ids=batch.pending_fallback_ids,
                    sent_at_iso=datetime.now(UTC).isoformat(),
                )
            return await _render_dashboard(
                request,
                flash_message=(
                    f"Dispatched {sent_count} '{parsed_kind.value}' emails via Google Apps Script."
                ),
            )

        zip_bytes = await asyncio.to_thread(build_eml_zip_bytes, batch.named_emails)
        if batch.pending_fallback_ids:
            await repository.mark_fallback_sent(
                giver_ids=batch.pending_fallback_ids,
                sent_at_iso=datetime.now(UTC).isoformat(),
            )
        return _attachment_response(
            zip_bytes,
            filename=batch.zip_filename,
            media_type=_ZIP_MEDIA_TYPE,
        )

    @router.post(ADMIN_SUBROUTE_RESET_STATUS, response_class=HTMLResponse)
    async def admin_reset_status(
        request: Request,
        reset_scope: str = Form(default=ResetScope.FALLBACK_ONLY),
        giver_id: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()

        cleaned_giver = giver_id.strip()
        try:
            if reset_scope == ResetScope.SINGLE and cleaned_giver:
                await repository.reset_status(giver_ids=[cleaned_giver])
                msg = f"Reset status and reveal_count for '{cleaned_giver}' back to PENDING."
            elif reset_scope == ResetScope.ALL:
                await repository.reset_status()
                msg = "Reset all participants back to PENDING (reveal_count = 0)."
            else:
                await repository.reset_status(only_fallback_sent=True)
                msg = "Reverted all FALLBACK_SENT participants back to PENDING."
        except (KeyError, ManifestStorageError) as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )

        return await _render_dashboard(request, flash_message=msg)

    @router.post(ADMIN_SUBROUTE_LOGOUT)
    async def admin_logout() -> Response:
        redirect = RedirectResponse(
            url=settings.admin_secret_path, status_code=HTTPStatus.SEE_OTHER
        )
        redirect.delete_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            path=settings.admin_secret_path,
        )
        return redirect

    return router
