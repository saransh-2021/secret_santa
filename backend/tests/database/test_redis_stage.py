"""Redis is an encrypted cache over direct relational writes, never the commit path."""

from __future__ import annotations

import pytest
from redis.exceptions import RedisError

from backend.constants import REDIS_KEY_PREFIX, AppEnv, ParticipantStatus
from backend.database import ManifestRepository
from backend.tests.fakes import (
    InMemoryAsyncRedisClient,
    InMemoryCommittedStore,
    make_staged_repository,
    sample_manifest,
)

TX_QUEUE_KEY = f"{REDIS_KEY_PREFIX}:{AppEnv.TEST.value}:tx_queue"


async def _write_three(repo: ManifestRepository) -> None:
    """Persist two reveals and one dispatch update directly."""
    await repo.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await repo.record_dispatch_status(
        "p_002", dispatched=True, updated_at_iso="2026-12-10T10:01:00+00:00"
    )
    await repo.record_reveal("p_003", "2026-12-10T10:02:00+00:00")


def _assert_three_committed(store: InMemoryCommittedStore) -> None:
    """Check the three focused changes are in the committed draw."""
    assert store.manifest is not None
    by_id = {entry.giver_id: entry for entry in store.manifest.entries}
    assert by_id["p_001"].status == ParticipantStatus.REVEALED
    assert by_id["p_001"].reveal_count == 1
    assert by_id["p_002"].dispatched is True
    assert by_id["p_003"].reveal_count == 1


@pytest.mark.parametrize("use_redis", [False, True])
async def test_three_changes_commit_directly_without_dirty_state(use_redis: bool) -> None:
    """Three focused changes are durable without a whole-manifest flush."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient() if use_redis else None
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())

    await _write_three(repo)

    assert not repo.is_dirty
    assert not await repo.flush()
    _assert_three_committed(store)
    if redis is not None:
        assert not redis.lists.get(TX_QUEUE_KEY)


async def test_direct_changes_survive_repository_restart() -> None:
    """The relational store, not Redis staging, survives a process restart."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient()
    first = make_staged_repository(store, redis_client=redis)
    await first.initialize_manifest(sample_manifest())
    await _write_three(first)

    restarted = make_staged_repository(store, redis_client=redis)
    loaded = await restarted.fetch_manifest()
    assert loaded is not None
    assert loaded.entries[0].reveal_count == 1
    assert not restarted.is_dirty
    assert not await restarted.flush()
    _assert_three_committed(store)
    assert not redis.lists.get(TX_QUEUE_KEY)


async def test_redis_holds_only_ciphertext() -> None:
    """Redis keys and lists hold no readable names or emails."""
    redis = InMemoryAsyncRedisClient()
    repo = make_staged_repository(InMemoryCommittedStore(), redis_client=redis)
    await repo.add_registration(
        name="John Doe", email="johndoe@example.com", address="1 Test Street"
    )
    await repo.initialize_manifest(sample_manifest())
    await _write_three(repo)
    stored = " ".join([*redis.kv.values(), *(" ".join(v) for v in redis.lists.values())])
    for secret in ("Participant 1", "user1@example.com", "John Doe", "johndoe@example.com"):
        assert secret not in stored


async def test_unknown_cache_count_does_not_block_direct_write() -> None:
    """A Redis read failure does not stop a committed relational reveal."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient()
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())

    async def broken_llen(key: str) -> int:
        """Fail the way an unreachable Redis would."""
        raise RedisError("unavailable")

    redis.llen = broken_llen  # type: ignore[method-assign]
    await repo.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    assert not repo.is_dirty
    assert store.manifest is not None
    assert store.manifest.entries[0].reveal_count == 1


async def test_close_releases_redis_client() -> None:
    """Stopping background sync closes Redis after direct writes are complete."""
    redis = InMemoryAsyncRedisClient()
    store = InMemoryCommittedStore()
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())
    await repo.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await repo.start_background_sync()
    await repo.stop_background_sync()
    assert redis.closed
    assert store.manifest is not None
    assert store.manifest.entries[0].reveal_count == 1
