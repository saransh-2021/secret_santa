"""Bounded worker pass for recovery and campaign email intent rows."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from jinja2 import TemplateError

from backend.constants import (
    DISPATCH_KINDS,
    PBKDF2_ITERATIONS,
    PIN_RECOVERY_TOKEN_BYTES,
    RECEIPT_KINDS,
    EmailCampaignKind,
    EmailReviewAction,
    RecoveryKind,
    RecoveryState,
)
from backend.database import (
    DatabasePlugin,
    EmailRequest,
    ManifestRepository,
    ManifestStorageError,
    QueueUnavailableError,
    RecoveryQueueRepository,
)
from backend.email import (
    EmailConfigurationError,
    EmailPlugin,
    EmailTransportError,
    PartialDeliveryError,
)
from backend.models.domain import DrawManifest, EncryptedEntry
from backend.security.crypto import CryptoDecryptionError
from backend.services.campaigns import (
    MissingPinVaultError,
    build_campaign_batch,
    is_campaign_target_eligible,
)
from backend.services.mailer import PreparedEmail
from backend.services.matcher import ZeroKnowledgeProofError
from backend.services.progress import report
from backend.services.recovery import eligible_for_recovery, prepare_recovery_message
from backend.services.thank_you_delivery import prepare_thank_you_delivery
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


def _job_matches_manifest(
    queue: RecoveryQueueRepository, manifest: DrawManifest, job: EmailRequest
) -> bool:
    """Return whether one queue intent still belongs to the active draw identity."""
    return queue.scope(manifest) == job.scope and (
        job.draw_id is None or job.draw_id == manifest.draw_id
    )


async def record_campaign_success(
    settings: AppSettings,
    manifests: ManifestRepository,
    manifest: DrawManifest,
    job: EmailRequest,
) -> None:
    """Apply acknowledged campaign side effects for a sent queue job."""
    if not isinstance(job.kind, EmailCampaignKind):
        return
    if job.kind in DISPATCH_KINDS:
        await manifests.mark_dispatch_requested(
            draw_id=manifest.draw_id,
            giver_ids=(job.giver_id,),
            arrival_date_label=job.arrival_date_label
            or settings.for_draw(manifest).target_arrival(),
        )
    elif job.kind in RECEIPT_KINDS:
        await manifests.mark_receipt_requested(
            draw_id=manifest.draw_id,
            giver_ids=(job.giver_id,),
            arrival_date_label=job.arrival_date_label
            or settings.for_draw(manifest).target_arrival(),
        )
    elif job.kind == EmailCampaignKind.UNREVEALED_FALLBACK:
        await manifests.mark_fallback_sent((job.giver_id,), datetime.now(UTC).isoformat())


async def resolve_email_review(
    settings: AppSettings,
    manifests: ManifestRepository,
    queue: RecoveryQueueRepository,
    manifest: DrawManifest,
    job: EmailRequest,
    action: EmailReviewAction,
) -> bool:
    """Resolve one uncertain job only after atomically claiming its review decision."""
    claim = await queue.claim_review(job)
    if claim is None:
        return False
    if action == EmailReviewAction.MARK_SENT:
        current = await manifests.refresh_if_clean()
        if current is None or not _job_matches_manifest(queue, current, job):
            await queue.finish_review(claim, action)
            return False
        await record_campaign_success(settings, manifests, current, job)
    await queue.finish_review(claim, action)
    return True


@dataclass(frozen=True)
class EmailWorkerCounts:
    """One bounded pass summary without participant or provider details."""

    sent: int = 0
    failed: int = 0
    skipped: int = 0
    pending: int = 0
    awaiting_retry: int = 0


@dataclass(frozen=True)
class PreparedWorkerJob:
    """Freshly rendered message and recovery mutations for one worker claim."""

    manifest: DrawManifest
    message: PreparedEmail
    recovery_token: str = ""
    pin_recovery_until: int = 0


@dataclass(frozen=True)
class PreparedWorkerClaim:
    """One leased and rendered queue intent ready for an external consumer."""

    claim: str
    job: EmailRequest
    prepared: PreparedWorkerJob


class EmailQueueWorker:
    """Claim, re-check, render, deliver and settle one bounded mixed email batch."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        database: DatabasePlugin,
        email: EmailPlugin | None = None,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Bind one database and optional local transport to a stateless worker pass."""
        self._settings = settings
        self._database = database
        self._email = email
        self._pbkdf2_iterations = pbkdf2_iterations

    async def process(self, *, retry_failed: bool = False) -> EmailWorkerCounts:
        """Process at most one bounded queue batch from a fresh active draw."""
        manifest = await self._database.manifests.refresh_if_clean()
        if manifest is None:
            return EmailWorkerCounts()
        await self._database.recovery_queue.check_in(manifest)
        jobs = await self._database.recovery_queue.ready_jobs(manifest, retry_failed=retry_failed)
        sent = 0
        failed = 0
        skipped = 0
        for index, job in enumerate(jobs):
            report("Processing email requests", index, len(jobs))
            claim = await self._database.recovery_queue.claim(job, retry_failed=retry_failed)
            if claim is None:
                continue
            outcome = await self._settle_claim(claim, job)
            if outcome == RecoveryState.SENT:
                sent += 1
            elif outcome == RecoveryState.SKIPPED:
                skipped += 1
            else:
                failed += 1
        remaining = await self._database.recovery_queue.ready_jobs(manifest, retry_failed=False)
        summary = await self._database.recovery_queue.summary(manifest)
        report("Processing email requests", len(jobs), len(jobs))
        return EmailWorkerCounts(
            sent=sent,
            failed=failed,
            skipped=skipped,
            pending=len(remaining),
            awaiting_retry=summary.total(RecoveryState.FAILED),
        )

    async def _prepare_job(self, job: EmailRequest) -> PreparedWorkerJob | RecoveryState:
        """Re-read state and render one fresh job without sending it."""
        manifest = await self._database.manifests.refresh_if_clean()
        if manifest is None or not _job_matches_manifest(
            self._database.recovery_queue, manifest, job
        ):
            return RecoveryState.SKIPPED
        entry = next(
            (candidate for candidate in manifest.entries if candidate.giver_id == job.giver_id),
            None,
        )
        token = ""
        pin_until = 0
        if isinstance(job.kind, RecoveryKind):
            if entry is None or not eligible_for_recovery(entry, job.kind):
                return RecoveryState.FAILED
            if job.kind == RecoveryKind.THANK_YOU:
                record = await self._database.manifests.fetch_thank_you(entry.giver_id)
                if record is None:
                    return RecoveryState.FAILED
                message = await prepare_thank_you_delivery(
                    manifest=manifest,
                    recipient_entry=entry,
                    record=record,
                    settings=self._settings,
                    pbkdf2_iterations=self._pbkdf2_iterations,
                )
                return PreparedWorkerJob(manifest=manifest, message=message)
            if job.kind == RecoveryKind.PIN:
                token = secrets.token_urlsafe(PIN_RECOVERY_TOKEN_BYTES)
                pin_until = int(time.time() + self._settings.pin_recovery_seconds)
            message = await asyncio.to_thread(
                prepare_recovery_message,
                self._settings,
                manifest,
                entry,
                job.kind,
                token=token,
            )
            return PreparedWorkerJob(
                manifest=manifest,
                message=message,
                recovery_token=token,
                pin_recovery_until=pin_until,
            )
        if entry is None or not self._campaign_eligible(entry, job):
            return RecoveryState.SKIPPED
        effective_arrival = (
            job.arrival_date_label or self._settings.for_draw(manifest).target_arrival()
        )
        campaign_manifest = (
            manifest
            if job.kind == EmailCampaignKind.EVENT_THANK_YOU
            else manifest.model_copy(update={"entries": [entry]})
        )
        batch = await build_campaign_batch(
            manifest=campaign_manifest,
            kind=job.kind,
            settings=self._settings,
            arrival_date_label=effective_arrival,
            include_revealed=job.include_revealed,
            ordered_giver_ids=(entry.giver_id,),
            pbkdf2_iterations=self._pbkdf2_iterations,
        )
        if len(batch.named_emails) != 1:
            return RecoveryState.FAILED
        return PreparedWorkerJob(manifest=manifest, message=batch.named_emails[0][1])

    def _log_job_failure(self, job: EmailRequest) -> None:
        """Log a worker failure by opaque draw, giver and job identifiers."""
        logger.warning(
            "Email worker job failed draw_id=%s giver_id=%s kind=%s",
            job.draw_id or job.scope,
            job.giver_id,
            job.kind.value,
            exc_info=True,  # noqa: LOG014
        )

    async def _finish_claim(
        self,
        claim: str,
        job: EmailRequest,
        state: RecoveryState,
        *,
        token: str = "",
        pin_until: int = 0,
    ) -> None:
        """Release one claim while preserving an uncertain sent outcome."""
        try:
            await self._database.recovery_queue.finish(
                claim,
                sent=state == RecoveryState.SENT,
                state=state,
                token=token,
                pin_until=pin_until,
            )
        except QueueUnavailableError:
            if state != RecoveryState.SENT:
                raise
            logger.exception(
                "Email delivery sent but claim finish failed draw_id=%s giver_id=%s kind=%s",
                job.draw_id or job.scope,
                job.giver_id,
                job.kind.value,
            )

    async def prepare_claim(self, job: EmailRequest) -> PreparedWorkerJob | RecoveryState:
        """Render one leased job, returning a terminal state for prepare-time failures."""
        try:
            return await self._prepare_job(job)
        except asyncio.CancelledError:
            raise
        except (
            CryptoDecryptionError,
            EmailConfigurationError,
            ManifestStorageError,
            MissingPinVaultError,
            TemplateError,
            ValueError,
            ZeroKnowledgeProofError,
        ):
            self._log_job_failure(job)
            return RecoveryState.FAILED

    async def claim_prepared_batch(
        self, *, retry_failed: bool = False
    ) -> list[PreparedWorkerClaim]:
        """Lease and render one bounded batch for an external transport consumer."""
        manifest = await self._database.manifests.refresh_if_clean()
        if manifest is None:
            return []
        await self._database.recovery_queue.check_in(manifest)
        jobs = await self._database.recovery_queue.ready_jobs(manifest, retry_failed=retry_failed)
        prepared_claims: list[PreparedWorkerClaim] = []
        for job in jobs:
            claim = await self._database.recovery_queue.claim(job, retry_failed=retry_failed)
            if claim is None:
                continue
            prepared = await self.prepare_claim(job)
            if isinstance(prepared, RecoveryState):
                await self._finish_claim(claim, job, prepared)
                continue
            if prepared.recovery_token:
                try:
                    await self._database.recovery_queue.store_claim_token(
                        claim,
                        prepared.recovery_token,
                        prepared.pin_recovery_until,
                    )
                except QueueUnavailableError:
                    await self._finish_claim(claim, job, RecoveryState.FAILED)
                    raise
            prepared_claims.append(PreparedWorkerClaim(claim=claim, job=job, prepared=prepared))
        return prepared_claims

    async def resolve_review(
        self,
        manifest: DrawManifest,
        job: EmailRequest,
        action: EmailReviewAction,
    ) -> bool:
        """Apply one organizer decision without allowing automatic uncertain retries."""
        return await resolve_email_review(
            self._settings,
            self._database.manifests,
            self._database.recovery_queue,
            manifest,
            job,
            action,
        )

    async def settle_prepared_claim(
        self,
        claim: str,
        job: EmailRequest,
        *,
        sent: bool,
        token: str = "",
        pin_until: int = 0,
    ) -> RecoveryState:
        """Apply an external transport outcome and release its owned claim."""
        state = RecoveryState.FAILED
        try:
            if sent:
                manifest = await self._database.manifests.refresh_if_clean()
                if manifest is None or not _job_matches_manifest(
                    self._database.recovery_queue, manifest, job
                ):
                    state = RecoveryState.SKIPPED
                    return state
                await self._record_campaign_success(manifest, job)
                state = RecoveryState.SENT
            return state
        except asyncio.CancelledError:
            raise
        except (
            CryptoDecryptionError,
            ManifestStorageError,
            MissingPinVaultError,
            QueueUnavailableError,
            ValueError,
            ZeroKnowledgeProofError,
        ):
            self._log_job_failure(job)
            return RecoveryState.FAILED
        finally:
            await self._finish_claim(claim, job, state, token=token, pin_until=pin_until)

    async def _settle_claim(self, claim: str, job: EmailRequest) -> RecoveryState:
        """Send one prepared job and settle its row on every non-catastrophic exit."""
        state = RecoveryState.FAILED
        token = ""
        pin_until = 0
        try:
            prepared = await self.prepare_claim(job)
            if isinstance(prepared, RecoveryState):
                state = prepared
                return state
            current = await self._database.manifests.refresh_if_clean()
            if current is None or not _job_matches_manifest(
                self._database.recovery_queue, current, job
            ):
                state = RecoveryState.SKIPPED
                return state
            manifest = prepared.manifest
            token = prepared.recovery_token
            pin_until = prepared.pin_recovery_until
            if token:
                await self._database.recovery_queue.store_claim_token(claim, token, pin_until)
            if self._email is None:
                raise EmailConfigurationError("A local email transport is required.")
            acknowledged = await self._email.send_messages([prepared.message])
            if acknowledged != 1:
                raise EmailTransportError("Email delivery was not acknowledged.")
            await self._record_campaign_success(manifest, job)
            state = RecoveryState.SENT
            return state
        except asyncio.CancelledError:
            raise
        except (
            CryptoDecryptionError,
            EmailConfigurationError,
            EmailTransportError,
            ManifestStorageError,
            MissingPinVaultError,
            PartialDeliveryError,
            QueueUnavailableError,
            TemplateError,
            ValueError,
            ZeroKnowledgeProofError,
        ):
            self._log_job_failure(job)
            return RecoveryState.FAILED
        finally:
            await self._finish_claim(claim, job, state, token=token, pin_until=pin_until)

    @staticmethod
    def _campaign_eligible(entry: EncryptedEntry, job: EmailRequest) -> bool:
        """Apply the fresh, send-time eligibility rule for each campaign kind."""
        if not isinstance(job.kind, EmailCampaignKind):
            return False
        return is_campaign_target_eligible(
            entry,
            kind=job.kind,
            include_revealed=job.include_revealed,
        )

    async def _record_campaign_success(self, manifest: DrawManifest, job: EmailRequest) -> None:
        """Apply acknowledged campaign side effects before releasing the queue claim."""
        await record_campaign_success(self._settings, self._database.manifests, manifest, job)
