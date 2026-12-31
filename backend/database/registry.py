"""Select the single configured database plugin and direct relational repository."""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from backend.constants import DATABASE_PLUGIN_CHOICES, DatabasePluginName, EmailCampaignKind
from backend.database.exceptions import DatabaseConfigurationError
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseChangeCallback,
    DatabaseDriver,
    DatabasePlugin,
    DatabasePluginSpec,
    ManifestRepository,
    OrganizerStateFingerprint,
    QueueSummary,
    RecoveryQueueRepository,
)
from backend.database.repository import RelationalManifestRepository
from backend.settings import AppSettings

PLUGIN_MODULES: Final[dict[DatabasePluginName, str]] = {
    DatabasePluginName.POSTGRES: "backend.database.plugins.postgres",
    DatabasePluginName.MONGODB: "backend.database.plugins.mongodb",
}


class RelationalDatabase(DatabasePlugin):
    """The selected plugin behind a direct relational repository."""

    def __init__(self, driver: DatabaseDriver, manifests: ManifestRepository) -> None:
        """Hold the plugin driver and its direct relational repository."""
        self._driver = driver
        self._manifests = manifests

    @property
    def manifests(self) -> ManifestRepository:
        """Return the direct draw and signup repository."""
        return self._manifests

    @property
    def environment_settings(self) -> CommittedManifestStore:
        """Return the durable environment settings store."""
        return self._driver.committed_store

    @property
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the participant email queue."""
        return self._driver.recovery_queue

    @asynccontextmanager
    async def subscribe_changes(self, callback: DatabaseChangeCallback) -> AsyncIterator[None]:
        """Subscribe to in-process store/queue commits and driver-level notifications."""
        disposers = [
            self._driver.committed_store.add_change_listener(callback),
            self._driver.recovery_queue.add_change_listener(callback),
        ]
        if (
            isinstance(self._manifests, RelationalManifestRepository)
            and self._manifests.committed_store is not self._driver.committed_store
        ):
            disposers.append(self._manifests.committed_store.add_change_listener(callback))
        try:
            async with self._driver.subscribe_changes(callback):
                yield
        finally:
            for dispose in disposers:
                dispose()

    async def read_organizer_state_fingerprint(self) -> OrganizerStateFingerprint:
        """Read plaintext draw, registration, settings, and queue state without decryption."""
        manifest = await self._manifests.refresh_if_clean()
        registration_rows, registration_open = await self._manifests.fetch_registration_metadata()
        environment_settings = await self.environment_settings.read_environment_settings()
        queue_summary: QueueSummary | None = None
        campaign_progress: dict[EmailCampaignKind, dict[str, object]] = {}
        guess_game_revision: int | None = None
        if manifest is not None:
            campaign_progress = await self.recovery_queue.campaign_progress(manifest)
            queue_summary = await self.recovery_queue.summary(manifest)
            guess_game = await self._manifests.fetch_guess_game(manifest.draw_id)
            guess_game_revision = guess_game.revision if guess_game is not None else None
        return OrganizerStateFingerprint(
            manifest=manifest,
            registration_rows=registration_rows,
            registration_open=registration_open,
            environment_settings=environment_settings,
            queue_summary=queue_summary,
            campaign_progress=campaign_progress,
            guess_game_revision=guess_game_revision,
        )

    async def connect(self) -> None:
        """Open database resources without starting a commit worker."""
        await self._driver.open()

    async def disconnect(self) -> None:
        """Release database resources without flushing a persistence buffer."""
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


def build_database(settings: AppSettings) -> DatabasePlugin:
    """Build the one configured plugin over a direct relational repository."""
    spec = validate_plugin_settings(settings)
    driver = spec.build_driver(settings)
    return RelationalDatabase(driver, RelationalManifestRepository(driver.committed_store))
