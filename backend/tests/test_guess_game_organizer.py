"""Organizer Guess game HTTP route contract tests."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from backend.constants import (
    ADMIN_SESSION_COOKIE_NAME,
    ADMIN_SUBROUTE_GUESS_GAME,
    ADMIN_SUBROUTE_GUESS_GAME_ACTION,
    API_PREFIX,
    GuessGameAction,
    OrganizerTabKey,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import (
    EncryptedGameRecord,
    GameHint,
    GameTurn,
    GuessAttempt,
    GuessGameState,
)
from backend.security.guess_game import encrypt_game_state
from backend.security.mfa import AdminAuthenticator
from backend.services.matcher import DrawGenerationBundle
from backend.services.organizer_live import OrganizerLiveHub
from backend.settings import AppSettings
from backend.tests.test_admin_routes import _database
from backend.tests.test_public_routes import API_HEADERS, _setup_draw

BASE_URL = "http://testserver"


def _admin_settings() -> dict[str, object]:
    """Return the admin settings needed by tests that create an app directly."""
    return {
        "admin_pin": SecretStr("SantaAdmin#2026"),
        "admin_mfa_secret": SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        "admin_session_secret": SecretStr("s" * 48),
    }


async def _build_app(
    tmp_path: Path,
) -> tuple[
    AppSettings,
    RelationalManifestRepository,
    DrawGenerationBundle,
    AdminAuthenticator,
    FastAPI,
]:
    """Build one draw and app with an authenticated session manager."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    settings = settings.model_copy(update=_admin_settings())
    auth = AdminAuthenticator(settings=settings)
    database = _database(repo)
    app = create_app(
        settings=settings,
        database=database,
        admin_authenticator=auth,
        pbkdf2_iterations=1_000,
    )
    app.state.database = database
    return settings, repo, bundle, auth, app


def _client(app: FastAPI, auth: AdminAuthenticator) -> httpx.AsyncClient:
    """Return an organizer test client with an authenticated session cookie."""
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    )
    client.cookies.set(ADMIN_SESSION_COOKIE_NAME, auth.sessions.create_session_token())
    return client


async def _submission_id(client: httpx.AsyncClient, app_settings: AppSettings) -> str:
    """Fetch a fresh one-time Guess game action submission id."""
    page_url = app_settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME
    response = await client.get(page_url)
    assert response.status_code == HTTPStatus.OK
    payload = cast(dict[str, object], response.json())
    submissions = cast(dict[str, str], payload["submissions"])
    return submissions[ADMIN_SUBROUTE_GUESS_GAME_ACTION]


async def _post_action(
    client: httpx.AsyncClient,
    settings: AppSettings,
    submission_id: str,
    action: GuessGameAction,
    **fields: str,
) -> httpx.Response:
    """Submit one named Guess game action with its one-time form id."""
    url = settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME_ACTION
    return await client.post(
        url,
        data={"submission_id": submission_id, "action": action.value, **fields},
    )


async def _post_action_and_get(
    client: httpx.AsyncClient,
    settings: AppSettings,
    submission_id: str,
    action: GuessGameAction,
    **fields: str,
) -> tuple[httpx.Response, httpx.Response]:
    """Submit one successful action, then follow the standard destination GET."""
    posted = await _post_action(client, settings, submission_id, action, **fields)
    assert posted.status_code == HTTPStatus.OK
    assert posted.json() == {"destination": settings.admin_secret_path + ADMIN_SUBROUTE_GUESS_GAME}
    page = await client.get(settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME)
    assert page.status_code == HTTPStatus.OK
    return posted, page


async def _seed_state(
    settings: AppSettings,
    repo: RelationalManifestRepository,
    bundle: DrawGenerationBundle,
    state: GuessGameState,
) -> None:
    """Encrypt and save one game state revision for route setup."""
    ciphertext = encrypt_game_state(
        state.model_dump_json(),
        master_key=settings.master_encryption_key.get_secret_value(),
        draw_id=bundle.manifest.draw_id,
        iterations=1_000,
    )
    record = EncryptedGameRecord(
        draw_id=bundle.manifest.draw_id,
        revision=1,
        state_ciphertext=ciphertext,
    )
    assert await repo.save_guess_game(record, expected_revision=None)


