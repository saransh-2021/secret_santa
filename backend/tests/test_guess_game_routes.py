"""HTTP guessing-game route contract tests."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from http import HTTPStatus
from pathlib import Path

import httpx
import pytest

from backend.constants import (
    API_PREFIX,
    GUESS_GAME_TOKEN_MAX_AGE_SECONDS,
    ROUTE_GUESS_GAME_GUESS,
    ROUTE_GUESS_GAME_HINT,
    ROUTE_GUESS_GAME_JOIN,
    ROUTE_GUESS_GAME_STATE,
    CheckInPurpose,
)
from backend.database import ManifestStorageError
from backend.database.repository import RelationalManifestRepository
from backend.main import create_app
from backend.models.domain import (
    EncryptedGameRecord,
    GameTurn,
    GuessAttempt,
    GuessGameState,
)
from backend.security.check_in_email import create_check_in_update_link
from backend.security.guess_game import (
    decrypt_game_state,
    encrypt_game_state,
    read_guess_game_token,
)
from backend.security.participant import authenticate_pin_match
from backend.services.matcher import DrawGenerationBundle, ZeroKnowledgeProofError
from backend.tests.test_admin_routes import _database as _database
from backend.tests.test_public_routes import API_HEADERS, _setup_draw


async def _seed_game(
    repo: RelationalManifestRepository,
    bundle: DrawGenerationBundle,
    state: GuessGameState,
) -> None:
    """Encrypt and save one guessing-game state revision for route tests."""
    ciphertext = encrypt_game_state(
        state.model_dump_json(),
        master_key="m" * 40,
        draw_id=bundle.manifest.draw_id,
        iterations=1_000,
    )
    record = EncryptedGameRecord(
        draw_id=bundle.manifest.draw_id,
        revision=1,
        state_ciphertext=ciphertext,
    )
    assert await repo.save_guess_game(record, expected_revision=None)


async def _giftee_giver_id(bundle: DrawGenerationBundle, giver_id: str) -> str:
    """Resolve a giver's giftee by decrypting the known test PIN."""
    authenticated = await authenticate_pin_match(
        bundle.manifest,
        giver_id=giver_id,
        pin=bundle.pins_by_giver_id[giver_id],
        pbkdf2_iterations=1_000,
    )
    assert authenticated is not None
    _giver_entry, recipient = authenticated
    recipient_entry = next(
        entry
        for entry in bundle.manifest.entries
        if entry.giver_email == recipient.email and entry.giver_name == recipient.name
    )
    return recipient_entry.giver_id


async def _join(
    client: httpx.AsyncClient,
    bundle: DrawGenerationBundle,
    giver_id: str,
) -> httpx.Response:
    """Join through the public PIN route for one known test giver."""
    return await client.post(
        API_PREFIX + ROUTE_GUESS_GAME_JOIN,
        data={"giver_id": giver_id, "pin": bundle.pins_by_giver_id[giver_id]},
    )


async def test_join_right_and_wrong_pin_and_reveal_count_unchanged(tmp_path: Path) -> None:
    """Join authenticates by PIN, works while closed, and never records a reveal."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    original = await repo.fetch_manifest()
    assert original is not None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        right = await _join(client, bundle, "p_001")
        wrong = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_JOIN,
            data={"giver_id": "p_001", "pin": "not-the-pin"},
        )

    assert right.status_code == HTTPStatus.OK
    assert set(right.json()) == {"token", "game"}
    assert isinstance(right.json()["token"], str)
    assert set(right.json()["game"]) == {
        "is_open",
        "shown_santa",
        "player",
        "santa",
        "board",
    }
    assert right.json()["game"]["is_open"] is False
    assert right.json()["game"]["shown_santa"] is None
    assert right.json()["game"]["player"] is None
    assert right.json()["game"]["santa"] is None
    assert right.json()["game"]["board"] is None
    assert wrong.status_code == HTTPStatus.UNAUTHORIZED

    unchanged = await repo.fetch_manifest()
    assert unchanged is not None
    assert all(entry.reveal_count == 0 for entry in unchanged.entries)
    assert all(entry.first_revealed_at is None for entry in unchanged.entries)
    assert all(entry.last_revealed_at is None for entry in unchanged.entries)


async def test_player_and_santa_views_hide_board_and_santa_sees_giftee_guesses(
    tmp_path: Path,
) -> None:
    """Running views expose only the authorized role and keep board names private."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    giftee_id = await _giftee_giver_id(bundle, "p_001")
    giftee = next(entry for entry in bundle.manifest.entries if entry.giver_id == giftee_id)
    guessed = next(
        entry for entry in bundle.manifest.entries if entry.giver_id not in {"p_001", giftee_id}
    )

    state = GuessGameState(
        is_open=True,
        group_size=3,
        chances=3,
        group=1,
        turns=(
            GameTurn(
                player_giver_id=giftee_id,
                group=1,
                chances=3,
                guesses=(
                    GuessAttempt(
                        guessed_giver_id=guessed.giver_id,
                        guessed_commitment=guessed.match_commitment_hash,
                        correct=False,
                    ),
                ),
            ),
        ),
    )
    await _seed_game(repo, bundle, state)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        santa_join = await _join(client, bundle, "p_001")
        player_join = await _join(client, bundle, giftee_id)
        other_join = await _join(client, bundle, guessed.giver_id)

    assert santa_join.status_code == HTTPStatus.OK
    santa = santa_join.json()["game"]
    assert set(santa) == {"is_open", "shown_santa", "player", "santa", "board"}
    assert santa["player"] is None
    assert santa["board"] is None
    assert set(santa["santa"]) == {
        "giftee_name",
        "status",
        "chances_left",
        "guesses",
        "hints",
        "hints_left",
    }
    assert santa["santa"]["giftee_name"] == giftee.giver_name
    assert santa["santa"]["status"] == "active"
    assert santa["santa"]["chances_left"] == 2
    assert santa["santa"]["guesses"] == [{"name": guessed.giver_name, "correct": False}]
    assert santa["santa"]["hints"] == []

    player = player_join.json()["game"]
    assert set(player) == {"is_open", "shown_santa", "player", "santa", "board"}
    assert set(player["player"]) == {"status", "chances_left", "guesses", "hints"}
    assert player["player"]["status"] == "active"
    assert player["player"]["chances_left"] == 2
    assert player["player"]["guesses"] == [{"name": guessed.giver_name, "correct": False}]
    assert player["board"] is None

    other = other_join.json()["game"]
    assert other["player"] is None
    assert other["santa"] is None
    assert isinstance(other["board"], list)


