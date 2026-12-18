"""Application-scoped throttling and delivery for participant recovery mail."""

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from fastapi import Request
from jinja2 import TemplateError

from backend.constants import (
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PIN_RECOVERY_TOKEN_BYTES,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_FORGOT_PIN,
    EmailDeliveryMode,
    RecoveryKind,
)
from backend.database import RecoveryQueueRepository
from backend.email import (
    EmailConfigurationError,
    EmailPlugin,
    EmailTransportError,
    PartialDeliveryError,
    SeedBlocksMailError,
    resolve_portal_email_state,
)
from backend.models.domain import DrawManifest, EncryptedEntry
from backend.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from backend.services import mailer
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


class RecoveryDeliveryError(RuntimeError):
    """Mail preparation or relay failure without participant or provider details."""


@dataclass(frozen=True)
class _PendingPin:
    """A PIN recovery waiting to be used, tied to one draw and one giver until it expires."""

    manifest_hash: str
    giver_id: str
    expires_at: float


def eligible_for_recovery(entry: EncryptedEntry, kind: RecoveryKind) -> bool:
    """Do not open dispatch or create a PIN through a resend request."""
    if kind == RecoveryKind.DISPATCH:
        return entry.dispatch_request is not None
    return entry.pin_encrypted_blob is not None


def prepare_recovery_message(
    settings: AppSettings,
    manifest: DrawManifest,
    entry: EncryptedEntry,
    kind: RecoveryKind,
    *,
    token: str = "",
) -> mailer.PreparedEmail:
    """Use identical event details and registered recipients for both senders."""
    event = settings.for_draw(manifest)
    if kind == RecoveryKind.PIN:
        if not token:
            raise ValueError("Missing recovery token.")
        return mailer.prepare_pin_recovery_email(entry=entry, token=token, settings=event)
    receipt = entry.dispatch_request
    return mailer.prepare_dispatch_email(
        entry=entry,
        draw_id=manifest.draw_id,
        initial=True,
        settings=event,
        arrival_date_label=receipt.arrival_date_label if receipt else None,
    )


