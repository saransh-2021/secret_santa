"""Crash-safe orchestration for the configured automated event lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime

from backend.api.participant import TimelineStep
from backend.constants import (
    ARRIVAL_CAMPAIGN_KINDS,
    AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE,
    AUTOMATION_MAX_SLEEP_SECONDS,
    AUTOMATION_MILESTONE_LABELS,
    AUTOMATION_SUPERSEDED_BY,
    PBKDF2_ITERATIONS,
    AutomationMilestone,
    AutomationStepStatus,
    EmailCampaignKind,
    TimelineStepState,
)
from backend.database import (
    CampaignConflictError,
    DatabasePlugin,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
)
from backend.event import local_schedule_label, parse_local_schedule
from backend.models.domain import AutomationStepRecord, DrawManifest, EnvironmentSettings
from backend.services.campaigns import campaign_queue_targets, select_campaign_targets
from backend.services.environment_settings import (
    load_runtime_environment_settings,
    record_automation_step,
)
from backend.services.matcher import generate_verified_draw
from backend.settings import AppSettings

_TERMINAL_STEP_STATUSES = frozenset(
    {
        AutomationStepStatus.COMPLETED,
        AutomationStepStatus.SKIPPED,
        AutomationStepStatus.FAILED,
    }
)
_MINIMUM_DRAW_REGISTRATIONS = 2
logger = logging.getLogger(__name__)


def automation_timeline(
    settings: AppSettings,
    *,
    now: datetime | None = None,
) -> list[TimelineStep]:
    """Project configured local milestones and durable state into public-safe steps."""
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    timeline: list[TimelineStep] = []
    for milestone in AutomationMilestone:
        raw = getattr(settings, milestone.value)
        if raw is None:
            continue
        scheduled_for = parse_local_schedule(raw, settings.event_timezone)
        record = settings.automation_state.get(milestone)
        if record is not None and record.scheduled_for == scheduled_for:
            state = (
                TimelineStepState.ACTIVE
                if record.status == AutomationStepStatus.ENQUEUING
                else TimelineStepState(record.status.value)
            )
        elif current_now >= scheduled_for:
            state = TimelineStepState.ACTIVE
        else:
            state = TimelineStepState.UPCOMING
        timeline.append(
            TimelineStep(
                milestone=milestone,
                label=AUTOMATION_MILESTONE_LABELS[milestone],
                scheduled_at_utc=scheduled_for.isoformat().replace("+00:00", "Z"),
                state=state,
            )
        )
    return timeline


def registration_closes_label(settings: AppSettings) -> str | None:
    """Format the configured draw wall clock and timezone for participant display."""
    if settings.draw_at is None:
        return None
    return local_schedule_label(settings.draw_at, settings.event_timezone)


class AutomationSchedulerService:
    """Run due lifecycle milestones once through the durable settings ledger."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        database: DatabasePlugin,
        pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    ) -> None:
        """Bind the scheduler to one typed settings object and database plugin."""
        self._settings = settings
        self._database = database
        self._pbkdf2_iterations = pbkdf2_iterations
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        """Return whether the periodic scheduler task is active."""
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Start one background scheduler task without creating duplicates."""
        if self.is_running:
            return
        self._task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        """Cancel and await the background scheduler task cleanly."""
        task = self._task
        if task is None:
            return
        self._task = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def wake(self) -> None:
        """Wake a sleeping background pass after an external state change."""
        self._wake_event.set()

    async def run_once(self, *, now: datetime | None = None) -> None:
        """Run every currently due milestone once using one bounded pass."""
        current_now = self._as_utc(now or datetime.now(UTC))
        for milestone in AutomationMilestone:
            snapshot = await load_runtime_environment_settings(self._settings, self._database)
            environment = snapshot.current
            if not environment.automation_enabled:
                return
            settings = self._settings.apply_environment_settings(environment)
            if milestone == AutomationMilestone.DRAW:
                await self._run_draw(environment=environment, settings=settings, now=current_now)
            else:
                await self._run_campaign(
                    environment=environment,
                    settings=settings,
                    milestone=milestone,
                    now=current_now,
                )

    async def _run_draw(
        self,
        *,
        environment: EnvironmentSettings,
        settings: AppSettings,
        now: datetime,
    ) -> None:
        """Close signup, create or reuse one draw, and enqueue invitations once."""
        milestone = AutomationMilestone.DRAW
        scheduled_for = self._scheduled_for(environment, milestone)
        if scheduled_for is None or now < scheduled_for:
            return
        existing = environment.automation_state.get(milestone)
        if self._is_terminal(existing, scheduled_for):
            return
        manifest = await self._database.manifests.fetch_manifest()
        kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[milestone]
        if existing is None or existing.scheduled_for != scheduled_for:
            if manifest is not None and await self._database.recovery_queue.has_active_campaign(
                manifest, kind
            ):
                return
            claim = AutomationStepRecord(
                scheduled_for=scheduled_for,
                status=AutomationStepStatus.ENQUEUING,
                started_at=now,
            )
            try:
                await record_automation_step(
                    settings,
                    self._database,
                    milestone=milestone,
                    record=claim,
                    expected_updated_at=environment.updated_at,
                )
            except ManifestOverwriteError:
                return
        else:
            claim = existing

        if (
            claim.status == AutomationStepStatus.ENQUEUING
            and manifest is not None
            and await self._campaign_was_enqueued(manifest, kind, claim)
        ):
            await self._complete_campaign(settings, manifest, milestone, claim, now)
            return
        if claim.status == AutomationStepStatus.BLOCKED:
            if not await self._database.manifests.is_registration_open():
                return
            registrations = await self._database.manifests.fetch_registrations()
            if len(registrations) < _MINIMUM_DRAW_REGISTRATIONS:
                return
            claim = claim.model_copy(
                update={"status": AutomationStepStatus.ENQUEUING, "started_at": now}
            )
            await self._write_step(
                settings,
                milestone=milestone,
                record=claim,
            )

        await self._database.manifests.set_registration_open(False)
        registrations = await self._database.manifests.fetch_registrations()
        if len(registrations) < _MINIMUM_DRAW_REGISTRATIONS and manifest is None:
            await self._finish_step(
                settings,
                milestone=milestone,
                record=claim.model_copy(
                    update={
                        "status": AutomationStepStatus.BLOCKED,
                        "detail": (
                            f"At least {_MINIMUM_DRAW_REGISTRATIONS} registrations are required "
                            "to draw."
                        ),
                        "executed_at": now,
                    }
                ),
            )
            return

        if manifest is None:
            bundle = await asyncio.to_thread(
                generate_verified_draw,
                registrations,
                settings,
                pbkdf2_iterations=self._pbkdf2_iterations,
            )
            try:
                manifest = await self._database.manifests.initialize_manifest(bundle.manifest)
            except ManifestOverwriteError:
                manifest = await self._database.manifests.fetch_manifest()
                if manifest is None:
                    raise

        await self._enqueue_and_complete(
            settings,
            manifest=manifest,
            milestone=milestone,
            claim=claim,
            now=now,
        )

    async def _run_campaign(
        self,
        *,
        environment: EnvironmentSettings,
        settings: AppSettings,
        milestone: AutomationMilestone,
        now: datetime,
    ) -> None:
        """Queue one due non-draw milestone and durably record its result."""
        scheduled_for = self._scheduled_for(environment, milestone)
        if scheduled_for is None or now < scheduled_for:
            return
        existing = environment.automation_state.get(milestone)
        if self._is_terminal(existing, scheduled_for):
            return
        if self._is_superseded(environment, milestone, now):
            superseding = AUTOMATION_SUPERSEDED_BY[milestone]
            await self._finish_step(
                settings,
                milestone=milestone,
                record=AutomationStepRecord(
                    scheduled_for=scheduled_for,
                    status=AutomationStepStatus.SKIPPED,
                    started_at=now,
                    executed_at=now,
                    detail=f"Superseded by overdue {superseding.value} milestone.",
                ),
            )
            return

        manifest = await self._database.manifests.fetch_manifest()
        if manifest is None:
            await self._finish_step(
                settings,
                milestone=milestone,
                record=AutomationStepRecord(
                    scheduled_for=scheduled_for,
                    status=AutomationStepStatus.BLOCKED,
                    started_at=now,
                    executed_at=now,
                    detail="No active draw is available for this milestone.",
                ),
            )
            return

        kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[milestone]
        if existing is not None and existing.scheduled_for == scheduled_for:
            claim = existing
            if await self._campaign_was_enqueued(manifest, kind, claim):
                await self._complete_campaign(settings, manifest, milestone, claim, now)
                return
        else:
            if await self._database.recovery_queue.has_active_campaign(manifest, kind):
                return
            claim = AutomationStepRecord(
                scheduled_for=scheduled_for,
                status=AutomationStepStatus.ENQUEUING,
                started_at=now,
            )
            try:
                await record_automation_step(
                    settings,
                    self._database,
                    milestone=milestone,
                    record=claim,
                    expected_updated_at=environment.updated_at,
                )
            except ManifestOverwriteError:
                return

        await self._enqueue_and_complete(
            settings,
            manifest=manifest,
            milestone=milestone,
            claim=claim,
            now=now,
        )

    async def _enqueue_and_complete(
        self,
        settings: AppSettings,
        *,
        manifest: DrawManifest,
        milestone: AutomationMilestone,
        claim: AutomationStepRecord,
        now: datetime,
    ) -> None:
        """Select fresh targets, enqueue one campaign, then complete its ledger entry."""
        kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[milestone]
        giver_ids, selection_skipped_count = self._campaign_targets(manifest, kind)
        arrival_date_label = (
            settings.for_draw(manifest).target_arrival() if kind in ARRIVAL_CAMPAIGN_KINDS else ""
        )
        try:
            queued_count = await self._database.recovery_queue.enqueue_campaign(
                manifest,
                giver_ids=giver_ids,
                kind=kind,
                arrival_date_label=arrival_date_label,
            )
        except CampaignConflictError:
            if not await self._campaign_was_enqueued(manifest, kind, claim):
                raise
            queued_count = len(giver_ids)
        await self._finish_step(
            settings,
            milestone=milestone,
            record=claim.model_copy(
                update={
                    "draw_id": manifest.draw_id,
                    "status": AutomationStepStatus.COMPLETED,
                    "executed_at": now,
                    "queued_count": queued_count,
                    "skipped_count": selection_skipped_count,
                }
            ),
        )

    async def _complete_campaign(
        self,
        settings: AppSettings,
        manifest: DrawManifest,
        milestone: AutomationMilestone,
        claim: AutomationStepRecord,
        now: datetime,
    ) -> None:
        """Complete a recovered claim whose queue intent is already durable."""
        kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[milestone]
        giver_ids, selection_skipped_count = self._campaign_targets(manifest, kind)
        await self._finish_step(
            settings,
            milestone=milestone,
            record=claim.model_copy(
                update={
                    "draw_id": manifest.draw_id,
                    "status": AutomationStepStatus.COMPLETED,
                    "executed_at": now,
                    "queued_count": len(giver_ids),
                    "skipped_count": selection_skipped_count,
                }
            ),
        )

    async def _campaign_was_enqueued(
        self,
        manifest: DrawManifest,
        kind: EmailCampaignKind,
        claim: AutomationStepRecord,
    ) -> bool:
        """Prove a claim's exact selected targets were enqueued after it started."""
        if claim.started_at is None:
            return False
        expected, _ = self._campaign_targets(manifest, kind)
        actual = await self._database.recovery_queue.campaign_targets_since(
            manifest, kind, claim.started_at
        )
        return set(actual) == set(expected) and len(actual) == len(expected) and bool(expected)

    @staticmethod
    def _campaign_targets(
        manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[tuple[str, ...], int]:
        """Resolve the exact campaign audience and skipped count for this draw snapshot."""
        selection = select_campaign_targets(manifest, kind=kind)
        return campaign_queue_targets(manifest, kind, selection.giver_ids), selection.skipped_count

    async def _worker(self) -> None:
        """Run scheduler passes, sleeping to the next deadline or a bounded wakeable cap."""
        while True:
            self._wake_event.clear()
            try:
                await self.run_once()
                delay = await self._next_sleep_seconds()
            except asyncio.CancelledError:
                raise
            except ManifestOverwriteError:
                logger.warning(
                    "Scheduler pass skipped after a concurrent settings write.", exc_info=True
                )
                delay = AUTOMATION_MAX_SLEEP_SECONDS
            except QueueUnavailableError:
                logger.warning(
                    "Scheduler pass deferred because the email queue is unavailable.",
                    exc_info=True,
                )
                delay = AUTOMATION_MAX_SLEEP_SECONDS
            except ManifestStorageError as exc:
                if not exc.retryable:
                    raise
                logger.warning(
                    "Scheduler pass deferred because storage is temporarily unavailable.",
                    exc_info=True,
                )
                delay = AUTOMATION_MAX_SLEEP_SECONDS
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)

    async def _next_sleep_seconds(self, *, now: datetime | None = None) -> float:
        """Return the exact next pending UTC deadline, capped for external state changes."""
        current_now = self._as_utc(now or datetime.now(UTC))
        snapshot = await load_runtime_environment_settings(self._settings, self._database)
        environment = snapshot.current
        if not environment.automation_enabled:
            return AUTOMATION_MAX_SLEEP_SECONDS
        deadlines: list[datetime] = []
        for milestone in AutomationMilestone:
            scheduled_for = self._scheduled_for(environment, milestone)
            if scheduled_for is None:
                continue
            existing = environment.automation_state.get(milestone)
            if self._is_terminal(existing, scheduled_for):
                continue
            if (
                existing is not None
                and existing.status == AutomationStepStatus.BLOCKED
                and existing.scheduled_for == scheduled_for
            ):
                return AUTOMATION_MAX_SLEEP_SECONDS
            deadlines.append(scheduled_for)
        if not deadlines:
            return AUTOMATION_MAX_SLEEP_SECONDS
        seconds = (min(deadlines) - current_now).total_seconds()
        return min(AUTOMATION_MAX_SLEEP_SECONDS, max(0.0, seconds))

    async def _finish_step(
        self,
        settings: AppSettings,
        *,
        milestone: AutomationMilestone,
        record: AutomationStepRecord,
    ) -> None:
        """Write a terminal ledger state against the latest CAS version."""
        await self._write_step(settings, milestone=milestone, record=record)

    async def _write_step(
        self,
        settings: AppSettings,
        *,
        milestone: AutomationMilestone,
        record: AutomationStepRecord,
    ) -> None:
        """Write one ledger state against the latest CAS version."""
        snapshot = await load_runtime_environment_settings(settings, self._database)
        await record_automation_step(
            settings,
            self._database,
            milestone=milestone,
            record=record,
            expected_updated_at=snapshot.version,
        )

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        """Normalize one scheduler clock value to an aware UTC instant."""
        normalized = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return normalized.astimezone(UTC)

    @staticmethod
    def _scheduled_for(
        environment: EnvironmentSettings,
        milestone: AutomationMilestone,
    ) -> datetime | None:
        """Resolve one configured local schedule to its exact UTC instant."""
        raw = getattr(environment, milestone.value)
        if raw is None:
            return None
        return parse_local_schedule(raw, environment.event_timezone)

    @staticmethod
    def _is_terminal(
        existing: AutomationStepRecord | None,
        scheduled_for: datetime,
    ) -> bool:
        """Return whether the exact schedule already has an idempotent terminal record."""
        return bool(
            existing is not None
            and existing.scheduled_for == scheduled_for
            and existing.status in _TERMINAL_STEP_STATUSES
        )

    @staticmethod
    def _is_superseded(
        environment: EnvironmentSettings,
        milestone: AutomationMilestone,
        now: datetime,
    ) -> bool:
        """Identify obsolete reminder steps when their replacing milestone is overdue."""
        replacing = AUTOMATION_SUPERSEDED_BY.get(milestone)
        if replacing is None:
            return False
        replacing_at = AutomationSchedulerService._scheduled_for(environment, replacing)
        if replacing_at is None or now < replacing_at:
            return False
        if replacing == AutomationMilestone.DIRECT_REVEAL:
            return True
        scheduled_for = AutomationSchedulerService._scheduled_for(environment, milestone)
        replacing_record = environment.automation_state.get(replacing)
        return bool(
            scheduled_for is not None
            and (
                replacing_record is None
                or replacing_record.scheduled_for != replacing_at
                or replacing_record.executed_at is None
                or replacing_record.executed_at >= scheduled_for
            )
        )
