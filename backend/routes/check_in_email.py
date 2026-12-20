"""Preview, renew, and explicitly confirm combined participant check-in links."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, Request, Response, UploadFile

from backend.api import failure
from backend.api.participant import CheckInLink, Event
from backend.constants import (
    CHECK_IN_SPECS,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_THANK_YOU_MULTIPART_BYTES,
    ROUTE_CHECK_IN_EMAIL,
    CheckInPurpose,
    DispatchAnswer,
    ParticipantText,
)
from backend.database import ManifestRepository, ManifestStorageError, QueueUnavailableError
from backend.security.check_in_email import ExpiredCheckInUpdateLink, read_check_in_update_link
from backend.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from backend.security.thank_you import encrypt_thank_you_content
from backend.services.recovery import (
    RecoveryDeliveryError,
    RecoveryMailer,
    check_in_recovery_kind_for_purposes,
    open_check_in_purposes,
)
from backend.services.thank_you_images import (
    ThankYouImageError,
    normalize_thank_you_images,
    read_thank_you_uploads,
)

logger = logging.getLogger(__name__)


def build_check_in_update_router(
    *, repository: ManifestRepository, recovery: RecoveryMailer, pbkdf2_iterations: int
) -> APIRouter:
    """Mount one safe preview-and-confirm flow for all unresolved check-ins."""
    router = APIRouter(max_body_size=MAX_THANK_YOU_MULTIPART_BYTES)

    def respond(
        request: Request,
        status: HTTPStatus = HTTPStatus.OK,
        message: str = "",
        *,
        purposes: tuple[CheckInPurpose, ...] = (),
        expired_token: str | None = None,
    ) -> Response:
        if status >= HTTPStatus.BAD_REQUEST:
            return failure(status, message, renewable=bool(expired_token))
        return CheckInLink(
            event=Event.model_validate(getattr(request.state, "event_settings", recovery.settings)),
            message=message,
            purposes=tuple(purpose.value for purpose in purposes),
        ).response(status)

    @router.get(ROUTE_CHECK_IN_EMAIL)
    async def check_in_landing(request: Request) -> Response:
        """Show the combined update page without a token fragment submission."""
        return respond(request)

    @router.post(ROUTE_CHECK_IN_EMAIL)
    async def check_in_response(
        request: Request,
        check_in_token: str = Form(default=""),
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
        check_in_purpose: str = Form(default=""),
        answer: str = Form(default=""),
        confirm: Literal["1"] | None = Form(default=None),
        resend: Literal["1"] | None = Form(default=None),
        thank_you_message: str | None = Form(default=None),
        thank_you_images: Annotated[list[UploadFile] | None, File()] = None,
    ) -> Response:
        """Preview current options, save one explicit choice, or renew an expired link."""
        if resend and not recovery.allow_client(request):
            return respond(
                request,
                HTTPStatus.TOO_MANY_REQUESTS,
                "Please wait a few minutes before requesting another email.",
            )
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return respond(request, HTTPStatus.NOT_FOUND, "There is no active draw.")
            request.state.event_settings = recovery.settings.for_draw(manifest)
            source_purposes: tuple[CheckInPurpose, ...]
            link = read_check_in_update_link(
                check_in_token,
                settings=recovery.settings,
                draw_id=manifest.draw_id,
            )
            if link is not None:
                entry = next(
                    (item for item in manifest.entries if item.giver_id == link.giver_id),
                    None,
                )
                source_purposes = link.purposes
            else:
                if check_in_token:
                    return respond(
                        request,
                        HTTPStatus.FORBIDDEN,
                        "This link is invalid. Request fresh check-in links from the portal.",
                    )
                cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
                cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
                entry = next(
                    (item for item in manifest.entries if item.giver_id == cleaned_giver),
                    None,
                )
                if entry is not None and cleaned_pin:
                    try:
                        recipient = await asyncio.to_thread(
                            decrypt_recipient_payload,
                            entry.user_encrypted_blob,
                            cleaned_pin,
                            iterations=pbkdf2_iterations,
                            associated_data=build_entry_aad(manifest.draw_id, entry.giver_id),
                        )
                    except CryptoDecryptionError:
                        entry = None
                    else:
                        if not verify_match_commitment_hash(
                            expected_hash=entry.match_commitment_hash,
                            draw_id=manifest.draw_id,
                            giver_id=entry.giver_id,
                            payload=recipient,
                            salt_hex=entry.commitment_salt_hex,
                        ):
                            entry = None
                source_purposes = (
                    CheckInPurpose.DISPATCH,
                    CheckInPurpose.RECEIPT,
                )
            if entry is None:
                return respond(
                    request,
                    HTTPStatus.FORBIDDEN,
                    "Invalid participant credentials. Enter your private PIN again.",
                )
            current = open_check_in_purposes(entry)
            allowed = tuple(purpose for purpose in source_purposes if purpose in current)
            if resend:
                if link is None or confirm or not isinstance(link, ExpiredCheckInUpdateLink):
                    return respond(
                        request,
                        HTTPStatus.BAD_REQUEST,
                        "Only expired links can be renewed.",
                    )
                if not allowed or not recovery.enabled:
                    return respond(request, HTTPStatus.FORBIDDEN, "Please contact your organizer.")
                try:
                    if not await recovery.resend_check_in_updates(
                        manifest,
                        entry,
                        check_in_recovery_kind_for_purposes(allowed),
                    ):
                        return respond(
                            request,
                            HTTPStatus.TOO_MANY_REQUESTS,
                            "Please wait a few minutes before requesting another email.",
                        )
                except (RecoveryDeliveryError, QueueUnavailableError):
                    logger.exception(
                        "Combined check-in renewal failed for giver_id=%s", entry.giver_id
                    )
                    return respond(
                        request,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "Email unavailable. Use the portal or contact your organizer.",
                    )
                return respond(
                    request,
                    HTTPStatus.ACCEPTED,
                    "Your request is queued. Check your inbox for fresh gift update links.",
                )
            if isinstance(link, ExpiredCheckInUpdateLink):
                return respond(
                    request,
                    HTTPStatus.FORBIDDEN,
                    "This link has expired. Request a fresh gift update link.",
                    expired_token=check_in_token if allowed and recovery.enabled else None,
                )
            if not confirm:
                if not allowed:
                    return respond(
                        request,
                        HTTPStatus.CONFLICT,
                        "These updates are already complete. No further answer is needed.",
                    )
                return respond(
                    request,
                    message="Choose the gift update to submit.",
                    purposes=allowed,
                )
            try:
                purpose = CheckInPurpose(check_in_purpose)
            except ValueError:
                return respond(request, HTTPStatus.BAD_REQUEST, "Choose a gift update to submit.")
            cleaned_answer = answer.strip().lower()
            if cleaned_answer not in {DispatchAnswer.YES, DispatchAnswer.NO}:
                return respond(request, HTTPStatus.BAD_REQUEST, "Choose Yes or Not yet.")
            positive_duplicate = (
                purpose == CheckInPurpose.RECEIPT
                and purpose in source_purposes
                and cleaned_answer == DispatchAnswer.YES
                and entry.received is True
            )
            if positive_duplicate:
                return respond(
                    request,
                    message="Your gift receipt and thank-you are already saved.",
                    purposes=tuple(item for item in allowed if item != purpose),
                )
            if not allowed:
                return respond(
                    request,
                    HTTPStatus.CONFLICT,
                    "These updates are already complete. No further answer is needed.",
                )
            if purpose not in allowed:
                return respond(request, HTTPStatus.FORBIDDEN, "This gift update is no longer open.")
            updated_at = datetime.now(UTC).isoformat()
            if purpose == CheckInPurpose.RECEIPT and cleaned_answer == DispatchAnswer.YES:
                try:
                    raw_images = await read_thank_you_uploads(thank_you_images or ())
                    normalized = await normalize_thank_you_images(raw_images)
                    encrypted = await encrypt_thank_you_content(
                        draw_id=manifest.draw_id,
                        recipient_giver_id=entry.giver_id,
                        message=thank_you_message,
                        images=normalized,
                        master_key=recovery.settings.master_encryption_key.get_secret_value(),
                        iterations=pbkdf2_iterations,
                        created_at=updated_at,
                    )
                except (ThankYouImageError, ValueError):
                    return respond(
                        request,
                        HTTPStatus.BAD_REQUEST,
                        "Use a valid static image or shorten the thank-you note.",
                    )
                result = await repository.record_positive_receipt_thank_you(
                    entry.giver_id,
                    thank_you=encrypted,
                    updated_at_iso=updated_at,
                    email_draw_id=manifest.draw_id,
                )
                saved = result.receipt
            else:
                saved = await repository.record_check_in_status(
                    entry.giver_id,
                    answer=cleaned_answer == DispatchAnswer.YES,
                    updated_at_iso=updated_at,
                    purpose=purpose,
                    email_draw_id=manifest.draw_id,
                )
            if getattr(saved, CHECK_IN_SPECS[purpose].status_attr) and cleaned_answer == "no":
                return respond(
                    request,
                    message="This update is already confirmed. Use the portal for corrections.",
                    purposes=allowed,
                )
            positive = (
                ParticipantText.DISPATCHED
                if purpose == CheckInPurpose.DISPATCH
                else ParticipantText.RECEIVED
            )
            message = (
                f"Thank you! Your update is saved as {positive}."
                if cleaned_answer == DispatchAnswer.YES
                else "Thank you! Your Not yet update is saved."
            )
            remaining = tuple(item for item in allowed if item != purpose)
            return respond(request, message=message, purposes=remaining)
        except (ManifestStorageError, KeyError):
            logger.exception("Unable to process combined check-in update")
            return respond(
                request,
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Please reopen your gift update link later.",
            )

    return router
