"""Storage parity and atomicity contract for participant thank-you records."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from bson import BSON

from backend.constants import (
    MAX_THANK_YOU_MESSAGE_BYTES,
    MAX_THANK_YOU_NORMALIZED_BYTES,
    THANK_YOU_TABLE,
    RecoveryKind,
    ThankYouImageMediaType,
)
from backend.database import (
    DatabaseDriver,
    ManifestStorageError,
    RelationalDatabase,
    ThankYouAlreadySubmittedError,
)
from backend.database.plugins.mongodb.models import ThankYouDocument
from backend.database.plugins.postgres import operations as postgres_operations
from backend.database.plugins.postgres.models import ThankYouRecord
from backend.models.domain import EncryptedThankYouImage, EncryptedThankYouRecord
from backend.tests.database.conftest import mongo_driver, postgres_driver, sqlite_engine
from backend.tests.fakes import (
    FakeAsyncMongoDatabase,
    InMemoryDriver,
    make_relational_repository,
    sample_manifest,
)


class _TransactionSession:
    """Small session double proving MongoDB uses with_transaction for the three-write commit."""

    def __init__(self) -> None:
        self.used = False

    async def __aenter__(self) -> _TransactionSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def with_transaction(self, callback: Callable[[Any], Awaitable[None]]) -> None:
        self.used = True
        await callback(self)


class _TransactionClient:
    """Mongo client double with enough surface for Beanie and transaction gating."""

    def __init__(self) -> None:
        self.session = _TransactionSession()

    def append_metadata(self, metadata: object) -> None:
        del metadata

    def start_session(self) -> _TransactionSession:
        return self.session


class _ReplicaSetDatabase(FakeAsyncMongoDatabase):
    """Fake MongoDB reporting replica-set support and exposing a transaction client."""

    def __init__(self) -> None:
        super().__init__()
        self.client = _TransactionClient()

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        del command
        return {"version": "7.0.0", "setName": "rs0"}


def _record(draw_id: str) -> EncryptedThankYouRecord:
    """Build one valid encrypted aggregate for provider round trips."""
    return EncryptedThankYouRecord(
        draw_id=draw_id,
        recipient_giver_id="p_001",
        message_ciphertext=b"encrypted-note",
        images=(
            EncryptedThankYouImage(
                ciphertext=b"encrypted-image",
                content_type=ThankYouImageMediaType.JPEG,
            ),
        ),
        created_at="2026-12-20T10:00:00+00:00",
    )


def test_thank_you_storage_models_match_the_logical_schema() -> None:
    """PostgreSQL and MongoDB expose the same dedicated encrypted aggregate shape."""
    assert ThankYouRecord.__tablename__ == THANK_YOU_TABLE
    assert ThankYouDocument.Settings.name == THANK_YOU_TABLE
    postgres_fields = tuple(column.name for column in ThankYouRecord.__table__.columns)
    mongo_fields = tuple(ThankYouDocument.model_fields)

    for field in (
        "draw_id",
        "recipient_giver_id",
        "message_ciphertext",
        "image_1_ciphertext",
        "image_1_content_type",
        "image_2_ciphertext",
        "image_2_content_type",
        "created_at",
    ):
        assert field in postgres_fields
        assert field in mongo_fields


def test_thank_you_binary_columns_are_not_text() -> None:
    """Encrypted note and image payloads remain binary in both providers."""
    assert ThankYouRecord.__table__.c.message_ciphertext.type.python_type is bytes
    assert ThankYouRecord.__table__.c.image_1_ciphertext.type.python_type is bytes
    fields = ThankYouDocument.model_fields
    assert fields["message_ciphertext"].annotation == bytes | None
    assert fields["image_1_ciphertext"].annotation == bytes | None


async def test_manual_positive_receipt_does_not_create_thank_you(
    driver: DatabaseDriver,
) -> None:
    """A plain organizer receipt confirmation creates no encrypted note or email intent."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-manual-receipt")
    await database.manifests.initialize_manifest(manifest)

    receipt = await database.manifests.record_receipt_status(
        "p_001",
        received=True,
        updated_at_iso="2026-12-20T10:00:00+00:00",
        expected_draw_id=manifest.draw_id,
    )

    assert receipt.received is True
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") is None
    saved = await database.manifests.fetch_manifest()
    assert saved is not None
    assert await driver.recovery_queue.pending(saved, retry_failed=False) == []


