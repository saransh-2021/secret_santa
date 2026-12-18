"""MongoDB committed store, recovery queue and driver (Beanie 2.2 + PyMongo async)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import ConfigurationError, DuplicateKeyError, OperationFailure, PyMongoError

from backend.constants import (
    DISPATCH_KINDS,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    SETTINGS_REVISION_KEY,
    AppEnv,
    EmailCampaignKind,
    RecoveryKind,
    RecoveryState,
)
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
    CommittedManifestStore,
    DatabaseDriver,
    EmailRequest,
    QueueSummary,
    RecoveryQueueRepository,
    pin_digest,
)
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import (
    DOCUMENT_MODELS,
    DrawDocument,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
    RecoveryRequestDocument,
    RelationalRegistrationDocument,
    request_id,
)
from backend.database.relational import (
    assemble_entry,
    assemble_manifest,
    assemble_settings,
    canonical_settings_write,
    draw_row,
    participant_row,
    require_open_blob,
    settings_rows,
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
        dispatched: bool,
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
                updated_at=datetime.fromisoformat(updated_at_iso),
            )
        if not written:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
        async with _storage_errors():
            row = await operations.read_participant_document(draw_id, giver_id)
        if row is None:
            raise TargetedWriteUnavailableError("Relational participant document is unavailable.")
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
            if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
                await operations.mark_campaign_fallback_sent(
                    draw_id, list(delivery.sent), recorded_at
                )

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


class MongoRecoveryQueue(RecoveryQueueRepository):
    """Each step is one atomic document operation; nothing is locked while mail is sent."""

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with _queue_errors():
            await operations.record_check_in(
                self.scope(manifest), int(time.time()), RECOVERY_QUEUE_TTL_SECONDS
            )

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
        """Queue an email request; return True if it was added or requeued."""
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
        """Return one batch of requests that are ready to send."""
        scope = self.scope(manifest)
        async with _queue_errors():
            rows = await operations.ready_requests(
                scope, int(time.time()), retry_failed=retry_failed
            )
        return [EmailRequest(scope, giver_id, kind) for giver_id, kind in rows]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Reserve a request for this worker; return the claim id, or None if taken."""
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
        """Record the send outcome for a claim; raise if the claim was lost."""
        values = self.finish_values(
            sent=sent, token=token, pin_until=pin_until, now=int(time.time())
        )
        async with _queue_errors():
            finished = await operations.finish_request(claim, values)
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use up a one-time PIN token once and return its giver id, or None."""
        async with _queue_errors():
            return await operations.consume_pin_digest(
                self.scope(manifest), pin_digest(token), int(time.time())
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
        """Build the committed store and recovery queue on one shared database."""
        self._database = database
        self._client = client
        self._store = MongoCommittedStore(
            environment,
            master_encryption_key=master_encryption_key,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        self._queue = MongoRecoveryQueue(environment=environment, cooldown_seconds=cooldown_seconds)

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
