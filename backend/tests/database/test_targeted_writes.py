"""Concurrency contracts for relational participant and email writes."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import insert, select

from backend.constants import (
    EMAILS_TABLE,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryState,
)
from backend.database import DatabaseDriver, ManifestOverwriteError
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
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDriver, make_staged_repository, sample_manifest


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
