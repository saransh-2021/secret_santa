"""Contracts between the application and whichever database plugin is active."""

from __future__ import annotations

import abc
import hashlib
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from backend.constants import (
    MAX_PARTICIPANTS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    CheckInPurpose,
    DatabaseChangeDomain,
    DatabasePluginName,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    RecoveryKind,
    RecoveryState,
)
from backend.database.exceptions import TargetedWriteUnavailableError
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedEntry,
    EncryptedThankYouRecord,
    EnvironmentSettings,
    OrganizerUser,
    ParticipantInput,
    ThankYouSubmissionResult,
    canonical_storage_datetime,
)

if TYPE_CHECKING:
    from backend.settings import AppSettings


@dataclass(frozen=True)
class QueueSummary:
    """Current request states, not cumulative delivery totals."""

    counts: dict[RecoveryKind, dict[RecoveryState, int]]
    oldest_pending: timedelta | None
    checked_at: str | None
    review_jobs: tuple[EmailRequest, ...] = ()

    def total(self, state: RecoveryState) -> int:
        """Return the backlog across both request types."""
        return sum(row[state] for row in self.counts.values())

    @classmethod
    def from_rows(
        cls, rows: Iterable[tuple[str, str, int, int]], *, now: int, checked_at: int | None
    ) -> QueueSummary:
        """Build from (kind, effective state, count, oldest ready_at) rows."""
        counts = {kind: dict.fromkeys(RecoveryState, 0) for kind in RecoveryKind}
        oldest: int | None = None
        for kind, state, count, first in rows:
            counts[RecoveryKind(kind)][RecoveryState(state)] += count
            if state == RecoveryState.PENDING:
                oldest = first if oldest is None else min(oldest, first)
        return cls(
            counts,
            timedelta(seconds=max(0, now - oldest)) if oldest is not None else None,
            datetime.fromtimestamp(checked_at, UTC).isoformat() if checked_at is not None else None,
        )


type EmailJobKind = RecoveryKind | EmailCampaignKind
type DatabaseChangeCallback = Callable[[DatabaseChangeDomain], None]
type UnsubscribeCallback = Callable[[], None]


class _ChangeBroadcasterMixin:
    """In-process post-commit notification registry shared by stores and queues."""

    _change_listeners: set[DatabaseChangeCallback]

    def add_change_listener(self, callback: DatabaseChangeCallback) -> UnsubscribeCallback:
        """Register a synchronous post-commit listener and return its disposer."""
        listeners = getattr(self, "_change_listeners", None)
        if listeners is None:
            listeners = set()
            self._change_listeners = listeners
        listeners.add(callback)

        def _unsubscribe() -> None:
            """Remove the registered listener when the subscription closes."""
            listeners.discard(callback)

        return _unsubscribe

    def _notify_change(self, domain: DatabaseChangeDomain) -> None:
        """Notify registered in-process listeners after a durable write commits."""
        listeners = getattr(self, "_change_listeners", None)
        if not listeners:
            return
        for callback in tuple(listeners):
            callback(domain)


@dataclass(frozen=True)
class EmailRequest:
    """A pending intent identified without storing a mailbox, PIN or link."""

    scope: str
    giver_id: str
    kind: EmailJobKind
    draw_id: str | None = None
    arrival_date_label: str = ""
    include_revealed: bool = False


def pin_digest(token: str) -> str:
    """Digest stored in place of a one-time link token."""
    return hashlib.sha256(token.encode()).hexdigest()


def utc_now_milliseconds() -> datetime:
    """Return UTC now rounded to the precision persisted by domain timestamp models."""
    now = datetime.now(UTC)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def next_organizer_user_timestamp(previous: datetime) -> datetime:
    """Return a monotonic millisecond timestamp for an organizer-user update."""
    canonical_previous = canonical_storage_datetime(previous)
    return max(
        utc_now_milliseconds(),
        canonical_previous + timedelta(milliseconds=1),
    )