async def test_guess_game_page_requires_login_and_submission_is_one_time(tmp_path: Path) -> None:
    """The page and mutation require a session, and replayed form ids fail."""
    settings, _repo, _bundle, auth, app = await _build_app(tmp_path)

    page_url = settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME
    action_url = settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME_ACTION
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=BASE_URL,
        headers=API_HEADERS,
    ) as anonymous:
        assert (await anonymous.get(page_url)).status_code == HTTPStatus.UNAUTHORIZED
        assert (
            await anonymous.post(
                action_url,
                data={"submission_id": "missing", "action": GuessGameAction.START.value},
            )
        ).status_code == HTTPStatus.UNAUTHORIZED

    async with _client(app, auth) as client:
        submission_id = await _submission_id(client, settings)
        started, started_page = await _post_action_and_get(
            client, settings, submission_id, GuessGameAction.START
        )
        assert started_page.json()["is_open"] is True
        assert started_page.json()["submissions"][ADMIN_SUBROUTE_GUESS_GAME_ACTION] != submission_id
        replayed = await _post_action(client, settings, submission_id, GuessGameAction.START)

    assert started.status_code == HTTPStatus.OK
    assert replayed.status_code == HTTPStatus.CONFLICT


async def test_guess_game_settings_are_bounded_and_bad_actions_are_422(tmp_path: Path) -> None:
    """Group and chance fields have hard bounds and unknown actions are bad input."""
    settings, _repo, bundle, auth, app = await _build_app(tmp_path)

    async with _client(app, auth) as client:
        for group_size, chances in ((0, 3), (100, 3), (1, 0), (1, 11)):
            submission_id = await _submission_id(client, settings)
            response = await _post_action(
                client,
                settings,
                submission_id,
                GuessGameAction.SETTINGS,
                group_size=str(group_size),
                chances=str(chances),
            )
            assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

        submission_id = await _submission_id(client, settings)
        action_url = settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME_ACTION
        bad_action = await client.post(
            action_url,
            data={"submission_id": submission_id, "action": "unknown"},
        )
        assert bad_action.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

        submission_id = await _submission_id(client, settings)
        configured, configured_page = await _post_action_and_get(
            client,
            settings,
            submission_id,
            GuessGameAction.SETTINGS,
            group_size="1",
            chances="4",
        )

    assert configured.status_code == HTTPStatus.OK
    assert configured_page.json()["group_size"] == 1
    assert configured_page.json()["chances"] == 4
    assert configured_page.json()["max_group"] >= 1
    assert len(bundle.manifest.entries) >= 3


async def test_guess_game_pick_skip_add_chance_show_and_end(tmp_path: Path) -> None:
    """Organizer actions mutate the turn projection and end closes the game."""
    settings, _repo, _bundle, auth, app = await _build_app(tmp_path)

    async with _client(app, auth) as client:
        start_id = await _submission_id(client, settings)
        assert (
            await _post_action(client, settings, start_id, GuessGameAction.START)
        ).status_code == HTTPStatus.OK

        settings_id = await _submission_id(client, settings)
        assert (
            await _post_action(
                client,
                settings,
                settings_id,
                GuessGameAction.SETTINGS,
                group_size="1",
                chances="2",
            )
        ).status_code == HTTPStatus.OK

        pick_id = await _submission_id(client, settings)
        picked, picked_page = await _post_action_and_get(
            client, settings, pick_id, GuessGameAction.PICK_NEXT
        )
        assert picked.status_code == HTTPStatus.OK
        assert picked_page.json()["group"] == 1
        assert len(picked_page.json()["turns"]) == 1

        player_id = picked_page.json()["turns"][0]["player_giver_id"]
        chance_id = await _submission_id(client, settings)
        with_chance, with_chance_page = await _post_action_and_get(
            client,
            settings,
            chance_id,
            GuessGameAction.ADD_CHANCE,
            player_giver_id=player_id,
        )
        assert with_chance.status_code == HTTPStatus.OK
        player = next(
            turn
            for turn in with_chance_page.json()["turns"]
            if turn["player_giver_id"] == player_id
        )
        assert player["chances_left"] >= 3

        skip_id = await _submission_id(client, settings)
        skipped, skipped_page = await _post_action_and_get(
            client,
            settings,
            skip_id,
            GuessGameAction.SKIP,
            player_giver_id=player_id,
        )
        assert skipped.status_code == HTTPStatus.OK
        skipped_player = next(
            turn for turn in skipped_page.json()["turns"] if turn["player_giver_id"] == player_id
        )
        assert skipped_player["status"] == "skipped"

        end_id = await _submission_id(client, settings)
        ended, ended_page = await _post_action_and_get(
            client, settings, end_id, GuessGameAction.END
        )

    assert ended.status_code == HTTPStatus.OK
    assert ended_page.json()["is_open"] is False


