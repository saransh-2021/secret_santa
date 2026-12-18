"""PostgreSQL plugin specifics: URL rules, registry wiring and cleanup."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.constants import (
    DATABASE_COMMAND_TIMEOUT_SECONDS,
    DATABASE_CONNECT_TIMEOUT_SECONDS,
    DatabasePluginName,
)
from backend.database import (
    DatabaseConfigurationError,
    RelationalDatabase,
    build_database,
    validate_plugin_settings,
)
from backend.database.plugins.postgres import connection
from backend.settings import AppSettings
from backend.tests.database.conftest import postgres_driver, sqlite_engine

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
    assert isinstance(build_database(settings), RelationalDatabase)


async def test_close_disposes_the_engine(tmp_path: Path) -> None:
    """Closing the driver disposes the engine once."""
    driver = postgres_driver(sqlite_engine(tmp_path))
    with patch.object(AsyncEngine, "dispose", new_callable=AsyncMock) as dispose:
        await driver.close()
    dispose.assert_awaited_once()
