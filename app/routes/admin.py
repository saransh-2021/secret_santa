"""Stealth Admin Portal routes mounted strictly at settings.admin_secret_path."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from email.message import EmailMessage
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
    MAX_DOWNLOAD_SLUG_LENGTH,
    MAX_PAIRINGS_CACHE_ENTRIES,
    PBKDF2_ITERATIONS,
    TRUTHY_FORM_VALUES,
    EmailCampaignKind,
    EmailDeliveryMode,
    ParticipantStatus,
    RegistrationAction,
    ResetScope,
)
from app.models.domain import DrawManifest
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import (
    ManifestOverwriteError,
    ManifestStorageError,
)
from app.routes.templating import create_jinja_templates
from app.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_participant_pin,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.security.mfa import AdminAuthenticator
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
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
    build_direct_reveal_email,
    build_dispatch_reminder_email,
    build_eml_zip_bytes,
    build_invite_pin_email,
    build_reminder_email,
    dispatch_messages_via_google_script,
)
from app.services.matcher import generate_verified_draw
from app.settings import AppSettings

logger = logging.getLogger(__name__)
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ZIP_MEDIA_TYPE = "application/zip"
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
    dashboard_url = settings.admin_secret_path
    setup_page_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_SETUP_PAGE}"
    actions_page_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_ACTIONS_PAGE}"
    unrevealed_download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED}"
    undispatched_download_url = (
        f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED}"
    )
    pairings_page_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_PAIRINGS_PAGE}"
    pairings_download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}"
    registrations_download_url = (
        f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}"
    )
    template_download_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}"
    init_draw_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_INIT_DRAW}"
    init_from_reg_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}"
    toggle_registration_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}"
    email_action_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_EMAIL_ACTION}"
    reset_status_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_RESET_STATUS}"
    logout_url = f"{settings.admin_secret_path}{ADMIN_SUBROUTE_LOGOUT}"
    cached_pairings: dict[str, dict[str, str]] = {}

    def _decrypt_pairings_sync(manifest: DrawManifest) -> dict[str, str]:
        master_key = settings.master_encryption_key.get_secret_value()
        resolved: dict[str, str] = {}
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
            resolved[entry.giver_id] = payload.name
        return resolved

    def _decrypt_pins_sync(manifest: DrawManifest) -> dict[str, str]:
        master_key = settings.master_encryption_key.get_secret_value()
        pins: dict[str, str] = {}
        for entry in manifest.entries:
            if entry.pin_encrypted_blob is None:
                continue
            pins[entry.giver_id] = decrypt_participant_pin(
                entry.pin_encrypted_blob,
                master_key,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=pbkdf2_iterations,
            )
        return pins

    async def _resolve_pairings(manifest: DrawManifest) -> dict[str, str]:
        existing = cached_pairings.get(manifest.manifest_hash)
        if existing is not None:
            return existing
        decrypted = await asyncio.to_thread(_decrypt_pairings_sync, manifest)
        if len(cached_pairings) >= MAX_PAIRINGS_CACHE_ENTRIES:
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
        dispatched_yes_count = (
            sum(1 for e in manifest.entries if e.dispatched is True) if manifest else 0
        )
        dispatched_no_count = (
            sum(1 for e in manifest.entries if e.dispatched is False) if manifest else 0
        )
        not_dispatched_count = (
            sum(1 for e in manifest.entries if e.dispatched is not True) if manifest else 0
        )
        integrity_ok = manifest.verify_integrity() if manifest else False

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
                "total_count": total_count,
                "revealed_count": revealed_count,
                "pending_count": pending_count,
                "fallback_count": fallback_count,
                "dispatched_yes_count": dispatched_yes_count,
                "dispatched_no_count": dispatched_no_count,
                "not_dispatched_count": not_dispatched_count,
                "integrity_ok": integrity_ok,
                "dashboard_url": dashboard_url,
                "setup_page_url": setup_page_url,
                "actions_page_url": actions_page_url,
                "unrevealed_download_url": unrevealed_download_url,
                "undispatched_download_url": undispatched_download_url,
                "pairings_page_url": pairings_page_url,
                "pairings_download_url": pairings_download_url,
                "registrations_download_url": registrations_download_url,
                "template_download_url": template_download_url,
                "init_draw_url": init_draw_url,
                "init_from_reg_url": init_from_reg_url,
                "toggle_registration_url": toggle_registration_url,
                "email_action_url": email_action_url,
                "reset_status_url": reset_status_url,
                "logout_url": logout_url,
                "flash_message": flash_message,
                "error_message": error_message,
            },
        )

    @router.get("", response_class=HTMLResponse)
    async def admin_entry(request: Request) -> Response:
        if not _is_authenticated(request):
            return templates.TemplateResponse(
                request=request,
                name="admin_login.html",
                status_code=HTTPStatus.OK,
                context={
                    "settings": settings,
                    "error_message": None,
                },
            )
        return await _render_dashboard(request)

    @router.get(ADMIN_SUBROUTE_SETUP_PAGE, response_class=HTMLResponse)
    async def admin_setup_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        return await _render_dashboard(request, template_name="admin_setup.html")

    @router.get(ADMIN_SUBROUTE_ACTIONS_PAGE, response_class=HTMLResponse)
    async def admin_actions_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        return await _render_dashboard(request, template_name="admin_actions.html")

    @router.get(ADMIN_SUBROUTE_PAIRINGS_PAGE, response_class=HTMLResponse)
    async def admin_pairings_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        if not settings.reveal_day_pairings_enabled:
            return JSONResponse(
                status_code=HTTPStatus.FORBIDDEN,
                content={"detail": "Reveal day pairings feature flag is disabled"},
            )

        manifest = await _sync_and_get_live_manifest()
        total_count = len(manifest.entries) if manifest else 0
        pairings_by_giver_id: dict[str, str] = {}
        if manifest is not None:
            pairings_by_giver_id = await _resolve_pairings(manifest)

        return templates.TemplateResponse(
            request=request,
            name="admin_pairings.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings,
                "manifest": manifest,
                "total_count": total_count,
                "pairings_by_giver_id": pairings_by_giver_id,
                "dashboard_url": dashboard_url,
                "setup_page_url": setup_page_url,
                "actions_page_url": actions_page_url,
                "pairings_page_url": pairings_page_url,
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
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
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
                status_code=HTTPStatus.UNAUTHORIZED,
                context={
                    "settings": settings,
                    "error_message": "Invalid Admin PIN or Authenticator TOTP code.",
                },
            )

        session_token = authenticator.sessions.create_session_token()
        redirect = RedirectResponse(
            url=settings.admin_secret_path, status_code=HTTPStatus.SEE_OTHER
        )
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
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(
                status_code=HTTPStatus.NOT_FOUND,
                content={"detail": "No active draw manifest"},
            )

        xlsx_bytes = await asyncio.to_thread(export_unrevealed_excel_bytes, manifest)
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:MAX_DOWNLOAD_SLUG_LENGTH]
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
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(
                status_code=HTTPStatus.NOT_FOUND,
                content={"detail": "No active draw manifest"},
            )

        xlsx_bytes = await asyncio.to_thread(export_undispatched_excel_bytes, manifest)
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:MAX_DOWNLOAD_SLUG_LENGTH]
        filename = f"undispatched_{safe_draw}.xlsx"
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS)
    async def download_pairings_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        if not settings.reveal_day_pairings_enabled:
            return JSONResponse(
                status_code=HTTPStatus.FORBIDDEN,
                content={"detail": "Reveal day pairings feature flag is disabled"},
            )

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return JSONResponse(
                status_code=HTTPStatus.NOT_FOUND,
                content={"detail": "No active draw manifest"},
            )

        pairings_by_giver_id = await _resolve_pairings(manifest)
        xlsx_bytes = await asyncio.to_thread(
            export_pairings_excel_bytes,
            manifest,
            pairings_by_giver_id,
        )
        safe_draw = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:MAX_DOWNLOAD_SLUG_LENGTH]
        filename = f"pairings_{safe_draw}.xlsx"
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE)
    async def download_sample_template(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        xlsx_bytes = await asyncio.to_thread(generate_sample_template_bytes)
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": 'attachment; filename="sample_participants.xlsx"',
            },
        )

    @router.get(ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS)
    async def download_registrations_xlsx(request: Request) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        registrations = await repository.fetch_registrations()
        xlsx_bytes = await asyncio.to_thread(export_registrations_excel_bytes, registrations)
        return Response(
            content=xlsx_bytes,
            media_type=_XLSX_MEDIA_TYPE,
            headers={
                "Content-Disposition": 'attachment; filename="registered_participants.xlsx"',
            },
        )

    @router.post(ADMIN_SUBROUTE_TOGGLE_REGISTRATION, response_class=HTMLResponse)
    async def admin_toggle_registration(
        request: Request,
        action: str = Form(default=RegistrationAction.CLOSE),
    ) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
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
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
        force_flag = force_reinitialize.strip().lower() in TRUTHY_FORM_VALUES
        try:
            registrations = await repository.fetch_registrations()
            bundle = await asyncio.to_thread(
                generate_verified_draw,
                registrations,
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
                f"Initialized draw '{bundle.manifest.draw_id}' from {len(registrations)} "
                "self-service form signups (Zero-Knowledge Self-Test: VERIFIED)."
            ),
        )

    @router.post(ADMIN_SUBROUTE_INIT_DRAW, response_class=HTMLResponse)
    async def admin_init_draw(
        request: Request,
        excel_file: UploadFile | None = File(default=None),  # noqa: B008
        sheet_name: str = Form(default=""),
        force_reinitialize: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )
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
                f"Initialized draw '{bundle.manifest.draw_id}' for {len(participants)} "
                "participants (Zero-Knowledge Self-Test: VERIFIED)."
            ),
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
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )

        manifest = await _sync_and_get_live_manifest()
        if manifest is None:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.NOT_FOUND,
                error_message="No active DrawManifest found.",
            )

        active_settings = (
            settings.model_copy(update={"dispatch_date_label": arrival_date.strip()})
            if arrival_date.strip()
            else settings
        )
        include_rev_flag = include_revealed.strip().lower() in TRUTHY_FORM_VALUES
        draw_slug = _SAFE_DRAW_RE.sub("_", manifest.draw_id)[:MAX_DOWNLOAD_SLUG_LENGTH]

        named_messages: list[tuple[str, EmailMessage]] = []
        pending_fallback_ids: list[str] = []

        if email_kind == EmailCampaignKind.INVITES:
            pins_by_giver_id = await asyncio.to_thread(_decrypt_pins_sync, manifest)
            for idx, entry in enumerate(manifest.entries, start=1):
                pin = pins_by_giver_id.get(entry.giver_id)
                if not pin:
                    return await _render_dashboard(
                        request,
                        status_code=HTTPStatus.BAD_REQUEST,
                        error_message="Manifest does not contain encrypted PIN vault blobs.",
                    )
                msg = build_invite_pin_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    pin=pin,
                    settings=active_settings,
                )
                named_messages.append((f"{idx:03d}_{entry.giver_id}_invite.eml", msg))
            zip_filename = f"invites_{draw_slug}.zip"

        elif email_kind == EmailCampaignKind.REMINDERS:
            pins_by_giver_id = await asyncio.to_thread(_decrypt_pins_sync, manifest)
            for idx, entry in enumerate(manifest.entries, start=1):
                if not include_rev_flag and entry.status == ParticipantStatus.REVEALED:
                    continue
                msg = build_reminder_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    pin=pins_by_giver_id.get(entry.giver_id),
                    has_revealed=entry.status == ParticipantStatus.REVEALED,
                    settings=active_settings,
                )
                named_messages.append((f"{idx:03d}_{entry.giver_id}_reminder.eml", msg))
            zip_filename = f"reminders_{draw_slug}.zip"

        elif email_kind == EmailCampaignKind.DISPATCH_REMINDERS:
            pins_by_giver_id = await asyncio.to_thread(_decrypt_pins_sync, manifest)
            for idx, entry in enumerate(manifest.entries, start=1):
                if entry.dispatched is True:
                    continue
                msg = build_dispatch_reminder_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    pin=pins_by_giver_id.get(entry.giver_id),
                    has_revealed=entry.status == ParticipantStatus.REVEALED,
                    dispatched=entry.dispatched,
                    settings=active_settings,
                )
                named_messages.append((f"{idx:03d}_{entry.giver_id}_dispatch_reminder.eml", msg))
            zip_filename = f"dispatch_reminders_{draw_slug}.zip"

        elif email_kind == EmailCampaignKind.UNREVEALED_FALLBACK:
            master_key = settings.master_encryption_key.get_secret_value()
            for idx, entry in enumerate(manifest.entries, start=1):
                if entry.status != ParticipantStatus.PENDING:
                    continue
                aad = build_entry_aad(manifest.draw_id, entry.giver_id)
                payload = await asyncio.to_thread(
                    decrypt_recipient_payload,
                    entry.fallback_encrypted_blob,
                    master_key,
                    iterations=pbkdf2_iterations,
                    associated_data=aad,
                )
                msg = build_direct_reveal_email(
                    giver_name=entry.giver_name,
                    giver_email=entry.giver_email,
                    recipient=payload,
                    settings=active_settings,
                )
                named_messages.append((f"{idx:03d}_{entry.giver_id}_direct_reveal.eml", msg))
                pending_fallback_ids.append(entry.giver_id)
            zip_filename = f"unrevealed_fallback_{draw_slug}.zip"
        else:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Unsupported email_kind.",
            )

        if delivery_mode == EmailDeliveryMode.WEBHOOK:
            try:
                sent_count = await dispatch_messages_via_google_script(
                    [m for _, m in named_messages],
                    webhook_url=settings.google_script_webhook_url,
                    webhook_secret=settings.google_script_secret.get_secret_value(),
                )
            except RuntimeError as exc:
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.BAD_REQUEST,
                    error_message=str(exc),
                )
            if pending_fallback_ids:
                await repository.mark_fallback_sent(
                    giver_ids=pending_fallback_ids,
                    sent_at_iso=datetime.now(UTC).isoformat(),
                )
            return await _render_dashboard(
                request,
                flash_message=(
                    f"Dispatched {sent_count} '{email_kind}' emails via Google Apps Script."
                ),
            )

        zip_bytes = await asyncio.to_thread(build_eml_zip_bytes, named_messages)
        if pending_fallback_ids:
            await repository.mark_fallback_sent(
                giver_ids=pending_fallback_ids,
                sent_at_iso=datetime.now(UTC).isoformat(),
            )
        return Response(
            content=zip_bytes,
            media_type=_ZIP_MEDIA_TYPE,
            headers={
                "Content-Disposition": f'attachment; filename="{zip_filename}"',
            },
        )

    @router.post(ADMIN_SUBROUTE_RESET_STATUS, response_class=HTMLResponse)
    async def admin_reset_status(
        request: Request,
        reset_scope: str = Form(default=ResetScope.FALLBACK_ONLY),
        giver_id: str = Form(default=""),
    ) -> Response:
        if not _is_authenticated(request):
            return JSONResponse(
                status_code=HTTPStatus.UNAUTHORIZED,
                content={"detail": "Unauthorized"},
            )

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
