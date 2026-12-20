"""Resolve and update database-backed event and feature settings."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from backend.constants import AppEnv, EnvironmentSettingName
from backend.database import DatabasePlugin, ManifestOverwriteError
from backend.models.domain import EnvironmentSettings
from backend.settings import AppSettings


class EnvironmentSettingsPermissionError(ValueError):
    """A runtime settings mutation lacks the required environment confirmation."""


@dataclass(frozen=True)
class RuntimeEnvironmentSettingsSnapshot:
    """Effective runtime settings paired with defaults and the stored row version."""

    current: EnvironmentSettings
    defaults: EnvironmentSettings
    stored: EnvironmentSettings | None

    @property
    def version(self) -> datetime | None:
        """Return the persisted version a caller must send with its next write."""
        return self.stored.updated_at if self.stored is not None else None

    def is_default(self, name: EnvironmentSettingName) -> bool:
        """Return whether one effective value currently matches its built-in default."""
        return bool(getattr(self.current, name.value) == getattr(self.defaults, name.value))


async def load_runtime_environment_settings(
    settings: AppSettings,
    database: DatabasePlugin,
) -> RuntimeEnvironmentSettingsSnapshot:
    """Read the typed runtime row and defaults without hiding storage failures."""
    stored = await database.environment_settings.read_environment_settings()
    defaults = EnvironmentSettings.defaults(settings.app_env)
    return RuntimeEnvironmentSettingsSnapshot(
        current=stored or defaults,
        defaults=defaults,
        stored=stored,
    )


async def save_runtime_environment_settings(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    changes: Mapping[EnvironmentSettingName, object],
    reset_names: Collection[EnvironmentSettingName],
    expected_updated_at: datetime | None,
    confirmed_environment: AppEnv | None = None,
) -> EnvironmentSettings:
    """Validate and conditionally save one batch while preserving unmanaged row fields."""
    if settings.is_live and confirmed_environment != AppEnv.LIVE:
        raise EnvironmentSettingsPermissionError(
            "LIVE settings changes require explicit confirmation."
        )
    if confirmed_environment is not None and confirmed_environment != settings.app_env:
        raise EnvironmentSettingsPermissionError("--env must match APP_ENV.")
    overlap = set(changes).intersection(reset_names)
    if overlap:
        names = ", ".join(sorted(name.value for name in overlap))
        raise ValueError(f"Settings cannot be changed and reset together: {names}.")
    if not changes and not reset_names:
        raise ValueError("Choose at least one setting to change or restore.")

    snapshot = await load_runtime_environment_settings(settings, database)
    if snapshot.version != expected_updated_at:
        raise ManifestOverwriteError("Environment settings changed concurrently.")

    values = snapshot.current.model_dump()
    for name in reset_names:
        values[name.value] = getattr(snapshot.defaults, name.value)
    for name, value in changes.items():
        values[name.value] = value
    updated = EnvironmentSettings.model_validate({**values, "updated_at": datetime.now(UTC)})
    await database.environment_settings.write_environment_settings(
        updated,
        expected_updated_at=snapshot.version,
    )
    settings.apply_environment_settings(updated)
    database.recovery_queue.cooldown_seconds = updated.recovery_email_cooldown_seconds
    return updated


async def refresh_runtime_settings(settings: AppSettings, database: DatabasePlugin) -> AppSettings:
    """Read the current environment row and apply it in place for the next operation."""
    stored = await database.environment_settings.read_environment_settings()
    if stored is None:
        return settings
    settings.apply_environment_settings(stored)
    database.recovery_queue.cooldown_seconds = stored.recovery_email_cooldown_seconds
    return settings
