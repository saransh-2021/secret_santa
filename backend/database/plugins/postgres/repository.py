"""PostgreSQL committed store, recovery queue and driver (SQLAlchemy 2.x + asyncpg)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from functools import partial
from uuid import uuid4

from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import (
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    RecoveryKind,
)
from backend.database.envelope_store import (
    EnvelopeManifestStore,
    ManifestValues,
    RegistrationValues,
)
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    CLAIM_LOST_MESSAGE,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
    translate_queue_errors,
    translate_storage_errors,
)
from backend.database.interface import (
    DatabaseDriver,
    EmailRequest,
    QueueSummary,
    RecoveryQueueRepository,
    pin_digest,
)
from backend.database.plugins.postgres import operations
from backend.database.plugins.postgres.models import Base
from backend.models.domain import DrawManifest, EnvironmentSettings

_TRANSIENT_ERRORS = (SQLAlchemyError, OSError, TimeoutError)
_storage_errors = partial(
    translate_storage_errors,
    "PostgreSQL",
    transient=_TRANSIENT_ERRORS,
    permanent=(DataError, ProgrammingError),
    duplicate=(IntegrityError,),
)
_queue_errors = partial(translate_queue_errors, _TRANSIENT_ERRORS)


@asynccontextmanager
async def _transaction(
    engine: AsyncEngine, errors: Callable[[], AbstractAsyncContextManager[None]]
) -> AsyncGenerator[AsyncConnection, None]:
    """One short transaction whose driver errors, including at commit, are translated."""
    async with errors(), engine.begin() as conn:
        yield conn


class PostgresCommittedStore(EnvelopeManifestStore):
    """Stores only AES-256-GCM envelopes; writes are conditional where the buffer asks."""

    def __init__(self, engine: AsyncEngine, environment: AppEnv, codec: EnvelopeCodec) -> None:
        """Bind the store to an engine, an environment and an envelope codec."""
        super().__init__(environment, codec)
        self._engine = engine

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read and validate the stored runtime settings for this environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_environment_settings(conn, self._environment)
        return EnvironmentSettings.model_validate(row) if row else None

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Insert or conditionally replace runtime settings without racing newer values."""
        async with _transaction(self._engine, _storage_errors) as conn:
            written = await operations.write_environment_settings(
                conn,
                settings.model_dump(),
                expected_updated_at=expected_updated_at,
            )
        if not written:
            raise ManifestOverwriteError("Environment settings changed concurrently.")

    async def _read_manifest_envelope(self) -> str | None:
        """Return the stored draw envelope, or None if there is none."""
        async with _transaction(self._engine, _storage_errors) as conn:
            return await operations.read_manifest_envelope(conn, self._environment)

    async def _insert_manifest(self, values: ManifestValues) -> None:
        """Insert the first draw row for the environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            await operations.insert_manifest(conn, asdict(values))

    async def _upsert_manifest(self, values: ManifestValues) -> None:
        """Insert or replace the draw row for the environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            await operations.upsert_manifest(conn, asdict(values))

    async def _compare_and_set_manifest(
        self,
        values: ManifestValues,
        *,
        expected_draw_id: str,
        expected_manifest_hash: str,
        expected_envelope: str | None,
    ) -> bool:
        """Replace the draw only if it still matches; return False if it changed."""
        async with _transaction(self._engine, _storage_errors) as conn:
            return await operations.compare_and_set_manifest(
                conn,
                asdict(values),
                expected_draw_id=expected_draw_id,
                expected_manifest_hash=expected_manifest_hash,
                expected_envelope=expected_envelope,
            )

    async def _read_registrations_envelope(self) -> str | None:
        """Return the stored signups envelope, or None if there is none."""
        async with _transaction(self._engine, _storage_errors) as conn:
            return await operations.read_registrations_envelope(conn, self._environment)

    async def _upsert_registrations(self, values: RegistrationValues) -> None:
        """Insert or replace the signups row for the environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            await operations.upsert_registrations(conn, asdict(values))


class PostgresRecoveryQueue(RecoveryQueueRepository):
    """Short transactions only; never holds a database lock while mail is being sent."""

    def __init__(self, engine: AsyncEngine, *, environment: AppEnv, cooldown_seconds: int) -> None:
        """Bind the queue to an engine, an environment and a resend cooldown."""
        super().__init__(environment=environment, cooldown_seconds=cooldown_seconds)
        self._engine = engine

    def _transaction(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """Open one short transaction that translates queue errors."""
        return _transaction(self._engine, _queue_errors)

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with self._transaction() as conn:
            await operations.record_check_in(
                conn, self.scope(manifest), int(time.time()), RECOVERY_QUEUE_TTL_SECONDS
            )

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Return queue counts by kind and state, plus the last worker check-in."""
        now = int(time.time())
        async with self._transaction() as conn:
            rows, checked_at = await operations.summary_rows(conn, self.scope(manifest), now)
        return QueueSummary.from_rows(
            ((str(k), str(s), int(c), int(f)) for k, s, c, f in rows),
            now=now,
            checked_at=checked_at,
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Queue an email request; return True if it was added or requeued."""
        now = int(time.time())
        async with self._transaction() as conn:
            await operations.delete_expired_requests(conn, now)
            if giver_id is None:
                return False
            key = {"scope": self.scope(manifest), "giver_id": giver_id, "kind": kind.value}
            return await operations.enqueue_request(
                conn, key, now, now + RECOVERY_QUEUE_TTL_SECONDS
            )

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return one batch of requests that are ready to send."""
        scope = self.scope(manifest)
        async with self._transaction() as conn:
            rows = await operations.ready_requests(
                conn, scope, int(time.time()), retry_failed=retry_failed
            )
        return [EmailRequest(scope, giver_id, kind) for giver_id, kind in rows]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Reserve a request for this worker; return the claim id, or None if taken."""
        now = int(time.time())
        claim = uuid4().hex
        key = {"scope": job.scope, "giver_id": job.giver_id, "kind": job.kind.value}
        async with self._transaction() as conn:
            claimed = await operations.claim_request(
                conn, key, claim, now, now + RECOVERY_CLAIM_SECONDS, retry_failed=retry_failed
            )
        return claim if claimed else None

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        """Record the send outcome for a claim; raise if the claim was lost."""
        values = self.finish_values(
            sent=sent, token=token, pin_until=pin_until, now=int(time.time())
        )
        async with self._transaction() as conn:
            finished = await operations.finish_request(conn, claim, values)
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use up a one-time PIN token once and return its giver id, or None."""
        async with self._transaction() as conn:
            return await operations.consume_pin_digest(
                conn, self.scope(manifest), pin_digest(token), int(time.time())
            )


class PostgresDriver(DatabaseDriver):
    """One engine shared by the committed store and the recovery queue."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        environment: AppEnv,
        master_encryption_key: str,
        cooldown_seconds: int,
        pbkdf2_iterations: int,
    ) -> None:
        """Build the committed store and recovery queue on one shared engine."""
        self._engine = engine
        self._schema_lock = asyncio.Lock()
        self._store = PostgresCommittedStore(
            engine, environment, EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
        )
        self._queue = PostgresRecoveryQueue(
            engine, environment=environment, cooldown_seconds=cooldown_seconds
        )

    @property
    def committed_store(self) -> PostgresCommittedStore:
        """Return the store that holds the draw and signups."""
        return self._store

    @property
    def recovery_queue(self) -> PostgresRecoveryQueue:
        """Return the queue that holds participant email requests."""
        return self._queue

    async def open(self) -> None:
        """Create missing tables; never alters or drops existing ones."""
        async with self._schema_lock:
            try:
                async with self._engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
            except _TRANSIENT_ERRORS as exc:
                msg = f"PostgreSQL schema setup failed ({type(exc).__name__})."
                raise ManifestStorageError(msg, retryable=False) from None

    async def close(self) -> None:
        """Release the engine and its pooled connections."""
        await self._engine.dispose()