async def test_participant_thank_you_follows_manual_positive_receipt(
    driver: DatabaseDriver,
) -> None:
    """A participant can add real thank-you content after an organizer marked receipt Yes."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-manual-receipt-then-thank-you")
    await database.manifests.initialize_manifest(manifest)
    await database.manifests.record_receipt_status(
        "p_001",
        received=True,
        updated_at_iso="2026-12-20T09:00:00+00:00",
    )

    result = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=_record(manifest.draw_id),
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert result.created is True
    assert result.receipt.received is True
    assert result.receipt.received_at == "2026-12-20T09:00:00+00:00"
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") == _record(
        manifest.draw_id
    )


async def test_provider_atomically_persists_receipt_record_and_queue_intent(
    driver: DatabaseDriver,
) -> None:
    """All provider doubles persist status, encrypted content and one queue row together."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-thank-you-provider")
    await database.manifests.initialize_manifest(manifest)

    result = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=_record(manifest.draw_id),
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert result.created
    saved_manifest = await database.manifests.fetch_manifest()
    assert saved_manifest is not None
    assert saved_manifest.entries[0].received is True
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") == _record(
        manifest.draw_id
    )
    if isinstance(driver, InMemoryDriver):
        assert driver.committed_store.thank_you_queue_intents == {"p_001"}
        return
    jobs = await driver.recovery_queue.pending(manifest, retry_failed=False)
    assert [job.kind for job in jobs].count(RecoveryKind.THANK_YOU) == 1


async def test_provider_duplicate_submission_preserves_first_record(
    driver: DatabaseDriver,
) -> None:
    """A provider cannot overwrite first-committed content or enqueue a second intent."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-thank-you-duplicate")
    await database.manifests.initialize_manifest(manifest)
    first = _record(manifest.draw_id)
    await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=first,
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )
    replacement = first.model_copy(update={"message_ciphertext": b"replacement"})

    duplicate = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=replacement,
        updated_at_iso="2026-12-20T11:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert not duplicate.created
    assert duplicate.receipt.received_at == "2026-12-20T10:00:00+00:00"
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") == first
    if not isinstance(driver, InMemoryDriver):
        jobs = await driver.recovery_queue.pending(manifest, retry_failed=False)
        assert [job.kind for job in jobs].count(RecoveryKind.THANK_YOU) == 1


@pytest.mark.parametrize("answer", [False, None])
async def test_provider_refuses_to_clear_submitted_receipt_thank_you(
    driver: DatabaseDriver, answer: bool | None
) -> None:
    """A submitted thank-you locks its receipt status at Yes across providers."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-thank-you-lock")
    await database.manifests.initialize_manifest(manifest)
    await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=_record(manifest.draw_id),
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    with pytest.raises(ThankYouAlreadySubmittedError):
        await database.manifests.record_receipt_status(
            "p_001",
            received=answer,
            updated_at_iso="2026-12-20T11:00:00+00:00",
            expected_draw_id=manifest.draw_id,
        )

    saved = await database.manifests.fetch_manifest()
    assert saved is not None
    assert saved.entries[0].received is True
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") == _record(
        manifest.draw_id
    )


async def test_provider_accepts_generic_empty_content(driver: DatabaseDriver) -> None:
    """Positive receipt still creates a valid aggregate when note and images are absent."""
    database = RelationalDatabase(driver, make_relational_repository(driver.committed_store))
    manifest = sample_manifest("draw-thank-you-empty")
    await database.manifests.initialize_manifest(manifest)
    empty = EncryptedThankYouRecord(
        draw_id=manifest.draw_id,
        recipient_giver_id="p_001",
        created_at="2026-12-20T10:00:00+00:00",
    )

    result = await database.manifests.record_positive_receipt_thank_you(
        "p_001",
        thank_you=empty,
        updated_at_iso="2026-12-20T10:00:00+00:00",
        email_draw_id=manifest.draw_id,
    )

    assert result.created
    assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") == empty