class OrganizerUserRepository(_ChangeBroadcasterMixin, abc.ABC):
    """Durable authenticated organizer-user operations with optimistic concurrency."""

    @abc.abstractmethod
    async def list_users(self) -> list[OrganizerUser]:
        """Return all organizer users ordered by creation time and username."""

    @abc.abstractmethod
    async def get_by_id(self, user_id: str) -> OrganizerUser | None:
        """Return one organizer user by identifier, if present."""

    @abc.abstractmethod
    async def get_by_username(self, username: str) -> OrganizerUser | None:
        """Return one organizer user by canonical username, if present."""

    @abc.abstractmethod
    async def create_user(self, user: OrganizerUser) -> OrganizerUser:
        """Create one organizer user while enforcing identity uniqueness."""

    @abc.abstractmethod
    async def update_user(
        self,
        user: OrganizerUser,
        *,
        expected_updated_at: datetime,
    ) -> OrganizerUser:
        """Replace one organizer user only from its expected current version."""

    @abc.abstractmethod
    async def delete_user(
        self,
        user_id: str,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """Delete one organizer user only from its expected current version."""

    @abc.abstractmethod
    async def advance_totp_counter(
        self,
        user_id: str,
        *,
        matched_counter: int,
        expected_credential_revision: int,
    ) -> bool:
        """Atomically persist a newer TOTP counter for a current enabled identity."""


def recovery_queue_scope(manifest: DrawManifest) -> str:
    """Derive the privacy-safe queue identity shared by every database provider."""
    key = f"{manifest.draw_id}:{manifest.recovery_scope}"
    return hashlib.sha256(key.encode()).hexdigest()


class CommittedManifestStore(_ChangeBroadcasterMixin, abc.ABC):
    """Focused durable operations used to assemble application manifests from rows."""

    @abc.abstractmethod
    async def read_active_draw(self) -> DrawManifest | None:
        """Read and assemble the active draw, or return None when no draw is active."""

    @abc.abstractmethod
    async def create_draw(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> None:
        """Create a draw, refusing replacement unless the caller explicitly forces it."""

    @abc.abstractmethod
    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Atomically record one participant reveal and return the updated entry."""

    @abc.abstractmethod
    async def record_dispatch(
        self,
        draw_id: str,
        giver_id: str,
        *,
        dispatched: bool | None,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Persist a tri-state dispatch answer, clearing its timestamp for ``None``."""

    @abc.abstractmethod
    async def record_receipt(
        self,
        draw_id: str,
        giver_id: str,
        *,
        received: bool | None,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Persist a tri-state receipt answer unless a thank-you record locks it at Yes."""

    async def record_positive_receipt_thank_you(
        self,
        draw_id: str,
        giver_id: str,
        *,
        thank_you: EncryptedThankYouRecord,
        updated_at_iso: str,
        queue_scope: str,
    ) -> ThankYouSubmissionResult:
        """Commit the first thank-you record and queue intent with a receipt marked Yes.

        Return ``created=False`` when the thank-you already exists. A previously saved
        manual Yes keeps its original receipt timestamp.
        """
        raise TargetedWriteUnavailableError(
            "Atomic positive receipt submissions are unavailable for this database plugin.",
            retryable=False,
        )

    @abc.abstractmethod
    async def read_thank_you(
        self, draw_id: str, recipient_giver_id: str
    ) -> EncryptedThankYouRecord | None:
        """Read one encrypted aggregate for private server-side processing."""

    @abc.abstractmethod
    async def record_campaign_result(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Record confirmed campaign outcomes without exposing message content."""

    @abc.abstractmethod
    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Conditionally publish one verified pairing rotation."""

    @abc.abstractmethod
    async def mark_fallback_sent(
        self, draw_id: str, giver_ids: Sequence[str], sent_at_iso: str
    ) -> None:
        """Mark only still-pending fallback participants as sent."""

    @abc.abstractmethod
    async def reset_participant_status(
        self,
        draw_id: str,
        *,
        giver_ids: Sequence[str] | None,
        only_fallback_sent: bool,
    ) -> None:
        """Reset selected participant status fields without changing pairings."""

    @abc.abstractmethod
    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read signup rows and the persisted registration-open flag."""

    @abc.abstractmethod
    async def read_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str], ...], bool | None]:
        """Read plaintext (giver_id, registered_at_iso) pairs and open flag without decryption."""

    @abc.abstractmethod
    async def write_registrations(
        self,
        participants: Sequence[ParticipantInput],
        *,
        registration_open: bool,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Persist signup rows and the registration-open flag against a settings version."""

    @abc.abstractmethod
    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read runtime event and feature settings for the configured environment."""

    @abc.abstractmethod
    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Persist runtime settings, conditionally refusing an older version."""

    @abc.abstractmethod
    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the environment-level email worker heartbeat and transport name."""

    @abc.abstractmethod
    async def check_out(self) -> None:
        """Clear the environment-level email worker heartbeat on graceful shutdown."""


class ManifestRepository(abc.ABC):
    """Direct-read, direct-write draw and signup operations used by the application."""

    @property
    @abc.abstractmethod
    def is_dirty(self) -> bool:
        """Compatibility property; direct repositories always return false."""

    @abc.abstractmethod
    async def fetch_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str], ...], bool]:
        """Return plaintext (giver_id, registered_at_iso) pairs and effective open flag."""

    @abc.abstractmethod
    async def fetch_registrations(self) -> list[ParticipantInput]:
        """Return collected participant signups."""

    @abc.abstractmethod
    async def is_registration_open(self) -> bool:
        """Return True while self-service signup is open."""

    @abc.abstractmethod
    async def set_registration_open(self, is_open: bool) -> bool:
        """Open or close self-service signup and persist the choice."""

    @abc.abstractmethod
    async def add_registration(
        self,
        *,
        name: str,
        email: str,
        address: str,
        phone: str = "",
        interests: str = "",
        please_avoid: str = "",
    ) -> list[ParticipantInput]:
        """Validate and persist one signup while signup is open."""

    @abc.abstractmethod
    async def flush(self) -> bool:
        """Compatibility no-op; direct repositories perform no write and return false."""

    @abc.abstractmethod
    async def refresh_if_clean(self) -> DrawManifest | None:
        """Compatibility name for a direct verified read of the active draw."""

    @abc.abstractmethod
    async def fetch_manifest(self) -> DrawManifest | None:
        """Return the current active draw."""

    @abc.abstractmethod
    async def initialize_manifest(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> DrawManifest:
        """Persist a new draw immediately, refusing accidental overwrites."""

    @abc.abstractmethod
    async def replace_pairings(
        self, original: DrawManifest, updated: DrawManifest, selected: Sequence[str]
    ) -> None:
        """Publish one verified three-way rotation if the draw has not changed."""

    @abc.abstractmethod
    async def record_current_reveal(
        self, opened: EncryptedEntry, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Persist a reveal before returning, refusing if the match changed meanwhile."""

    @abc.abstractmethod
    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Persist a participant reveal before returning the updated entry."""

    @abc.abstractmethod
    async def mark_dispatch_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged dispatch check-ins."""

    @abc.abstractmethod
    async def mark_receipt_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged gift-receipt check-ins."""

    @abc.abstractmethod
    async def record_campaign(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Persist an acknowledged campaign result without holding a send transaction."""

    @abc.abstractmethod
    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool | None,
        updated_at_iso: str,
        email_draw_id: str | None = None,
        expected_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Persist a tri-state dispatch answer, optionally guarding the active draw."""

    @abc.abstractmethod
    async def record_receipt_status(
        self,
        giver_id: str,
        *,
        received: bool | None,
        updated_at_iso: str,
        email_draw_id: str | None = None,
        expected_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Persist a tri-state receipt answer unless a submitted thank-you locks it."""

    @abc.abstractmethod
    async def record_positive_receipt_thank_you(
        self,
        giver_id: str,
        *,
        thank_you: EncryptedThankYouRecord,
        updated_at_iso: str,
        email_draw_id: str | None = None,
    ) -> ThankYouSubmissionResult:
        """Commit the first thank-you content and queue intent with receipt set to Yes."""

    @abc.abstractmethod
    async def fetch_thank_you(self, recipient_giver_id: str) -> EncryptedThankYouRecord | None:
        """Return one encrypted aggregate for private worker or authorized Santa access."""

    async def record_check_in_status(
        self,
        giver_id: str,
        *,
        answer: bool | None,
        updated_at_iso: str,
        purpose: CheckInPurpose,
        email_draw_id: str | None = None,
        expected_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Route one tri-state answer to dispatch or receipt without widening legacy callers."""
        if purpose == CheckInPurpose.DISPATCH:
            if email_draw_id is None:
                if expected_draw_id is None:
                    return await self.record_dispatch_status(
                        giver_id,
                        dispatched=answer,
                        updated_at_iso=updated_at_iso,
                    )
                return await self.record_dispatch_status(
                    giver_id,
                    dispatched=answer,
                    updated_at_iso=updated_at_iso,
                    expected_draw_id=expected_draw_id,
                )
            return await self.record_dispatch_status(
                giver_id,
                dispatched=answer,
                updated_at_iso=updated_at_iso,
                email_draw_id=email_draw_id,
            )
        if purpose == CheckInPurpose.RECEIPT:
            if email_draw_id is None:
                if expected_draw_id is None:
                    return await self.record_receipt_status(
                        giver_id,
                        received=answer,
                        updated_at_iso=updated_at_iso,
                    )
                return await self.record_receipt_status(
                    giver_id,
                    received=answer,
                    updated_at_iso=updated_at_iso,
                    expected_draw_id=expected_draw_id,
                )
            return await self.record_receipt_status(
                giver_id,
                received=answer,
                updated_at_iso=updated_at_iso,
                email_draw_id=email_draw_id,
            )
        raise ValueError(f"Unsupported check-in purpose: '{purpose}'.")

    @abc.abstractmethod
    async def mark_fallback_sent(self, giver_ids: Sequence[str], sent_at_iso: str) -> DrawManifest:
        """Mark unrevealed participants as FALLBACK_SENT and commit immediately."""

    @abc.abstractmethod
    async def reset_status(
        self, *, giver_ids: Sequence[str] | None = None, only_fallback_sent: bool = False
    ) -> DrawManifest:
        """Reset participants back to PENDING and commit immediately."""

    @abc.abstractmethod
    async def start_background_sync(self) -> None:
        """Compatibility no-op; direct repositories do not own a sync worker."""

    @abc.abstractmethod
    async def stop_background_sync(self) -> None:
        """Compatibility no-op; direct repositories have no pending sync work."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Release repository-owned resources, if any."""


class RecoveryQueueRepository(_ChangeBroadcasterMixin, abc.ABC):
    """Participant email request queue; never stores a mailbox, PIN or link."""

    def __init__(
        self,
        *,
        environment: AppEnv,
        cooldown_seconds: int,
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Store identity, cooldown and the live request retention policy."""
        self.environment = environment
        self.cooldown_seconds = cooldown_seconds
        self._retention_seconds = retention_seconds

    @property
    def retention_seconds(self) -> int:
        """Return the current queue retention window for newly written rows."""
        if callable(self._retention_seconds):
            return self._retention_seconds()
        return self._retention_seconds

    def scope(self, manifest: DrawManifest) -> str:
        """Separate active draws without storing deployment mode in queue identity."""
        return recovery_queue_scope(manifest)

    @staticmethod
    def campaign_targets(manifest: DrawManifest, giver_ids: Sequence[str]) -> tuple[str, ...]:
        """Return a bounded unique target list containing only active-draw participants."""
        unique = tuple(dict.fromkeys(giver_ids))
        if len(unique) > MAX_PARTICIPANTS:
            raise ValueError("Campaign target count exceeds the participant limit.")
        participant_ids = {entry.giver_id for entry in manifest.entries}
        if not set(unique).issubset(participant_ids):
            raise ValueError("Campaign target is not part of the active draw.")
        return unique

    def finish_values(
        self, *, sent: bool, token: str, pin_until: int, now: int
    ) -> dict[str, object]:
        """Field values that release a claim; only a sent link's digest is kept."""
        values: dict[str, object] = {
            "state": (RecoveryState.SENT if sent else RecoveryState.FAILED).value,
            "claim": None,
            "ready_at": now + self.cooldown_seconds,
            "expires_at": now + self.retention_seconds,
            "pin_digest": pin_digest(token) if sent and token else None,
            "pin_until": pin_until if sent and token else None,
        }
        return values

    def review_values(
        self, action: EmailReviewAction, now: datetime
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Build campaign and recovery settlement values for one organizer review."""
        sent = action == EmailReviewAction.MARK_SENT
        state = (RecoveryState.SENT if sent else RecoveryState.PENDING).value
        campaign_values: dict[str, object] = {
            "state": state,
            "claim": None,
            "ready_at": now,
            "expires_at": now + timedelta(seconds=self.retention_seconds),
            "sent_at": now if sent else None,
            "updated_at": now,
        }
        unix_now = int(now.timestamp())
        recovery_values: dict[str, object] = {
            "state": state,
            "claim": None,
            "ready_at": unix_now + (self.cooldown_seconds if sent else 0),
            "expires_at": unix_now + self.retention_seconds,
        }
        if not sent:
            campaign_values["token_digest"] = None
            campaign_values["token_until"] = None
            recovery_values["pin_digest"] = None
            recovery_values["pin_until"] = None
        return campaign_values, recovery_values

    @abc.abstractmethod
    async def check_in(self, manifest: DrawManifest) -> None:
        """Record a worker poll independently of request lifetimes."""

    @abc.abstractmethod
    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Report current request states; expired claims count as needs-review."""

    @abc.abstractmethod
    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Persist a unique, eligible request; return True if one was queued."""

    @abc.abstractmethod
    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """List ready recovery requests; manual retries include only confirmed failures."""

    @abc.abstractmethod
    async def enqueue_campaign(
        self,
        manifest: DrawManifest,
        *,
        giver_ids: Sequence[str],
        kind: EmailCampaignKind,
        arrival_date_label: str = "",
        include_revealed: bool = False,
    ) -> int:
        """Enqueue a fresh intent-only campaign, rejecting active duplicate rows."""

    @abc.abstractmethod
    async def ready_jobs(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return ready recovery jobs first, then campaigns, bounded by one batch."""

    @abc.abstractmethod
    async def campaign_retry_at(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> datetime | None:
        """Return the latest campaign row update token for an explicit retry."""

    @abc.abstractmethod
    async def campaign_targets_since(
        self,
        manifest: DrawManifest,
        kind: EmailCampaignKind,
        started_at: datetime,
    ) -> tuple[str, ...]:
        """Return exact giver targets enqueued after one scheduler claim started."""

    @abc.abstractmethod
    async def failed_campaign_targets(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[str, ...]:
        """Return confirmed failed giver IDs in stable order."""

    @abc.abstractmethod
    async def has_active_campaign(self, manifest: DrawManifest, kind: EmailCampaignKind) -> bool:
        """Return whether any pending or actively leased row blocks paired writes."""

    @abc.abstractmethod
    async def campaign_progress(
        self, manifest: DrawManifest
    ) -> dict[EmailCampaignKind, dict[str, object]]:
        """Return queue counts and option snapshots grouped by campaign kind."""

    @abc.abstractmethod
    async def retry_campaign(
        self,
        manifest: DrawManifest,
        *,
        kind: EmailCampaignKind,
        giver_ids: Sequence[str],
        retry_at: datetime,
    ) -> int:
        """Requeue unchanged confirmed-failure rows and return the matched count."""

    @abc.abstractmethod
    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Atomically reserve a still-eligible job; return the claim token or None."""

    @abc.abstractmethod
    async def finish(
        self,
        claim: str,
        *,
        sent: bool,
        state: RecoveryState | None = None,
        token: str = "",
        pin_until: int = 0,
    ) -> None:
        """Release a claim with sent, failed or skipped state and safe token data."""

    @abc.abstractmethod
    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time token digest on an owned pending send claim."""

    @abc.abstractmethod
    async def review_jobs(self, manifest: DrawManifest) -> list[EmailRequest]:
        """Return unexpired jobs whose send outcome requires organizer review."""

    @abc.abstractmethod
    async def claim_review(self, job: EmailRequest) -> str | None:
        """Reserve one expired or review-state job for an organizer decision."""

    @abc.abstractmethod
    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an owned review claim as acknowledged sent or explicitly retried."""

    @abc.abstractmethod
    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use an unexpired one-time link once; return its giver_id or None."""


@dataclass(frozen=True)
class OrganizerStateFingerprint:
    """Plaintext storage snapshot used to compute per-tab organizer digests."""

    manifest: DrawManifest | None
    registration_rows: tuple[tuple[str, str], ...]
    registration_open: bool
    environment_settings: EnvironmentSettings | None
    queue_summary: QueueSummary | None
    campaign_progress: dict[EmailCampaignKind, dict[str, object]]
    organizer_user_rows: tuple[tuple[str, str, str, bool, int, str], ...] = ()


class DatabaseDriver(abc.ABC):
    """What a plugin package provides: committed storage, a queue and one connection."""

    @property
    @abc.abstractmethod
    def committed_store(self) -> CommittedManifestStore:
        """Return the focused relational store used by the application."""

    @property
    @abc.abstractmethod
    def organizer_users(self) -> OrganizerUserRepository:
        """Return the organizer-user repository."""

    @property
    @abc.abstractmethod
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the participant email queue."""

    @abc.abstractmethod
    async def open(self) -> None:
        """Open the connection and prepare the schema."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Release the connection."""

    @asynccontextmanager
    async def subscribe_changes(self, callback: DatabaseChangeCallback) -> AsyncIterator[None]:
        """Subscribe to cross-process database notifications while active."""
        del callback
        yield


class DatabasePlugin(abc.ABC):
    """The single active persistence plugin the application talks to."""

    @property
    @abc.abstractmethod
    def manifests(self) -> ManifestRepository:
        """Return the direct draw and signup repository."""

    @property
    @abc.abstractmethod
    def environment_settings(self) -> CommittedManifestStore:
        """Return the durable runtime settings store."""

    @property
    @abc.abstractmethod
    def organizer_users(self) -> OrganizerUserRepository:
        """Return the organizer-user repository."""

    @property
    @abc.abstractmethod
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the participant email queue."""

    @abc.abstractmethod
    def subscribe_changes(
        self, callback: DatabaseChangeCallback
    ) -> AbstractAsyncContextManager[None]:
        """Subscribe to both in-process commits and cross-process database notifications."""

    @abc.abstractmethod
    async def read_organizer_state_fingerprint(self) -> OrganizerStateFingerprint:
        """Read plaintext metadata for organizer tab digests without running decryption."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Open database resources and initialize storage without a commit worker."""

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Release database resources; no persistence buffer is flushed."""


@dataclass(frozen=True)
class DatabasePluginSpec:
    """Exported as PLUGIN_SPEC by each plugin package."""

    name: DatabasePluginName
    validate_url: Callable[[str], None]
    build_driver: Callable[[AppSettings], DatabaseDriver]
