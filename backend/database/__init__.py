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
    RegistrationNotFoundError,
    TargetedWriteUnavailableError,
    ThankYouAlreadySubmittedError,
)
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseChangeCallback,
    DatabaseDriver,
    DatabasePlugin,
    DatabasePluginSpec,
    EmailRequest,
    ManifestRepository,
    OrganizerStateFingerprint,
    QueueSummary,
    RecoveryQueueRepository,
    StoredRegistrationAuth,
    UnsubscribeCallback,
)
from backend.database.registry import RelationalDatabase, build_database, validate_plugin_settings

__all__ = [
    "CampaignConflictError",
    "CommittedManifestStore",
    "DatabaseChangeCallback",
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
    "OrganizerStateFingerprint",
    "QueueSummary",
    "QueueUnavailableError",
    "RecoveryQueueRepository",
    "RegistrationClosedError",
    "RegistrationNotFoundError",
    "RelationalDatabase",
    "StoredRegistrationAuth",
    "TargetedWriteUnavailableError",
    "ThankYouAlreadySubmittedError",
    "UnsubscribeCallback",
    "build_database",
    "validate_plugin_settings",
]
