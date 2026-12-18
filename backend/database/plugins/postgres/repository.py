"""PostgreSQL committed store, recovery queue and driver (SQLAlchemy 2.x + asyncpg)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import (
    DISPATCH_KINDS,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    EmailCampaignKind,
    RecoveryKind,
    RecoveryState,
)
from backend.database.envelope_store import (
    EnvelopeManifestStore,
    ManifestValues,
    RegistrationValues,
)
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    CLAIM_LOST_MESSAGE,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
    TargetedWriteUnavailableError,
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
from backend.database.relational import (
    assemble_entry,
    assemble_manifest,
    assemble_settings,
    canonical_settings_write,
    draw_row,
    participant_row,
    require_open_blob,
    settings_row,
)
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedEntry,
    EnvironmentSettings,
    ParticipantInput,
    canonical_storage_datetime,
)
from backend.security.crypto import decrypt_registration_contact, encrypt_registration_contact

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

    async def read_active_draw(self) -> DrawManifest | None:
        """Assemble the active target draw from readable relational rows."""
        async with _transaction(self._engine, _storage_errors) as conn:
            active_draw_id = await operations.read_active_draw_id(conn)
            if active_draw_id is None:
                return None
            stored_draw = await operations.read_draw_row(conn, active_draw_id)
            if stored_draw is None:
                raise ManifestImmutabilityError("Active relational draw row is missing.")
            participants = await operations.read_participant_rows(conn, active_draw_id)
            emails = await operations.read_campaign_rows(conn, active_draw_id)
        manifest = assemble_manifest(
            stored_draw,
            participants,
            emails,
            environment=AppEnv(self._environment),
        )
        if not manifest.verify_integrity():
            raise ManifestImmutabilityError("Stored relational draw failed integrity verification.")
        return manifest

    async def create_draw(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> None:
        """Insert an inactive draw and participants, then activate it in one final update."""
        environment = EnvironmentSettings.defaults(AppEnv(self._environment))
        async with _transaction(self._engine, _storage_errors) as conn:
            await operations.ensure_environment_row(conn, settings_row(environment))
            expected_active_draw_id = await operations.read_active_draw_id(conn)
        if expected_active_draw_id is not None and not force_reinitialize:
            raise ManifestOverwriteError("Active DrawManifest already exists.")
        async with _transaction(self._engine, _storage_errors) as conn:
            await operations.insert_draw_rows(
                conn,
                draw=draw_row(manifest),
                participants=[
                    participant_row(manifest.draw_id, entry) for entry in manifest.entries
                ],
            )
        await self._activate_draw(manifest.draw_id, expected_active_draw_id=expected_active_draw_id)

    async def _activate_draw(self, draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Conditionally publish one fully inserted draw as the environment's active draw."""
        async with _transaction(self._engine, _storage_errors) as conn:
            activated = await operations.activate_draw(
                conn,
                draw_id,
                expected_active_draw_id=expected_active_draw_id,
            )
        if not activated:
            raise ManifestOverwriteError("The active draw changed before activation.")

    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Atomically update three participant rows and the draw seal in one transaction."""
        original_entries = {entry.giver_id: entry for entry in original.entries}
        updated_entries = {entry.giver_id: entry for entry in updated.entries}
        async with _transaction(self._engine, _storage_errors) as conn:
            for giver_id in selected:
                before = participant_row(original.draw_id, original_entries[giver_id])
                after = participant_row(updated.draw_id, updated_entries[giver_id])
                mutable_fields = {
                    "pairing_for_giver": after["pairing_for_giver"],
                    "pairing_for_organizer": after["pairing_for_organizer"],
                    "commitment_salt": after["commitment_salt"],
                    "commitment_hash": after["commitment_hash"],
                }
                if not await operations.compare_and_swap_pairing(
                    conn,
                    draw_id=original.draw_id,
                    giver_id=giver_id,
                    expected=before,
                    updated=mutable_fields,
                ):
                    raise ManifestOverwriteError("The draw changed. Preview again.")
            current = draw_row(updated)
            seal_fields = {
                "manifest_hash": current["manifest_hash"],
                "initial_manifest_hash": current["initial_manifest_hash"],
                "proof": current["proof"],
            }
            if not await operations.compare_and_swap_draw_seal(
                conn,
                draw_id=original.draw_id,
                expected_manifest_hash=original.manifest_hash,
                updated=seal_fields,
            ):
                raise ManifestOverwriteError("The draw changed. Preview again.")

    async def mark_fallback_sent(
        self, draw_id: str, giver_ids: Sequence[str], sent_at_iso: str
    ) -> None:
        """Mark only still-pending selected participants as fallback sent."""
        async with _transaction(self._engine, _storage_errors) as conn:
            if not await operations.participant_ids_exist(conn, draw_id, giver_ids):
                raise TargetedWriteUnavailableError("Relational participant rows are unavailable.")
            await operations.mark_fallback_participants_sent(
                conn, draw_id, giver_ids, datetime.fromisoformat(sent_at_iso)
            )

    async def reset_participant_status(
        self,
        draw_id: str,
        *,
        giver_ids: Sequence[str] | None,
        only_fallback_sent: bool,
    ) -> None:
        """Reset selected participant status fields without changing pairings."""
        async with _transaction(self._engine, _storage_errors) as conn:
            if giver_ids is not None and not await operations.participant_ids_exist(
                conn, draw_id, giver_ids
            ):
                raise TargetedWriteUnavailableError("Relational participant rows are unavailable.")
            await operations.reset_participant_status(
                conn,
                draw_id,
                giver_ids=giver_ids,
                only_fallback_sent=only_fallback_sent,
            )

    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Atomically persist one reveal on the relational participant row."""
        async with _transaction(self._engine, _storage_errors) as conn:
            if not await operations.participant_ids_exist(conn, draw_id, [giver_id]):
                raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
            written = await operations.record_participant_reveal(
                conn, draw_id, giver_id, datetime.fromisoformat(revealed_at_iso)
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_participant_row(conn, draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        return assemble_entry(row)

    async def record_dispatch(
        self,
        draw_id: str,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Atomically persist one participant dispatch answer."""
        async with _transaction(self._engine, _storage_errors) as conn:
            if not await operations.participant_ids_exist(conn, draw_id, [giver_id]):
                raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
            written = await operations.record_participant_dispatch(
                conn,
                draw_id,
                giver_id,
                dispatched=dispatched,
                updated_at=datetime.fromisoformat(updated_at_iso),
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_participant_row(conn, draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        return assemble_entry(row)

    async def record_campaign_result(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Upsert campaign rows and targeted participant fields in one transaction."""
        del manual
        giver_ids = tuple(dict.fromkeys((*delivery.sent, *delivery.failed)))
        recorded_at = datetime.fromisoformat(delivery.recorded_at)
        async with _transaction(self._engine, _storage_errors) as conn:
            if not await operations.participant_ids_exist(conn, draw_id, giver_ids):
                raise TargetedWriteUnavailableError("Relational participant rows are unavailable.")
            if previous is not None and not await operations.campaign_result_matches_previous(
                conn, draw_id, kind, previous
            ):
                raise ManifestOverwriteError("The campaign changed before the result write.")
            for giver_id in delivery.sent:
                await operations.upsert_campaign_result(
                    conn,
                    draw_id=draw_id,
                    kind=kind,
                    giver_id=giver_id,
                    state=RecoveryState.SENT,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
            for giver_id in delivery.failed:
                await operations.upsert_campaign_result(
                    conn,
                    draw_id=draw_id,
                    kind=kind,
                    giver_id=giver_id,
                    state=RecoveryState.FAILED,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
            if kind in DISPATCH_KINDS:
                await operations.mark_campaign_dispatch_requested(
                    conn,
                    draw_id,
                    delivery.sent,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
            if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
                await operations.mark_campaign_fallback_sent(
                    conn, draw_id, delivery.sent, recorded_at
                )

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read and decrypt relational signup rows plus the persisted open flag."""
        async with _transaction(self._engine, _storage_errors) as conn:
            rows = await operations.read_relational_registrations(conn)
            settings_row_value = await operations.read_environment_settings(conn)
        contacts = await asyncio.gather(
            *(
                asyncio.to_thread(
                    decrypt_registration_contact,
                    require_open_blob(row["sealed_contact"]),
                    self._codec._master_key,
                    environment=AppEnv(self._environment),
                    giver_id=str(row["giver_id"]),
                    iterations=self._codec._iterations,
                )
                for row in rows
            )
        )
        participants = [
            ParticipantInput(
                giver_id=str(row["giver_id"]),
                name=str(row["name"]),
                email=str(row["email"]),
                **contact.model_dump(),
            )
            for row, contact in zip(rows, contacts, strict=True)
        ]
        is_open = (
            bool(settings_row_value["values"].get("registration_open"))
            if settings_row_value is not None
            else None
        )
        return participants, is_open

    async def write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Replace relational signup rows and persist the open flag in one transaction."""
        blobs = await asyncio.gather(
            *(
                asyncio.to_thread(
                    encrypt_registration_contact,
                    participant,
                    self._codec._master_key,
                    environment=AppEnv(self._environment),
                    iterations=self._codec._iterations,
                )
                for participant in participants
            )
        )
        now = canonical_storage_datetime(datetime.now(UTC))
        async with _transaction(self._engine, _storage_errors) as conn:
            existing = await operations.read_relational_registrations(conn)
            registered_at = {str(row["giver_id"]): row["registered_at"] for row in existing}
            rows = [
                {
                    "giver_id": participant.giver_id,
                    "name": participant.name,
                    "email": participant.email,
                    "sealed_contact": bytes.fromhex(
                        blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex
                    ),
                    "registered_at": registered_at.get(participant.giver_id, now),
                }
                for participant, blob in zip(participants, blobs, strict=True)
            ]
            await operations.replace_relational_registrations(conn, rows)
            current_row = await operations.read_environment_settings(conn)
            current = (
                assemble_settings(current_row, environment=AppEnv(self._environment))
                if current_row
                else EnvironmentSettings.defaults(AppEnv(self._environment))
            )
            desired = EnvironmentSettings.model_validate(
                current.model_dump() | {"registration_open": registration_open, "updated_at": now}
            )
            written = await operations.write_environment_settings(
                conn,
                settings_row(desired),
                expected_updated_at=current.updated_at if current_row else None,
            )
            if not written:
                raise ManifestOverwriteError("Environment settings changed concurrently.")

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read and validate the stored runtime settings for this environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_environment_settings(conn)
        return assemble_settings(row, environment=AppEnv(self._environment)) if row else None

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Insert or conditionally replace runtime settings without racing newer values."""
        canonical = canonical_settings_write(settings, expected_updated_at)
        expected_version = (
            canonical_storage_datetime(expected_updated_at)
            if expected_updated_at is not None
            else None
        )
        async with _transaction(self._engine, _storage_errors) as conn:
            written = await operations.write_environment_settings(
                conn,
                settings_row(canonical),
                expected_updated_at=expected_version,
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