async def test_show_santa_requires_missed_and_no_hint_or_guess_names_are_returned(
    tmp_path: Path,
) -> None:
    """Only missed turns reveal a Santa, while the projection hides hints and guessed names."""
    settings, repo, bundle, auth, app = await _build_app(tmp_path)
    active_player_id = bundle.manifest.entries[0].giver_id
    missed_player_id = bundle.manifest.entries[1].giver_id
    guessed = bundle.manifest.entries[2]
    santa_commitment = bundle.manifest.entries[0].match_commitment_hash
    state = GuessGameState(
        is_open=True,
        group_size=1,
        chances=1,
        group=1,
        turns=(
            GameTurn(player_giver_id=active_player_id, group=1, chances=1),
            GameTurn(
                player_giver_id=missed_player_id,
                group=1,
                chances=1,
                guesses=(
                    GuessAttempt(
                        guessed_giver_id=guessed.giver_id,
                        guessed_commitment=guessed.match_commitment_hash,
                        correct=False,
                    ),
                ),
                hints=(GameHint("private hint text", santa_commitment),),
            ),
        ),
    )
    await _seed_state(settings, repo, bundle, state)

    async with _client(app, auth) as client:
        page = await client.get(settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME)
        assert page.status_code == HTTPStatus.OK
        payload = page.json()
        assert "hints" not in payload
        assert "guesses" not in payload
        assert all("hint" not in key and "guess" not in key for key in payload)
        turn = next(
            item for item in payload["turns"] if item["player_giver_id"] == missed_player_id
        )
        assert turn["status"] == "missed"
        assert turn["hint_count"] == 1
        assert set(turn) == {
            "player_giver_id",
            "name",
            "group",
            "status",
            "chances_left",
            "marks",
            "hint_count",
            "hints_left",
            "shown_santa_giver_id",
            "shown_santa_name",
        }
        assert "private hint text" not in page.text
        assert guessed.giver_name not in page.text

        active_id = await _submission_id(client, settings)
        active_show = await _post_action(
            client,
            settings,
            active_id,
            GuessGameAction.SHOW_SANTA,
            player_giver_id=active_player_id,
        )
        assert active_show.status_code == HTTPStatus.CONFLICT

        missed_id = await _submission_id(client, settings)
        missed_show, missed_show_page = await _post_action_and_get(
            client,
            settings,
            missed_id,
            GuessGameAction.SHOW_SANTA,
            player_giver_id=missed_player_id,
        )

    assert missed_show.status_code == HTTPStatus.OK
    revealed = next(
        turn
        for turn in missed_show_page.json()["turns"]
        if turn["player_giver_id"] == missed_player_id
    )
    assert revealed["shown_santa_giver_id"] is not None
    assert revealed["shown_santa_name"] is not None


