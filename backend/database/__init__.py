"""Database boundary: the application imports only from this package's public surface."""

from __future__ import annotations

from backend.database.exceptions import (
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
    LegacyCommittedManifestStore,
    ManifestRepository,
    QueueSummary,
    RecoveryQueueRepository,
)
from backend.database.registry import StagedDatabase, build_database, validate_plugin_settings

__all__ = [
    "CommittedManifestStore",
    "DatabaseConfigurationError",
    "DatabaseDriver",
    "DatabasePlugin",
    "DatabasePluginSpec",
    "EmailRequest",
    "LegacyCommittedManifestStore",
    "ManifestImmutabilityError",
    "ManifestNotFoundError",
    "ManifestOverwriteError",
    "ManifestRepository",
    "ManifestStorageError",
    "QueueSummary",
    "QueueUnavailableError",
    "RecoveryQueueRepository",
    "RegistrationClosedError",
    "StagedDatabase",
    "TargetedWriteUnavailableError",
    "build_database",
    "validate_plugin_settings",
]
