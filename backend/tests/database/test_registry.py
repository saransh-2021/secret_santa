"""Fail-closed plugin selection and lazy loading."""

from __future__ import annotations

import ast
import os
import subprocess
import sys

import pytest
from pydantic import SecretStr

from backend.constants import DatabasePluginName
from backend.database import (
    DatabaseConfigurationError,
    DatabasePluginSpec,
    StagedDatabase,
    build_database,
    registry,
    validate_plugin_settings,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.buffer.redis_stage import RedisStagedRepository
from backend.settings import AppSettings
from backend.tests import PROJECT_ROOT
from backend.tests.fakes import MEMORY_DATABASE_URL, InMemoryAsyncRedisClient

SECRET_URL = "postgresql://admin:SuperSecret99@db.internal/santa"
VENDOR_MODULES = ("sqlalchemy", "asyncpg", "beanie", "pymongo", "redis")


def _settings(
    *,
    plugin: DatabasePluginName = DatabasePluginName.POSTGRES,
    url: str = MEMORY_DATABASE_URL,
    redis_url: str = "",
) -> AppSettings:
    """Build settings for the chosen plugin, URL and cache."""
    return AppSettings(
        database_plugin=plugin, database_url=SecretStr(url), redis_url=SecretStr(redis_url)
    )


def test_missing_plugin_fails_closed() -> None:
    """Settings with no plugin chosen are refused."""
    with pytest.raises(DatabaseConfigurationError, match="DATABASE_PLUGIN"):
        validate_plugin_settings(AppSettings())


def test_unknown_plugin_value_is_rejected() -> None:
    """A plugin name that does not exist is rejected."""
    with pytest.raises(ValueError, match="database_plugin"):
        AppSettings(database_plugin="sqlite")


def test_unavailable_plugin_module_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plugin whose module cannot be loaded is refused."""
    monkeypatch.setitem(
        registry.PLUGIN_MODULES, DatabasePluginName.POSTGRES, "backend.database.plugins.absent"
    )
    with pytest.raises(DatabaseConfigurationError, match="not available"):
        validate_plugin_settings(_settings())


def test_mismatched_plugin_spec_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A module that offers a different plugin than asked for is refused."""
    monkeypatch.setitem(registry.PLUGIN_MODULES, DatabasePluginName.MONGODB, "backend.tests.fakes")
    with pytest.raises(DatabaseConfigurationError, match="does not provide"):
        validate_plugin_settings(_settings(plugin=DatabasePluginName.MONGODB))


@pytest.mark.usefixtures("fake_postgres")
@pytest.mark.parametrize("url", ["", "   ", SECRET_URL])
def test_invalid_url_fails_closed_without_leaking_it(url: str) -> None:
    """A bad URL is refused and its secret never shows in the error."""
    with pytest.raises(DatabaseConfigurationError) as caught:
        validate_plugin_settings(_settings(url=url))
    assert "SuperSecret99" not in str(caught.value)
    assert caught.value.__cause__ is None or "SuperSecret99" not in str(caught.value.__cause__)


@pytest.mark.usefixtures("fake_postgres")
def test_valid_settings_return_selected_spec() -> None:
    """Valid settings give back the spec of the chosen plugin."""
    spec = validate_plugin_settings(_settings())
    assert isinstance(spec, DatabasePluginSpec)
    assert spec.name == DatabasePluginName.POSTGRES


@pytest.mark.usefixtures("fake_postgres")
def test_build_database_uses_in_memory_stage_without_redis() -> None:
    """With no cache URL, changes are staged in memory."""
    database = build_database(_settings())
    assert isinstance(database, StagedDatabase)
    assert isinstance(database.manifests, InMemoryStagedRepository)
    assert not isinstance(database.manifests, RedisStagedRepository)


@pytest.mark.usefixtures("fake_postgres")
async def test_build_database_uses_redis_stage_when_configured() -> None:
    """With a cache URL, changes are staged in Redis and the client is closed."""
    redis = InMemoryAsyncRedisClient()
    database = build_database(
        _settings(redis_url="redis://cache.internal:6379/0"), redis_client=redis
    )
    assert isinstance(database.manifests, RedisStagedRepository)
    await database.connect()
    await database.disconnect()
    assert redis.closed


def _imported_after(code: str, env: dict[str, str] | None = None) -> list[str]:
    """Run code in a fresh process and list the database modules it loaded."""
    probe = (
        f"import sys; {code}; "
        f"print(sorted({{m.split('.')[0] for m in sys.modules}} & {set(VENDOR_MODULES)!r}"
        " | {m for m in sys.modules if m.startswith('backend.database.plugins.')}))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        env=env,
    )
    return list(ast.literal_eval(result.stdout.strip()))


def test_public_surface_imports_no_database_drivers() -> None:
    """Importing the public database package loads no driver library."""
    assert _imported_after("import backend.database, backend.settings") == []


@pytest.mark.parametrize(
    ("plugin", "url", "forbidden"),
    [
        (
            DatabasePluginName.POSTGRES,
            "postgresql://santa:pw@db.example.com/santa",
            {"beanie", "pymongo", "backend.database.plugins.mongodb"},
        ),
        (
            DatabasePluginName.MONGODB,
            "mongodb://santa:pw@db.example.com/santa",
            {"sqlalchemy", "asyncpg", "backend.database.plugins.postgres"},
        ),
    ],
)
def test_selected_plugin_never_imports_the_other(
    plugin: DatabasePluginName, url: str, forbidden: set[str]
) -> None:
    """Building one plugin loads none of the other plugin's libraries."""
    env = {**os.environ, "DATABASE_PLUGIN": plugin.value, "DATABASE_URL": url}
    env.pop("REDIS_URL", None)
    loaded = _imported_after(
        "from backend.database import build_database; from backend.settings import AppSettings; "
        "build_database(AppSettings(_env_file=None))",
        env,
    )
    assert f"backend.database.plugins.{plugin.value}" in loaded
    assert not forbidden.intersection(loaded)
    assert "redis" not in loaded
