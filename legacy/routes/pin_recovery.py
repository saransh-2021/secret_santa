"""Participant email requests and one-time recovery of the original PIN."""

import logging
from http import HTTPStatus

from fastapi import APIRouter, BackgroundTasks, Form, Request, Response
from fastapi.templating import Jinja2Templates

from backend.api import api_request, failure
from backend.api.participant import Event, Link
from backend.constants import (
    MAX_RECOVERY_EMAIL_LENGTH,
    ROUTE_FORGOT_PIN,
    ROUTE_INDEX,
    ROUTE_RECOVER_PIN,
    ROUTE_RESEND_DISPATCH,
    RecoveryKind,
)
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import ManifestStorageError
from backend.repositories.recovery_queue import QueueUnavailableError
from backend.security.crypto import CryptoDecryptionError
from backend.security.sanitize import validate_and_normalize_email
from backend.services.campaigns import resolve_manifest_pins
from backend.services.recovery import RecoveryMailer, eligible_for_recovery

logger = logging.getLogger(__name__)


def build_pin_recovery_router(
    *,
    repository: BaseManifestRepository,
    recovery: RecoveryMailer,
    templates: Jinja2Templates,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Mount the PIN request, landing page and single-use redemption endpoints."""
    router = APIRouter()
    unavailable = "Email recovery is unavailable. Please contact your organizer."

    def page(
        request: Request,
        status: HTTPStatus,
        message: str = "",
        *,
        pin: str | None = None,
        redeem: bool = False,
    ) -> Response:
        if api_request(request):
            if status >= HTTPStatus.BAD_REQUEST:
                return failure(status, message)
            return Link(
                event=Event.model_validate(recovery.settings), message=message, pin=pin
            ).response(status)
        return templates.TemplateResponse(
            request=request,
            name="pin_recovery.html",
            status_code=status,
            context={
                "settings": recovery.settings,
                "dispatch": request.url.path.endswith(ROUTE_RESEND_DISPATCH),
                "portal": ROUTE_INDEX,
                "message": message,
                "pin": pin,
                "redeem": redeem,
                "max_email": MAX_RECOVERY_EMAIL_LENGTH,
            },
        )

    @router.get(ROUTE_FORGOT_PIN)
    @router.get(ROUTE_RESEND_DISPATCH)
    async def request_form(request: Request) -> Response:
        if not recovery.enabled:
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        return page(request, HTTPStatus.OK)

    @router.post(ROUTE_FORGOT_PIN)
    @router.post(ROUTE_RESEND_DISPATCH)
    async def request_email(
        request: Request, tasks: BackgroundTasks, email: str = Form(default="")
    ) -> Response:
        if not recovery.enabled:
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        if not recovery.allow_client(request):
            return page(request, HTTPStatus.TOO_MANY_REQUESTS, "Please try again in a few minutes.")
        try:
            if len(email) > MAX_RECOVERY_EMAIL_LENGTH:
                raise ValueError("Address too long")
            address = validate_and_normalize_email(email)
        except ValueError:
            return page(request, HTTPStatus.BAD_REQUEST, "Enter a valid email address.")
        try:
            manifest = await repository.refresh_if_clean()
        except ManifestStorageError:
            logger.exception("Storage unavailable during recovery request")
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        dispatch = request.url.path.endswith(ROUTE_RESEND_DISPATCH)
        kind = RecoveryKind.DISPATCH if dispatch else RecoveryKind.PIN
        if manifest is not None:
            matches = [entry for entry in manifest.entries if entry.giver_email.lower() == address]
            entry = matches[0] if len(matches) == 1 else None
            if entry is not None and not eligible_for_recovery(entry, kind):
                entry = None
            if recovery.queue is not None:
                try:
                    await recovery.queue.enqueue(manifest, entry.giver_id if entry else None, kind)
                except QueueUnavailableError:
                    logger.exception("Unable to queue participant email")
                    return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
            elif entry is not None:
                send = recovery.request_dispatch if dispatch else recovery.request_pin
                tasks.add_task(send, manifest, entry)
        if recovery.queue is not None:
            return page(
                request,
                HTTPStatus.ACCEPTED,
                "Eligible requests are queued for the next Outlook send by your organizer. "
                "If no email arrives, contact your organizer.",
            )
        if dispatch:
            return page(
                request,
                HTTPStatus.ACCEPTED,
                "If your organizer has already sent you a dispatch email, check your inbox "
                "for fresh links. If they don't arrive, contact your organizer.",
            )
        return page(
            request,
            HTTPStatus.ACCEPTED,
            "If your address is eligible, check your inbox for a private recovery link. "
            "If it doesn't arrive, contact your organizer.",
        )

    @router.get(ROUTE_RECOVER_PIN)
    async def recovery_landing(request: Request) -> Response:
        return page(request, HTTPStatus.OK, redeem=True)

    @router.post(ROUTE_RECOVER_PIN)
    async def show_pin(request: Request, token: str = Form(default="")) -> Response:
        try:
            manifest = await repository.fetch_manifest()
            entry = await recovery.consume_pin(token, manifest) if manifest else None
            if manifest is None or entry is None:
                return page(request, HTTPStatus.FORBIDDEN, "This link is invalid, used or expired.")
            pins = await resolve_manifest_pins(
                manifest,
                entries=[entry],
                pbkdf2_iterations=pbkdf2_iterations,
                master_key=recovery.settings.master_encryption_key.get_secret_value(),
            )
        except (ManifestStorageError, CryptoDecryptionError, QueueUnavailableError):
            logger.exception("PIN recovery unavailable")
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        pin = pins.get(entry.giver_id)
        if not pin:
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        return page(request, HTTPStatus.OK, pin=pin)

    return router
