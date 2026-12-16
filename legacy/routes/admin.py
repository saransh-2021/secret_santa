"""Stealth Admin Portal routes mounted strictly at settings.admin_secret_path."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from http import HTTPStatus

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

from backend.api import action_path, api_request, completed, failure
from backend.api.organizer import dashboard
from backend.api.pairing_editor import Board, Pair
from backend.api.participant import Event
from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_EXCEL_FILE_BYTES,
    MAX_PAIRINGS_CACHE_ENTRIES,
    PBKDF2_ITERATIONS,
    TRUTHY_FORM_VALUES,
    EmailCampaignKind,
    EmailDeliveryMode,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
    RegistrationAction,
    ResetScope,
)
from backend.models.domain import CampaignDelivery, DrawManifest, ParticipantInput
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import (
    ManifestOverwriteError,
    ManifestStorageError,
)
from backend.repositories.recovery_queue import QueueUnavailableError, RecoveryQueue
from backend.security.crypto import CryptoDecryptionError
from backend.security.mfa import AdminAuthenticator, AdminSession
from backend.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from backend.services.campaigns import (
    MissingPinVaultError,
    build_campaign_batch,
    build_retry_batch,
    decrypt_pairings_map,
)
from backend.services.excel_io import (
    ExcelValidationError,
    export_pairings_excel_bytes,
    export_registrations_excel_bytes,
    export_undispatched_excel_bytes,
    export_unrevealed_excel_bytes,
    generate_sample_template_bytes,
    read_participants_tabular_bytes,
)
from backend.services.mailer import (
    PartialDeliveryError,
    WebhookConfigurationError,
    build_eml_zip_bytes,
    dispatch_messages_via_google_script,
    safe_filename_slug,
)
from backend.services.matcher import (
    SingleCyclePairingError,
    ZeroKnowledgeProofError,
    generate_verified_draw,
)
from backend.settings import AppSettings
from legacy.routes.pairing_editor import build_pairing_editor
from legacy.routes.templating import create_jinja_templates

logger = logging.getLogger(__name__)
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ZIP_MEDIA_TYPE = "application/zip"
_STORAGE_UNAVAILABLE_MSG = (
    "The Secret Santa storage vault is temporarily unreachable. Please try again."
)


def _unauthorized_json() -> JSONResponse:
    return JSONResponse(status_code=HTTPStatus.UNAUTHORIZED, content={"detail": "Unauthorized"})


def _no_manifest_json() -> JSONResponse:
    return JSONResponse(
        status_code=HTTPStatus.NOT_FOUND,
        content={"detail": "No active draw manifest"},
    )


def _storage_unavailable_json() -> JSONResponse:
    return JSONResponse(
        status_code=HTTPStatus.SERVICE_UNAVAILABLE,
        content={"detail": _STORAGE_UNAVAILABLE_MSG},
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
        "pairing_editor_url": f"{base_path}{ADMIN_SUBROUTE_PAIRING_EDITOR}",
        "pairings_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS}",
        "registrations_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS}",
        "template_download_url": f"{base_path}{ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE}",
        "init_draw_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW}",
        "init_from_reg_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
        "toggle_registration_url": f"{base_path}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}",
        "email_action_url": f"{base_path}{ADMIN_SUBROUTE_EMAIL_ACTION}",
        "confirm_fallback_url": f"{base_path}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}",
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
    router = APIRouter()
    templates = create_jinja_templates()
    nav_urls = _build_admin_nav_urls(settings.admin_secret_path)
    setup_pages = {
        nav_urls["setup_page_url"],
        nav_urls["toggle_registration_url"],
        nav_urls["init_draw_url"],
        nav_urls["init_from_reg_url"],
    }
    action_pages = {
        nav_urls["actions_page_url"],
        nav_urls["email_action_url"],
        nav_urls["confirm_fallback_url"],
        nav_urls["reset_status_url"],
    }
    cached_pairings: dict[str, dict[str, str]] = {}
    queue = RecoveryQueue(settings) if settings.outlook_recovery_enabled else None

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

    def _load_session(request: Request) -> bool:
        cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        session = authenticator.sessions.active_session(cookie_val)
        request.state.admin_session = session
        return session is not None

    def _is_authenticated(request: Request) -> bool:
        if _load_session(request):
            return True
        if not api_request(request) and "text/html" in request.headers.get("accept", "").lower():
            raise HTTPException(
                status_code=HTTPStatus.SEE_OTHER,
                headers={"Location": f"{settings.admin_secret_path}?expired=1"},
            )
        return False

    def _success(request: Request, destination: str, message: str) -> Response:
        session: AdminSession = request.state.admin_session
        session.notices[destination] = message
        return completed(request, destination)

    async def _check_submission(
        request: Request, submission_id: str, *, download: bool = False
    ) -> Response | None:
        if not _is_authenticated(request):
            return _unauthorized_json()
        session: AdminSession = request.state.admin_session
        if download or session.consume(
            submission_id, action_path(request, settings.admin_secret_path)
        ):
            return None
        return await _render_dashboard(
            request,
            status_code=HTTPStatus.CONFLICT,
            error_message="This form is no longer active. Check the result before retrying.",
        )

    assignment_lock = asyncio.Lock()

    async def serialize_assignments(request: Request) -> AsyncIterator[None]:
        if (
            settings.pairing_swaps_enabled
            and request.method == "POST"
            and _is_authenticated(request)
        ):
            async with assignment_lock:
                yield
        else:
            yield

    if settings.pairing_swaps_enabled:
        router.include_router(
            build_pairing_editor(
                settings=settings,
                repository=repository,
                templates=templates,
                authenticated=_is_authenticated,
                nav_urls=nav_urls,
                pbkdf2_iterations=pbkdf2_iterations,
            ),
            dependencies=[Depends(serialize_assignments)],
        )

    def _render_login(
        request: Request,
        *,
        status_code: int = HTTPStatus.OK,
        error_message: str | None = None,
    ) -> Response:
        if api_request(request):
            return failure(max(status_code, HTTPStatus.UNAUTHORIZED), error_message)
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
                logger.warning(
                    "Transient storage error during admin flush; serving cached state.",
                    exc_info=True,
                )
            return manifest
        return await repository.refresh_if_clean()

    async def _render_dashboard(
        request: Request,
        *,
        status_code: int = HTTPStatus.OK,
        error_message: str | None = None,
    ) -> Response:
        path = action_path(request, settings.admin_secret_path)
        if path in setup_pages:
            template_name = "admin_setup.html"
        elif path in action_pages:
            template_name = "admin_actions.html"
        else:
            template_name = "admin_dashboard.html"
        session: AdminSession = request.state.admin_session
        notice = session.notices.pop(path, None) if request.method == "GET" else None
        manifest: DrawManifest | None = None
        registrations: list[ParticipantInput] = []
        registration_open = True
        vault_unavailable = False
        effective_status = status_code
        effective_error = error_message

        try:
            manifest = await _sync_and_get_live_manifest()
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Admin storage read failed during dashboard render.")
            vault_unavailable = True
            if effective_status == HTTPStatus.OK:
                effective_status = HTTPStatus.SERVICE_UNAVAILABLE
            if not effective_error:
                effective_error = _STORAGE_UNAVAILABLE_MSG

        summary = None
        if queue is not None and manifest is not None and path == nav_urls["dashboard_url"]:
            try:
                summary = await queue.summary(manifest)
            except QueueUnavailableError:
                logger.exception("Unable to read recovery queue summary")
                if effective_status == HTTPStatus.OK:
                    effective_status = HTTPStatus.SERVICE_UNAVAILABLE

        if api_request(request):
            if effective_status >= HTTPStatus.BAD_REQUEST:
                return failure(effective_status, effective_error)
            return dashboard(
                settings,
                session,
                manifest,
                registrations,
                registration_open,
                _manifest_counts(manifest),
                summary,
                notice,
                setup=path in setup_pages,
                actions=path in action_pages,
            ).response()
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            status_code=effective_status,
            context={
                "settings": settings.for_draw(manifest),
                "queue_enabled": queue is not None,
                "queue_summary": summary,
                "RecoveryKind": RecoveryKind,
                "RecoveryState": RecoveryState,
                "manifest": manifest,
                "pending_entries": [
                    entry for entry in manifest.entries if entry.status == ParticipantStatus.PENDING
                ]
                if manifest
                else [],
                "registrations": registrations,
                "registered_count": len(registrations),
                "registration_open": registration_open,
                "vault_unavailable": vault_unavailable,
                "integrity_ok": manifest.verify_integrity() if manifest else False,
                "flash_message": notice,
                "issue_submission": session.issue,
                "error_message": effective_error,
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
        except (ExcelValidationError, SingleCyclePairingError) as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )
        except ManifestStorageError:
            logger.exception("Storage failure during draw initialization.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=_STORAGE_UNAVAILABLE_MSG,
            )
        except (ValueError, RuntimeError):
            logger.exception("Draw generation failed pre-flight verification.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=(
                    "Unable to generate a verified draw from the supplied roster. "
                    "Check configuration and try again."
                ),
            )
        return _success(
            request,
            nav_urls["dashboard_url"],
            (
                f"Initialized draw '{bundle.manifest.draw_id}' {source_label} "
                "(Zero-Knowledge Self-Test: VERIFIED)."
            ),
        )

    @router.get("", response_class=HTMLResponse)
    async def admin_entry(request: Request) -> Response:
        if not _load_session(request):
            if (
                request.query_params.get("expired") == "1"
                or ADMIN_SESSION_COOKIE_NAME in request.cookies
            ):
                login = _render_login(
                    request,
                    error_message="Your admin session has expired. Sign in again to continue.",
                )
                login.delete_cookie(ADMIN_SESSION_COOKIE_NAME, path=settings.admin_secret_path)
                return login
            return _render_login(request)
        return await _render_dashboard(request)

    @router.get(ADMIN_SUBROUTE_SETUP_PAGE, response_class=HTMLResponse)
    async def admin_setup_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        return await _render_dashboard(request)

    @router.get(ADMIN_SUBROUTE_ACTIONS_PAGE, response_class=HTMLResponse)
    async def admin_actions_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        return await _render_dashboard(request)

    @router.get(ADMIN_SUBROUTE_PAIRINGS_PAGE, response_class=HTMLResponse)
    async def admin_pairings_page(request: Request) -> Response:
        if not _is_authenticated(request):
            return _unauthorized_json()
        if not settings.reveal_day_pairings_enabled:
            return _pairings_disabled_json()

        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed on admin pairings page.")
            if api_request(request):
                return failure(HTTPStatus.SERVICE_UNAVAILABLE, _STORAGE_UNAVAILABLE_MSG)
            return templates.TemplateResponse(
                request=request,
                name="admin_pairings.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                context={
                    "settings": settings,
                    "manifest": None,
                    "total_count": 0,
                    "pairings_by_giver_id": {},
                    "vault_unavailable": True,
                    "flash_message": None,
                    "error_message": _STORAGE_UNAVAILABLE_MSG,
                    **nav_urls,
                },
            )

        try:
            pairings_by_giver_id = await _resolve_pairings(manifest) if manifest is not None else {}
        except (CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Pairings decryption or commitment check failed on pairings page.")
            if api_request(request):
                return failure(HTTPStatus.INTERNAL_SERVER_ERROR, "Could not verify the pairings.")
            return templates.TemplateResponse(
                request=request,
                name="admin_pairings.html",
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                context={
                    "settings": settings,
                    "manifest": None,
                    "total_count": 0,
                    "pairings_by_giver_id": {},
                    "vault_unavailable": True,
                    "flash_message": None,
                    "error_message": (
                        "Unable to decrypt or verify pairings. Check MASTER_ENCRYPTION_KEY."
                    ),
                    **nav_urls,
                },
            )

        if api_request(request):
            return Board(
                event=Event.model_validate(settings.for_draw(manifest)),
                pairs=[
                    Pair(giver=entry.giver_name, recipient=pairings_by_giver_id[entry.giver_id])
                    for entry in manifest.entries
                ]
                if manifest
                else [],
            ).response()
        return templates.TemplateResponse(
            request=request,
            name="admin_pairings.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings.for_draw(manifest),
                "manifest": manifest,
                "total_count": len(manifest.entries) if manifest else 0,
                "pairings_by_giver_id": pairings_by_giver_id,
                "vault_unavailable": False,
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
        client_ip = extract_client_ip(
            request,
            trust_proxy_headers=settings.trust_proxy_headers,
        )
        rate_key = f"admin_login_ip:{client_ip}"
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

        redirect = completed(request, settings.admin_secret_path)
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
        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during unrevealed .xlsx export.")
            return _storage_unavailable_json()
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
        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during undispatched .xlsx export.")
            return _storage_unavailable_json()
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
        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during pairings .xlsx export.")
            return _storage_unavailable_json()
        if manifest is None:
            return _no_manifest_json()

        try:
            pairings_by_giver_id = await _resolve_pairings(manifest)
        except (CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Pairings decryption failed during pairings .xlsx export.")
            return JSONResponse(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                content={"detail": "Unable to decrypt or verify pairings"},
            )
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
        try:
            registrations = await repository.fetch_registrations()
        except ManifestStorageError:
            logger.exception("Storage read failed during registrations .xlsx export.")
            return _storage_unavailable_json()
        xlsx_bytes = await asyncio.to_thread(export_registrations_excel_bytes, registrations)
        return _attachment_response(xlsx_bytes, filename="registered_participants.xlsx")

    @router.post(ADMIN_SUBROUTE_TOGGLE_REGISTRATION, response_class=HTMLResponse)
    async def admin_toggle_registration(
        request: Request,
        action: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(request, submission_id):
            return rejected
        if action not in RegistrationAction:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Choose open or close registration.",
            )
        want_open = action.strip().lower() == RegistrationAction.OPEN
        try:
            is_open = await repository.set_registration_open(want_open)
        except ManifestStorageError:
            logger.exception("Failed to toggle registration lock state.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=(
                    "Unable to update registration state because storage is temporarily "
                    "unreachable."
                ),
            )
        state_msg = (
            "Participant registration is now OPEN (/register is accepting signups)."
            if is_open
            else "Participant registration is now CLOSED (roster locked for the draw)."
        )
        return _success(request, nav_urls["setup_page_url"], state_msg)

    @router.post(ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS, response_class=HTMLResponse)
    async def admin_init_draw_from_registrations(
        request: Request,
        force_reinitialize: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(request, submission_id):
            return rejected
        force_flag = force_reinitialize.strip().lower() in TRUTHY_FORM_VALUES
        try:
            registrations = await repository.fetch_registrations()
        except ManifestStorageError:
            logger.exception("Failed to fetch registrations for draw initialization.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=_STORAGE_UNAVAILABLE_MSG,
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
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(request, submission_id):
            return rejected
        if excel_file is None:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Please select a valid .xlsx or .csv team file to upload.",
            )

        try:
            raw_bytes = await excel_file.read(MAX_EXCEL_FILE_BYTES + 1)
        finally:
            await excel_file.close()

        if len(raw_bytes) > MAX_EXCEL_FILE_BYTES:
            max_mb = MAX_EXCEL_FILE_BYTES // (1024 * 1024)
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                error_message=(f"Uploaded file exceeds the maximum allowed size of {max_mb} MB."),
            )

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

    @router.post(ADMIN_SUBROUTE_EMAIL_ACTION, dependencies=[Depends(serialize_assignments)])
    async def admin_email_action(
        request: Request,
        email_kind: str = Form(default=EmailCampaignKind.INVITES),
        delivery_mode: str = Form(default=EmailDeliveryMode.ZIP),
        arrival_date: str = Form(default=""),
        include_revealed: str = Form(default=""),
        retry_at: str | None = Form(default=None),
        draw_id: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(
            request, submission_id, download=delivery_mode == EmailDeliveryMode.ZIP
        ):
            return rejected

        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during admin email action.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=_STORAGE_UNAVAILABLE_MSG,
            )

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
            if retry_at is not None:
                previous = manifest.deliveries.get(parsed_kind)
                if (
                    delivery_mode != EmailDeliveryMode.WEBHOOK
                    or draw_id != manifest.draw_id
                    or not previous
                    or previous.recorded_at != retry_at
                    or not previous.failed
                ):
                    return await _render_dashboard(
                        request,
                        status_code=HTTPStatus.CONFLICT,
                        error_message="Campaign changed. Refresh before retrying.",
                    )
                retry = await build_retry_batch(
                    manifest, parsed_kind, settings, pbkdf2_iterations=pbkdf2_iterations
                )
                if retry is None:
                    return await _render_dashboard(
                        request,
                        status_code=HTTPStatus.CONFLICT,
                        error_message="No failed recipients remain.",
                    )
                batch = retry
            else:
                batch = await build_campaign_batch(
                    manifest=manifest,
                    kind=parsed_kind,
                    settings=settings,
                    arrival_date_label=arrival_date,
                    include_revealed=include_rev_flag,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
        except MissingPinVaultError as exc:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=str(exc),
            )
        except (ValueError, CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Failed to decrypt or verify email campaign payloads.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=(
                    "Unable to decrypt or verify campaign payloads. Check MASTER_ENCRYPTION_KEY."
                ),
            )

        if delivery_mode == EmailDeliveryMode.WEBHOOK:
            failed: frozenset[int] = frozenset()
            try:
                try:
                    sent_count = await dispatch_messages_via_google_script(
                        [prepared for _, prepared in batch.named_emails],
                        webhook_url=settings.google_script_webhook_url,
                        webhook_secret=settings.google_script_secret.get_secret_value(),
                    )
                except PartialDeliveryError as partial:
                    sent_count, failed = partial.sent, partial.failed
                await batch.record_delivery(repository, manifest.draw_id, sent_count, failed)
            except ManifestStorageError:
                logger.exception("Failed to persist dispatch requests after delivery")
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                    error_message="Mail sent. Portal update failed. Check before resending.",
                )
            except WebhookConfigurationError:
                logger.warning(
                    "Google Apps Script webhook configuration rejected.",
                    exc_info=True,
                )
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.BAD_REQUEST,
                    error_message=(
                        "Google Apps Script webhook URL and secret must both be validly "
                        "configured over HTTPS."
                    ),
                )
            except RuntimeError:
                logger.exception("Google Apps Script webhook relay failed.")
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.BAD_GATEWAY,
                    error_message=(
                        "Delivery could not be confirmed. Check sent mail before resending."
                    ),
                )
            if failed:
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.BAD_GATEWAY,
                    error_message=(
                        f"Sent {sent_count}. Failed {len(failed)}. Check sent mail before retrying."
                    ),
                )
            return _success(
                request,
                nav_urls["actions_page_url"],
                f"Dispatched {sent_count} '{parsed_kind.value}' emails via Google Apps Script.",
            )

        zip_bytes = await asyncio.to_thread(build_eml_zip_bytes, batch.named_emails)
        return _attachment_response(
            zip_bytes,
            filename=batch.zip_filename,
            media_type=_ZIP_MEDIA_TYPE,
        )

    @router.post(
        ADMIN_SUBROUTE_CONFIRM_FALLBACK,
        response_class=HTMLResponse,
        dependencies=[Depends(serialize_assignments)],
    )
    async def confirm_fallback(
        request: Request,
        draw_id: str = Form(default=""),
        giver_id: str = Form(default=""),
        confirmed: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(request, submission_id):
            return rejected
        try:
            manifest = await repository.refresh_if_clean()
            if (
                confirmed not in TRUTHY_FORM_VALUES
                or manifest is None
                or manifest.draw_id != draw_id
                or not any(
                    entry.giver_id == giver_id and entry.status == ParticipantStatus.PENDING
                    for entry in manifest.entries
                )
            ):
                return await _render_dashboard(
                    request,
                    status_code=HTTPStatus.CONFLICT,
                    error_message="Select a pending participant and confirm the manual send.",
                )
            await repository.record_campaign(
                draw_id,
                EmailCampaignKind.UNREVEALED_FALLBACK,
                CampaignDelivery(
                    recorded_at=datetime.now(UTC).isoformat(), sent=(giver_id,), failed=()
                ),
                manual=True,
            )
        except ManifestStorageError:
            logger.exception("Could not record manual fallback delivery")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=_STORAGE_UNAVAILABLE_MSG,
            )
        return _success(
            request,
            nav_urls["actions_page_url"],
            "Manual direct reveal recorded. No additional email sent.",
        )

    @router.post(ADMIN_SUBROUTE_RESET_STATUS, response_class=HTMLResponse)
    async def admin_reset_status(
        request: Request,
        reset_scope: str = Form(default=""),
        giver_id: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        if rejected := await _check_submission(request, submission_id):
            return rejected

        cleaned_giver = giver_id.strip()
        if (
            reset_scope not in ResetScope
            or (reset_scope == ResetScope.SINGLE) != bool(cleaned_giver)
            or len(cleaned_giver) > MAX_CREDENTIAL_INPUT_LENGTH
        ):
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Choose a reset scope and select a participant for a single reset.",
            )
        try:
            if reset_scope == ResetScope.SINGLE:
                await repository.reset_status(giver_ids=[cleaned_giver])
                msg = f"Reset status and reveal_count for '{cleaned_giver}' back to PENDING."
            elif reset_scope == ResetScope.ALL:
                await repository.reset_status()
                msg = "Reset all participants back to PENDING (reveal_count = 0)."
            elif reset_scope == ResetScope.FALLBACK_ONLY:
                await repository.reset_status(only_fallback_sent=True)
                msg = "Reverted all FALLBACK_SENT participants back to PENDING."
            else:
                raise ValueError("Unsupported reset scope.")
        except KeyError:
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message=f"Unknown participant Giver ID '{cleaned_giver}'.",
            )
        except ManifestStorageError:
            logger.exception("Storage failure during participant status reset.")
            return await _render_dashboard(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                error_message=_STORAGE_UNAVAILABLE_MSG,
            )

        return _success(request, nav_urls["actions_page_url"], msg)

    @router.post(ADMIN_SUBROUTE_LOGOUT)
    async def admin_logout(request: Request) -> Response:
        authenticator.sessions.end_session(request.cookies.get(ADMIN_SESSION_COOKIE_NAME))
        redirect = completed(request, settings.admin_secret_path)
        redirect.delete_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            path=settings.admin_secret_path,
        )
        return redirect

    return router
