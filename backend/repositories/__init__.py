"""Persistence repositories for Secret Santa DrawManifest storage."""

from __future__ import annotations

from backend.repositories.base import BaseManifestRepository
from backend.repositories.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
    is_retryable_http_status,
)
from backend.repositories.factory import build_manifest_repository
from backend.repositories.mutations import validate_update_preserves_immutability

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
