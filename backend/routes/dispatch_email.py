"""Preview, renew, and explicitly confirm participant dispatch email links."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Form, Request, Response

from backend.api import failure
from backend.api.participant import Event, Link, exchange_stage_steps
from backend.constants import (
    CHECK_IN_SPECS,
    CheckInPurpose,
    DispatchAnswer,
    ParticipantText,
)
from backend.database import ManifestRepository, ManifestStorageError, QueueUnavailableError
from backend.models.domain import DrawManifest, EncryptedEntry
from backend.security.dispatch_email import ExpiredCheckInLink, read_check_in_link
from backend.services.recovery import RecoveryDeliveryError, RecoveryMailer, eligible_for_recovery

logger = logging.getLogger(__name__)


def build_check_in_email_router(
    *,
    repository: ManifestRepository,
    recovery: RecoveryMailer,
    purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
) -> APIRouter:
    """Mount purpose-scoped email preview, confirmation, and link renewal endpoints."""
    router = APIRouter()
    spec = CHECK_IN_SPECS[purpose]
    limited = "Please wait a few minutes before requesting another email."

    def respond(
        request: Request,
        status: HTTPStatus = HTTPStatus.OK,
        message: str = "",
        *,
        dispatch_token: str | None = None,
        expired_token: str | None = None,
        is_dispatched: bool = False,
    ) -> Response:
        """Build a failure reply for error statuses, otherwise the link page reply."""
        if status >= HTTPStatus.BAD_REQUEST:
            return failure(status, message, renewable=bool(expired_token))
        active_settings = getattr(request.state, "event_settings", recovery.settings)
        manifest = getattr(request.state, "manifest", None)
        return Link(
            event=Event.model_validate(active_settings),
            message=message,
            choice=is_dispatched if dispatch_token else None,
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

    async def renew(request: Request, manifest: DrawManifest, entry: EncryptedEntry) -> Response:
        """Email fresh dispatch links, or queue the request for the next Outlook send."""
        if not recovery.enabled:
            return respond(
                request, HTTPStatus.SERVICE_UNAVAILABLE, "Contact your organizer for a new link."
            )
        try:
            if not await recovery.resend_check_in(manifest, entry, purpose):
                return respond(request, HTTPStatus.TOO_MANY_REQUESTS, limited)
        except (RecoveryDeliveryError, QueueUnavailableError):
            logger.exception("Dispatch link delivery failed for giver_id=%s", entry.giver_id)
            return respond(
                request,
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Email unavailable. Use the portal or contact your organizer.",
            )
        if recovery.queue is not None:
            return respond(
                request,
                HTTPStatus.ACCEPTED,
                "Your request is queued for the active mail worker.",
            )
        noun = "receipt" if purpose == CheckInPurpose.RECEIPT else "dispatch"
        return respond(request, message=f"Check your inbox for fresh {noun} links.")

    async def save(request: Request, draw_id: str, giver_id: str, answered_yes: bool) -> Response:
        """Record one confirmed email answer and reply with purpose-specific copy."""
        updated_at = datetime.now(UTC).isoformat()
        saved = await repository.record_check_in_status(
            giver_id,
            answer=answered_yes,
            updated_at_iso=updated_at,
            purpose=purpose,
            email_draw_id=draw_id,
        )
        if getattr(saved, spec.status_attr) and not answered_yes:
            noun = "dispatched" if purpose == CheckInPurpose.DISPATCH else "received"
            return respond(
                request,
                message=f"Your gift is already marked as {noun}. Use the portal for corrections.",
            )
        if purpose == CheckInPurpose.DISPATCH:
            message = (
                "Thank you! Your gift is marked as dispatched."
                if answered_yes
                else (
                    f"Thank you! When you send your gift, use {ParticipantText.DISPATCHED} "
                    "in the same email."
                )
            )
        else:
            message = (
                "Thank you! Your gift is marked as received."
                if answered_yes
                else (
                    f"Thank you! When your gift arrives, use {ParticipantText.RECEIVED} "
                    "in the same email."
                )
            )
        return respond(request, message=message)

    @router.get(spec.email_route)
    async def email_landing(request: Request) -> Response:
        """Show the dispatch link landing page."""
        return respond(request)

    @router.post(spec.email_route)
    async def email_response(
        request: Request,
        dispatch_token: str = Form(default="", alias=spec.token_form_field),
        confirm: Literal["1"] | None = Form(default=None),
        resend: Literal["1"] | None = Form(default=None),
    ) -> Response:
        """Preview, confirm or renew a dispatch link from an email."""
        if resend and not recovery.allow_client(request):
            return respond(request, HTTPStatus.TOO_MANY_REQUESTS, limited)
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return respond(request, HTTPStatus.NOT_FOUND, "There is no active draw.")
            request.state.manifest = manifest
            request.state.event_settings = recovery.settings.for_draw(manifest)
            link = read_check_in_link(
                dispatch_token,
                settings=recovery.settings,
                draw_id=manifest.draw_id,
                purpose=purpose,
            )
            invalid = "This link is invalid. Use your PIN in the portal."
            if link is None:
                return respond(request, HTTPStatus.FORBIDDEN, invalid)
            entry = next(
                (item for item in manifest.entries if item.giver_id == link.giver_id), None
            )
            if entry is None:
                return respond(request, HTTPStatus.FORBIDDEN, invalid)
            eligible = eligible_for_recovery(entry, spec.recovery_kind)
            if resend:
                if confirm or not isinstance(link, ExpiredCheckInLink):
                    return respond(
                        request, HTTPStatus.BAD_REQUEST, "Only expired links can be renewed."
                    )
                if not eligible:
                    return respond(request, HTTPStatus.FORBIDDEN, "Please contact your organizer.")
                return await renew(request, manifest, entry)
            if isinstance(link, ExpiredCheckInLink):
                return respond(
                    request,
                    HTTPStatus.FORBIDDEN,
                    "This link has expired. You can still use your PIN in the portal.",
                    expired_token=dispatch_token if recovery.enabled and eligible else None,
                )
            answered_yes = link.answer == DispatchAnswer.YES
            if confirm:
                return await save(request, manifest.draw_id, entry.giver_id, answered_yes)
            if purpose == CheckInPurpose.DISPATCH:
                message = (
                    "You have dispatched your gift."
                    if answered_yes
                    else "You have not dispatched your gift yet."
                )
            else:
                message = (
                    "You have received your gift."
                    if answered_yes
                    else "You have not received your gift yet."
                )
            return respond(
                request,
                message=message,
                dispatch_token=dispatch_token,
                is_dispatched=answered_yes,
            )
        except (ManifestStorageError, KeyError):
            logger.exception("Unable to process dispatch confirmation")
            return respond(
                request, HTTPStatus.SERVICE_UNAVAILABLE, "Please reopen your email link later."
            )

    return router


def build_dispatch_email_router(
    *, repository: ManifestRepository, recovery: RecoveryMailer
) -> APIRouter:
    """Mount dispatch email preview, confirmation, and link renewal endpoints."""
    return build_check_in_email_router(
        repository=repository,
        recovery=recovery,
        purpose=CheckInPurpose.DISPATCH,
    )
