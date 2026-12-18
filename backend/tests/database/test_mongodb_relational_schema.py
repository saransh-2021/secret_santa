"""Contract tests for the five readable MongoDB collections."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from beanie import Document
from pydantic import ValidationError

from backend.constants import (
    DRAWS_TABLE,
    EMAILS_TABLE,
    ENVIRONMENTS_TABLE,
    PARTICIPANTS_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    AppEnv,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryState,
)
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    ParticipantDocument,
    ParticipantDocumentId,
    RegistrationDocumentId,
    RelationalRegistrationDocument,
)
from backend.tests.database.conftest import (
    TEST_MONGODB_URL_ENV,
    _live_mongo_driver,
    mongo_driver,
)
from backend.tests.fakes import FakeAsyncMongoDatabase

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
DRAW_ID = "draw-mongodb-schema-001"
GIVER_ID = "p_001"


def _target_documents() -> dict[str, Document]:
    """Build one valid document for each target collection."""
    environment = EnvironmentDocument(
        id=AppEnv.TEST.value,
        active_draw_id=DRAW_ID,
        registration_open=False,
        reveal_day_pairings_enabled=True,
        pairing_swaps_enabled=False,
        email_worker_poll_seconds=60,
        email_worker_plugin="outlook",
        event_name="Secret Santa",
        event_budget=Decimal("500.00"),
        event_currency="INR",
        dispatch_date=date(2026, 12, 15),
        reveal_date=date(2026, 12, 22),
        dispatch_email_max_age_seconds=604800,
        pin_recovery_minutes=15,
        recovery_email_cooldown_seconds=300,
        recovery_ip_max_requests=10,
        email_worker_checked_at=NOW,
        updated_at=NOW,
    )
    draw = DrawDocument(
        id=DRAW_ID,
        environment=AppEnv.TEST.value,
        created_at=NOW,
        schema_version=1,
        event_title="Secret Santa 2026",
        budget_label="Rs 500/-",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        manifest_hash="a" * 64,
        initial_manifest_hash=None,
        proof_participant_count=2,
        proof_cycle_length=2,
        proof_bijection=True,
        proof_no_self_match=True,
        proof_no_mutual_swap=False,
        proof_single_cycle=True,
        proof_pin_locks_open=True,
        proof_master_locks_open=True,
        proof_commitments_match=True,
        proof_verified_at=NOW,
    )
    participant = ParticipantDocument(
        id=ParticipantDocumentId(draw_id=DRAW_ID, giver_id=GIVER_ID),
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        name="John Doe",
        email="johndoe@example.com",
        pairing_for_giver=b"sealed-for-giver",
        pairing_for_organizer=b"sealed-for-organizer",
        sealed_pin=b"sealed-pin",
        commitment_salt=b"commitment-salt",
        commitment_hash="b" * 64,
        status=ParticipantStatus.PENDING.value,
        reveal_count=0,
        previously_disclosed=False,
    )
    registration = RelationalRegistrationDocument(
        id=RegistrationDocumentId(environment=AppEnv.TEST.value, giver_id=GIVER_ID),
        environment=AppEnv.TEST.value,
        giver_id=GIVER_ID,
        name="John Doe",
        email="johndoe@example.com",
        sealed_contact=b"sealed-contact",
        registered_at=NOW,
    )
    email = EmailDocument(
        id=EmailDocumentId(
            draw_id=DRAW_ID,
            giver_id=GIVER_ID,
            kind=EmailCampaignKind.INVITES.value,
        ),
        draw_id=DRAW_ID,
        giver_id=GIVER_ID,
        kind=EmailCampaignKind.INVITES.value,
        state=RecoveryState.SENT.value,
        queued_at=NOW,
        sent_at=NOW,
        updated_at=NOW,
    )
    return {
        ENVIRONMENTS_TABLE: environment,
        DRAWS_TABLE: draw,
        PARTICIPANTS_TABLE: participant,
        RELATIONAL_REGISTRATIONS_TABLE: registration,
        EMAILS_TABLE: email,
    }


async def test_target_documents_preserve_compound_ids_and_binary_values() -> None:
    """Readable keys agree with compound IDs and sealed values remain bytes."""
    driver = mongo_driver(FakeAsyncMongoDatabase())
    await driver.open()
    try:
        documents = _target_documents()
        participant = documents[PARTICIPANTS_TABLE]
        assert isinstance(participant, ParticipantDocument)
        raw: dict[str, Any] = participant.model_dump(by_alias=True)
        assert raw["_id"] == {"draw_id": DRAW_ID, "giver_id": GIVER_ID}
        assert isinstance(raw["pairing_for_giver"], bytes)
        assert isinstance(raw["pairing_for_organizer"], bytes)
        assert isinstance(raw["sealed_pin"], bytes)
        assert isinstance(raw["commitment_salt"], bytes)

        invalid_environment = documents[ENVIRONMENTS_TABLE].model_dump()
        invalid_environment["dispatch_date"] = date(2026, 12, 23)
        with pytest.raises(ValidationError, match="dispatch_date"):
            EnvironmentDocument.model_validate(invalid_environment)

        with pytest.raises(ValidationError, match="compound _id"):
            ParticipantDocument(
                id=ParticipantDocumentId(draw_id="another-draw", giver_id=GIVER_ID),
                draw_id=DRAW_ID,
                giver_id=GIVER_ID,
                name="John Doe",
                email="johndoe@example.com",
                pairing_for_giver=b"sealed-for-giver",
                pairing_for_organizer=b"sealed-for-organizer",
                sealed_pin=b"sealed-pin",
                commitment_salt=b"commitment-salt",
                commitment_hash="b" * 64,
                status=ParticipantStatus.PENDING.value,
                reveal_count=0,
                previously_disclosed=False,
            )
    finally:
        await driver.close()


@pytest.mark.skipif(
    not os.environ.get(TEST_MONGODB_URL_ENV),
    reason="TEST_MONGODB_URL is required for throwaway-database validation",
)
async def test_target_collections_create_rows_and_indexes_in_local_mongodb() -> None:
    """A throwaway MongoDB database accepts target rows and reflects planned indexes."""
    async with _live_mongo_driver() as driver:
        await driver.open()
        try:
            documents = _target_documents()
            for collection_name, document in documents.items():
                assert isinstance(document, Document)
                await driver._database[collection_name].insert_one(
                    document.model_dump(by_alias=True)
                )

            participant_indexes = await driver._database[PARTICIPANTS_TABLE].index_information()
            registration_indexes = await driver._database[
                RELATIONAL_REGISTRATIONS_TABLE
            ].index_information()
            email_indexes = await driver._database[EMAILS_TABLE].index_information()
            assert any(
                index["key"] == [("draw_id", 1), ("email", 1)] and index["unique"] is True
                for index in participant_indexes.values()
            )
            assert any(
                index["key"] == [("environment", 1), ("email", 1)] and index["unique"] is True
                for index in registration_indexes.values()
            )
            assert {
                tuple(index["key"]) for name, index in email_indexes.items() if name != "_id_"
            } == {
                (("draw_id", 1), ("state", 1), ("ready_at", 1)),
                (("claim", 1),),
                (("draw_id", 1), ("kind", 1), ("token_digest", 1)),
            }

            stored_environment = await driver._database[ENVIRONMENTS_TABLE].find_one(
                {"_id": AppEnv.TEST.value}
            )
            assert stored_environment is not None
            assert EnvironmentDocument.model_validate(stored_environment).event_budget == Decimal(
                "500.00"
            )

            stored = await driver._database[PARTICIPANTS_TABLE].find_one(
                {
                    "_id": {
                        "draw_id": DRAW_ID,
                        "giver_id": GIVER_ID,
                    }
                }
            )
            assert stored is not None
            assert isinstance(stored["pairing_for_giver"], bytes)
        finally:
            await driver.close()
