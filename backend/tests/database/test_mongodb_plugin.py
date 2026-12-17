"""MongoDB plugin specifics: URL rules, ciphertext at rest, races, keys, indexes, cleanup."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import SecretStr

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_DATABASE_NAME,
    MANIFESTS_TABLE,
    RECOVERY_QUEUE_TABLE,
    REGISTRATIONS_TABLE,
    AppEnv,
    DatabasePluginName,
)
from backend.database import (
    DatabaseConfigurationError,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    StagedDatabase,
    build_database,
)
from backend.database.plugins.mongodb import connection
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.models.domain import ParticipantInput
from backend.settings import AppSettings
from backend.tests.database.conftest import mongo_driver
from backend.tests.fakes import FakeAsyncMongoDatabase, sample_manifest

SECRET = "SuperSecret99"
MILLISECONDS = 1000


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"mongodb://santa:{SECRET}@db.example.com:27017/santa", "santa"),
        (f"mongodb+srv://santa:{SECRET}@cluster.example.net/?retryWrites=true", None),
        ("mongodb://db1.example.com,db2.example.com/santa?replicaSet=rs0", "santa"),
    ],
)
def test_accepts_mongodb_urls_and_resolves_database(url: str, expected: str | None) -> None:
    """Valid mongodb URLs are accepted and give the right database name."""
    assert connection.database_name(url) == (expected or DEFAULT_DATABASE_NAME)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "mongodb://",
        f"postgresql://santa:{SECRET}@db.example.com/santa",
        f"mongodb://santa:{SECRET}@db.example.com/bad.name",
        f"mongodb://santa:{SECRET}@db.example.com/bad$name",
    ],
)
def test_rejects_other_urls_without_echoing_them(url: str) -> None:
    """A URL that is not valid mongodb is refused and never echoed back."""
    with pytest.raises(DatabaseConfigurationError) as caught:
        connection.validate_mongodb_url(url)
    assert SECRET not in str(caught.value)


def test_client_sets_connect_selection_and_socket_timeouts() -> None:
    """The client is built with connect, selection and socket timeouts."""
    with patch.object(connection, "AsyncMongoClient") as client:
        connection.create_mongodb_client("mongodb://db.example.com/santa")
    kwargs = client.call_args.kwargs
    assert kwargs["connectTimeoutMS"] == DATABASE_CONNECT_TIMEOUT_SECONDS * MILLISECONDS
    assert kwargs["serverSelectionTimeoutMS"] == DATABASE_CONNECT_TIMEOUT_SECONDS * MILLISECONDS
    assert kwargs["socketTimeoutMS"] == DATABASE_COMMAND_TIMEOUT_SECONDS * MILLISECONDS


def test_registry_builds_mongodb_plugin_without_connecting() -> None:
    """Building the mongodb plugin does not open a connection."""
    settings = AppSettings(
        database_plugin=DatabasePluginName.MONGODB,
        database_url=SecretStr("mongodb://santa:pw@db.example.com/santa"),
    )
    assert isinstance(build_database(settings), StagedDatabase)


async def test_open_creates_queue_indexes() -> None:
    """Opening the driver creates the three recovery queue indexes."""
    database = FakeAsyncMongoDatabase()
    await mongo_driver(database).open()
    assert len(database[RECOVERY_QUEUE_TABLE].created_indexes) == 3


async def test_only_ciphertext_is_stored() -> None:
    """Stored documents hold no readable names or emails."""
    database = FakeAsyncMongoDatabase()
    driver = mongo_driver(database)
    await driver.open()
    store = driver.committed_store
    await store.write_committed_manifest(sample_manifest())
    participant = ParticipantInput(
        giver_id="p_001",
        name="John Doe",
        email="johndoe@example.com",
        address="1 Test Street",
        phone="",
    )
    await store.write_committed_registrations([participant], registration_open=False)
    stored = str(
        [
            database[MANIFESTS_TABLE].documents,
            database[REGISTRATIONS_TABLE].documents,
        ]
    )
    for secret in ("Participant 1", "user1@example.com", "John Doe", "johndoe@example.com"):
        assert secret not in stored
    assert await store.read_committed_registrations() == ([participant], False)


async def test_wrong_master_key_fails_closed() -> None:
    """Reading with a different master key is refused."""
    database = FakeAsyncMongoDatabase()
    writer = mongo_driver(database)
    await writer.open()
    await writer.committed_store.write_committed_manifest(sample_manifest())
    reader = mongo_driver(database, master_key="w" * 48)
    with pytest.raises(ManifestImmutabilityError):
        await reader.committed_store.read_committed_manifest()


async def test_insert_refuses_existing_draw() -> None:
    """A no-overwrite write fails when a draw is already stored."""
    driver = mongo_driver(FakeAsyncMongoDatabase())
    await driver.open()
    await driver.committed_store.write_committed_manifest(sample_manifest(), allow_overwrite=False)
    with pytest.raises(ManifestOverwriteError):
        await driver.committed_store.write_committed_manifest(
            sample_manifest("draw-other"), allow_overwrite=False
        )


async def test_new_pairings_require_the_exact_document_that_was_read() -> None:
    """A write based on an out-of-date document is refused."""
    database = FakeAsyncMongoDatabase()
    first, second = mongo_driver(database), mongo_driver(database)
    await first.open()
    manifest = sample_manifest()
    await first.committed_store.write_committed_manifest(manifest)
    assert await first.committed_store.read_committed_manifest() == manifest
    await second.committed_store.read_committed_manifest()
    revealed = manifest.model_copy(deep=True)
    revealed.entries[0].reveal_count = 1
    await second.committed_store.write_committed_manifest(
        revealed,
        expected_draw_id=manifest.draw_id,
        expected_manifest_hash=manifest.manifest_hash,
    )
    rotated = manifest.model_copy(update={"manifest_hash": "e" * 64})
    with pytest.raises(ManifestOverwriteError):
        await first.committed_store.write_committed_manifest(
            rotated,
            expected_draw_id=manifest.draw_id,
            expected_manifest_hash=manifest.manifest_hash,
        )
    assert await first.committed_store.read_committed_manifest() == revealed


async def test_close_closes_the_client() -> None:
    """Closing the driver closes the client once."""
    client = Mock(close=AsyncMock())
    driver = MongoDriver(
        Mock(),
        client=client,
        environment=AppEnv.TEST,
        master_encryption_key="m" * 48,
        cooldown_seconds=1,
        pbkdf2_iterations=1_000,
    )
    await driver.close()
    client.close.assert_awaited_once()
