"""Process participant requests on the organizer's machine only."""

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from jinja2 import TemplateError

from backend.constants import PIN_RECOVERY_TOKEN_BYTES, RecoveryKind, RecoveryState
from backend.database import ManifestRepository, RecoveryQueueRepository
from backend.email import EmailConfigurationError, EmailTransportError, PartialDeliveryError
from backend.models.domain import DrawManifest, EncryptedEntry
from backend.services.mailer import PreparedEmail
from backend.services.progress import report
from backend.services.recovery import eligible_for_recovery, prepare_recovery_message
from backend.settings import AppSettings


@dataclass
class DeliveryCounts:
    """A batch summary without participant details."""

    sent: int = 0
    failed: int = 0
    pending: int = 0
    awaiting_retry: int = 0


class OutlookRecoveryWorker:
    """Share one bounded processing pass between manual and watched delivery."""

    def __init__(
        self,
        settings: AppSettings,
        queue: RecoveryQueueRepository,
        send: Callable[[PreparedEmail], Awaitable[int]],
    ) -> None:
        """Store the settings, queue and send function, and the errors that mean a failed send."""
        self._settings = settings
        self._queue = queue
        self._send = send
        self._send_errors: tuple[type[Exception], ...] = (
            EmailConfigurationError,
            EmailTransportError,
            PartialDeliveryError,
            TemplateError,
        )

    async def process(
        self, repository: ManifestRepository, *, retry_failed: bool = False
    ) -> DeliveryCounts:
        """Refresh the active draw on each pass before claiming its requests."""
        report("Checking recovery queue")
        manifest = await repository.refresh_if_clean()
        if manifest is None:
            raise RuntimeError("No active draw for email requests.")
        await self._queue.check_in(manifest)
        jobs = await self._queue.pending(manifest, retry_failed=retry_failed)
        entries = {entry.giver_id: entry for entry in manifest.entries}
        counts = DeliveryCounts()
        for index, job in enumerate(jobs):
            report("Processing requests", index, len(jobs))
            if not isinstance(job.kind, RecoveryKind):
                continue
            claim = await self._queue.claim(job, retry_failed=retry_failed)
            if claim is None:
                continue
            if await self._deliver(claim, manifest, entries.get(job.giver_id), job.kind):
                counts.sent += 1
            else:
                counts.failed += 1
        report("Processing requests", len(jobs), len(jobs))
        summary = await self._queue.summary(manifest)
        counts.pending = summary.total(RecoveryState.PENDING)
        counts.awaiting_retry = summary.total(RecoveryState.FAILED)
        return counts

    async def _deliver(
        self,
        claim: str,
        manifest: DrawManifest,
        entry: EncryptedEntry | None,
        kind: RecoveryKind,
    ) -> bool:
        """Send one claimed request and always release the claim, returning True if sent."""
        token = ""
        pin_until = 0
        sent = False
        try:
            if entry is None or not eligible_for_recovery(entry, kind):
                return False
            if kind == RecoveryKind.PIN:
                token = secrets.token_urlsafe(PIN_RECOVERY_TOKEN_BYTES)
                pin_until = int(time.time() + self._settings.pin_recovery_seconds)
            message = await asyncio.to_thread(
                prepare_recovery_message, self._settings, manifest, entry, kind, token=token
            )
            sent = await self._send(message) == 1
            return sent
        except self._send_errors:
            return False
        finally:
            await self._queue.finish(claim, sent=sent, token=token, pin_until=pin_until)
