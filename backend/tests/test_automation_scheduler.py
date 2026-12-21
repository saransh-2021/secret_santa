"""TDD coverage for the autonomous event lifecycle scheduler."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from backend.constants import (
    AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE,
    AUTOMATION_MAX_SLEEP_SECONDS,
    AppEnv,
    AutomationMilestone,
    AutomationStepStatus,
    EmailCampaignKind,
    TimelineStepState,
)
from backend.database import (
    CampaignConflictError,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
)
from backend.event import parse_local_schedule
from backend.models.domain import (
    AutomationStepRecord,
    DrawManifest,
    EnvironmentSettings,
    ParticipantInput,
)
from backend.services.automation import AutomationSchedulerService, automation_timeline
from backend.services.environment_settings import record_automation_step
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, sample_manifest
from backend.tests.test_matcher_and_proof import _make_participants


async def test_draw_step_waits_until_due_then_runs_once() -> None:
    """Auto-draw closes signup, creates a verified draw, and queues invites only once."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="Asia/Kolkata",
        draw_at="2027-12-10T18:00",
        reveal_date=date(2027, 12, 22),
    )
    database = InMemoryDatabasePlugin()
    environment = EnvironmentSettings.from_app_settings(settings)
    await database.environment_settings.write_environment_settings(environment)
    participants: list[ParticipantInput] = _make_participants(3)
    await database.driver.store.write_registrations(participants, registration_open=True)
    scheduler = AutomationSchedulerService(
        settings,
        database=database,
        pbkdf2_iterations=1_000,
    )

    await scheduler.run_once(now=datetime(2027, 12, 10, 12, 29, tzinfo=UTC))
    assert await database.manifests.fetch_manifest() is None
    assert await database.manifests.fetch_registrations() == participants
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.automation_state == {}
    assert stored.registration_open is True

    due = datetime(2027, 12, 10, 12, 30, tzinfo=UTC)
    await scheduler.run_once(now=due)
    manifest = await database.manifests.fetch_manifest()
    assert manifest is not None
    assert len(manifest.entries) == 3
    assert all(entry.giver_id.startswith("p_") for entry in manifest.entries)
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert {(job.giver_id, job.kind) for job in jobs} == {
        (entry.giver_id, EmailCampaignKind.INVITES) for entry in manifest.entries
    }
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.active_draw_id == manifest.draw_id
    assert stored.registration_open is False
    record = stored.automation_state[AutomationMilestone.DRAW]
    assert record.status == AutomationStepStatus.COMPLETED
    assert record.scheduled_for == due
    assert record.draw_id == manifest.draw_id
    assert record.queued_count == 3

    await scheduler.run_once(now=due)
    repeated = await database.manifests.fetch_manifest()
    repeated_jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert repeated == manifest
    assert len(repeated_jobs) == 3


