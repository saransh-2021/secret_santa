"""Application-scoped throttling and delivery for participant recovery mail."""

import asyncio
import hashlib
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import cast

from fastapi import Request
from jinja2 import TemplateError

from backend.constants import (
    CHECK_IN_RECOVERY_KIND_BY_SCOPE,
    CHECK_IN_SPECS,
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PIN_RECOVERY_TOKEN_BYTES,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_FORGOT_PIN,
    CheckInPurpose,
    CheckInScope,
    RecoveryKind,
)
from backend.database import RecoveryQueueRepository
from backend.models.domain import CheckInRequest, DrawManifest, EncryptedEntry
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


def check_in_purpose_for_recovery(kind: RecoveryKind) -> CheckInPurpose | None:
    """Return the check-in purpose owned by one recovery queue kind."""
    for purpose, spec in CHECK_IN_SPECS.items():
        if spec.recovery_kind == kind:
            return purpose
    return None


def open_check_in_purposes(entry: EncryptedEntry) -> tuple[CheckInPurpose, ...]:
    """Return requested check-ins whose current answer is not a confirmed true."""
    return tuple(
        purpose
        for purpose, spec in CHECK_IN_SPECS.items()
        if getattr(entry, spec.request_attr) is not None
        and getattr(entry, spec.status_attr) is not True
    )


def open_check_in_recovery_kind(entry: EncryptedEntry) -> RecoveryKind | None:
    """Choose one direct mail or one combined mail from the participant's open updates."""
    purposes = open_check_in_purposes(entry)
    if not purposes:
        return None
    if len(purposes) == 1:
        return CHECK_IN_SPECS[purposes[0]].recovery_kind
    return RecoveryKind.CHECK_IN


def combined_check_in_purposes(
    entry: EncryptedEntry, kind: RecoveryKind
) -> tuple[CheckInPurpose, ...]:
    """Resolve the unresolved purposes represented by a combined queue request."""
    if kind == RecoveryKind.CHECK_IN:
        return open_check_in_purposes(entry)
    scope = next(
        (
            scope
            for scope, recovery_kind in CHECK_IN_RECOVERY_KIND_BY_SCOPE.items()
            if recovery_kind == kind
        ),
        None,
    )
    if scope is None or scope == CheckInScope.OPEN:
        return ()
    purpose = CheckInPurpose(scope.value)
    return (purpose,) if purpose in open_check_in_purposes(entry) else ()


def combined_check_in_recovery_kind(
    purposes: tuple[CheckInPurpose, ...],
) -> RecoveryKind:
    """Return the narrowest combined recovery kind for the signed purposes."""
    unique_purposes = tuple(dict.fromkeys(purposes))
    if not unique_purposes:
        raise ValueError("At least one check-in purpose is required.")
    if len(unique_purposes) == 1:
        return CHECK_IN_RECOVERY_KIND_BY_SCOPE[CheckInScope(unique_purposes[0].value)]
    return RecoveryKind.CHECK_IN


def eligible_for_recovery(entry: EncryptedEntry, kind: RecoveryKind) -> bool:
    """Do not open a check-in panel or create a PIN through a resend request."""
    if kind in CHECK_IN_RECOVERY_KIND_BY_SCOPE.values():
        return bool(combined_check_in_purposes(entry, kind))
    purpose = check_in_purpose_for_recovery(kind)
    if purpose is not None:
        spec = CHECK_IN_SPECS[purpose]
        return (
            getattr(entry, spec.request_attr) is not None
            and getattr(entry, spec.status_attr) is not True
        )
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
    if kind in CHECK_IN_RECOVERY_KIND_BY_SCOPE.values():
        purposes = combined_check_in_purposes(entry, kind)
        if not purposes:
            raise ValueError("No unresolved check-ins are open for this participant.")
        if len(purposes) > 1:
            return mailer.prepare_check_in_update_email(
                entry=entry,
                draw_id=manifest.draw_id,
                settings=event,
                purposes=purposes,
            )
        kind = CHECK_IN_SPECS[purposes[0]].recovery_kind
    purpose = check_in_purpose_for_recovery(kind)
    if purpose is None:
        raise ValueError(f"Unsupported recovery kind: '{kind}'.")
    spec = CHECK_IN_SPECS[purpose]
    receipt = cast(CheckInRequest | None, getattr(entry, spec.request_attr))
    return mailer.prepare_check_in_email(
        entry=entry,
        draw_id=manifest.draw_id,
        initial=True,
        settings=event,
        arrival_date_label=receipt.arrival_date_label if receipt else None,
        purpose=purpose,
    )


