"""Async SQL / RDBMS repository (PostgreSQL on Neon/Supabase, SQLite, etc.) for DrawManifest."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import Column, MetaData, String, Table, Text, select
from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from backend.constants import (
    DEFAULT_STORAGE_TABLE_OR_COLLECTION,
    PBKDF2_ITERATIONS,
    REGISTRATIONS_SENTINEL_DRAW_ID,
    REGISTRATIONS_STORAGE_SUFFIX,
    SHA256_HEX_LENGTH,
    SQL_COMMAND_TIMEOUT_SECONDS,
    SQL_CONNECT_TIMEOUT_SECONDS,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    STORAGE_MAX_RETRIES,
    STORAGE_RETRY_BASE_DELAY_SECONDS,
    ZERO_SHA256_HEX,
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

_METADATA = MetaData()

MANIFESTS_TABLE = Table(
    DEFAULT_STORAGE_TABLE_OR_COLLECTION,
    _METADATA,
    Column("environment", String(16), primary_key=True),
    Column("draw_id", String(64), nullable=False),
    Column("manifest_hash", String(SHA256_HEX_LENGTH), nullable=False),
    Column("encrypted_envelope", Text, nullable=False),
    Column("updated_at", String(64), nullable=False),
)


def _is_retryable_sql_error(exc: SQLAlchemyError) -> bool:
    return not isinstance(exc, (DataError, IntegrityError, ProgrammingError))


def normalize_sql_database_url(raw_url: str) -> str:
    """Normalize standard postgres://, postgresql://, or sqlite:// URLs to async drivers."""
    cleaned = raw_url.strip()
    if not cleaned:
        msg = "DATABASE_URL must not be empty when using SQL storage backend."
        raise ValueError(msg)
    if cleaned.startswith("postgres://"):
        return "postgresql+asyncpg://" + cleaned.removeprefix("postgres://")
    if cleaned.startswith("postgresql://"):
        return "postgresql+asyncpg://" + cleaned.removeprefix("postgresql://")
    if cleaned.startswith("sqlite://") and not cleaned.startswith("sqlite+aiosqlite://"):
        return "sqlite+aiosqlite://" + cleaned.removeprefix("sqlite://")
    return cleaned


def build_sql_connect_args(normalized_url: str) -> dict[str, object]:
    """Build explicit driver-level connection and command timeouts for SQL engines."""
    if normalized_url.startswith("postgresql+asyncpg://"):
        return {
            "timeout": SQL_CONNECT_TIMEOUT_SECONDS,
            "command_timeout": SQL_COMMAND_TIMEOUT_SECONDS,
        }
    if normalized_url.startswith("sqlite+aiosqlite://"):
        return {
            "timeout": SQL_CONNECT_TIMEOUT_SECONDS,
        }
    return {}


