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

from app.constants import (
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PIN_RECOVERY_MAX_AGE_SECONDS,
    PIN_RECOVERY_TOKEN_BYTES,
    RECOVERY_EMAIL_COOLDOWN_SECONDS,
    RECOVERY_IP_MAX_REQUESTS,
    ROUTE_DISPATCH_EMAIL,
    ROUTE_FORGOT_PIN,
)
from app.models.domain import DrawManifest, EncryptedEntry
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.services import mailer
from app.settings import AppSettings

logger = logging.getLogger(__name__)


class RecoveryDeliveryError(RuntimeError):
    """Mail preparation or relay failure without participant or provider details."""


@dataclass(frozen=True)
class _PendingPin:
    manifest_hash: str
    giver_id: str
    expires_at: float


class RecoveryMailer:
    """Bound public mail requests independently of organizer campaigns."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._pending: dict[bytes, _PendingPin] = {}
        self._clients = SlidingWindowRateLimiter(
            max_attempts=RECOVERY_IP_MAX_REQUESTS, window_seconds=RECOVERY_EMAIL_COOLDOWN_SECONDS
        )
        self._recipients = SlidingWindowRateLimiter(
            max_attempts=1, window_seconds=RECOVERY_EMAIL_COOLDOWN_SECONDS
        )

    @property
    def enabled(self) -> bool:
        """Only offer self-service delivery when the hosted relay is configured."""
        return bool(
            self.settings.google_script_webhook_url.strip()
            and self.settings.google_script_secret.get_secret_value().strip()
        )

    def allow_client(self, request: Request) -> bool:
        """Reserve one request before doing any mail or participant lookup work."""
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
        try:
            sent = await mailer.dispatch_messages_via_google_script(
                [message],
                webhook_url=self.settings.google_script_webhook_url,
                webhook_secret=self.settings.google_script_secret.get_secret_value(),
            )
        except RuntimeError as exc:
            raise RecoveryDeliveryError(f"Email relay failed ({type(exc).__name__}).") from None
        if sent != 1:
            raise RecoveryDeliveryError("Recovery delivery was not acknowledged.")

    async def resend_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> bool:
        """Send fresh choices to the original participant, returning False during cooldown."""
        if not self._reserve(self._recipients, f"{ROUTE_DISPATCH_EMAIL}:{entry.giver_id}"):
            return False
        receipt = entry.dispatch_request
        await self._deliver(
            lambda: mailer.prepare_dispatch_email(
                entry=entry,
                draw_id=manifest.draw_id,
                initial=True,
                settings=self.settings,
                arrival_date_label=receipt.arrival_date_label if receipt else None,
            )
        )
        return True

    async def request_pin(self, manifest: DrawManifest, entry: EncryptedEntry) -> None:
        """Store only the token digest and remove it if delivery fails or is cancelled."""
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
            manifest.manifest_hash, entry.giver_id, now + PIN_RECOVERY_MAX_AGE_SECONDS
        )
        delivered = False
        try:
            await self._deliver(
                lambda: mailer.prepare_pin_recovery_email(
                    entry=entry, token=token, settings=self.settings
                )
            )
            delivered = True
        except RecoveryDeliveryError:
            logger.exception("PIN recovery delivery failed for giver_id=%s", entry.giver_id)
        finally:
            if not delivered:
                self._pending.pop(digest, None)

    def redeem_pin(self, token: str, manifest: DrawManifest) -> EncryptedEntry | None:
        """Consume a single active-draw reference before any asynchronous PIN lookup."""
        if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH:
            return None
        item = self._pending.pop(hashlib.sha256(token.encode()).digest(), None)
        if (
            not item
            or item.expires_at <= monotonic()
            or item.manifest_hash != manifest.manifest_hash
        ):
            return None
        return next((entry for entry in manifest.entries if entry.giver_id == item.giver_id), None)
