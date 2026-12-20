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
    CHECK_IN_RECOVERY_KIND_BY_PURPOSE,
    CHECK_IN_RECOVERY_KINDS,
    CHECK_IN_SPECS,
    MAX_PARTICIPANTS,
    MAX_SIGNED_TOKEN_LENGTH,
    PIN_RECOVERY_TOKEN_BYTES,
    ROUTE_CHECK_IN_EMAIL,
    ROUTE_FORGOT_PIN,
    CheckInPurpose,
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


def check_in_purposes_for_recovery(
    entry: EncryptedEntry, kind: RecoveryKind
) -> tuple[CheckInPurpose, ...]:
    """Resolve unresolved purposes for a direct or combined recovery kind."""
    if kind == RecoveryKind.CHECK_IN:
        return open_check_in_purposes(entry)
    purpose = next(
        (
            purpose
            for purpose, recovery_kind in CHECK_IN_RECOVERY_KIND_BY_PURPOSE.items()
            if recovery_kind == kind
        ),
        None,
    )
    if purpose is None:
        return ()
    return (purpose,) if purpose in open_check_in_purposes(entry) else ()


def check_in_recovery_kind_for_purposes(
    purposes: tuple[CheckInPurpose, ...],
) -> RecoveryKind:
    """Return the narrowest recovery kind for the signed check-in purposes."""
    unique_purposes = tuple(dict.fromkeys(purposes))
    if not unique_purposes:
        raise ValueError("At least one check-in purpose is required.")
    if len(unique_purposes) == 1:
        return CHECK_IN_RECOVERY_KIND_BY_PURPOSE[unique_purposes[0]]
    return RecoveryKind.CHECK_IN


def eligible_for_recovery(entry: EncryptedEntry, kind: RecoveryKind) -> bool:
    """Do not open a check-in panel or create a PIN through a resend request."""
    if kind == RecoveryKind.THANK_YOU:
        return entry.received is True
    if kind in CHECK_IN_RECOVERY_KINDS:
        return bool(check_in_purposes_for_recovery(entry, kind))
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
    if kind in CHECK_IN_RECOVERY_KINDS:
        purposes = check_in_purposes_for_recovery(entry, kind)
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
        """Return durable token state unless an injected immediate transport is active."""
        if self._email is not None:
            return None
        return self._queue_repository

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

    async def resend_check_in(
        self,
        manifest: DrawManifest,
        entry: EncryptedEntry,
        purpose: CheckInPurpose = CheckInPurpose.DISPATCH,
    ) -> bool:
        """Send fresh purpose-specific choices, returning False during cooldown."""
        spec = CHECK_IN_SPECS[purpose]
        self._recipients.configure(
            max_attempts=1,
            window_seconds=self.settings.recovery_email_cooldown_seconds,
        )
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
        """Send the server-selected direct or combined check-in email."""
        self._recipients.configure(
            max_attempts=1,
            window_seconds=self.settings.recovery_email_cooldown_seconds,
        )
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
        """Keep a background direct or combined resend failure private."""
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
