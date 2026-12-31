"""Service-level concurrency, caching and failure contract tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast

import pytest

from backend.database import ManifestRepository, ManifestStorageError
from backend.models.domain import (
    DrawManifest,
    EncryptedEntry,
    EncryptedGameRecord,
    GameTurn,
    GuessAttempt,
    GuessGameState,
    RecipientPayload,
)
from backend.security.guess_game import decrypt_game_state, encrypt_game_state
from backend.services.campaigns import decrypt_verified_fallback_payload_sync
from backend.services.guess_game import GuessGameService
from backend.services.guess_game_rules import GuessGameRuleError
from backend.tests.test_public_routes import _setup_draw


async def _seed_game(
    repository: ManifestRepository,
    draw_id: str,
    state: GuessGameState,
) -> None:
    """Save one encrypted state revision for service tests."""
    record = EncryptedGameRecord(
        draw_id=draw_id,
        revision=1,
        state_ciphertext=encrypt_game_state(
            state.model_dump_json(),
            master_key="m" * 40,
            draw_id=draw_id,
            iterations=1_000,
        ),
    )
    assert await repository.save_guess_game(record, expected_revision=None)


async def test_parallel_guesses_never_exceed_chances(tmp_path: Path) -> None:
    """Concurrent service calls cannot persist more guesses than the turn allows."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    await _seed_game(
        repository,
        bundle.manifest.draw_id,
        GuessGameState(
            is_open=True,
            group=1,
            chances=2,
            turns=(GameTurn(player_giver_id="p_001", group=1, chances=2),),
        ),
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    results = await asyncio.gather(
        *(
            service.guess(bundle.manifest, "p_001", guessed_id)
            for guessed_id in ("p_002", "p_003") * 6
        ),
        return_exceptions=True,
    )

    assert all(
        not isinstance(result, BaseException) or isinstance(result, GuessGameRuleError)
        for result in results
    )
    record = await repository.fetch_guess_game(bundle.manifest.draw_id)
    assert record is not None
    saved = GuessGameState.model_validate_json(
        decrypt_game_state(
            record.state_ciphertext,
            master_key="m" * 40,
            draw_id=bundle.manifest.draw_id,
            iterations=1_000,
        )
    )
    assert len(saved.turns[0].guesses) <= saved.turns[0].chances


