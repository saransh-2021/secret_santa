"""Preview, renew and explicitly confirm participant email choices."""

import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from backend.api import api_request, failure
from backend.api.participant import Event, Link
from backend.constants import (
    ROUTE_DISPATCH_EMAIL,
    ROUTE_INDEX,
    DispatchAnswer,
    ParticipantText,
    RecoveryKind,
)
from backend.models.domain import DrawManifest, EncryptedEntry
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import ManifestStorageError
from backend.repositories.recovery_queue import QueueUnavailableError
from backend.security.dispatch_email import ExpiredDispatchLink, read_dispatch_link
from backend.services.recovery import RecoveryDeliveryError, RecoveryMailer, eligible_for_recovery

logger = logging.getLogger(__name__)


def build_dispatch_email_router(
    *, repository: BaseManifestRepository, recovery: RecoveryMailer, templates: Jinja2Templates
) -> APIRouter:
    """Share the existing repository, template environment and recovery limits."""
    router = APIRouter(default_response_class=HTMLResponse)
    limited = "Please wait a few minutes before requesting another email."

    def page(
        request: Request,
        status: HTTPStatus = HTTPStatus.OK,
        message: str = "",
        *,
        dispatch_token: str | None = None,
        expired_token: str | None = None,
        is_dispatched: bool = False,
    ) -> Response:
        if api_request(request):
            if status >= HTTPStatus.BAD_REQUEST:
                return failure(status, message, renewable=bool(expired_token))
            return Link(
                event=Event.model_validate(
                    getattr(request.state, "event_settings", recovery.settings)
                ),
                message=message,
                choice=is_dispatched if dispatch_token else None,
            ).response(status)
        return templates.TemplateResponse(
            request=request,
            name="dispatch_confirm.html",
            status_code=status,
            context={
                "settings": getattr(request.state, "event_settings", recovery.settings),
                "message": message,
                "portal": ROUTE_INDEX,
                "expired_token": expired_token,
                "dispatch_token": dispatch_token,
                "is_dispatched": is_dispatched,
            },
        )

    async def renew(request: Request, manifest: DrawManifest, entry: EncryptedEntry) -> Response:
        if not recovery.enabled:
            return page(
                request, HTTPStatus.SERVICE_UNAVAILABLE, "Contact your organizer for a new link."
            )
        try:
            if not await recovery.resend_dispatch(manifest, entry):
                return page(request, HTTPStatus.TOO_MANY_REQUESTS, limited)
        except (RecoveryDeliveryError, QueueUnavailableError):
            logger.exception("Dispatch link delivery failed for giver_id=%s", entry.giver_id)
            return page(
                request,
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Email unavailable. Use the portal or contact your organizer.",
            )
        if recovery.queue is not None:
            return page(
                request, HTTPStatus.ACCEPTED, "Your request is queued for the next Outlook send."
            )
        return page(request, message="Check your inbox for fresh dispatch links.")

    async def save(request: Request, draw_id: str, giver_id: str, dispatched: bool) -> Response:
        saved = await repository.record_dispatch_status(
            giver_id,
            email_draw_id=draw_id,
            dispatched=dispatched,
            updated_at_iso=datetime.now(UTC).isoformat(),
        )
        if saved.dispatched and not dispatched:
            return page(
                request,
                message=(
                    "Your gift is already marked as dispatched. Use the portal for corrections."
                ),
            )
        message = (
            "Thank you! Your gift is marked as dispatched."
            if dispatched
            else (
                f"Thank you! When you send your gift, use {ParticipantText.DISPATCHED} "
                "in the same email."
            )
        )
        return page(request, message=message)

    @router.get(ROUTE_DISPATCH_EMAIL)
    async def email_landing(request: Request) -> Response:
        return page(request)

    @router.post(ROUTE_DISPATCH_EMAIL)
    async def email_response(
        request: Request,
        dispatch_token: str = Form(default=""),
        confirm: Literal["1"] | None = Form(default=None),
        resend: Literal["1"] | None = Form(default=None),
    ) -> Response:
        if resend and not recovery.allow_client(request):
            return page(request, HTTPStatus.TOO_MANY_REQUESTS, limited)
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return page(request, HTTPStatus.NOT_FOUND, "There is no active draw.")
            request.state.event_settings = recovery.settings.for_draw(manifest)
            link = read_dispatch_link(
                dispatch_token, settings=recovery.settings, draw_id=manifest.draw_id
            )
            invalid = "This link is invalid. Use your PIN in the portal."
            if link is None:
                return page(request, HTTPStatus.FORBIDDEN, invalid)
            entry = next(
                (item for item in manifest.entries if item.giver_id == link.giver_id), None
            )
            if entry is None:
                return page(request, HTTPStatus.FORBIDDEN, invalid)
            eligible = eligible_for_recovery(entry, RecoveryKind.DISPATCH)
            if resend:
                if confirm or not isinstance(link, ExpiredDispatchLink):
                    return page(
                        request, HTTPStatus.BAD_REQUEST, "Only expired links can be renewed."
                    )
                if not eligible:
                    return page(request, HTTPStatus.FORBIDDEN, "Please contact your organizer.")
                return await renew(request, manifest, entry)
            if isinstance(link, ExpiredDispatchLink):
                return page(
                    request,
                    HTTPStatus.FORBIDDEN,
                    "This link has expired. You can still use your PIN in the portal.",
                    expired_token=dispatch_token if recovery.enabled and eligible else None,
                )
            dispatched = link.answer == DispatchAnswer.YES
            if confirm:
                return await save(request, manifest.draw_id, entry.giver_id, dispatched)
            message = (
                "You have dispatched your gift."
                if dispatched
                else "You have not dispatched your gift yet."
            )
            return page(
                request, message=message, dispatch_token=dispatch_token, is_dispatched=dispatched
            )
        except (ManifestStorageError, KeyError):
            logger.exception("Unable to process dispatch confirmation")
            return page(
                request, HTTPStatus.SERVICE_UNAVAILABLE, "Please reopen your email link later."
            )

    return router