async def test_all_nine_steps_run_at_exact_utc_schedules_once() -> None:
    """Each lifecycle deadline queues its exact campaign and never repeats a completion."""
    schedules = {
        AutomationMilestone.DRAW: "2027-12-10T18:00",
        AutomationMilestone.REVEAL_REMINDER: "2027-12-11T18:00",
        AutomationMilestone.DIRECT_REVEAL: "2027-12-12T18:00",
        AutomationMilestone.DISPATCH_REQUEST: "2027-12-13T18:00",
        AutomationMilestone.DISPATCH_REMINDER: "2027-12-14T18:00",
        AutomationMilestone.RECEIPT_REQUEST: "2027-12-15T18:00",
        AutomationMilestone.RECEIPT_REMINDER: "2027-12-16T18:00",
        AutomationMilestone.REVEAL_DAY: "2027-12-17T18:00",
        AutomationMilestone.THANK_YOU: "2027-12-18T18:00",
    }
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="Asia/Kolkata",
        reveal_date=date(2027, 12, 22),
        **{milestone.value: schedule for milestone, schedule in schedules.items()},
    )
    database = InMemoryDatabasePlugin()
    environment = EnvironmentSettings.from_app_settings(settings)
    await database.environment_settings.write_environment_settings(environment)
    await database.driver.store.write_registrations(_make_participants(3), registration_open=True)
    scheduler = AutomationSchedulerService(settings, database=database, pbkdf2_iterations=1_000)

    for index, milestone in enumerate(AutomationMilestone):
        expected_utc = parse_local_schedule(schedules[milestone], "Asia/Kolkata")
        await scheduler.run_once(now=expected_utc)
        stored = await database.environment_settings.read_environment_settings()
        assert stored is not None
        record = stored.automation_state[milestone]
        assert record.status == AutomationStepStatus.COMPLETED
        assert record.scheduled_for == expected_utc

        if milestone == AutomationMilestone.DRAW:
            await database.manifests.record_reveal("p_001", expected_utc.isoformat())
        elif milestone == AutomationMilestone.DISPATCH_REQUEST:
            await database.manifests.record_dispatch_status(
                "p_001", dispatched=True, updated_at_iso=expected_utc.isoformat()
            )
        elif milestone == AutomationMilestone.RECEIPT_REQUEST:
            await database.manifests.record_receipt_status(
                "p_002", received=True, updated_at_iso=expected_utc.isoformat()
            )
        assert index == len(stored.automation_state) - 1

    manifest = await database.manifests.fetch_manifest()
    assert manifest is not None
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    campaign_counts = Counter(job.kind for job in jobs if isinstance(job.kind, EmailCampaignKind))
    assert campaign_counts == {
        EmailCampaignKind.INVITES: 3,
        EmailCampaignKind.REMINDERS: 2,
        EmailCampaignKind.UNREVEALED_FALLBACK: 2,
        EmailCampaignKind.DISPATCH_REQUEST: 3,
        EmailCampaignKind.DISPATCH_REMINDERS: 2,
        EmailCampaignKind.RECEIPT_REQUEST: 3,
        EmailCampaignKind.RECEIPT_REMINDERS: 2,
        EmailCampaignKind.REVEAL_DAY: 3,
        EmailCampaignKind.EVENT_THANK_YOU: 1,
    }
    first_jobs = list(jobs)

    final_now = parse_local_schedule(schedules[AutomationMilestone.THANK_YOU], "Asia/Kolkata")
    await scheduler.run_once(now=final_now)
    repeated_manifest = await database.manifests.fetch_manifest()
    assert repeated_manifest is not None
    repeated_jobs = await database.recovery_queue.ready_jobs(repeated_manifest, retry_failed=False)
    assert repeated_manifest == manifest
    assert repeated_jobs == first_jobs


async def test_blocked_draw_rechecks_reopened_registration_with_two_people() -> None:
    """A blocked draw remains retryable until signup is reopened with enough people."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="Asia/Kolkata",
        draw_at="2027-12-10T18:00",
        reveal_date=date(2027, 12, 22),
    )
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    await database.driver.store.write_registrations(_make_participants(1), registration_open=True)
    scheduler = AutomationSchedulerService(settings, database=database, pbkdf2_iterations=1_000)
    due = parse_local_schedule(settings.draw_at or "", settings.event_timezone)

    await scheduler.run_once(now=due)
    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert await database.manifests.is_registration_open() is False
    assert stored.automation_state[AutomationMilestone.DRAW].status == AutomationStepStatus.BLOCKED
    assert await database.manifests.fetch_manifest() is None

    await database.manifests.set_registration_open(True)
    await scheduler.run_once(now=due)
    blocked = await database.environment_settings.read_environment_settings()
    assert blocked is not None
    assert blocked.automation_state[AutomationMilestone.DRAW].status == AutomationStepStatus.BLOCKED

    await database.manifests.add_registration(
        name="Participant 002",
        email="person002@example.com",
        address="102 Evergreen Terrace, Block 2",
        phone="+919876500002",
    )
    await scheduler.run_once(now=due)
    completed = await database.environment_settings.read_environment_settings()
    manifest = await database.manifests.fetch_manifest()
    assert completed is not None
    assert manifest is not None
    assert (
        completed.automation_state[AutomationMilestone.DRAW].status
        == AutomationStepStatus.COMPLETED
    )
    assert len(await database.recovery_queue.ready_jobs(manifest, retry_failed=False)) == 2


async def test_crash_after_active_draw_resumes_invites_without_reinitializing() -> None:
    """An enqueuing draw with an active manifest queues missing invites and preserves the draw."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="UTC",
        draw_at="2027-12-10T18:00",
        reveal_date=date(2027, 12, 22),
    )
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    await database.driver.store.write_registrations(_make_participants(3), registration_open=True)
    manifest = sample_manifest("draw-existing-001", count=3)
    await database.manifests.initialize_manifest(manifest)
    due = parse_local_schedule(settings.draw_at or "", settings.event_timezone)
    current = await database.environment_settings.read_environment_settings()
    assert current is not None
    await record_automation_step(
        settings,
        database,
        milestone=AutomationMilestone.DRAW,
        record=AutomationStepRecord(
            scheduled_for=due,
            status=AutomationStepStatus.ENQUEUING,
            started_at=due,
        ),
        expected_updated_at=current.updated_at,
    )
    scheduler = AutomationSchedulerService(settings, database=database, pbkdf2_iterations=1_000)

    await scheduler.run_once(now=due)
    await scheduler.run_once(now=due)
    active = await database.manifests.fetch_manifest()
    stored = await database.environment_settings.read_environment_settings()
    assert active == manifest
    assert active is not None
    assert stored is not None
    assert (
        stored.automation_state[AutomationMilestone.DRAW].status == AutomationStepStatus.COMPLETED
    )
    assert len(await database.recovery_queue.ready_jobs(active, retry_failed=False)) == 3


