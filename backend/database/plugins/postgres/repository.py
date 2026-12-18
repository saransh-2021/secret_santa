"""PostgreSQL committed store, recovery queue and driver (SQLAlchemy 2.x + asyncpg)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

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

    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the environment worker heartbeat without reading or replacing settings."""
        checked_at = utc_now_milliseconds()
        async with _transaction(self._engine, _storage_errors) as conn:
            updated = await operations.check_email_worker_in(
                conn, self._environment, plugin.value, checked_at
            )
        if not updated:
            raise ManifestStorageError("Environment settings are unavailable.")

    async def check_out(self) -> None:
        """Clear the environment worker heartbeat without replacing other settings."""
        async with _transaction(self._engine, _storage_errors) as conn:
            updated = await operations.check_email_worker_out(
                conn, self._environment, utc_now_milliseconds()
            )
        if not updated:
            raise ManifestStorageError("Environment settings are unavailable.")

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

    def _transaction(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """Open one short transaction that translates queue errors."""
        return _transaction(self._engine, _queue_errors)

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that the email worker polled this draw just now."""
        async with self._transaction() as conn:
            await operations.record_check_in(
                conn, self.scope(manifest), int(time.time()), self.retention_seconds
            )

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
            return await operations.enqueue_request(conn, key, now, now + self.retention_seconds)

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
            return await operations.retry_campaign_requests(
                conn,
                draw_id=manifest.draw_id,
                kind=kind.value,
                giver_ids=unique_ids,
                retry_at=retry_at,
                now=now,
                expires_at=now + timedelta(seconds=self.retention_seconds),
            )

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
                await operations.refresh_email_worker(conn, self.environment.value, now)
        if not finished:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest before returning an external claim."""
        async with self._transaction() as conn:
            stored = await operations.store_claim_token(conn, claim, pin_digest(token), pin_until)
        if not stored:
            raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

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
        return claim if claimed else None

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an organizer review as explicitly sent or pending retry."""
        now = utc_now_milliseconds()
        sent = action == EmailReviewAction.MARK_SENT
        campaign_values = {
            "state": (RecoveryState.SENT if sent else RecoveryState.PENDING).value,
            "claim": None,
            "ready_at": now,
            "expires_at": now + timedelta(seconds=self.retention_seconds),
            "sent_at": now if sent else None,
            "updated_at": now,
        }
        recovery_values = {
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
        async with self._transaction() as conn:
            finished = await operations.finish_review_campaign_request(conn, claim, campaign_values)
            if not finished:
                finished = await operations.finish_review_recovery_request(
                    conn, claim, recovery_values
                )
            if finished:
                await operations.refresh_email_worker(conn, self.environment.value, now)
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
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Build the committed store and recovery queue on one shared engine."""
        self._engine = engine
        self._schema_lock = asyncio.Lock()
        self._store = PostgresCommittedStore(
            engine, environment, EnvelopeCodec(master_encryption_key, iterations=pbkdf2_iterations)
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
