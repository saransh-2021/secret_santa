"""Application-scoped throttling and delivery for participant recovery mail."""

from fastapi import Request

from app.constants import RECOVERY_EMAIL_COOLDOWN_SECONDS, RECOVERY_IP_MAX_REQUESTS
from app.security.rate_limit import SlidingWindowRateLimiter, extract_client_ip
from app.services import mailer
from app.settings import AppSettings


class RecoveryMailer:
    """Bound public mail requests independently of organizer campaigns."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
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

    def allow_recipient(self, key: str) -> bool:
        """Reserve a cooldown slot before awaiting the relay, including failed attempts."""
        if self._recipients.is_limited(key):
            return False
        self._recipients.record_failure(key)
        return True

    async def send(self, message: mailer.PreparedEmail) -> None:
        """Require the relay to acknowledge one delivery."""
        sent = await mailer.dispatch_messages_via_google_script(
            [message],
            webhook_url=self.settings.google_script_webhook_url,
            webhook_secret=self.settings.google_script_secret.get_secret_value(),
        )
        if sent != 1:
            raise RuntimeError("Recovery delivery was not acknowledged.")