async def test_show_all_santas_reveals_only_earlier_missed_turns(tmp_path: Path) -> None:
    """Bulk reveal does not disclose a missed turn from the current group."""
    settings, repo, bundle, auth, app = await _build_app(tmp_path)
    earlier_player = bundle.manifest.entries[0]
    current_player = bundle.manifest.entries[1]
    guessed = bundle.manifest.entries[2]
    missed_guess = GuessAttempt(
        guessed_giver_id=guessed.giver_id,
        guessed_commitment=guessed.match_commitment_hash,
        correct=False,
    )
    state = GuessGameState(
        is_open=True,
        group_size=1,
        chances=1,
        group=2,
        turns=(
            GameTurn(
                player_giver_id=earlier_player.giver_id,
                group=1,
                chances=1,
                guesses=(missed_guess,),
            ),
            GameTurn(
                player_giver_id=current_player.giver_id,
                group=2,
                chances=1,
                guesses=(missed_guess,),
            ),
        ),
    )
    await _seed_state(settings, repo, bundle, state)

    async with _client(app, auth) as client:
        submission_id = await _submission_id(client, settings)
        response, page = await _post_action_and_get(
            client,
            settings,
            submission_id,
            GuessGameAction.SHOW_ALL_SANTAS,
        )

    assert response.status_code == HTTPStatus.OK
    turns = {item["player_giver_id"]: item for item in page.json()["turns"]}
    assert turns[earlier_player.giver_id]["shown_santa_name"] is not None
    assert turns[current_player.giver_id]["shown_santa_name"] is None
    assert turns[current_player.giver_id]["shown_santa_giver_id"] is None


async def test_rule_error_is_409_and_storage_error_is_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule conflicts use 409 and durable storage failures use 503."""
    settings, _repo, _bundle, auth, app = await _build_app(tmp_path)

    async with _client(app, auth) as client:
        pick_id = await _submission_id(client, settings)
        closed_pick = await _post_action(client, settings, pick_id, GuessGameAction.PICK_NEXT)
        assert closed_pick.status_code == HTTPStatus.CONFLICT

        start_id = await _submission_id(client, settings)
        monkeypatch.setattr(
            app.state.guess_game_service,
            "start",
            AsyncMock(side_effect=ManifestStorageError("Game storage unavailable.")),
        )
        storage_failure = await _post_action(client, settings, start_id, GuessGameAction.START)

    assert storage_failure.status_code == HTTPStatus.SERVICE_UNAVAILABLE


async def test_two_organisers_picking_at_once_create_only_one_group(tmp_path: Path) -> None:
    """Concurrent picks serialize: exactly one group is persisted and the other conflicts."""
    settings, _repo, _bundle, auth, app = await _build_app(tmp_path)

    async with _client(app, auth) as client:
        start_id = await _submission_id(client, settings)
        started = await _post_action(client, settings, start_id, GuessGameAction.START)
        assert started.status_code == HTTPStatus.OK

        first_id = await _submission_id(client, settings)
        second_id = await _submission_id(client, settings)
        first, second = await asyncio.gather(
            _post_action(client, settings, first_id, GuessGameAction.PICK_NEXT),
            _post_action(client, settings, second_id, GuessGameAction.PICK_NEXT),
        )

    responses = (first, second)
    assert sum(response.status_code == HTTPStatus.OK for response in responses) == 1
    assert sum(response.status_code == HTTPStatus.CONFLICT for response in responses) == 1
    successful = next(response for response in responses if response.status_code == HTTPStatus.OK)
    assert successful.json() == {
        "destination": settings.admin_secret_path + ADMIN_SUBROUTE_GUESS_GAME
    }
    async with _client(app, auth) as client:
        page = await client.get(settings.admin_secret_path + API_PREFIX + ADMIN_SUBROUTE_GUESS_GAME)
    assert page.json()["group"] == 1
    assert len(page.json()["turns"]) == 1


async def test_guess_game_write_changes_only_live_guess_game_tab(tmp_path: Path) -> None:
    """A successful Guess game mutation advances the Guess game live revision."""
    settings, _repo, _bundle, auth, app = await _build_app(tmp_path)
    database = app.state.database

    hub = OrganizerLiveHub(database=database, settings=settings)
    before = await hub.read_organizer_digest()

    async with _client(app, auth) as client:
        start_id = await _submission_id(client, settings)
        started = await _post_action(client, settings, start_id, GuessGameAction.START)

    assert started.status_code == HTTPStatus.OK
    after = await hub.read_organizer_digest()
    changed = {key for key in OrganizerTabKey if before[key] != after[key]}
    assert changed == {OrganizerTabKey.GUESS_GAME}
