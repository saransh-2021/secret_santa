"""Behaviour every DatabasePlugin must provide, independent of the database behind it."""

from __future__ import annotations

import importlib
import time
from datetime import UTC, datetime, timedelta

import pytest

from backend.constants import (
    RECOVERY_CLAIM_SECONDS,
    AppEnv,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database import (
    CampaignConflictError,
    DatabaseDriver,
    DatabasePlugin,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    RegistrationClosedError,
    StagedDatabase,
)
from backend.models.domain import EnvironmentSettings
from backend.services.matcher import generate_verified_draw
from backend.services.pairing_swaps import plan_reroll, prepare_swap
from backend.settings import AppSettings
from backend.tests.fakes import (
    InMemoryAsyncRedisClient,
    InMemoryDriver,
    InMemoryRecoveryQueue,
    make_staged_repository,
    sample_manifest,
)
from backend.tests.test_matcher_and_proof import _make_participants
from backend.tests.test_pairing_swaps import ITERATIONS, _cycle

BUFFERS = ["in_memory", "redis"]


def _make_plugin(buffer: str, driver: DatabaseDriver) -> StagedDatabase:
    """Build a staged database over the driver with the chosen buffer."""
    redis = InMemoryAsyncRedisClient() if buffer == "redis" else None
    return StagedDatabase(
        driver, make_staged_repository(driver.committed_store, redis_client=redis)
    )


@pytest.fixture(params=BUFFERS)
def buffer(request: pytest.FixtureRequest) -> str:
    """Name of the staging buffer under test."""
    return str(request.param)


@pytest.fixture
def plugin(driver: DatabaseDriver, buffer: str) -> StagedDatabase:
    """A staged database for the current driver and buffer."""
    return _make_plugin(buffer, driver)


async def test_initialize_refuses_silent_overwrite(plugin: StagedDatabase) -> None:
    """A second draw replaces the first only when a reinitialize is forced."""
    manifest = sample_manifest("draw-contract-001")
    await plugin.manifests.initialize_manifest(manifest)
    assert await plugin.manifests.fetch_manifest() == manifest
    with pytest.raises(ManifestOverwriteError):
        await plugin.manifests.initialize_manifest(sample_manifest("draw-contract-002"))
    replacement = sample_manifest("draw-contract-002")
    await plugin.manifests.initialize_manifest(replacement, force_reinitialize=True)
    assert await plugin.manifests.fetch_manifest() == replacement


async def test_tampered_manifest_is_rejected(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """A manifest whose commitment hash was altered is refused and not stored."""
    tampered = sample_manifest()
    tampered.entries[0].match_commitment_hash = "f" * 64
    with pytest.raises(ManifestImmutabilityError):
        await plugin.manifests.initialize_manifest(tampered)
    assert await driver.committed_store.read_committed_manifest() is None


async def test_stale_flush_is_refused_by_compare_and_set(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """A flush is refused when the stored draw changed after it was read."""
    await plugin.manifests.initialize_manifest(sample_manifest("draw-cas-001"))
    await plugin.manifests.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await driver.committed_store.write_committed_manifest(sample_manifest("draw-cas-002"))
    with pytest.raises(ManifestOverwriteError):
        await plugin.manifests.flush()
    assert not plugin.manifests.is_dirty
    current = await plugin.manifests.fetch_manifest()
    assert current is not None
    assert current.draw_id == "draw-cas-002"


async def test_status_updates_commit_and_survive_restart(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """Reveal and dispatch updates are saved and still there after a restart."""
    await plugin.manifests.initialize_manifest(sample_manifest())
    await plugin.manifests.record_reveal("p_002", "2026-12-10T10:00:00+00:00")
    await plugin.manifests.record_dispatch_status(
        "p_003", dispatched=True, updated_at_iso="2026-12-10T11:00:00+00:00"
    )
    assert await plugin.manifests.flush()
    restarted = _make_plugin("in_memory", driver)
    saved = await restarted.manifests.fetch_manifest()
    assert saved is not None
    by_id = {entry.giver_id: entry for entry in saved.entries}
    assert by_id["p_002"].status == ParticipantStatus.REVEALED
    assert by_id["p_002"].reveal_count == 1
    assert by_id["p_003"].dispatched is True
    reset = await restarted.manifests.reset_status(giver_ids=["p_002"])
    assert reset.entries[1].status == ParticipantStatus.PENDING
    assert reset.entries[1].previously_disclosed


async def test_environment_settings_persist_and_reject_stale_write(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """Runtime values round-trip and a stale CLI write cannot overwrite a newer row."""
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env="test"))
    await driver.committed_store.write_environment_settings(initial)
    assert await driver.committed_store.read_environment_settings() == initial

    newer = initial.model_copy(
        update={
            "pairing_swaps_enabled": True,
            "updated_at": initial.updated_at + timedelta(milliseconds=1),
        }
    )
    await driver.committed_store.write_environment_settings(
        newer, expected_updated_at=initial.updated_at
    )
    with pytest.raises(ManifestOverwriteError):
        await driver.committed_store.write_environment_settings(
            initial, expected_updated_at=initial.updated_at
        )
    stored = await plugin.environment_settings.read_environment_settings()
    assert stored is not None
    assert stored.pairing_swaps_enabled is True


async def test_email_worker_heartbeat_is_environment_scoped(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """Worker check-in/out updates operational state without requiring an active draw."""
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env="test"))
    await driver.committed_store.write_environment_settings(initial)
    assert initial.active_draw_id is None

    await plugin.environment_settings.check_in(EmailWorkerPlugin.SMTP)
    active = await plugin.environment_settings.read_environment_settings()
    assert active is not None
    assert active.email_worker_plugin == EmailWorkerPlugin.SMTP
    assert active.email_worker_checked_at is not None

    stale = active.model_copy(
        update={
            "email_worker_checked_at": active.email_worker_checked_at - timedelta(minutes=10),
            "updated_at": active.updated_at + timedelta(milliseconds=1),
        }
    )
    await plugin.environment_settings.write_environment_settings(
        stale, expected_updated_at=active.updated_at
    )
    manifest = sample_manifest()
    assert await plugin.recovery_queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    job = (await plugin.recovery_queue.pending(manifest, retry_failed=False))[0]
    claim = await plugin.recovery_queue.claim(job, retry_failed=False)
    assert claim is not None
    await plugin.recovery_queue.finish(claim, sent=False)
    refreshed = await plugin.environment_settings.read_environment_settings()
    assert refreshed is not None
    assert stale.email_worker_checked_at is not None
    assert refreshed.email_worker_checked_at is not None
    assert refreshed.email_worker_checked_at > stale.email_worker_checked_at

    await plugin.environment_settings.check_out()
    stopped = await plugin.environment_settings.read_environment_settings()
    assert stopped is not None
    assert stopped.email_worker_plugin == EmailWorkerPlugin.SMTP
    assert stopped.email_worker_checked_at is None


async def test_registration_closes_on_draw_and_persists(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """Registration shuts when the draw is made and the state survives a restart."""
    repo = plugin.manifests
    assert await repo.is_registration_open()
    roster = await repo.add_registration(
        name="John Doe", email="johndoe@example.com", address="1 Test Street"
    )
    assert [p.name for p in roster] == ["John Doe"]
    await repo.initialize_manifest(sample_manifest())
    assert not await repo.is_registration_open()
    with pytest.raises(RegistrationClosedError):
        await repo.add_registration(
            name="Jane Doe", email="janedoe@example.com", address="2 Test Street"
        )
    assert await repo.set_registration_open(True)
    restarted = _make_plugin("in_memory", driver)
    assert await restarted.manifests.is_registration_open()
    assert [p.name for p in await restarted.manifests.fetch_registrations()] == ["John Doe"]


async def test_registration_defaults_closed_when_draw_exists_without_state(
    driver: DatabaseDriver,
) -> None:
    """A stored draw with no saved registration state counts as closed."""
    await driver.committed_store.write_committed_manifest(sample_manifest())
    assert not await _make_plugin("in_memory", driver).manifests.is_registration_open()


async def test_pairing_rotation_is_conditional(buffer: str, driver: DatabaseDriver) -> None:
    """New pairings are written only if nothing changed since they were planned."""
    settings = AppSettings(deterministic_seed=55, pairing_swaps_enabled=True)
    bundle = generate_verified_draw(_make_participants(9), settings, pbkdf2_iterations=ITERATIONS)
    plugin = _make_plugin(buffer, driver)
    repo = plugin.manifests
    original = await repo.initialize_manifest(bundle.manifest)
    order = _cycle(bundle, original)
    plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)
    await repo.record_reveal(order[1], "now")
    with pytest.raises(ManifestOverwriteError):
        await repo.replace_pairings(original, updated, plan.order)
    current = await repo.refresh_if_clean()
    assert current is not None
    plan = await plan_reroll(current, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(current, plan, settings, pbkdf2_iterations=ITERATIONS)
    await repo.replace_pairings(current, updated, plan.order)
    assert await repo.refresh_if_clean() == updated
    assert await driver.committed_store.read_committed_manifest() == updated
    with pytest.raises(ManifestOverwriteError):
        await repo.record_current_reveal(original.entries[0], "during swap")
    with pytest.raises(ManifestOverwriteError):
        await repo.replace_pairings(current, updated, plan.order)


async def test_queue_claim_cooldown_and_single_use_consume(plugin: DatabasePlugin) -> None:
    """A recovery job is claimed once, then its token works only one time."""
    queue = plugin.recovery_queue
    manifest = sample_manifest()
    assert not await queue.enqueue(manifest, None, RecoveryKind.PIN)
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    assert not await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    jobs = await queue.pending(manifest, retry_failed=False)
    assert [(job.giver_id, job.kind) for job in jobs] == [("p_001", RecoveryKind.PIN)]
    assert jobs[0].scope == queue.scope(manifest)
    claim = await queue.claim(jobs[0], retry_failed=False)
    assert claim is not None
    assert await queue.claim(jobs[0], retry_failed=True) is None
    await queue.finish(claim, sent=True, token="one-time-token", pin_until=2**40)
    assert not await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    assert await queue.consume(manifest, "one-time-token") == "p_001"
    assert await queue.consume(manifest, "one-time-token") is None
    await queue.check_in(manifest)
    summary = await queue.summary(manifest)
    assert summary.counts[RecoveryKind.PIN][RecoveryState.SENT] == 1
    assert summary.total(RecoveryState.PENDING) == 0
    assert summary.checked_at is not None


async def test_expired_claim_needs_review_and_cannot_be_auto_reclaimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expired lease is organizer review, not a failed worker retry."""
    now = 100
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now)
    queue = InMemoryRecoveryQueue(environment=AppEnv.TEST, cooldown_seconds=10)
    manifest = sample_manifest()
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    job = (await queue.pending(manifest, retry_failed=False))[0]
    assert await queue.claim(job, retry_failed=False) is not None

    now += RECOVERY_CLAIM_SECONDS + 1
    summary = await queue.summary(manifest)
    assert summary.counts[RecoveryKind.PIN][RecoveryState.NEEDS_REVIEW] == 1
    assert await queue.pending(manifest, retry_failed=True) == []


async def test_storage_plugin_preserves_uncertain_pin_review(
    plugin: DatabasePlugin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every storage plugin can reveal and confirm an uncertain PIN send once."""
    clock = datetime.now(UTC)
    monkeypatch.setattr(time, "time", lambda: clock.timestamp())
    queue = plugin.recovery_queue
    repository_module = importlib.import_module(type(queue).__module__)
    if hasattr(repository_module, "utc_now_milliseconds"):
        monkeypatch.setattr(repository_module, "utc_now_milliseconds", lambda: clock)
    manifest = sample_manifest()
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    job = (await queue.pending(manifest, retry_failed=False))[0]
    claim = await queue.claim(job, retry_failed=False)
    assert claim is not None
    await queue.store_claim_token(claim, "storage-review-token", int(clock.timestamp()) + 600)

    clock += timedelta(seconds=RECOVERY_CLAIM_SECONDS + 1)
    reviews = await queue.review_jobs(manifest)
    assert len(reviews) == 1
    review_claim = await queue.claim_review(reviews[0])
    assert review_claim is not None
    await queue.finish_review(review_claim, EmailReviewAction.MARK_SENT)
    assert await queue.consume(manifest, "storage-review-token") == "p_001"

    assert (
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_002",),
            kind=EmailCampaignKind.DISPATCH_REQUEST,
        )
        == 1
    )
    campaign_job = next(
        job
        for job in await queue.ready_jobs(manifest, retry_failed=False)
        if isinstance(job.kind, EmailCampaignKind)
    )
    campaign_claim = await queue.claim(campaign_job, retry_failed=False)
    assert campaign_claim is not None
    clock += timedelta(seconds=RECOVERY_CLAIM_SECONDS + 1)
    reviews = await queue.review_jobs(manifest)
    assert [(job.giver_id, job.kind) for job in reviews] == [
        ("p_002", EmailCampaignKind.DISPATCH_REQUEST)
    ]
    assert await queue.failed_campaign_targets(manifest, EmailCampaignKind.DISPATCH_REQUEST) == ()
    retry_at = await queue.campaign_retry_at(manifest, EmailCampaignKind.DISPATCH_REQUEST)
    assert retry_at is not None
    assert (
        await queue.retry_campaign(
            manifest,
            kind=EmailCampaignKind.DISPATCH_REQUEST,
            giver_ids=("p_002",),
            retry_at=retry_at,
        )
        == 0
    )
    review_claim = await queue.claim_review(reviews[0])
    assert review_claim is not None
    await queue.finish_review(review_claim, EmailReviewAction.RETRY)
    assert campaign_job in await queue.ready_jobs(manifest, retry_failed=False)


async def test_organizer_review_resolves_uncertain_pin_and_campaign_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Organizer review preserves a sent PIN link or explicitly requeues a campaign."""
    now = 100
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now)
    queue = InMemoryRecoveryQueue(environment=AppEnv.TEST, cooldown_seconds=10)
    manifest = sample_manifest()
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    pin_job = (await queue.pending(manifest, retry_failed=False))[0]
    pin_claim = await queue.claim(pin_job, retry_failed=False)
    assert pin_claim is not None
    await queue.store_claim_token(pin_claim, "one-time-token", now + 600)

    assert (
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_002",),
            kind=EmailCampaignKind.DISPATCH_REQUEST,
        )
        == 1
    )
    campaign_job = next(
        job
        for job in await queue.ready_jobs(manifest, retry_failed=False)
        if isinstance(job.kind, EmailCampaignKind)
    )
    campaign_claim = await queue.claim(campaign_job, retry_failed=False)
    assert campaign_claim is not None

    now += RECOVERY_CLAIM_SECONDS + 1
    reviews = await queue.review_jobs(manifest)
    assert {(job.giver_id, job.kind) for job in reviews} == {
        ("p_001", RecoveryKind.PIN),
        ("p_002", EmailCampaignKind.DISPATCH_REQUEST),
    }

    pin_review = await queue.claim_review(pin_job)
    assert pin_review is not None
    await queue.finish_review(pin_review, EmailReviewAction.MARK_SENT)
    assert await queue.consume(manifest, "one-time-token") == "p_001"

    campaign_review = await queue.claim_review(campaign_job)
    assert campaign_review is not None
    await queue.finish_review(campaign_review, EmailReviewAction.RETRY)
    assert campaign_job in await queue.ready_jobs(manifest, retry_failed=False)


async def test_queue_retention_provider_expires_recovery_and_campaign_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live retention provider expires both request shapes without a restart."""
    now = 100
    retention = {"seconds": 60}
    monkeypatch.setattr("backend.tests.fakes.time.time", lambda: now)
    queue = InMemoryRecoveryQueue(
        environment=AppEnv.TEST,
        cooldown_seconds=10,
        retention_seconds=lambda: retention["seconds"],
    )
    manifest = sample_manifest()
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    assert (
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_002",),
            kind=EmailCampaignKind.INVITES,
        )
        == 1
    )
    assert len(await queue.ready_jobs(manifest, retry_failed=False)) == 2

    retention["seconds"] = 120
    now += 121
    assert await queue.ready_jobs(manifest, retry_failed=False) == []
    assert not await queue.has_active_campaign(manifest, EmailCampaignKind.INVITES)

    assert await queue.enqueue(manifest, "p_001", RecoveryKind.PIN)
    assert (
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_002",),
            kind=EmailCampaignKind.INVITES,
        )
        == 1
    )
    jobs = await queue.ready_jobs(manifest, retry_failed=False)
    campaign = next(job for job in jobs if isinstance(job.kind, EmailCampaignKind))
    assert isinstance(campaign.kind, EmailCampaignKind)
    claim = await queue.claim(campaign, retry_failed=False)
    assert claim is not None
    await queue.finish(claim, sent=False)
    retry_at = await queue.campaign_retry_at(manifest, campaign.kind)
    assert retry_at is not None

    now += retention["seconds"] + 1
    assert await queue.failed_campaign_targets(manifest, EmailCampaignKind.INVITES) == ()
    assert (
        await queue.retry_campaign(
            manifest,
            kind=EmailCampaignKind.INVITES,
            giver_ids=(campaign.giver_id,),
            retry_at=retry_at,
        )
        == 0
    )