class SqlManifestRepository(BaseManifestRepository):
    """RDBMS / PostgreSQL (Neon, Supabase, SQLite) repository storing AES-256-GCM envelopes."""

    def __init__(
        self,
        *,
        database_url: str,
        environment: AppEnv,
        master_encryption_key: str,
        engine: AsyncEngine | None = None,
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
        normalized_url = normalize_sql_database_url(database_url)
        if not master_encryption_key:
            msg = "MASTER_ENCRYPTION_KEY must not be empty for SQL envelope encryption."
            raise ValueError(msg)
        self._database_url = normalized_url
        self._environment = environment
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations
        self._engine: AsyncEngine = engine or create_async_engine(
            normalized_url,
            pool_pre_ping=True,
            connect_args=build_sql_connect_args(normalized_url),
        )
        self._schema_initialized = False
        self._last_read_envelope: str | None = None

    async def _ensure_schema(self) -> None:
        if self._schema_initialized:
            return
        try:
            async with self._engine.begin() as conn:
                await conn.run_sync(_METADATA.create_all)
            self._schema_initialized = True
        except SQLAlchemyError as exc:
            msg = f"Database schema initialization failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_sql_error(exc)) from exc

    async def _read_raw_manifest(self) -> DrawManifest | None:
        await self._ensure_schema()
        stmt = select(MANIFESTS_TABLE.c.encrypted_envelope).where(
            MANIFESTS_TABLE.c.environment == self._environment.value
        )
        try:
            async with self._engine.connect() as conn:
                result = await conn.execute(stmt)
                row = result.first()
        except SQLAlchemyError as exc:
            msg = f"SQL read failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_sql_error(exc)) from exc

        if row is None or not row[0]:
            return None

        raw_envelope = str(row[0]).strip()
        self._last_read_envelope = raw_envelope
        try:
            return await asyncio.to_thread(
                decrypt_manifest_envelope,
                raw_envelope,
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
        except CryptoDecryptionError as exc:
            msg = "Stored SQL envelope failed authenticated decryption or schema validation."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        await self._ensure_schema()
        encrypted_envelope = await asyncio.to_thread(
            encrypt_manifest_envelope,
            manifest,
            self._master_encryption_key,
            iterations=self._pbkdf2_iterations,
        )
        now_iso = datetime.now(UTC).isoformat()
        env_key = self._environment.value

        try:
            async with self._engine.begin() as conn:
                if expected_draw_id is not None and expected_manifest_hash is not None:
                    condition = (
                        (MANIFESTS_TABLE.c.environment == env_key)
                        & (MANIFESTS_TABLE.c.draw_id == expected_draw_id)
                        & (MANIFESTS_TABLE.c.manifest_hash == expected_manifest_hash)
                    )
                    if expected_manifest_hash != manifest.manifest_hash:
                        condition &= (
                            MANIFESTS_TABLE.c.encrypted_envelope == self._last_read_envelope
                        )
                    cas_result = await conn.execute(
                        MANIFESTS_TABLE.update()
                        .where(condition)
                        .values(
                            manifest_hash=manifest.manifest_hash,
                            encrypted_envelope=encrypted_envelope,
                            updated_at=now_iso,
                        )
                    )
                    if cas_result.rowcount != 1:
                        msg = "Active DrawManifest changed concurrently; refusing stale flush."
                        raise ManifestOverwriteError(msg)
                elif not allow_overwrite:
                    await conn.execute(
                        MANIFESTS_TABLE.insert().values(
                            environment=env_key,
                            draw_id=manifest.draw_id,
                            manifest_hash=manifest.manifest_hash,
                            encrypted_envelope=encrypted_envelope,
                            updated_at=now_iso,
                        )
                    )
                else:
                    updated = await conn.execute(
                        MANIFESTS_TABLE.update()
                        .where(MANIFESTS_TABLE.c.environment == env_key)
                        .values(
                            draw_id=manifest.draw_id,
                            manifest_hash=manifest.manifest_hash,
                            encrypted_envelope=encrypted_envelope,
                            updated_at=now_iso,
                        )
                    )
                    if updated.rowcount == 0:
                        await conn.execute(
                            MANIFESTS_TABLE.insert().values(
                                environment=env_key,
                                draw_id=manifest.draw_id,
                                manifest_hash=manifest.manifest_hash,
                                encrypted_envelope=encrypted_envelope,
                                updated_at=now_iso,
                            )
                        )
        except IntegrityError as exc:
            msg = (
                "Active DrawManifest already exists in SQL storage. "
                "Pass force_reinitialize=True to replace it intentionally."
            )
            raise ManifestOverwriteError(msg) from exc
        except SQLAlchemyError as exc:
            msg = f"SQL write failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_sql_error(exc)) from exc

    async def _read_raw_registrations(self) -> list[ParticipantInput]:
        await self._ensure_schema()
        reg_key = f"{self._environment.value}{REGISTRATIONS_STORAGE_SUFFIX}"
        stmt = select(MANIFESTS_TABLE.c.encrypted_envelope).where(
            MANIFESTS_TABLE.c.environment == reg_key
        )
        try:
            async with self._engine.connect() as conn:
                result = await conn.execute(stmt)
                row = result.first()
        except SQLAlchemyError as exc:
            msg = f"SQL registrations read failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_sql_error(exc)) from exc

        if row is None or not row[0]:
            await self._sync_default_registration_open_unlocked()
            return []
        try:
            participants, is_open = await asyncio.to_thread(
                decrypt_registrations_state_envelope,
                str(row[0]).strip(),
                self._master_encryption_key,
                iterations=self._pbkdf2_iterations,
            )
            self._registration_open = is_open
            return participants
        except CryptoDecryptionError as exc:
            msg = "Stored SQL registrations envelope failed authenticated decryption."
            raise ManifestImmutabilityError(msg) from exc

    async def _write_raw_registrations(self, participants: Sequence[ParticipantInput]) -> None:
        await self._ensure_schema()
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
            async with self._engine.begin() as conn:
                updated = await conn.execute(
                    MANIFESTS_TABLE.update()
                    .where(MANIFESTS_TABLE.c.environment == reg_key)
                    .values(
                        encrypted_envelope=encrypted_envelope,
                        updated_at=now_iso,
                    )
                )
                if updated.rowcount == 0:
                    await conn.execute(
                        MANIFESTS_TABLE.insert().values(
                            environment=reg_key,
                            draw_id=REGISTRATIONS_SENTINEL_DRAW_ID,
                            manifest_hash=ZERO_SHA256_HEX,
                            encrypted_envelope=encrypted_envelope,
                            updated_at=now_iso,
                        )
                    )
        except SQLAlchemyError as exc:
            msg = f"SQL registrations write failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=_is_retryable_sql_error(exc)) from exc

    async def close(self) -> None:
        """Dispose underlying SQLAlchemy async engine connection pool."""
        await self._engine.dispose()
