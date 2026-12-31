"""Stealth Admin JSON API and authenticated workbook download routers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from starlette.datastructures import FormData

from backend.api import action_path, completed, failure
from backend.api.organizer import (
    OnboardingPassPayload,
    dashboard,
    onboarding_pass_payload,
    organizer_settings,
    organizer_users_page,
    viewer_profile,
)
from backend.api.pairing_editor import Board, Pair
from backend.api.participant import Event
from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SESSION_MAX_AGE_SECONDS,
    ADMIN_SUBROUTE_ACTIONS_PAGE,
    ADMIN_SUBROUTE_ACTIVITY_PAGE,
    ADMIN_SUBROUTE_CHECK_IN_STATUS,
    ADMIN_SUBROUTE_CONFIRM_FALLBACK,
    ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS,
    ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS,
    ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE,
    ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED,
    ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED,
    ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED,
    ADMIN_SUBROUTE_EMAIL_ACTION,
    ADMIN_SUBROUTE_EMAIL_PAGE,
    ADMIN_SUBROUTE_EMAIL_REVIEW,
    ADMIN_SUBROUTE_EVENTS,
    ADMIN_SUBROUTE_INIT_DRAW,
    ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS,
    ADMIN_SUBROUTE_LOGOUT,
    ADMIN_SUBROUTE_PAIRING_EDITOR,
    ADMIN_SUBROUTE_PAIRINGS_PAGE,
    ADMIN_SUBROUTE_RESET_STATUS,
    ADMIN_SUBROUTE_SETTINGS,
    ADMIN_SUBROUTE_SETUP_PAGE,
    ADMIN_SUBROUTE_TOGGLE_REGISTRATION,
    ADMIN_SUBROUTE_USERS,
    API_PREFIX,
    ARRIVAL_CAMPAIGN_KINDS,
    HEADER_CACHE_CONTROL,
    HEADER_ORGANIZER_SYNC,
    HEADER_X_ACCEL_BUFFERING,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_EXCEL_FILE_BYTES,
    MAX_PAIRINGS_CACHE_ENTRIES,
    ORGANIZER_SSE_HEARTBEAT_SECONDS,
    ORGANIZER_SYNC_BACKGROUND_VALUE,
    PBKDF2_ITERATIONS,
    RECEIPT_KINDS,
    SSE_ACCEL_BUFFERING_VALUE,
    SSE_CACHE_CONTROL_VALUE,
    TRUTHY_FORM_VALUES,
    AdminCheckInState,
    AppEnv,
    CheckInPurpose,
    EmailCampaignKind,
    EmailDeliveryMode,
    EmailReviewAction,
    EnvironmentSettingName,
    OrganizerCheckInReturnPage,
    OrganizerRole,
    OrganizerUserAction,
    ParticipantStatus,
    RecoveryKind,
    RegistrationAction,
    ResetScope,
)
from backend.database import (
    CampaignConflictError,
    DatabaseConfigurationError,
    DatabasePlugin,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    QueueUnavailableError,
    RecoveryQueueRepository,
    ThankYouAlreadySubmittedError,
)
from backend.email import (
    EmailConfigurationError,
    EmailPlugin,
    EmailTransportError,
    PartialDeliveryError,
    SeedBlocksMailError,
    email_consumer_active,
    email_worker_active,
    resolve_portal_email_state,
)
from backend.event import local_schedule_label, reveal_unlock_at_utc
from backend.models.domain import CampaignDelivery, DrawManifest, ParticipantInput
from backend.routes.pairing_editor import build_pairing_editor
from backend.security.crypto import CryptoDecryptionError
from backend.security.mfa import AdminAuthenticator, AdminSession
from backend.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from backend.security.rbac import (
    FOLLOWUP_CAMPAIGN_KINDS,
    Permission,
    build_admin_route_permission_matrix,
    filter_tab_revisions_for_role,
    role_has_permission,
    role_home_subroute,
)
from backend.services.campaigns import (
    MissingPinVaultError,
    ReceiptCampaignGateError,
    build_campaign_batch,
    build_retry_batch,
    campaign_queue_targets,
    decrypt_pairings_map,
    enforce_receipt_campaign_gate,
    select_campaign_targets,
)
from backend.services.email_worker import resolve_email_review
from backend.services.environment_settings import (
    EnvironmentSettingsInputError,
    EnvironmentSettingsPermissionError,
    load_runtime_environment_settings,
    save_runtime_environment_settings,
)
from backend.services.excel_io import (
    ExcelValidationError,
    export_pairings_excel_bytes,
    export_registrations_excel_bytes,
    export_undispatched_excel_bytes,
    export_unreceived_excel_bytes,
    export_unrevealed_excel_bytes,
    generate_sample_template_bytes,
    read_participants_tabular_bytes,
)
from backend.services.mailer import build_eml_zip_bytes, ensure_mail_allowed, safe_filename_slug
from backend.services.matcher import (
    SingleCyclePairingError,
    UnsafeTestSeedError,
    ZeroKnowledgeProofError,
    generate_verified_draw,
)
from backend.services.organizer_live import (
    OrganizerLiveHub,
    OrganizerLiveUnavailableSignal,
    OrganizerLiveUpdate,
    OrganizerStreamLimitError,
    SessionEndedSignal,
)
from backend.services.organizer_users import (
    OrganizerSelfLockoutError,
    OrganizerUserValidationError,
    change_organizer_user_role,
    create_organizer_user,
    delete_organizer_user,
    list_organizer_users,
    reset_organizer_user_pin,
    rotate_organizer_user_mfa,
    set_organizer_user_enabled,
)
from backend.settings import AppSettings

logger = logging.getLogger(__name__)
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ZIP_MEDIA_TYPE = "application/zip"
_STORAGE_UNAVAILABLE_MSG = (
    "The Secret Santa storage vault is temporarily unreachable. Please try again."
)
_NO_MANIFEST_MSG = "No active draw manifest"
_CAMPAIGN_CHANGED_MSG = "Campaign changed. Refresh before retrying."
_NO_FAILED_RECIPIENTS_MSG = "No failed recipients remain."
_SETTINGS_FIELDS = frozenset(name.value for name in EnvironmentSettingName)
_SETTINGS_FORM_CONTROLS = frozenset(
    {"submission_id", "expected_updated_at", "confirmed_environment", "reset_name"}
)


class _SettingsFormError(ValueError):
    """One organizer settings form field is unsupported or malformed."""


@dataclass(frozen=True)
class _SettingsFormUpdate:
    """Parsed organizer settings changes ready for the shared service."""

    changes: dict[EnvironmentSettingName, str]
    reset_names: tuple[EnvironmentSettingName, ...]
    expected_updated_at: datetime | None
    confirmed_environment: AppEnv | None


class _CampaignQueueRequestError(RuntimeError):
    """A stale or empty queue retry that should become a conflict response."""


def _unauthorized_json() -> Response:
    """Build the 401 reply for requests without an organizer session."""
    return failure(HTTPStatus.UNAUTHORIZED)


def _no_manifest_json() -> Response:
    """Build the 404 reply used when no draw exists yet."""
    return failure(HTTPStatus.NOT_FOUND, _NO_MANIFEST_MSG)


def _storage_unavailable_json() -> Response:
    """Build the 503 reply used when storage cannot be reached."""
    return failure(HTTPStatus.SERVICE_UNAVAILABLE, _STORAGE_UNAVAILABLE_MSG)


def _attachment_response(
    payload: bytes,
    *,
    filename: str,
    media_type: str = _XLSX_MEDIA_TYPE,
) -> Response:
    """Wrap bytes in a file-download response with the given name."""
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _form_flag(value: str) -> bool:
    """Read a checkbox-style form value as true or false."""
    return value.strip().lower() in TRUTHY_FORM_VALUES


def _settings_text_value(form: FormData, name: str) -> str:
    """Return one non-file settings form value or reject duplicate/malformed input."""
    values = form.getlist(name)
    if len(values) > 1:
        raise _SettingsFormError("Duplicate settings field.")
    if not values:
        return ""
    value = values[0]
    if not isinstance(value, str):
        raise _SettingsFormError("File values are not supported for settings.")
    return value


def _parse_settings_form(form: FormData) -> _SettingsFormUpdate:
    """Reject unknown, duplicate or file values before parsing one settings update."""
    if any(key not in _SETTINGS_FIELDS | _SETTINGS_FORM_CONTROLS for key in form):
        raise _SettingsFormError("Unsupported settings field.")
    _settings_text_value(form, "submission_id")
    expected_raw = _settings_text_value(form, "expected_updated_at")
    try:
        expected_updated_at = (
            datetime.fromisoformat(expected_raw.replace("Z", "+00:00")) if expected_raw else None
        )
        reset_names = tuple(
            EnvironmentSettingName(_settings_reset_value(value))
            for value in form.getlist("reset_name")
        )
        confirmed_raw = _settings_text_value(form, "confirmed_environment")
        confirmed_environment = AppEnv(confirmed_raw) if confirmed_raw else None
    except _SettingsFormError:
        raise
    except ValueError as exc:
        raise _SettingsFormError("Check your settings fields.") from exc

    return _SettingsFormUpdate(
        changes={
            EnvironmentSettingName(name): _settings_text_value(form, name)
            for name in _SETTINGS_FIELDS
            if name in form
        },
        reset_names=reset_names,
        expected_updated_at=expected_updated_at,
        confirmed_environment=confirmed_environment,
    )


def _settings_reset_value(value: object) -> str:
    """Return one reset setting name without accepting multipart file values."""
    if not isinstance(value, str):
        raise _SettingsFormError("File values are not supported for settings.")
    return value


def _manifest_counts(manifest: DrawManifest | None) -> dict[str, int]:
    """Count participants by reveal and dispatch state (all zeros without a draw)."""
    entries = manifest.entries if manifest is not None else []
    return {
        "total_count": len(entries),
        "revealed_count": sum(1 for entry in entries if entry.status == ParticipantStatus.REVEALED),
        "pending_count": sum(1 for entry in entries if entry.status == ParticipantStatus.PENDING),
        "fallback_count": sum(
            1 for entry in entries if entry.status == ParticipantStatus.FALLBACK_SENT
        ),
        "dispatched_yes_count": sum(1 for entry in entries if entry.dispatched is True),
        "dispatched_no_count": sum(1 for entry in entries if entry.dispatched is False),
        "not_dispatched_count": sum(1 for entry in entries if entry.dispatched is not True),
        "received_yes_count": sum(1 for entry in entries if entry.received is True),
        "received_no_count": sum(1 for entry in entries if entry.received is False),
        "not_received_count": sum(1 for entry in entries if entry.received is not True),
    }


def _build_admin_urls(base_path: str) -> dict[str, str]:
    """Build the organizer page and action URLs under the admin base path."""
    return {
        "dashboard_url": base_path,
        "setup_page_url": f"{base_path}{ADMIN_SUBROUTE_SETUP_PAGE}",
        "email_page_url": f"{base_path}{ADMIN_SUBROUTE_EMAIL_PAGE}",
        "actions_page_url": f"{base_path}{ADMIN_SUBROUTE_ACTIONS_PAGE}",
        "activity_page_url": f"{base_path}{ADMIN_SUBROUTE_ACTIVITY_PAGE}",
        "settings_page_url": f"{base_path}{ADMIN_SUBROUTE_SETTINGS}",
        "users_page_url": f"{base_path}{ADMIN_SUBROUTE_USERS}",
        "pairing_editor_url": f"{base_path}{ADMIN_SUBROUTE_PAIRING_EDITOR}",
        "init_draw_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW}",
        "init_from_reg_url": f"{base_path}{ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS}",
        "toggle_registration_url": f"{base_path}{ADMIN_SUBROUTE_TOGGLE_REGISTRATION}",
        "email_action_url": f"{base_path}{ADMIN_SUBROUTE_EMAIL_ACTION}",
        "email_review_url": f"{base_path}{ADMIN_SUBROUTE_EMAIL_REVIEW}",
        "confirm_fallback_url": f"{base_path}{ADMIN_SUBROUTE_CONFIRM_FALLBACK}",
        "reset_status_url": f"{base_path}{ADMIN_SUBROUTE_RESET_STATUS}",
    }


def build_admin_routers(
    *,
    settings: AppSettings,
    database: DatabasePlugin,
    repository: ManifestRepository,
    recovery_queue: RecoveryQueueRepository,
    authenticator: AdminAuthenticator,
    rate_limiter: SlidingWindowRateLimiter,
    email: EmailPlugin | None,
    live_hub: OrganizerLiveHub,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    sse_heartbeat_seconds: float = ORGANIZER_SSE_HEARTBEAT_SECONDS,
    automation_wake: Callable[[], None] | None = None,
) -> tuple[APIRouter, APIRouter]:
    """Return (downloads_router, api_router) mounted under settings.admin_secret_path."""
    downloads_router = APIRouter()
    api_router = APIRouter()
    nav_urls = _build_admin_urls(settings.admin_secret_path)
    route_permissions = build_admin_route_permission_matrix(settings.admin_secret_path)
    queue_read_pages = {
        nav_urls["dashboard_url"],
        nav_urls["email_page_url"],
    }
    redacted_email_pages = {
        nav_urls["setup_page_url"],
        nav_urls["email_page_url"],
        nav_urls["actions_page_url"],
    }
    cached_pairings: dict[str, dict[str, str]] = {}
    queue = recovery_queue

    async def _resolve_pairings(manifest: DrawManifest) -> dict[str, str]:
        """Decrypt the pairings for a draw, reusing a bounded in-memory cache."""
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

    def _is_non_sliding_sync(request: Request) -> bool:
        """Return whether a request must validate without extending the idle deadline."""
        if request.method != "GET":
            return False
        if request.headers.get(HEADER_ORGANIZER_SYNC) == ORGANIZER_SYNC_BACKGROUND_VALUE:
            return True
        return request.url.path == settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_EVENTS

    def _is_background_sync(request: Request) -> bool:
        """Return whether a GET is a silent organizer data refresh."""
        return (
            request.method == "GET"
            and request.headers.get(HEADER_ORGANIZER_SYNC) == ORGANIZER_SYNC_BACKGROUND_VALUE
        )

    async def _authenticate_session(
        request: Request,
        *,
        touch: bool | None = None,
    ) -> AdminSession | None:
        """Revalidate and cache one request's durable organizer session."""
        if getattr(request.state, "admin_session_checked", False):
            storage_error = getattr(request.state, "admin_session_storage_error", None)
            if storage_error is not None:
                raise storage_error
            return getattr(request.state, "admin_session", None)

        cookie_val = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        request.state.admin_session_checked = True
        try:
            session = await authenticator.sessions.revalidate_session(
                cookie_val,
                database=database,
                touch=(not _is_non_sliding_sync(request)) if touch is None else touch,
            )
        except ManifestStorageError as exc:
            request.state.admin_session_storage_error = exc
            raise
        request.state.admin_session = session
        return session

    async def _authorize_request(
        request: Request,
        permission: Permission | None = None,
    ) -> AdminSession | Response:
        """Authenticate a request, then enforce its route or capability permission."""
        try:
            session = await _authenticate_session(request)
        except ManifestStorageError:
            logger.exception("Organizer session revalidation storage read failed.")
            return _storage_unavailable_json()
        if session is None:
            response = _unauthorized_json()
            if (
                request.method == "GET"
                and request.url.path == settings.admin_secret_path + API_PREFIX
                and ADMIN_SESSION_COOKIE_NAME in request.cookies
            ):
                response.delete_cookie(
                    ADMIN_SESSION_COOKIE_NAME,
                    path=settings.admin_secret_path,
                )
            return response

        required_permission = permission
        if required_permission is None:
            required_permission = route_permissions[(request.method.upper(), request.url.path)]
        if required_permission is not None and not role_has_permission(
            session.role, required_permission
        ):
            return failure(
                HTTPStatus.FORBIDDEN,
                "Your organizer role does not permit this action.",
            )
        return session

    def _success(request: Request, destination: str, message: str) -> Response:
        """Queue a notice for the next page load and send the user there."""
        session: AdminSession = request.state.admin_session
        session.notices[destination] = message
        return completed(destination)

    async def _check_submission(
        request: Request, submission_id: str, *, download: bool = False
    ) -> Response | None:
        """Authorize before consuming the route-scoped one-time form identifier."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        if download or session.consume(
            submission_id, action_path(request, settings.admin_secret_path)
        ):
            return None
        return failure(
            HTTPStatus.CONFLICT,
            "This form was already submitted or expired. Check the current status before "
            "trying again.",
        )

    assignment_lock = asyncio.Lock()

    async def serialize_assignments(request: Request) -> AsyncIterator[None]:
        """Run authenticated organizer POSTs one at a time without touching twice."""
        try:
            session = await _authenticate_session(request)
        except ManifestStorageError:
            session = None
        if request.method == "POST" and session is not None:
            async with assignment_lock:
                yield
        else:
            yield

    api_router.include_router(
        build_pairing_editor(
            settings=settings,
            repository=repository,
            queue=queue,
            authorize=lambda request: _authorize_request(request, Permission.EDIT_PAIRINGS),
            editor_url=nav_urls["pairing_editor_url"],
            pbkdf2_iterations=pbkdf2_iterations,
        ),
        dependencies=[Depends(serialize_assignments)],
    )

    async def _sync_and_get_live_manifest() -> DrawManifest | None:
        """Fetch the current draw, saving pending changes first when there are any."""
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

    def _reveal_gate() -> tuple[bool, datetime | None, str, datetime]:
        """Return current Reveal Day access state from the latest runtime settings."""
        server_now = datetime.now(UTC)
        reveal_at = reveal_unlock_at_utc(settings)
        locked = reveal_at is not None and server_now < reveal_at
        reveal_label = local_schedule_label(
            f"{settings.reveal_date.isoformat()}T00:00", settings.event_timezone
        )
        return locked, reveal_at, reveal_label, server_now

    async def _queue_campaign_request(
        manifest: DrawManifest,
        *,
        kind: EmailCampaignKind,
        arrival_date: str,
        include_revealed: bool,
        retry_at: str | None,
        draw_id: str,
    ) -> int:
        """Queue a fresh campaign or conditionally requeue only its failed rows."""
        if retry_at is None:
            targets = select_campaign_targets(
                manifest,
                kind=kind,
                include_revealed=include_revealed,
            )
            queue_targets = campaign_queue_targets(manifest, kind, targets.giver_ids)
            arrival_label = (
                settings.for_draw(manifest).target_arrival(arrival_date)
                if kind in ARRIVAL_CAMPAIGN_KINDS
                else ""
            )
            return await queue.enqueue_campaign(
                manifest,
                giver_ids=queue_targets,
                kind=kind,
                arrival_date_label=arrival_label,
                include_revealed=include_revealed,
            )

        try:
            retry_token = datetime.fromisoformat(retry_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise _CampaignQueueRequestError(_CAMPAIGN_CHANGED_MSG) from exc
        latest = await queue.campaign_retry_at(manifest, kind)
        if draw_id != manifest.draw_id or latest != retry_token:
            raise _CampaignQueueRequestError(_CAMPAIGN_CHANGED_MSG)
        failed_targets = await queue.failed_campaign_targets(manifest, kind)
        if not failed_targets:
            raise _CampaignQueueRequestError(_NO_FAILED_RECIPIENTS_MSG)
        return await queue.retry_campaign(
            manifest,
            kind=kind,
            giver_ids=failed_targets,
            retry_at=retry_token,
        )

    async def _live_manifest_for_export(export: str) -> DrawManifest | Response:
        """Fetch the live draw for a workbook export, or the error reply to send instead."""
        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during %s .xlsx export.", export)
            return _storage_unavailable_json()
        return manifest if manifest is not None else _no_manifest_json()

    async def _dashboard_json(request: Request) -> Response:
        """Build the organizer dashboard reply for the requested page."""
        path = action_path(request, settings.admin_secret_path)
        session: AdminSession = request.state.admin_session
        background_sync = _is_background_sync(request)
        notice = (
            None
            if background_sync
            else (session.notices.pop(path, None) if request.method == "GET" else None)
        )
        try:
            manifest = await _sync_and_get_live_manifest()
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Admin storage read failed during dashboard load.")
            return _storage_unavailable_json()

        summary = None
        delivery_progress = None
        if manifest is not None and path in queue_read_pages:
            try:
                delivery_progress = await queue.campaign_progress(manifest)
                summary = await queue.summary(manifest)
            except QueueUnavailableError:
                logger.exception("Unable to read email queue summary")
                return failure(HTTPStatus.SERVICE_UNAVAILABLE)
        email_state = resolve_portal_email_state(settings, injected=email)
        has_pending_email = bool(delivery_progress) and any(
            item.get("queued_count", 0) or item.get("sending_count", 0)
            for item in (delivery_progress or {}).values()
        )
        queue_checked_at = (
            datetime.fromisoformat(summary.checked_at) if summary and summary.checked_at else None
        )
        consumer_active = email_consumer_active(settings, queue_checked_at) or email_worker_active(
            settings
        )
        worker_stale = bool(has_pending_email) and not consumer_active
        consumer_checked_at = summary.checked_at if summary else None

        return dashboard(
            settings,
            session,
            manifest,
            registrations,
            registration_open,
            _manifest_counts(manifest),
            summary,
            notice,
            email_provider=email_state.provider,
            delivery_mode=email_state.delivery_mode.value,
            provider_label=email_state.provider_label,
            provider_ready=email_state.provider_ready,
            provider_note=email_state.provider_note,
            worker_checked_at=(
                consumer_checked_at
                or (
                    settings.email_worker_checked_at.isoformat()
                    if settings.email_worker_checked_at is not None
                    else None
                )
            ),
            worker_stale=worker_stale,
            delivery_progress=delivery_progress,
            redact_email=path in redacted_email_pages,
            issue_submissions=not background_sync,
        ).response()

    async def _initialize_draw_and_respond(
        request: Request,
        participants: Sequence[ParticipantInput],
        *,
        force_flag: bool,
        source_label: str,
    ) -> Response:
        """Create a verified draw from the roster, save it and report the result."""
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
            return failure(HTTPStatus.CONFLICT, str(exc))
        except (ExcelValidationError, SingleCyclePairingError, UnsafeTestSeedError) as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except ManifestStorageError:
            logger.exception("Storage failure during draw initialization.")
            return _storage_unavailable_json()
        except (ValueError, RuntimeError):
            logger.exception("Draw generation failed pre-flight verification.")
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Unable to generate a verified draw from the supplied roster. "
                "Check configuration and try again.",
            )
        return _success(
            request,
            nav_urls["dashboard_url"],
            (
                f"Initialized draw '{bundle.manifest.draw_id}' {source_label} "
                "(Zero-Knowledge Self-Test: VERIFIED)."
            ),
        )

    @api_router.get("")
    async def admin_entry(request: Request) -> Response:
        """Show the organizer dashboard."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        return await _dashboard_json(request)

    @api_router.get(ADMIN_SUBROUTE_EVENTS)
    async def admin_events(request: Request) -> Response:
        """Stream role-filtered organizer revisions for a valid session."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        cookie_token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        if cookie_token is None:
            return _unauthorized_json()
        subscription_context = live_hub.subscribe(cookie_token)
        try:
            subscription = await subscription_context.__aenter__()
            current_session = await authenticator.sessions.revalidate_session(
                cookie_token,
                database=database,
                touch=False,
            )
            if current_session is None:
                await subscription_context.__aexit__(None, None, None)
                return _unauthorized_json()
            session = current_session
        except OrganizerStreamLimitError:
            return failure(HTTPStatus.TOO_MANY_REQUESTS)
        except (
            ManifestStorageError,
            ManifestImmutabilityError,
            QueueUnavailableError,
            DatabaseConfigurationError,
        ):
            logger.exception("Organizer live snapshot storage read failed.")
            return _storage_unavailable_json()

        async def event_stream() -> AsyncIterator[str]:
            """Yield SSE frames until the client disconnects or the session ends."""
            try:
                stream_session = session
                loop = asyncio.get_running_loop()
                heartbeat_at = loop.time() + sse_heartbeat_seconds
                expiry_at = loop.time() + authenticator.sessions.remaining_deadline_seconds(
                    stream_session
                )
                session_deadline = min(stream_session.idle_until, stream_session.expires)

                def frame(event: str, data: dict[str, object]) -> str:
                    """Encode one named SSE event with a JSON payload."""
                    return f"event: {event}\ndata: {json.dumps(data)}\n\n"

                def session_seconds() -> int:
                    """Return rounded-up seconds without extending the session deadline."""
                    return max(
                        0,
                        math.ceil(
                            authenticator.sessions.remaining_deadline_seconds(stream_session)
                        ),
                    )

                validated_session = await authenticator.sessions.revalidate_session(
                    cookie_token,
                    database=database,
                    touch=False,
                )
                if validated_session is None:
                    yield frame(
                        "session-expired",
                        {
                            "server_time": datetime.now(UTC).isoformat(),
                            "session_seconds": 0,
                        },
                    )
                    return
                stream_session = validated_session
                if session_seconds() == 0:
                    yield frame(
                        "session-expired",
                        {
                            "server_time": datetime.now(UTC).isoformat(),
                            "session_seconds": 0,
                        },
                    )
                    return
                yield frame(
                    "snapshot",
                    {
                        "revisions": filter_tab_revisions_for_role(
                            subscription.initial.revisions,
                            stream_session.role,
                        ),
                        "server_time": subscription.initial.server_time,
                        "session_seconds": session_seconds(),
                    },
                )
                while True:
                    validated_session = await authenticator.sessions.revalidate_session(
                        cookie_token,
                        database=database,
                        touch=False,
                    )
                    if validated_session is None:
                        yield frame(
                            "session-expired",
                            {
                                "server_time": datetime.now(UTC).isoformat(),
                                "session_seconds": 0,
                            },
                        )
                        return
                    stream_session = validated_session
                    current_deadline = min(stream_session.idle_until, stream_session.expires)
                    if current_deadline != session_deadline:
                        session_deadline = current_deadline
                        expiry_at = loop.time() + authenticator.sessions.remaining_deadline_seconds(
                            stream_session
                        )
                    timeout = max(0.0, min(heartbeat_at, expiry_at) - loop.time())
                    try:
                        item = await asyncio.wait_for(subscription.queue.get(), timeout=timeout)
                    except TimeoutError:
                        validated_session = await authenticator.sessions.revalidate_session(
                            cookie_token,
                            database=database,
                            touch=False,
                        )
                        if validated_session is None:
                            yield frame(
                                "session-expired",
                                {
                                    "server_time": datetime.now(UTC).isoformat(),
                                    "session_seconds": 0,
                                },
                            )
                            return
                        stream_session = validated_session
                        current_deadline = min(stream_session.idle_until, stream_session.expires)
                        if current_deadline != session_deadline:
                            continue
                        now = loop.time()
                        if now >= expiry_at:
                            yield frame(
                                "session-expired",
                                {
                                    "server_time": datetime.now(UTC).isoformat(),
                                    "session_seconds": 0,
                                },
                            )
                            return
                        heartbeat_at = now + sse_heartbeat_seconds
                        yield frame(
                            "heartbeat",
                            {
                                "server_time": datetime.now(UTC).isoformat(),
                                "session_seconds": session_seconds(),
                            },
                        )
                        continue
                    validated_session = await authenticator.sessions.revalidate_session(
                        cookie_token,
                        database=database,
                        touch=False,
                    )
                    if validated_session is None:
                        yield frame(
                            "session-expired",
                            {
                                "server_time": datetime.now(UTC).isoformat(),
                                "session_seconds": 0,
                            },
                        )
                        return
                    stream_session = validated_session
                    current_deadline = min(stream_session.idle_until, stream_session.expires)
                    if current_deadline == session_deadline and loop.time() >= expiry_at:
                        yield frame(
                            "session-expired",
                            {
                                "server_time": datetime.now(UTC).isoformat(),
                                "session_seconds": 0,
                            },
                        )
                        return
                    if isinstance(item, SessionEndedSignal):
                        yield frame(
                            "session-expired",
                            {
                                "server_time": datetime.now(UTC).isoformat(),
                                "session_seconds": 0,
                            },
                        )
                        return
                    if isinstance(item, OrganizerLiveUnavailableSignal):
                        yield frame(
                            "unavailable",
                            {
                                "server_time": item.server_time,
                                "session_seconds": session_seconds(),
                            },
                        )
                        return
                    if isinstance(item, OrganizerLiveUpdate):
                        filtered = filter_tab_revisions_for_role(
                            item.revisions, stream_session.role
                        )
                        if filtered:
                            yield frame(
                                "update",
                                {
                                    "revisions": filtered,
                                    "server_time": item.server_time,
                                    "session_seconds": session_seconds(),
                                },
                            )
            except ManifestStorageError:
                logger.exception("Organizer live session revalidation storage read failed.")
                yield frame(
                    "unavailable",
                    {
                        "server_time": datetime.now(UTC).isoformat(),
                        "session_seconds": 0,
                    },
                )
            finally:
                await subscription_context.__aexit__(None, None, None)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                HEADER_CACHE_CONTROL: SSE_CACHE_CONTROL_VALUE,
                HEADER_X_ACCEL_BUFFERING: SSE_ACCEL_BUFFERING_VALUE,
            },
        )

    @api_router.get(ADMIN_SUBROUTE_SETUP_PAGE)
    @api_router.get(ADMIN_SUBROUTE_EMAIL_PAGE)
    @api_router.get(ADMIN_SUBROUTE_ACTIONS_PAGE)
    @api_router.get(ADMIN_SUBROUTE_ACTIVITY_PAGE)
    async def admin_section_page(request: Request) -> Response:
        """Show an authenticated organizer workspace section."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        return await _dashboard_json(request)

    @api_router.get(ADMIN_SUBROUTE_SETTINGS)
    async def admin_settings_page(request: Request) -> Response:
        """Return only editable runtime settings plus one fresh scoped submission ID."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        try:
            snapshot = await load_runtime_environment_settings(settings, database)
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Admin storage read failed during settings load.")
            return _storage_unavailable_json()
        background_sync = _is_background_sync(request)
        notice = (
            None if background_sync else session.notices.pop(nav_urls["settings_page_url"], None)
        )
        return organizer_settings(
            settings,
            session,
            snapshot,
            manifest,
            notice,
            issue_submissions=not background_sync,
        ).response()

    @api_router.post(ADMIN_SUBROUTE_SETTINGS)
    async def admin_settings_save(request: Request) -> Response:
        """Authorize, consume one form ID, and CAS-save a settings batch."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        form = await request.form()
        submission_id = form.get("submission_id", "")
        if not isinstance(submission_id, str):
            return failure(HTTPStatus.BAD_REQUEST, "Check your settings fields.")
        if rejected := await _check_submission(request, submission_id):
            return rejected
        try:
            update = _parse_settings_form(form)
        except _SettingsFormError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        try:
            await save_runtime_environment_settings(
                settings,
                database,
                changes=update.changes,
                reset_names=update.reset_names,
                expected_updated_at=update.expected_updated_at,
                confirmed_environment=update.confirmed_environment,
            )
        except EnvironmentSettingsPermissionError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except ValidationError:
            return failure(HTTPStatus.BAD_REQUEST, "Check your settings values.")
        except ManifestOverwriteError:
            return failure(
                HTTPStatus.CONFLICT,
                "Settings changed. Refresh before trying again.",
            )
        except ManifestStorageError:
            logger.exception("Failed to save organizer settings.")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Settings storage is temporarily unavailable.",
            )
        except EnvironmentSettingsInputError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        if automation_wake is not None:
            automation_wake()
        return _success(
            request,
            nav_urls["settings_page_url"],
            "Runtime settings saved.",
        )

    @api_router.get(ADMIN_SUBROUTE_USERS)
    async def admin_users_page(request: Request) -> Response:
        """List organizer identities and any one-time onboarding credentials."""
        authorized = await _authorize_request(request, Permission.MANAGE_USERS)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        try:
            summaries = await list_organizer_users(settings, database)
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed on organizer users page.")
            return _storage_unavailable_json()
        background_sync = _is_background_sync(request)
        notice = None if background_sync else session.notices.pop(nav_urls["users_page_url"], None)
        raw_onboarding = None if background_sync else session.consume_onboarding()
        onboarding = (
            OnboardingPassPayload.model_validate(raw_onboarding)
            if raw_onboarding is not None
            else None
        )
        return organizer_users_page(
            settings,
            session,
            summaries,
            manifest,
            notice,
            onboarding=onboarding,
            issue_submissions=not background_sync,
        ).response()

    @api_router.post(ADMIN_SUBROUTE_USERS, dependencies=[Depends(serialize_assignments)])
    async def admin_users_save(
        request: Request,
        user_action: str = Form(default=""),
        username: str = Form(default=""),
        user_id: str = Form(default=""),
        role: str = Form(default=""),
        pin: str = Form(default=""),
        expected_updated_at: str = Form(default=""),
        confirm_environment: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Authorize and apply one guarded organizer identity lifecycle action."""
        authorized = await _authorize_request(request, Permission.MANAGE_USERS)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        if rejected := await _check_submission(request, submission_id):
            return rejected

        try:
            selected_action = OrganizerUserAction(user_action.strip())
            confirmed_environment = (
                AppEnv(confirm_environment.strip().lower()) if confirm_environment.strip() else None
            )
            expected_version = None
            if selected_action is not OrganizerUserAction.CREATE:
                if not expected_updated_at.strip():
                    raise ValueError("Missing expected update time.")
                expected_version = datetime.fromisoformat(
                    expected_updated_at.strip().replace("Z", "+00:00")
                )
            selected_role = (
                OrganizerRole(role.strip())
                if selected_action
                in {
                    OrganizerUserAction.CREATE,
                    OrganizerUserAction.SET_ROLE,
                }
                else None
            )
        except ValueError:
            return failure(HTTPStatus.BAD_REQUEST, "Check your organizer user fields.")

        target_user_id = user_id.strip()
        onboarding_bundle = None
        try:
            if selected_action is OrganizerUserAction.CREATE:
                if selected_role is None:
                    raise OrganizerUserValidationError("Choose an organizer role.")
                onboarding_bundle = await create_organizer_user(
                    settings,
                    database,
                    username=username,
                    role=selected_role,
                    pin=pin or None,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
            elif selected_action is OrganizerUserAction.SET_ROLE:
                if expected_version is None or selected_role is None:
                    raise OrganizerUserValidationError("Check the organizer update fields.")
                onboarding_bundle = await change_organizer_user_role(
                    settings,
                    database,
                    user_id=target_user_id,
                    new_role=selected_role,
                    expected_updated_at=expected_version,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
            elif selected_action is OrganizerUserAction.RESET_PIN:
                if expected_version is None:
                    raise OrganizerUserValidationError("Check the organizer update fields.")
                onboarding_bundle = await reset_organizer_user_pin(
                    settings,
                    database,
                    user_id=target_user_id,
                    new_pin=pin or None,
                    expected_updated_at=expected_version,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
            elif selected_action is OrganizerUserAction.ROTATE_MFA:
                if expected_version is None:
                    raise OrganizerUserValidationError("Check the organizer update fields.")
                onboarding_bundle = await rotate_organizer_user_mfa(
                    settings,
                    database,
                    user_id=target_user_id,
                    expected_updated_at=expected_version,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                    pbkdf2_iterations=pbkdf2_iterations,
                )
            elif selected_action in {
                OrganizerUserAction.ENABLE,
                OrganizerUserAction.DISABLE,
            }:
                if expected_version is None:
                    raise OrganizerUserValidationError("Check the organizer update fields.")
                await set_organizer_user_enabled(
                    settings,
                    database,
                    user_id=target_user_id,
                    enabled=selected_action is OrganizerUserAction.ENABLE,
                    expected_updated_at=expected_version,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                )
            elif selected_action is OrganizerUserAction.DELETE:
                if expected_version is None:
                    raise OrganizerUserValidationError("Check the organizer update fields.")
                await delete_organizer_user(
                    settings,
                    database,
                    user_id=target_user_id,
                    expected_updated_at=expected_version,
                    actor_user_id=session.user_id,
                    confirmed_environment=confirmed_environment,
                )
        except (OrganizerUserValidationError, ValueError) as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except OrganizerUserNotFoundError:
            return failure(HTTPStatus.NOT_FOUND, "Organizer user was not found.")
        except (
            OrganizerUserExistsError,
            OrganizerUserConflictError,
            OrganizerSelfLockoutError,
        ) as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        except ManifestStorageError:
            logger.exception("Organizer user mutation storage write failed.")
            return _storage_unavailable_json()

        if selected_action is not OrganizerUserAction.CREATE:
            revoked = authenticator.sessions.revoke_user_sessions(target_user_id)
            live_hub.end_session_digests(revoked)
        if onboarding_bundle is not None:
            pass_payload = onboarding_pass_payload(
                onboarding_bundle,
                portal_path=settings.admin_secret_path,
            )
            session.pending_onboarding = (
                pass_payload.model_dump(mode="json") if pass_payload is not None else None
            )
        else:
            session.pending_onboarding = None
        return _success(
            request,
            nav_urls["users_page_url"],
            f"Organizer user action '{selected_action.value}' completed.",
        )

    @api_router.get(ADMIN_SUBROUTE_PAIRINGS_PAGE)
    async def admin_pairings_page(request: Request) -> Response:
        """Show every giver and recipient pair to the authorized organizer."""
        authorized = await _authorize_request(request, Permission.VIEW_REVEAL_BOARD)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        can_export_pairings = role_has_permission(
            session.role,
            Permission.EXPORT_PAIRINGS_WORKBOOK,
        )

        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed on admin pairings page.")
            return _storage_unavailable_json()

        locked, reveal_at, reveal_label, server_now = _reveal_gate()
        if locked:
            return Board(
                event=Event.model_validate(settings.for_draw(manifest)),
                pairs=[],
                locked=True,
                reveal_at_utc=reveal_at,
                reveal_at_label=reveal_label,
                server_now_utc=server_now,
                draw_ready=manifest is not None,
                participant_count=len(manifest.entries) if manifest is not None else 0,
                viewer=viewer_profile(session),
                can_export_pairings=can_export_pairings,
            ).response()

        try:
            pairings_by_giver_id = await _resolve_pairings(manifest) if manifest is not None else {}
        except (CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Pairings decryption or commitment check failed on pairings page.")
            return failure(HTTPStatus.INTERNAL_SERVER_ERROR, "Could not verify the pairings.")

        recipient_by_name = (
            {entry.giver_name: entry.giver_email for entry in manifest.entries}
            if manifest is not None
            else {}
        )
        return Board(
            event=Event.model_validate(settings.for_draw(manifest)),
            pairs=[
                Pair(
                    giver=entry.giver_name,
                    recipient=pairings_by_giver_id[entry.giver_id],
                    recipient_email=recipient_by_name[pairings_by_giver_id[entry.giver_id]],
                )
                for entry in manifest.entries
            ]
            if manifest
            else [],
            locked=False,
            reveal_at_utc=reveal_at,
            reveal_at_label=reveal_label,
            server_now_utc=server_now,
            draw_ready=manifest is not None,
            participant_count=len(manifest.entries) if manifest is not None else 0,
            viewer=viewer_profile(session),
            can_export_pairings=can_export_pairings,
        ).response()

    @api_router.post("")
    async def admin_login(
        request: Request,
        username: str | None = Form(default=None),
        admin_pin: str = Form(default=""),
        totp_code: str = Form(default=""),
    ) -> Response:
        """Authenticate an organizer and apply independent IP and identity limits."""
        client_ip = extract_client_ip(
            request,
            trust_proxy_headers=settings.trust_proxy_headers,
        )
        ip_rate_key = f"admin_login_ip:{client_ip}"
        effective_username = settings.admin_username if username is None else username
        cleaned_user = effective_username.strip().lower()
        user_rate_key = (
            "admin_login_user:" + hashlib.sha256(cleaned_user.encode("utf-8")).hexdigest()
            if cleaned_user
            else None
        )
        if rate_limiter.is_limited(ip_rate_key) or (
            user_rate_key is not None and rate_limiter.is_limited(user_rate_key)
        ):
            return failure(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Too many failed organizer login attempts. Try again later.",
            )

        try:
            authenticated = await authenticator.authenticate_user(
                username=effective_username,
                candidate_pin=admin_pin,
                candidate_totp=totp_code,
                database=database,
            )
        except ManifestStorageError:
            logger.exception("Organizer identity storage read failed during login.")
            return _storage_unavailable_json()
        if authenticated is None:
            rate_limiter.record_failure(ip_rate_key)
            if user_rate_key is not None:
                rate_limiter.record_failure(user_rate_key)
            return failure(
                HTTPStatus.UNAUTHORIZED,
                "Invalid organizer credentials or authenticator code.",
            )

        destination = settings.admin_secret_path + role_home_subroute(authenticated.role)
        response = completed(destination)
        response.set_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            value=authenticator.sessions.create_session_token(
                user_id=authenticated.user_id,
                username=authenticated.username,
                role=authenticated.role,
                is_bootstrap=authenticated.is_bootstrap,
                credential_revision=authenticated.credential_revision,
            ),
            max_age=ADMIN_SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite="strict",
            secure=settings.is_live,
            path=settings.admin_secret_path,
        )
        return response

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_UNREVEALED)
    async def download_unrevealed_xlsx(request: Request) -> Response:
        """Download a workbook of participants who have not revealed yet."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        manifest = await _live_manifest_for_export("unrevealed")
        if isinstance(manifest, Response):
            return manifest

        xlsx_bytes = await asyncio.to_thread(export_unrevealed_excel_bytes, manifest)
        return _attachment_response(
            xlsx_bytes,
            filename=f"unrevealed_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_UNDISPATCHED)
    async def download_undispatched_xlsx(request: Request) -> Response:
        """Download a workbook of participants not yet marked as dispatched."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        manifest = await _live_manifest_for_export("undispatched")
        if isinstance(manifest, Response):
            return manifest

        xlsx_bytes = await asyncio.to_thread(export_undispatched_excel_bytes, manifest)
        return _attachment_response(
            xlsx_bytes,
            filename=f"undispatched_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_UNRECEIVED)
    async def download_unreceived_xlsx(request: Request) -> Response:
        """Download participants who have not confirmed gift receipt."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        manifest = await _live_manifest_for_export("unreceived")
        if isinstance(manifest, Response):
            return manifest

        xlsx_bytes = await asyncio.to_thread(export_unreceived_excel_bytes, manifest)
        return _attachment_response(
            xlsx_bytes,
            filename=f"unreceived_{safe_filename_slug(manifest.draw_id)}.xlsx",
        )

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_PAIRINGS)
    async def download_pairings_xlsx(request: Request) -> Response:
        """Download a workbook of all giver and recipient pairs."""
        authorized = await _authorize_request(request, Permission.EXPORT_PAIRINGS_WORKBOOK)
        if isinstance(authorized, Response):
            return authorized
        manifest = await _live_manifest_for_export("pairings")
        if isinstance(manifest, Response):
            return manifest
        locked, _, reveal_label, _ = _reveal_gate()
        if locked:
            return failure(HTTPStatus.FORBIDDEN, f"Pairings unlock {reveal_label}.")

        try:
            pairings_by_giver_id = await _resolve_pairings(manifest)
        except (CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Pairings decryption failed during pairings .xlsx export.")
            return failure(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Unable to decrypt or verify pairings",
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

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_TEMPLATE)
    async def download_sample_template(request: Request) -> Response:
        """Download a sample participant workbook to fill in."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        xlsx_bytes = await asyncio.to_thread(generate_sample_template_bytes)
        return _attachment_response(xlsx_bytes, filename="sample_participants.xlsx")

    @downloads_router.get(ADMIN_SUBROUTE_DOWNLOAD_REGISTRATIONS)
    async def download_registrations_xlsx(request: Request) -> Response:
        """Download a workbook of everyone who has registered."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        try:
            registrations = await repository.fetch_registrations()
        except ManifestStorageError:
            logger.exception("Storage read failed during registrations .xlsx export.")
            return _storage_unavailable_json()
        xlsx_bytes = await asyncio.to_thread(export_registrations_excel_bytes, registrations)
        return _attachment_response(xlsx_bytes, filename="registered_participants.xlsx")

    @api_router.post(ADMIN_SUBROUTE_TOGGLE_REGISTRATION)
    async def admin_toggle_registration(
        request: Request,
        action: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Open or close participant registration."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        if rejected := await _check_submission(request, submission_id):
            return rejected
        if action not in RegistrationAction:
            return failure(HTTPStatus.BAD_REQUEST, "Choose open or close registration.")
        want_open = action.strip().lower() == RegistrationAction.OPEN
        try:
            is_open = await repository.set_registration_open(want_open)
        except ManifestStorageError:
            logger.exception("Failed to toggle registration lock state.")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Unable to update registration state because storage is temporarily unreachable.",
            )
        state_msg = (
            "Participant registration is now OPEN (/register is accepting signups)."
            if is_open
            else "Participant registration is now CLOSED (roster locked for the draw)."
        )
        return _success(request, nav_urls["setup_page_url"], state_msg)

    @api_router.post(ADMIN_SUBROUTE_INIT_DRAW_FROM_REGISTRATIONS)
    async def admin_init_draw_from_registrations(
        request: Request,
        force_reinitialize: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Create the draw from the people who registered themselves."""
        authorized = await _authorize_request(request, Permission.INITIALIZE_DRAW)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        force_flag = _form_flag(force_reinitialize)
        if force_flag and not role_has_permission(
            session.role,
            Permission.FORCE_REINITIALIZE_DRAW,
        ):
            return failure(
                HTTPStatus.FORBIDDEN,
                "Only Super Admin may overwrite an existing draw.",
            )
        if rejected := await _check_submission(request, submission_id):
            return rejected
        try:
            registrations = await repository.fetch_registrations()
        except ManifestStorageError:
            logger.exception("Failed to fetch registrations for draw initialization.")
            return _storage_unavailable_json()
        return await _initialize_draw_and_respond(
            request,
            registrations,
            force_flag=force_flag,
            source_label=f"from {len(registrations)} self-service form signups",
        )

    @api_router.post(ADMIN_SUBROUTE_INIT_DRAW)
    async def admin_init_draw(
        request: Request,
        excel_file: UploadFile | None = File(default=None),  # noqa: B008
        sheet_name: str = Form(default=""),
        force_reinitialize: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Create the draw from an uploaded participant file."""
        authorized = await _authorize_request(request, Permission.INITIALIZE_DRAW)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        force_flag = _form_flag(force_reinitialize)
        if force_flag and not role_has_permission(
            session.role,
            Permission.FORCE_REINITIALIZE_DRAW,
        ):
            return failure(
                HTTPStatus.FORBIDDEN,
                "Only Super Admin may overwrite an existing draw.",
            )
        if rejected := await _check_submission(request, submission_id):
            return rejected
        if excel_file is None:
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Please select a valid .xlsx or .csv team file to upload.",
            )

        try:
            raw_bytes = await excel_file.read(MAX_EXCEL_FILE_BYTES + 1)
        finally:
            await excel_file.close()

        if len(raw_bytes) > MAX_EXCEL_FILE_BYTES:
            max_mb = MAX_EXCEL_FILE_BYTES // (1024 * 1024)
            return failure(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Uploaded file exceeds the maximum allowed size of {max_mb} MB.",
            )

        cleaned_sheet = sheet_name.strip() or None

        try:
            participants = await asyncio.to_thread(
                read_participants_tabular_bytes,
                raw_bytes,
                filename=excel_file.filename or "",
                sheet_name=cleaned_sheet,
            )
        except ExcelValidationError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))

        return await _initialize_draw_and_respond(
            request,
            participants,
            force_flag=force_flag,
            source_label=f"for {len(participants)} participants",
        )

    @api_router.post(ADMIN_SUBROUTE_EMAIL_ACTION, dependencies=[Depends(serialize_assignments)])
    async def admin_email_action(
        request: Request,
        email_kind: str = Form(default=EmailCampaignKind.INVITES),
        delivery_mode: str = Form(default=EmailDeliveryMode.ZIP),
        arrival_date: str = Form(default=""),
        include_revealed: str = Form(default=""),
        retry_at: str | None = Form(default=None),
        draw_id: str = Form(default=""),
        force_early: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Send or download an email campaign, or retry the failed recipients."""
        authorized = await _authorize_request(request, Permission.SEND_FOLLOWUP_CAMPAIGNS)
        if isinstance(authorized, Response):
            return authorized
        session = authorized
        try:
            selected_mode = EmailDeliveryMode(delivery_mode)
            parsed_kind = EmailCampaignKind(email_kind.strip())
        except ValueError:
            return failure(HTTPStatus.BAD_REQUEST, "Unsupported campaign mode or email kind.")
        if selected_mode == EmailDeliveryMode.ZIP and not role_has_permission(
            session.role,
            Permission.DOWNLOAD_CAMPAIGN_DRAFTS,
        ):
            return failure(
                HTTPStatus.FORBIDDEN,
                "Raw email draft downloads require Super Admin access.",
            )
        if (
            parsed_kind not in FOLLOWUP_CAMPAIGN_KINDS or _form_flag(force_early)
        ) and not role_has_permission(session.role, Permission.SEND_ALL_CAMPAIGNS):
            return failure(
                HTTPStatus.FORBIDDEN,
                "Your organizer role may only send follow-up campaigns.",
            )
        if rejected := await _check_submission(
            request,
            submission_id,
            download=selected_mode == EmailDeliveryMode.ZIP,
        ):
            return rejected
        email_state = resolve_portal_email_state(settings, injected=email)
        if selected_mode == EmailDeliveryMode.WEBHOOK:
            try:
                ensure_mail_allowed(settings)
            except SeedBlocksMailError as exc:
                return failure(HTTPStatus.CONFLICT, str(exc))
        if selected_mode in {EmailDeliveryMode.WEBHOOK, EmailDeliveryMode.QUEUE}:
            if email_state.delivery_mode != selected_mode:
                return failure(
                    HTTPStatus.CONFLICT,
                    "Email delivery configuration changed. Refresh before sending.",
                )
            if not email_state.provider_ready:
                return failure(
                    HTTPStatus.BAD_REQUEST
                    if selected_mode == EmailDeliveryMode.WEBHOOK
                    else HTTPStatus.CONFLICT,
                    email_state.provider_note
                    or "Email delivery is not ready. Refresh before sending.",
                )
            if selected_mode == EmailDeliveryMode.WEBHOOK and email_state.plugin is None:
                return failure(
                    HTTPStatus.CONFLICT,
                    "Email provider is unavailable. Refresh before sending.",
                )

        try:
            manifest = await _sync_and_get_live_manifest()
        except ManifestStorageError:
            logger.exception("Storage read failed during admin email action.")
            return _storage_unavailable_json()

        if manifest is None:
            return failure(HTTPStatus.NOT_FOUND, "No active DrawManifest found.")

        include_rev_flag = _form_flag(include_revealed)
        if parsed_kind in RECEIPT_KINDS:
            try:
                enforce_receipt_campaign_gate(
                    manifest,
                    percent=settings.receipt_min_dispatched_percent,
                    force=_form_flag(force_early),
                )
            except ReceiptCampaignGateError as exc:
                return failure(HTTPStatus.CONFLICT, str(exc))
        if selected_mode == EmailDeliveryMode.QUEUE:
            try:
                queued_count = await _queue_campaign_request(
                    manifest,
                    kind=parsed_kind,
                    arrival_date=arrival_date,
                    include_revealed=include_rev_flag,
                    retry_at=retry_at,
                    draw_id=draw_id,
                )
            except MissingPinVaultError as exc:
                return failure(HTTPStatus.BAD_REQUEST, str(exc))
            except _CampaignQueueRequestError as exc:
                return failure(HTTPStatus.CONFLICT, str(exc))
            except CampaignConflictError:
                return failure(
                    HTTPStatus.CONFLICT,
                    "This campaign already has pending or actively sending email requests.",
                )
            except QueueUnavailableError:
                logger.exception("Failed to queue organizer email campaign")
                return failure(HTTPStatus.SERVICE_UNAVAILABLE, "Email queue is unavailable.")
            return _success(
                request,
                nav_urls["email_page_url"],
                f"Queued {queued_count} '{parsed_kind.value}' emails for the mail consumer.",
            )

        try:
            if retry_at is not None:
                previous = manifest.deliveries.get(parsed_kind)
                if (
                    selected_mode != EmailDeliveryMode.WEBHOOK
                    or draw_id != manifest.draw_id
                    or not previous
                    or previous.recorded_at != retry_at
                    or not previous.failed
                ):
                    return failure(HTTPStatus.CONFLICT, _CAMPAIGN_CHANGED_MSG)
                retry = await build_retry_batch(
                    manifest, parsed_kind, settings, pbkdf2_iterations=pbkdf2_iterations
                )
                if retry is None:
                    return failure(HTTPStatus.CONFLICT, _NO_FAILED_RECIPIENTS_MSG)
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
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except (ValueError, CryptoDecryptionError, ZeroKnowledgeProofError):
            logger.exception("Failed to decrypt or verify email campaign payloads.")
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Unable to decrypt or verify campaign payloads. Check MASTER_ENCRYPTION_KEY.",
            )

        if selected_mode == EmailDeliveryMode.WEBHOOK:
            failed: frozenset[int] = frozenset()
            try:
                assert email_state.plugin is not None
                try:
                    sent_count = await email_state.plugin.send_messages(
                        [prepared for _, prepared in batch.named_emails]
                    )
                except PartialDeliveryError as partial:
                    sent_count, failed = partial.sent, partial.failed_indexes
                await batch.record_delivery(repository, manifest.draw_id, sent_count, failed)
            except ManifestStorageError:
                logger.exception("Failed to persist dispatch requests after delivery")
                return failure(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "Mail sent. Portal update failed. Check before resending.",
                )
            except EmailConfigurationError:
                logger.warning("Email provider configuration rejected.", exc_info=True)
                return failure(
                    HTTPStatus.BAD_REQUEST,
                    "Configure a valid email provider before sending.",
                )
            except EmailTransportError:
                logger.exception("Email provider delivery failed.")
                return failure(
                    HTTPStatus.BAD_GATEWAY,
                    "Delivery could not be confirmed. Check sent mail before resending.",
                )
            if failed:
                return failure(
                    HTTPStatus.BAD_GATEWAY,
                    f"Sent {sent_count}. Failed {len(failed)}. Check sent mail before retrying.",
                )
            return _success(
                request,
                nav_urls["email_page_url"],
                f"Dispatched {sent_count} '{parsed_kind.value}' emails via "
                f"{email_state.plugin.label}.",
            )

        zip_bytes = await asyncio.to_thread(build_eml_zip_bytes, batch.named_emails)
        return _attachment_response(
            zip_bytes,
            filename=batch.zip_filename,
            media_type=_ZIP_MEDIA_TYPE,
        )

    @api_router.post(ADMIN_SUBROUTE_EMAIL_REVIEW, dependencies=[Depends(serialize_assignments)])
    async def resolve_uncertain_email(
        request: Request,
        giver_id: str = Form(default=""),
        email_kind: str = Form(default=""),
        draw_id: str = Form(default=""),
        review_action: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Mark an uncertain send complete or explicitly return it to pending."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        if rejected := await _check_submission(request, submission_id):
            return rejected
        try:
            action = EmailReviewAction(review_action.strip())
        except ValueError:
            return failure(HTTPStatus.BAD_REQUEST, "Unsupported email review action.")
        try:
            manifest = await _sync_and_get_live_manifest()
            if manifest is None or manifest.draw_id != draw_id:
                return failure(HTTPStatus.CONFLICT, "Campaign changed. Refresh before reviewing.")
            jobs = await queue.review_jobs(manifest)
        except (ManifestStorageError, QueueUnavailableError):
            logger.exception("Unable to load uncertain email jobs")
            return failure(HTTPStatus.SERVICE_UNAVAILABLE, "Email review is unavailable.")
        try:
            kind: RecoveryKind | EmailCampaignKind
            try:
                kind = RecoveryKind(email_kind.strip())
            except ValueError:
                kind = EmailCampaignKind(email_kind.strip())
        except ValueError:
            return failure(HTTPStatus.BAD_REQUEST, "Unsupported email kind.")
        job = next(
            (
                candidate
                for candidate in jobs
                if candidate.giver_id == giver_id and candidate.kind == kind
            ),
            None,
        )
        if job is None:
            return failure(HTTPStatus.CONFLICT, "Email review changed. Refresh and try again.")
        try:
            resolved = await resolve_email_review(
                settings, repository, queue, manifest, job, action
            )
        except ManifestStorageError:
            logger.exception("Failed to apply organizer review side effect")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Email review was claimed, but its portal update failed. Try again later.",
            )
        except QueueUnavailableError:
            logger.exception("Failed to settle organizer email review")
            return failure(HTTPStatus.CONFLICT, "Email review changed. Refresh and try again.")
        if not resolved:
            return failure(HTTPStatus.CONFLICT, "Email review changed. Refresh and try again.")
        return _success(
            request,
            nav_urls["email_page_url"],
            (
                f"Marked '{email_kind}' as sent for review."
                if action == EmailReviewAction.MARK_SENT
                else f"Queued '{email_kind}' again for retry."
            ),
        )

    @api_router.post(
        ADMIN_SUBROUTE_CHECK_IN_STATUS,
        dependencies=[Depends(serialize_assignments)],
    )
    async def admin_check_in_status(
        request: Request,
        draw_id: str = Form(default=""),
        giver_id: str = Form(default=""),
        purpose: str = Form(default=""),
        status_value: str = Form(default=""),
        return_to: str = Form(default=OrganizerCheckInReturnPage.ACTIONS),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Persist a token-validated organizer check-in without trusting a stale draw.

        Invalid values return 400, stale or thank-you-locked writes return 409, and storage
        failures return a non-leaking 503 response.
        """
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        if rejected := await _check_submission(request, submission_id):
            return rejected
        cleaned_giver = giver_id.strip()
        if not draw_id or not cleaned_giver or len(cleaned_giver) > MAX_CREDENTIAL_INPUT_LENGTH:
            return failure(HTTPStatus.BAD_REQUEST, "Select a participant and an active draw.")
        try:
            selected_purpose = CheckInPurpose(purpose.strip())
            selected_status = AdminCheckInState(status_value.strip())
            selected_page = OrganizerCheckInReturnPage(return_to.strip())
        except ValueError:
            return failure(
                HTTPStatus.BAD_REQUEST, "Choose a valid check-in status and return page."
            )
        try:
            await repository.record_check_in_status(
                cleaned_giver,
                answer=selected_status.answer,
                updated_at_iso=datetime.now(UTC).isoformat(),
                purpose=selected_purpose,
                expected_draw_id=draw_id,
            )
        except KeyError:
            return failure(HTTPStatus.BAD_REQUEST, "Unknown participant Giver ID.")
        except ThankYouAlreadySubmittedError as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        except ManifestOverwriteError:
            return failure(HTTPStatus.CONFLICT, "The active draw changed. Refresh and try again.")
        except ManifestStorageError:
            logger.exception("Could not persist organizer check-in status")
            return _storage_unavailable_json()
        destination = (
            nav_urls["activity_page_url"]
            if selected_page == OrganizerCheckInReturnPage.ACTIVITY
            else nav_urls["actions_page_url"]
        )
        return _success(
            request,
            destination,
            f"Updated {selected_purpose.value} status for '{cleaned_giver}'.",
        )

    @api_router.post(
        ADMIN_SUBROUTE_CONFIRM_FALLBACK,
        dependencies=[Depends(serialize_assignments)],
    )
    async def confirm_fallback(
        request: Request,
        draw_id: str = Form(default=""),
        giver_id: str = Form(default=""),
        confirmed: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Record that a pending participant was sent their result by hand."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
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
                return failure(
                    HTTPStatus.CONFLICT,
                    "Select a pending participant and confirm the manual send.",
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
            return _storage_unavailable_json()
        return _success(
            request,
            nav_urls["actions_page_url"],
            "Manual direct reveal recorded. No additional email sent.",
        )

    @api_router.post(ADMIN_SUBROUTE_RESET_STATUS)
    async def admin_reset_status(
        request: Request,
        reset_scope: str = Form(default=""),
        giver_id: str = Form(default=""),
        submission_id: str = Form(default=""),
    ) -> Response:
        """Reset reveal status for one participant, fallback ones or everyone."""
        authorized = await _authorize_request(request)
        if isinstance(authorized, Response):
            return authorized
        if rejected := await _check_submission(request, submission_id):
            return rejected

        cleaned_giver = giver_id.strip()
        if (
            reset_scope not in ResetScope
            or (reset_scope == ResetScope.SINGLE) != bool(cleaned_giver)
            or len(cleaned_giver) > MAX_CREDENTIAL_INPUT_LENGTH
        ):
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Choose a reset scope and select a participant for a single reset.",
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
            return failure(
                HTTPStatus.BAD_REQUEST, f"Unknown participant Giver ID '{cleaned_giver}'."
            )
        except ManifestStorageError:
            logger.exception("Storage failure during participant status reset.")
            return _storage_unavailable_json()

        return _success(request, nav_urls["actions_page_url"], msg)

    @api_router.post(ADMIN_SUBROUTE_LOGOUT)
    async def admin_logout(request: Request) -> Response:
        """Sign the organizer out."""
        cookie_token = request.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        live_hub.end_session_streams(cookie_token)
        authenticator.sessions.end_session(cookie_token)
        response = completed(settings.admin_secret_path)
        response.delete_cookie(
            key=ADMIN_SESSION_COOKIE_NAME,
            path=settings.admin_secret_path,
        )
        return response

    return downloads_router, api_router
