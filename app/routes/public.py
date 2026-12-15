"""Participant-facing SSR routes: GET /, POST /reveal, and GET /health."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.constants import (
    MAX_PARTICIPANT_INPUT_LENGTH,
    PING_RESPONSE_TEXT,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_DISPATCH_STATUS,
    ROUTE_HEALTH,
    ROUTE_INDEX,
    ROUTE_PING,
    ROUTE_REVEAL,
    DispatchAnswer,
)
from app.models.domain import DrawManifest, EncryptedEntry
from app.repositories.gist_store import BaseManifestRepository, ManifestStorageError
from app.routes.templating import create_jinja_templates
from app.security.crypto import (
    CryptoDecryptionError,
    build_entry_aad,
    decrypt_recipient_payload,
    verify_match_commitment_hash,
)
from app.security.dispatch_email import verify_dispatch_email_token
from app.security.mfa import create_dispatch_token, verify_dispatch_token
from app.security.rate_limit import SlidingWindowRateLimiter
from app.settings import AppSettings

logger = logging.getLogger(__name__)


def build_public_router(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Create participant SSR router bound to repository, settings, and rate limiter."""
    _ = rate_limiter
    router = APIRouter()
    templates = create_jinja_templates()

    def _participant_options(manifest: DrawManifest | None) -> list[dict[str, str]]:
        if manifest is None:
            return []
        return [{"giver_id": e.giver_id, "name": e.giver_name} for e in manifest.entries]

    @router.get(ROUTE_PING, response_class=PlainTextResponse)
    async def keep_alive_ping() -> PlainTextResponse:
        return PlainTextResponse(content=PING_RESPONSE_TEXT, status_code=200)

    @router.get(ROUTE_HEALTH)
    async def health_check() -> JSONResponse:
        return JSONResponse(
            status_code=200,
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

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "settings": settings,
                "participants": _participant_options(manifest),
                "draw_ready": manifest is not None,
                "error_message": None,
                "selected_giver_id": "",
            },
        )

    @router.post(ROUTE_REVEAL, response_class=HTMLResponse)
    async def reveal_match(
        request: Request,
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        cleaned_giver = giver_id.strip()[:32]
        cleaned_pin = pin.strip()[:32]

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.error("Manifest store unreachable during POST /reveal")
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=503,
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
                status_code=404,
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
                status_code=400,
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
                status_code=401,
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
                status_code=401,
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
                status_code=500,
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
        try:
            updated_entry = await repository.record_reveal(entry.giver_id, now_iso)
            reveal_count = updated_entry.reveal_count
            dispatched_state = updated_entry.dispatched
        except ManifestStorageError:
            # Graceful reveal invariant: still render verified match if Gist write fails transiently
            logger.warning(
                "Transient Gist status update error after verified decrypt for giver_id=%s",
                entry.giver_id,
            )

        return templates.TemplateResponse(
            request=request,
            name="reveal.html",
            status_code=200,
            context={
                "settings": settings,
                "giver_name": entry.giver_name,
                "giver_id": entry.giver_id,
                "recipient": recipient,
                "reveal_count": reveal_count,
                "dispatched": dispatched_state,
                "dispatch_status_url": ROUTE_DISPATCH_STATUS,
                "dispatch_token": create_dispatch_token(
                    secret_key=settings.admin_session_secret.get_secret_value(),
                    draw_id=manifest.draw_id,
                    giver_id=entry.giver_id,
                ),
                "draw_id": manifest.draw_id,
                "commitment_prefix": entry.match_commitment_hash[:12],
            },
        )

    @router.post(ROUTE_DISPATCH_STATUS)
    async def update_dispatch_status(
        request: Request,
        giver_id: str = Form(default=""),
        dispatched: str = Form(default=""),
        dispatch_token: str = Form(default=""),
    ) -> Response:
        cleaned_giver = giver_id.strip()[:MAX_PARTICIPANT_INPUT_LENGTH]
        answer = dispatched.strip().lower()
        wants_json = "application/json" in request.headers.get("accept", "").lower()

        def result(status_code: int, message: str, manifest: DrawManifest | None) -> Response:
            if wants_json:
                return JSONResponse(status_code=status_code, content={"message": message})
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=status_code,
                context={
                    "settings": settings,
                    "participants": _participant_options(manifest),
                    "draw_ready": manifest is not None,
                    "error_message": message if status_code != 200 else None,
                    "success_message": message if status_code == 200 else None,
                    "selected_giver_id": cleaned_giver,
                },
            )

        if answer not in {DispatchAnswer.YES, DispatchAnswer.NO}:
            return result(400, "Please select Yes or No to update your gift dispatch status.", None)
        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Manifest store unreachable during dispatch update")
            return result(503, "The vault is temporarily unreachable. Please try again.", None)
        if manifest is None:
            return result(404, "The Secret Santa draw has not been initialized yet.", None)
        entry = next((item for item in manifest.entries if item.giver_id == cleaned_giver), None)
        if entry is None or not verify_dispatch_token(
            dispatch_token,
            secret_key=settings.admin_session_secret.get_secret_value(),
            draw_id=manifest.draw_id,
            giver_id=cleaned_giver,
        ):
            return result(
                403, "Session expired or unauthorized. Please enter your PIN again.", manifest
            )
        try:
            await repository.record_dispatch_status(
                entry.giver_id,
                draw_id=manifest.draw_id,
                dispatched=answer == DispatchAnswer.YES,
                updated_at_iso=datetime.now(UTC).isoformat(),
            )
        except (ManifestStorageError, KeyError):
            logger.exception("Failed to save dispatch status for giver_id=%s", entry.giver_id)
            return result(503, "Unable to save gift dispatch status. Please try again.", manifest)
        message = (
            "Saved! Your gift is marked as dispatched."
            if answer == DispatchAnswer.YES
            else "Saved! Your gift is marked as not dispatched yet."
        )
        return result(200, message, manifest)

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
    ) -> Response:
        def page(
            status: HTTPStatus, message: str, *, answer: DispatchAnswer | None = None
        ) -> Response:
            return templates.TemplateResponse(
                request=request,
                name="dispatch_confirm.html",
                status_code=status,
                context={
                    "settings": settings,
                    "message": message,
                    "dispatch_token": dispatch_token if answer is not None else None,
                    "is_dispatched": answer == DispatchAnswer.YES,
                },
            )

        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Unable to load draw for dispatch email")
            return page(HTTPStatus.SERVICE_UNAVAILABLE, "Please reopen your email link later.")
        if manifest is None:
            return page(HTTPStatus.NOT_FOUND, "There is no active draw.")
        claim = verify_dispatch_email_token(
            dispatch_token, settings=settings, draw_id=manifest.draw_id
        )
        if claim is None or not any(entry.giver_id == claim.giver_id for entry in manifest.entries):
            return page(
                HTTPStatus.FORBIDDEN, "This link is invalid or expired. Request a new email."
            )
        dispatched = claim.answer == DispatchAnswer.YES
        if confirm is None:
            message = (
                "You have dispatched your gift."
                if dispatched
                else "You have not dispatched your gift yet."
            )
            return page(HTTPStatus.OK, message, answer=claim.answer)
        try:
            saved = await repository.record_dispatch_status(
                claim.giver_id,
                draw_id=manifest.draw_id,
                dispatched=dispatched,
                updated_at_iso=datetime.now(UTC).isoformat(),
                forward_only=True,
            )
        except (ManifestStorageError, KeyError):
            logger.exception("Unable to record email dispatch confirmation")
            return page(HTTPStatus.SERVICE_UNAVAILABLE, "Unable to save. Reopen your link later.")
        if saved.dispatched and not dispatched:
            return page(
                HTTPStatus.OK, "Your gift is already marked as dispatched. Nothing changed."
            )
        message = (
            "Thank you! Your gift is marked as dispatched."
            if dispatched
            else "Thank you! When you send your gift, use Dispatched! in the same email."
        )
        return page(HTTPStatus.OK, message)

    return router
