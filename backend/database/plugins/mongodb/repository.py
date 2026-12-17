"""MongoDB committed store, recovery queue and driver (Beanie 2.2 + PyMongo async)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import ConfigurationError, DuplicateKeyError, OperationFailure, PyMongoError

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
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import (
    DOCUMENT_MODELS,
    ManifestDocument,
    RecoveryRequestDocument,
    RegistrationDocument,
    request_id,
)
from backend.models.domain import DrawManifest, ParticipantInput

_TRANSIENT_ERRORS = (PyMongoError, OSError, TimeoutError)
_PERMANENT_ERRORS = (ConfigurationError, OperationFailure)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@asynccontextmanager
async def _storage_errors() -> AsyncIterator[None]:
    try:
        yield
    except DuplicateKeyError:
        raise ManifestOverwriteError("Active DrawManifest already exists.") from None
    except _TRANSIENT_ERRORS as exc:
        retryable = not isinstance(exc, _PERMANENT_ERRORS)
        msg = f"MongoDB storage failed ({type(exc).__name__})."
        raise ManifestStorageError(msg, retryable=retryable) from None


@asynccontextmanager
async def _queue_errors() -> AsyncIterator[None]:
    try:
        yield
    except _TRANSIENT_ERRORS as exc:
        raise QueueUnavailableError(f"Email queue unavailable ({type(exc).__name__}).") from None


class MongoCommittedStore(CommittedManifestStore):
    """Stores only AES-256-GCM envelopes; writes are conditional where the buffer asks."""

    def __init__(self, environment: AppEnv, codec: EnvelopeCodec) -> None:
        self._environment = environment.value
        self._codec = codec
        self._last_read_envelope: str | None = None

    async def read_committed_manifest(self) -> DrawManifest | None:
        async with _storage_errors():
            document = await operations.read_manifest(self._environment)
        envelope = document.encrypted_envelope if document else None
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
        document = ManifestDocument(
            id=self._environment,
            draw_id=manifest.draw_id,
            manifest_hash=manifest.manifest_hash,
            encrypted_envelope=await self._codec.seal_manifest(manifest),
            updated_at=_now_iso(),
        )
        async with _storage_errors():
            if expected_draw_id is not None and expected_manifest_hash is not None:
                # A new hash means new pairings: require the exact document that was read.
                hash_changes = expected_manifest_hash != manifest.manifest_hash
                written = await operations.compare_and_set_manifest(
                    document,
                    expected_draw_id=expected_draw_id,
                    expected_manifest_hash=expected_manifest_hash,
                    expected_envelope=self._last_read_envelope if hash_changes else None,
                )
                if not written:
                    raise ManifestOverwriteError(
                        "Active DrawManifest changed concurrently; refusing stale write."
                    )
            elif not allow_overwrite:
                await operations.insert_manifest(document)
            else:
                await operations.upsert_manifest(document)
        self._last_read_envelope = document.encrypted_envelope

    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        async with _storage_errors():
            document = await operations.read_registrations(self._environment)
        if document is None:
            return [], None
        return await self._codec.open_registrations(document.encrypted_envelope)

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        document = RegistrationDocument(
            id=self._environment,
            encrypted_envelope=await self._codec.seal_registrations(
                participants, registration_open=registration_open
            ),
            updated_at=_now_iso(),
        )
        async with _storage_errors():
            await operations.upsert_registrations(document)


class MongoRecoveryQueue(RecoveryQueueRepository):
    """Each step is one atomic document operation; nothing is locked while mail is sent."""

    async def check_in(self, manifest: DrawManifest) -> None:
        async with _queue_errors():
            await operations.record_check_in(
                self.scope(manifest), int(time.time()), RECOVERY_QUEUE_TTL_SECONDS
            )

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        now = int(time.time())
        scope = self.scope(manifest)
        async with _queue_errors():
            requests = await operations.scope_requests(scope, now)
            checked_at = await operations.worker_checked_at(scope)
        rows = [
            (
                request.kind,
                RecoveryState.FAILED.value
                if request.state == RecoveryState.SENDING and request.ready_at <= now
                else request.state,
                1,
                request.ready_at,
            )
            for request in requests
        ]
        return QueueSummary.from_rows(rows, now=now, checked_at=checked_at)

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        now = int(time.time())
        expires_at = now + RECOVERY_QUEUE_TTL_SECONDS
        async with _queue_errors():
            await operations.delete_expired_requests(now)
            if giver_id is None:
                return False
            scope = self.scope(manifest)
            document = RecoveryRequestDocument(
                id=request_id(scope, giver_id, kind.value),
                scope=scope,
                giver_id=giver_id,
                kind=kind.value,
                state=RecoveryState.PENDING.value,
                ready_at=now,
                expires_at=expires_at,
            )
            try:
                await operations.insert_request(document)
            except DuplicateKeyError:
                return await operations.revive_sent_request(document.id, now, expires_at)
            return True

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        scope = self.scope(manifest)
        async with _queue_errors():
            rows = await operations.ready_requests(
                scope, int(time.time()), retry_failed=retry_failed
            )
        return [EmailRequest(scope, giver_id, kind) for giver_id, kind in rows]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        now = int(time.time())
        claim = uuid4().hex
        async with _queue_errors():
            claimed = await operations.claim_request(
                job.scope,
                job.giver_id,
                job.kind.value,
                claim,
                now,
                now + RECOVERY_CLAIM_SECONDS,
                retry=retry_failed,
            )
        return claim if claimed else None

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        now = int(time.time())
        values: dict[str, Any] = {
            "state": (RecoveryState.SENT if sent else RecoveryState.FAILED).value,
            "claim": None,
            "ready_at": now + self.cooldown_seconds,
            "expires_at": now + RECOVERY_QUEUE_TTL_SECONDS,
        }
        if sent and token:
            values["pin_digest"] = hashlib.sha256(token.encode()).hexdigest()
            values["pin_until"] = pin_until
        async with _queue_errors():
            finished = await operations.finish_request(claim, values)
        if not finished:
            raise QueueUnavailableError("Email request ownership changed.")

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        async with _queue_errors():
            return await operations.consume_pin_digest(
                self.scope(manifest), digest, int(time.time())
            )


class MongoDriver(DatabaseDriver):
    """One client and database shared by the committed store and the recovery queue.

    Beanie binds document classes to a collection per process, which fits the
    one-plugin-per-deployment rule.
    """

    def __init__(
        self,
        database: AsyncDatabase[dict[str, Any]],
        *,
        client: AsyncMongoClient[dict[str, Any]] | None,
        environment: AppEnv,
        master_encryption_key: str,
        cooldown_seconds: int,
        pbkdf2_iterations: int,
    ) -> None:
        self._database = database
        self._client = client
        self._store = MongoCommittedStore(
            environment, EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
        )
        self._queue = MongoRecoveryQueue(environment=environment, cooldown_seconds=cooldown_seconds)

    @property
    def committed_store(self) -> MongoCommittedStore:
        return self._store

    @property
    def recovery_queue(self) -> MongoRecoveryQueue:
        return self._queue

    async def open(self) -> None:
        """Bind the documents and create missing indexes; never drops an index."""
        try:
            await init_beanie(database=self._database, document_models=DOCUMENT_MODELS)
        except _TRANSIENT_ERRORS as exc:
            msg = f"MongoDB setup failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=False) from None

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