class RecoveryMailer:
    """Bound public mail requests independently of organizer campaigns."""

    def __init__(
        self,
        settings: AppSettings,
        queue: RecoveryQueueRepository | None,
        *,
        email: EmailPlugin | None = None,
    ) -> None:
        """Set up delivery, the queue, and bounded request limiters."""
        self.settings = settings
        self._email = email
        self._queue_repository = queue
        self._pending: dict[bytes, _PendingPin] = {}
        self._clients = SlidingWindowRateLimiter(
            max_attempts=settings.recovery_ip_max_requests,
            window_seconds=settings.recovery_email_cooldown_seconds,
        )
        self._recipients = SlidingWindowRateLimiter(
            max_attempts=1, window_seconds=settings.recovery_email_cooldown_seconds
        )

    @property
    def queue(self) -> RecoveryQueueRepository | None:
        """Select the active worker queue only when request-time state is ready."""
        state = resolve_portal_email_state(self.settings, injected=self._email)
        if (
            state.provider_ready
            and state.delivery_mode == EmailDeliveryMode.QUEUE
            and state.plugin is None
        ):
            return self._queue_repository
        return None

    @property
    def persistent_queue(self) -> RecoveryQueueRepository | None:
        """Return the worker queue for consuming links after a worker stops."""
        webhook_url = self.settings.google_script_webhook_url.strip()
        webhook_secret = self.settings.google_script_secret.get_secret_value().strip()
        if not webhook_url and not webhook_secret and self.settings.email_worker_plugin is not None:
            return self._queue_repository
        return None

    @property
    def enabled(self) -> bool:
        """Keep manual contact available when no delivery method is configured."""
        return (
            self.queue is not None
            or resolve_portal_email_state(self.settings, injected=self._email).provider_ready
        )

    @property
    def relay_enabled(self) -> bool:
        """Report whether request-time portal state provides immediate delivery."""
        state = resolve_portal_email_state(self.settings, injected=self._email)
        return state.provider_ready and state.plugin is not None

    def allow_client(self, request: Request) -> bool:
        """Reserve one request before doing any mail or participant lookup work."""
        self._clients.configure(
            max_attempts=self.settings.recovery_ip_max_requests,
            window_seconds=self.settings.recovery_email_cooldown_seconds,
        )
        key = extract_client_ip(request, trust_proxy_headers=self.settings.trust_proxy_headers)
        return self._reserve(self._clients, key)

    @staticmethod
    def _reserve(limiter: SlidingWindowRateLimiter, key: str) -> bool:
        """Reserve a cooldown slot before awaiting the relay, including failed attempts."""
        if limiter.is_limited(key):
            return False
        limiter.record_failure(key)
        return True

    async def _deliver(self, prepare: Callable[[], mailer.PreparedEmail]) -> None:
        """Render off-loop and expose only a safe failure category to caller logs."""
        try:
            message = await asyncio.to_thread(prepare)
        except (TemplateError, ValueError, OSError) as exc:
            raise RecoveryDeliveryError(f"Email rendering failed ({type(exc).__name__}).") from None
        state = resolve_portal_email_state(self.settings, injected=self._email)
        if not state.provider_ready or state.plugin is None:
            raise RecoveryDeliveryError("No email provider is ready.")
        try:
            sent = await state.plugin.send_messages([message])
        except (
            EmailConfigurationError,
            EmailTransportError,
            PartialDeliveryError,
            SeedBlocksMailError,
        ) as exc:
            raise RecoveryDeliveryError(f"Email relay failed ({type(exc).__name__}).") from None
        if sent != 1:
            raise RecoveryDeliveryError("Recovery delivery was not acknowledged.")

    async def resend_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> bool:
        """Send fresh choices to the original participant, returning False during cooldown."""
        self._recipients.configure(
            max_attempts=1,
            window_seconds=self.settings.recovery_email_cooldown_seconds,
        )
        if not self._reserve(self._recipients, f"{ROUTE_DISPATCH_EMAIL}:{entry.giver_id}"):
            return False
        if self.queue is not None:
            return await self.queue.enqueue(manifest, entry.giver_id, RecoveryKind.DISPATCH)
        await self._deliver(
            lambda: prepare_recovery_message(self.settings, manifest, entry, RecoveryKind.DISPATCH)
        )
        return True

    async def request_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> None:
        """Keep background resend failures private, as with PIN requests."""
        try:
            await self.resend_dispatch(manifest, entry)
        except RecoveryDeliveryError:
            logger.exception("Dispatch recovery failed for giver_id=%s", entry.giver_id)

    async def request_pin(self, manifest: DrawManifest, entry: EncryptedEntry) -> None:
        """Store only the token digest and remove it if delivery fails or is cancelled."""
        self._recipients.configure(
            max_attempts=1,
            window_seconds=self.settings.recovery_email_cooldown_seconds,
        )
        if not self._reserve(self._recipients, f"{ROUTE_FORGOT_PIN}:{entry.giver_id}"):
            return
        now = monotonic()
        if len(self._pending) >= MAX_PARTICIPANTS:
            self._pending = {
                key: item for key, item in self._pending.items() if item.expires_at > now
            }
        if len(self._pending) >= MAX_PARTICIPANTS:
            logger.info("PIN recovery capacity reached")
            return
        token = secrets.token_urlsafe(PIN_RECOVERY_TOKEN_BYTES)
        digest = hashlib.sha256(token.encode()).digest()
        self._pending[digest] = _PendingPin(
            manifest.recovery_scope, entry.giver_id, now + self.settings.pin_recovery_seconds
        )
        delivered = False
        try:
            await self._deliver(
                lambda: prepare_recovery_message(
                    self.settings, manifest, entry, RecoveryKind.PIN, token=token
                )
            )
            delivered = True
        except RecoveryDeliveryError:
            logger.exception("PIN recovery delivery failed for giver_id=%s", entry.giver_id)
        finally:
            if not delivered:
                self._pending.pop(digest, None)

    async def consume_pin(self, token: str, manifest: DrawManifest) -> EncryptedEntry | None:
        """Resolve one-time recovery links from the transport that issued them."""
        persistent_queue = self.persistent_queue
        if persistent_queue is None:
            return self.redeem_pin(token, manifest)
        if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH:
            return None
        giver_id = await persistent_queue.consume(manifest, token)
        return next((entry for entry in manifest.entries if entry.giver_id == giver_id), None)

    def redeem_pin(self, token: str, manifest: DrawManifest) -> EncryptedEntry | None:
        """Consume a single active-draw reference before any asynchronous PIN lookup."""
        if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH:
            return None
        item = self._pending.pop(hashlib.sha256(token.encode()).digest(), None)
        if (
            not item
            or item.expires_at <= monotonic()
            or item.manifest_hash != manifest.recovery_scope
        ):
            return None
        return next((entry for entry in manifest.entries if entry.giver_id == item.giver_id), None)
