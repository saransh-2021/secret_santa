"""Behaviour every DatabasePlugin must provide, independent of the database behind it."""

from __future__ import annotations

import importlib
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from backend.constants import (
    RECOVERY_CLAIM_SECONDS,
    AppEnv,
    AutomationMilestone,
    AutomationStepStatus,
    CheckInPurpose,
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
    RelationalDatabase,
)
from backend.database.mutations import (
    apply_check_in_status_mutation,
    apply_dispatch_status_mutation,
)
from backend.database.plugins.postgres import operations as postgres_operations
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.models.domain import AutomationStepRecord, EnvironmentSettings, ParticipantInput
from backend.services.matcher import generate_verified_draw
from backend.services.pairing_swaps import plan_reroll, prepare_swap
from backend.settings import AppSettings
from backend.tests.fakes import (
    InMemoryDriver,
    InMemoryRecoveryQueue,
    make_relational_repository,
    sample_manifest,
)
from backend.tests.test_matcher_and_proof import _make_participants
from backend.tests.test_pairing_swaps import ITERATIONS, _cycle


def _make_plugin(driver: DatabaseDriver) -> RelationalDatabase:
    """Build a direct relational database over the driver."""
    return RelationalDatabase(driver, make_relational_repository(driver.committed_store))


@pytest.fixture
def plugin(driver: DatabaseDriver) -> RelationalDatabase:
    """A direct relational database for the current driver."""
    return _make_plugin(driver)


def test_old_manifest_loads_receipt_defaults_without_changing_hash() -> None:
    """Receipt fields default on old manifests and never enter pairing integrity."""
    manifest = sample_manifest()
    payload = manifest.model_dump(mode="json")
    for entry in payload["entries"]:
        entry.pop("receipt_request", None)
        entry.pop("received", None)
        entry.pop("received_at", None)

    loaded = manifest.model_validate(payload)

    assert loaded.manifest_hash == manifest.manifest_hash
    assert loaded.verify_integrity()
    assert all(entry.receipt_request is None for entry in loaded.entries)
    assert all(entry.received is None for entry in loaded.entries)
    assert all(entry.received_at is None for entry in loaded.entries)


async def test_initialize_refuses_silent_overwrite(plugin: RelationalDatabase) -> None:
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
    plugin: RelationalDatabase, driver: DatabaseDriver
) -> None:
    """A manifest whose commitment hash was altered is refused and not stored."""
    tampered = sample_manifest()
    tampered.entries[0].match_commitment_hash = "f" * 64
    with pytest.raises(ManifestImmutabilityError):
        await plugin.manifests.initialize_manifest(tampered)
    assert await driver.committed_store.read_active_draw() is None


async def test_status_mutations_commit_without_staging(plugin: RelationalDatabase) -> None:
    """Focused mutations are durable immediately and never leave a whole draw dirty."""
    await plugin.manifests.initialize_manifest(sample_manifest("draw-direct-001"))
    await plugin.manifests.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    assert not plugin.manifests.is_dirty
    assert not await plugin.manifests.flush()


