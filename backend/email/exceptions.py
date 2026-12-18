"""Safe domain errors raised by email transport plugins."""


class EmailConfigurationError(RuntimeError):
    """Raised when the selected email transport is not correctly configured."""


class EmailTransportError(RuntimeError):
    """Raised when a transport cannot confirm delivery of a message batch."""


class PartialDeliveryError(RuntimeError):
    """Describe a batch whose delivery was confirmed for only some recipients."""

    def __init__(self, total: int, failed_indexes: list[int] | frozenset[int]) -> None:
        """Store immutable sent and failed counts and indexes."""
        self.failed_indexes = frozenset(failed_indexes)
        self.failed = self.failed_indexes
        self.sent = total - len(self.failed_indexes)
        super().__init__(f"Campaign results: sent={self.sent}, failed={len(self.failed_indexes)}.")


class SeedBlocksMailError(RuntimeError):
    """Raised when a deterministic test seed blocks a real email send."""
