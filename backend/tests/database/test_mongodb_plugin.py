"""MongoDB plugin specifics: URL rules, registry wiring, indexes and cleanup."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import SecretStr

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_DATABASE_NAME,
    RECOVERY_QUEUE_TABLE,
    AppEnv,
    DatabasePluginName,
)
from backend.database import DatabaseConfigurationError, RelationalDatabase, build_database
from backend.database.plugins.mongodb import connection
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.settings import AppSettings
from backend.tests.database.conftest import mongo_driver
from backend.tests.fakes import FakeAsyncMongoDatabase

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
    assert isinstance(build_database(settings), RelationalDatabase)


async def test_open_creates_queue_indexes() -> None:
    """Opening the driver creates the three recovery queue indexes."""
    database = FakeAsyncMongoDatabase()
    await mongo_driver(database).open()
    assert len(database[RECOVERY_QUEUE_TABLE].created_indexes) == 3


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
