"""Behaviour every DatabasePlugin must provide, independent of the database behind it."""

from __future__ import annotations

import pytest

from backend.constants import CheckInPurpose, ParticipantStatus, RecoveryKind, RecoveryState
from backend.database import (
    DatabaseDriver,
    DatabasePlugin,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    RegistrationClosedError,
    StagedDatabase,
)
from backend.database.mutations import (
    apply_check_in_status_mutation,
    apply_dispatch_status_mutation,
)
from backend.services.matcher import generate_verified_draw
from backend.services.pairing_swaps import plan_reroll, prepare_swap
from backend.settings import AppSettings
from backend.tests.fakes import (
    InMemoryAsyncRedisClient,
    InMemoryDriver,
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


async def test_repository_routes_check_in_status_by_purpose(plugin: StagedDatabase) -> None:
    """The generic repository method selects the matching legacy status writer."""
    await plugin.manifests.initialize_manifest(sample_manifest())

    dispatch = await plugin.manifests.record_check_in_status(
        "p_001",
        answer=True,
        updated_at_iso="dispatch-time",
        purpose=CheckInPurpose.DISPATCH,
    )
    receipt = await plugin.manifests.record_check_in_status(
        "p_001",
        answer=False,
        updated_at_iso="receipt-time",
        purpose=CheckInPurpose.RECEIPT,
    )

    assert dispatch.dispatched is True
    assert dispatch.dispatched_at == "dispatch-time"
    assert receipt.received is False
    assert receipt.received_at == "receipt-time"
    assert receipt.dispatched is True


async def test_dispatch_and_receipt_statuses_are_independent_and_reset_safe(
    plugin: StagedDatabase, driver: DatabaseDriver
) -> None:
    """Dispatch reset cannot clear a recipient's independent receipt confirmation."""
    manifest = sample_manifest()
    await plugin.manifests.initialize_manifest(manifest)
    await plugin.manifests.mark_receipt_requested(
        draw_id=manifest.draw_id,
        giver_ids=["p_003"],
        arrival_date_label="Dec 24th",
    )
    await plugin.manifests.record_dispatch_status(
        "p_003", dispatched=True, updated_at_iso="dispatch-time"
    )
    await plugin.manifests.record_receipt_status(
        "p_003", received=False, updated_at_iso="receipt-no-time"
    )
    assert await plugin.manifests.flush()

    current = await driver.committed_store.read_committed_manifest()
    assert current is not None
    entry = current.entries[2]
    assert entry.dispatch_request is None
    assert entry.dispatched is True
    assert entry.receipt_request is not None
    assert entry.receipt_request.arrival_date_label == "Dec 24th"
    assert entry.received is False
    assert entry.received_at == "receipt-no-time"

    await plugin.manifests.reset_status(giver_ids=["p_003"])
    reset = await driver.committed_store.read_committed_manifest()
    assert reset is not None
    reset_entry = reset.entries[2]
    assert reset_entry.dispatched is None
    assert reset_entry.receipt_request == entry.receipt_request
    assert reset_entry.received is False
    assert reset_entry.received_at == "receipt-no-time"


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
