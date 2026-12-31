"""Participant-facing JSON API and direct health/keep-alive probe routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TypedDict, cast

from fastapi import APIRouter, Form, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from backend.api import failure
from backend.api.participant import (
    Choice,
    Event,
    Match,
    Portal,
    SantaThankYou,
    TimelineStep,
    exchange_stage_steps,
)
from backend.constants import (
    CHECK_IN_SPECS,
    COMMITMENT_DISPLAY_PREFIX_LENGTH,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_DISPATCH_ANSWER_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    PING_RESPONSE_TEXT,
    ROUTE_HEALTH,
    ROUTE_INDEX,
    ROUTE_PING,
    ROUTE_POSTAL_CODE,
    ROUTE_REGISTER,
    ROUTE_REVEAL,
    ROUTE_THANK_YOU_IMAGE,
    ROUTE_THANK_YOU_VIEW,
    CheckInPurpose,
    DispatchAnswer,
)
from backend.database import (
    ManifestRepository,
    ManifestStorageError,
    RecoveryQueueRepository,
    RegistrationClosedError,
)
from backend.email import EmailPlugin
from backend.event import parse_local_schedule
from backend.models.domain import (
    CheckInRequest,
    DecryptedThankYouContent,
    DrawManifest,
    EncryptedEntry,
    RecipientPayload,
)
from backend.routes.check_in_email import build_check_in_update_router
from backend.routes.dispatch_email import build_check_in_email_router
from backend.routes.pin_recovery import build_pin_recovery_router
from backend.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from backend.security.mfa import parse_check_in_token
from backend.security.participant import authenticate_pin_match
from backend.security.thank_you import decrypt_thank_you_content
from backend.services.automation import automation_timeline, registration_closes_label
from backend.services.excel_io import ExcelValidationError
from backend.services.postal_code import PostalCodeLookupError, lookup_india_postal_code
from backend.services.recovery import RecoveryMailer
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


class PortalSchedule(TypedDict):
    """Shared participant timeline projection for every portal response."""

    event_timezone: str
    registration_closes_at_utc: str | None
    registration_closes_label: str | None
    timeline: list[TimelineStep]


def _portal_schedule(settings: AppSettings) -> PortalSchedule:
    """Resolve one authoritative registration cutoff and automation timeline."""
    draw_at = settings.draw_at
    return {
        "event_timezone": settings.event_timezone,
        "registration_closes_at_utc": (
            parse_local_schedule(draw_at, settings.event_timezone)
            .isoformat()
            .replace("+00:00", "Z")
            if draw_at is not None
            else None
        ),
        "registration_closes_label": registration_closes_label(settings),
        "timeline": automation_timeline(settings),
    }


def _participant_options(manifest: DrawManifest | None) -> list[Choice]:
    """List each giver's id and name for the participant picker."""
    if manifest is None:
        return []
    return [Choice(giver_id=entry.giver_id, name=entry.giver_name) for entry in manifest.entries]


def _find_recipient_entry(
    manifest: DrawManifest, recipient: RecipientPayload
) -> EncryptedEntry | None:
    """Find the manifest entry matching one verified decrypted recipient."""
    return next(
        (
            entry
            for entry in manifest.entries
            if entry.giver_email == recipient.email and entry.giver_name == recipient.name
        ),
        None,
    )


def build_probe_router(*, settings: AppSettings) -> APIRouter:
    """Mount direct health and keep-alive endpoints outside /api."""
    router = APIRouter()

    @router.get(ROUTE_PING, response_class=PlainTextResponse)
    async def keep_alive_ping() -> PlainTextResponse:
        """Answer a keep-alive ping with plain text."""
        return PlainTextResponse(content=PING_RESPONSE_TEXT, status_code=HTTPStatus.OK)

    @router.get(ROUTE_HEALTH)
    async def health_check() -> JSONResponse:
        """Report that the service is running."""
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content={"status": "ok", "environment": settings.app_env.value},
        )

    return router


