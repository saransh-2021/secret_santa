"""MongoDB committed store, recovery queue and driver (Beanie 2.2 + PyMongo async)."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from functools import partial
from typing import Any, cast
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import ConfigurationError, DuplicateKeyError, OperationFailure, PyMongoError

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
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
    CampaignConflictError,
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
    utc_now_milliseconds,
)
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import (
    DOCUMENT_MODELS,
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    ManifestDocument,
    RecoveryRequestDocument,
    RegistrationDocument,
    request_id,
)
from backend.models.domain import DrawManifest, EnvironmentSettings

_TRANSIENT_ERRORS = (PyMongoError, OSError, TimeoutError)
_storage_errors = partial(
    translate_storage_errors,
    "MongoDB",
    transient=_TRANSIENT_ERRORS,
    permanent=(ConfigurationError, OperationFailure),
    duplicate=(DuplicateKeyError,),
)
_queue_errors = partial(translate_queue_errors, _TRANSIENT_ERRORS)


def _manifest_document(values: ManifestValues) -> ManifestDocument:
    """Build the draw document, using the environment as its id."""
    fields = asdict(values)
    return ManifestDocument(id=fields.pop("environment"), **fields)


class MongoCommittedStore(EnvelopeManifestStore):
    """Stores only AES-256-GCM envelopes; writes are conditional where the buffer asks."""

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read and validate the stored runtime settings for this environment."""
        async with _storage_errors():
            document = await operations.read_environment_settings(self._environment)
        if document is None:
            return None
        values = document.model_dump()
        values["environment"] = document.id
        values["event_budget"] = document.event_budget
        values.pop("id", None)
        return EnvironmentSettings.model_validate(values)

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Insert or conditionally replace runtime settings without racing newer values."""
        values = settings.model_dump()
        document = EnvironmentDocument(id=values.pop("environment"), **values)
        async with _storage_errors():
            written = await operations.write_environment_settings(
                document, expected_updated_at=expected_updated_at
            )
        if not written:
            raise ManifestOverwriteError("Environment settings changed concurrently.")

    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the environment worker heartbeat without replacing settings."""
        async with _storage_errors():
            updated = await operations.check_email_worker_in(
                self._environment, plugin.value, utc_now_milliseconds()
            )
        if not updated:
            raise ManifestStorageError("Environment settings are unavailable.")

    async def check_out(self) -> None:
        """Clear the environment worker heartbeat without replacing settings."""
        async with _storage_errors():
            updated = await operations.check_email_worker_out(
                self._environment, utc_now_milliseconds()
            )
        if not updated:
            raise ManifestStorageError("Environment settings are unavailable.")

    async def _read_manifest_envelope(self) -> str | None:
        """Return the stored draw envelope, or None if there is none."""
        async with _storage_errors():
            document = await operations.read_manifest(self._environment)
        return document.encrypted_envelope if document else None

    async def _insert_manifest(self, values: ManifestValues) -> None:
        """Insert the first draw document for the environment."""
        async with _storage_errors():
            await operations.insert_manifest(_manifest_document(values))

    async def _upsert_manifest(self, values: ManifestValues) -> None:
        """Insert or replace the draw document for the environment."""
        async with _storage_errors():
            await operations.upsert_manifest(_manifest_document(values))

    async def _compare_and_set_manifest(
        self,
        values: ManifestValues,
        *,
        expected_draw_id: str,
        expected_manifest_hash: str,
        expected_envelope: str | None,
    ) -> bool:
        """Replace the draw only if it still matches; return False if it changed."""
        async with _storage_errors():
            return await operations.compare_and_set_manifest(
                _manifest_document(values),
                expected_draw_id=expected_draw_id,
                expected_manifest_hash=expected_manifest_hash,
                expected_envelope=expected_envelope,
            )

    async def _read_registrations_envelope(self) -> str | None:
        """Return the stored signups envelope, or None if there is none."""
        async with _storage_errors():
            document = await operations.read_registrations(self._environment)
        return document.encrypted_envelope if document else None

    async def _upsert_registrations(self, values: RegistrationValues) -> None:
        """Insert or replace the signups document for the environment."""
        document = RegistrationDocument(
            id=values.environment,
            encrypted_envelope=values.encrypted_envelope,
            updated_at=values.updated_at,
        )
        async with _storage_errors():
            await operations.upsert_registrations(document)


class MongoRecoveryQueue(RecoveryQueueRepository):
    """Each step is one atomic document operation; nothing is locked while mail is sent."""

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with _queue_errors():
            await operations.record_check_in(
                self.scope(manifest), int(time.time()), self.retention_seconds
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
            return await operations.retry_email_requests(
                draw_id=manifest.draw_id,
                kind=kind.value,
                giver_ids=unique_ids,
                retry_at=retry_at,
                now=now,
                expires_at=now + timedelta(seconds=self.retention_seconds),
            )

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
            if finished:
                await operations.refresh_email_worker(self.environment.value, now)
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest before returning an external claim."""
        async with _queue_errors():
            stored = await operations.store_claim_token(claim, pin_digest(token), pin_until)
        if not stored:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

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
        return claim if claimed else None

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an organizer review as explicitly sent or pending retry."""
        now = utc_now_milliseconds()
        sent = action == EmailReviewAction.MARK_SENT
        campaign_values: dict[str, Any] = {
            "state": (RecoveryState.SENT if sent else RecoveryState.PENDING).value,
            "claim": None,
            "ready_at": now,
            "expires_at": now + timedelta(seconds=self.retention_seconds),
            "sent_at": now if sent else None,
            "updated_at": now,
        }
        recovery_values: dict[str, Any] = {
            "state": (RecoveryState.SENT if sent else RecoveryState.PENDING).value,
            "claim": None,
            "ready_at": int(now.timestamp()) + (self.cooldown_seconds if sent else 0),
            "expires_at": int(now.timestamp()) + self.retention_seconds,
        }
        if not sent:
            campaign_values["token_digest"] = None
            campaign_values["token_until"] = None
            recovery_values["pin_digest"] = None
            recovery_values["pin_until"] = None
        async with _queue_errors():
            finished = await operations.finish_email_request(claim, campaign_values)
            if not finished:
                finished = await operations.finish_request(claim, recovery_values)
            if finished:
                await operations.refresh_email_worker(self.environment.value, now)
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
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Build the committed store and recovery queue on one shared database."""
        self._database = database
        self._client = client
        self._store = MongoCommittedStore(
            environment, EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
        )
        self._queue = MongoRecoveryQueue(
            environment=environment,
            cooldown_seconds=cooldown_seconds,
            retention_seconds=retention_seconds,
        )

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
