"""Concurrency contracts for relational participant and email writes."""

from __future__ import annotations

import asyncio
import importlib
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update

from backend.constants import (
    EMAILS_TABLE,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryState,
)
from backend.database import (
    DatabaseDriver,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    ManifestStorageError,
)
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
)
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.database.plugins.postgres.models import (
    DrawRecord,
    EmailRecord,
    EnvironmentRecord,
    ParticipantRecord,
)
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.models.domain import CampaignDelivery, DrawManifest, EncryptedBlob, EnvironmentSettings
from backend.services.matcher import generate_verified_draw
from backend.services.pairing_swaps import plan_reroll, prepare_swap
from backend.settings import AppSettings
from backend.tests.fakes import (
    InMemoryCommittedStore,
    InMemoryDriver,
    make_staged_repository,
    sample_manifest,
)
from backend.tests.test_matcher_and_proof import _make_participants
from backend.tests.test_pairing_swaps import ITERATIONS, _cycle


def _sealed(blob: EncryptedBlob) -> bytes:
    """Pack one encrypted blob into the target row's opaque byte value."""
    return bytes.fromhex(blob.salt_hex + blob.nonce_hex + blob.ciphertext_hex)


def _draw_values(manifest: DrawManifest) -> dict[str, Any]:
    """Map a manifest into the readable draw columns needed by the seed fixture."""
    proof = manifest.proof_report
    return {
        "draw_id": manifest.draw_id,
        "environment": manifest.environment.value,
        "created_at": datetime.fromisoformat(manifest.created_at),
        "schema_version": manifest.schema_version,
        "event_title": manifest.event_title,
        "budget_label": manifest.budget_label,
        "dispatch_date_label": manifest.dispatch_date_label,
        "reveal_date_label": manifest.reveal_date_label,
        "manifest_hash": manifest.manifest_hash,
        "initial_manifest_hash": manifest.initial_manifest_hash,
        "proof_participant_count": proof.participant_count,
        "proof_cycle_length": proof.cycle_length,
        "proof_bijection": proof.bijection_verified,
        "proof_no_self_match": proof.zero_self_matches,
        "proof_no_mutual_swap": proof.zero_mutual_swaps,
        "proof_single_cycle": proof.single_cycle_verified,
        "proof_pin_locks_open": proof.user_pin_decrypt_verified,
        "proof_master_locks_open": proof.fallback_key_decrypt_verified,
        "proof_commitments_match": proof.commitment_hashes_verified,
        "proof_verified_at": datetime.fromisoformat(proof.verified_at),
    }


def _participant_values(manifest: DrawManifest) -> dict[str, Any]:
    """Map the first manifest entry into the target participant columns."""
    entry = manifest.entries[0]
    return {
        "draw_id": manifest.draw_id,
        "giver_id": entry.giver_id,
        "name": entry.giver_name,
        "email": entry.giver_email,
        "pairing_for_giver": _sealed(entry.user_encrypted_blob),
        "pairing_for_organizer": _sealed(entry.fallback_encrypted_blob),
        "sealed_pin": _sealed(entry.pin_encrypted_blob) if entry.pin_encrypted_blob else None,
        "commitment_salt": bytes.fromhex(entry.commitment_salt_hex),
        "commitment_hash": entry.match_commitment_hash,
        "status": entry.status.value,
        "reveal_count": entry.reveal_count,
        "first_revealed_at": None,
        "last_revealed_at": None,
        "previously_disclosed": entry.previously_disclosed,
        "dispatch_requested_at": None,
        "dispatch_arrival_label": None,
        "dispatched": entry.dispatched,
        "dispatched_at": None,
    }


