"""Persistence repositories for Secret Santa DrawManifest storage."""

from __future__ import annotations

from app.repositories.base import BaseManifestRepository
from app.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    is_retryable_http_status,
)
from app.repositories.factory import build_manifest_repository
from app.repositories.mutations import validate_update_preserves_immutability

__all__ = [
    "BaseManifestRepository",
    "ManifestImmutabilityError",
    "ManifestNotFoundError",
    "ManifestOverwriteError",
    "ManifestStorageError",
    "RegistrationClosedError",
    "build_manifest_repository",
    "is_retryable_http_status",
    "validate_update_preserves_immutability",
]
