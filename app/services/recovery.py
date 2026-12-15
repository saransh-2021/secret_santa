"""Application-scoped throttling and delivery for participant recovery mail."""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from time import monotonic

from fastapi import Request

from app.constants import (
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PIN_RECOVERY_MINUTES,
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
        if self._clients.is_limited(key):
            return False
        self._clients.record_failure(key)
        return True

    def _allow_recipient(self, key: str) -> bool:
        """Reserve a cooldown slot before awaiting the relay, including failed attempts."""
        if self._recipients.is_limited(key):
            return False
        self._recipients.record_failure(key)
        return True

    async def _send(self, message: mailer.PreparedEmail) -> None:
        """Require the relay to acknowledge one delivery."""
        sent = await mailer.dispatch_messages_via_google_script(
            [message],
            webhook_url=self.settings.google_script_webhook_url,
            webhook_secret=self.settings.google_script_secret.get_secret_value(),
        )
        if sent != 1:
            raise RuntimeError("Recovery delivery was not acknowledged.")

    async def resend_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> bool:
        """Send fresh choices to the original participant, returning False during cooldown."""
        if not self._allow_recipient(f"{ROUTE_DISPATCH_EMAIL}:{entry.giver_id}"):
            return False
        message = mailer.prepare_dispatch_email(
            entry=entry, draw_id=manifest.draw_id, initial=True, settings=self.settings
        )
        await self._send(message)
        return True

    async def request_pin(self, manifest: DrawManifest, entry: EncryptedEntry) -> None:
        """Queue a one-use reference without keeping a plaintext credential in memory."""
        if not self._allow_recipient(f"{ROUTE_FORGOT_PIN}:{entry.giver_id}"):
            return
        now = monotonic()
        self._pending = {key: item for key, item in self._pending.items() if item.expires_at > now}
        if len(self._pending) >= MAX_PARTICIPANTS:
            logger.info("PIN recovery capacity reached")
            return
        token = secrets.token_urlsafe(PIN_RECOVERY_TOKEN_BYTES)
        digest = hashlib.sha256(token.encode()).digest()
        self._pending[digest] = _PendingPin(
            manifest.manifest_hash, entry.giver_id, now + PIN_RECOVERY_MINUTES * 60
        )
        delivered = False
        try:
            message = mailer.prepare_pin_recovery_email(
                entry=entry, token=token, settings=self.settings
            )
            await self._send(message)
            delivered = True
        except (RuntimeError, ValueError):
            logger.info("PIN recovery mail could not be delivered")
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
