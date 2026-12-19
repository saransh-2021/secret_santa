"""MongoDB plugin (Beanie 2.2 ODM + PyMongo async); the only package that imports them."""

from __future__ import annotations

from backend.constants import PBKDF2_ITERATIONS, DatabasePluginName
from backend.database.interface import DatabaseDriver, DatabasePluginSpec
from backend.database.plugins.mongodb.connection import (
    create_mongodb_client,
    database_name,
    validate_mongodb_url,
)
from backend.database.plugins.mongodb.repository import MongoDriver
from backend.settings import AppSettings


def build_mongodb_driver(settings: AppSettings) -> DatabaseDriver:
    """Build the driver from validated settings."""
    url = settings.database_url.get_secret_value()
    client = create_mongodb_client(url)
    return MongoDriver(
        client[database_name(url)],
        client=client,
        environment=settings.app_env,
        master_encryption_key=settings.master_encryption_key.get_secret_value(),
        cooldown_seconds=settings.recovery_email_cooldown_seconds,
        pbkdf2_iterations=PBKDF2_ITERATIONS,
        retention_seconds=lambda: settings.email_queue_retention_seconds,
    )


PLUGIN_SPEC = DatabasePluginSpec(
    name=DatabasePluginName.MONGODB,
    validate_url=validate_mongodb_url,
    build_driver=build_mongodb_driver,
)