async def test_guess_decrypts_only_the_guessed_lock_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checking one active wrong guess decrypts exactly one candidate lock."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    await _seed_game(
        repository,
        bundle.manifest.draw_id,
        GuessGameState(
            is_open=True,
            group=1,
            chances=3,
            turns=(GameTurn(player_giver_id="p_001", group=1, chances=3),),
        ),
    )
    original = decrypt_verified_fallback_payload_sync
    decrypted_ids: list[str] = []

    def counted_decrypt(
        manifest: DrawManifest,
        entry: EncryptedEntry,
        *,
        master_key: str,
        pbkdf2_iterations: int,
    ) -> RecipientPayload:
        decrypted_ids.append(entry.giver_id)
        return original(
            manifest,
            entry,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )

    monkeypatch.setattr(
        "backend.services.guess_game.decrypt_verified_fallback_payload_sync",
        counted_decrypt,
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    await service.guess(bundle.manifest, "p_001", "p_002")

    assert decrypted_ids == ["p_002"]


async def test_parallel_duplicate_guesses_decrypt_candidate_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent copies of one guess do not repeat candidate-lock decryption."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    await _seed_game(
        repository,
        bundle.manifest.draw_id,
        GuessGameState(
            is_open=True,
            group=1,
            chances=3,
            turns=(GameTurn(player_giver_id="p_001", group=1, chances=3),),
        ),
    )
    original = decrypt_verified_fallback_payload_sync
    decrypt_count = 0

    def counted_decrypt(
        manifest: DrawManifest,
        entry: EncryptedEntry,
        *,
        master_key: str,
        pbkdf2_iterations: int,
    ) -> RecipientPayload:
        nonlocal decrypt_count
        decrypt_count += 1
        return original(
            manifest,
            entry,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )

    monkeypatch.setattr(
        "backend.services.guess_game.decrypt_verified_fallback_payload_sync",
        counted_decrypt,
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    await asyncio.gather(
        *(service.guess(bundle.manifest, "p_001", "p_002") for _ in range(8)),
        return_exceptions=True,
    )

    assert decrypt_count == 1


async def test_view_caches_pairing_only_for_current_manifest_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Giftee resolution is reused only while the manifest pairing hash is unchanged."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    viewer_entry = next(entry for entry in bundle.manifest.entries if entry.giver_id == "p_001")
    giftee_payload = decrypt_verified_fallback_payload_sync(
        bundle.manifest,
        viewer_entry,
        master_key=settings.master_encryption_key.get_secret_value(),
        pbkdf2_iterations=1_000,
    )
    giftee_id = next(
        entry.giver_id
        for entry in bundle.manifest.entries
        if entry.giver_email == giftee_payload.email and entry.giver_name == giftee_payload.name
    )
    await _seed_game(
        repository,
        bundle.manifest.draw_id,
        GuessGameState(
            is_open=True,
            group=1,
            turns=(GameTurn(player_giver_id=giftee_id, group=1, chances=3),),
        ),
    )
    original = decrypt_verified_fallback_payload_sync
    decrypt_count = 0

    def counted_decrypt(
        manifest: DrawManifest,
        entry: EncryptedEntry,
        *,
        master_key: str,
        pbkdf2_iterations: int,
    ) -> RecipientPayload:
        nonlocal decrypt_count
        decrypt_count += 1
        return original(
            manifest,
            entry,
            master_key=master_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )

    monkeypatch.setattr(
        "backend.services.guess_game.decrypt_verified_fallback_payload_sync",
        counted_decrypt,
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    await service.view(bundle.manifest, "p_001")
    await service.view(bundle.manifest, "p_001")
    changed_manifest = bundle.manifest.model_copy(update={"manifest_hash": "f" * 64})
    await service.view(changed_manifest, "p_001")

    assert decrypt_count == 2


async def test_view_reuses_cached_state_for_unchanged_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated reads do not decrypt an unchanged state revision twice."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    await _seed_game(repository, bundle.manifest.draw_id, GuessGameState())
    original = decrypt_game_state
    decrypt_count = 0

    def counted_decrypt(
        ciphertext: str,
        *,
        master_key: str,
        draw_id: str,
        iterations: int,
    ) -> str:
        nonlocal decrypt_count
        decrypt_count += 1
        return original(
            ciphertext,
            master_key=master_key,
            draw_id=draw_id,
            iterations=iterations,
        )

    monkeypatch.setattr(
        "backend.services.guess_game.decrypt_game_state",
        counted_decrypt,
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    first = await service.view(bundle.manifest, "p_001")
    second = await service.view(bundle.manifest, "p_001")

    assert first == second
    assert decrypt_count == 1


async def test_organiser_view_bypasses_recent_cache_after_external_write(
    tmp_path: Path,
) -> None:
    """Live organiser refreshes observe a participant write inside the cache window."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    await _seed_game(repository, bundle.manifest.draw_id, GuessGameState())
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    assert (await service.organiser_view(bundle.manifest))["is_open"] is False
    updated = GuessGameState(is_open=True, group_size=2, chances=4)
    record = EncryptedGameRecord(
        draw_id=bundle.manifest.draw_id,
        revision=2,
        state_ciphertext=encrypt_game_state(
            updated.model_dump_json(),
            master_key="m" * 40,
            draw_id=bundle.manifest.draw_id,
            iterations=1_000,
        ),
    )
    assert await repository.save_guess_game(record, expected_revision=1)

    refreshed = await service.organiser_view(bundle.manifest)

    assert refreshed["is_open"] is True
    assert refreshed["group_size"] == 2
    assert refreshed["chances"] == 4


async def test_show_all_santas_refreshes_cached_state_before_reveal(tmp_path: Path) -> None:
    """Bulk reveal sees a newly exhausted earlier turn inside the cache window."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    player = bundle.manifest.entries[0]
    guessed = bundle.manifest.entries[1]
    await _seed_game(
        repository,
        bundle.manifest.draw_id,
        GuessGameState(
            is_open=True,
            group=1,
            chances=1,
            turns=(GameTurn(player_giver_id=player.giver_id, group=1, chances=1),),
        ),
    )
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )
    await service.organiser_view(bundle.manifest)

    exhausted = GuessGameState(
        is_open=True,
        group=2,
        chances=1,
        turns=(
            GameTurn(
                player_giver_id=player.giver_id,
                group=1,
                chances=1,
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
    record = EncryptedGameRecord(
        draw_id=bundle.manifest.draw_id,
        revision=2,
        state_ciphertext=encrypt_game_state(
            exhausted.model_dump_json(),
            master_key="m" * 40,
            draw_id=bundle.manifest.draw_id,
            iterations=1_000,
        ),
    )
    assert await repository.save_guess_game(record, expected_revision=1)

    view = await service.show_all_santas(bundle.manifest)
    turns = cast(list[dict[str, object]], view["turns"])

    assert turns[0]["shown_santa_name"] is not None


async def test_storage_failures_raise_instead_of_returning_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """State read and write failures remain explicit service errors."""
    settings, repository, bundle, _ = await _setup_draw(tmp_path)
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    async def read_failed(*args: object, **kwargs: object) -> EncryptedGameRecord | None:
        raise ManifestStorageError("read unavailable")

    monkeypatch.setattr(repository, "fetch_guess_game", read_failed)
    with pytest.raises(ManifestStorageError):
        await service.view(bundle.manifest, "p_001")

    monkeypatch.undo()
    service = GuessGameService(
        settings,
        repository=repository,
        pbkdf2_iterations=1_000,
    )

    async def write_failed(*args: object, **kwargs: object) -> bool:
        raise ManifestStorageError("write unavailable")

    monkeypatch.setattr(repository, "save_guess_game", write_failed)
    with pytest.raises(ManifestStorageError):
        await service.start(bundle.manifest)
