"""Storage, configuration and queue errors shared by every database plugin."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

ErrorTypes = tuple[type[BaseException], ...]


class DatabaseConfigurationError(RuntimeError):
    """The deployment has no usable database plugin configured; startup must stop."""


class ManifestStorageError(RuntimeError):
    """Raised when reading or writing the underlying manifest store fails."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        """Keep the message and whether the caller may retry the operation."""
        self.retryable = retryable
        super().__init__(message)


class ManifestNotFoundError(ManifestStorageError):
    """Raised when no active DrawManifest exists in storage."""

    def __init__(self, message: str) -> None:
        """Create a non-retryable error with this message."""
        super().__init__(message, retryable=False)


class TargetedWriteUnavailableError(ManifestStorageError):
    """The focused target row is unavailable for a required write."""


class ManifestOverwriteError(ManifestStorageError):
    """Raised when attempting to overwrite an active DrawManifest without force flag."""

    def __init__(self, message: str) -> None:
        """Create a non-retryable error with this message."""
        super().__init__(message, retryable=False)


class ManifestImmutabilityError(ManifestStorageError):
    """Raised when any immutable pairing or cryptographic field is altered or invalid."""

    def __init__(self, message: str) -> None:
        """Create a non-retryable error with this message."""
        super().__init__(message, retryable=False)


class ThankYouAlreadySubmittedError(ManifestStorageError):
    """Raised when an existing thank-you submission locks receipt status at Yes."""

    def __init__(self, message: str = "A submitted thank-you locks gift receipt at Yes.") -> None:
        """Create a non-retryable error with this message."""
        super().__init__(message, retryable=False)


class RegistrationClosedError(ManifestStorageError):
    """Raised when attempting to submit a participant registration while signups are closed."""

    def __init__(self, message: str) -> None:
        """Create a non-retryable error with this message."""
        super().__init__(message, retryable=False)


class RegistrationNotFoundError(ManifestStorageError):
    """Raised when the requested participant signup is absent from the store."""

    def __init__(self, message: str) -> None:
        """Create a non-retryable missing-registration error with this message."""
        super().__init__(message, retryable=False)


class QueueUnavailableError(RuntimeError):
    """Queue storage could not confirm the requested operation."""


class CampaignConflictError(QueueUnavailableError):
    """A campaign is already pending or actively sending."""


CLAIM_LOST_MESSAGE = "Email request ownership changed."


@asynccontextmanager
async def translate_storage_errors(
    database: str, *, transient: ErrorTypes, permanent: ErrorTypes, duplicate: ErrorTypes
) -> AsyncGenerator[None, None]:
    """Turn driver errors into storage errors without leaking driver messages."""
    try:
        yield
    except duplicate:
        raise ManifestOverwriteError("Active DrawManifest already exists.") from None
    except transient as exc:
        retryable = not isinstance(exc, permanent)
        msg = f"{database} storage failed ({type(exc).__name__})."
        raise ManifestStorageError(msg, retryable=retryable) from None


@asynccontextmanager
async def translate_queue_errors(transient: ErrorTypes) -> AsyncGenerator[None, None]:
    """Turn driver errors into queue errors without leaking driver messages."""
    try:
        yield
    except transient as exc:
        raise QueueUnavailableError(f"Email queue unavailable ({type(exc).__name__}).") from None