def test_purpose_status_mutation_preserves_dispatch_behavior() -> None:
    """The generic helper matches the existing dispatch wrapper for fresh and stale email writes."""
    manifest = sample_manifest()
    generic = apply_check_in_status_mutation(
        manifest,
        "p_003",
        answer=True,
        updated_at_iso="2026-12-10T11:00:00+00:00",
        email_draw_id=manifest.draw_id,
        purpose=CheckInPurpose.DISPATCH,
    )
    dispatch = apply_dispatch_status_mutation(
        manifest,
        "p_003",
        dispatched=True,
        updated_at_iso="2026-12-10T11:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )
    assert generic == dispatch

    generic_duplicate = apply_check_in_status_mutation(
        generic[0],
        "p_003",
        answer=False,
        updated_at_iso="2026-12-10T12:00:00+00:00",
        email_draw_id=manifest.draw_id,
        purpose=CheckInPurpose.DISPATCH,
    )
    assert generic_duplicate[0] is generic[0]
    assert generic_duplicate[1].dispatched is True


def test_purpose_status_mutation_clears_unanswered_timestamp_only() -> None:
    """Clearing one check-in returns it to unanswered without changing unrelated state."""
    manifest = sample_manifest()
    manifest.entries[2].dispatched = True
    manifest.entries[2].dispatched_at = "2026-12-10T10:00:00+00:00"
    manifest.entries[2].received = False
    manifest.entries[2].received_at = "2026-12-10T10:30:00+00:00"
    original = manifest.model_copy(deep=True)

    updated, entry = apply_check_in_status_mutation(
        manifest,
        "p_003",
        answer=None,
        updated_at_iso="2026-12-10T11:00:00+00:00",
        purpose=CheckInPurpose.DISPATCH,
    )

    assert entry.dispatched is None
    assert entry.dispatched_at is None
    assert entry.received is False
    assert entry.received_at == original.entries[2].received_at
    assert entry.immutable_fingerprint() == original.entries[2].immutable_fingerprint()
    assert updated.entries[2] == entry


async def test_repository_routes_check_in_status_by_purpose(plugin: RelationalDatabase) -> None:
    """The generic repository method selects the matching legacy status writer."""
    await plugin.manifests.initialize_manifest(sample_manifest())

    dispatch_time = "2026-12-10T10:00:00+00:00"
    receipt_time = "2026-12-10T11:00:00+00:00"
    dispatch = await plugin.manifests.record_check_in_status(
        "p_001",
        answer=True,
        updated_at_iso=dispatch_time,
        purpose=CheckInPurpose.DISPATCH,
    )
    receipt = await plugin.manifests.record_check_in_status(
        "p_001",
        answer=False,
        updated_at_iso=receipt_time,
        purpose=CheckInPurpose.RECEIPT,
    )

    assert dispatch.dispatched is True
    assert dispatch.dispatched_at == dispatch_time
    assert receipt.received is False
    assert receipt.received_at == receipt_time
    assert receipt.dispatched is True


@pytest.mark.parametrize("answer", [True, False, None])
async def test_repository_persists_all_check_in_states(
    plugin: RelationalDatabase, answer: bool | None
) -> None:
    """Every provider persists and reloads Yes, No, and Unanswered check-ins."""
    manifest = sample_manifest("draw-tri-state")
    await plugin.manifests.initialize_manifest(manifest)
    updated_at = "2026-12-10T10:00:00+00:00"

    dispatch = await plugin.manifests.record_dispatch_status(
        "p_001",
        dispatched=answer,
        updated_at_iso=updated_at,
        expected_draw_id=manifest.draw_id,
    )
    receipt = await plugin.manifests.record_receipt_status(
        "p_001",
        received=answer,
        updated_at_iso=updated_at,
        expected_draw_id=manifest.draw_id,
    )

    saved = await plugin.manifests.fetch_manifest()
    assert saved is not None
    assert dispatch.dispatched is answer
    assert dispatch.dispatched_at == (None if answer is None else updated_at)
    assert receipt.received is answer
    assert receipt.received_at == (None if answer is None else updated_at)
    assert saved.entries[0].dispatched is answer
    assert saved.entries[0].received is answer


@pytest.mark.parametrize("purpose", [CheckInPurpose.DISPATCH, CheckInPurpose.RECEIPT])
async def test_repository_rejects_stale_manual_check_in_draw(
    plugin: RelationalDatabase, purpose: CheckInPurpose
) -> None:
    """Manual check-in writes refuse a draw that changed after the organizer read it."""
    manifest = sample_manifest("draw-current")
    await plugin.manifests.initialize_manifest(manifest)

    with pytest.raises(ManifestOverwriteError):
        await plugin.manifests.record_check_in_status(
            "p_001",
            answer=True,
            updated_at_iso="2026-12-10T10:00:00+00:00",
            purpose=purpose,
            expected_draw_id="draw-stale",
        )


async def test_repository_dispatch_and_receipt_statuses_are_independent_and_reset_safe(
    plugin: RelationalDatabase,
) -> None:
    """Dispatch reset cannot clear a recipient's independent receipt confirmation."""
    manifest = sample_manifest()
    await plugin.manifests.initialize_manifest(manifest)
    await plugin.manifests.mark_receipt_requested(
        draw_id=manifest.draw_id,
        giver_ids=["p_003"],
        arrival_date_label="Dec 24th",
    )
    dispatch_time = "2026-12-10T10:00:00+00:00"
    receipt_time = "2026-12-10T11:00:00+00:00"
    await plugin.manifests.record_dispatch_status(
        "p_003", dispatched=True, updated_at_iso=dispatch_time
    )
    await plugin.manifests.record_receipt_status(
        "p_003", received=False, updated_at_iso=receipt_time
    )

    current = await plugin.manifests.fetch_manifest()
    assert current is not None
    entry = current.entries[2]
    assert entry.dispatch_request is None
    assert entry.dispatched is True
    assert entry.receipt_request is not None
    assert entry.receipt_request.arrival_date_label == "Dec 24th"
    assert entry.received is False
    assert entry.received_at == receipt_time

    await plugin.manifests.reset_status(giver_ids=["p_003"])
    reset = await plugin.manifests.fetch_manifest()
    assert reset is not None
    reset_entry = reset.entries[2]
    assert reset_entry.dispatched is None
    assert reset_entry.receipt_request == entry.receipt_request
    assert reset_entry.received is False
    assert reset_entry.received_at == receipt_time


async def test_status_updates_commit_and_survive_restart(
    plugin: RelationalDatabase, driver: DatabaseDriver
) -> None:
    """Reveal and dispatch updates are saved and still there after a restart."""
    await plugin.manifests.initialize_manifest(sample_manifest())
    await plugin.manifests.record_reveal("p_002", "2026-12-10T10:00:00+00:00")
    await plugin.manifests.record_dispatch_status(
        "p_003", dispatched=True, updated_at_iso="2026-12-10T11:00:00+00:00"
    )
    assert not await plugin.manifests.flush()
    restarted = _make_plugin(driver)
    saved = await restarted.manifests.fetch_manifest()
    assert saved is not None
    by_id = {entry.giver_id: entry for entry in saved.entries}
    assert by_id["p_002"].status == ParticipantStatus.REVEALED
    assert by_id["p_002"].reveal_count == 1
    assert by_id["p_003"].dispatched is True
    if not isinstance(driver, InMemoryDriver):
        return
    reset = await restarted.manifests.reset_status(giver_ids=["p_002"])
    assert reset.entries[1].status == ParticipantStatus.PENDING
    assert reset.entries[1].previously_disclosed


async def test_environment_settings_persist_and_reject_stale_write(
    plugin: RelationalDatabase, driver: DatabaseDriver
) -> None:
    """Runtime values round-trip and a stale CLI write cannot overwrite a newer row."""
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env="test"))
    await driver.committed_store.write_environment_settings(initial)
    assert await driver.committed_store.read_environment_settings() == initial

    newer = initial.model_copy(
        update={
            "event_name": "Secret Santa Updated",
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
    assert stored.event_name == "Secret Santa Updated"


async def test_registration_writes_require_the_expected_settings_version(
    driver: DatabaseDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close and add both propagate the settings revision that guards their roster write."""
    store = driver.committed_store
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env=AppEnv.TEST))
    await store.write_environment_settings(initial)
    current = await store.read_environment_settings()
    assert current is not None
    observed_versions: list[datetime | None] = []
    original_write = store.write_registrations

    async def tracked_write(
        participants: Sequence[object],
        *,
        registration_open: bool,
        expected_updated_at: datetime | None = None,
    ) -> None:
        observed_versions.append(expected_updated_at)
        await original_write(
            cast(list[ParticipantInput], participants),
            registration_open=registration_open,
            expected_updated_at=expected_updated_at,
        )

    monkeypatch.setattr(store, "write_registrations", tracked_write)
    repository = make_relational_repository(store)
    await repository.add_registration(
        name="John Doe",
        email="johndoe@example.com",
        address="1 Test Street",
        phone="+91 98765 43210",
    )
    await repository.set_registration_open(False)
    assert observed_versions
    assert all(version is not None for version in observed_versions)

    stale = current.updated_at
    with pytest.raises(ManifestOverwriteError):
        await store.write_registrations(
            [],
            registration_open=False,
            expected_updated_at=stale,
        )
    participants, is_open = await store.read_registrations()
    assert len(participants) == 1
    assert is_open is False


async def test_email_worker_heartbeat_uses_versioned_environment_settings(
    plugin: RelationalDatabase, driver: DatabaseDriver
) -> None:
    """Worker check-in/out updates operational state without replacing the scheduler ledger."""
    ledger = AutomationStepRecord(
        scheduled_for=datetime(2027, 12, 10, 18, tzinfo=UTC),
        draw_id="draw-ledger",
        status=AutomationStepStatus.COMPLETED,
        executed_at=datetime(2027, 12, 10, 18, 1, tzinfo=UTC),
        queued_count=5,
    )
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env="test")).model_copy(
        update={"automation_state": {AutomationMilestone.DRAW: ledger}}
    )
    await driver.committed_store.write_environment_settings(initial)
    assert initial.active_draw_id is None

    await plugin.environment_settings.check_in(EmailWorkerPlugin.SMTP)
    active = await plugin.environment_settings.read_environment_settings()
    assert active is not None
    assert active.email_worker_plugin == EmailWorkerPlugin.SMTP
    assert active.email_worker_checked_at is not None
    assert active.automation_state == {AutomationMilestone.DRAW: ledger}

    await plugin.environment_settings.check_out()
    stopped = await plugin.environment_settings.read_environment_settings()
    assert stopped is not None
    assert stopped.email_worker_plugin == EmailWorkerPlugin.SMTP
    assert stopped.email_worker_checked_at is None
    assert stopped.automation_state == {AutomationMilestone.DRAW: ledger}


async def test_environment_settings_canonicalize_high_precision_versions(
    driver: DatabaseDriver,
) -> None:
    """A model-copy timestamp remains usable as the next conditional version."""
    initial = EnvironmentSettings.from_app_settings(AppSettings(app_env="test"))
    precise = initial.model_copy(
        update={"updated_at": initial.updated_at.replace(microsecond=123456)}
    )
    await driver.committed_store.write_environment_settings(precise)
    stored = await driver.committed_store.read_environment_settings()
    assert stored is not None
    assert stored.updated_at.microsecond % 1000 == 0
    updated = stored.model_copy(
        update={
            "event_name": "Secret Santa Updated",
            "updated_at": stored.updated_at,
        }
    )
    await driver.committed_store.write_environment_settings(
        updated, expected_updated_at=precise.updated_at
    )
    saved = await driver.committed_store.read_environment_settings()
    assert saved is not None
    assert saved.event_name == "Secret Santa Updated"
    assert saved.updated_at > stored.updated_at


async def test_environment_settings_can_change_after_relational_draw_activation(
    driver: DatabaseDriver,
) -> None:
    """Activation timestamps remain valid compare-and-swap versions for later settings writes."""
    if isinstance(driver, InMemoryDriver):
        pytest.skip("The relational environment row is plugin-specific.")
    store = driver.committed_store
    await store.create_draw(sample_manifest("draw-settings-after-activation"))
    current = await store.read_environment_settings()
    assert current is not None
    updated = current.model_copy(
        update={
            "event_name": "Secret Santa Updated",
            "updated_at": current.updated_at + timedelta(milliseconds=1),
        }
    )
    await store.write_environment_settings(updated, expected_updated_at=current.updated_at)
    assert await store.read_environment_settings() == updated


async def test_registration_closes_on_draw_and_persists(
    plugin: RelationalDatabase, driver: DatabaseDriver
) -> None:
    """Registration shuts when the draw is made and the state survives a restart."""
    repo = plugin.manifests
    assert await repo.is_registration_open()
    roster = await repo.add_registration(
        name="John Doe",
        email="johndoe@example.com",
        address="1 Test Street",
        phone="+91 98765 43210",
    )
    assert [p.name for p in roster] == ["John Doe"]
    await repo.initialize_manifest(sample_manifest())
    assert not await repo.is_registration_open()
    with pytest.raises(RegistrationClosedError):
        await repo.add_registration(
            name="Jane Doe", email="janedoe@example.com", address="2 Test Street"
        )
    assert await repo.set_registration_open(True)
    restarted = _make_plugin(driver)
    assert await restarted.manifests.is_registration_open()
    assert [p.name for p in await restarted.manifests.fetch_registrations()] == ["John Doe"]


async def test_registration_defaults_closed_when_draw_exists_without_state(
    driver: DatabaseDriver,
) -> None:
    """A stored draw with no saved registration state counts as closed."""
    await driver.committed_store.create_draw(sample_manifest())
    assert not await _make_plugin(driver).manifests.is_registration_open()


async def test_postgres_registration_cas_failure_rolls_back_signup_rows(
    driver: DatabaseDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settings CAS failure cannot commit PostgreSQL signup replacements."""
    if not isinstance(driver, PostgresDriver):
        pytest.skip("PostgreSQL-specific transactional rollback contract.")
    store = driver.committed_store
    original = ParticipantInput(
        giver_id="p_original",
        name="Original Signup",
        email="original@example.invalid",
        address="Original address",
        phone="+91 99999 00000",
    )
    await store.write_registrations([original], registration_open=True)
    before_registrations = await store.read_registrations()
    before_settings = await store.read_environment_settings()

    async def refuse_settings_write(*_: object, **__: object) -> bool:
        return False

    monkeypatch.setattr(postgres_operations, "write_environment_settings", refuse_settings_write)
    replacement = original.model_copy(
        update={"giver_id": "p_replacement", "email": "replacement@example.invalid"}
    )

    with pytest.raises(ManifestOverwriteError, match="changed concurrently"):
        await store.write_registrations([replacement], registration_open=False)

    assert await store.read_registrations() == before_registrations
    assert await store.read_environment_settings() == before_settings


async def test_pairing_rotation_is_conditional(driver: DatabaseDriver) -> None:
    """New pairings are written only if nothing changed since they were planned."""
    settings = AppSettings(deterministic_seed=55)
    bundle = generate_verified_draw(_make_participants(9), settings, pbkdf2_iterations=ITERATIONS)
    plugin = _make_plugin(driver)
    repo = plugin.manifests
    original = await repo.initialize_manifest(bundle.manifest)
    order = _cycle(bundle, original)
    plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)
    await repo.record_reveal(order[1], "2026-12-18T10:00:00+00:00")
    with pytest.raises(ManifestOverwriteError):
        await repo.replace_pairings(original, updated, plan.order)
    current = await repo.refresh_if_clean()
    assert current is not None
    plan = await plan_reroll(current, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(current, plan, settings, pbkdf2_iterations=ITERATIONS)
    await repo.replace_pairings(current, updated, plan.order)
    assert await repo.refresh_if_clean() == updated
    assert await driver.committed_store.read_active_draw() == updated
    with pytest.raises(ManifestOverwriteError):
        await repo.record_current_reveal(original.entries[0], "during swap")
    with pytest.raises(ManifestOverwriteError):
        await repo.replace_pairings(current, updated, plan.order)


async def test_receipt_recovery_queue_lifecycle(plugin: DatabasePlugin) -> None:
    """Receipt resend requests use the same durable queue contract as PIN and dispatch."""
    queue = plugin.recovery_queue
    manifest = sample_manifest()
    assert await queue.enqueue(manifest, "p_001", RecoveryKind.RECEIPT)
    jobs = await queue.pending(manifest, retry_failed=False)
    receipt_jobs = [job for job in jobs if job.kind == RecoveryKind.RECEIPT]
    assert len(receipt_jobs) == 1
    claim = await queue.claim(receipt_jobs[0], retry_failed=False)
    assert claim is not None
    await queue.finish(claim, sent=True)


async def test_campaign_targets_since_uses_existing_queue_timestamps(
    plugin: DatabasePlugin,
) -> None:
    """Recovery queries return exact targets enqueued after the supplied claim boundary."""
    manifest = sample_manifest()
    await plugin.manifests.initialize_manifest(manifest)
    cutoff = datetime.now(UTC) - timedelta(seconds=1)
    await plugin.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=("p_001", "p_003"),
        kind=EmailCampaignKind.INVITES,
    )

    assert await plugin.recovery_queue.campaign_targets_since(
        manifest, EmailCampaignKind.INVITES, cutoff
    ) == ("p_001", "p_003")
    assert (
        await plugin.recovery_queue.campaign_targets_since(
            manifest,
            EmailCampaignKind.INVITES,
            datetime.now(UTC) + timedelta(seconds=1),
        )
        == ()
    )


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
    await plugin.manifests.initialize_manifest(manifest)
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
    await plugin.manifests.initialize_manifest(manifest)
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


async def test_disconnect_preserves_direct_writes_and_closes(
    driver: DatabaseDriver,
) -> None:
    """Disconnect preserves focused writes, then closes the driver."""
    plugin = _make_plugin(driver)
    await plugin.connect()
    await plugin.manifests.initialize_manifest(sample_manifest())
    await plugin.manifests.record_reveal("p_001", "2026-12-10T10:00:00+00:00")
    await plugin.disconnect()
    saved = await driver.committed_store.read_active_draw()
    assert saved is not None
    assert saved.entries[0].reveal_count == 1
    if isinstance(driver, InMemoryDriver):
        assert (driver.open_calls, driver.close_calls) == (2, 1)
