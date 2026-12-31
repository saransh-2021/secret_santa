"""Authenticated organizer routes for the Guess game workspace."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus

from fastapi import APIRouter, Form, Request, Response

from backend.api import completed, failure
from backend.api.organizer import organizer_guess_game
from backend.constants import (
    ADMIN_SUBROUTE_GUESS_GAME,
    ADMIN_SUBROUTE_GUESS_GAME_ACTION,
    GUESS_GAME_MAX_CHANCES,
    HEADER_ORGANIZER_SYNC,
    MAX_CREDENTIAL_INPUT_LENGTH,
    ORGANIZER_SYNC_BACKGROUND_VALUE,
    GuessGameAction,
)
from backend.database import ManifestStorageError
from backend.models.domain import DrawManifest
from backend.security.crypto import CryptoDecryptionError
from backend.security.mfa import AdminSession
from backend.services.guess_game import GuessGameService
from backend.services.guess_game_rules import GuessGameRuleError, max_group_size
from backend.services.matcher import ZeroKnowledgeProofError
from backend.settings import AppSettings

logger = logging.getLogger(__name__)

LoadManifest = Callable[[], Awaitable[DrawManifest | None]]
CheckSubmission = Callable[[Request, str], Awaitable[Response | None]]


def _bad_input(detail: str) -> Response:
    """Return the common organizer Guess game validation response."""
    return failure(HTTPStatus.UNPROCESSABLE_ENTITY, detail)


def _parse_bounded_integer(raw: str, *, label: str, maximum: int) -> int | Response:
    """Parse one required positive integer without silently clamping bad input."""
    try:
        value = int(raw.strip())
    except ValueError:
        return _bad_input(f"Choose a valid {label}.")
    if value < 1 or value > maximum:
        return _bad_input(f"{label.capitalize()} must be between 1 and {maximum}.")
    return value


def _required_player(raw: str) -> str | Response:
    """Return one bounded participant ID or a validation response."""
    player = raw.strip()
    if not player or len(player) > MAX_CREDENTIAL_INPUT_LENGTH:
        return _bad_input("Choose a participant from the active draw.")
    return player


def build_organizer_guess_game_router(
    *,
    settings: AppSettings,
    service: GuessGameService,
    authenticated: Callable[[Request], bool],
    check_submission: CheckSubmission,
    load_manifest: LoadManifest,
    page_url: str,
) -> APIRouter:
    """Mount authenticated Guess game page and one-time mutation endpoints."""
    router = APIRouter()

    def storage_failure() -> Response:
        return failure(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "The guessing game is temporarily unavailable. Please try again.",
        )

    @router.get(ADMIN_SUBROUTE_GUESS_GAME)
    async def guess_game_page(request: Request) -> Response:
        """Return game state and a fresh action ID for foreground organizer reads."""
        if not authenticated(request):
            return failure(HTTPStatus.UNAUTHORIZED)
        try:
            manifest = await load_manifest()
            view = await service.organiser_view(manifest) if manifest is not None else None
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Organizer Guess game page storage read failed")
            return storage_failure()
        session: AdminSession = request.state.admin_session
        background_sync = (
            request.headers.get(HEADER_ORGANIZER_SYNC) == ORGANIZER_SYNC_BACKGROUND_VALUE
        )
        return organizer_guess_game(
            settings,
            session,
            manifest,
            view,
            issue_submissions=not background_sync,
        ).response()

    @router.post(ADMIN_SUBROUTE_GUESS_GAME_ACTION)
    async def guess_game_action(
        request: Request,
        action: str = Form(default=""),
        submission_id: str = Form(default=""),
        player_giver_id: str = Form(default=""),
        group_size: str = Form(default=""),
        chances: str = Form(default=""),
    ) -> Response:
        """Consume one scoped form ID and apply one organizer game command."""
        if rejected := await check_submission(request, submission_id):
            return rejected
        try:
            selected = GuessGameAction(action.strip())
        except ValueError:
            return _bad_input("Choose a supported Guess game action.")
        try:
            manifest = await load_manifest()
        except ManifestStorageError:
            logger.exception("Organizer Guess game action manifest read failed")
            return storage_failure()
        if manifest is None:
            return failure(
                HTTPStatus.NOT_FOUND,
                "The Secret Santa draw has not been initialized yet.",
            )

        try:
            if selected == GuessGameAction.START:
                await service.start(manifest)
            elif selected == GuessGameAction.SETTINGS:
                parsed_group = _parse_bounded_integer(
                    group_size,
                    label="group size",
                    maximum=max_group_size(len(manifest.entries)),
                )
                if isinstance(parsed_group, Response):
                    return parsed_group
                parsed_chances = _parse_bounded_integer(
                    chances,
                    label="chances",
                    maximum=GUESS_GAME_MAX_CHANCES,
                )
                if isinstance(parsed_chances, Response):
                    return parsed_chances
                await service.set_settings(manifest, parsed_group, parsed_chances)
            elif selected == GuessGameAction.PICK_NEXT:
                await service.pick_next(manifest)
            elif selected == GuessGameAction.ADD_CHANCE:
                player = _required_player(player_giver_id)
                if isinstance(player, Response):
                    return player
                await service.add_chance(manifest, player)
            elif selected == GuessGameAction.SKIP:
                player = _required_player(player_giver_id)
                if isinstance(player, Response):
                    return player
                await service.skip(manifest, player)
            elif selected == GuessGameAction.SHOW_SANTA:
                player = _required_player(player_giver_id)
                if isinstance(player, Response):
                    return player
                await service.show_santa(manifest, player)
            elif selected == GuessGameAction.SHOW_ALL_SANTAS:
                await service.show_all_santas(manifest)
            else:
                await service.end(manifest)
        except GuessGameRuleError as exc:
            return failure(HTTPStatus.CONFLICT, str(exc))
        except (CryptoDecryptionError, ManifestStorageError, ZeroKnowledgeProofError):
            logger.exception("Organizer Guess game mutation failed")
            return storage_failure()
        return completed(page_url)

    return router
