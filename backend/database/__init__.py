"""Database boundary: the application imports only from this package's public surface."""

from __future__ import annotations

from backend.database.exceptions import (
    CampaignConflictError,
    DatabaseConfigurationError,
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    QueueUnavailableError,
    RegistrationClosedError,
    TargetedWriteUnavailableError,
)
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseDriver,
    DatabasePlugin,
    DatabasePluginSpec,
    EmailRequest,
    ManifestRepository,
    QueueSummary,
    RecoveryQueueRepository,
)
from backend.database.registry import RelationalDatabase, build_database, validate_plugin_settings

__all__ = [
    "CampaignConflictError",
    "CommittedManifestStore",
    "DatabaseConfigurationError",
    "DatabaseDriver",
    "DatabasePlugin",
    "DatabasePluginSpec",
    "EmailRequest",
    "ManifestImmutabilityError",
    "ManifestNotFoundError",
    "ManifestOverwriteError",
    "ManifestRepository",
    "ManifestStorageError",
    "QueueSummary",
    "QueueUnavailableError",
    "RecoveryQueueRepository",
    "RegistrationClosedError",
    "RelationalDatabase",
    "TargetedWriteUnavailableError",
    "build_database",
    "validate_plugin_settings",
]
