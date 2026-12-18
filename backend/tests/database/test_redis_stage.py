"""Stage-and-commit buffer: many staged changes become one committed write."""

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


async def _stage_three(repo: ManifestRepository) -> None:
    """Stage two reveals and one dispatch update."""
    await repo.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await repo.record_dispatch_status(
        "p_002", dispatched=True, updated_at_iso="2026-12-10T10:01:00+00:00"
    )
    await repo.record_reveal("p_003", "2026-12-10T10:02:00+00:00")


def _assert_three_committed(store: InMemoryCommittedStore) -> None:
    """Check the three staged changes are in the committed manifest."""
    assert store.manifest is not None
    by_id = {entry.giver_id: entry for entry in store.manifest.entries}
    assert by_id["p_001"].status == ParticipantStatus.REVEALED
    assert by_id["p_001"].reveal_count == 1
    assert by_id["p_002"].dispatched is True
    assert by_id["p_003"].reveal_count == 1


@pytest.mark.parametrize("use_redis", [False, True])
async def test_dispatch_and_receipt_stage_in_one_write(use_redis: bool) -> None:
    """Independent dispatch and receipt answers share one grouped commit."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient() if use_redis else None
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())
    writes = store.manifest_writes

    await repo.record_dispatch_status("p_002", dispatched=True, updated_at_iso="dispatch")
    await repo.record_receipt_status("p_002", received=False, updated_at_iso="receipt")

    assert store.manifest_writes == writes
    assert repo.is_dirty
    assert await repo.flush()
    assert store.manifest_writes == writes + 1
    assert store.manifest is not None
    assert store.manifest.entries[1].dispatched is True
    assert store.manifest.entries[1].received is False


@pytest.mark.parametrize("use_redis", [False, True])
async def test_three_staged_changes_commit_as_one_write(use_redis: bool) -> None:
    """Three staged changes reach the committed store as one write."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient() if use_redis else None
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())
    writes = store.manifest_writes

    await _stage_three(repo)

    assert store.manifest_writes == writes
    assert repo.is_dirty
    if redis is not None:
        assert len(redis.lists[TX_QUEUE_KEY]) == 3
    assert await repo.flush()
    assert store.manifest_writes == writes + 1
    assert not repo.is_dirty
    assert not await repo.flush()
    _assert_three_committed(store)
    if redis is not None:
        assert redis.lists[TX_QUEUE_KEY] == []


async def test_staged_changes_survive_restart_and_commit_once() -> None:
    """Changes staged in Redis outlive a restart and commit as one write."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient()
    first = make_staged_repository(store, redis_client=redis)
    await first.initialize_manifest(sample_manifest())
    writes = store.manifest_writes
    await _stage_three(first)

    restarted = make_staged_repository(store, redis_client=redis)
    staged = await restarted.fetch_manifest()
    assert staged is not None
    assert staged.entries[0].reveal_count == 1
    assert restarted.is_dirty
    assert await restarted.flush()
    assert store.manifest_writes == writes + 1
    _assert_three_committed(store)
    assert redis.lists[TX_QUEUE_KEY] == []


async def test_redis_holds_only_ciphertext() -> None:
    """Redis keys and lists hold no readable names or emails."""
    redis = InMemoryAsyncRedisClient()
    repo = make_staged_repository(InMemoryCommittedStore(), redis_client=redis)
    await repo.add_registration(
        name="John Doe", email="johndoe@example.com", address="1 Test Street"
    )
    await repo.initialize_manifest(sample_manifest())
    await _stage_three(repo)
    stored = " ".join([*redis.kv.values(), *(" ".join(v) for v in redis.lists.values())])
    for secret in ("Participant 1", "user1@example.com", "John Doe", "johndoe@example.com"):
        assert secret not in stored


async def test_unknown_staged_count_commits_but_trims_nothing() -> None:
    """If the staged count cannot be read, the flush commits but trims nothing."""
    store = InMemoryCommittedStore()
    redis = InMemoryAsyncRedisClient()
    repo = make_staged_repository(store, redis_client=redis)
    await repo.initialize_manifest(sample_manifest())
    await _stage_three(repo)

    async def broken_llen(key: str) -> int:
        """Fail the way an unreachable Redis would."""
        raise RedisError("unavailable")

    redis.llen = broken_llen  # type: ignore[method-assign]
    assert await repo.flush()
    _assert_three_committed(store)
    assert len(redis.lists[TX_QUEUE_KEY]) == 3


async def test_close_releases_redis_client() -> None:
    """Stopping background sync commits staged changes and closes Redis."""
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