class RecoveryMailer:
    """Bound public mail requests independently of organizer campaigns."""

    def __init__(self, settings: AppSettings, queue: RecoveryQueueRepository | None) -> None:
        """Set up the queue, pending PIN store and per-client and per-recipient limiters."""
        self.settings = settings
        self.queue = queue if settings.outlook_recovery_enabled and not self.relay_enabled else None
        self._pending: dict[bytes, _PendingPin] = {}
        self._clients = SlidingWindowRateLimiter(
            max_attempts=settings.recovery_ip_max_requests,
            window_seconds=settings.recovery_email_cooldown_seconds,
        )
        self._recipients = SlidingWindowRateLimiter(
            max_attempts=1, window_seconds=settings.recovery_email_cooldown_seconds
        )

    @property
    def enabled(self) -> bool:
        """Keep manual contact available when no delivery method is configured."""
        return self.queue is not None or self.relay_enabled

    @property
    def relay_enabled(self) -> bool:
        """Prefer immediate delivery when the hosted relay is configured."""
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
            mailer.ensure_mail_allowed(self.settings)
            sent = await mailer.dispatch_messages_via_google_script(
                [message],
                webhook_url=self.settings.google_script_webhook_url,
                webhook_secret=self.settings.google_script_secret.get_secret_value(),
            )
        except RuntimeError as exc:
            raise RecoveryDeliveryError(f"Email relay failed ({type(exc).__name__}).") from None
        if sent != 1:
            raise RecoveryDeliveryError("Recovery delivery was not acknowledged.")

    async def resend_check_in(
        self,
        manifest: DrawManifest,
        entry: EncryptedEntry,
        purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
    ) -> bool:
        """Send fresh purpose-specific choices, returning False during cooldown."""
        spec = CHECK_IN_SPECS[purpose]
        if not self._reserve(self._recipients, f"{spec.email_route}:{entry.giver_id}"):
            return False
        if self.queue is not None:
            return await self.queue.enqueue(manifest, entry.giver_id, spec.recovery_kind)
        await self._deliver(
            lambda: prepare_recovery_message(self.settings, manifest, entry, spec.recovery_kind)
        )
        return True

    async def resend_check_in_updates(
        self,
        manifest: DrawManifest,
        entry: EncryptedEntry,
        kind: RecoveryKind = RecoveryKind.CHECK_IN,
    ) -> bool:
        """Send one combined email for the selected unresolved check-in scope."""
        if not self._reserve(self._recipients, f"{ROUTE_CHECK_IN_EMAIL}:{entry.giver_id}"):
            return False
        if self.queue is not None:
            return await self.queue.enqueue(manifest, entry.giver_id, kind)
        await self._deliver(lambda: prepare_recovery_message(self.settings, manifest, entry, kind))
        return True

    async def request_check_in_updates(
        self,
        manifest: DrawManifest,
        entry: EncryptedEntry,
        kind: RecoveryKind = RecoveryKind.CHECK_IN,
    ) -> None:
        """Keep a background combined resend failure private."""
        try:
            await self.resend_check_in_updates(manifest, entry, kind)
        except RecoveryDeliveryError:
            logger.exception("Combined check-in recovery failed for giver_id=%s", entry.giver_id)

    async def resend_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> bool:
        """Send fresh dispatch choices, returning False during cooldown."""
        return await self.resend_check_in(manifest, entry, CheckInPurpose.DISPATCH)

    async def request_check_in(
        self,
        manifest: DrawManifest,
        entry: EncryptedEntry,
        purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
    ) -> None:
        """Keep a background check-in resend failure private."""
        try:
            await self.resend_check_in(manifest, entry, purpose)
        except RecoveryDeliveryError:
            logger.exception("Check-in recovery failed for giver_id=%s", entry.giver_id)

    async def request_dispatch(self, manifest: DrawManifest, entry: EncryptedEntry) -> None:
        """Keep background dispatch resend failures private."""
        await self.request_check_in(manifest, entry, CheckInPurpose.DISPATCH)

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
        """Resolve a one-time reference in the active delivery method's store."""
        if self.queue is None:
            return self.redeem_pin(token, manifest)
        if not token or len(token) > MAX_SIGNED_TOKEN_LENGTH:
            return None
        giver_id = await self.queue.consume(manifest, token)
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
