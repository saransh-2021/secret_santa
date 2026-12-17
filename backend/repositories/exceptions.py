"""Gist HTTP retry classification; storage errors live in backend.database.exceptions."""

from __future__ import annotations

from http import HTTPStatus

from backend.database.exceptions import (
    ManifestImmutabilityError,
    ManifestNotFoundError,
    ManifestOverwriteError,
    ManifestStorageError,
    RegistrationClosedError,
)

__all__ = [
    "ManifestImmutabilityError",
    "ManifestNotFoundError",
    "ManifestOverwriteError",
    "ManifestStorageError",
    "RegistrationClosedError",
    "is_retryable_http_status",
]

_RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset(
    {
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.TOO_MANY_REQUESTS,
    }
)


def is_retryable_http_status(status_code: int) -> bool:
    """Return True only for transient HTTP status codes safe to retry with backoff."""
    return (
        status_code in _RETRYABLE_HTTP_STATUSES or status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
    )
