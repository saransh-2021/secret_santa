"""PostgreSQL committed store, recovery queue and driver (SQLAlchemy 2.x + asyncpg)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    DISPATCH_KINDS,
    POSTGRES_CHANGE_CHANNEL_PREFIX,
    POSTGRES_LISTEN_RECONNECT_SECONDS,
    RECEIPT_KINDS,
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    RecoveryKind,
    RecoveryState,
)
from backend.database.exceptions import (
    CLAIM_LOST_MESSAGE,
    CampaignConflictError,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
    TargetedWriteUnavailableError,
    ThankYouAlreadySubmittedError,
    translate_queue_errors,
    translate_storage_errors,
)
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseChangeCallback,
    DatabaseDriver,
    EmailRequest,
    QueueSummary,
    RecoveryQueueRepository,
    StoredRegistrationAuth,
    pin_digest,
    utc_now_milliseconds,
)
from backend.database.plugins.postgres import operations
from backend.database.plugins.postgres.connection import connect_postgres_listener
from backend.database.plugins.postgres.models import Base
from backend.database.relational import (
    assemble_entry,
    assemble_manifest,
    assemble_settings,
    assemble_thank_you_record,
    draw_row,
    normalize_registration_write_rows,
    participant_row,
    prepare_settings_write,
    registration_write_participants,
    require_open_blob,
    settings_rows,
    thank_you_row,
)
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedEntry,
    EncryptedThankYouRecord,
    EnvironmentSettings,
    ParticipantInput,
    ThankYouSubmissionResult,
    canonical_storage_datetime,
)
from backend.security.crypto import decrypt_registration_contact, encrypt_registration_contact

logger = logging.getLogger(__name__)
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


class PostgresCommittedStore(CommittedManifestStore):
    """Read and write focused PostgreSQL rows without an in-memory manifest cache."""

    def __init__(
        self,
        engine: AsyncEngine,
        environment: AppEnv,
        *,
        master_encryption_key: str,
        pbkdf2_iterations: int,
    ) -> None:
        """Bind focused relational storage to an engine and encryption parameters."""
        self._engine = engine
        self._environment = environment.value
        self._channel = f"{POSTGRES_CHANGE_CHANNEL_PREFIX}{self._environment}"
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations

    @asynccontextmanager
    async def _write_transaction(
        self, domain: DatabaseChangeDomain
    ) -> AsyncGenerator[AsyncConnection, None]:
        """Run one write transaction, emit pg_notify, and notify in-process listeners on commit."""
        async with _transaction(self._engine, _storage_errors) as conn:
            yield conn
            await operations.notify_change(conn, self._channel, domain.value)
        self._notify_change(domain)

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
            await operations.ensure_environment_rows(
                conn,
                [dict(row) for row in settings_rows(environment, 1)],
            )
            expected_active_draw_id = await operations.read_active_draw_id(conn)
        if expected_active_draw_id is not None and not force_reinitialize:
            raise ManifestOverwriteError("Active DrawManifest already exists.")
        async with _transaction(self._engine, _storage_errors) as conn:
            if force_reinitialize and expected_active_draw_id == manifest.draw_id:
                await operations.delete_draw_rows(conn, manifest.draw_id)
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
            if activated:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.MANIFEST.value
                )
        if not activated:
            raise ManifestOverwriteError("The active draw changed before activation.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Atomically update three participant rows and the draw seal in one transaction."""
        original_entries = {entry.giver_id: entry for entry in original.entries}
        updated_entries = {entry.giver_id: entry for entry in updated.entries}
        async with self._write_transaction(DatabaseChangeDomain.MANIFEST) as conn:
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
        async with self._write_transaction(DatabaseChangeDomain.MANIFEST) as conn:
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
        async with self._write_transaction(DatabaseChangeDomain.MANIFEST) as conn:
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
            if written:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.MANIFEST.value
                )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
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
        dispatched: bool | None,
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
                updated_at=(None if dispatched is None else datetime.fromisoformat(updated_at_iso)),
            )
            if written:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.MANIFEST.value
                )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_participant_row(conn, draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        return assemble_entry(row)

    async def record_receipt(
        self,
        draw_id: str,
        giver_id: str,
        *,
        received: bool | None,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Persist a receipt answer, rejecting No or Unanswered after thank-you submission."""
        async with _transaction(self._engine, _storage_errors) as conn:
            if not await operations.participant_ids_exist(conn, draw_id, [giver_id]):
                raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
            if received is not True and await operations.read_thank_you_record(
                conn, draw_id, giver_id
            ):
                raise ThankYouAlreadySubmittedError()
            written = await operations.record_participant_receipt(
                conn,
                draw_id,
                giver_id,
                received=received,
                updated_at=(None if received is None else datetime.fromisoformat(updated_at_iso)),
            )
            if written:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.MANIFEST.value
                )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_participant_row(conn, draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
        return assemble_entry(row)

    async def record_positive_receipt_thank_you(
        self,
        draw_id: str,
        giver_id: str,
        *,
        thank_you: EncryptedThankYouRecord,
        updated_at_iso: str,
        queue_scope: str,
    ) -> ThankYouSubmissionResult:
        """Idempotently commit the first thank-you record and queue intent with receipt Yes."""
        updated_at = datetime.fromisoformat(updated_at_iso)
        queued_at = int(time.time())
        expires_at = queued_at + RECOVERY_QUEUE_TTL_SECONDS
        async with _transaction(self._engine, _storage_errors) as conn:
            written = await operations.record_first_positive_receipt(
                conn, draw_id, giver_id, updated_at=updated_at
            )
            if not written:
                raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
            existing = await operations.read_thank_you_record(conn, draw_id, giver_id)
            row = await operations.read_participant_row(conn, draw_id, giver_id)
            if row is None:
                raise TargetedWriteUnavailableError("Relational participant row is unavailable.")
            created = existing is None
            if created:
                await operations.insert_thank_you_record(conn, thank_you_row(thank_you))
                await operations.insert_thank_you_queue_intent(
                    conn,
                    scope=queue_scope,
                    giver_id=giver_id,
                    ready_at=queued_at,
                    expires_at=expires_at,
                )
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.MANIFEST.value
                )
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if created:
            self._notify_change(DatabaseChangeDomain.MANIFEST)
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return ThankYouSubmissionResult(receipt=assemble_entry(row), created=created)

    async def read_thank_you(
        self, draw_id: str, recipient_giver_id: str
    ) -> EncryptedThankYouRecord | None:
        """Read one encrypted aggregate without touching ordinary participant responses."""
        async with _transaction(self._engine, _storage_errors) as conn:
            row = await operations.read_thank_you_record(conn, draw_id, recipient_giver_id)
        return assemble_thank_you_record(row) if row is not None else None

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
        async with self._write_transaction(DatabaseChangeDomain.MANIFEST) as conn:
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
            if kind in RECEIPT_KINDS:
                await operations.mark_campaign_receipt_requested(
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

    async def read_registration_auth_rows(
        self,
    ) -> tuple[list[StoredRegistrationAuth], bool | None]:
        """Read and decrypt signup rows with private verifier and timestamp state."""
        async with _transaction(self._engine, _storage_errors) as conn:
            rows = await operations.read_relational_registrations(conn)
            settings_rows_value = await operations.read_environment_settings(conn)
        contacts = await asyncio.gather(
            *(
                asyncio.to_thread(
                    decrypt_registration_contact,
                    require_open_blob(row["sealed_contact"]),
                    self._master_encryption_key,
                    environment=AppEnv(self._environment),
                    giver_id=str(row["giver_id"]),
                    iterations=self._pbkdf2_iterations,
                )
                for row in rows
            )
        )
        auth_rows = [
            StoredRegistrationAuth(
                participant=ParticipantInput(
                    giver_id=str(row["giver_id"]),
                    name=str(row["name"]),
                    email=str(row["email"]),
                    **contact.model_dump(),
                ),
                pin_verifier=(
                    bytes(row["pin_verifier"]) if row["pin_verifier"] is not None else None
                ),
                registered_at=canonical_storage_datetime(row["registered_at"]),
            )
            for row, contact in zip(rows, contacts, strict=True)
        ]
        is_open = (
            assemble_settings(
                settings_rows_value, environment=AppEnv(self._environment)
            ).registration_open
            if settings_rows_value
            else None
        )
        return auth_rows, is_open

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read and decrypt relational signup rows plus the persisted open flag."""
        auth_rows, is_open = await self.read_registration_auth_rows()
        return [row.participant for row in auth_rows], is_open

    async def read_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str, str], ...], bool | None]:
        """Read `(giver_id, name, registered_at_iso)` 3-tuples without contact decryption."""
        async with _transaction(self._engine, _storage_errors) as conn:
            rows = await operations.read_registration_metadata(conn)
            settings_rows_value = await operations.read_environment_settings(conn)
        metadata = tuple(
            (giver_id, name, canonical_storage_datetime(registered_at).isoformat())
            for giver_id, name, registered_at in rows
        )
        is_open = (
            assemble_settings(
                settings_rows_value, environment=AppEnv(self._environment)
            ).registration_open
            if settings_rows_value
            else None
        )
        return metadata, is_open

    async def write_registrations(
        self,
        participants: Sequence[ParticipantInput | StoredRegistrationAuth],
        *,
        registration_open: bool,
        expected_updated_at: datetime | None = None,
        clear_pin_verifiers: bool = False,
    ) -> None:
        """Replace signup rows and open state, optionally clearing PIN verifiers."""
        plain_participants = registration_write_participants(participants)
        blobs = await asyncio.gather(
            *(
                asyncio.to_thread(
                    encrypt_registration_contact,
                    participant,
                    self._master_encryption_key,
                    environment=AppEnv(self._environment),
                    iterations=self._pbkdf2_iterations,
                )
                for participant in plain_participants
            )
        )
        now = canonical_storage_datetime(datetime.now(UTC))
        async with _transaction(self._engine, _storage_errors) as conn:
            existing = await operations.read_relational_registrations(conn)
            existing_registered_at = {
                str(row["giver_id"]): row["registered_at"] for row in existing
            }
            existing_pin_verifier = {str(row["giver_id"]): row["pin_verifier"] for row in existing}
            normalized = normalize_registration_write_rows(
                participants,
                existing_registered_at=existing_registered_at,
                existing_pin_verifiers=existing_pin_verifier,
                now=now,
                clear_pin_verifiers=clear_pin_verifiers,
            )
            rows = []
            for normalized_row, blob in zip(normalized, blobs, strict=True):
                participant = normalized_row.participant
                rows.append(
                    {
                        "giver_id": participant.giver_id,
                        "name": participant.name,
                        "email": participant.email,
                        "sealed_contact": bytes.fromhex(
                            blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex
                        ),
                        "pin_verifier": normalized_row.pin_verifier,
                        "registered_at": normalized_row.registered_at,
                    }
                )
            await operations.replace_relational_registrations(conn, rows)
            current_rows = await operations.read_environment_settings(conn)
            current = (
                assemble_settings(current_rows, environment=AppEnv(self._environment))
                if current_rows
                else EnvironmentSettings.defaults(AppEnv(self._environment))
            )
            desired = EnvironmentSettings.model_validate(
                current.model_dump() | {"registration_open": registration_open, "updated_at": now}
            )
            expected_version = (
                canonical_storage_datetime(expected_updated_at)
                if expected_updated_at is not None
                else current.updated_at
                if current_rows
                else None
            )
            prepared = prepare_settings_write(
                desired,
                current_rows,
                expected_updated_at=expected_version,
            )
            written = await operations.write_environment_settings(
                conn,
                [dict(row) for row in prepared.rows],
                expected_updated_at=prepared.expected_updated_at,
            )
            if not written:
                raise ManifestOverwriteError("Environment settings changed concurrently.")
            await operations.notify_change(
                conn, self._channel, DatabaseChangeDomain.REGISTRATIONS.value
            )
        self._notify_change(DatabaseChangeDomain.REGISTRATIONS)

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read and validate the stored runtime settings for this environment."""
        async with _transaction(self._engine, _storage_errors) as conn:
            rows = await operations.read_environment_settings(conn)
        return assemble_settings(rows, environment=AppEnv(self._environment)) if rows else None

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Insert or conditionally replace runtime settings without racing newer values."""
        async with _transaction(self._engine, _storage_errors) as read_conn:
            existing_rows = await operations.read_environment_settings(read_conn)
        prepared = prepare_settings_write(
            settings,
            existing_rows,
            expected_updated_at=expected_updated_at,
        )
        async with _transaction(self._engine, _storage_errors) as conn:
            written = await operations.write_environment_settings(
                conn,
                [dict(row) for row in prepared.rows],
                expected_updated_at=prepared.expected_updated_at,
            )
            if written:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.SETTINGS.value
                )
        if not written:
            raise ManifestOverwriteError("Environment settings changed concurrently.")
        self._notify_change(DatabaseChangeDomain.SETTINGS)

    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the active worker through the versioned settings store."""
        current = await self.read_environment_settings()
        if current is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        desired = current.model_copy(
            update={
                "email_worker_plugin": plugin,
                "email_worker_checked_at": utc_now_milliseconds(),
            }
        )
        await self.write_environment_settings(desired, expected_updated_at=current.updated_at)

    async def check_out(self) -> None:
        """Clear the active worker heartbeat through the versioned settings store."""
        current = await self.read_environment_settings()
        if current is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        desired = current.model_copy(update={"email_worker_checked_at": None})
        await self.write_environment_settings(desired, expected_updated_at=current.updated_at)


class PostgresRecoveryQueue(RecoveryQueueRepository):
    """Short transactions only; never holds a database lock while mail is being sent."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        environment: AppEnv,
        cooldown_seconds: int,
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Bind the queue to an engine, environment, cooldown and retention policy."""
        super().__init__(
            environment=environment,
            cooldown_seconds=cooldown_seconds,
            retention_seconds=retention_seconds,
        )
        self._engine = engine
        self._channel = f"{POSTGRES_CHANGE_CHANNEL_PREFIX}{environment.value}"

    def _transaction(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """Open one short transaction that translates queue errors."""
        return _transaction(self._engine, _queue_errors)

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with self._transaction() as conn:
            await operations.record_check_in(
                conn, self.scope(manifest), int(time.time()), self.retention_seconds
            )
            await operations.notify_change(conn, self._channel, DatabaseChangeDomain.QUEUE.value)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Return queue counts by kind and state, plus the last worker check-in."""
        now = int(time.time())
        async with self._transaction() as conn:
            rows, checked_at = await operations.summary_rows(conn, self.scope(manifest), now)
        summary = QueueSummary.from_rows(
            ((str(k), str(s), int(c), int(f)) for k, s, c, f in rows),
            now=now,
            checked_at=checked_at,
        )
        return QueueSummary(
            counts=summary.counts,
            oldest_pending=summary.oldest_pending,
            checked_at=summary.checked_at,
            review_jobs=tuple(await self.review_jobs(manifest)),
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
            enqueued = await operations.enqueue_request(
                conn, key, now, now + self.retention_seconds
            )
            if enqueued:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if enqueued:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return enqueued

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return one batch of requests that are ready to send."""
        scope = self.scope(manifest)
        async with self._transaction() as conn:
            rows = await operations.ready_requests(
                conn, scope, int(time.time()), retry_failed=retry_failed
            )
        return [EmailRequest(scope, giver_id, kind) for giver_id, kind in rows]

    async def enqueue_campaign(
        self,
        manifest: DrawManifest,
        *,
        giver_ids: Sequence[str],
        kind: EmailCampaignKind,
        arrival_date_label: str = "",
        include_revealed: bool = False,
    ) -> int:
        """Queue a fresh campaign in one transaction, refusing active duplicate work."""
        unique_ids = self.campaign_targets(manifest, giver_ids)
        if not unique_ids:
            return 0
        now = utc_now_milliseconds()
        async with self._transaction() as conn:
            if await operations.active_campaign_exists(
                conn, manifest.draw_id, unique_ids, kind.value, now
            ):
                raise CampaignConflictError("Campaign delivery is already pending.")
            queued = 0
            for giver_id in unique_ids:
                if not await operations.enqueue_campaign_request(
                    conn,
                    draw_id=manifest.draw_id,
                    giver_id=giver_id,
                    kind=kind.value,
                    now=now,
                    expires_at=now + timedelta(seconds=self.retention_seconds),
                    arrival_date_label=arrival_date_label,
                    include_revealed=include_revealed,
                ):
                    raise CampaignConflictError("Campaign delivery changed while queuing.")
                queued += 1
            if queued > 0:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if queued > 0:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return queued

    async def ready_jobs(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return recovery jobs first and fill the remaining batch with campaigns."""
        recovery = await self.pending(manifest, retry_failed=retry_failed)
        remaining = RECOVERY_BATCH_SIZE - len(recovery)
        if remaining <= 0:
            return recovery
        now = utc_now_milliseconds()
        async with self._transaction() as conn:
            rows = await operations.ready_campaign_requests(
                conn, manifest.draw_id, now, retry_failed=retry_failed
            )
        campaigns = [
            EmailRequest(
                self.scope(manifest),
                str(giver_id),
                EmailCampaignKind(str(kind)),
                draw_id=manifest.draw_id,
                arrival_date_label=str(arrival_date_label or ""),
                include_revealed=bool(include_revealed),
            )
            for giver_id, kind, arrival_date_label, include_revealed in rows[:remaining]
        ]
        return [*recovery, *campaigns]

    async def campaign_retry_at(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> datetime | None:
        """Return the latest row update token for an explicit campaign retry."""
        async with self._transaction() as conn:
            return await operations.campaign_retry_timestamp(conn, manifest.draw_id, kind.value)

    async def campaign_targets_since(
        self,
        manifest: DrawManifest,
        kind: EmailCampaignKind,
        started_at: datetime,
    ) -> tuple[str, ...]:
        """Return exact campaign targets queued after one scheduler claim started."""
        async with self._transaction() as conn:
            return await operations.campaign_targets_since(
                conn, manifest.draw_id, kind.value, started_at
            )

    async def failed_campaign_targets(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[str, ...]:
        """Return confirmed failed campaign targets in stable order."""
        async with self._transaction() as conn:
            targets = await operations.failed_campaign_targets(
                conn, manifest.draw_id, kind.value, utc_now_milliseconds()
            )
        return tuple(targets)

    async def has_active_campaign(self, manifest: DrawManifest, kind: EmailCampaignKind) -> bool:
        """Return whether a pending or active lease blocks pairing writes."""
        async with self._transaction() as conn:
            return await operations.has_active_campaign(
                conn, manifest.draw_id, kind.value, utc_now_milliseconds()
            )

    async def campaign_progress(
        self, manifest: DrawManifest
    ) -> dict[EmailCampaignKind, dict[str, object]]:
        """Group normalized campaign rows into UI-safe progress counts."""
        progress: dict[EmailCampaignKind, dict[str, object]] = {}
        async with self._transaction() as conn:
            rows = await operations.campaign_progress_rows(
                conn, manifest.draw_id, utc_now_milliseconds()
            )
        review_jobs = await self.review_jobs(manifest)
        for kind_value, state_value, count, updated_at, arrival, include_revealed in rows:
            kind = EmailCampaignKind(str(kind_value))
            item = progress.setdefault(
                kind,
                {
                    "queued_count": 0,
                    "sending_count": 0,
                    "skipped_count": 0,
                    "arrival_date_label": str(arrival or ""),
                    "include_revealed": bool(include_revealed),
                    "recorded_at": updated_at.isoformat() if updated_at is not None else None,
                },
            )
            state = RecoveryState(str(state_value))
            if state == RecoveryState.PENDING:
                item["queued_count"] = int(count)
            elif state == RecoveryState.SENDING:
                item["sending_count"] = int(count)
            elif state == RecoveryState.SKIPPED:
                item["skipped_count"] = int(count)
        for kind in progress:
            progress[kind]["needs_review"] = [
                job.giver_id
                for job in review_jobs
                if job.kind == kind and job.draw_id == manifest.draw_id
            ]
            progress[kind]["failed"] = list(await self.failed_campaign_targets(manifest, kind))
        return progress

    async def retry_campaign(
        self,
        manifest: DrawManifest,
        *,
        kind: EmailCampaignKind,
        giver_ids: Sequence[str],
        retry_at: datetime,
    ) -> int:
        """Requeue unchanged failed or expired campaign rows only."""
        unique_ids = self.campaign_targets(manifest, giver_ids)
        if not unique_ids:
            return 0
        now = utc_now_milliseconds()
        async with self._transaction() as conn:
            matched = await operations.retry_campaign_requests(
                conn,
                draw_id=manifest.draw_id,
                kind=kind.value,
                giver_ids=unique_ids,
                retry_at=retry_at,
                now=now,
                expires_at=now + timedelta(seconds=self.retention_seconds),
            )
            if matched > 0:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if matched > 0:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return matched

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Reserve a recovery or campaign request for this worker."""
        now = utc_now_milliseconds()
        claim = uuid4().hex
        if isinstance(job.kind, EmailCampaignKind):
            if job.draw_id is None:
                return None
            async with self._transaction() as conn:
                claimed = await operations.claim_campaign_request(
                    conn,
                    draw_id=job.draw_id,
                    giver_id=job.giver_id,
                    kind=job.kind.value,
                    claim=claim,
                    now=now,
                    lease_until=now + timedelta(seconds=RECOVERY_CLAIM_SECONDS),
                    retry_failed=retry_failed,
                )
                if claimed:
                    await operations.notify_change(
                        conn, self._channel, DatabaseChangeDomain.QUEUE.value
                    )
        else:
            key = {"scope": job.scope, "giver_id": job.giver_id, "kind": job.kind.value}
            unix_now = int(now.timestamp())
            async with self._transaction() as conn:
                claimed = await operations.claim_request(
                    conn,
                    key,
                    claim,
                    unix_now,
                    unix_now + RECOVERY_CLAIM_SECONDS,
                    retry_failed=retry_failed,
                )
                if claimed:
                    await operations.notify_change(
                        conn, self._channel, DatabaseChangeDomain.QUEUE.value
                    )
        if claimed:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return claim if claimed else None

    async def finish(
        self,
        claim: str,
        *,
        sent: bool,
        state: RecoveryState | None = None,
        token: str = "",
        pin_until: int = 0,
    ) -> None:
        """Record the send outcome for a claim; raise if the claim was lost."""
        now = utc_now_milliseconds()
        values = self.finish_values(
            sent=sent and state != RecoveryState.SKIPPED,
            token=token,
            pin_until=pin_until,
            now=int(now.timestamp()),
        )
        async with self._transaction() as conn:
            finished = await operations.finish_request(conn, claim, values)
            if not finished:
                outcome = state or (RecoveryState.SENT if sent else RecoveryState.FAILED)
                finished = await operations.finish_campaign_request(
                    conn,
                    claim,
                    {
                        "state": outcome.value,
                        "claim": None,
                        "ready_at": now,
                        "expires_at": now + timedelta(seconds=self.retention_seconds),
                        "sent_at": now if outcome == RecoveryState.SENT else None,
                        "updated_at": now,
                    },
                )
            if finished:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest before returning an external claim."""
        async with self._transaction() as conn:
            stored = await operations.store_claim_token(conn, claim, pin_digest(token), pin_until)
            if stored:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if not stored:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def review_jobs(self, manifest: DrawManifest) -> list[EmailRequest]:
        """Return unexpired recovery and campaign jobs with uncertain outcomes."""
        now = utc_now_milliseconds()
        async with self._transaction() as conn:
            recovery = await operations.review_recovery_requests(
                conn, self.scope(manifest), int(now.timestamp())
            )
            campaigns = await operations.review_campaign_requests(conn, manifest.draw_id, now)
        return [
            *(EmailRequest(self.scope(manifest), giver_id, kind) for giver_id, kind in recovery),
            *(
                EmailRequest(
                    self.scope(manifest),
                    str(giver_id),
                    EmailCampaignKind(str(kind)),
                    draw_id=manifest.draw_id,
                    arrival_date_label=str(arrival_date_label or ""),
                    include_revealed=bool(include_revealed),
                )
                for giver_id, kind, arrival_date_label, include_revealed in campaigns
            ),
        ]

    async def claim_review(self, job: EmailRequest) -> str | None:
        """Reserve one review job for an organizer decision."""
        now = utc_now_milliseconds()
        claim = uuid4().hex
        async with self._transaction() as conn:
            if isinstance(job.kind, EmailCampaignKind):
                if job.draw_id is None:
                    return None
                claimed = await operations.claim_review_campaign_request(
                    conn,
                    draw_id=job.draw_id,
                    giver_id=job.giver_id,
                    kind=job.kind.value,
                    claim=claim,
                    now=now,
                    lease_until=now + timedelta(seconds=RECOVERY_CLAIM_SECONDS),
                )
            else:
                claimed = await operations.claim_review_request(
                    conn,
                    {
                        "scope": job.scope,
                        "giver_id": job.giver_id,
                        "kind": job.kind.value,
                    },
                    claim,
                    int(now.timestamp()),
                    int(now.timestamp()) + RECOVERY_CLAIM_SECONDS,
                )
            if claimed:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if claimed:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return claim if claimed else None

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an organizer review as explicitly sent or pending retry."""
        now = utc_now_milliseconds()
        campaign_values, recovery_values = self.review_values(action, now)
        async with self._transaction() as conn:
            finished = await operations.finish_review_campaign_request(conn, claim, campaign_values)
            if not finished:
                finished = await operations.finish_review_recovery_request(
                    conn, claim, recovery_values
                )
            if finished:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use up a one-time PIN token once and return its giver id, or None."""
        async with self._transaction() as conn:
            giver_id = await operations.consume_pin_digest(
                conn, self.scope(manifest), pin_digest(token), int(time.time())
            )
            if giver_id is not None:
                await operations.notify_change(
                    conn, self._channel, DatabaseChangeDomain.QUEUE.value
                )
        if giver_id is not None:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return giver_id


def _parse_change_domain(payload: str) -> DatabaseChangeDomain:
    """Map a PostgreSQL NOTIFY payload to a typed change domain."""
    try:
        return DatabaseChangeDomain(payload)
    except ValueError:
        return DatabaseChangeDomain.MANIFEST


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
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
        listener_connector: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        """Build the committed store and recovery queue on one shared engine."""
        self._engine = engine
        self._channel = f"{POSTGRES_CHANGE_CHANNEL_PREFIX}{environment.value}"
        self._listener_connector = listener_connector
        self._schema_lock = asyncio.Lock()
        self._store = PostgresCommittedStore(
            engine,
            environment,
            master_encryption_key=master_encryption_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        self._queue = PostgresRecoveryQueue(
            engine,
            environment=environment,
            cooldown_seconds=cooldown_seconds,
            retention_seconds=retention_seconds,
        )

    @property
    def committed_store(self) -> PostgresCommittedStore:
        """Return the store that holds the draw and signups."""
        return self._store

    @property
    def recovery_queue(self) -> PostgresRecoveryQueue:
        """Return the queue that holds participant email requests."""
        return self._queue

    @asynccontextmanager
    async def subscribe_changes(self, callback: DatabaseChangeCallback) -> AsyncIterator[None]:
        """Hold one dedicated asyncpg LISTEN connection while organizer streams are open."""
        connector = self._listener_connector
        if connector is None:
            if self._engine.dialect.name != "postgresql":
                yield
                return
            connector = partial(connect_postgres_listener, self._engine.url)

        ready = asyncio.Event()
        stop = asyncio.Event()

        def _on_notify(_conn: object, _pid: int, _channel: str, payload: str) -> None:
            """Forward a parsed PostgreSQL change notification to the listener."""
            callback(_parse_change_domain(payload))

        async def _close_listener(conn: Any, terminated_cb: Any) -> None:
            """Remove listener and termination callbacks, then close the connection."""
            with contextlib.suppress(asyncpg.PostgresError, OSError, TimeoutError):
                conn.remove_termination_listener(terminated_cb)
            with contextlib.suppress(asyncpg.PostgresError, OSError, TimeoutError):
                await asyncio.wait_for(
                    conn.remove_listener(self._channel, _on_notify),
                    timeout=DATABASE_COMMAND_TIMEOUT_SECONDS,
                )
            with contextlib.suppress(asyncpg.PostgresError, OSError, TimeoutError):
                await conn.close(timeout=DATABASE_CONNECT_TIMEOUT_SECONDS)

        async def _supervise() -> None:
            """Reconnect the listener until stop is requested."""
            reconnected = False
            while not stop.is_set():
                conn: Any = None
                terminated = asyncio.Event()

                def _on_terminated(_conn: object, *, event: asyncio.Event = terminated) -> None:
                    """Signal that the supervised listener connection terminated."""
                    event.set()

                try:
                    conn = await connector()
                    conn.add_termination_listener(_on_terminated)
                    await asyncio.wait_for(
                        conn.add_listener(self._channel, _on_notify),
                        timeout=DATABASE_COMMAND_TIMEOUT_SECONDS,
                    )
                    ready.set()
                    if reconnected:
                        callback(DatabaseChangeDomain.MANIFEST)
                    reconnected = True
                    stop_wait = asyncio.create_task(stop.wait())
                    term_wait = asyncio.create_task(terminated.wait())
                    try:
                        await asyncio.wait(
                            {stop_wait, term_wait},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for waiter in (stop_wait, term_wait):
                            waiter.cancel()
                        await asyncio.gather(stop_wait, term_wait, return_exceptions=True)
                except (asyncpg.PostgresError, OSError, TimeoutError):
                    logger.warning(
                        "PostgreSQL LISTEN connection interrupted; reconnecting.",
                        exc_info=True,
                    )
                    ready.set()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop.wait(), timeout=POSTGRES_LISTEN_RECONNECT_SECONDS
                        )
                finally:
                    if conn is not None:
                        await _close_listener(conn, _on_terminated)

        task = asyncio.create_task(_supervise())
        try:
            await ready.wait()
            yield
        finally:
            stop.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def open(self) -> None:
        """Create missing tables without starting a persistence worker."""
        async with self._schema_lock:
            try:
                async with self._engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
            except _TRANSIENT_ERRORS as exc:
                msg = f"PostgreSQL schema setup failed ({type(exc).__name__})."
                raise ManifestStorageError(msg, retryable=False) from None

    async def close(self) -> None:
        """Release pooled connections without flushing direct writes."""
        await self._engine.dispose()
