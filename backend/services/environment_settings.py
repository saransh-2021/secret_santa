"""Resolve and update database-backed event and feature settings."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from backend.constants import AppEnv, AutomationMilestone, EnvironmentSettingName
from backend.database import DatabasePlugin, ManifestOverwriteError
from backend.event import parse_local_schedule
from backend.models.domain import AutomationStepRecord, EnvironmentSettings
from backend.settings import AppSettings

EnvironmentSettingValue = bool | int | Decimal | str | date | None


class EnvironmentSettingsInputError(ValueError):
    """A runtime settings update has no values or combines a change with a reset."""


class EnvironmentSettingsPermissionError(ValueError):
    """A runtime settings mutation lacks the required environment confirmation."""


def runtime_setting_value(
    environment: EnvironmentSettings,
    name: EnvironmentSettingName,
) -> EnvironmentSettingValue:
    """Return one typed setting value and reject an unexpected model field type."""
    value = getattr(environment, name.value)
    if value is None or isinstance(value, (bool, int, Decimal, str, date)):
        return value
    raise TypeError(f"Unsupported runtime setting type for {name.value}.")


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

    def value(self, name: EnvironmentSettingName) -> EnvironmentSettingValue:
        """Return one typed effective runtime value."""
        return runtime_setting_value(self.current, name)

    def default(self, name: EnvironmentSettingName) -> EnvironmentSettingValue:
        """Return one typed built-in default value."""
        return runtime_setting_value(self.defaults, name)

    def is_default(self, name: EnvironmentSettingName) -> bool:
        """Return whether one effective value currently matches its built-in default."""
        return self.value(name) == self.default(name)


async def _read_stored_environment_settings(
    database: DatabasePlugin,
) -> EnvironmentSettings | None:
    """Read the one optional stored runtime row without constructing settings models."""
    return await database.environment_settings.read_environment_settings()


async def load_runtime_environment_settings(
    settings: AppSettings,
    database: DatabasePlugin,
) -> RuntimeEnvironmentSettingsSnapshot:
    """Read the typed runtime row and defaults without hiding storage failures."""
    stored = await _read_stored_environment_settings(database)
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
    """Validate and CAS-save one LIVE-confirmed batch without replacing unrelated state."""
    if settings.is_live and confirmed_environment != AppEnv.LIVE:
        raise EnvironmentSettingsPermissionError(
            "LIVE settings changes require explicit confirmation."
        )
    if confirmed_environment is not None and confirmed_environment != settings.app_env:
        raise EnvironmentSettingsPermissionError("--env must match APP_ENV.")
    overlap = set(changes).intersection(reset_names)
    if overlap:
        names = ", ".join(sorted(name.value for name in overlap))
        raise EnvironmentSettingsInputError(
            f"Settings cannot be changed and reset together: {names}."
        )
    if not changes and not reset_names:
        raise EnvironmentSettingsInputError("Choose at least one setting to change or restore.")

    snapshot = await load_runtime_environment_settings(settings, database)
    if snapshot.version != expected_updated_at:
        raise ManifestOverwriteError("Environment settings changed concurrently.")

    values = snapshot.current.model_dump()
    for name in reset_names:
        values[name.value] = snapshot.default(name)
    for name, value in changes.items():
        values[name.value] = value

    now = datetime.now(UTC)
    automation_state = dict(snapshot.current.automation_state)
    candidate = EnvironmentSettings.model_validate({**values, "updated_at": now})
    for milestone in AutomationMilestone:
        old_value = getattr(snapshot.current, milestone.value)
        new_value = getattr(candidate, milestone.value)
        if new_value is None:
            automation_state.pop(milestone, None)
            continue
        old_instant = (
            parse_local_schedule(old_value, snapshot.current.event_timezone)
            if old_value is not None
            else None
        )
        new_instant = parse_local_schedule(new_value, candidate.event_timezone)
        if new_instant > now and new_instant != old_instant:
            automation_state.pop(milestone, None)
    updated = candidate.model_copy(update={"automation_state": automation_state})
    await database.environment_settings.write_environment_settings(
        updated,
        expected_updated_at=snapshot.version,
    )
    _apply_runtime_environment_settings(settings, database, updated)
    return updated


async def record_automation_step(
    settings: AppSettings,
    database: DatabasePlugin,
    *,
    milestone: AutomationMilestone,
    record: AutomationStepRecord,
    expected_updated_at: datetime | None,
) -> EnvironmentSettings:
    """CAS-write one lifecycle ledger entry without replacing newer settings state."""
    snapshot = await load_runtime_environment_settings(settings, database)
    if snapshot.version != expected_updated_at:
        raise ManifestOverwriteError("Environment settings changed concurrently.")
    automation_state = dict(snapshot.current.automation_state)
    automation_state[milestone] = record
    updated = snapshot.current.model_copy(
        update={"automation_state": automation_state, "updated_at": datetime.now(UTC)}
    )
    await database.environment_settings.write_environment_settings(
        updated,
        expected_updated_at=snapshot.version,
    )
    _apply_runtime_environment_settings(settings, database, updated)
    return updated


def _apply_runtime_environment_settings(
    settings: AppSettings,
    database: DatabasePlugin,
    environment: EnvironmentSettings,
) -> None:
    """Apply one validated row to settings and the dependent queue cooldown in memory."""
    settings.apply_environment_settings(environment)
    database.recovery_queue.cooldown_seconds = environment.recovery_email_cooldown_seconds


async def refresh_runtime_settings(settings: AppSettings, database: DatabasePlugin) -> AppSettings:
    """Read the current environment row and apply it in place for the next operation."""
    stored = await _read_stored_environment_settings(database)
    if stored is None:
        return settings
    _apply_runtime_environment_settings(settings, database, stored)
    return settings
