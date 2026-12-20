"""Atomicity contract for MongoDB campaign result writes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from pymongo.asynchronous.client_session import AsyncClientSession

from backend.constants import EMAILS_TABLE, PARTICIPANTS_TABLE, EmailCampaignKind
from backend.database import ManifestOverwriteError, ManifestStorageError
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import EmailDocumentId
from backend.database.plugins.mongodb.repository import MongoCommittedStore
from backend.models.domain import CampaignDelivery, DrawManifest
from backend.tests.database.conftest import mongo_driver
from backend.tests.database.test_mongodb_registration_transactions import _TransactionDatabase
from backend.tests.fakes import sample_manifest

_FIRST_RECORDED_AT = "2026-12-20T10:00:00+00:00"
_SECOND_RECORDED_AT = "2026-12-20T11:00:00+00:00"


async def _seed_campaign() -> tuple[_TransactionDatabase, MongoCommittedStore, DrawManifest]:
    """Create one Mongo-backed draw with two synthetic campaign targets."""
    database = _TransactionDatabase()
    driver = mongo_driver(database)
    await driver.open()
    manifest = sample_manifest("draw-campaign-atomicity", count=2)
    await driver.committed_store.create_draw(manifest)
    return database, driver.committed_store, manifest


async def _email_rows(database: _TransactionDatabase) -> dict[str, dict[str, Any]]:
    """Copy all campaign rows keyed by their compound identity."""
    cursor = database[EMAILS_TABLE].find({})
    return {repr(row["_id"]): row async for row in cursor}


async def _participant_rows(database: _TransactionDatabase) -> dict[str, dict[str, Any]]:
    """Copy all participant rows keyed by giver id."""
    cursor = database[PARTICIPANTS_TABLE].find({})
    return {str(row["giver_id"]): row async for row in cursor}


async def test_campaign_rolls_back_after_first_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after the first result leaves no email or participant update behind."""
    database, repository, manifest = await _seed_campaign()
    before_participants = await _participant_rows(database)
    email_collection = database[EMAILS_TABLE]
    actual_update = email_collection.update_one
    update_count = 0

    async def fail_after_first_result(
        query: dict[str, Any],
        update: dict[str, Any] | list[dict[str, Any]],
        *,
        upsert: bool = False,
        session: object | None = None,
    ) -> object:
        nonlocal update_count
        result = await actual_update(query, update, upsert=upsert, session=session)
        update_count += 1
        if update_count == 1:
            raise ManifestStorageError("Injected campaign result failure.", retryable=False)
        return result

    monkeypatch.setattr(email_collection, "update_one", fail_after_first_result)
    delivery = CampaignDelivery(
        recorded_at=_FIRST_RECORDED_AT,
        sent=tuple(entry.giver_id for entry in manifest.entries),
        failed=(),
        arrival_date_label="Dec 22nd",
    )

    with pytest.raises(ManifestStorageError, match="Injected campaign result failure"):
        await repository.record_campaign_result(
            manifest.draw_id,
            EmailCampaignKind.DISPATCH_REQUEST,
            delivery,
        )

    assert await _email_rows(database) == {}
    assert await _participant_rows(database) == before_participants


async def test_campaign_stale_later_recipient_rolls_back_earlier_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale later recipient aborts an already written earlier recipient."""
    database, repository, manifest = await _seed_campaign()
    kind = EmailCampaignKind.DISPATCH_REQUEST
    previous = CampaignDelivery(
        recorded_at=_FIRST_RECORDED_AT,
        sent=tuple(entry.giver_id for entry in manifest.entries),
        failed=(),
        arrival_date_label="Dec 22nd",
    )
    await repository.record_campaign_result(manifest.draw_id, kind, previous)

    stale_id = EmailDocumentId(
        draw_id=manifest.draw_id,
        giver_id=manifest.entries[1].giver_id,
        kind=kind.value,
    ).model_dump()
    await database[EMAILS_TABLE].update_one(
        {"_id": stale_id},
        {"$set": {"sent_at": datetime.fromisoformat(_FIRST_RECORDED_AT) - timedelta(seconds=1)}},
    )
    before_emails = await _email_rows(database)
    before_participants = await _participant_rows(database)

    async def assume_previous_matches(
        draw_id: str,
        checked_kind: EmailCampaignKind,
        checked_previous: CampaignDelivery,
        *,
        session: AsyncClientSession | None = None,
    ) -> bool:
        del draw_id, checked_kind, checked_previous, session
        return True

    monkeypatch.setattr(operations, "campaign_result_matches_previous", assume_previous_matches)
    newer = previous.model_copy(
        update={
            "recorded_at": _SECOND_RECORDED_AT,
            "arrival_date_label": "Dec 23rd",
        }
    )

    with pytest.raises(ManifestOverwriteError, match="campaign changed"):
        await repository.record_campaign_result(
            manifest.draw_id,
            kind,
            newer,
            previous=previous,
        )

    assert await _email_rows(database) == before_emails
    assert await _participant_rows(database) == before_participants


async def test_campaign_participant_update_failure_rolls_back_result_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A participant dispatch failure restores all email rows and participant state."""
    database, repository, manifest = await _seed_campaign()
    before_participants = await _participant_rows(database)
    participant_collection = database[PARTICIPANTS_TABLE]
    actual_update = participant_collection.update_one

    async def fail_dispatch_update(
        query: dict[str, Any],
        update: dict[str, Any] | list[dict[str, Any]],
        *,
        upsert: bool = False,
        session: object | None = None,
    ) -> object:
        result = await actual_update(query, update, upsert=upsert, session=session)
        changes = update.get("$set", {}) if isinstance(update, dict) else {}
        if "dispatch_requested_at" in changes:
            raise ManifestStorageError("Injected participant update failure.", retryable=False)
        return result

    monkeypatch.setattr(participant_collection, "update_one", fail_dispatch_update)
    delivery = CampaignDelivery(
        recorded_at=_FIRST_RECORDED_AT,
        sent=tuple(entry.giver_id for entry in manifest.entries),
        failed=(),
        arrival_date_label="Dec 22nd",
    )

    with pytest.raises(ManifestStorageError, match="Injected participant update failure"):
        await repository.record_campaign_result(
            manifest.draw_id,
            EmailCampaignKind.DISPATCH_REQUEST,
            delivery,
        )

    assert await _email_rows(database) == {}
    assert await _participant_rows(database) == before_participants
