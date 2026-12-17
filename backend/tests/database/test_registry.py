"""Fail-closed plugin selection and lazy loading."""

from __future__ import annotations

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


@pytest.fixture
def fake_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(registry.PLUGIN_MODULES, DatabasePluginName.POSTGRES, "backend.tests.fakes")


def _settings(
    *,
    plugin: DatabasePluginName = DatabasePluginName.POSTGRES,
    url: str = MEMORY_DATABASE_URL,
    redis_url: str = "",
) -> AppSettings:
    return AppSettings(
        database_plugin=plugin, database_url=SecretStr(url), redis_url=SecretStr(redis_url)
    )


def test_missing_plugin_fails_closed() -> None:
    with pytest.raises(DatabaseConfigurationError, match="DATABASE_PLUGIN"):
        validate_plugin_settings(AppSettings())


def test_unknown_plugin_value_is_rejected() -> None:
    with pytest.raises(ValueError, match="database_plugin"):
        AppSettings(database_plugin="gist")


def test_unavailable_plugin_module_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        registry.PLUGIN_MODULES, DatabasePluginName.POSTGRES, "backend.database.plugins.absent"
    )
    with pytest.raises(DatabaseConfigurationError, match="not available"):
        validate_plugin_settings(_settings())


def test_mismatched_plugin_spec_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(registry.PLUGIN_MODULES, DatabasePluginName.MONGODB, "backend.tests.fakes")
    with pytest.raises(DatabaseConfigurationError, match="does not provide"):
        validate_plugin_settings(_settings(plugin=DatabasePluginName.MONGODB))


@pytest.mark.usefixtures("fake_postgres")
@pytest.mark.parametrize("url", ["", "   ", SECRET_URL])
def test_invalid_url_fails_closed_without_leaking_it(url: str) -> None:
    with pytest.raises(DatabaseConfigurationError) as caught:
        validate_plugin_settings(_settings(url=url))
    assert "SuperSecret99" not in str(caught.value)
    assert caught.value.__cause__ is None or "SuperSecret99" not in str(caught.value.__cause__)


@pytest.mark.usefixtures("fake_postgres")
def test_valid_settings_return_selected_spec() -> None:
    spec = validate_plugin_settings(_settings())
    assert isinstance(spec, DatabasePluginSpec)
    assert spec.name == DatabasePluginName.POSTGRES


@pytest.mark.usefixtures("fake_postgres")
def test_build_database_uses_in_memory_stage_without_redis() -> None:
    database = build_database(_settings())
    assert isinstance(database, StagedDatabase)
    assert isinstance(database.manifests, InMemoryStagedRepository)
    assert not isinstance(database.manifests, RedisStagedRepository)


@pytest.mark.usefixtures("fake_postgres")
async def test_build_database_uses_redis_stage_when_configured() -> None:
    redis = InMemoryAsyncRedisClient()
    database = build_database(
        _settings(redis_url="redis://cache.internal:6379/0"), redis_client=redis
    )
    assert isinstance(database.manifests, RedisStagedRepository)
    await database.connect()
    await database.disconnect()
    assert redis.closed


def test_public_surface_imports_no_database_drivers() -> None:
    probe = (
        "import sys, backend.database, backend.settings; "
        f"print(sorted(m for m in sys.modules if m.split('.')[0] in {VENDOR_MODULES!r}))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.strip() == "[]"
