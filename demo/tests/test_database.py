"""Contract tests for the disposable encrypted in-memory database."""

from __future__ import annotations

import pytest

from backend.constants import AppEnv, ParticipantStatus, RecoveryKind, RecoveryState
from backend.database import ManifestOverwriteError
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from demo.database import DemoDatabaseDriver, DemoStagedDatabase
from demo.settings import build_demo_settings


def _manifest(draw_id: str) -> DrawManifest:
    """Build a five-entry draw manifest for encrypted-store tests."""
    entries = [
        EncryptedEntry(
            giver_id=f"p_{index:03d}",
            giver_name=f"Demo {index}",
            giver_email=f"johndoe{index}@example.com",
            user_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index:032x}",
                nonce_hex=f"{index:024x}",
                ciphertext_hex="aa" * 64,
            ),
            fallback_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index + 100:032x}",
                nonce_hex=f"{index + 100:024x}",
                ciphertext_hex="bb" * 64,
            ),
            pin_encrypted_blob=EncryptedBlob(
                salt_hex=f"{index + 200:032x}",
                nonce_hex=f"{index + 200:024x}",
                ciphertext_hex="cc" * 16,
            ),
            commitment_salt_hex=f"{index + 300:032x}",
            match_commitment_hash=f"{index:064x}",
        )
        for index in range(1, 6)
    ]
    created_at = "2026-12-01T10:00:00+00:00"
    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at=created_at,
        entries=entries,
    )
    return DrawManifest(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at=created_at,
        event_title="Secret Santa Demo 2026",
        budget_label="USD 25",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=ProofReport(
            participant_count=5,
            bijection_verified=True,
            zero_self_matches=True,
            zero_mutual_swaps=True,
            single_cycle_verified=True,
            cycle_length=5,
            user_pin_decrypt_verified=True,
            fallback_key_decrypt_verified=True,
            commitment_hashes_verified=True,
            verified_at=created_at,
        ),
        entries=entries,
        manifest_hash=manifest_hash,
    )


async def test_committed_data_is_encrypted_and_stale_writes_are_refused() -> None:
    """The demo uses authenticated envelopes and the same stale-write boundary as production."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoStagedDatabase(
        driver,
        InMemoryStagedRepository(
            driver.committed_store,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        ),
    )
    original = _manifest("draw-demo-001")

    await database.manifests.initialize_manifest(original)
    envelope = driver.committed_store.manifest_envelope
    assert envelope is not None
    assert original.draw_id not in envelope
    assert await driver.committed_store.read_committed_manifest() == original

    await database.manifests.record_reveal("p_001", "2026-12-01T11:00:00+00:00")
    await driver.committed_store.write_committed_manifest(_manifest("draw-demo-002"))
    with pytest.raises(ManifestOverwriteError):
        await database.manifests.flush()


async def test_disconnect_flushes_and_recovery_queue_is_single_use() -> None:
    """Shutdown commits staged status and the queue enforces claims, cooldown and token use."""
    settings = build_demo_settings(port=54321)
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=1_000)
    database = DemoStagedDatabase(
        driver,
        InMemoryStagedRepository(driver.committed_store, flush_interval_seconds=60),
    )
    manifest = _manifest("draw-demo-queue")

    await database.connect()
    try:
        await database.manifests.initialize_manifest(manifest)
        await database.manifests.record_reveal("p_002", "2026-12-01T11:00:00+00:00")
        assert await database.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
        assert not await database.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
        jobs = await database.recovery_queue.pending(manifest, retry_failed=False)
        assert len(jobs) == 1
        claim = await database.recovery_queue.claim(jobs[0], retry_failed=False)
        assert claim is not None
        assert await database.recovery_queue.claim(jobs[0], retry_failed=True) is None
        await database.recovery_queue.finish(
            claim,
            sent=True,
            token="one-time-token",
            pin_until=2**40,
        )
        assert await database.recovery_queue.consume(manifest, "one-time-token") == "p_001"
        assert await database.recovery_queue.consume(manifest, "one-time-token") is None
        summary = await database.recovery_queue.summary(manifest)
        assert summary.counts[RecoveryKind.PIN][RecoveryState.SENT] == 1
    finally:
        await database.disconnect()

    saved = await driver.committed_store.read_committed_manifest()
    assert saved is not None
    assert saved.entries[1].status is ParticipantStatus.REVEALED
    assert saved.entries[1].reveal_count == 1