async def test_bad_and_expired_tokens_return_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed or age-expired participant token is rejected with 401."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    now = 100
    monkeypatch.setattr(time, "time", lambda: now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
        assert joined.status_code == HTTPStatus.OK
        token = joined.json()["token"]

        bad = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_STATE,
            data={"token": "bad-token"},
        )
        assert bad.status_code == HTTPStatus.UNAUTHORIZED

        now += GUESS_GAME_TOKEN_MAX_AGE_SECONDS + 1
        expired = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_STATE,
            data={"token": token},
        )

    assert expired.status_code == HTTPStatus.UNAUTHORIZED


async def test_token_is_invalidated_by_draw_or_commitment_change(tmp_path: Path) -> None:
    """A signed token stops authorizing after its draw or viewer pairing changes."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
    token = joined.json()["token"]
    assert read_guess_game_token(token, settings=settings, manifest=bundle.manifest) is not None

    other_draw = bundle.manifest.model_copy(update={"draw_id": "different-draw"})
    assert read_guess_game_token(token, settings=settings, manifest=other_draw) is None

    viewer = bundle.manifest.entries[0]
    changed_viewer = viewer.model_copy(update={"match_commitment_hash": "0" * 64})
    changed_manifest = bundle.manifest.model_copy(
        update={"entries": (changed_viewer, *bundle.manifest.entries[1:])}
    )
    assert read_guess_game_token(token, settings=settings, manifest=changed_manifest) is None

    # A middle character: trailing base64 bits can decode to the same bytes.
    middle = len(token) // 2
    replacement = "A" if token[middle] != "A" else "B"
    tampered = token[:middle] + replacement + token[middle + 1 :]
    assert read_guess_game_token(tampered, settings=settings, manifest=bundle.manifest) is None

    check_in_link = create_check_in_update_link(
        settings=settings,
        draw_id=bundle.manifest.draw_id,
        giver_id=viewer.giver_id,
        purposes=(CheckInPurpose.DISPATCH,),
    )
    check_in_token = check_in_link.rsplit("#", maxsplit=1)[-1]
    assert (
        read_guess_game_token(check_in_token, settings=settings, manifest=bundle.manifest) is None
    )


async def test_guess_not_your_turn_returns_409(tmp_path: Path) -> None:
    """A player outside the current turn cannot submit a guess."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    state = GuessGameState(
        is_open=True,
        group_size=3,
        chances=3,
        group=1,
        turns=(GameTurn(player_giver_id="p_001", group=1, chances=3),),
    )
    await _seed_game(repo, bundle, state)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_002")
        assert joined.status_code == HTTPStatus.OK
        response = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_GUESS,
            data={"token": joined.json()["token"], "guessed_giver_id": "p_001"},
        )

    assert response.status_code == HTTPStatus.CONFLICT