async def test_campaign_queue_conflict_priority_claim_and_retry(plugin: DatabasePlugin) -> None:
    """Campaign intent rows stay bounded, atomic, retry-safe and recovery-first."""
    queue = plugin.recovery_queue
    manifest = sample_manifest()
    kind = EmailCampaignKind.REMINDERS
    with pytest.raises(ValueError, match="active draw"):
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_999",),
            kind=kind,
        )
    queued = await queue.enqueue_campaign(
        manifest,
        giver_ids=("p_001", "p_002"),
        kind=kind,
        arrival_date_label="Dec 20th",
        include_revealed=True,
    )
    assert queued == 2
    with pytest.raises(CampaignConflictError):
        await queue.enqueue_campaign(
            manifest,
            giver_ids=("p_001",),
            kind=kind,
            arrival_date_label="Dec 20th",
            include_revealed=True,
        )
    assert await queue.enqueue(manifest, "p_003", RecoveryKind.DISPATCH)

    jobs = await queue.ready_jobs(manifest, retry_failed=False)
    assert [job.kind for job in jobs] == [RecoveryKind.DISPATCH, kind, kind]
    recovery_claim = await queue.claim(jobs[0], retry_failed=False)
    assert recovery_claim is not None
    await queue.finish(recovery_claim, sent=True)

    campaign_claim = await queue.claim(jobs[1], retry_failed=False)
    assert campaign_claim is not None
    await queue.finish(campaign_claim, sent=False, state=RecoveryState.SKIPPED)
    failed_claim = await queue.claim(jobs[2], retry_failed=False)
    assert failed_claim is not None
    await queue.finish(failed_claim, sent=False)
    retry_at = await queue.campaign_retry_at(manifest, kind)
    assert retry_at is not None
    retried = await queue.retry_campaign(
        manifest,
        kind=kind,
        giver_ids=("p_002",),
        retry_at=retry_at,
    )
    assert retried == 1
    retry_jobs = await queue.ready_jobs(manifest, retry_failed=False)
    assert [(job.giver_id, job.kind) for job in retry_jobs] == [("p_002", kind)]


async def test_queue_scope_separates_draws(plugin: DatabasePlugin) -> None:
    """Two different draws get two different queue scopes."""
    queue = plugin.recovery_queue
    assert queue.scope(sample_manifest("draw-a")) != queue.scope(sample_manifest("draw-b"))


async def test_disconnect_commits_staged_changes_and_closes(
    buffer: str, driver: DatabaseDriver
) -> None:
    """Disconnect saves pending changes first, then closes the driver."""
    plugin = _make_plugin(buffer, driver)
    await plugin.connect()
    await plugin.manifests.initialize_manifest(sample_manifest())
    await plugin.manifests.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await plugin.disconnect()
    saved = await driver.committed_store.read_committed_manifest()
    assert saved is not None
    assert saved.entries[0].reveal_count == 1
    if isinstance(driver, InMemoryDriver):
        assert (driver.open_calls, driver.close_calls) == (2, 1)
