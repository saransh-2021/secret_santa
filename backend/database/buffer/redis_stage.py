"""Encrypted Redis cache over directly committed relational rows."""

from __future__ import annotations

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
    AppEnv,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    ManifestImmutabilityError,
)
from backend.database.interface import CommittedManifestStore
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

    async def aclose(self) -> None:
        """Close async Redis connection pool."""


class RedisStagedRepository(InMemoryStagedRepository):
    """Cache verified draw and registration snapshots in Redis after durable writes."""

    def __init__(
        self,
        store: CommittedManifestStore,
        *,
        redis_url: str,
        environment: AppEnv,
        master_encryption_key: str,
        redis_client: AsyncRedisClient | None = None,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Set up the encrypted Redis staging area and its client over the committed store."""
        super().__init__(store, flush_interval_seconds=flush_interval_seconds)
        cleaned_url = redis_url.strip()
        if not cleaned_url:
            raise ValueError("REDIS_URL must not be empty for the Redis stage buffer.")
        self._codec = EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
        prefix = f"{REDIS_KEY_PREFIX}:{environment.value}"
        self._manifest_key = f"{prefix}:manifest"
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

    async def _clear_stage_unlocked(self) -> None:
        """Invalidate the cached draw after a focused durable write."""
        try:
            await self._redis.delete(self._manifest_key)
        except RedisError:
            logger.warning("Unable to clear the Redis draw cache.", exc_info=True)

    async def close(self) -> None:
        """Close the Redis client."""
        try:
            await self._redis.aclose()
        except RedisError:
            logger.warning("Error while closing Redis client.", exc_info=True)
