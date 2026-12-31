"""Participant email requests and one-time recovery of the original PIN."""

from __future__ import annotations

import logging
from http import HTTPStatus

from fastapi import APIRouter, BackgroundTasks, Form, Request, Response

from backend.api import failure
from backend.api.participant import Event, Link, exchange_stage_steps
from backend.constants import (
    CHECK_IN_SPECS,
    MAX_RECOVERY_EMAIL_LENGTH,
    ROUTE_FORGOT_PIN,
    ROUTE_RECOVER_PIN,
    ROUTE_RESEND_CHECK_IN,
    CheckInPurpose,
    RecoveryKind,
)
from backend.database import ManifestRepository, ManifestStorageError, QueueUnavailableError
from backend.models.domain import DrawManifest
from backend.security.crypto import CryptoDecryptionError
from backend.security.sanitize import validate_and_normalize_email
from backend.services.campaigns import resolve_manifest_pins
from backend.services.recovery import (
    RecoveryMailer,
    check_in_purpose_for_recovery,
    eligible_for_recovery,
    open_check_in_recovery_kind,
)

logger = logging.getLogger(__name__)


def build_pin_recovery_router(
    *,
    repository: ManifestRepository,
    recovery: RecoveryMailer,
    pbkdf2_iterations: int,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> APIRouter:
    """Mount PIN requests, purpose resends, and one-use PIN redemption endpoints."""
    router = APIRouter()
    resend_specs = {spec.resend_route: spec for spec in CHECK_IN_SPECS.values()}
    unavailable = "Email recovery is unavailable. Please contact your organizer."

    def respond(
        status: HTTPStatus,
        message: str = "",
        *,
        pin: str | None = None,
        manifest: DrawManifest | None = None,
    ) -> Response:
        """Build a failure reply for error statuses, otherwise the recovery page reply."""
        if status >= HTTPStatus.BAD_REQUEST:
            return failure(status, message)
        active_settings = recovery.settings.for_draw(manifest)
        return Link(
            event=Event.model_validate(active_settings),
            message=message,
            pin=pin,
            exchange_stages=exchange_stage_steps(
                active_settings,
                manifest=manifest,
                draw_ready=(
                    manifest is not None
                    or recovery.settings._runtime_environment.active_draw_id is not None
                ),
                registration_open=recovery.settings._runtime_environment.registration_open,
            ),
        ).response(status)

    @router.get(ROUTE_FORGOT_PIN)
    @router.get(ROUTE_RESEND_CHECK_IN)
    @router.get(CHECK_IN_SPECS[CheckInPurpose.DISPATCH].resend_route)
    @router.get(CHECK_IN_SPECS[CheckInPurpose.RECEIPT].resend_route)
    async def request_form() -> Response:
        """Show the email request form, or an error when email recovery is off."""
        if not recovery.enabled:
            return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        return respond(HTTPStatus.OK)

    @router.post(ROUTE_FORGOT_PIN)
    @router.post(ROUTE_RESEND_CHECK_IN)
    @router.post(CHECK_IN_SPECS[CheckInPurpose.DISPATCH].resend_route)
    @router.post(CHECK_IN_SPECS[CheckInPurpose.RECEIPT].resend_route)
    async def request_email(
        request: Request,
        tasks: BackgroundTasks,
        email: str = Form(default=""),
    ) -> Response:
        """Request a PIN or server-selected check-in email with a neutral reply."""
        if not recovery.enabled:
            return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        if not recovery.allow_client(request):
            return respond(HTTPStatus.TOO_MANY_REQUESTS, "Please try again in a few minutes.")
        try:
            if len(email) > MAX_RECOVERY_EMAIL_LENGTH:
                raise ValueError("Address too long")
            address = validate_and_normalize_email(email)
        except ValueError:
            return respond(HTTPStatus.BAD_REQUEST, "Enter a valid email address.")
        try:
            manifest = await repository.refresh_if_clean()
        except ManifestStorageError:
            logger.exception("Storage unavailable during recovery request")
            return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        check_in_spec = next(
            (spec for route, spec in resend_specs.items() if request.url.path.endswith(route)),
            None,
        )
        unified_resend = request.url.path.endswith(ROUTE_RESEND_CHECK_IN)
        kind = (
            RecoveryKind.CHECK_IN
            if unified_resend
            else (check_in_spec.recovery_kind if check_in_spec else RecoveryKind.PIN)
        )
        if unified_resend:
            check_in_spec = None
        if manifest is not None:
            matches = [entry for entry in manifest.entries if entry.giver_email.lower() == address]
            entry = matches[0] if len(matches) == 1 else None
            if entry is not None and unified_resend:
                kind = open_check_in_recovery_kind(entry) or kind
            if entry is not None and not eligible_for_recovery(entry, kind):
                entry = None
            if recovery.queue is not None:
                try:
                    await recovery.queue.enqueue(manifest, entry.giver_id if entry else None, kind)
                except QueueUnavailableError:
                    logger.exception("Unable to queue participant email")
                    return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable, manifest=manifest)
            elif entry is not None:
                purpose = check_in_purpose_for_recovery(kind)
                if unified_resend and kind == RecoveryKind.CHECK_IN:
                    tasks.add_task(recovery.request_check_in_updates, manifest, entry, kind)
                elif unified_resend and purpose is not None:
                    tasks.add_task(recovery.request_check_in, manifest, entry, purpose)
                elif check_in_spec:
                    tasks.add_task(
                        recovery.request_check_in,
                        manifest,
                        entry,
                        check_in_spec.purpose,
                    )
                else:
                    tasks.add_task(recovery.request_pin, manifest, entry)
        if recovery.queue is not None:
            if check_in_spec or unified_resend:
                return respond(
                    HTTPStatus.ACCEPTED,
                    "Eligible requests are queued for your organizer's active mail worker. "
                    "If you're all caught up, no new check-in email will be sent. "
                    "Otherwise, check your inbox for the requested link.",
                    manifest=manifest,
                )
            return respond(
                HTTPStatus.ACCEPTED,
                "Eligible requests are queued for your organizer's active mail worker. "
                "If no email arrives, contact your organizer.",
                manifest=manifest,
            )
        if check_in_spec or unified_resend:
            return respond(
                HTTPStatus.ACCEPTED,
                "If a check-in is still pending, check your inbox for a fresh link. "
                "If you're all caught up, no new check-in email will be sent.",
                manifest=manifest,
            )
        return respond(
            HTTPStatus.ACCEPTED,
            "If your address is eligible, check your inbox for a private recovery link. "
            "If it doesn't arrive, contact your organizer.",
            manifest=manifest,
        )

    @router.get(ROUTE_RECOVER_PIN)
    async def recovery_landing() -> Response:
        """Show the PIN recovery landing page."""
        return respond(HTTPStatus.OK)

    @router.post(ROUTE_RECOVER_PIN)
    async def show_pin(token: str = Form(default="")) -> Response:
        """Show the original PIN once for a valid recovery link."""
        manifest: DrawManifest | None = None
        try:
            manifest = await repository.fetch_manifest()
            entry = await recovery.consume_pin(token, manifest) if manifest else None
            if manifest is None or entry is None:
                return respond(
                    HTTPStatus.FORBIDDEN,
                    "This link is invalid, used or expired.",
                    manifest=manifest,
                )
            pins = await resolve_manifest_pins(
                manifest,
                entries=[entry],
                pbkdf2_iterations=pbkdf2_iterations,
                master_key=recovery.settings.master_encryption_key.get_secret_value(),
            )
        except (ManifestStorageError, CryptoDecryptionError, QueueUnavailableError):
            logger.exception("PIN recovery unavailable")
            return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        pin = pins.get(entry.giver_id)
        if not pin:
            return respond(HTTPStatus.SERVICE_UNAVAILABLE, unavailable, manifest=manifest)
        return respond(HTTPStatus.OK, pin=pin, manifest=manifest)

    return router
