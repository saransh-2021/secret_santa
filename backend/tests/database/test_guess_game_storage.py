"""Provider-neutral contract for encrypted guess-game state storage."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from backend.database import DatabaseDriver, RelationalDatabase
from backend.models.domain import EncryptedGameRecord
from backend.security.crypto import CryptoDecryptionError
from backend.security.guess_game import decrypt_game_state, encrypt_game_state
from backend.tests.fakes import (
    TEST_MASTER_KEY,
    TEST_PBKDF2_ITERATIONS,
    make_relational_repository,
    sample_manifest,
)


def _make_plugin(driver: DatabaseDriver) -> RelationalDatabase:
    """Build a direct relational database over the current provider."""
    return RelationalDatabase(driver, make_relational_repository(driver.committed_store))


def _record(
    draw_id: str, *, revision: int = 1, plaintext: str = "johndoe-state"
) -> EncryptedGameRecord:
    """Build one encrypted guess-game record for one draw."""
    ciphertext = encrypt_game_state(
        plaintext,
        master_key=TEST_MASTER_KEY,
        draw_id=draw_id,
        iterations=TEST_PBKDF2_ITERATIONS,
    )
    return EncryptedGameRecord(
        draw_id=draw_id,
        revision=revision,
        state_ciphertext=ciphertext,
    )


@pytest.mark.parametrize("revision", [0, -1])
async def test_guess_game_record_rejects_revision_below_one(revision: int) -> None:
    """A guess-game record cannot claim a revision before the first saved row."""
    with pytest.raises(ValidationError):
        EncryptedGameRecord(
            draw_id="johndoe-draw", revision=revision, state_ciphertext="ciphertext"
        )


async def test_guess_game_absent_row_reads_none(driver: DatabaseDriver) -> None:
    """An initialized draw has no guess-game row until a save succeeds."""
    manifest = sample_manifest("johndoe-draw")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)

    assert await driver.committed_store.read_guess_game(manifest.draw_id) is None
    assert await plugin.manifests.fetch_guess_game(manifest.draw_id) is None


async def test_guess_game_insert_then_read_round_trips(driver: DatabaseDriver) -> None:
    """An insert-only save reads back the exact encrypted record."""
    manifest = sample_manifest("johndoe-draw")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)
    record = _record(manifest.draw_id)

    assert await plugin.manifests.save_guess_game(record, expected_revision=None)
    assert await plugin.manifests.fetch_guess_game(manifest.draw_id) == record


async def test_guess_game_second_insert_returns_false_and_keeps_first(
    driver: DatabaseDriver,
) -> None:
    """Insert-only writes preserve the first row instead of overwriting it."""
    manifest = sample_manifest("johndoe-draw")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)
    first = _record(manifest.draw_id, plaintext="johndoe-first")
    replacement = _record(manifest.draw_id, plaintext="johndoe-replacement")

    assert await plugin.manifests.save_guess_game(first, expected_revision=None)
    assert not await plugin.manifests.save_guess_game(replacement, expected_revision=None)
    assert await plugin.manifests.fetch_guess_game(manifest.draw_id) == first


async def test_guess_game_update_with_correct_revision_succeeds(driver: DatabaseDriver) -> None:
    """A CAS update succeeds once and advances the stored revision."""
    manifest = sample_manifest("johndoe-draw")
    await _make_plugin(driver).manifests.initialize_manifest(manifest)
    first = _record(manifest.draw_id, revision=1)

    assert await driver.committed_store.write_guess_game(first, expected_revision=None)
    updated = _record(manifest.draw_id, revision=2, plaintext="johndoe-updated")
    assert await driver.committed_store.write_guess_game(updated, expected_revision=1)
    assert await driver.committed_store.read_guess_game(manifest.draw_id) == updated


async def test_guess_game_stale_revision_keeps_stored_value(driver: DatabaseDriver) -> None:
    """A stale CAS update fails without replacing the stored ciphertext."""
    manifest = sample_manifest("johndoe-draw")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)
    first = _record(manifest.draw_id, revision=1)
    await plugin.manifests.save_guess_game(first, expected_revision=None)
    stale = _record(manifest.draw_id, revision=2, plaintext="johndoe-stale")

    assert not await plugin.manifests.save_guess_game(stale, expected_revision=0)
    assert await plugin.manifests.fetch_guess_game(manifest.draw_id) == first


async def test_guess_game_concurrent_updates_have_exactly_one_winner(
    driver: DatabaseDriver,
) -> None:
    """Two equal-version CAS writes allow exactly one concurrent update."""
    manifest = sample_manifest("johndoe-draw")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)
    first = _record(manifest.draw_id, revision=1)
    assert await plugin.manifests.save_guess_game(first, expected_revision=None)

    first_update = _record(manifest.draw_id, revision=2, plaintext="johndoe-first-update")
    second_update = _record(manifest.draw_id, revision=2, plaintext="johndoe-second-update")
    results = await asyncio.gather(
        plugin.manifests.save_guess_game(first_update, expected_revision=1),
        plugin.manifests.save_guess_game(second_update, expected_revision=1),
    )

    assert sum(results) == 1
    stored = await plugin.manifests.fetch_guess_game(manifest.draw_id)
    assert stored in (first_update, second_update)


async def test_guess_game_write_rejects_unknown_or_inactive_draw(driver: DatabaseDriver) -> None:
    """A guess-game row can be written only for the current active draw."""
    manifest = sample_manifest("johndoe-active")
    plugin = _make_plugin(driver)
    await plugin.manifests.initialize_manifest(manifest)

    unknown = _record("johndoe-unknown")
    inactive = _record("johndoe-inactive")
    assert not await driver.committed_store.write_guess_game(unknown, expected_revision=None)
    assert not await plugin.manifests.save_guess_game(inactive, expected_revision=None)


async def test_guess_game_old_row_hidden_after_forced_new_draw(driver: DatabaseDriver) -> None:
    """A forced reinitialize leaves the old draw row unreachable under the new draw id."""
    plugin = _make_plugin(driver)
    old = sample_manifest("johndoe-old-draw")
    await plugin.manifests.initialize_manifest(old)
    old_record = _record(old.draw_id)
    assert await plugin.manifests.save_guess_game(old_record, expected_revision=None)

    new = sample_manifest("johndoe-new-draw")
    await plugin.manifests.initialize_manifest(new, force_reinitialize=True)

    assert await driver.committed_store.read_guess_game(old.draw_id) is None
    assert await plugin.manifests.fetch_guess_game(old.draw_id) is None
    assert await plugin.manifests.fetch_guess_game(new.draw_id) is None


async def test_guess_game_encryption_round_trip() -> None:
    """Guess-game plaintext decrypts only with the matching key, draw and KDF settings."""
    plaintext = "johndoe-current-game-state"
    ciphertext = encrypt_game_state(
        plaintext,
        master_key=TEST_MASTER_KEY,
        draw_id="johndoe-draw",
        iterations=TEST_PBKDF2_ITERATIONS,
    )

    assert (
        decrypt_game_state(
            ciphertext,
            master_key=TEST_MASTER_KEY,
            draw_id="johndoe-draw",
            iterations=TEST_PBKDF2_ITERATIONS,
        )
        == plaintext
    )


async def test_guess_game_ciphertext_hides_plaintext_and_rejects_wrong_context() -> None:
    """Ciphertext does not reveal plaintext and rejects wrong draw, key or tampering."""
    plaintext = "johndoe-secret-state"
    ciphertext = encrypt_game_state(
        plaintext,
        master_key=TEST_MASTER_KEY,
        draw_id="johndoe-draw",
        iterations=TEST_PBKDF2_ITERATIONS,
    )

    assert plaintext not in ciphertext
    with pytest.raises(CryptoDecryptionError):
        decrypt_game_state(
            ciphertext,
            master_key=TEST_MASTER_KEY,
            draw_id="johndoe-other-draw",
            iterations=TEST_PBKDF2_ITERATIONS,
        )
    with pytest.raises(CryptoDecryptionError):
        decrypt_game_state(
            ciphertext,
            master_key="johndoe-wrong-key",
            draw_id="johndoe-draw",
            iterations=TEST_PBKDF2_ITERATIONS,
        )

    # A middle character: trailing base64 bits can decode to the same bytes.
    middle = len(ciphertext) // 2
    replacement = "A" if ciphertext[middle] != "A" else "B"
    tampered = ciphertext[:middle] + replacement + ciphertext[middle + 1 :]
    with pytest.raises(CryptoDecryptionError):
        decrypt_game_state(
            tampered,
            master_key=TEST_MASTER_KEY,
            draw_id="johndoe-draw",
            iterations=TEST_PBKDF2_ITERATIONS,
        )
