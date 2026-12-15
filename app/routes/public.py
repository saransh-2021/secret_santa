"""Participant-facing SSR routes: GET /, POST /reveal, and GET /health."""

from __future__ import annotations

import asyncio
import hmac
import logging
from datetime import UTC, datetime
from http import HTTPStatus

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.constants import (
    COMMITMENT_DISPLAY_PREFIX_LENGTH,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_DISPATCH_ANSWER_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    PING_RESPONSE_TEXT,
    ROUTE_DISPATCH_STATUS,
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
from app.routes.templating import create_jinja_templates
from app.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.security.mfa import create_dispatch_token, parse_dispatch_token
from app.services.excel_io import ExcelValidationError
from app.settings import AppSettings

logger = logging.getLogger(__name__)


def build_public_router(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Create participant SSR router bound to repository and settings."""
    router = APIRouter()
    templates = create_jinja_templates()

    def _participant_options(manifest: DrawManifest | None) -> list[dict[str, str]]:
        if manifest is None:
            return []
        return [{"giver_id": e.giver_id, "name": e.giver_name} for e in manifest.entries]

    @router.get(ROUTE_PING, response_class=PlainTextResponse)
    async def keep_alive_ping() -> PlainTextResponse:
        return PlainTextResponse(content=PING_RESPONSE_TEXT, status_code=HTTPStatus.OK)

    @router.get(ROUTE_HEALTH)
    async def health_check() -> JSONResponse:
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content={
                "status": "ok",
                "environment": settings.app_env.value,
            },
        )

    @router.get(ROUTE_INDEX, response_class=HTMLResponse)
    async def index_page(request: Request) -> Response:
        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.warning("Unable to load DrawManifest on GET /")
            manifest = None

        try:
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            registrations = []
            registration_open = True

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "settings": settings,
                "participants": _participant_options(manifest),
                "draw_ready": manifest is not None,
                "registered_count": len(registrations),
                "registration_open": registration_open,
                "error_message": None,
                "selected_giver_id": "",
            },
        )

    @router.get(ROUTE_REGISTER, response_class=HTMLResponse)
    async def register_page(request: Request) -> Response:
        try:
            registrations = await repository.fetch_registrations()
            registration_open = await repository.is_registration_open()
        except ManifestStorageError:
            registrations = []
            registration_open = True

        return templates.TemplateResponse(
            request=request,
            name="register.html",
            context={
                "settings": settings,
                "registered_count": len(registrations),
                "registration_open": registration_open,
                "error_message": None,
                "success_message": None,
                "form_name": "",
                "form_email": "",
                "form_address": "",
                "form_phone": "",
                "form_interests": "",
                "form_please_avoid": "",
            },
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
            try:
                current_regs = await repository.fetch_registrations()
            except ManifestStorageError:
                current_regs = []
            return templates.TemplateResponse(
                request=request,
                name="register.html",
                status_code=HTTPStatus.FORBIDDEN,
                context={
                    "settings": settings,
                    "registered_count": len(current_regs),
                    "registration_open": False,
                    "error_message": str(exc),
                    "success_message": None,
                    "form_name": name,
                    "form_email": email,
                    "form_address": address,
                    "form_phone": phone,
                    "form_interests": interests,
                    "form_please_avoid": please_avoid,
                },
            )
        except ExcelValidationError as exc:
            try:
                current_regs = await repository.fetch_registrations()
            except ManifestStorageError:
                current_regs = []
            return templates.TemplateResponse(
                request=request,
                name="register.html",
                status_code=HTTPStatus.BAD_REQUEST,
                context={
                    "settings": settings,
                    "registered_count": len(current_regs),
                    "registration_open": True,
                    "error_message": str(exc),
                    "success_message": None,
                    "form_name": name,
                    "form_email": email,
                    "form_address": address,
                    "form_phone": phone,
                    "form_interests": interests,
                    "form_please_avoid": please_avoid,
                },
            )
        except ManifestStorageError:
            return templates.TemplateResponse(
                request=request,
                name="register.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                context={
                    "settings": settings,
                    "registered_count": 0,
                    "registration_open": True,
                    "error_message": "Registration vault is temporarily unreachable. Try again.",
                    "success_message": None,
                    "form_name": name,
                    "form_email": email,
                    "form_address": address,
                    "form_phone": phone,
                    "form_interests": interests,
                    "form_please_avoid": please_avoid,
                },
            )

        return templates.TemplateResponse(
            request=request,
            name="register.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings,
                "registered_count": len(updated_roster),
                "registration_open": True,
                "error_message": None,
                "success_message": (
                    f"You are registered, {name.strip()}! "
                    f"({len(updated_roster)} participant(s) in the encrypted vault)."
                ),
                "form_name": "",
                "form_email": "",
                "form_address": "",
                "form_phone": "",
                "form_interests": "",
                "form_please_avoid": "",
            },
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
            logger.error("Manifest store unreachable during POST /reveal")
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": False,
                    "error_message": (
                        "The Secret Santa vault is temporarily unreachable. Please try again."
                    ),
                    "selected_giver_id": cleaned_giver,
                },
            )

        if manifest is None:
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.NOT_FOUND,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": False,
                    "error_message": "The Secret Santa draw has not been initialized yet.",
                    "selected_giver_id": "",
                },
            )

        options = _participant_options(manifest)
        if not cleaned_giver or not cleaned_pin:
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.BAD_REQUEST,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": "Please select your name and enter your PIN.",
                    "selected_giver_id": cleaned_giver,
                },
            )

        entry: EncryptedEntry | None = next(
            (e for e in manifest.entries if e.giver_id == cleaned_giver),
            None,
        )
        if entry is None:
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.UNAUTHORIZED,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": (
                        "Invalid selection or PIN. Please check your invitation email."
                    ),
                    "selected_giver_id": "",
                },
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
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.UNAUTHORIZED,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": (
                        "That PIN is not correct. Please check the private invite sent to you."
                    ),
                    "selected_giver_id": cleaned_giver,
                },
            )

        commitment_ok = verify_match_commitment_hash(
            expected_hash=entry.match_commitment_hash,
            draw_id=manifest.draw_id,
            giver_id=entry.giver_id,
            payload=recipient,
            salt_hex=entry.commitment_salt_hex,
        )
        if not commitment_ok:
            logger.error("Commitment hash mismatch detected for giver_id=%s", entry.giver_id)
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": (
                        "Cryptographic commitment check failed. Please contact the organizer."
                    ),
                    "selected_giver_id": cleaned_giver,
                },
            )

        now_iso = datetime.now(UTC).isoformat()
        reveal_count = entry.reveal_count + 1
        dispatched_state = entry.dispatched
        dispatched_at_state = entry.dispatched_at
        try:
            updated_entry = await repository.record_reveal(entry.giver_id, now_iso)
            reveal_count = updated_entry.reveal_count
            dispatched_state = updated_entry.dispatched
            dispatched_at_state = updated_entry.dispatched_at
        except ManifestStorageError:
            # Graceful reveal invariant: still render verified match if Gist write fails transiently
            logger.warning(
                "Transient Gist status update error after verified decrypt for giver_id=%s",
                entry.giver_id,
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
            err_msg = "Please select Yes or No to update your gift dispatch status."
            if wants_json:
                return JSONResponse(status_code=HTTPStatus.BAD_REQUEST, content={"detail": err_msg})
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.BAD_REQUEST,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": False,
                    "error_message": err_msg,
                    "success_message": None,
                    "selected_giver_id": cleaned_giver,
                },
            )

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            err_msg = "The Secret Santa vault is temporarily unreachable. Please try again."
            if wants_json:
                return JSONResponse(
                    status_code=HTTPStatus.SERVICE_UNAVAILABLE, content={"detail": err_msg}
                )
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": False,
                    "error_message": err_msg,
                    "success_message": None,
                    "selected_giver_id": cleaned_giver,
                },
            )

        if manifest is None:
            err_msg = "The Secret Santa draw has not been initialized yet."
            if wants_json:
                return JSONResponse(status_code=HTTPStatus.NOT_FOUND, content={"detail": err_msg})
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.NOT_FOUND,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": False,
                    "error_message": err_msg,
                    "success_message": None,
                    "selected_giver_id": "",
                },
            )

        options = _participant_options(manifest)
        authenticated_entry: EncryptedEntry | None = None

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
                authenticated_entry = next(
                    (e for e in manifest.entries if e.giver_id == token_claim.giver_id),
                    None,
                )

        if authenticated_entry is None and cleaned_pin and cleaned_giver:
            candidate_entry: EncryptedEntry | None = next(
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
                    authenticated_entry = candidate_entry
                except CryptoDecryptionError:
                    authenticated_entry = None

        if authenticated_entry is None:
            err_msg = "Session expired or unauthorized. Please enter your PIN again."
            if wants_json:
                return JSONResponse(status_code=HTTPStatus.FORBIDDEN, content={"detail": err_msg})
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.FORBIDDEN,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": err_msg,
                    "success_message": None,
                    "selected_giver_id": cleaned_giver,
                },
            )

        is_dispatched = cleaned_answer == DispatchAnswer.YES
        now_iso = datetime.now(UTC).isoformat()
        try:
            updated_entry = await repository.record_dispatch_status(
                authenticated_entry.giver_id,
                dispatched=is_dispatched,
                updated_at_iso=now_iso,
            )
        except ManifestStorageError:
            err_msg = "Unable to save gift dispatch status right now. Please try again."
            if wants_json:
                return JSONResponse(
                    status_code=HTTPStatus.SERVICE_UNAVAILABLE, content={"detail": err_msg}
                )
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                context={
                    "settings": settings,
                    "participants": options,
                    "draw_ready": True,
                    "error_message": err_msg,
                    "success_message": None,
                    "selected_giver_id": authenticated_entry.giver_id,
                },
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

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            status_code=HTTPStatus.OK,
            context={
                "settings": settings,
                "participants": options,
                "draw_ready": True,
                "error_message": None,
                "success_message": feedback,
                "selected_giver_id": updated_entry.giver_id,
            },
        )

    return router