def build_public_api_router(
    *,
    settings: AppSettings,
    repository: ManifestRepository,
    recovery_queue: RecoveryQueueRepository,
    email: EmailPlugin | None,
    pbkdf2_iterations: int,
    automation_wake: Callable[[], None] | None = None,
) -> APIRouter:
    """Create participant JSON API router mounted under /api."""
    router = APIRouter()
    recovery = RecoveryMailer(settings, recovery_queue, email=email)
    router.include_router(
        build_check_in_update_router(
            repository=repository,
            recovery=recovery,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    )
    for purpose in CHECK_IN_SPECS:
        router.include_router(
            build_check_in_email_router(
                repository=repository,
                recovery=recovery,
                purpose=purpose,
            )
        )
    router.include_router(
        build_pin_recovery_router(
            repository=repository,
            recovery=recovery,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    )

    def _image_id(*, draw_id: str, santa_giver_id: str, recipient_giver_id: str, index: int) -> str:
        """Create an opaque, draw-bound image identifier without exposing participant ids."""
        preimage = (f"{draw_id}:{santa_giver_id}:{recipient_giver_id}:{index}").encode()
        secret = settings.admin_session_secret.get_secret_value().encode()
        return hmac.new(secret, preimage, hashlib.sha256).hexdigest()

    async def _authenticated_thank_you(
        manifest: DrawManifest, *, giver_id: str, pin: str
    ) -> tuple[str, str, str, DecryptedThankYouContent] | None:
        """Re-check pairing and decrypt the thank-you for that authorized recipient."""
        authenticated = await authenticate_pin_match(
            manifest,
            giver_id=giver_id,
            pin=pin,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        if authenticated is None:
            return None
        santa, recipient = authenticated
        recipient_entry = _find_recipient_entry(manifest, recipient)
        if recipient_entry is None:
            return None
        record = await repository.fetch_thank_you(recipient_entry.giver_id)
        if record is None:
            return None
        content = await decrypt_thank_you_content(
            record,
            master_key=settings.master_encryption_key.get_secret_value(),
            iterations=pbkdf2_iterations,
        )
        return santa.giver_id, recipient_entry.giver_id, recipient.name, content

    async def _authenticate_check_in_entry(
        manifest: DrawManifest,
        *,
        cleaned_giver: str,
        cleaned_token: str,
        cleaned_pin: str,
        purpose: CheckInPurpose,
    ) -> EncryptedEntry | None:
        """Find the caller's entry using a purpose token or a giver id plus PIN."""
        token_claim = parse_check_in_token(
            cleaned_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
            purpose=purpose,
        )
        if token_claim is not None:
            draw_matches = hmac.compare_digest(token_claim.draw_id, manifest.draw_id)
            giver_matches = not cleaned_giver or hmac.compare_digest(
                token_claim.giver_id,
                cleaned_giver,
            )
            if draw_matches and giver_matches:
                matched = next(
                    (entry for entry in manifest.entries if entry.giver_id == token_claim.giver_id),
                    None,
                )
                if matched is not None:
                    return matched

        if cleaned_pin and cleaned_giver:
            candidate_entry = next(
                (entry for entry in manifest.entries if entry.giver_id == cleaned_giver),
                None,
            )
            if candidate_entry is not None:
                aad = build_entry_aad(manifest.draw_id, candidate_entry.giver_id)
                try:
                    _ = await asyncio.to_thread(
                        decrypt_recipient_payload,
                        candidate_entry.user_encrypted_blob,
                        cleaned_pin,
                        iterations=pbkdf2_iterations,
                        associated_data=aad,
                    )
                    return candidate_entry
                except CryptoDecryptionError:
                    return None
        return None

    @router.get(ROUTE_INDEX)
    async def index_page() -> Response:
        """Show the participant portal home page data."""
        try:
            manifest = await repository.fetch_manifest()
            registered_count = 0
            registration_open = True
            if manifest is None:
                registrations = await repository.fetch_registrations()
                registered_count = len(registrations)
                registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Vault storage read failed on GET /api/")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "The Secret Santa vault is temporarily unreachable. Please try again.",
            )

        effective_settings = settings.for_draw(manifest)
        return Portal(
            event=Event.model_validate(effective_settings),
            registration_open=registration_open,
            registered_count=registered_count,
            draw_ready=manifest is not None,
            participants=_participant_options(manifest),
            exchange_stages=exchange_stage_steps(
                effective_settings,
                manifest=manifest,
                draw_ready=manifest is not None,
                registration_open=registration_open,
            ),
            **_portal_schedule(settings),
        ).response()

    @router.get(ROUTE_REGISTER)
    async def register_page() -> Response:
        """Show the registration page data."""
        try:
            manifest = await repository.fetch_manifest()
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Registration vault read failed on GET /api/register")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Registration vault is temporarily unreachable. Try again.",
            )

        effective_count = (
            len(registrations)
            if registrations
            else (len(manifest.entries) if manifest is not None else 0)
        )
        effective_settings = settings.for_draw(manifest)
        return Portal(
            event=Event.model_validate(effective_settings),
            registration_open=registration_open,
            registered_count=effective_count,
            draw_ready=manifest is not None,
            participants=[],
            exchange_stages=exchange_stage_steps(
                effective_settings,
                manifest=manifest,
                draw_ready=manifest is not None,
                registration_open=registration_open,
            ),
            **_portal_schedule(settings),
        ).response()

    @router.get(ROUTE_POSTAL_CODE)
    async def postal_code_lookup(pin_code: str) -> Response:
        """Resolve district, state and country for one valid Indian PIN code."""
        try:
            location = await lookup_india_postal_code(pin_code)
        except ValueError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except PostalCodeLookupError:
            logger.exception("Postal code lookup provider failed")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Postal code lookup is temporarily unavailable. Enter the address manually.",
            )
        if location is None:
            return failure(HTTPStatus.NOT_FOUND, "PIN code was not found.")
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content={
                "state": location.state,
                "district": location.district,
                "country": location.country,
            },
        )

    @router.post(ROUTE_REGISTER)
    async def submit_registration(
        name: str = Form(default=""),
        email: str = Form(default=""),
        address: str = Form(default=""),
        phone: str = Form(default=""),
        interests: str = Form(default=""),
        please_avoid: str = Form(default=""),
    ) -> Response:
        """Register a participant for the draw."""
        try:
            updated_roster = await repository.add_registration(
                name=name,
                email=email,
                address=address,
                phone=phone,
                interests=interests,
                please_avoid=please_avoid,
            )
        except RegistrationClosedError as exc:
            return failure(HTTPStatus.FORBIDDEN, str(exc))
        except ExcelValidationError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except ManifestStorageError:
            logger.exception("Registration vault write failed on POST /api/register")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Registration vault is temporarily unreachable. Try again.",
            )

        if automation_wake is not None:
            automation_wake()
        return Portal(
            event=Event.model_validate(settings),
            message=(
                f"You are registered, {name.strip()}! "
                f"({len(updated_roster)} participant(s) in the encrypted vault)."
            ),
            registration_open=True,
            registered_count=len(updated_roster),
            draw_ready=False,
            participants=[],
            exchange_stages=exchange_stage_steps(
                settings,
                manifest=None,
                draw_ready=False,
                registration_open=True,
            ),
            **_portal_schedule(settings),
        ).response()

    @router.post(ROUTE_REVEAL)
    async def reveal_match(
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        """Return a verified match only after its conditional reveal write succeeds."""
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Manifest store unreachable during POST /api/reveal")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "The Secret Santa vault is temporarily unreachable. Please try again.",
            )

        if manifest is None:
            return failure(
                HTTPStatus.NOT_FOUND,
                "The Secret Santa draw has not been initialized yet.",
            )

        if not cleaned_giver or not cleaned_pin:
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Please select your name and enter your PIN.",
            )

        entry = next((item for item in manifest.entries if item.giver_id == cleaned_giver), None)
        if entry is None:
            return failure(
                HTTPStatus.UNAUTHORIZED,
                "Invalid selection or PIN. Please check your invitation email.",
            )

        aad = build_entry_aad(manifest.draw_id, entry.giver_id)
        try:
            recipient = await asyncio.to_thread(
                decrypt_recipient_payload,
                entry.user_encrypted_blob,
                cleaned_pin,
                iterations=pbkdf2_iterations,
                associated_data=aad,
            )
        except CryptoDecryptionError:
            return failure(
                HTTPStatus.UNAUTHORIZED,
                "That PIN is not correct. Please check the private invite sent to you.",
            )

        if not verify_match_commitment_hash(
            expected_hash=entry.match_commitment_hash,
            draw_id=manifest.draw_id,
            giver_id=entry.giver_id,
            payload=recipient,
            salt_hex=entry.commitment_salt_hex,
        ):
            logger.error("Commitment hash mismatch detected for giver_id=%s", entry.giver_id)
            return failure(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Cryptographic commitment check failed. Please contact the organizer.",
            )

        try:
            revealed_at = datetime.now(UTC).isoformat()
            current_entry = await repository.record_current_reveal(entry, revealed_at)
            recipient_entry = _find_recipient_entry(manifest, recipient)
            thank_you_available = False
            if recipient_entry is not None and recipient_entry.received is True:
                thank_you_available = (
                    await repository.fetch_thank_you(recipient_entry.giver_id)
                ) is not None
        except ManifestStorageError:
            logger.exception("Could not persist reveal status for giver_id=%s", entry.giver_id)
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "Could not confirm your match. Please reopen the portal.",
            )

        return Match(
            event=Event.model_validate(settings.for_draw(manifest)),
            recipient=recipient,
            reveal_count=current_entry.reveal_count,
            dispatched=current_entry.dispatched,
            dispatch_request=current_entry.dispatch_request,
            dispatch_visible=current_entry.dispatch_request is not None,
            received=current_entry.received,
            receipt_request=current_entry.receipt_request,
            receipt_visible=current_entry.receipt_request is not None,
            commitment_prefix=entry.match_commitment_hash[:COMMITMENT_DISPLAY_PREFIX_LENGTH],
            draw_id=manifest.draw_id,
            exchange_stages=exchange_stage_steps(
                settings.for_draw(manifest),
                manifest=manifest,
                draw_ready=True,
                registration_open=False,
            ),
            thank_you_available=thank_you_available,
        ).response()

    @router.post(ROUTE_THANK_YOU_VIEW)
    async def view_santa_thank_you(
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        """Return note and opaque image ids only for the authenticated Santa's match."""
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return failure(HTTPStatus.NOT_FOUND, "There is no active draw.")
            resolved = await _authenticated_thank_you(
                manifest, giver_id=cleaned_giver, pin=cleaned_pin
            )
        except (CryptoDecryptionError, ManifestStorageError):
            logger.exception("Unable to load authenticated thank-you view")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "The thank-you is temporarily unavailable. Please try again.",
            )
        if resolved is None:
            return failure(
                HTTPStatus.NOT_FOUND,
                "No thank-you is available for your authorized match.",
            )
        santa_giver_id, recipient_giver_id, recipient_name, content = resolved
        image_ids = tuple(
            _image_id(
                draw_id=manifest.draw_id,
                santa_giver_id=santa_giver_id,
                recipient_giver_id=recipient_giver_id,
                index=index,
            )
            for index in range(len(content.images))
        )
        return SantaThankYou(
            event=Event.model_validate(settings.for_draw(manifest)),
            message=content.message,
            recipient_name=recipient_name,
            image_ids=image_ids,
            exchange_stages=exchange_stage_steps(
                settings.for_draw(manifest),
                manifest=manifest,
                draw_ready=True,
                registration_open=False,
            ),
        ).response()

    @router.post(ROUTE_THANK_YOU_IMAGE)
    async def view_santa_thank_you_image(
        image_id: str,
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        """Return one JPEG only after rechecking PIN, pairing and opaque id."""
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return failure(HTTPStatus.NOT_FOUND, "There is no active draw.")
            resolved = await _authenticated_thank_you(
                manifest, giver_id=cleaned_giver, pin=cleaned_pin
            )
        except (CryptoDecryptionError, ManifestStorageError):
            logger.exception("Unable to load authenticated thank-you image")
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "The thank-you image is temporarily unavailable. Please try again.",
            )
        if resolved is None:
            return failure(HTTPStatus.NOT_FOUND, "Thank-you image not found.")
        santa_giver_id, recipient_giver_id, _, content = resolved
        for index, image in enumerate(content.images):
            expected = _image_id(
                draw_id=manifest.draw_id,
                santa_giver_id=santa_giver_id,
                recipient_giver_id=recipient_giver_id,
                index=index,
            )
            if hmac.compare_digest(image_id, expected):
                return Response(
                    content=image.data,
                    status_code=HTTPStatus.OK,
                    media_type="image/jpeg",
                    headers={
                        "Content-Disposition": f'inline; filename="thank-you-{index + 1}.jpg"'
                    },
                )
        return failure(HTTPStatus.NOT_FOUND, "Thank-you image not found.")

    def add_check_in_status_route(purpose: CheckInPurpose) -> None:
        """Mount one purpose-scoped status endpoint with separate token and answer fields."""
        spec = CHECK_IN_SPECS[purpose]

        @router.post(spec.status_route, name=f"update_{purpose.value}_status")
        async def update_check_in_status(
            giver_id: str = Form(default=""),
            answer: str = Form(default="", alias=spec.answer_form_field),
            token: str = Form(default="", alias=spec.token_form_field),
            pin: str = Form(default=""),
        ) -> Response:
            """Save one participant check-in answer after PIN or purpose-token auth."""
            cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
            cleaned_answer = answer.strip().lower()[:MAX_DISPATCH_ANSWER_LENGTH]
            cleaned_token = token.strip()[:MAX_SIGNED_TOKEN_LENGTH]
            cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]

            if cleaned_answer not in {DispatchAnswer.YES, DispatchAnswer.NO}:
                return failure(
                    HTTPStatus.BAD_REQUEST,
                    f"Please select Yes or No to update your gift {purpose.value} status.",
                )

            try:
                manifest = await repository.fetch_manifest()
            except ManifestStorageError:
                logger.exception("Manifest store unreachable during POST %s", spec.status_route)
                return failure(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "The Secret Santa vault is temporarily unreachable. Please try again.",
                )

            if manifest is None:
                return failure(
                    HTTPStatus.NOT_FOUND,
                    "The Secret Santa draw has not been initialized yet.",
                )

            authenticated_entry = await _authenticate_check_in_entry(
                manifest,
                cleaned_giver=cleaned_giver,
                cleaned_token=cleaned_token,
                cleaned_pin=cleaned_pin,
                purpose=purpose,
            )
            request_record = (
                cast(CheckInRequest | None, getattr(authenticated_entry, spec.request_attr))
                if authenticated_entry is not None
                else None
            )
            if authenticated_entry is None or request_record is None:
                return failure(
                    HTTPStatus.FORBIDDEN,
                    "Session expired or unauthorized. Please enter your PIN again.",
                )

            answered_yes = cleaned_answer == DispatchAnswer.YES
            updated_at = datetime.now(UTC).isoformat()
            try:
                updated_entry = await repository.record_check_in_status(
                    authenticated_entry.giver_id,
                    answer=answered_yes,
                    updated_at_iso=updated_at,
                    purpose=purpose,
                )
            except ManifestStorageError:
                logger.exception(
                    "Failed to record %s status for giver_id=%s",
                    purpose.value,
                    authenticated_entry.giver_id,
                )
                return failure(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    f"Unable to save gift {purpose.value} status right now. Please try again.",
                )

            if purpose == CheckInPurpose.DISPATCH:
                feedback = (
                    "Saved! Your gift is marked as Dispatched (Yes) — thank you!"
                    if answered_yes
                    else (
                        "Saved! Marked as Not Dispatched Yet (No). "
                        f"Please deliver by {request_record.arrival_date_label}."
                    )
                )
            else:
                feedback = (
                    "Saved! Your gift is marked as Received (Yes) — thank you!"
                    if answered_yes
                    else (
                        "Saved! Marked as Not Received Yet (No). "
                        f"Expected by {request_record.arrival_date_label}."
                    )
                )
            return JSONResponse(
                status_code=HTTPStatus.OK,
                content={
                    "status": "ok",
                    "giver_id": updated_entry.giver_id,
                    spec.status_attr: getattr(updated_entry, spec.status_attr),
                    spec.status_at_attr: getattr(updated_entry, spec.status_at_attr),
                    "message": feedback,
                },
            )

    for check_in_purpose in CHECK_IN_SPECS:
        add_check_in_status_route(check_in_purpose)

    return router
