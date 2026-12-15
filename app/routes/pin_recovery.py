"""Mailbox verification for one-time recovery of the original participant PIN."""

import logging
from http import HTTPStatus

from fastapi import APIRouter, BackgroundTasks, Form, Request, Response
from fastapi.templating import Jinja2Templates

from app.constants import (
    MAX_RECOVERY_EMAIL_LENGTH,
    ROUTE_FORGOT_PIN,
    ROUTE_INDEX,
    ROUTE_RECOVER_PIN,
)
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import ManifestStorageError
from app.security.crypto import CryptoDecryptionError
from app.security.sanitize import validate_and_normalize_email
from app.services.campaigns import resolve_manifest_pins
from app.services.recovery import RecoveryMailer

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
    unavailable = "PIN recovery is unavailable. Please contact your organizer."

    def page(
        request: Request,
        status: HTTPStatus,
        message: str = "",
        *,
        pin: str | None = None,
        redeem: bool = False,
    ) -> Response:
        return templates.TemplateResponse(
            request=request,
            name="pin_recovery.html",
            status_code=status,
            context={
                "settings": recovery.settings,
                "portal": ROUTE_INDEX,
                "message": message,
                "pin": pin,
                "redeem": redeem,
                "max_email": MAX_RECOVERY_EMAIL_LENGTH,
            },
        )

    @router.get(ROUTE_FORGOT_PIN)
    async def forgot_pin(request: Request) -> Response:
        if not recovery.enabled:
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        return page(request, HTTPStatus.OK)

    @router.post(ROUTE_FORGOT_PIN)
    async def request_pin(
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
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Storage unavailable during PIN request")
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        if manifest is not None:
            matches = [entry for entry in manifest.entries if entry.giver_email.lower() == address]
            if len(matches) == 1 and matches[0].pin_encrypted_blob is not None:
                tasks.add_task(recovery.request_pin, manifest, matches[0])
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
            entry = recovery.redeem_pin(token, manifest) if manifest else None
            if manifest is None or entry is None:
                return page(request, HTTPStatus.FORBIDDEN, "This link is invalid, used or expired.")
            pins = await resolve_manifest_pins(
                manifest,
                entries=[entry],
                pbkdf2_iterations=pbkdf2_iterations,
                master_key=recovery.settings.master_encryption_key.get_secret_value(),
            )
        except (ManifestStorageError, CryptoDecryptionError):
            logger.exception("PIN recovery unavailable")
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        pin = pins.get(entry.giver_id)
        if not pin:
            return page(request, HTTPStatus.SERVICE_UNAVAILABLE, unavailable)
        return page(request, HTTPStatus.OK, pin=pin)

    return router
