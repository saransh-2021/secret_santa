"""TDD tests for Redis transaction buffer and batched SQL/NoSQL/Gist poller."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from redis.exceptions import RedisError

from backend.constants import AppEnv, ParticipantStatus, StorageBackend
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from backend.repositories.exceptions import ManifestStorageError
from backend.repositories.gist_store import GitHubGistRepository, build_manifest_repository
from backend.repositories.mutations import apply_dispatch_status_mutation
from backend.repositories.redis_buffer import RedisBufferedRepository
from backend.settings import AppSettings
from backend.tests.conftest import MockGistBackend


class InMemoryAsyncRedisClient:
    """In-memory async Redis double supporting get, set, delete, rpush, lrange, ltrim, aclose."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.closed = False

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str) -> bool:
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                deleted += 1
            if k in self.lists:
                del self.lists[k]
                deleted += 1
        return deleted

    async def rpush(self, key: str, *values: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.extend(values)
        return len(bucket)

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        bucket = self.lists.get(key, [])
        if not bucket:
            return []
        if end == -1:
            return list(bucket[start:])
        return list(bucket[start : end + 1])

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        bucket = self.lists.get(key, [])
        if not bucket:
            return True
        if start > len(bucket) or (end != -1 and start > end):
            self.lists[key] = []
        elif end == -1:
            self.lists[key] = bucket[start:]
        else:
            self.lists[key] = bucket[start : end + 1]
        return True

    async def aclose(self) -> None:
        self.closed = True


def _sample_manifest(draw_id: str = "draw-redis-001", count: int = 5) -> DrawManifest:
    entries: list[EncryptedEntry] = []
    for idx in range(count):
        gid = f"p_{idx + 1:03d}"
        entries.append(
            EncryptedEntry(
                giver_id=gid,
                giver_name=f"Participant {idx + 1}",
                giver_email=f"user{idx + 1}@example.com",
                user_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 1:032x}",
                    nonce_hex=f"{idx + 1:024x}",
                    ciphertext_hex="aa" * 64,
                ),
                fallback_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 101:032x}",
                    nonce_hex=f"{idx + 101:024x}",
                    ciphertext_hex="bb" * 64,
                ),
                pin_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 401:032x}",
                    nonce_hex=f"{idx + 401:024x}",
                    ciphertext_hex="cc" * 16,
                ),
                commitment_salt_hex=f"{idx + 201:032x}",
                match_commitment_hash=f"{idx + 301:064x}",
            )
        )
    proof = ProofReport(
        participant_count=count,
        bijection_verified=True,
        zero_self_matches=True,
        zero_mutual_swaps=True,
        single_cycle_verified=True,
        cycle_length=count,
        user_pin_decrypt_verified=True,
        fallback_key_decrypt_verified=True,
        commitment_hashes_verified=True,
        verified_at="2026-12-01T10:00:00+00:00",
    )
    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        entries=entries,
    )
    return DrawManifest(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        event_title="Secret Santa 2026",
        budget_label="Rs 500/-",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=proof,
        entries=entries,
        manifest_hash=manifest_hash,
    )


@pytest.mark.parametrize("answer", [False, True])
def test_confirmed_email_noop_copies_only_the_returned_entry(answer: bool) -> None:
    manifest = _sample_manifest()
    original = manifest.entries[0]
    original.dispatched = True
    with patch.object(DrawManifest, "model_copy", side_effect=AssertionError("copied draw")):
        result, entry = apply_dispatch_status_mutation(
            manifest,
            original.giver_id,
            dispatched=answer,
            updated_at_iso="later",
            email_draw_id=manifest.draw_id,
        )
    assert result is manifest
    assert entry == original
    assert entry is not original


