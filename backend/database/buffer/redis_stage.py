"""Stage changes in Redis (encrypted) so bursts become one committed write to the plugin."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from backend.constants import (
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    PBKDF2_ITERATIONS,
    REDIS_KEY_PREFIX,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    AppEnv,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
)
from backend.database.interface import LegacyCommittedManifestStore
from backend.models.domain import DrawManifest, ParticipantInput

logger = logging.getLogger(__name__)


class AsyncRedisClient(Protocol):
    """The subset of redis.asyncio.Redis the stage buffer uses."""

    async def get(self, key: str, /) -> str | None:
        """Read string value for key."""

    async def set(self, key: str, value: str, /) -> object:
        """Write string value for key."""

    async def delete(self, *keys: str) -> object:
        """Delete one or more keys."""

    async def rpush(self, key: str, *values: str) -> object:
        """Append one or more string values to list at key."""

    async def llen(self, key: str, /) -> int:
        """Return the length of the list at key."""

    async def ltrim(self, key: str, start: int, end: int, /) -> object:
        """Trim list to specified range."""

    async def aclose(self) -> None:
        """Close async Redis connection pool."""


class RedisStagedRepository(InMemoryStagedRepository):
    """Keeps an encrypted staged snapshot plus a change queue in Redis between commits.

    The snapshot already contains every queued change, so a commit writes the snapshot
    once and trims the queue; nothing is replayed.
    """

    def __init__(
        self,
        store: LegacyCommittedManifestStore,
        *,
        redis_url: str,
        environment: AppEnv,
        master_encryption_key: str,
        redis_client: AsyncRedisClient | None = None,
        max_retries: int = STORAGE_MAX_RETRIES,
        retry_base_delay: float = STORAGE_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Set up the encrypted Redis staging area and its client over the committed store."""
        super().__init__(
            store,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            flush_interval_seconds=flush_interval_seconds,
        )
        cleaned_url = redis_url.strip()
        if not cleaned_url:
            raise ValueError("REDIS_URL must not be empty for the Redis stage buffer.")
        self._codec = EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
        prefix = f"{REDIS_KEY_PREFIX}:{environment.value}"
        self._manifest_key = f"{prefix}:manifest"
        self._tx_queue_key = f"{prefix}:tx_queue"
        self._registrations_key = f"{prefix}:registrations"
        if redis_client is not None:
            self._redis: AsyncRedisClient = redis_client
        else:
            client: Any = Redis.from_url(
                cleaned_url,
                decode_responses=True,
                socket_connect_timeout=DATABASE_CONNECT_TIMEOUT_SECONDS,
                socket_timeout=DATABASE_CONNECT_TIMEOUT_SECONDS,
            )
            self._redis = client

    async def _read_snapshot(self) -> DrawManifest | None:
        """Return the verified staged draw from Redis, or None if none is staged."""
        raw_envelope = await self._redis.get(self._manifest_key)
        if not raw_envelope:
            return None
        manifest = await self._codec.open_manifest(str(raw_envelope))
        if not manifest.verify_integrity():
            raise ManifestImmutabilityError("Redis staged DrawManifest failed integrity check.")
        return manifest

    async def _staged_count(self) -> int | None:
        """Return how many changes are staged in Redis, or None if Redis cannot say."""
        try:
            return await self._redis.llen(self._tx_queue_key)
        except RedisError:
            logger.warning("Unable to read the Redis staged-change queue.", exc_info=True)
            return None

    async def _read_manifest(self) -> DrawManifest | None:
        """Prefer the staged Redis draw; else read the committed one and cache it."""
        try:
            staged = await self._read_snapshot()
            if staged is not None:
                return staged
        except RedisError:
            logger.warning("Redis read failed; falling back to the committed store.", exc_info=True)
        committed = await super()._read_manifest()
        if committed is not None:
            try:
                await self._redis.set(
                    self._manifest_key, await self._codec.seal_manifest(committed)
                )
            except RedisError:
                logger.warning("Unable to populate the Redis staged manifest.", exc_info=True)
        return committed

    async def _write_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Commit the draw to the store, then refresh the Redis copy."""
        await super()._write_manifest(
            manifest,
            expected_draw_id=expected_draw_id,
            expected_manifest_hash=expected_manifest_hash,
            allow_overwrite=allow_overwrite,
        )
        try:
            await self._redis.set(self._manifest_key, await self._codec.seal_manifest(manifest))
        except RedisError:
            logger.warning("Unable to refresh the Redis manifest after commit.", exc_info=True)

    async def _read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read signups from Redis, falling back to the committed store and caching them."""
        try:
            raw = await self._redis.get(self._registrations_key)
            if raw:
                return await self._codec.open_registrations(str(raw))
        except (RedisError, ManifestImmutabilityError):
            logger.warning(
                "Unable to read registrations from Redis; using the committed store.",
                exc_info=True,
            )
        participants, stored_open = await super()._read_registrations()
        if stored_open is not None:
            await self._cache_registrations(participants, registration_open=stored_open)
        return participants, stored_open

    async def _write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Commit signups to the store, then refresh the Redis copy."""
        await super()._write_registrations(participants, registration_open=registration_open)
        await self._cache_registrations(participants, registration_open=registration_open)

    async def _cache_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Store the sealed signups in Redis; a Redis failure is logged and ignored."""
        try:
            envelope = await self._codec.seal_registrations(
                participants, registration_open=registration_open
            )
            await self._redis.set(self._registrations_key, envelope)
        except RedisError:
            logger.warning("Unable to update Redis registrations cache.", exc_info=True)

    async def _load_into_cache_unlocked(self) -> DrawManifest | None:
        """Load the draw, then mark it dirty if changes are still staged in Redis."""
        manifest = await super()._load_into_cache_unlocked()
        # An unknown count keeps the committed copy just loaded; Redis staging is best-effort.
        if manifest is not None and await self._staged_count():
            self._dirty = True
        return manifest

    async def _stage_unlocked(self, updated: DrawManifest, change: dict[str, Any]) -> None:
        """Hold the change in memory and also save the snapshot and change in Redis."""
        await super()._stage_unlocked(updated, change)
        try:
            await self._redis.set(self._manifest_key, await self._codec.seal_manifest(updated))
            await self._redis.rpush(
                self._tx_queue_key, json.dumps(change, separators=(",", ":"), sort_keys=True)
            )
        except RedisError:
            logger.warning("Redis staging failed; keeping the change in memory.", exc_info=True)

    async def _clear_stage_unlocked(self) -> None:
        """Delete the staged snapshot and change queue from Redis."""
        try:
            await self._redis.delete(self._manifest_key, self._tx_queue_key)
        except RedisError:
            logger.warning("Unable to clear the Redis staging area.", exc_info=True)

    async def _flush_unlocked(self) -> bool:
        """Commit the staged draw, then drop the Redis changes it included."""
        staged = await self._staged_count()
        committed = await super()._flush_unlocked()
        # With an unknown count nothing is trimmed, so no unflushed change is ever dropped.
        if committed and staged:
            try:
                await self._redis.ltrim(self._tx_queue_key, staged, -1)
            except RedisError:
                logger.warning("Unable to trim committed Redis changes.", exc_info=True)
        return committed

    async def _publish_rotation(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        """Refuse if changes are staged, drop the cached draw, then write the rotation."""
        try:
            if await self._redis.llen(self._tx_queue_key):
                raise ManifestOverwriteError("Pending participant changes. Preview again.")
            await self._redis.delete(self._manifest_key)
        except RedisError as exc:
            raise ManifestStorageError("Unable to invalidate the pairing cache.") from exc
        await super()._publish_rotation(original, updated, selected)

    async def close(self) -> None:
        """Close the Redis client."""
        try:
            await self._redis.aclose()
        except RedisError:
            logger.warning("Error while closing Redis client.", exc_info=True)