async def test_hint_route_validates_and_returns_normalized_text(tmp_path: Path) -> None:
    """Hint submissions reject empty input and return the normalized committed view."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    giftee_id = await _giftee_giver_id(bundle, "p_001")
    state = GuessGameState(
        is_open=True,
        group_size=3,
        chances=3,
        group=1,
        turns=(GameTurn(player_giver_id=giftee_id, group=1, chances=3),),
    )
    await _seed_game(repo, bundle, state)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
        token = joined.json()["token"]
        invalid = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_HINT,
            data={"token": token, "text": "  \n"},
        )
        valid = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_HINT,
            data={"token": token, "text": "  A   careful clue.  "},
        )

    assert invalid.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert valid.status_code == HTTPStatus.OK
    assert valid.json()["santa"]["hints"] == ["A careful clue."]


async def test_parallel_guesses_never_exceed_chances(tmp_path: Path) -> None:
    """Concurrent wrong guesses use CAS and can add no more than the turn chance count."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    state = GuessGameState(
        is_open=True,
        group_size=3,
        chances=2,
        group=1,
        turns=(GameTurn(player_giver_id="p_001", group=1, chances=2),),
    )
    await _seed_game(repo, bundle, state)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
        assert joined.status_code == HTTPStatus.OK
        token = joined.json()["token"]
        responses = await asyncio.gather(
            *(
                client.post(
                    API_PREFIX + ROUTE_GUESS_GAME_GUESS,
                    data={"token": token, "guessed_giver_id": guessed},
                )
                for guessed in ("p_002", "p_003") * 6
            )
        )

    successful = [response for response in responses if response.status_code == HTTPStatus.OK]
    assert 1 <= len(successful) <= 2
    assert all(
        response.status_code in {HTTPStatus.OK, HTTPStatus.CONFLICT} for response in responses
    )

    record = await repo.fetch_guess_game(bundle.manifest.draw_id)
    assert record is not None
    plaintext = decrypt_game_state(
        record.state_ciphertext,
        master_key="m" * 40,
        draw_id=bundle.manifest.draw_id,
        iterations=1_000,
    )
    saved = GuessGameState.model_validate(json.loads(plaintext))
    turn = next(item for item in saved.turns if item.player_giver_id == "p_001")
    assert len(turn.guesses) <= 2


async def test_storage_failures_return_503_not_closed_or_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read and write outages return 503 and never look like a closed or empty game."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)

    async def read_failed(*args: object, **kwargs: object) -> None:
        raise ManifestStorageError("storage details")

    monkeypatch.setattr(repo, "fetch_guess_game", read_failed)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        read_response = await _join(client, bundle, "p_001")
    assert read_response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "temporarily" in read_response.json()["detail"].lower()

    monkeypatch.undo()
    state = GuessGameState(
        is_open=True,
        group_size=3,
        chances=3,
        group=1,
        turns=(GameTurn(player_giver_id="p_001", group=1, chances=3),),
    )
    await _seed_game(repo, bundle, state)

    async def write_failed(*args: object, **kwargs: object) -> bool:
        raise ManifestStorageError("storage details")

    monkeypatch.setattr(repo, "save_guess_game", write_failed)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
        assert joined.status_code == HTTPStatus.OK
        write_response = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_GUESS,
            data={"token": joined.json()["token"], "guessed_giver_id": "p_002"},
        )

    assert write_response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "storage details" not in write_response.text


async def test_invalid_stored_state_does_not_log_hint_text(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A malformed state failure returns and logs no decrypted hint text."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    private_hint = "private hint must stay hidden"
    ciphertext = encrypt_game_state(
        json.dumps({"turns": private_hint}),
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
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    with caplog.at_level(logging.ERROR, logger="backend.routes.guess_game"):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=API_HEADERS,
        ) as client:
            response = await _join(client, bundle, "p_001")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert private_hint not in response.text
    assert private_hint not in caplog.text


async def test_pairing_integrity_failure_returns_503_without_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified pairing failure is unavailable state, not an internal server error."""
    settings, repo, bundle, _ = await _setup_draw(tmp_path)
    state = GuessGameState(
        is_open=True,
        group=1,
        turns=(GameTurn(player_giver_id="p_001", group=1, chances=3),),
    )
    await _seed_game(repo, bundle, state)
    app = create_app(settings=settings, database=_database(repo), pbkdf2_iterations=1_000)

    def pairing_failed(*args: object, **kwargs: object) -> None:
        raise ZeroKnowledgeProofError("private pairing details")

    monkeypatch.setattr(
        "backend.services.guess_game.decrypt_verified_fallback_payload_sync",
        pairing_failed,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=API_HEADERS,
    ) as client:
        joined = await _join(client, bundle, "p_001")
        response = await client.post(
            API_PREFIX + ROUTE_GUESS_GAME_GUESS,
            data={"token": joined.json()["token"], "guessed_giver_id": "p_002"},
        )

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "private pairing details" not in response.text
