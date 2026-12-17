"""PostgreSQL plugin specifics: URL rules, ciphertext at rest, races, keys and cleanup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    AppEnv,
    DatabasePluginName,
)
from backend.database import (
    DatabaseConfigurationError,
    ManifestImmutabilityError,
    ManifestOverwriteError,
    StagedDatabase,
    build_database,
    validate_plugin_settings,
)
from backend.database.plugins.postgres import connection
from backend.database.plugins.postgres.models import ManifestRecord, RegistrationRecord
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.models.domain import ParticipantInput
from backend.settings import AppSettings
from backend.tests.database.conftest import postgres_driver, sqlite_engine
from backend.tests.fakes import (
    TEST_COOLDOWN_SECONDS,
    TEST_PBKDF2_ITERATIONS,
    sample_manifest,
)

SECRET = "SuperSecret99"


@pytest.mark.parametrize(
    "url",
    [
        f"postgres://santa:{SECRET}@db.example.com:5432/santa",
        f"postgresql://santa:{SECRET}@db.example.com/santa?ssl=require",
    ],
)
def test_accepts_postgres_urls_and_uses_asyncpg(url: str) -> None:
    """Both postgres URL forms are accepted and use the async driver."""
    parsed = connection.parse_postgres_url(url)
    assert parsed.drivername == connection.ASYNC_DRIVER
    assert parsed.database == "santa"


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer", "require"])
def test_ssl_option_is_passed_through_unchanged(mode: str) -> None:
    """A supported ssl mode in the URL is kept as written."""
    parsed = connection.parse_postgres_url(f"postgresql://santa:pw@db.example.com/santa?ssl={mode}")
    assert dict(parsed.query) == {"ssl": mode}


@pytest.mark.parametrize(
    ("query", "hint"),
    [
        (f"?sslmode=require&channel_binding=require&password={SECRET}", 'Use "ssl="'),
        ("?ssl=require&channel_binding=require", 'Remove "channel_binding"'),
        ("?ssl=require&connect_timeout=10", "ssl=require"),
        ("?ssl=verify-full", "disable, allow, prefer, require"),
        (f"?ssl={SECRET}", "disable, allow, prefer, require"),
    ],
)
def test_unsupported_url_options_fail_closed_with_a_fix(query: str, hint: str) -> None:
    """Unsupported URL options are refused with a fix hint and no secret."""
    with pytest.raises(DatabaseConfigurationError, match=hint) as caught:
        connection.validate_postgres_url(f"postgresql://santa:pw@db.example.com/santa{query}")
    assert SECRET not in str(caught.value)


def test_deploy_check_shows_the_fix_to_the_organiser() -> None:
    """The settings check tells the organiser how to fix the URL."""
    settings = AppSettings(
        database_plugin=DatabasePluginName.POSTGRES,
        database_url=SecretStr(f"postgresql://santa:{SECRET}@db.example.com/santa?sslmode=require"),
    )
    with pytest.raises(DatabaseConfigurationError, match='Use "ssl="') as caught:
        validate_plugin_settings(settings)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "",
        ":memory:",
        "not a url",
        f"mongodb://santa:{SECRET}@cluster.example.com/santa",
        f"postgresql://santa:{SECRET}@db.example.com",
        "sqlite:///santa.db",
    ],
)
def test_rejects_other_urls_without_echoing_them(url: str) -> None:
    """A URL that is not postgres is refused and never echoed back."""
    with pytest.raises(DatabaseConfigurationError) as caught:
        connection.validate_postgres_url(url)
    assert SECRET not in str(caught.value)


def test_engine_sets_connect_and_command_timeouts() -> None:
    """The engine is built with connect and command timeouts."""
    with patch.object(connection, "create_async_engine") as create:
        connection.create_postgres_engine("postgresql://santa:pw@db.example.com/santa")
    kwargs = create.call_args.kwargs
    assert kwargs["connect_args"] == {
        "timeout": DATABASE_CONNECT_TIMEOUT_SECONDS,
        "command_timeout": DATABASE_COMMAND_TIMEOUT_SECONDS,
    }
    assert kwargs["hide_parameters"] is True
    assert kwargs["pool_pre_ping"] is True


def test_registry_builds_postgres_plugin_without_connecting() -> None:
    """Building the postgres plugin does not open a connection."""
    settings = AppSettings(
        database_plugin=DatabasePluginName.POSTGRES,
        database_url=SecretStr("postgresql://santa:pw@db.example.com/santa"),
    )
    assert isinstance(build_database(settings), StagedDatabase)


async def _raw_rows(engine: AsyncEngine) -> str:
    """Read every stored row as one string."""
    async with engine.connect() as conn:
        rows = [
            *(await conn.execute(select(ManifestRecord.__table__))),
            *(await conn.execute(select(RegistrationRecord.__table__))),
        ]
    return " ".join(str(value) for row in rows for value in row)


async def test_only_ciphertext_is_stored(tmp_path: Path) -> None:
    """Stored rows hold no readable names or emails."""
    engine = sqlite_engine(tmp_path)
    driver = postgres_driver(engine)
    await driver.open()
    try:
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
        stored = await _raw_rows(engine)
        for secret in ("Participant 1", "user1@example.com", "John Doe", "johndoe@example.com"):
            assert secret not in stored
        assert await store.read_committed_registrations() == ([participant], False)
    finally:
        await driver.close()


async def test_wrong_master_key_fails_closed(tmp_path: Path) -> None:
    """Reading with a different master key is refused."""
    engine = sqlite_engine(tmp_path)
    writer = postgres_driver(engine)
    await writer.open()
    await writer.committed_store.write_committed_manifest(sample_manifest())
    reader = PostgresDriver(
        engine,
        environment=AppEnv.TEST,
        master_encryption_key="w" * 48,
        cooldown_seconds=TEST_COOLDOWN_SECONDS,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
    )
    try:
        with pytest.raises(ManifestImmutabilityError):
            await reader.committed_store.read_committed_manifest()
    finally:
        await writer.close()


async def test_insert_refuses_existing_draw(tmp_path: Path) -> None:
    """A no-overwrite write fails when a draw is already stored."""
    driver = postgres_driver(sqlite_engine(tmp_path))
    await driver.open()
    try:
        await driver.committed_store.write_committed_manifest(
            sample_manifest(), allow_overwrite=False
        )
        with pytest.raises(ManifestOverwriteError):
            await driver.committed_store.write_committed_manifest(
                sample_manifest("draw-other"), allow_overwrite=False
            )
    finally:
        await driver.close()


async def test_new_pairings_require_the_exact_row_that_was_read(tmp_path: Path) -> None:
    """A write based on an out-of-date row is refused."""
    engine = sqlite_engine(tmp_path)
    first, second = postgres_driver(engine), postgres_driver(engine)
    await first.open()
    try:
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
    finally:
        await first.close()


async def test_close_disposes_the_engine(tmp_path: Path) -> None:
    """Closing the driver disposes the engine once."""
    driver = postgres_driver(sqlite_engine(tmp_path))
    with patch.object(AsyncEngine, "dispose", new_callable=AsyncMock) as dispose:
        await driver.close()
    dispose.assert_awaited_once()
