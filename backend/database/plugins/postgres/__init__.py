"""PostgreSQL plugin (SQLAlchemy 2.x ORM + asyncpg); the only package that imports them."""

from __future__ import annotations

from backend.constants import PBKDF2_ITERATIONS, DatabasePluginName
from backend.database.interface import DatabaseDriver, DatabasePluginSpec
from backend.database.plugins.postgres.connection import (
    create_postgres_engine,
    validate_postgres_url,
)
from backend.database.plugins.postgres.repository import PostgresDriver
from backend.settings import AppSettings


def build_postgres_driver(settings: AppSettings) -> DatabaseDriver:
    """Build the driver from validated settings."""
    return PostgresDriver(
        create_postgres_engine(settings.database_url.get_secret_value()),
        environment=settings.app_env,
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        cooldown_seconds=settings.recovery_email_cooldown_seconds,
        pbkdf2_iterations=PBKDF2_ITERATIONS,
        retention_seconds=lambda: settings.email_queue_retention_seconds,
    )


PLUGIN_SPEC = DatabasePluginSpec(
    name=DatabasePluginName.POSTGRES,
    validate_url=validate_postgres_url,
    build_driver=build_postgres_driver,
)
