"""Self-service participant registration, lookup, and editing routes."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from http import HTTPStatus
from typing import TypedDict

from fastapi import APIRouter, Form, Request, Response

from backend.api import failure
from backend.api.participant import (
    Event,
    Portal,
    RegistrationCreated,
    RegistrationDraft,
    RegistrationEditable,
    TimelineStep,
)
from backend.constants import (
    MAX_CREDENTIAL_INPUT_LENGTH,
    PBKDF2_ITERATIONS,
    REGISTRATION_PIN_RATE_LIMIT_MAX_ATTEMPTS,
    REGISTRATION_PIN_RATE_LIMIT_WINDOW_SECONDS,
    ROUTE_REGISTER,
    ROUTE_REGISTER_EDIT,
    ROUTE_REGISTER_LOOKUP,
)
from backend.database import (
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    RegistrationClosedError,
    RegistrationNotFoundError,
    StoredRegistrationAuth,
)
from backend.models.domain import DrawManifest
from backend.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from backend.security.registration_pin import (
    generate_registration_pin,
    hash_registration_pin,
    verify_registration_pin,
)
from backend.services.excel_io import ExcelValidationError
from backend.settings import AppSettings

logger = logging.getLogger(__name__)

_INVALID_REGISTRATION_AUTH_MESSAGE = "Invalid registered email or registration PIN."


class PortalSchedule(TypedDict):
    """Shared participant timeline projection for portal responses."""

    event_timezone: str
    registration_closes_at_utc: str | None
    registration_closes_label: str | None
    timeline: list[TimelineStep]


type RegistrationAuthentication = tuple[StoredRegistrationAuth, bytes, DrawManifest | None, str]


def build_registration_router(
    *,
    settings: AppSettings,
    repository: ManifestRepository,
    portal_schedule: Callable[[AppSettings], PortalSchedule],
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    automation_wake: Callable[[], None] | None = None,
) -> APIRouter:
    """Mount self-service signup and PIN-authenticated registration editing routes."""
    router = APIRouter()
    ip_limiter = SlidingWindowRateLimiter(
        max_attempts=REGISTRATION_PIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=REGISTRATION_PIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    email_limiter = SlidingWindowRateLimiter(
        max_attempts=REGISTRATION_PIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=REGISTRATION_PIN_RATE_LIMIT_WINDOW_SECONDS,
    )

    def registration_unavailable() -> Response:
        """Return the privacy-safe storage-unavailable response."""
        return failure(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Registration vault is temporarily unreachable. Try again.",
        )

    def log_storage_failure(message: str, exc: ManifestStorageError) -> None:
        """Log storage traceback context without reproducing its exception message."""
        safe_exc = ManifestStorageError("Registration storage unavailable.")
        logger.error(
            message,
            exc_info=(ManifestStorageError, safe_exc, exc.__traceback__),
        )

    async def verify_dummy_registration_pin() -> None:
        """Run the same PBKDF2 work as an unknown registration verifier."""
        await asyncio.to_thread(
            verify_registration_pin,
            "",
            None,
            iterations=pbkdf2_iterations,
        )

    async def authenticate_registration(
        request: Request,
        *,
        raw_email: str,
        pin: str,
    ) -> RegistrationAuthentication | Response:
        """Authenticate one registration request with IP and account rate limits."""
        cleaned_email = raw_email.strip().lower()
        ip_key = extract_client_ip(request, trust_proxy_headers=settings.trust_proxy_headers)
        email_key = hashlib.sha256(cleaned_email.encode()).hexdigest()

        if ip_limiter.is_limited(ip_key) or (cleaned_email and email_limiter.is_limited(email_key)):
            return failure(
                HTTPStatus.TOO_MANY_REQUESTS,
                "Too many failed attempts. Please try again in a few minutes.",
            )

        def record_failure() -> None:
            ip_limiter.record_failure(ip_key)
            if cleaned_email:
                email_limiter.record_failure(email_key)

        cleaned_pin = pin.strip()
        if (
            not cleaned_email
            or not cleaned_pin
            or len(raw_email) > MAX_CREDENTIAL_INPUT_LENGTH
            or len(pin) > MAX_CREDENTIAL_INPUT_LENGTH
        ):
            record_failure()
            await verify_dummy_registration_pin()
            return failure(HTTPStatus.UNAUTHORIZED, _INVALID_REGISTRATION_AUTH_MESSAGE)

        try:
            auth_row = await repository.fetch_registration_for_edit(cleaned_email)
        except RegistrationClosedError as exc:
            await verify_dummy_registration_pin()
            return failure(HTTPStatus.FORBIDDEN, str(exc))
        except ManifestStorageError as exc:
            await verify_dummy_registration_pin()
            log_storage_failure("Registration authentication storage read failed", exc)
            return registration_unavailable()

        if auth_row is None:
            record_failure()
            await verify_dummy_registration_pin()
            return failure(HTTPStatus.UNAUTHORIZED, _INVALID_REGISTRATION_AUTH_MESSAGE)

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError as exc:
            await verify_dummy_registration_pin()
            log_storage_failure("Registration authentication storage read failed", exc)
            return registration_unavailable()

        pin_verifier = auth_row.pin_verifier
        verified = await asyncio.to_thread(
            verify_registration_pin,
            pin,
            pin_verifier,
            iterations=pbkdf2_iterations,
        )
        if not verified or auth_row is None or pin_verifier is None:
            record_failure()
            return failure(HTTPStatus.UNAUTHORIZED, _INVALID_REGISTRATION_AUTH_MESSAGE)

        ip_limiter.reset(ip_key)
        email_limiter.reset(email_key)
        return auth_row, pin_verifier, manifest, cleaned_email

    @router.get(ROUTE_REGISTER)
    async def register_page() -> Response:
        """Show public registration state without private participant details."""
        try:
            manifest = await repository.fetch_manifest()
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError as exc:
            log_storage_failure("Registration vault read failed", exc)
            return registration_unavailable()

        effective_count = (
            len(registrations)
            if registrations
            else (len(manifest.entries) if manifest is not None else 0)
        )
        return Portal(
            event=Event.model_validate(settings.for_draw(manifest)),
            registration_open=registration_open,
            registered_count=effective_count,
            draw_ready=manifest is not None,
            participants=[],
            **portal_schedule(settings),
        ).response()

    @router.post(ROUTE_REGISTER)
    async def submit_registration(
        name: str = Form(default=""),
        email: str = Form(default=""),
        address: str = Form(default=""),
        phone: str = Form(default=""),
        interests: str = Form(default=""),
        please_avoid: str = Form(default=""),
    ) -> Response:
        """Create one registration and privately return its new PIN."""
        registration_pin = generate_registration_pin()
        pin_verifier = await asyncio.to_thread(
            hash_registration_pin,
            registration_pin,
            iterations=pbkdf2_iterations,
        )
        try:
            updated_roster = await repository.add_registration(
                name=name,
                email=email,
                address=address,
                phone=phone,
                interests=interests,
                please_avoid=please_avoid,
                pin_verifier=pin_verifier,
            )
            manifest = await repository.fetch_manifest()
        except RegistrationClosedError as exc:
            return failure(HTTPStatus.FORBIDDEN, str(exc))
        except ExcelValidationError as exc:
            return failure(HTTPStatus.BAD_REQUEST, str(exc))
        except ManifestStorageError as exc:
            log_storage_failure("Registration vault write failed", exc)
            return registration_unavailable()

        if automation_wake is not None:
            automation_wake()
        return RegistrationCreated(
            event=Event.model_validate(settings.for_draw(manifest)),
            message=(
                f"You are registered, {name.strip()}! "
                f"({len(updated_roster)} participant(s) in the encrypted vault)."
            ),
            registration_open=True,
            registered_count=len(updated_roster),
            draw_ready=manifest is not None,
            participants=[],
            registration_pin=registration_pin,
            **portal_schedule(settings),
        ).response()

    @router.post(ROUTE_REGISTER_LOOKUP)
    async def lookup_registration(
        request: Request,
        email: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        """Return one registration draft after email and PIN authentication."""
        authenticated = await authenticate_registration(request, raw_email=email, pin=pin)
        if isinstance(authenticated, Response):
            return authenticated

        auth_row, _, manifest, _ = authenticated
        return RegistrationDraft(
            event=Event.model_validate(settings.for_draw(manifest)),
            registration=RegistrationEditable.model_validate(auth_row.participant),
        ).response()

    @router.post(ROUTE_REGISTER_EDIT)
    async def edit_registration(
        request: Request,
        current_email: str = Form(default=""),
        pin: str = Form(default=""),
        name: str = Form(default=""),
        email: str = Form(default=""),
        address: str = Form(default=""),
        phone: str = Form(default=""),
        interests: str = Form(default=""),
        please_avoid: str = Form(default=""),
    ) -> Response:
        """Update one registration after checking its PIN and expected verifier."""
        authenticated = await authenticate_registration(
            request,
            raw_email=current_email,
            pin=pin,
        )
        if isinstance(authenticated, Response):
            return authenticated

        _, expected_pin_verifier, manifest, cleaned_current_email = authenticated
        try:
            updated_roster, updated_participant = await repository.update_registration(
                current_email=cleaned_current_email,
                expected_pin_verifier=expected_pin_verifier,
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
        except (RegistrationNotFoundError, ManifestOverwriteError):
            return failure(
                HTTPStatus.CONFLICT,
                "Your registration changed concurrently. Sign in with your PIN and try again.",
            )
        except ManifestStorageError as exc:
            log_storage_failure("Registration edit storage write failed", exc)
            return registration_unavailable()

        if automation_wake is not None:
            automation_wake()
        return RegistrationDraft(
            event=Event.model_validate(settings.for_draw(manifest)),
            message=(
                f"Registration updated for {updated_participant.name}. "
                f"({len(updated_roster)} participant(s) in the encrypted vault)."
            ),
            registration=RegistrationEditable.model_validate(updated_participant),
        ).response()

    return router
