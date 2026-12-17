"""Async Redis transaction buffer and batched write-behind poller for SQL/NoSQL/Gist stores."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from backend.constants import (
    HTTP_CONNECT_TIMEOUT,
    PBKDF2_ITERATIONS,
    REDIS_KEY_PREFIX,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    AppEnv,
    BufferTxOp,
)
from backend.database.mutations import (
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reset_status_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.models.domain import DrawManifest, EncryptedEntry, ParticipantInput
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
)
from backend.security.crypto import (
    CryptoDecryptionError,
    decrypt_manifest_envelope,
    decrypt_registrations_state_envelope,
    encrypt_manifest_envelope,
    encrypt_registrations_envelope,
)

logger = logging.getLogger(__name__)


class AsyncRedisClientProtocol(Protocol):
    """Typed protocol for an async Redis client."""

    async def get(self, key: str, /) -> str | None:
        """Read string value for key."""

    async def set(self, key: str, value: str, /) -> object:
        """Write string value for key."""

    async def delete(self, *keys: str) -> object:
        """Delete one or more keys."""

    async def rpush(self, key: str, *values: str) -> object:
        """Append one or more string values to list at key."""

    async def lrange(self, key: str, start: int, end: int, /) -> list[str]:
        """Return slice of list elements from start to end."""

    async def ltrim(self, key: str, start: int, end: int, /) -> object:
        """Trim list to specified range."""

    async def aclose(self) -> None:
        """Close async Redis connection pool."""


class RedisBufferedRepository(BaseManifestRepository):
    """Buffers SQL/NoSQL/Gist transactions in Redis and flushes batched updates via poller."""

    def __init__(
        self,
        *,
        primary: BaseManifestRepository,
        redis_url: str,
        environment: AppEnv,
        master_encryption_key: str,
        redis_client: AsyncRedisClientProtocol | None = None,
        max_retries: int = STORAGE_MAX_RETRIES,
        retry_base_delay: float = STORAGE_RETRY_BASE_DELAY_SECONDS,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        super().__init__(
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            flush_interval_seconds=flush_interval_seconds,
        )
        cleaned_url = redis_url.strip()
        if not cleaned_url:
            msg = "REDIS_URL must not be empty when constructing RedisBufferedRepository."
            raise ValueError(msg)
        if not master_encryption_key:
            msg = "MASTER_ENCRYPTION_KEY must not be empty for Redis envelope encryption."
            raise ValueError(msg)

        self._primary = primary
        self._environment = environment
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations
        self._manifest_key = f"{REDIS_KEY_PREFIX}:{environment.value}:manifest"
        self._tx_queue_key = f"{REDIS_KEY_PREFIX}:{environment.value}:tx_queue"
        self._registrations_key = f"{REDIS_KEY_PREFIX}:{environment.value}:registrations"

        if redis_client is not None:
            self._redis: AsyncRedisClientProtocol = redis_client
        else:
            client: Any = Redis.from_url(
                cleaned_url,
                decode_responses=True,
                socket_connect_timeout=HTTP_CONNECT_TIMEOUT,
                socket_timeout=HTTP_CONNECT_TIMEOUT,
            )
            self._redis = client

    async def _encrypt_to_redis_unlocked(self, manifest: DrawManifest) -> None:
        envelope = await asyncio.to_thread(
            encrypt_manifest_envelope,
            manifest,
            self._master_encryption_key,
            iterations=self._pbkdf2_iterations,
        )
        await self._redis.set(self._manifest_key, envelope)

    async def _decrypt_from_redis_unlocked(self) -> DrawManifest | None:
        raw_envelope = await self._redis.get(self._manifest_key)
        if not raw_envelope:
            return None
        try:
            manifest = await asyncio.to_thread(
                decrypt_manifest_envelope,
                str(raw_envelope),
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
        except CryptoDecryptionError as exc:
            msg = "Redis-cached manifest envelope failed authenticated decryption."
            raise ManifestImmutabilityError(msg) from exc
        if not manifest.verify_integrity():
            msg = "Redis-cached DrawManifest failed cryptographic integrity check."
            raise ManifestImmutabilityError(msg)
        return manifest

    async def _read_raw_manifest(self) -> DrawManifest | None:
        try:
            cached = await self._decrypt_from_redis_unlocked()
            if cached is not None:
                return cached
        except RedisError as exc:
            logger.warning(
                "Redis read failed (%s); falling back to primary store.",
                type(exc).__name__,
                exc_info=True,
            )

        primary_manifest = await self._primary._read_raw_manifest()
        if primary_manifest is not None:
            try:
                await self._encrypt_to_redis_unlocked(primary_manifest)
            except RedisError:
                logger.warning(
                    "Unable to populate Redis cache from primary store.",
                    exc_info=True,
                )
        return primary_manifest

    async def _write_raw_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        await self._primary._write_raw_manifest(
            manifest,
            expected_draw_id=expected_draw_id,
            expected_manifest_hash=expected_manifest_hash,
            allow_overwrite=allow_overwrite,
        )
        try:
            await self._encrypt_to_redis_unlocked(manifest)
        except RedisError:
            logger.warning(
                "Unable to update Redis manifest cache after primary write.",
                exc_info=True,
            )

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        try:
            raw_reg = await self._redis.get(self._registrations_key)
            if raw_reg:
                participants, is_open = await asyncio.to_thread(
                    decrypt_registrations_state_envelope,
                    str(raw_reg),
                    self._master_encryption_key,
                    iterations=self._pbkdf2_iterations,
                )
                self._registration_open = is_open
                self._primary._registration_open = is_open
                return participants
        except (RedisError, CryptoDecryptionError):
            logger.warning(
                "Unable to read registrations from Redis; falling back to primary.",
                exc_info=True,
            )

        items = await self._primary._read_raw_registrations()
        self._registration_open = self._primary._registration_open
        if items or not self._registration_open:
            try:
                env = await asyncio.to_thread(
                    encrypt_registrations_envelope,
                    items,
                    self._master_encryption_key,
                    registration_open=self._registration_open,
                    iterations=self._pbkdf2_iterations,
                )
                await self._redis.set(self._registrations_key, env)
            except RedisError:
                logger.warning("Unable to populate Redis registrations cache.", exc_info=True)
        return items

    async def _write_raw_registrations(self, participants: Sequence[ParticipantInput]) -> None:
        self._primary._registration_open = self._registration_open
        await self._primary._write_raw_registrations(participants)
        try:
            env = await asyncio.to_thread(
                encrypt_registrations_envelope,
                participants,
                self._master_encryption_key,
                registration_open=self._registration_open,
                iterations=self._pbkdf2_iterations,
            )
            await self._redis.set(self._registrations_key, env)
        except RedisError:
            logger.warning(
                "Unable to update Redis registrations cache after primary write.",
                exc_info=True,
            )

    def _apply_tx_dict(self, current: DrawManifest, tx: dict[str, Any]) -> DrawManifest:
        op = str(tx.get("op", ""))
        if op == BufferTxOp.REVEAL:
            updated, _ = apply_reveal_mutation(
                current,
                str(tx["giver_id"]),
                str(tx["timestamp"]),
            )
            return updated
        if op == BufferTxOp.DISPATCH_STATUS:
            email_draw_id = tx.get("email_draw_id")
            if email_draw_id is not None and email_draw_id != current.draw_id:
                return current
            updated, _ = apply_dispatch_status_mutation(
                current,
                str(tx["giver_id"]),
                dispatched=bool(tx["dispatched"]),
                updated_at_iso=str(tx["timestamp"]),
                email_draw_id=email_draw_id,
            )
            return updated
        if op == BufferTxOp.FALLBACK_SENT:
            raw_ids = tx.get("giver_ids")
            giver_ids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else []
            return apply_fallback_sent_mutation(
                current,
                giver_ids,
                str(tx["timestamp"]),
            )
        if op == BufferTxOp.RESET_STATUS:
            raw_ids = tx.get("giver_ids")
            giver_ids_opt = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else None
            only_fb = bool(tx.get("only_fallback_sent", False))
            return apply_reset_status_mutation(
                current,
                giver_ids=giver_ids_opt,
                only_fallback_sent=only_fb,
            )
        return current

    async def _enqueue_tx_and_cache_unlocked(
        self,
        updated: DrawManifest,
        tx_payload: dict[str, Any],
    ) -> None:
        self._cached_manifest = updated
        self._cache_loaded = True
        self._dirty = True
        serialized_tx = json.dumps(tx_payload, separators=(",", ":"), sort_keys=True)
        try:
            await self._encrypt_to_redis_unlocked(updated)
            await self._redis.rpush(self._tx_queue_key, serialized_tx)
        except RedisError as exc:
            logger.warning(
                "Redis buffer write failed (%s); retaining in-memory dirty state.",
                type(exc).__name__,
                exc_info=True,
            )

    async def initialize_manifest(
        self,
        manifest: DrawManifest,
        *,
        force_reinitialize: bool = False,
    ) -> DrawManifest:
        """Persist new DrawManifest to primary store and reset Redis buffer."""
        if not manifest.verify_integrity():
            msg = "Cannot initialize DrawManifest: proof report or manifest hash invalid."
            raise ManifestImmutabilityError(msg)

        async with self._lock:
            existing = await self._read_raw_manifest()
            if existing is not None and not force_reinitialize:
                msg = (
                    f"Active DrawManifest '{existing.draw_id}' already exists. "
                    "Pass force_reinitialize=True to replace it intentionally."
                )
                raise ManifestOverwriteError(msg)
            await self._write_with_retries_unlocked(
                manifest,
                allow_overwrite=force_reinitialize,
            )
            try:
                await self._redis.delete(self._tx_queue_key)
            except RedisError:
                logger.warning(
                    "Unable to clear Redis tx_queue during initialize_manifest.",
                    exc_info=True,
                )
            self._cached_manifest = manifest.model_copy(deep=True)
            self._cache_loaded = True
            self._dirty = False
            self._registration_open = False
            self._primary._registration_open = False
            if self._cached_registrations:
                try:
                    await self._write_raw_registrations(self._cached_registrations)
                except ManifestStorageError:
                    logger.warning(
                        "Unable to persist closed registration state during draw initialization.",
                        exc_info=True,
                    )
            return manifest.model_copy(deep=True)

    async def _publish_rotation(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        try:
            if await self._redis.lrange(self._tx_queue_key, 0, 0):
                raise ManifestOverwriteError("Pending participant changes. Preview again.")
            await self._redis.delete(self._manifest_key)
        except RedisError as exc:
            raise ManifestStorageError("Unable to invalidate the pairing cache.") from exc
        await self._primary.replace_pairings(original, updated, selected)

    async def _record_reveal_unlocked(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        if not self._cache_loaded:
            await self._load_into_cache_unlocked()
        if self._cached_manifest is None:
            raise ManifestNotFoundError("No active draw.")
        updated, matched_entry = apply_reveal_mutation(
            self._cached_manifest, giver_id, revealed_at_iso
        )
        await self._enqueue_tx_and_cache_unlocked(
            updated,
            {"op": BufferTxOp.REVEAL.value, "giver_id": giver_id, "timestamp": revealed_at_iso},
        )
        return matched_entry

    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
        email_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Buffer participant dispatch confirmation in Redis (<1 ms) for batched sync."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated, matched_entry = apply_dispatch_status_mutation(
                self._cached_manifest,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
                email_draw_id=email_draw_id,
            )
            if updated is self._cached_manifest:
                return matched_entry
            validate_update_preserves_immutability(self._cached_manifest, updated)
            await self._enqueue_tx_and_cache_unlocked(
                updated,
                {
                    "op": BufferTxOp.DISPATCH_STATUS.value,
                    "email_draw_id": email_draw_id,
                    "giver_id": giver_id,
                    "dispatched": dispatched,
                    "timestamp": updated_at_iso,
                },
            )
            return matched_entry

    async def mark_fallback_sent(
        self,
        giver_ids: Sequence[str],
        sent_at_iso: str,
    ) -> DrawManifest:
        """Buffer fallback_sent transaction in Redis and flush to primary database."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated = apply_fallback_sent_mutation(
                self._cached_manifest,
                giver_ids,
                sent_at_iso,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            await self._enqueue_tx_and_cache_unlocked(
                updated,
                {
                    "op": BufferTxOp.FALLBACK_SENT.value,
                    "giver_ids": list(giver_ids),
                    "timestamp": sent_at_iso,
                },
            )
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    async def reset_status(
        self,
        *,
        giver_ids: Sequence[str] | None = None,
        only_fallback_sent: bool = False,
    ) -> DrawManifest:
        """Buffer status reset transaction in Redis and flush to primary database."""
        async with self._lock:
            if not self._cache_loaded:
                await self._load_into_cache_unlocked()
            if self._cached_manifest is None:
                msg = "No active DrawManifest found in repository."
                raise ManifestNotFoundError(msg)

            updated = apply_reset_status_mutation(
                self._cached_manifest,
                giver_ids=giver_ids,
                only_fallback_sent=only_fallback_sent,
            )
            validate_update_preserves_immutability(self._cached_manifest, updated)
            await self._enqueue_tx_and_cache_unlocked(
                updated,
                {
                    "op": BufferTxOp.RESET_STATUS.value,
                    "giver_ids": list(giver_ids) if giver_ids is not None else None,
                    "only_fallback_sent": only_fallback_sent,
                },
            )
            await self._flush_unlocked()
            return updated.model_copy(deep=True)

    async def _flush_unlocked(self) -> bool:
        queued_raw: list[str] = []
        try:
            queued_raw = await self._redis.lrange(self._tx_queue_key, 0, -1)
        except RedisError:
            logger.warning("Unable to read Redis tx_queue during flush.", exc_info=True)

        if not self._dirty and not queued_raw:
            return False

        if self._cached_manifest is None:
            await self._load_into_cache_unlocked()
        if self._cached_manifest is None:
            return False

        merged = self._cached_manifest.model_copy(deep=True)
        if queued_raw and not self._dirty:
            for item in queued_raw:
                try:
                    tx = json.loads(item)
                    if isinstance(tx, dict):
                        merged = self._apply_tx_dict(merged, tx)
                except (ValueError, KeyError):
                    logger.warning(
                        "Skipping malformed buffered transaction entry during Redis flush.",
                        exc_info=True,
                    )
                    continue

        validate_update_preserves_immutability(self._cached_manifest, merged)
        try:
            await self._write_with_retries_unlocked(
                merged,
                expected_draw_id=merged.draw_id,
                expected_manifest_hash=merged.manifest_hash,
            )
        except ManifestOverwriteError:
            self._cached_manifest = None
            self._cache_loaded = False
            self._dirty = False
            try:
                await self._redis.delete(self._manifest_key, self._tx_queue_key)
            except RedisError:
                logger.warning(
                    "Unable to purge stale Redis buffer after concurrent draw replacement.",
                    exc_info=True,
                )
            raise
        self._cached_manifest = merged
        self._dirty = False

        if queued_raw:
            try:
                await self._redis.ltrim(self._tx_queue_key, len(queued_raw), -1)
            except RedisError:
                logger.warning(
                    "Unable to trim flushed items from Redis tx_queue.",
                    exc_info=True,
                )

        return True

    async def close(self) -> None:
        """Close Redis client and guarantee primary repository closes on every exit path."""
        try:
            await self._redis.aclose()
        except RedisError:
            logger.warning("Error while closing Redis client.", exc_info=True)
        finally:
            await self._primary.close()
