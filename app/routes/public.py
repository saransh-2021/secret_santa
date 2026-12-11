"""Participant-facing SSR routes: GET /, POST /reveal, and GET /health."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.constants import (
    PING_RESPONSE_TEXT,
    ROUTE_HEALTH,
    ROUTE_INDEX,
    ROUTE_PING,
    ROUTE_REVEAL,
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
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.settings import AppSettings

logger = logging.getLogger(__name__)


def build_public_router(
    *,
    settings: AppSettings,
    repository: BaseManifestRepository,
    rate_limiter: SlidingWindowRateLimiter,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Create participant SSR router bound to repository, settings, and rate limiter."""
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
        client_ip = extract_client_ip(request)
        ip_key = f"reveal_ip:{client_ip}"
        acct_key = f"reveal_acct:{client_ip}:{cleaned_giver}"

        if rate_limiter.is_limited(ip_key) or rate_limiter.is_limited(acct_key):
            return templates.TemplateResponse(
                request=request,
                name="index.html",
                status_code=429,
                context={
                    "settings": settings,
                    "participants": [],
                    "draw_ready": True,
                    "error_message": (
                        "Too many failed PIN attempts. Please wait a few minutes before retrying."
                    ),
                    "selected_giver_id": cleaned_giver,
                },
            )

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
                    "error_message": "Please select your name and enter your Base62 PIN.",
                    "selected_giver_id": cleaned_giver,
                },
            )

        entry: EncryptedEntry | None = next(
            (e for e in manifest.entries if e.giver_id == cleaned_giver),
            None,
        )
        if entry is None:
            rate_limiter.record_failure(ip_key)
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
            rate_limiter.record_failure(ip_key)
            rate_limiter.record_failure(acct_key)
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
        try:
            updated_entry = await repository.record_reveal(entry.giver_id, now_iso)
            reveal_count = updated_entry.reveal_count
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
                "recipient": recipient,
                "reveal_count": reveal_count,
                "draw_id": manifest.draw_id,
                "commitment_prefix": entry.match_commitment_hash[:12],
            },
        )

    return router
