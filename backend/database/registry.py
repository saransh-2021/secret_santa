"""Select the single configured database plugin, fail closed, and wrap it in the stage buffer."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Final

from backend.constants import DATABASE_PLUGIN_CHOICES, DatabasePluginName
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.exceptions import DatabaseConfigurationError
from backend.database.interface import (
    DatabaseDriver,
    DatabasePlugin,
    DatabasePluginSpec,
    LegacyCommittedManifestStore,
    ManifestRepository,
    RecoveryQueueRepository,
)
from backend.settings import AppSettings

if TYPE_CHECKING:
    from backend.database.buffer.redis_stage import AsyncRedisClient

PLUGIN_MODULES: Final[dict[DatabasePluginName, str]] = {
    DatabasePluginName.POSTGRES: "backend.database.plugins.postgres",
    DatabasePluginName.MONGODB: "backend.database.plugins.mongodb",
}


class StagedDatabase(DatabasePlugin):
    """The active plugin's driver behind the stage-and-commit buffer."""

    def __init__(self, driver: DatabaseDriver, manifests: ManifestRepository) -> None:
        """Hold the plugin driver and the buffered repository that wraps it."""
        self._driver = driver
        self._manifests = manifests

    @property
    def manifests(self) -> ManifestRepository:
        """Return the staged draw and signup repository."""
        return self._manifests

    @property
    def environment_settings(self) -> LegacyCommittedManifestStore:
        """Return the durable environment settings store."""
        return self._driver.committed_store

    @property
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the participant email queue."""
        return self._driver.recovery_queue

    async def connect(self) -> None:
        """Open the database, then start the periodic commit worker."""
        await self._driver.open()
        await self._manifests.start_background_sync()

    async def disconnect(self) -> None:
        """Commit staged changes and close the buffer, then always close the database."""
        try:
            await self._manifests.stop_background_sync()
        finally:
            await self._driver.close()


def _load_plugin_spec(name: DatabasePluginName) -> DatabasePluginSpec:
    """Import the named plugin package and return its spec, or raise if it is missing."""
    module_path = PLUGIN_MODULES[name]
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        msg = f"DATABASE_PLUGIN '{name.value}' is not available in this build."
        raise DatabaseConfigurationError(msg) from exc
    spec = getattr(module, "PLUGIN_SPEC", None)
    if not isinstance(spec, DatabasePluginSpec) or spec.name != name:
        msg = f"Module for DATABASE_PLUGIN '{name.value}' does not provide its plugin spec."
        raise DatabaseConfigurationError(msg)
    return spec


def validate_plugin_settings(settings: AppSettings) -> DatabasePluginSpec:
    """Return the selected plugin's spec, or raise if the deployment is not configured."""
    name = settings.database_plugin
    if name is None:
        msg = f"DATABASE_PLUGIN must be set to one of: {DATABASE_PLUGIN_CHOICES}."
        raise DatabaseConfigurationError(msg)
    spec = _load_plugin_spec(name)
    url = settings.database_url.get_secret_value().strip()
    if not url:
        raise DatabaseConfigurationError("DATABASE_URL must be set for the selected plugin.")
    try:
        spec.validate_url(url)
    except DatabaseConfigurationError as exc:
        # Plugin messages name the problem and the fix but never echo the URL itself.
        msg = f"DATABASE_URL is not a valid {name.value} connection URL: {exc}"
        raise DatabaseConfigurationError(msg) from None
    return spec


def _build_manifests(
    driver: DatabaseDriver,
    settings: AppSettings,
    redis_client: AsyncRedisClient | None,
) -> ManifestRepository:
    """Pick the Redis stage buffer when a Redis URL is set, else the in-memory buffer."""
    redis_url = settings.redis_url.get_secret_value().strip()
    if not redis_url:
        return InMemoryStagedRepository(
            driver.committed_store,
            flush_interval_seconds=settings.storage_flush_interval_seconds,
        )
    from backend.database.buffer.redis_stage import RedisStagedRepository

    return RedisStagedRepository(
        driver.committed_store,
        redis_url=redis_url,
        environment=settings.app_env,
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        redis_client=redis_client,
        flush_interval_seconds=settings.storage_flush_interval_seconds,
    )


def build_database(
    settings: AppSettings, *, redis_client: AsyncRedisClient | None = None
) -> DatabasePlugin:
    """Build the one configured plugin; only that plugin's package is ever imported."""
    spec = validate_plugin_settings(settings)
    driver = spec.build_driver(settings)
    return StagedDatabase(driver, _build_manifests(driver, settings, redis_client))
