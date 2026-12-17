"""Storage, configuration and queue errors shared by every database plugin."""

from __future__ import annotations


class DatabaseConfigurationError(RuntimeError):
    """The deployment has no usable database plugin configured; startup must stop."""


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


class QueueUnavailableError(RuntimeError):
    """Queue storage could not confirm the requested operation."""
