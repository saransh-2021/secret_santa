"""Participant-facing SSR routes: GET /, GET|POST /register, POST /reveal, POST /dispatch-status."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.constants import (
    COMMITMENT_DISPLAY_PREFIX_LENGTH,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_DISPATCH_ANSWER_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    PING_RESPONSE_TEXT,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_FORGOT_PIN,
    ROUTE_HEALTH,
    ROUTE_INDEX,
    ROUTE_PING,
    ROUTE_REGISTER,
    ROUTE_REVEAL,
    DispatchAnswer,
)
from app.models.domain import DrawManifest, EncryptedEntry
from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import (
    ManifestStorageError,
    RegistrationClosedError,
)
from app.routes.pin_recovery import build_pin_recovery_router
from app.routes.templating import create_jinja_templates
from app.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.security.dispatch_email import dispatch_resend_recipient, verify_dispatch_email_token
from app.security.mfa import create_dispatch_token, parse_dispatch_token
from app.services.excel_io import ExcelValidationError
from app.services.recovery import RecoveryMailer
from app.settings import AppSettings

logger = logging.getLogger(__name__)


def _participant_options(manifest: DrawManifest | None) -> list[dict[str, str]]:
    if manifest is None:
        return []
    return [{"giver_id": e.giver_id, "name": e.giver_name} for e in manifest.entries]


def build_public_router(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Create participant SSR router bound to repository and settings."""
    router = APIRouter()
    templates = create_jinja_templates()
    recovery = RecoveryMailer(settings)
    router.include_router(
        build_pin_recovery_router(
            repository=repository,
            recovery=recovery,
            templates=templates,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    )

    def _render_index(
        request: Request,
        *,
        manifest: DrawManifest | None = None,
        status_code: int = HTTPStatus.OK,
        registered_count: int = 0,
        registration_open: bool = True,
        vault_unavailable: bool = False,
        error_message: str | None = None,
        success_message: str | None = None,
        selected_giver_id: str = "",
    ) -> Response:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            status_code=status_code,
            context={
                "settings": settings,
                "participants": _participant_options(manifest),
                "forgot_pin_url": ROUTE_FORGOT_PIN,
                "draw_ready": manifest is not None,
                "registered_count": registered_count,
                "registration_open": registration_open,
                "vault_unavailable": vault_unavailable,
                "error_message": error_message,
                "success_message": success_message,
                "selected_giver_id": selected_giver_id,
            },
        )

    def _render_register(
        request: Request,
        *,
        status_code: int = HTTPStatus.OK,
        registered_count: int = 0,
        registration_open: bool = True,
        vault_unavailable: bool = False,
        error_message: str | None = None,
        success_message: str | None = None,
        form_values: Mapping[str, str] | None = None,
    ) -> Response:
        vals = form_values or {}
        return templates.TemplateResponse(
            request=request,
            name="register.html",
            status_code=status_code,
            context={
                "settings": settings,
                "registered_count": registered_count,
                "registration_open": registration_open,
                "vault_unavailable": vault_unavailable,
                "error_message": error_message,
                "success_message": success_message,
                "form_name": vals.get("name", ""),
                "form_email": vals.get("email", ""),
                "form_address": vals.get("address", ""),
                "form_phone": vals.get("phone", ""),
                "form_interests": vals.get("interests", ""),
                "form_please_avoid": vals.get("please_avoid", ""),
            },
        )

    def _dispatch_error_response(
        request: Request,
        *,
        wants_json: bool,
        status_code: int,
        message: str,
        manifest: DrawManifest | None = None,
        vault_unavailable: bool = False,
        selected_giver_id: str = "",
    ) -> Response:
        if wants_json:
            return JSONResponse(status_code=status_code, content={"detail": message})
        return _render_index(
            request,
            manifest=manifest,
            status_code=status_code,
            vault_unavailable=vault_unavailable,
            error_message=message,
            selected_giver_id=selected_giver_id,
        )

    async def _try_registration_count() -> int | None:
        try:
            return len(await repository.fetch_registrations())
        except ManifestStorageError:
            logger.warning(
                "Unable to read registration count after form error.",
                exc_info=True,
            )
            return None

    async def _authenticate_dispatch_entry(
        manifest: DrawManifest,
        *,
        cleaned_giver: str,
        cleaned_token: str,
        cleaned_pin: str,
    ) -> EncryptedEntry | None:
        token_claim = parse_dispatch_token(
            cleaned_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
        )
        if token_claim is not None:
            draw_matches = hmac.compare_digest(token_claim.draw_id, manifest.draw_id)
            giver_matches = not cleaned_giver or hmac.compare_digest(
                token_claim.giver_id,
                cleaned_giver,
            )
            if draw_matches and giver_matches:
                matched = next(
                    (e for e in manifest.entries if e.giver_id == token_claim.giver_id),
                    None,
                )
                if matched is not None:
                    return matched

        if cleaned_pin and cleaned_giver:
            candidate_entry = next(
                (e for e in manifest.entries if e.giver_id == cleaned_giver),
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

    @router.get(ROUTE_PING, response_class=PlainTextResponse)
    async def keep_alive_ping() -> PlainTextResponse:
        return PlainTextResponse(content=PING_RESPONSE_TEXT, status_code=HTTPStatus.OK)

    @router.get(ROUTE_HEALTH)
    async def health_check() -> JSONResponse:
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content={"status": "ok", "environment": settings.app_env.value},
        )

    @router.get(ROUTE_INDEX, response_class=HTMLResponse)
    async def index_page(request: Request) -> Response:
        try:
            manifest = await repository.fetch_manifest()
            registered_count = 0
            registration_open = True
            if manifest is None:
                registrations = await repository.fetch_registrations()
                registered_count = len(registrations)
                registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Vault storage read failed on GET /")
            return _render_index(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                vault_unavailable=True,
                error_message=(
                    "The Secret Santa vault is temporarily unreachable. Please try again."
                ),
            )

        return _render_index(
            request,
            manifest=manifest,
            registered_count=registered_count,
            registration_open=registration_open,
        )

    @router.get(ROUTE_REGISTER, response_class=HTMLResponse)
    async def register_page(request: Request) -> Response:
        try:
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            logger.exception("Registration vault read failed on GET /register")
            return _render_register(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                vault_unavailable=True,
                error_message="Registration vault is temporarily unreachable. Try again.",
            )

        return _render_register(
            request,
            registered_count=len(registrations),
            registration_open=registration_open,
        )

    @router.post(ROUTE_REGISTER, response_class=HTMLResponse)
    async def submit_registration(
        request: Request,
        name: str = Form(default=""),
        email: str = Form(default=""),
        address: str = Form(default=""),
        phone: str = Form(default=""),
        interests: str = Form(default=""),
        please_avoid: str = Form(default=""),
    ) -> Response:
        submitted_form = {
            "name": name,
            "email": email,
            "address": address,
            "phone": phone,
            "interests": interests,
            "please_avoid": please_avoid,
        }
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
            count = await _try_registration_count()
            return _render_register(
                request,
                status_code=HTTPStatus.FORBIDDEN,
                registered_count=count or 0,
                registration_open=False,
                vault_unavailable=count is None,
                error_message=str(exc),
                form_values=submitted_form,
            )
        except ExcelValidationError as exc:
            count = await _try_registration_count()
            return _render_register(
                request,
                status_code=HTTPStatus.BAD_REQUEST,
                registered_count=count or 0,
                registration_open=True,
                vault_unavailable=count is None,
                error_message=str(exc),
                form_values=submitted_form,
            )
        except ManifestStorageError:
            logger.exception("Registration vault write failed on POST /register")
            return _render_register(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                vault_unavailable=True,
                error_message="Registration vault is temporarily unreachable. Try again.",
                form_values=submitted_form,
            )

        return _render_register(
            request,
            status_code=HTTPStatus.OK,
            registered_count=len(updated_roster),
            registration_open=True,
            success_message=(
                f"You are registered, {name.strip()}! "
                f"({len(updated_roster)} participant(s) in the encrypted vault)."
            ),
        )

    @router.post(ROUTE_REVEAL, response_class=HTMLResponse)
    async def reveal_match(
        request: Request,
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Manifest store unreachable during POST /reveal")
            return _render_index(
                request,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                vault_unavailable=True,
                error_message=(
                    "The Secret Santa vault is temporarily unreachable. Please try again."
                ),
                selected_giver_id=cleaned_giver,
            )

        if manifest is None:
            return _render_index(
                request,
                status_code=HTTPStatus.NOT_FOUND,
                error_message="The Secret Santa draw has not been initialized yet.",
            )

        if not cleaned_giver or not cleaned_pin:
            return _render_index(
                request,
                manifest=manifest,
                status_code=HTTPStatus.BAD_REQUEST,
                error_message="Please select your name and enter your PIN.",
                selected_giver_id=cleaned_giver,
            )

        entry = next((e for e in manifest.entries if e.giver_id == cleaned_giver), None)
        if entry is None:
            return _render_index(
                request,
                manifest=manifest,
                status_code=HTTPStatus.UNAUTHORIZED,
                error_message="Invalid selection or PIN. Please check your invitation email.",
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
            return _render_index(
                request,
                manifest=manifest,
                status_code=HTTPStatus.UNAUTHORIZED,
                error_message=(
                    "That PIN is not correct. Please check the private invite sent to you."
                ),
                selected_giver_id=cleaned_giver,
            )

        if not verify_match_commitment_hash(
            expected_hash=entry.match_commitment_hash,
            draw_id=manifest.draw_id,
            giver_id=entry.giver_id,
            payload=recipient,
            salt_hex=entry.commitment_salt_hex,
        ):
            logger.error("Commitment hash mismatch detected for giver_id=%s", entry.giver_id)
            return _render_index(
                request,
                manifest=manifest,
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                error_message=(
                    "Cryptographic commitment check failed. Please contact the organizer."
                ),
                selected_giver_id=cleaned_giver,
            )

        reveal_count = entry.reveal_count + 1
        dispatched_state = entry.dispatched
        dispatched_at_state = entry.dispatched_at
        try:
            updated_entry = await repository.record_reveal(
                entry.giver_id,
                datetime.now(UTC).isoformat(),
            )
            reveal_count = updated_entry.reveal_count
            dispatched_state = updated_entry.dispatched
            dispatched_at_state = updated_entry.dispatched_at
        except ManifestStorageError:
            logger.warning(
                "Transient status update error after verified decrypt for giver_id=%s",
                entry.giver_id,
                exc_info=True,
            )

        dispatch_token = create_dispatch_token(
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=manifest.draw_id,
            giver_id=entry.giver_id,
        )
        return templates.TemplateResponse(
            request=request,
            name="reveal.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings,
                "giver_id": entry.giver_id,
                "giver_name": entry.giver_name,
                "recipient": recipient,
                "reveal_count": reveal_count,
                "dispatched": dispatched_state,
                "dispatched_at": dispatched_at_state,
                "dispatch_token": dispatch_token,
                "dispatch_status_url": ROUTE_DISPATCH_STATUS,
                "draw_id": manifest.draw_id,
                "commitment_prefix": entry.match_commitment_hash[:COMMITMENT_DISPLAY_PREFIX_LENGTH],
            },
        )

    @router.post(ROUTE_DISPATCH_STATUS)
    async def update_dispatch_status(
        request: Request,
        giver_id: str = Form(default=""),
        dispatched: str = Form(default=""),
        dispatch_token: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_answer = dispatched.strip().lower()[:MAX_DISPATCH_ANSWER_LENGTH]
        cleaned_token = dispatch_token.strip()[:MAX_SIGNED_TOKEN_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        wants_json = "application/json" in request.headers.get("accept", "").lower()

        if cleaned_answer not in {DispatchAnswer.YES, DispatchAnswer.NO}:
            return _dispatch_error_response(
                request,
                wants_json=wants_json,
                status_code=HTTPStatus.BAD_REQUEST,
                message="Please select Yes or No to update your gift dispatch status.",
                selected_giver_id=cleaned_giver,
            )

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Manifest store unreachable during POST /dispatch-status")
            return _dispatch_error_response(
                request,
                wants_json=wants_json,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                message="The Secret Santa vault is temporarily unreachable. Please try again.",
                vault_unavailable=True,
                selected_giver_id=cleaned_giver,
            )

        if manifest is None:
            return _dispatch_error_response(
                request,
                wants_json=wants_json,
                status_code=HTTPStatus.NOT_FOUND,
                message="The Secret Santa draw has not been initialized yet.",
            )

        authenticated_entry = await _authenticate_dispatch_entry(
            manifest,
            cleaned_giver=cleaned_giver,
            cleaned_token=cleaned_token,
            cleaned_pin=cleaned_pin,
        )
        if authenticated_entry is None:
            return _dispatch_error_response(
                request,
                wants_json=wants_json,
                status_code=HTTPStatus.FORBIDDEN,
                message="Session expired or unauthorized. Please enter your PIN again.",
                manifest=manifest,
                selected_giver_id=cleaned_giver,
            )

        is_dispatched = cleaned_answer == DispatchAnswer.YES
        try:
            updated_entry = await repository.record_dispatch_status(
                authenticated_entry.giver_id,
                dispatched=is_dispatched,
                updated_at_iso=datetime.now(UTC).isoformat(),
            )
        except ManifestStorageError:
            logger.exception(
                "Failed to record dispatch status for giver_id=%s",
                authenticated_entry.giver_id,
            )
            return _dispatch_error_response(
                request,
                wants_json=wants_json,
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                message="Unable to save gift dispatch status right now. Please try again.",
                manifest=manifest,
                selected_giver_id=authenticated_entry.giver_id,
            )

        feedback = (
            "Saved! Your gift is marked as Dispatched (Yes) — thank you!"
            if is_dispatched
            else (
                "Saved! Marked as Not Dispatched Yet (No). "
                f"Please send your gift soon so it arrives by {settings.dispatch_date_label}!"
            )
        )
        if wants_json:
            return JSONResponse(
                status_code=HTTPStatus.OK,
                content={
                    "status": "ok",
                    "giver_id": updated_entry.giver_id,
                    "dispatched": updated_entry.dispatched,
                    "dispatched_at": updated_entry.dispatched_at,
                    "message": feedback,
                },
            )

        return _render_index(
            request,
            manifest=manifest,
            status_code=HTTPStatus.OK,
            success_message=feedback,
            selected_giver_id=updated_entry.giver_id,
        )

    @router.get(ROUTE_DISPATCH_EMAIL, response_class=HTMLResponse)
    async def email_landing(request: Request) -> Response:
        return templates.TemplateResponse(
            request=request, name="dispatch_confirm.html", context={"settings": settings}
        )

    @router.post(ROUTE_DISPATCH_EMAIL, response_class=HTMLResponse)
    async def email_response(
        request: Request,
        dispatch_token: str = Form(default=""),
        confirm: Literal["1"] | None = Form(default=None),
        resend: Literal["1"] | None = Form(default=None),
    ) -> Response:
        def page(
            status: HTTPStatus,
            message: str,
            *,
            answer: DispatchAnswer | None = None,
            offer_resend: bool = False,
        ) -> Response:
            return templates.TemplateResponse(
                request=request,
                name="dispatch_confirm.html",
                status_code=status,
                context={
                    "settings": settings,
                    "message": message,
                    "portal": ROUTE_INDEX,
                    "expired_token": dispatch_token if offer_resend else None,
                    "dispatch_token": dispatch_token if answer is not None else None,
                    "is_dispatched": answer == DispatchAnswer.YES,
                },
            )

        limited = "Please wait a few minutes before requesting another email."
        if resend and not recovery.allow_client(request):
            return page(HTTPStatus.TOO_MANY_REQUESTS, limited)
        try:
            manifest = await repository.fetch_manifest()
            if manifest is None:
                return page(HTTPStatus.NOT_FOUND, "There is no active draw.")
            claim = verify_dispatch_email_token(
                dispatch_token, settings=settings, draw_id=manifest.draw_id
            )
            giver_id = (
                claim.giver_id
                if claim
                else dispatch_resend_recipient(
                    dispatch_token, settings=settings, draw_id=manifest.draw_id
                )
            )
            entry = next((item for item in manifest.entries if item.giver_id == giver_id), None)
            if entry is None:
                return page(
                    HTTPStatus.FORBIDDEN, "This link is invalid. Use your PIN in the portal."
                )
            if resend:
                if confirm or claim is not None:
                    return page(HTTPStatus.BAD_REQUEST, "Only expired links can be renewed.")
                if not recovery.enabled:
                    return page(
                        HTTPStatus.SERVICE_UNAVAILABLE, "Contact your organizer for a new link."
                    )
                try:
                    if not await recovery.resend_dispatch(manifest, entry):
                        return page(HTTPStatus.TOO_MANY_REQUESTS, limited)
                except (RuntimeError, ValueError):
                    logger.info("Dispatch link delivery failed")
                    return page(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "Email unavailable. Use the portal or contact your organizer.",
                    )
                return page(HTTPStatus.OK, "Check your inbox for fresh dispatch links.")
            if claim is None:
                return page(
                    HTTPStatus.FORBIDDEN,
                    "This link has expired. You can still use your PIN in the portal.",
                    offer_resend=recovery.enabled,
                )
            dispatched = claim.answer == DispatchAnswer.YES
            if confirm is None:
                message = (
                    "You have dispatched your gift."
                    if dispatched
                    else "You have not dispatched your gift yet."
                )
                return page(HTTPStatus.OK, message, answer=claim.answer)
            saved = await repository.record_dispatch_status(
                claim.giver_id,
                email_draw_id=manifest.draw_id,
                dispatched=dispatched,
                updated_at_iso=datetime.now(UTC).isoformat(),
            )
        except (ManifestStorageError, KeyError):
            logger.exception("Unable to process dispatch confirmation")
            return page(HTTPStatus.SERVICE_UNAVAILABLE, "Please reopen your email link later.")
        if saved.dispatched and not dispatched:
            return page(
                HTTPStatus.OK,
                "Your gift is already marked as dispatched. Use the portal for corrections.",
            )
        message = (
            "Thank you! Your gift is marked as dispatched."
            if dispatched
            else "Thank you! When you send your gift, use Dispatched! in the same email."
        )
        return page(HTTPStatus.OK, message)

    return router
