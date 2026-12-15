"""Storage and immutability exception hierarchy with retryability classification."""

from __future__ import annotations

from http import HTTPStatus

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


class ManifestStorageError(RuntimeError):
    """Raised when reading or writing the underlying manifest store fails."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        self.retryable = retryable
        super().__init__(message)


class ManifestNotFoundError(ManifestStorageError):
    """Raised when no active DrawManifest exists in storage."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ManifestOverwriteError(ManifestStorageError):
    """Raised when attempting to overwrite an active DrawManifest without force flag."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ManifestImmutabilityError(ManifestStorageError):
    """Raised when any immutable pairing or cryptographic field is altered or invalid."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class RegistrationClosedError(ManifestStorageError):
    """Raised when attempting to submit a participant registration while signups are closed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)
