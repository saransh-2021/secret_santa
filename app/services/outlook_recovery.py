"""Process participant requests on the organizer's machine only."""

import asyncio
import importlib
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass

from jinja2 import TemplateError

from app.constants import PIN_RECOVERY_TOKEN_BYTES, RecoveryKind
from app.models.domain import DrawManifest, EncryptedEntry
from app.repositories.base import BaseManifestRepository
from app.repositories.recovery_queue import RecoveryQueue
from app.services.mailer import PreparedEmail
from app.services.recovery import eligible_for_recovery, prepare_recovery_message
from app.settings import AppSettings


@dataclass
class DeliveryCounts:
    """A batch summary without participant details."""

    sent: int = 0
    failed: int = 0


class OutlookRecoveryWorker:
    """Share one bounded processing pass between manual and watched delivery."""

    def __init__(
        self,
        settings: AppSettings,
        send: Callable[[PreparedEmail], Awaitable[int]],
    ) -> None:
        self._settings = settings
        self._queue = RecoveryQueue(settings)
        self._send = send
        self._send_errors: tuple[type[Exception], ...] = (
            OSError,
            RuntimeError,
            TemplateError,
            ValueError,
        )
        with suppress(ImportError):
            self._send_errors += (importlib.import_module("pywintypes").com_error,)

    async def process(
        self, repository: BaseManifestRepository, *, retry_failed: bool = False
    ) -> DeliveryCounts:
        """Refresh the active draw on each pass before claiming its requests."""
        manifest = await repository.refresh_if_clean()
        if manifest is None:
            raise RuntimeError("No active draw for email requests.")
        jobs = await self._queue.pending(manifest, retry_failed=retry_failed)
        entries = {entry.giver_id: entry for entry in manifest.entries}
        counts = DeliveryCounts()
        for job in jobs:
            claim = await self._queue.claim(job, retry_failed=retry_failed)
            if claim is None:
                continue
            if await self._deliver(claim, manifest, entries.get(job.giver_id), job.kind):
                counts.sent += 1
            else:
                counts.failed += 1
        return counts

    async def _deliver(
        self,
        claim: str,
        manifest: DrawManifest,
        entry: EncryptedEntry | None,
        kind: RecoveryKind,
    ) -> bool:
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
