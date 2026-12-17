"""PostgreSQL committed store, recovery queue and driver (SQLAlchemy 2.x + asyncpg)."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import (
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    RecoveryKind,
    RecoveryState,
)
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
)
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseDriver,
    EmailRequest,
    QueueSummary,
    RecoveryQueueRepository,
)
from backend.database.plugins.postgres import operations
from backend.database.plugins.postgres.models import Base
from backend.models.domain import DrawManifest, ParticipantInput

_TRANSIENT_ERRORS = (SQLAlchemyError, OSError, TimeoutError)
_PERMANENT_SQL_ERRORS = (DataError, ProgrammingError)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class PostgresCommittedStore(CommittedManifestStore):
    """Stores only AES-256-GCM envelopes; writes are conditional where the buffer asks."""

    def __init__(self, engine: AsyncEngine, environment: AppEnv, codec: EnvelopeCodec) -> None:
        self._engine = engine
        self._environment = environment.value
        self._codec = codec
        self._last_read_envelope: str | None = None

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncConnection]:
        try:
            async with self._engine.begin() as conn:
                yield conn
        except IntegrityError:
            raise ManifestOverwriteError("Active DrawManifest already exists.") from None
        except _TRANSIENT_ERRORS as exc:
            retryable = not isinstance(exc, _PERMANENT_SQL_ERRORS)
            msg = f"PostgreSQL storage failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=retryable) from None

    async def read_committed_manifest(self) -> DrawManifest | None:
        async with self._transaction() as conn:
            envelope = await operations.read_manifest_envelope(conn, self._environment)
        self._last_read_envelope = envelope
        return await self._codec.open_manifest(envelope) if envelope else None

    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        envelope = await self._codec.seal_manifest(manifest)
        values = {
            "environment": self._environment,
            "draw_id": manifest.draw_id,
            "manifest_hash": manifest.manifest_hash,
            "encrypted_envelope": envelope,
            "updated_at": _now_iso(),
        }
        async with self._transaction() as conn:
            if expected_draw_id is not None and expected_manifest_hash is not None:
                # A new hash means new pairings: require the exact row that was read.
                hash_changes = expected_manifest_hash != manifest.manifest_hash
                written = await operations.compare_and_set_manifest(
                    conn,
                    values,
                    expected_draw_id=expected_draw_id,
                    expected_manifest_hash=expected_manifest_hash,
                    expected_envelope=self._last_read_envelope if hash_changes else None,
                )
                if not written:
                    raise ManifestOverwriteError(
                        "Active DrawManifest changed concurrently; refusing stale write."
                    )
            elif not allow_overwrite:
                await operations.insert_manifest(conn, values)
            else:
                await operations.upsert_manifest(conn, values)
        self._last_read_envelope = envelope

    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        async with self._transaction() as conn:
            envelope = await operations.read_registrations_envelope(conn, self._environment)
        if not envelope:
            return [], None
        return await self._codec.open_registrations(envelope)

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        envelope = await self._codec.seal_registrations(
            participants, registration_open=registration_open
        )
        async with self._transaction() as conn:
            await operations.upsert_registrations(
                conn,
                {
                    "environment": self._environment,
                    "encrypted_envelope": envelope,
                    "updated_at": _now_iso(),
                },
            )


class PostgresRecoveryQueue(RecoveryQueueRepository):
    """Short transactions only; never holds a database lock while mail is being sent."""

    def __init__(self, engine: AsyncEngine, *, environment: AppEnv, cooldown_seconds: int) -> None:
        super().__init__(environment=environment, cooldown_seconds=cooldown_seconds)
        self._engine = engine

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncConnection]:
        try:
            async with self._engine.begin() as conn:
                yield conn
        except _TRANSIENT_ERRORS as exc:
            msg = f"Email queue unavailable ({type(exc).__name__})."
            raise QueueUnavailableError(msg) from None

    async def check_in(self, manifest: DrawManifest) -> None:
        async with self._transaction() as conn:
            await operations.record_check_in(
                conn, self.scope(manifest), int(time.time()), RECOVERY_QUEUE_TTL_SECONDS
            )

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        now = int(time.time())
        counts = {kind: dict.fromkeys(RecoveryState, 0) for kind in RecoveryKind}
        oldest: int | None = None
        async with self._transaction() as conn:
            rows, checked_at = await operations.summary_rows(conn, self.scope(manifest), now)
        for kind, status, count, first in rows:
            counts[RecoveryKind(kind)][RecoveryState(status)] = count
            if status == RecoveryState.PENDING:
                oldest = first if oldest is None else min(oldest, first)
        return QueueSummary(
            counts,
            timedelta(seconds=max(0, now - oldest)) if oldest is not None else None,
            datetime.fromtimestamp(checked_at, UTC).isoformat() if checked_at is not None else None,
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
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
        scope = self.scope(manifest)
        async with self._transaction() as conn:
            rows = await operations.ready_requests(
                conn, scope, int(time.time()), retry_failed=retry_failed
            )
        return [EmailRequest(scope, giver_id, kind) for giver_id, kind in rows]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        now = int(time.time())
        claim = uuid4().hex
        key = {"scope": job.scope, "giver_id": job.giver_id, "kind": job.kind.value}
        async with self._transaction() as conn:
            claimed = await operations.claim_request(
                conn, key, claim, now, now + RECOVERY_CLAIM_SECONDS, retry_failed=retry_failed
            )
        return claim if claimed else None

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        now = int(time.time())
        values: dict[str, object] = {
            "state": (RecoveryState.SENT if sent else RecoveryState.FAILED).value,
            "claim": None,
            "ready_at": now + self.cooldown_seconds,
            "expires_at": now + RECOVERY_QUEUE_TTL_SECONDS,
        }
        if sent and token:
            values["pin_digest"] = hashlib.sha256(token.encode()).hexdigest()
            values["pin_until"] = pin_until
        async with self._transaction() as conn:
            finished = await operations.finish_request(conn, claim, values)
        if not finished:
            raise QueueUnavailableError("Email request ownership changed.")

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        async with self._transaction() as conn:
            return await operations.consume_pin_digest(
                conn, self.scope(manifest), digest, int(time.time())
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
        return self._store

    @property
    def recovery_queue(self) -> PostgresRecoveryQueue:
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
        await self._engine.dispose()
