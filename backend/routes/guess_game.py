"""Public participant routes for the guessing game."""

from __future__ import annotations

import logging
from http import HTTPStatus

from fastapi import APIRouter, Form, Response
from fastapi.responses import JSONResponse

from backend.api import failure
from backend.constants import (
    GUESS_GAME_HINT_MAX_LENGTH,
    MAX_CREDENTIAL_INPUT_LENGTH,
    MAX_SIGNED_TOKEN_LENGTH,
    ROUTE_GUESS_GAME_GUESS,
    ROUTE_GUESS_GAME_HINT,
    ROUTE_GUESS_GAME_JOIN,
    ROUTE_GUESS_GAME_STATE,
)
from backend.database import ManifestRepository, ManifestStorageError
from backend.models.domain import DrawManifest
from backend.security.crypto import CryptoDecryptionError
from backend.security.guess_game import (
    GuessGameTokenClaim,
    create_guess_game_token,
    read_guess_game_token,
)
from backend.security.participant import authenticate_pin_match
from backend.services.guess_game import GuessGameService
from backend.services.guess_game_rules import (
    GuessGameRuleError,
    InvalidGuessGameHintError,
)
from backend.services.matcher import ZeroKnowledgeProofError
from backend.services.recipient_match import match_recipient_entry
from backend.settings import AppSettings

logger = logging.getLogger(__name__)

AuthenticatedGame = tuple[DrawManifest, GuessGameTokenClaim]


def build_guess_game_router(
    *,
    settings: AppSettings,
    repository: ManifestRepository,
    service: GuessGameService,
    pbkdf2_iterations: int,
) -> APIRouter:
    """Mount PIN join and token-authenticated participant game endpoints."""
    router = APIRouter()

    def storage_failure() -> JSONResponse:
        return failure(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "The guessing game is temporarily unavailable. Please try again.",
        )

    async def authenticated(token: str) -> AuthenticatedGame | Response:
        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Guessing-game manifest storage is unavailable")
            return storage_failure()
        if manifest is None:
            return failure(HTTPStatus.UNAUTHORIZED, "The game session is invalid or expired.")
        claim = read_guess_game_token(token, settings=settings, manifest=manifest)
        if claim is None:
            return failure(HTTPStatus.UNAUTHORIZED, "The game session is invalid or expired.")
        return manifest, claim

    @router.post(ROUTE_GUESS_GAME_JOIN)
    async def join_game(
        giver_id: str = Form(default=""),
        pin: str = Form(default=""),
    ) -> Response:
        """Authenticate a participant and return a bounded game session token."""
        cleaned_giver = giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        cleaned_pin = pin.strip()[:MAX_CREDENTIAL_INPUT_LENGTH]
        if not cleaned_giver or not cleaned_pin:
            return failure(
                HTTPStatus.BAD_REQUEST,
                "Please select your name and enter your PIN.",
            )
        try:
            manifest = await repository.fetch_manifest()
        except ManifestStorageError:
            logger.exception("Guessing-game manifest storage is unavailable")
            return storage_failure()
        if manifest is None:
            return failure(
                HTTPStatus.NOT_FOUND,
                "The Secret Santa draw has not been initialized yet.",
            )
        matched = await authenticate_pin_match(
            manifest,
            giver_id=cleaned_giver,
            pin=cleaned_pin,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        if matched is None:
            return failure(
                HTTPStatus.UNAUTHORIZED,
                "Invalid selection or PIN. Please check your invitation email.",
            )
        entry, recipient = matched
        recipient_entry = match_recipient_entry(manifest, recipient)
        if recipient_entry is None:
            return failure(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "The guessing game is temporarily unavailable. Please try again.",
            )
        try:
            game = await service.view(manifest, entry.giver_id)
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Guessing-game state is unavailable during join")
            return storage_failure()
        token = create_guess_game_token(
            settings=settings,
            manifest=manifest,
            giver_id=entry.giver_id,
            giftee_giver_id=recipient_entry.giver_id,
        )
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content={"token": token, "game": game},
        )

    @router.post(ROUTE_GUESS_GAME_STATE)
    async def game_state(token: str = Form(default="")) -> Response:
        """Return the current privacy-filtered state for one participant token."""
        resolved = await authenticated(token.strip()[:MAX_SIGNED_TOKEN_LENGTH])
        if isinstance(resolved, Response):
            return resolved
        manifest, claim = resolved
        try:
            game = await service.view(manifest, claim.giver_id)
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Guessing-game state is unavailable during view")
            return storage_failure()
        except GuessGameRuleError as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        return JSONResponse(status_code=HTTPStatus.OK, content=game)

    @router.post(ROUTE_GUESS_GAME_GUESS)
    async def submit_guess(
        token: str = Form(default=""),
        guessed_giver_id: str = Form(default=""),
    ) -> Response:
        """Record one participant guess and return the committed game state."""
        resolved = await authenticated(token.strip()[:MAX_SIGNED_TOKEN_LENGTH])
        if isinstance(resolved, Response):
            return resolved
        manifest, claim = resolved
        try:
            game = await service.guess(
                manifest,
                claim.giver_id,
                guessed_giver_id.strip()[:MAX_CREDENTIAL_INPUT_LENGTH],
            )
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Guessing-game state is unavailable during guess")
            return storage_failure()
        except GuessGameRuleError as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        return JSONResponse(status_code=HTTPStatus.OK, content=game)

    @router.post(ROUTE_GUESS_GAME_HINT)
    async def submit_hint(
        token: str = Form(default=""),
        text: str = Form(default=""),
    ) -> Response:
        """Record one normalized participant hint and return committed state."""
        if len(text) > GUESS_GAME_HINT_MAX_LENGTH:
            return failure(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f"A hint must contain 1 to {GUESS_GAME_HINT_MAX_LENGTH} characters.",
            )
        resolved = await authenticated(token.strip()[:MAX_SIGNED_TOKEN_LENGTH])
        if isinstance(resolved, Response):
            return resolved
        manifest, claim = resolved
        try:
            game = await service.hint(manifest, claim.giver_id, text)
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Guessing-game state is unavailable during hint")
            return storage_failure()
        except InvalidGuessGameHintError as exc:
            return failure(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc))
        except GuessGameRuleError as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        return JSONResponse(status_code=HTTPStatus.OK, content=game)

    return router