async def _seed_target_rows(driver: DatabaseDriver, manifest: DrawManifest) -> None:
    """Seed one relational participant without changing production migration code."""
    if isinstance(driver, InMemoryDriver):
        await driver.committed_store.create_draw(manifest)
        return
    environment = EnvironmentSettings.from_app_settings(AppSettings(app_env=AppEnv.TEST))
    if isinstance(driver, PostgresDriver):
        async with driver._engine.begin() as conn:
            await conn.execute(insert(EnvironmentRecord).values(**environment.model_dump()))
            await conn.execute(insert(DrawRecord).values(**_draw_values(manifest)))
            await conn.execute(insert(ParticipantRecord).values(**_participant_values(manifest)))
        return
    assert isinstance(driver, MongoDriver)
    env_values = environment.model_dump()
    env_document = EnvironmentDocument(id=env_values.pop("environment"), **env_values)
    draw_values = _draw_values(manifest)
    draw_document = DrawDocument(id=draw_values.pop("draw_id"), **draw_values)
    participant_values = _participant_values(manifest)
    participant_document = ParticipantDocument(
        id=ParticipantDocumentId(
            draw_id=participant_values["draw_id"], giver_id=participant_values["giver_id"]
        ),
        **participant_values,
    )
    await driver._database[EnvironmentDocument.Settings.name].insert_one(
        env_document.model_dump(by_alias=True)
    )
    await driver._database[DrawDocument.Settings.name].insert_one(
        draw_document.model_dump(by_alias=True)
    )
    await driver._database[ParticipantDocument.Settings.name].insert_one(
        participant_document.model_dump(by_alias=True)
    )


async def _participant_row(driver: DatabaseDriver, manifest: DrawManifest) -> dict[str, Any]:
    """Read the seeded participant's mutable row directly from its target store."""
    giver_id = manifest.entries[0].giver_id
    if isinstance(driver, InMemoryDriver):
        stored = await driver.committed_store.read_active_draw()
        assert stored is not None
        return stored.entries[0].model_dump()
    if isinstance(driver, PostgresDriver):
        async with driver._engine.connect() as conn:
            result = await conn.execute(
                select(ParticipantRecord.__table__).where(
                    ParticipantRecord.draw_id == manifest.draw_id,
                    ParticipantRecord.giver_id == giver_id,
                )
            )
            row = result.mappings().one()
            return dict(row)
    assert isinstance(driver, MongoDriver)
    raw = await driver._database[ParticipantDocument.Settings.name].find_one(
        {"_id": {"draw_id": manifest.draw_id, "giver_id": giver_id}}
    )
    assert raw is not None
    return raw


async def test_failed_activation_keeps_old_draw_active_and_new_rows_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash after row insertion leaves an unused new draw, never a half-active one."""
    store = InMemoryCommittedStore()
    old = sample_manifest("draw-active-old")
    new = sample_manifest("draw-inactive-new")
    await store.create_draw(old)

    async def fail_activation(draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Simulate a failure on the final single-row activation write."""
        del draw_id, expected_active_draw_id
        raise ManifestStorageError("activation failed", retryable=False)

    monkeypatch.setattr(store, "_activate_draw", fail_activation, raising=False)
    with pytest.raises(ManifestStorageError, match="activation failed"):
        await store.create_draw(new, force_reinitialize=True)

    assert await store.read_active_draw() == old
    assert store.relational_draws[new.draw_id] == new


async def _inactive_rows_exist(driver: DatabaseDriver, manifest: DrawManifest) -> bool:
    """Check the inactive draw and every participant row exist but are not active."""
    draw_id = manifest.draw_id
    expected_participants = len(manifest.entries)
    if isinstance(driver, InMemoryDriver):
        stored = driver.committed_store.relational_draws.get(draw_id)
        return stored is not None and len(stored.entries) == expected_participants
    if isinstance(driver, PostgresDriver):
        async with driver._engine.connect() as conn:
            found_draw = await conn.scalar(
                select(DrawRecord.draw_id).where(DrawRecord.draw_id == draw_id)
            )
            participant_count = await conn.scalar(
                select(func.count())
                .select_from(ParticipantRecord)
                .where(ParticipantRecord.draw_id == draw_id)
            )
        return found_draw == draw_id and participant_count == expected_participants
    assert isinstance(driver, MongoDriver)
    mongo_found_draw = await driver._database[DrawDocument.Settings.name].find_one({"_id": draw_id})
    cursor = driver._database[ParticipantDocument.Settings.name].find({"draw_id": draw_id})
    participant_count = len([raw async for raw in cursor])
    return mongo_found_draw is not None and participant_count == expected_participants