async def test_postgres_rolls_back_all_writes_when_queue_insert_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue failure cannot leave receipt success or encrypted content behind."""
    driver = postgres_driver(sqlite_engine(tmp_path))
    await driver.open()
    try:
        repository = make_relational_repository(driver.committed_store)
        manifest = sample_manifest("draw-thank-you-rollback")
        await repository.initialize_manifest(manifest)

        async def fail_queue_insert(*_: object, **__: object) -> None:
            raise ManifestStorageError("Injected queue failure.", retryable=False)

        monkeypatch.setattr(
            postgres_operations,
            "insert_thank_you_queue_intent",
            fail_queue_insert,
        )
        with pytest.raises(ManifestStorageError, match="Injected queue failure"):
            await repository.record_positive_receipt_thank_you(
                "p_001",
                thank_you=_record(manifest.draw_id),
                updated_at_iso="2026-12-20T10:00:00+00:00",
                email_draw_id=manifest.draw_id,
            )

        current = await repository.fetch_manifest()
        assert current is not None
        assert current.entries[0].received is None
        assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") is None
        assert await driver.recovery_queue.pending(manifest, retry_failed=False) == []
    finally:
        await driver.close()


async def test_mongodb_standalone_fails_before_any_positive_receipt_write() -> None:
    """A standalone MongoDB fails clearly instead of pretending three writes are atomic."""
    database = FakeAsyncMongoDatabase()
    driver = mongo_driver(database)
    await driver.open()
    try:
        repository = make_relational_repository(driver.committed_store)
        manifest = sample_manifest("draw-thank-you-standalone")
        await repository.initialize_manifest(manifest)
        database.client = _TransactionClient()

        with pytest.raises(ManifestStorageError, match="replica-set transaction"):
            await repository.record_positive_receipt_thank_you(
                "p_001",
                thank_you=_record(manifest.draw_id),
                updated_at_iso="2026-12-20T10:00:00+00:00",
                email_draw_id=manifest.draw_id,
            )
        current = await repository.fetch_manifest()
        assert current is not None
        assert current.entries[0].received is None
        assert await driver.committed_store.read_thank_you(manifest.draw_id, "p_001") is None
    finally:
        await driver.close()


async def test_mongodb_replica_set_uses_multi_write_transaction() -> None:
    """Supported MongoDB uses the client transaction callback for the three-write commit."""
    database = _ReplicaSetDatabase()
    driver = mongo_driver(database)
    await driver.open()
    try:
        repository = make_relational_repository(driver.committed_store)
        manifest = sample_manifest("draw-thank-you-transaction")
        await repository.initialize_manifest(manifest)

        result = await repository.record_positive_receipt_thank_you(
            "p_001",
            thank_you=_record(manifest.draw_id),
            updated_at_iso="2026-12-20T10:00:00+00:00",
            email_draw_id=manifest.draw_id,
        )

        assert result.created
        assert database.client.session.used
    finally:
        await driver.close()


def test_maximum_normalized_payload_fits_safely_in_mongodb_document() -> None:
    """The approved normalized limit leaves ample room below MongoDB's 16 MiB document cap."""
    record = EncryptedThankYouRecord(
        draw_id="draw-capacity",
        recipient_giver_id="p_001",
        message_ciphertext=b"m" * MAX_THANK_YOU_MESSAGE_BYTES,
        images=(
            EncryptedThankYouImage(
                ciphertext=b"a" * MAX_THANK_YOU_NORMALIZED_BYTES,
                content_type=ThankYouImageMediaType.JPEG,
            ),
        ),
        created_at="2026-12-20T10:00:00+00:00",
    )

    encoded = BSON.encode(record.model_dump(mode="python"))
    assert len(encoded) < 16 * 1024 * 1024