async def test_redis_buffer_queues_transactions_and_flushes_single_batch() -> None:
    """Verify rapid reveals queue in Redis with 0 primary DB writes until poll/flush runs."""
    gist_sim = MockGistBackend()
    master_key = "m" * 40
    primary_repo = gist_sim.make_repo(master_key=master_key, pbkdf2_iterations=1_000)
    fake_redis = InMemoryAsyncRedisClient()

    buffered_repo = RedisBufferedRepository(
        primary=primary_repo,
        redis_url="redis://localhost:6379/0",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        redis_client=fake_redis,
        pbkdf2_iterations=1_000,
    )

    manifest = _sample_manifest()
    await buffered_repo.initialize_manifest(manifest)
    # 1 initial write to primary store during initialize_manifest
    assert gist_sim.patch_calls == 1

    # Verify Redis cache stores encrypted envelope (zero plaintext names/emails)
    cached_envelope = fake_redis.kv["secret_santa:test:manifest"]
    assert "Participant 1" not in cached_envelope
    assert '"ciphertext_hex"' in cached_envelope

    # Perform 4 rapid reveals + 2 dispatch answers -> buffered in Redis tx_queue with 0 Gist PATCHes
    await buffered_repo.record_reveal("p_001", "2026-12-12T10:01:00+00:00")
    await buffered_repo.record_reveal("p_002", "2026-12-12T10:02:00+00:00")
    await buffered_repo.record_reveal("p_003", "2026-12-12T10:03:00+00:00")
    await buffered_repo.record_reveal("p_001", "2026-12-12T10:04:00+00:00")
    await buffered_repo.record_dispatch_status(
        "p_001",
        dispatched=True,
        updated_at_iso="2026-12-12T10:05:00+00:00",
    )
    await buffered_repo.record_dispatch_status(
        "p_002",
        dispatched=False,
        updated_at_iso="2026-12-12T10:06:00+00:00",
        email_draw_id=manifest.draw_id,
    )
    protected = await buffered_repo.record_dispatch_status(
        "p_001", dispatched=False, updated_at_iso="later", email_draw_id=manifest.draw_id
    )
    assert protected.dispatched is True
    with pytest.raises(ManifestStorageError):
        await buffered_repo.record_dispatch_status(
            "p_002", dispatched=True, updated_at_iso="later", email_draw_id="previous-draw"
        )

    assert gist_sim.patch_calls == 1
    assert len(fake_redis.lists["secret_santa:test:tx_queue"]) == 6
    assert buffered_repo.is_dirty is True

    # Simulate another worker reading from Redis buffer before primary DB flush
    worker2_repo = RedisBufferedRepository(
        primary=gist_sim.make_repo(master_key=master_key, pbkdf2_iterations=1_000),
        redis_url="redis://localhost:6379/0",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        redis_client=fake_redis,
        pbkdf2_iterations=1_000,
    )
    live_state = await worker2_repo.fetch_manifest()
    assert live_state is not None
    assert live_state.entries[0].status == ParticipantStatus.REVEALED
    assert live_state.entries[0].reveal_count == 2
    assert live_state.entries[0].dispatched is True
    assert live_state.entries[1].status == ParticipantStatus.REVEALED
    assert live_state.entries[1].dispatched is False
    assert live_state.entries[2].status == ParticipantStatus.REVEALED
    assert live_state.entries[2].dispatched is None

    # Flush drains the Redis tx_queue and writes to the primary DB in 1 single PATCH call
    flushed = await buffered_repo.flush()
    assert flushed is True
    assert gist_sim.patch_calls == 2
    assert fake_redis.lists.get("secret_santa:test:tx_queue", []) == []
    assert buffered_repo.is_dirty is False

    # Verify primary DB has all 6 transactions persisted
    direct_loaded = await gist_sim.make_repo(
        master_key=master_key, pbkdf2_iterations=1_000
    ).fetch_manifest()
    assert direct_loaded is not None
    assert direct_loaded.entries[0].reveal_count == 2
    assert direct_loaded.entries[0].dispatched is True
    assert direct_loaded.entries[1].status == ParticipantStatus.REVEALED
    assert direct_loaded.entries[1].dispatched is False
    assert direct_loaded.entries[2].status == ParticipantStatus.REVEALED

    with pytest.raises(ManifestStorageError):
        await buffered_repo.mark_dispatch_requested(
            draw_id="previous-draw", giver_ids=("p_001",), arrival_date_label="Dec 22nd"
        )
    await buffered_repo.mark_dispatch_requested(
        draw_id=manifest.draw_id, giver_ids=("p_002",), arrival_date_label="Dec 22nd"
    )
    for store in (worker2_repo, primary_repo):
        refreshed = await store.refresh_if_clean()
        assert refreshed is not None
        assert refreshed.entries[0].dispatch_request is None
        assert refreshed.entries[1].dispatch_request is not None
        assert refreshed.entries[1].dispatched is False

    await buffered_repo.stop_background_sync()
    assert fake_redis.closed is True


async def test_build_manifest_repository_wraps_with_redis_buffer_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify build_manifest_repository wraps primary store in RedisBufferedRepository."""
    _ = monkeypatch
    settings = AppSettings(
        app_env=AppEnv.TEST,
        storage_backend=StorageBackend.GIST,
        github_gist_id_test="gist_123",
        redis_url=SecretStr("redis://localhost:6379/0"),
        master_encryption_key=SecretStr("m" * 40),
    )
    repo = build_manifest_repository(settings)
    assert isinstance(repo, RedisBufferedRepository)
    await repo.close()


async def test_redis_buffer_close_guarantees_primary_cleanup_on_error_or_cancel() -> None:
    """Verify primary.close() runs in finally even if redis.aclose() raises or cancels."""
    gist_sim = MockGistBackend()
    master_key = "m" * 40

    primary_closed = 0

    class TrackingPrimary(GitHubGistRepository):
        async def close(self) -> None:
            nonlocal primary_closed
            primary_closed += 1

    class FailingCloseRedis(InMemoryAsyncRedisClient):
        def __init__(self, *, cancel: bool = False) -> None:
            super().__init__()
            self._cancel = cancel

        async def aclose(self) -> None:
            if self._cancel:
                raise asyncio.CancelledError
            msg = "Redis socket reset during close"
            raise RedisError(msg)

    primary_1 = TrackingPrimary(
        gist_id=gist_sim.gist_id,
        github_token="ghp_mock",
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )
    buffered_err = RedisBufferedRepository(
        primary=primary_1,
        redis_url="redis://localhost:6379/0",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        redis_client=FailingCloseRedis(cancel=False),
        pbkdf2_iterations=1_000,
    )
    await buffered_err.close()
    assert primary_closed == 1

    primary_2 = TrackingPrimary(
        gist_id=gist_sim.gist_id,
        github_token="ghp_mock",
        master_encryption_key=master_key,
        pbkdf2_iterations=1_000,
    )
    buffered_cancel = RedisBufferedRepository(
        primary=primary_2,
        redis_url="redis://localhost:6379/0",
        environment=AppEnv.TEST,
        master_encryption_key=master_key,
        redis_client=FailingCloseRedis(cancel=True),
        pbkdf2_iterations=1_000,
    )
    with pytest.raises(asyncio.CancelledError):
        await buffered_cancel.close()
    assert primary_closed == 2