async def test_repository_initialization_failure_keeps_previous_active_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed final activation never changes the repository's active manifest."""
    driver = InMemoryDriver()
    repository = make_staged_repository(driver.store)
    old = sample_manifest("draw-repository-active-old")
    new = sample_manifest("draw-repository-inactive-new")
    await repository.initialize_manifest(old)

    async def fail_activation(draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Simulate failure on the final active-draw update."""
        del draw_id, expected_active_draw_id
        raise ManifestStorageError("activation failed", retryable=False)

    monkeypatch.setattr(driver.store, "_activate_draw", fail_activation)
    with pytest.raises(ManifestStorageError, match="activation failed"):
        await repository.initialize_manifest(new, force_reinitialize=True)

    assert await repository.fetch_manifest() == old
    assert driver.store.relational_draws[new.draw_id] == new


async def test_relational_draw_creation_round_trips_and_resists_overwrite(
    driver: DatabaseDriver,
) -> None:
    """A target draw is readable after activation and only forced replacement wins."""
    store = driver.committed_store
    first = sample_manifest("draw-created-first")
    second = sample_manifest("draw-created-second")

    await store.create_draw(first)
    assert await store.read_active_draw() == first
    with pytest.raises(ManifestOverwriteError):
        await store.create_draw(second)
    await store.create_draw(second, force_reinitialize=True)
    assert await store.read_active_draw() == second


async def test_driver_activation_failure_preserves_old_active_draw(
    driver: DatabaseDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after insertion keeps old active data and leaves the new draw unused."""
    old = sample_manifest("draw-driver-active-old")
    new = sample_manifest("draw-driver-inactive-new")
    store = driver.committed_store
    await store.create_draw(old)

    async def fail_activation(draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Simulate a failure on the final active-draw update."""
        del draw_id, expected_active_draw_id
        raise ManifestStorageError("activation failed", retryable=False)

    monkeypatch.setattr(store, "_activate_draw", fail_activation)
    with pytest.raises(ManifestStorageError, match="activation failed"):
        await store.create_draw(new, force_reinitialize=True)

    assert await store.read_active_draw() == old
    assert await _inactive_rows_exist(driver, new)


async def test_repository_service_calls_commit_targeted_writes_immediately() -> None:
    """Reveal and dispatch service calls do not enqueue a whole-manifest commit."""
    driver = InMemoryDriver()
    repository = make_staged_repository(driver.store)
    manifest = sample_manifest("draw-repository-targeted")
    await repository.initialize_manifest(manifest)
    driver.store.manifest_writes = 0

    await repository.record_reveal("p_001", "2026-12-18T10:00:00+00:00")
    await repository.record_dispatch_status(
        "p_001", dispatched=True, updated_at_iso="2026-12-18T10:01:00+00:00"
    )

    assert not repository.is_dirty
    assert not await repository.flush()
    assert driver.store.manifest_writes == 0
    saved = await repository.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].reveal_count == 1
    assert saved.entries[0].dispatched is True


@pytest.mark.parametrize("use_dispatch", [False, True])
async def test_concurrent_targeted_writes_update_only_independent_columns(
    driver: DatabaseDriver, use_dispatch: bool
) -> None:
    """Concurrent reveal/reveal and reveal/dispatch writes survive atomically."""
    manifest = sample_manifest("draw-targeted-001")
    await _seed_target_rows(driver, manifest)
    store = driver.committed_store

    reveal = store.record_reveal(
        manifest.draw_id, manifest.entries[0].giver_id, "2026-12-18T10:00:00+00:00"
    )
    other = (
        store.record_dispatch(
            manifest.draw_id,
            manifest.entries[0].giver_id,
            dispatched=True,
            updated_at_iso="2026-12-18T10:01:00+00:00",
        )
        if use_dispatch
        else store.record_reveal(
            manifest.draw_id, manifest.entries[0].giver_id, "2026-12-18T10:02:00+00:00"
        )
    )
    await asyncio.gather(reveal, other)

    row = await _participant_row(driver, manifest)
    assert row["status"] in (ParticipantStatus.REVEALED, ParticipantStatus.REVEALED.value)
    assert row["reveal_count"] == (1 if use_dispatch else 2)
    assert row["dispatched"] is (True if use_dispatch else None)


async def test_pairing_swap_updates_three_rows_and_draw_seal_atomically(
    driver: DatabaseDriver,
) -> None:
    """A valid reviewed swap changes only the selected assignments and draw seal."""
    settings = AppSettings(deterministic_seed=55, pairing_swaps_enabled=True)
    bundle = generate_verified_draw(_make_participants(9), settings, pbkdf2_iterations=ITERATIONS)
    store = driver.committed_store
    original = bundle.manifest
    await store.create_draw(original)
    order = _cycle(bundle, original)
    plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)

    if isinstance(driver, MongoDriver) and hasattr(driver._database.client, "start_session"):
        hello = await driver._database.command({"hello": 1})
        if not hello.get("setName"):
            with pytest.raises(ManifestStorageError, match="replica-set transaction support"):
                await store.swap_pairings(original, updated, plan.order)
            assert await store.read_active_draw() == original
            return

    await store.swap_pairings(original, updated, plan.order)
    assert await store.read_active_draw() == updated


async def test_pairing_swap_rolls_back_all_rows_on_mid_transaction_failure(
    driver: DatabaseDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure before the fourth write rolls all three participant changes back."""
    if not isinstance(driver, (PostgresDriver, MongoDriver)):
        pytest.skip("The in-memory store serializes this operation without a transaction driver.")
    if isinstance(driver, MongoDriver):
        if not hasattr(driver._database.client, "start_session"):
            pytest.skip("The fake Mongo client has no transaction coordinator.")
        hello = await driver._database.command({"hello": 1})
        if not hello.get("setName"):
            pytest.skip("Real Mongo rollback requires a replica set.")

    settings = AppSettings(deterministic_seed=55, pairing_swaps_enabled=True)
    bundle = generate_verified_draw(_make_participants(9), settings, pbkdf2_iterations=ITERATIONS)
    store = driver.committed_store
    original = bundle.manifest
    await store.create_draw(original)
    plan = await plan_reroll(
        original, _cycle(bundle, original)[0], settings, pbkdf2_iterations=ITERATIONS
    )
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)

    if isinstance(driver, PostgresDriver):
        target_module = "backend.database.plugins.postgres.operations"
        operation_name = "compare_and_swap_draw_seal"
    else:
        target_module = "backend.database.plugins.mongodb.operations"
        operation_name = "_apply_pairing_swap"
    target_operations = importlib.import_module(target_module)
    actual = getattr(target_operations, operation_name)

    async def fail_seal(*args: object, **kwargs: object) -> bool | None:
        """Fail before the draw-seal update so the transaction must roll back."""
        if operation_name == "compare_and_swap_draw_seal":
            del args, kwargs
            raise ManifestStorageError("seal write failed", retryable=False)
        selected = kwargs["selected"]
        assert isinstance(selected, list)
        await actual(*args, **{**kwargs, "selected": selected[:2]})
        raise ManifestStorageError("seal write failed", retryable=False)

    monkeypatch.setattr(target_operations, operation_name, fail_seal)
    with pytest.raises(ManifestStorageError, match="seal write failed"):
        await store.swap_pairings(original, updated, plan.order)
    monkeypatch.setattr(target_operations, operation_name, actual)
    assert await store.read_active_draw() == original


async def test_tampered_pairing_row_fails_manifest_integrity(
    driver: DatabaseDriver,
) -> None:
    """A hand-edited participant pairing is rejected during relational assembly."""
    manifest = sample_manifest("draw-tampered-pairing")
    await driver.committed_store.create_draw(manifest)
    giver_id = manifest.entries[0].giver_id
    if isinstance(driver, InMemoryDriver):
        stored = driver.committed_store.relational_draws[manifest.draw_id]
        stored.entries[0].match_commitment_hash = "f" * 64
    elif isinstance(driver, PostgresDriver):
        async with driver._engine.begin() as conn:
            await conn.execute(
                update(ParticipantRecord)
                .where(
                    ParticipantRecord.draw_id == manifest.draw_id,
                    ParticipantRecord.giver_id == giver_id,
                )
                .values(commitment_hash="f" * 64)
            )
    else:
        assert isinstance(driver, MongoDriver)
        await driver._database[ParticipantDocument.Settings.name].update_one(
            {"_id": {"draw_id": manifest.draw_id, "giver_id": giver_id}},
            {"$set": {"commitment_hash": "f" * 64}},
        )
    repository = make_staged_repository(driver.committed_store)
    with pytest.raises(ManifestImmutabilityError):
        await repository.fetch_manifest()


async def test_pairing_swap_lost_race_changes_nothing(driver: DatabaseDriver) -> None:
    """A reveal after preview prevents all pairing and draw-seal changes."""
    settings = AppSettings(deterministic_seed=55, pairing_swaps_enabled=True)
    bundle = generate_verified_draw(_make_participants(9), settings, pbkdf2_iterations=ITERATIONS)
    store = driver.committed_store
    original = bundle.manifest
    await store.create_draw(original)
    order = _cycle(bundle, original)
    plan = await plan_reroll(original, order[0], settings, pbkdf2_iterations=ITERATIONS)
    updated = await prepare_swap(original, plan, settings, pbkdf2_iterations=ITERATIONS)

    await store.record_reveal(original.draw_id, plan.order[0], "2026-12-18T10:00:00+00:00")
    before = await store.read_active_draw()
    assert before is not None

    with pytest.raises(ManifestOverwriteError):
        await store.swap_pairings(original, updated, plan.order)

    after = await store.read_active_draw()
    assert after == before
    assert after is not None
    assert after.manifest_hash == original.manifest_hash
    assert (
        next(entry for entry in after.entries if entry.giver_id == plan.order[0]).reveal_count == 1
    )


async def test_campaign_results_upsert_per_recipient_and_refuse_stale_retry(
    driver: DatabaseDriver,
) -> None:
    """Campaign outcomes live in email rows and stale retries cannot replace them."""
    manifest = sample_manifest("draw-targeted-002")
    await _seed_target_rows(driver, manifest)
    store = driver.committed_store
    first = CampaignDelivery(
        recorded_at="2026-12-18T10:00:00+00:00",
        sent=(manifest.entries[0].giver_id,),
        failed=(),
        arrival_date_label="Dec 22nd",
    )
    await store.record_campaign_result(manifest.draw_id, EmailCampaignKind.DISPATCH_REQUEST, first)
    newer = first.model_copy(update={"recorded_at": "2026-12-18T10:01:00+00:00"})
    await store.record_campaign_result(manifest.draw_id, EmailCampaignKind.DISPATCH_REQUEST, newer)
    with pytest.raises(ManifestOverwriteError):
        await store.record_campaign_result(
            manifest.draw_id,
            EmailCampaignKind.DISPATCH_REQUEST,
            first.model_copy(update={"recorded_at": "2026-12-18T10:02:00+00:00"}),
            previous=first,
        )

    row = await _participant_row(driver, manifest)
    if isinstance(driver, InMemoryDriver):
        assert row["dispatch_request"]["arrival_date_label"] == "Dec 22nd"
    else:
        assert row["dispatch_arrival_label"] == "Dec 22nd"
    if not isinstance(driver, InMemoryDriver):
        if isinstance(driver, PostgresDriver):
            async with driver._engine.connect() as conn:
                email = (
                    await conn.execute(
                        select(EmailRecord.state).where(
                            EmailRecord.draw_id == manifest.draw_id,
                            EmailRecord.giver_id == manifest.entries[0].giver_id,
                            EmailRecord.kind == EmailCampaignKind.DISPATCH_REQUEST.value,
                        )
                    )
                ).scalar_one()
        else:
            assert isinstance(driver, MongoDriver)
            raw = await driver._database[EMAILS_TABLE].find_one(
                {
                    "_id": {
                        "draw_id": manifest.draw_id,
                        "giver_id": manifest.entries[0].giver_id,
                        "kind": EmailCampaignKind.DISPATCH_REQUEST.value,
                    }
                }
            )
            assert raw is not None
            email = raw["state"]
        assert email == RecoveryState.SENT.value
