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
    ORGANIZER_PIN_VERIFIER_BYTES,
    ORGANIZER_USERS_TABLE,
    PARTICIPANTS_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
    SETTINGS_REVISION_KEY,
    SETTINGS_TABLE,
    THANK_YOU_TABLE,
    AppEnv,
    EmailCampaignKind,
    OrganizerRole,
    ParticipantStatus,
    RecoveryState,
)
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    OrganizerUserDocument,
    ParticipantDocument,
    ParticipantDocumentId,
    RelationalRegistrationDocument,
    ThankYouDocument,
    ThankYouDocumentId,
)
from backend.database.relational import settings_rows
from backend.models.domain import EnvironmentSettings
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
    revision = next(
        row
        for row in settings_rows(
            EnvironmentSettings(
                environment=AppEnv.TEST,
                active_draw_id=DRAW_ID,
                registration_open=False,
                event_name="Secret Santa",
                event_budget=Decimal("500.00"),
                event_currency="INR",
                dispatch_date=date(2026, 12, 15),
                reveal_date=date(2026, 12, 22),
                email_worker_checked_at=NOW,
                updated_at=NOW,
            ),
            1,
        )
        if row["key"] == SETTINGS_REVISION_KEY
    )
    environment = EnvironmentDocument(
        id=revision["key"], value=revision["value"], updated_at=revision["updated_at"]
    )
    draw = DrawDocument(
        id=DRAW_ID,
        created_at=NOW,
        manifest_hash="a" * 64,
        initial_manifest_hash=None,
        details={
            "schema_version": 1,
            "event_title": "Secret Santa 2026",
            "budget_label": "Rs 500/-",
            "dispatch_date_label": "Dec 15th",
            "reveal_date_label": "Dec 22nd",
        },
        proof={
            "participant_count": 2,
            "cycle_length": 2,
            "bijection_verified": True,
            "zero_self_matches": True,
            "zero_mutual_swaps": False,
            "single_cycle_verified": True,
            "user_pin_decrypt_verified": True,
            "fallback_key_decrypt_verified": True,
            "commitment_hashes_verified": True,
            "verified_at": NOW.isoformat(),
        },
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
        id=GIVER_ID,
        name="John Doe",
        email="johndoe@example.com",
        sealed_contact=b"sealed-contact",
        registered_at=NOW,
    )
    thank_you = ThankYouDocument(
        id=ThankYouDocumentId(draw_id=DRAW_ID, recipient_giver_id=GIVER_ID),
        draw_id=DRAW_ID,
        recipient_giver_id=GIVER_ID,
        message_ciphertext=b"encrypted-note",
        image_1_ciphertext=b"encrypted-image",
        image_1_content_type="image/jpeg",
        created_at=NOW,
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
    organizer_user = OrganizerUserDocument(
        id="org_admin_001",
        username="johndoe",
        role=OrganizerRole.ADMIN.value,
        pin_verifier=b"p" * ORGANIZER_PIN_VERIFIER_BYTES,
        sealed_mfa_secret=b"sealed-mfa-secret",
        last_totp_counter=100,
        enabled=True,
        credential_revision=1,
        created_at=NOW,
        updated_at=NOW,
    )
    return {
        SETTINGS_TABLE: environment,
        DRAWS_TABLE: draw,
        PARTICIPANTS_TABLE: participant,
        THANK_YOU_TABLE: thank_you,
        RELATIONAL_REGISTRATIONS_TABLE: registration,
        EMAILS_TABLE: email,
        ORGANIZER_USERS_TABLE: organizer_user,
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
        thank_you_raw = documents[THANK_YOU_TABLE].model_dump(by_alias=True)
        assert isinstance(thank_you_raw["message_ciphertext"], bytes)
        assert isinstance(thank_you_raw["image_1_ciphertext"], bytes)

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

        with pytest.raises(ValidationError):
            OrganizerUserDocument(
                id="org_revealer_001",
                username="johndoe_revealer",
                role=OrganizerRole.REVEALER.value,
                pin_verifier=b"p" * ORGANIZER_PIN_VERIFIER_BYTES,
                sealed_mfa_secret=b"sealed-mfa-secret",
                last_totp_counter=None,
                enabled=True,
                credential_revision=1,
                created_at=NOW,
                updated_at=NOW,
            )
        with pytest.raises(ValidationError):
            OrganizerUserDocument(
                id="org_admin_002",
                username="johndoe_admin",
                role=OrganizerRole.ADMIN.value,
                pin_verifier=b"p" * ORGANIZER_PIN_VERIFIER_BYTES,
                sealed_mfa_secret=None,
                last_totp_counter=None,
                enabled=True,
                credential_revision=1,
                created_at=NOW,
                updated_at=NOW,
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
            organizer_user_indexes = await driver._database[
                ORGANIZER_USERS_TABLE
            ].index_information()
            assert any(
                index["key"] == [("draw_id", 1), ("email", 1)] and index["unique"] is True
                for index in participant_indexes.values()
            )
            assert any(
                index["key"] == [("email", 1)] and index["unique"] is True
                for index in registration_indexes.values()
            )
            assert any(
                index["key"] == [("username", 1)] and index["unique"] is True
                for index in organizer_user_indexes.values()
            )
            assert {
                tuple(index["key"]) for name, index in email_indexes.items() if name != "_id_"
            } == {
                (("draw_id", 1), ("state", 1), ("ready_at", 1)),
                (("claim", 1),),
                (("draw_id", 1), ("kind", 1), ("token_digest", 1)),
            }

            stored_environment = await driver._database[SETTINGS_TABLE].find_one(
                {"_id": SETTINGS_REVISION_KEY}
            )
            assert stored_environment is not None
            stored_settings = EnvironmentDocument.model_validate(stored_environment)
            assert stored_settings.value == 1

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