async def test_crash_with_active_campaign_completes_without_duplicate_queue_rows() -> None:
    """An enqueuing milestone recovers an already-active campaign before another enqueue."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="UTC",
        draw_at="2027-12-10T18:00",
        direct_reveal_at="2027-12-12T18:00",
        reveal_date=date(2027, 12, 22),
    )
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    await database.driver.store.write_registrations(_make_participants(3), registration_open=True)
    scheduler = AutomationSchedulerService(settings, database=database, pbkdf2_iterations=1_000)
    draw_at = parse_local_schedule(settings.draw_at or "", settings.event_timezone)
    await scheduler.run_once(now=draw_at)
    manifest = await database.manifests.fetch_manifest()
    assert manifest is not None
    direct_at = parse_local_schedule(settings.direct_reveal_at or "", settings.event_timezone)
    direct_kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[AutomationMilestone.DIRECT_REVEAL]
    current = await database.environment_settings.read_environment_settings()
    assert current is not None
    await record_automation_step(
        settings,
        database,
        milestone=AutomationMilestone.DIRECT_REVEAL,
        record=AutomationStepRecord(
            scheduled_for=direct_at,
            status=AutomationStepStatus.ENQUEUING,
            started_at=datetime.now(UTC) - timedelta(seconds=1),
        ),
        expected_updated_at=current.updated_at,
    )
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
        kind=direct_kind,
    )

    await scheduler.run_once(now=direct_at)
    await scheduler.run_once(now=direct_at)
    stored = await database.environment_settings.read_environment_settings()
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert stored is not None
    assert (
        stored.automation_state[AutomationMilestone.DIRECT_REVEAL].status
        == AutomationStepStatus.COMPLETED
    )
    assert [job.kind for job in jobs].count(direct_kind) == 3


async def test_recovered_claim_requires_every_target_enqueued_after_claim_start() -> None:
    """An older partial campaign cannot falsely complete a recovered ENQUEUING claim."""
    scheduler, database, manifest, direct_at = await _setup_supersession_case(
        reminder=AutomationMilestone.REVEAL_REMINDER,
        replacing=AutomationMilestone.DIRECT_REVEAL,
    )
    kind = AUTOMATION_CAMPAIGN_KIND_BY_MILESTONE[AutomationMilestone.DIRECT_REVEAL]
    await database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=(manifest.entries[0].giver_id,),
        kind=kind,
    )
    current = await database.environment_settings.read_environment_settings()
    assert current is not None
    await record_automation_step(
        scheduler._settings,
        database,
        milestone=AutomationMilestone.DIRECT_REVEAL,
        record=AutomationStepRecord(
            scheduled_for=parse_local_schedule(
                scheduler._settings.direct_reveal_at or "", scheduler._settings.event_timezone
            ),
            status=AutomationStepStatus.ENQUEUING,
            started_at=datetime.now(UTC),
        ),
        expected_updated_at=current.updated_at,
    )

    with pytest.raises(CampaignConflictError):
        await scheduler.run_once(now=direct_at)

    stored = await database.environment_settings.read_environment_settings()
    assert stored is not None
    assert (
        stored.automation_state[AutomationMilestone.DIRECT_REVEAL].status
        == AutomationStepStatus.ENQUEUING
    )


async def test_downtime_supersedes_reveal_reminder_with_direct_reveal() -> None:
    """Downtime past both reveal deadlines skips the reminder and queues direct reveal."""
    scheduler, database, manifest, overdue = await _setup_supersession_case(
        reminder=AutomationMilestone.REVEAL_REMINDER,
        replacing=AutomationMilestone.DIRECT_REVEAL,
    )

    await scheduler.run_once(now=overdue)
    stored = await database.environment_settings.read_environment_settings()
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert stored is not None
    assert (
        stored.automation_state[AutomationMilestone.REVEAL_REMINDER].status
        == AutomationStepStatus.SKIPPED
    )
    assert EmailCampaignKind.REMINDERS not in {job.kind for job in jobs}
    assert EmailCampaignKind.UNREVEALED_FALLBACK in {job.kind for job in jobs}


@pytest.mark.parametrize(
    ("request_milestone", "reminder", "request_kind", "reminder_kind"),
    [
        (
            AutomationMilestone.DISPATCH_REQUEST,
            AutomationMilestone.DISPATCH_REMINDER,
            EmailCampaignKind.DISPATCH_REQUEST,
            EmailCampaignKind.DISPATCH_REMINDERS,
        ),
        (
            AutomationMilestone.RECEIPT_REQUEST,
            AutomationMilestone.RECEIPT_REMINDER,
            EmailCampaignKind.RECEIPT_REQUEST,
            EmailCampaignKind.RECEIPT_REMINDERS,
        ),
    ],
)
async def test_downtime_skips_check_in_reminder_when_request_is_also_overdue(
    request_milestone: AutomationMilestone,
    reminder: AutomationMilestone,
    request_kind: EmailCampaignKind,
    reminder_kind: EmailCampaignKind,
) -> None:
    """One overdue request runs while its obsolete same-family reminder is skipped."""
    scheduler, database, manifest, overdue = await _setup_supersession_case(
        reminder=reminder,
        replacing=request_milestone,
    )

    await scheduler.run_once(now=overdue)
    stored = await database.environment_settings.read_environment_settings()
    jobs = await database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    assert stored is not None
    assert stored.automation_state[request_milestone].status == AutomationStepStatus.COMPLETED
    assert stored.automation_state[reminder].status == AutomationStepStatus.SKIPPED
    assert request_kind in {job.kind for job in jobs}
    assert reminder_kind not in {job.kind for job in jobs}


@pytest.mark.parametrize(
    "error",
    [
        ManifestStorageError("temporary storage outage", retryable=True),
        ManifestOverwriteError("stale settings version"),
        QueueUnavailableError("temporary queue outage"),
    ],
)
async def test_background_scheduler_survives_documented_pass_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """One retryable pass failure does not terminate the durable scheduler task."""
    database = InMemoryDatabasePlugin()
    scheduler = AutomationSchedulerService(AppSettings(app_env=AppEnv.TEST), database=database)
    calls = 0
    ran = asyncio.Event()

    async def run_pass(*, now: datetime | None = None) -> None:
        nonlocal calls
        _ = now
        calls += 1
        ran.set()
        if calls == 1:
            raise error

    monkeypatch.setattr(scheduler, "run_once", run_pass)
    monkeypatch.setattr(
        scheduler,
        "_next_sleep_seconds",
        AsyncMock(return_value=AUTOMATION_MAX_SLEEP_SECONDS),
    )
    await scheduler.start()
    try:
        await asyncio.wait_for(ran.wait(), timeout=1)
        ran.clear()
        scheduler.wake()
        await asyncio.wait_for(ran.wait(), timeout=1)
        assert scheduler.is_running
    finally:
        await scheduler.stop()
    assert calls == 2


def test_enqueuing_timeline_state_is_explicitly_active() -> None:
    """The internal ENQUEUING status maps to the public ACTIVE state."""
    scheduled_for = datetime(2027, 12, 10, 18, tzinfo=UTC)
    environment = EnvironmentSettings.from_app_settings(
        AppSettings(
            app_env=AppEnv.TEST,
            automation_enabled=True,
            event_timezone="UTC",
            draw_at="2027-12-10T18:00",
            reveal_date=date(2027, 12, 22),
        )
    ).model_copy(
        update={
            "automation_state": {
                AutomationMilestone.DRAW: AutomationStepRecord(
                    scheduled_for=scheduled_for,
                    status=AutomationStepStatus.ENQUEUING,
                    started_at=scheduled_for,
                )
            }
        }
    )
    settings = AppSettings(app_env=AppEnv.TEST)
    settings.apply_environment_settings(environment)

    assert automation_timeline(settings, now=scheduled_for)[0].state == TimelineStepState.ACTIVE


async def test_background_scheduler_wakes_and_stops_and_sleep_is_capped() -> None:
    """Background operation wakes on demand and never waits beyond the shared cap."""
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="UTC",
        draw_at="2028-01-01T00:00",
        reveal_date=date(2028, 1, 2),
    )
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    scheduler = AutomationSchedulerService(settings, database=database)
    calls = 0
    ran = asyncio.Event()

    async def run_pass(*, now: datetime | None = None) -> None:
        nonlocal calls
        _ = now
        calls += 1
        ran.set()

    async def fixed_sleep(*, now: datetime | None = None) -> float:
        _ = now
        return 60.0

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(scheduler, "run_once", run_pass)
    monkeypatch.setattr(scheduler, "_next_sleep_seconds", fixed_sleep)
    try:
        await scheduler.start()
        await asyncio.wait_for(ran.wait(), timeout=1)
        ran.clear()
        scheduler.wake()
        await asyncio.wait_for(ran.wait(), timeout=1)
        await scheduler.stop()
    finally:
        monkeypatch.undo()

    assert calls == 2
    assert not scheduler.is_running
    cap = await AutomationSchedulerService(settings, database=database)._next_sleep_seconds(
        now=datetime(2027, 1, 1, tzinfo=UTC)
    )
    assert cap == AUTOMATION_MAX_SLEEP_SECONDS


async def _setup_supersession_case(
    *,
    reminder: AutomationMilestone,
    replacing: AutomationMilestone,
) -> tuple[AutomationSchedulerService, InMemoryDatabasePlugin, DrawManifest, datetime]:
    """Create one completed draw and return the clock after a reminder pair becomes due."""
    schedules: dict[str, str] = {"draw_at": "2027-12-10T18:00"}
    local_order = list(AutomationMilestone)
    reminder_index = local_order.index(reminder)
    replacing_index = local_order.index(replacing)
    earlier_index = min(reminder_index, replacing_index)
    later_index = max(reminder_index, replacing_index)
    earlier = reminder if reminder_index < replacing_index else replacing
    later = replacing if replacing_index > reminder_index else reminder
    schedules[earlier.value] = f"2027-12-{11 + earlier_index:02d}T18:00"
    schedules[later.value] = f"2027-12-{11 + later_index:02d}T19:00"
    settings = AppSettings(
        app_env=AppEnv.TEST,
        automation_enabled=True,
        event_timezone="UTC",
        reveal_date=date(2027, 12, 22),
        **schedules,
    )
    database = InMemoryDatabasePlugin()
    await database.environment_settings.write_environment_settings(
        EnvironmentSettings.from_app_settings(settings)
    )
    await database.driver.store.write_registrations(_make_participants(3), registration_open=True)
    scheduler = AutomationSchedulerService(settings, database=database, pbkdf2_iterations=1_000)
    draw_at = parse_local_schedule(settings.draw_at or "", settings.event_timezone)
    await scheduler.run_once(now=draw_at)
    manifest = await database.manifests.fetch_manifest()
    assert manifest is not None
    overdue = parse_local_schedule(schedules[later.value], settings.event_timezone)
    return scheduler, database, manifest, overdue
