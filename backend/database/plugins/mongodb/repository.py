"""MongoDB committed store, recovery queue and driver (Beanie 2.2 + PyMongo async)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import ConfigurationError, DuplicateKeyError, OperationFailure, PyMongoError

from backend.constants import (
    DISPATCH_KINDS,
    MONGO_CHANGE_STREAM_MAX_AWAIT_MS,
    MONGO_CHANGE_STREAM_RECONNECT_SECONDS,
    MONGO_CHANGE_STREAM_UNSUPPORTED_CODES,
    RECEIPT_KINDS,
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_QUEUE_TTL_SECONDS,
    RECOVERY_WORKER_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    SETTINGS_REVISION_KEY,
    SETTINGS_TABLE,
    WATCHED_MONGO_COLLECTIONS,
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
    pin_digest,
    utc_now_milliseconds,
)
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import (
    DOCUMENT_MODELS,
    DrawDocument,
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
    RecoveryRequestDocument,
    RelationalRegistrationDocument,
    ThankYouDocument,
    ThankYouDocumentId,
    request_id,
)
from backend.database.relational import (
    assemble_entry,
    assemble_manifest,
    assemble_settings,
    assemble_thank_you_record,
    canonical_settings_write,
    draw_row,
    participant_row,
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
_TRANSIENT_ERRORS = (PyMongoError, OSError, TimeoutError)
_storage_errors = partial(
    translate_storage_errors,
    "MongoDB",
    transient=_TRANSIENT_ERRORS,
    permanent=(ConfigurationError, OperationFailure),
    duplicate=(DuplicateKeyError,),
)
_queue_errors = partial(translate_queue_errors, _TRANSIENT_ERRORS)


class MongoCommittedStore(CommittedManifestStore):
    """Read and write focused MongoDB documents without an in-memory manifest cache."""

    def __init__(
        self,
        environment: AppEnv,
        *,
        master_encryption_key: str,
        pbkdf2_iterations: int,
    ) -> None:
        """Bind focused relational storage to encryption parameters."""
        self._environment = environment.value
        self._master_encryption_key = master_encryption_key
        self._pbkdf2_iterations = pbkdf2_iterations

    async def read_active_draw(self) -> DrawManifest | None:
        """Assemble the active target draw from readable MongoDB documents."""
        async with _storage_errors():
            active_draw_id = await operations.read_active_draw_id()
            if active_draw_id is None:
                return None
            stored_draw = await operations.read_draw_document(active_draw_id)
            if stored_draw is None:
                raise ManifestImmutabilityError("Active relational draw document is missing.")
            participants = await operations.read_participant_documents(active_draw_id)
            emails = await operations.read_campaign_documents(active_draw_id)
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
        """Insert inactive draw documents, then activate them in one final update."""
        settings = EnvironmentSettings.defaults(AppEnv(self._environment))
        environment_documents = [
            EnvironmentDocument(id=row["key"], value=row["value"], updated_at=row["updated_at"])
            for row in settings_rows(settings, 1)
        ]
        draw_values = draw_row(manifest)
        draw_document = DrawDocument(id=draw_values.pop("draw_id"), **draw_values)
        participants = []
        for entry in manifest.entries:
            values = participant_row(manifest.draw_id, entry)
            participants.append(
                ParticipantDocument(
                    id=ParticipantDocumentId(
                        draw_id=values["draw_id"], giver_id=values["giver_id"]
                    ),
                    **values,
                )
            )
        async with _storage_errors():
            await operations.ensure_environment_documents(environment_documents)
            expected_active_draw_id = await operations.read_active_draw_id()
            if expected_active_draw_id is not None and not force_reinitialize:
                raise ManifestOverwriteError("Active DrawManifest already exists.")
            await operations.insert_draw_documents(draw_document, participants)
        await self._activate_draw(manifest.draw_id, expected_active_draw_id=expected_active_draw_id)

    async def _activate_draw(self, draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Conditionally publish one fully inserted draw as the environment's active draw."""
        async with _storage_errors():
            activated = await operations.activate_draw(
                draw_id,
                expected_active_draw_id=expected_active_draw_id,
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
        """Atomically swap three participant documents and the draw seal."""
        original_entries = {entry.giver_id: entry for entry in original.entries}
        updated_entries = {entry.giver_id: entry for entry in updated.entries}
        participant_updates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for giver_id in selected:
            expected = participant_row(original.draw_id, original_entries[giver_id])
            expected["_id"] = ParticipantDocumentId(
                draw_id=original.draw_id, giver_id=giver_id
            ).model_dump()
            after = participant_row(updated.draw_id, updated_entries[giver_id])
            participant_updates.append(
                (
                    expected,
                    {
                        "pairing_for_giver": after["pairing_for_giver"],
                        "pairing_for_organizer": after["pairing_for_organizer"],
                        "commitment_salt": after["commitment_salt"],
                        "commitment_hash": after["commitment_hash"],
                    },
                )
            )
        draw = draw_row(updated)
        draw_updates = {
            "manifest_hash": draw["manifest_hash"],
            "initial_manifest_hash": draw["initial_manifest_hash"],
            "proof": draw["proof"],
        }
        async with _storage_errors():
            await operations.swap_pairings_transactional(
                draw_id=original.draw_id,
                expected_manifest_hash=original.manifest_hash,
                selected=participant_updates,
                draw_updates=draw_updates,
            )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def mark_fallback_sent(
        self, draw_id: str, giver_ids: Sequence[str], sent_at_iso: str
    ) -> None:
        """Mark only still-pending selected participants as fallback sent."""
        async with _storage_errors():
            selected = list(giver_ids)
            if not await operations.participant_ids_exist(draw_id, selected):
                raise TargetedWriteUnavailableError("Relational participant rows are unavailable.")
            await operations.mark_fallback_participants_sent(
                draw_id, selected, datetime.fromisoformat(sent_at_iso)
            )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def reset_participant_status(
        self,
        draw_id: str,
        *,
        giver_ids: Sequence[str] | None,
        only_fallback_sent: bool,
    ) -> None:
        """Reset selected participant status fields without changing pairings."""
        async with _storage_errors():
            selected = list(giver_ids) if giver_ids is not None else None
            if selected is not None and not await operations.participant_ids_exist(
                draw_id, selected
            ):
                raise TargetedWriteUnavailableError("Relational participant rows are unavailable.")
            await operations.reset_participant_status(
                draw_id,
                giver_ids=selected,
                only_fallback_sent=only_fallback_sent,
            )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Atomically persist one reveal on the relational participant document."""
        async with _storage_errors():
            if not await operations.participant_ids_exist(draw_id, [giver_id]):
                raise TargetedWriteUnavailableError(
                    "Relational participant document is unavailable."
                )
            written = await operations.record_participant_reveal(
                draw_id, giver_id, datetime.fromisoformat(revealed_at_iso)
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        async with _storage_errors():
            row = await operations.read_participant_document(draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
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
        async with _storage_errors():
            if not await operations.participant_ids_exist(draw_id, [giver_id]):
                raise TargetedWriteUnavailableError(
                    "Relational participant document is unavailable."
                )
            written = await operations.record_participant_dispatch(
                draw_id,
                giver_id,
                dispatched=dispatched,
                updated_at=(None if dispatched is None else datetime.fromisoformat(updated_at_iso)),
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        async with _storage_errors():
            row = await operations.read_participant_document(draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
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
        async with _storage_errors():
            if not await operations.participant_ids_exist(draw_id, [giver_id]):
                raise TargetedWriteUnavailableError(
                    "Relational participant document is unavailable."
                )
            if received is not True and await operations.read_thank_you_record(draw_id, giver_id):
                raise ThankYouAlreadySubmittedError()
            written = await operations.record_participant_receipt(
                draw_id,
                giver_id,
                received=received,
                updated_at=(None if received is None else datetime.fromisoformat(updated_at_iso)),
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        async with _storage_errors():
            row = await operations.read_participant_document(draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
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
        values = thank_you_row(thank_you)
        document = ThankYouDocument(
            id=ThankYouDocumentId(draw_id=draw_id, recipient_giver_id=giver_id),
            **values,
        )
        async with _storage_errors():
            created = await operations.record_positive_receipt_thank_you(
                draw_id=draw_id,
                giver_id=giver_id,
                thank_you_document=document,
                updated_at=updated_at,
                queued_at=queued_at,
                scope=queue_scope,
                expires_at=queued_at + RECOVERY_QUEUE_TTL_SECONDS,
            )
            row = await operations.read_participant_document(draw_id, giver_id)
        if row is None or row.get("received") is not True:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
        if created:
            self._notify_change(DatabaseChangeDomain.MANIFEST)
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return ThankYouSubmissionResult(receipt=assemble_entry(row), created=created)

    async def read_thank_you(
        self, draw_id: str, recipient_giver_id: str
    ) -> EncryptedThankYouRecord | None:
        """Read one encrypted aggregate without embedding it in participant documents."""
        async with _storage_errors():
            row = await operations.read_thank_you_record(draw_id, recipient_giver_id)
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
        """Upsert campaign documents and targeted participant fields."""
        del manual
        giver_ids = list(dict.fromkeys((*delivery.sent, *delivery.failed)))
        recorded_at = datetime.fromisoformat(delivery.recorded_at)
        async with _storage_errors():
            if not await operations.participant_ids_exist(draw_id, giver_ids):
                raise TargetedWriteUnavailableError(
                    "Relational participant documents are unavailable."
                )
            if previous is not None and not await operations.campaign_result_matches_previous(
                draw_id, kind, previous
            ):
                raise ManifestOverwriteError("The campaign changed before the result write.")
            for giver_id in delivery.sent:
                expected_state = (
                    RecoveryState.SENT
                    if previous is not None and giver_id in previous.sent
                    else (
                        RecoveryState.FAILED
                        if previous is not None and giver_id in previous.failed
                        else None
                    )
                )
                written = await operations.upsert_campaign_result(
                    draw_id=draw_id,
                    kind=kind,
                    giver_id=giver_id,
                    state=RecoveryState.SENT,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                    expected_state=expected_state,
                    expected_sent_at=(
                        datetime.fromisoformat(previous.recorded_at)
                        if expected_state is not None and previous is not None
                        else None
                    ),
                )
                if expected_state is not None and not written:
                    raise ManifestOverwriteError("The campaign changed before the result write.")
            for giver_id in delivery.failed:
                expected_state = (
                    RecoveryState.FAILED
                    if previous is not None and giver_id in previous.failed
                    else (
                        RecoveryState.SENT
                        if previous is not None and giver_id in previous.sent
                        else None
                    )
                )
                written = await operations.upsert_campaign_result(
                    draw_id=draw_id,
                    kind=kind,
                    giver_id=giver_id,
                    state=RecoveryState.FAILED,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                    expected_state=expected_state,
                    expected_sent_at=(
                        datetime.fromisoformat(previous.recorded_at)
                        if expected_state is not None and previous is not None
                        else None
                    ),
                )
                if expected_state is not None and not written:
                    raise ManifestOverwriteError("The campaign changed before the result write.")
            if kind in DISPATCH_KINDS:
                await operations.mark_campaign_dispatch_requested(
                    draw_id,
                    list(delivery.sent),
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
            if kind in RECEIPT_KINDS:
                await operations.mark_campaign_receipt_requested(
                    draw_id,
                    list(delivery.sent),
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
            if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
                await operations.mark_campaign_fallback_sent(
                    draw_id, list(delivery.sent), recorded_at
                )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read and decrypt relational signup documents plus the persisted open flag."""
        async with _storage_errors():
            rows = await operations.read_relational_registrations()
            settings_documents = await operations.read_environment_settings()
        contacts = await asyncio.gather(
            *(
                asyncio.to_thread(
                    decrypt_registration_contact,
                    require_open_blob(row["sealed_contact"]),
                    self._master_encryption_key,
                    environment=AppEnv(self._environment),
                    giver_id=str(row["_id"]),
                    iterations=self._pbkdf2_iterations,
                )
                for row in rows
            )
        )
        participants = [
            ParticipantInput(
                giver_id=str(row["_id"]),
                name=str(row["name"]),
                email=str(row["email"]),
                **contact.model_dump(),
            )
            for row, contact in zip(rows, contacts, strict=True)
        ]
        is_open = (
            assemble_settings(
                settings_documents, environment=AppEnv(self._environment)
            ).registration_open
            if settings_documents
            else None
        )
        return participants, is_open

    async def read_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str], ...], bool | None]:
        """Read plaintext signup identifiers and timestamps without decrypting contacts."""
        async with _storage_errors():
            rows = await operations.read_registration_metadata()
            settings_documents = await operations.read_environment_settings()
        metadata = tuple(
            (
                giver_id,
                (
                    registered_at
                    if registered_at.tzinfo is not None
                    else registered_at.replace(tzinfo=UTC)
                ).isoformat(),
            )
            for giver_id, registered_at in rows
        )
        is_open = (
            assemble_settings(
                settings_documents, environment=AppEnv(self._environment)
            ).registration_open
            if settings_documents
            else None
        )
        return metadata, is_open

    async def write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Replace relational signup documents and persist the open flag."""
        blobs = await asyncio.gather(
            *(
                asyncio.to_thread(
                    encrypt_registration_contact,
                    participant,
                    self._master_encryption_key,
                    environment=AppEnv(self._environment),
                    iterations=self._pbkdf2_iterations,
                )
                for participant in participants
            )
        )
        now = canonical_storage_datetime(datetime.now(UTC))
        async with _storage_errors():
            existing = await operations.read_relational_registrations()
            registered_at = {str(row["_id"]): row["registered_at"] for row in existing}
            documents = [
                RelationalRegistrationDocument(
                    id=participant.giver_id,
                    name=participant.name,
                    email=participant.email,
                    sealed_contact=bytes.fromhex(
                        blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex
                    ),
                    registered_at=registered_at.get(participant.giver_id, now),
                )
                for participant, blob in zip(participants, blobs, strict=True)
            ]
            await operations.replace_relational_registrations(
                documents, {participant.giver_id for participant in participants}
            )
            current_documents = await operations.read_environment_settings()
            current = (
                assemble_settings(current_documents, environment=AppEnv(self._environment))
                if current_documents
                else EnvironmentSettings.defaults(AppEnv(self._environment))
            )
            desired = EnvironmentSettings.model_validate(
                current.model_dump() | {"registration_open": registration_open, "updated_at": now}
            )
            current_revision = (
                int(
                    next(
                        row["value"]
                        for row in current_documents
                        if row["_id"] == SETTINGS_REVISION_KEY
                    )
                )
                if current_documents
                else 0
            )
            documents = [
                EnvironmentDocument(id=row["key"], value=row["value"], updated_at=row["updated_at"])
                for row in settings_rows(desired, current_revision + 1)
            ]
            written = await operations.write_environment_settings(
                documents,
                expected_updated_at=current.updated_at if current_documents else None,
            )
            if not written:
                raise ManifestOverwriteError("Environment settings changed concurrently.")
        self._notify_change(DatabaseChangeDomain.REGISTRATIONS)

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read and validate the stored runtime settings for this environment."""
        async with _storage_errors():
            rows = await operations.read_environment_settings()
        if not rows:
            return None
        return assemble_settings(rows, environment=AppEnv(self._environment))

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Insert or conditionally replace runtime settings without racing newer values."""
        canonical = canonical_settings_write(settings, expected_updated_at)
        async with _storage_errors():
            existing_rows = await operations.read_environment_settings()
        current_revision = (
            int(next(row["value"] for row in existing_rows if row["_id"] == SETTINGS_REVISION_KEY))
            if existing_rows
            else 0
        )
        documents = [
            EnvironmentDocument(id=row["key"], value=row["value"], updated_at=row["updated_at"])
            for row in settings_rows(canonical, current_revision + 1)
        ]
        expected_version = (
            canonical_storage_datetime(expected_updated_at)
            if expected_updated_at is not None
            else None
        )
        async with _storage_errors():
            written = await operations.write_environment_settings(
                documents, expected_updated_at=expected_version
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


class MongoRecoveryQueue(RecoveryQueueRepository):
    """Each step is one atomic document operation; nothing is locked while mail is sent."""

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with _queue_errors():
            await operations.record_check_in(
                self.scope(manifest), int(time.time()), self.retention_seconds
            )
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Return queue counts by kind and state, plus the last worker check-in."""
        now = int(time.time())
        scope = self.scope(manifest)
        async with _queue_errors():
            requests = await operations.scope_requests(scope, now)
            checked_at = await operations.worker_checked_at(scope)
        rows = [
            (
                request.kind,
                RecoveryState.NEEDS_REVIEW.value
                if request.state == RecoveryState.SENDING and request.ready_at <= now
                else request.state,
                1,
                request.ready_at,
            )
            for request in requests
        ]
        summary = QueueSummary.from_rows(rows, now=now, checked_at=checked_at)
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
        expires_at = now + self.retention_seconds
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
                enqueued = True
            except DuplicateKeyError:
                enqueued = await operations.revive_sent_request(document.id, now, expires_at)
        if enqueued:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return enqueued

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return one batch of requests that are ready to send."""
        scope = self.scope(manifest)
        async with _queue_errors():
            rows = await operations.ready_requests(
                scope, int(time.time()), retry_failed=retry_failed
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
        """Queue a fresh campaign in normalized documents, refusing active duplicates."""
        now = utc_now_milliseconds()
        unique_ids = self.campaign_targets(manifest, giver_ids)
        queued = 0
        async with _queue_errors():
            for giver_id in unique_ids:
                existing = await operations.read_email_request(
                    manifest.draw_id, giver_id, kind.value
                )
                unexpired = existing is not None and (
                    existing.expires_at is None or existing.expires_at > now
                )
                active_sending = (
                    existing is not None
                    and existing.state == RecoveryState.SENDING.value
                    and existing.ready_at is not None
                    and existing.ready_at > now
                )
                if (
                    existing is not None
                    and unexpired
                    and (existing.state == RecoveryState.PENDING.value or active_sending)
                ):
                    raise CampaignConflictError("Campaign delivery is already pending.")
            for giver_id in unique_ids:
                document = EmailDocument(
                    id=EmailDocumentId(
                        draw_id=manifest.draw_id, giver_id=giver_id, kind=kind.value
                    ),
                    draw_id=manifest.draw_id,
                    giver_id=giver_id,
                    kind=kind.value,
                    state=RecoveryState.PENDING.value,
                    queued_at=now,
                    ready_at=now,
                    expires_at=now + timedelta(seconds=self.retention_seconds),
                    arrival_date_label=arrival_date_label,
                    include_revealed=include_revealed,
                    updated_at=now,
                )
                if not await operations.enqueue_email_request(document):
                    raise CampaignConflictError("Campaign delivery changed while queuing.")
                queued += 1
        if queued > 0:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return queued

    async def ready_jobs(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return recovery jobs first and fill the remaining batch with campaigns."""
        recovery = await self.pending(manifest, retry_failed=retry_failed)
        remaining = RECOVERY_BATCH_SIZE - len(recovery)
        if remaining <= 0:
            return recovery
        async with _queue_errors():
            rows = await operations.ready_email_requests(
                manifest.draw_id, utc_now_milliseconds(), retry_failed=retry_failed
            )
        campaigns = [
            EmailRequest(
                self.scope(manifest),
                row.giver_id,
                EmailCampaignKind(row.kind),
                draw_id=manifest.draw_id,
                arrival_date_label=row.arrival_date_label or "",
                include_revealed=row.include_revealed,
            )
            for row in rows[:remaining]
        ]
        return [*recovery, *campaigns]

    async def campaign_retry_at(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> datetime | None:
        """Return the latest campaign row update token."""
        async with _queue_errors():
            return await operations.campaign_retry_timestamp(manifest.draw_id, kind.value)

    async def failed_campaign_targets(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[str, ...]:
        """Return confirmed failed campaign targets in stable order."""
        async with _queue_errors():
            return await operations.failed_campaign_targets(
                manifest.draw_id, kind.value, utc_now_milliseconds()
            )

    async def has_active_campaign(self, manifest: DrawManifest, kind: EmailCampaignKind) -> bool:
        """Return whether a pending or active lease blocks pairing writes."""
        async with _queue_errors():
            return await operations.has_active_campaign(
                manifest.draw_id, kind.value, utc_now_milliseconds()
            )

    async def campaign_progress(
        self, manifest: DrawManifest
    ) -> dict[EmailCampaignKind, dict[str, object]]:
        """Group normalized campaign documents into UI-safe progress counts."""
        now = utc_now_milliseconds()
        async with _queue_errors():
            rows = await operations.campaign_progress_documents(manifest.draw_id, now)
        progress: dict[EmailCampaignKind, dict[str, object]] = {}
        review_jobs = await self.review_jobs(manifest)
        for row in rows:
            try:
                kind = EmailCampaignKind(row.kind)
            except ValueError:
                continue
            item = progress.setdefault(
                kind,
                {
                    "queued_count": 0,
                    "sending_count": 0,
                    "skipped_count": 0,
                    "arrival_date_label": row.arrival_date_label or "",
                    "include_revealed": row.include_revealed,
                    "recorded_at": row.updated_at.isoformat(),
                },
            )
            state = RecoveryState(row.state)
            if state == RecoveryState.SENDING and row.ready_at is not None and row.ready_at <= now:
                state = RecoveryState.NEEDS_REVIEW
            if state == RecoveryState.PENDING:
                item["queued_count"] = cast(int, item["queued_count"]) + 1
            elif state == RecoveryState.SENDING:
                item["sending_count"] = cast(int, item["sending_count"]) + 1
            elif state == RecoveryState.SKIPPED:
                item["skipped_count"] = cast(int, item["skipped_count"]) + 1
            if row.updated_at.isoformat() > str(item["recorded_at"]):
                item["recorded_at"] = row.updated_at.isoformat()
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
        """Requeue unchanged confirmed-failure campaign rows only."""
        unique_ids = self.campaign_targets(manifest, giver_ids)
        now = utc_now_milliseconds()
        async with _queue_errors():
            matched = await operations.retry_email_requests(
                draw_id=manifest.draw_id,
                kind=kind.value,
                giver_ids=unique_ids,
                retry_at=retry_at,
                now=now,
                expires_at=now + timedelta(seconds=self.retention_seconds),
            )
        if matched > 0:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return matched

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Reserve a recovery or campaign request for this worker."""
        claim = uuid4().hex
        now = utc_now_milliseconds()
        if isinstance(job.kind, EmailCampaignKind):
            if job.draw_id is None:
                return None
            async with _queue_errors():
                claimed = await operations.claim_email_request(
                    draw_id=job.draw_id,
                    giver_id=job.giver_id,
                    kind=job.kind.value,
                    claim=claim,
                    now=now,
                    lease_until=now + timedelta(seconds=RECOVERY_CLAIM_SECONDS),
                    retry_failed=retry_failed,
                )
        else:
            unix_now = int(now.timestamp())
            async with _queue_errors():
                claimed = await operations.claim_request(
                    job.scope,
                    job.giver_id,
                    job.kind.value,
                    claim,
                    unix_now,
                    unix_now + RECOVERY_CLAIM_SECONDS,
                    retry=retry_failed,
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
        async with _queue_errors():
            finished = await operations.finish_request(claim, values)
            if not finished:
                outcome = state or (RecoveryState.SENT if sent else RecoveryState.FAILED)
                finished = await operations.finish_email_request(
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
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest before returning an external claim."""
        async with _queue_errors():
            stored = await operations.store_claim_token(claim, pin_digest(token), pin_until)
        if not stored:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def review_jobs(self, manifest: DrawManifest) -> list[EmailRequest]:
        """Return unexpired recovery and campaign jobs with uncertain outcomes."""
        now = utc_now_milliseconds()
        async with _queue_errors():
            recovery = await operations.review_recovery_requests(
                self.scope(manifest), int(now.timestamp())
            )
            campaigns = await operations.review_email_requests(manifest.draw_id, now)
        return [
            *(
                EmailRequest(self.scope(manifest), row.giver_id, RecoveryKind(row.kind))
                for row in recovery
            ),
            *(
                EmailRequest(
                    self.scope(manifest),
                    row.giver_id,
                    EmailCampaignKind(row.kind),
                    draw_id=manifest.draw_id,
                    arrival_date_label=row.arrival_date_label or "",
                    include_revealed=row.include_revealed,
                )
                for row in campaigns
            ),
        ]

    async def claim_review(self, job: EmailRequest) -> str | None:
        """Reserve one review job for an organizer decision."""
        now = utc_now_milliseconds()
        claim = uuid4().hex
        async with _queue_errors():
            if isinstance(job.kind, EmailCampaignKind):
                if job.draw_id is None:
                    return None
                claimed = await operations.claim_review_email_request(
                    draw_id=job.draw_id,
                    giver_id=job.giver_id,
                    kind=job.kind.value,
                    claim=claim,
                    now=now,
                    lease_until=now + timedelta(seconds=RECOVERY_CLAIM_SECONDS),
                )
            else:
                claimed = await operations.claim_review_request(
                    job.scope,
                    job.giver_id,
                    job.kind.value,
                    claim,
                    int(now.timestamp()),
                    int(now.timestamp()) + RECOVERY_CLAIM_SECONDS,
                )
        if claimed:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return claim if claimed else None

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an organizer review as explicitly sent or pending retry."""
        now = utc_now_milliseconds()
        campaign_values, recovery_values = self.review_values(action, now)
        async with _queue_errors():
            finished = await operations.finish_email_request(claim, campaign_values)
            if not finished:
                finished = await operations.finish_request(claim, recovery_values)
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use up a one-time PIN token once and return its giver id, or None."""
        async with _queue_errors():
            giver_id = await operations.consume_pin_digest(
                self.scope(manifest), pin_digest(token), int(time.time())
            )
        if giver_id is not None:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return giver_id


def _collection_change_domain(collection_name: object) -> DatabaseChangeDomain:
    """Map a watched MongoDB collection name to its coarse change domain."""
    if collection_name == RELATIONAL_REGISTRATIONS_TABLE:
        return DatabaseChangeDomain.REGISTRATIONS
    if collection_name == SETTINGS_TABLE:
        return DatabaseChangeDomain.SETTINGS
    if collection_name in {RECOVERY_QUEUE_TABLE, RECOVERY_WORKER_TABLE}:
        return DatabaseChangeDomain.QUEUE
    return DatabaseChangeDomain.MANIFEST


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
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Build the committed store and recovery queue on one shared database."""
        self._database = database
        self._client = client
        self._store = MongoCommittedStore(
            environment,
            master_encryption_key=master_encryption_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        self._queue = MongoRecoveryQueue(
            environment=environment,
            cooldown_seconds=cooldown_seconds,
            retention_seconds=retention_seconds,
        )

    @asynccontextmanager
    async def subscribe_changes(self, callback: DatabaseChangeCallback) -> AsyncIterator[None]:
        """Watch Secret Santa collections via one MongoDB Change Stream cursor while active."""
        watch_fn = getattr(self._database, "watch", None)
        if not callable(watch_fn):
            yield
            return

        pipeline = [{"$match": {"ns.coll": {"$in": list(WATCHED_MONGO_COLLECTIONS)}}}]
        ready = asyncio.Event()
        stop = asyncio.Event()

        async def _watch_loop() -> None:
            reconnected = False
            while not stop.is_set():
                try:
                    stream = await watch_fn(
                        pipeline,
                        max_await_time_ms=MONGO_CHANGE_STREAM_MAX_AWAIT_MS,
                    )
                    ready.set()
                    if reconnected:
                        callback(DatabaseChangeDomain.MANIFEST)
                    reconnected = True
                    async with stream:
                        async for change in stream:
                            if stop.is_set():
                                break
                            ns = change.get("ns") if isinstance(change, dict) else None
                            coll = ns.get("coll") if isinstance(ns, dict) else None
                            callback(_collection_change_domain(coll))
                except OperationFailure as exc:
                    ready.set()
                    if exc.code in MONGO_CHANGE_STREAM_UNSUPPORTED_CODES:
                        logger.info(
                            "MongoDB change streams unavailable on standalone server (code %s); "
                            "using in-process commit notifications.",
                            exc.code,
                        )
                        return
                    logger.warning(
                        "MongoDB change stream failed; reconnecting.",
                        exc_info=True,
                    )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop.wait(), timeout=MONGO_CHANGE_STREAM_RECONNECT_SECONDS
                        )
                except _TRANSIENT_ERRORS:
                    ready.set()
                    logger.warning(
                        "MongoDB change stream interrupted; reconnecting.",
                        exc_info=True,
                    )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            stop.wait(), timeout=MONGO_CHANGE_STREAM_RECONNECT_SECONDS
                        )

        task = asyncio.create_task(_watch_loop())
        try:
            await ready.wait()
            yield
        finally:
            stop.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @property
    def committed_store(self) -> MongoCommittedStore:
        """Return the store that holds the draw and signups."""
        return self._store

    @property
    def recovery_queue(self) -> MongoRecoveryQueue:
        """Return the queue that holds participant email requests."""
        return self._queue

    async def open(self) -> None:
        """Bind the documents and create missing indexes; never drops an index."""
        try:
            await init_beanie(database=self._database, document_models=DOCUMENT_MODELS)
        except _TRANSIENT_ERRORS as exc:
            msg = f"MongoDB setup failed ({type(exc).__name__})."
            raise ManifestStorageError(msg, retryable=False) from None

    async def close(self) -> None:
        """Close the client if this driver owns one."""
        if self._client is not None:
            await self._client.close()
