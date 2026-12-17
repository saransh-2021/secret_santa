"""Async MongoDB Atlas / NoSQL repository storing AES-256-GCM DrawManifest envelopes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from pymongo import AsyncMongoClient
from pymongo.errors import ConfigurationError, DuplicateKeyError, InvalidURI, PyMongoError

from backend.constants import (
    DEFAULT_MONGODB_DATABASE,
    DEFAULT_STORAGE_TABLE_OR_COLLECTION,
    HTTP_CONNECT_TIMEOUT,
    HTTP_READ_TIMEOUT,
    PBKDF2_ITERATIONS,
    REGISTRATIONS_STORAGE_SUFFIX,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    AppEnv,
)
from backend.models.domain import DrawManifest, ParticipantInput
from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import (
    ManifestImmutabilityError,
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


def _is_retryable_mongo_error(exc: PyMongoError) -> bool:
    return not isinstance(exc, (ConfigurationError, DuplicateKeyError, InvalidURI))


class AsyncMongoCollectionProtocol(Protocol):
    """Typed protocol for an async MongoDB collection."""

    async def find_one(self, filter_doc: dict[str, Any], /) -> dict[str, Any] | None:
        """Find a single document matching filter_doc."""

    async def update_one(
        self,
        filter_doc: dict[str, Any],
        update_doc: dict[str, Any],
        /,
        *,
        upsert: bool = False,
    ) -> object:
        """Update or upsert a single document matching filter_doc."""


class MongoManifestRepository(BaseManifestRepository):
    """Async MongoDB repository storing full AES-256-GCM encrypted manifest envelopes."""

    def __init__(
        self,
        *,
        mongodb_uri: str,
        environment: AppEnv,
        master_encryption_key: str,
        database_name: str = DEFAULT_MONGODB_DATABASE,
        collection_name: str = DEFAULT_STORAGE_TABLE_OR_COLLECTION,
        collection: AsyncMongoCollectionProtocol | None = None,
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
        cleaned_uri = mongodb_uri.strip()
        if not cleaned_uri:
            msg = "MONGODB_URI must not be empty when using MongoDB storage backend."
            raise ValueError(msg)
        if not master_encryption_key:
            msg = "MASTER_ENCRYPTION_KEY must not be empty for MongoDB envelope encryption."
            raise ValueError(msg)

        self._environment = environment
        self._last_read_envelope: str | None = None
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations
        self._client: AsyncMongoClient[dict[str, Any]] | None = None

        if collection is not None:
            self._collection: AsyncMongoCollectionProtocol = collection
        else:
            connect_ms = int(HTTP_CONNECT_TIMEOUT * 1000)
            socket_ms = int(HTTP_READ_TIMEOUT * 1000)
            client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(
                cleaned_uri,
                connectTimeoutMS=connect_ms,
                serverSelectionTimeoutMS=connect_ms,
                socketTimeoutMS=socket_ms,
            )
            self._client = client
            self._collection = client[database_name.strip()][collection_name]

    async def _read_raw_manifest(self) -> DrawManifest | None:
        try:
            doc = await self._collection.find_one({"_id": self._environment.value})
        except PyMongoError as exc:
            msg = f"MongoDB read failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_mongo_error(exc)) from exc

        if not isinstance(doc, dict):
            return None
        raw_envelope = str(doc.get("encrypted_envelope") or "").strip()
        self._last_read_envelope = raw_envelope
        if not raw_envelope:
            return None

        try:
            return await asyncio.to_thread(
                decrypt_manifest_envelope,
                raw_envelope,
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
        except CryptoDecryptionError as exc:
            msg = "Stored MongoDB envelope failed authenticated decryption or schema validation."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        encrypted_envelope = await asyncio.to_thread(
            encrypt_manifest_envelope,
            manifest,
            self._master_encryption_key,
            iterations=self._pbkdf2_iterations,
        )
        now_iso = datetime.now(UTC).isoformat()
        env_key = self._environment.value
        try:
            if expected_draw_id is not None and expected_manifest_hash is not None:
                condition: dict[str, str | None] = {
                    "_id": env_key,
                    "draw_id": expected_draw_id,
                    "manifest_hash": expected_manifest_hash,
                }
                if expected_manifest_hash != manifest.manifest_hash:
                    condition["encrypted_envelope"] = self._last_read_envelope
                cas_result = await self._collection.update_one(
                    condition,
                    {
                        "$set": {
                            "manifest_hash": manifest.manifest_hash,
                            "encrypted_envelope": encrypted_envelope,
                            "updated_at": now_iso,
                        }
                    },
                    upsert=False,
                )
                if getattr(cas_result, "matched_count", 0) != 1:
                    msg = "Active DrawManifest changed concurrently; refusing stale flush."
                    raise ManifestOverwriteError(msg)
            elif not allow_overwrite:
                init_result = await self._collection.update_one(
                    {"_id": env_key, "draw_id": {"$exists": False}},
                    {
                        "$set": {
                            "draw_id": manifest.draw_id,
                            "manifest_hash": manifest.manifest_hash,
                            "encrypted_envelope": encrypted_envelope,
                            "updated_at": now_iso,
                        }
                    },
                    upsert=True,
                )
                matched = getattr(init_result, "matched_count", 0)
                upserted = getattr(init_result, "upserted_id", None)
                if matched == 0 and upserted is None:
                    msg = (
                        "Active DrawManifest already exists in MongoDB storage. "
                        "Pass force_reinitialize=True to replace it intentionally."
                    )
                    raise ManifestOverwriteError(msg)
            else:
                await self._collection.update_one(
                    {"_id": env_key},
                    {
                        "$set": {
                            "draw_id": manifest.draw_id,
                            "manifest_hash": manifest.manifest_hash,
                            "encrypted_envelope": encrypted_envelope,
                            "updated_at": now_iso,
                        }
                    },
                    upsert=True,
                )
        except DuplicateKeyError as exc:
            msg = (
                "Active DrawManifest already exists in MongoDB storage. "
                "Pass force_reinitialize=True to replace it intentionally."
            )
            raise ManifestOverwriteError(msg) from exc
        except PyMongoError as exc:
            msg = f"MongoDB write failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_mongo_error(exc)) from exc

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        reg_key = f"{self._environment.value}{REGISTRATIONS_STORAGE_SUFFIX}"
        try:
            doc = await self._collection.find_one({"_id": reg_key})
        except PyMongoError as exc:
            msg = f"MongoDB registrations read failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_mongo_error(exc)) from exc

        if not isinstance(doc, dict):
            await self._sync_default_registration_open_unlocked()
            return []
        raw_envelope = str(doc.get("encrypted_envelope") or "").strip()
        if not raw_envelope:
            await self._sync_default_registration_open_unlocked()
            return []
        try:
            participants, is_open = await asyncio.to_thread(
                decrypt_registrations_state_envelope,
                raw_envelope,
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
            self._registration_open = is_open
            return participants
        except CryptoDecryptionError as exc:
            msg = "Stored MongoDB registrations envelope failed authenticated decryption."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_registrations(self, participants: Sequence[ParticipantInput]) -> None:
        encrypted_envelope = await asyncio.to_thread(
            encrypt_registrations_envelope,
            participants,
            self._master_encryption_key,
            registration_open=self._registration_open,
            iterations=self._pbkdf2_iterations,
        )
        now_iso = datetime.now(UTC).isoformat()
        reg_key = f"{self._environment.value}{REGISTRATIONS_STORAGE_SUFFIX}"
        try:
            await self._collection.update_one(
                {"_id": reg_key},
                {"$set": {"encrypted_envelope": encrypted_envelope, "updated_at": now_iso}},
                upsert=True,
            )
        except PyMongoError as exc:
            msg = f"MongoDB registrations write failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_mongo_error(exc)) from exc

    async def close(self) -> None:
        """Close underlying AsyncMongoClient if owned by this repository."""
        client = self._client
        if client is not None:
            try:
                await client.close()
            finally:
                self._client = None
