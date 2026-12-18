"""Resolve database-backed event and feature settings for the running process."""

from __future__ import annotations

from backend.database import DatabasePlugin
from backend.settings import AppSettings


async def refresh_runtime_settings(settings: AppSettings, database: DatabasePlugin) -> AppSettings:
    """Read the current environment row and apply it in place for the next operation."""
    stored = await database.environment_settings.read_environment_settings()
    if stored is None:
        return settings
    settings.apply_environment_settings(stored)
    database.recovery_queue.cooldown_seconds = stored.recovery_email_cooldown_seconds
    return settings
