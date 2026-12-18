"""Contracts between the application and whichever database plugin is active."""

from __future__ import annotations

import abc
import hashlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from backend.constants import (
    MAX_PARTICIPANTS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    DatabasePluginName,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    RecoveryKind,
    RecoveryState,
)
from backend.models.domain import (
    CampaignDelivery,
    DrawManifest,
    EncryptedEntry,
    EnvironmentSettings,
    ParticipantInput,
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


class CommittedManifestStore(abc.ABC):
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
        dispatched: bool,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Atomically record one participant dispatch answer and return the entry."""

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
    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Read signup rows and the persisted registration-open flag."""

    @abc.abstractmethod
    async def write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Persist signup rows and the registration-open flag."""

    @abc.abstractmethod
    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read runtime event and feature settings for the configured environment."""

    @abc.abstractmethod
    async def write_environment_settings(self, settings: EnvironmentSettings) -> None:
        """Persist runtime event and feature settings for the configured environment."""


class LegacyCommittedManifestStore(abc.ABC):
    """Compatibility boundary for envelope plugins until their focused migrations land."""

    @abc.abstractmethod
    async def read_committed_manifest(self) -> DrawManifest | None:
        """Return the committed draw for this environment, or None if there is none."""

    @abc.abstractmethod
    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Write the draw; with expected values set, write only if they still match (CAS)."""

    @abc.abstractmethod
    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Return signups and the open flag; None means the flag was never stored."""

    @abc.abstractmethod
    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Replace the stored signups and open flag."""

    @abc.abstractmethod
    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Read the typed runtime settings row for this environment."""

    @abc.abstractmethod
    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Persist settings, conditionally refusing an update when the row changed."""

    @abc.abstractmethod
    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the environment-level email worker heartbeat and transport name."""

    @abc.abstractmethod
    async def check_out(self) -> None:
        """Clear the environment-level email worker heartbeat on graceful shutdown."""


class ManifestRepository(abc.ABC):
    """Draw and signup operations the application uses, with staged writes."""

    @property
    @abc.abstractmethod
    def is_dirty(self) -> bool:
        """Return True while staged changes wait to be committed."""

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
        """Commit staged changes in one write; return True if anything was written."""

    @abc.abstractmethod
    async def refresh_if_clean(self) -> DrawManifest | None:
        """Reload committed state unless staged changes are pending."""

    @abc.abstractmethod
    async def fetch_manifest(self) -> DrawManifest | None:
        """Return the active draw, including staged changes."""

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
        """Record a reveal and commit it, refusing if the match changed meanwhile."""

    @abc.abstractmethod
    async def record_reveal(self, giver_id: str, revealed_at_iso: str) -> EncryptedEntry:
        """Stage a participant reveal."""

    @abc.abstractmethod
    async def mark_dispatch_requested(
        self, *, draw_id: str, giver_ids: Sequence[str], arrival_date_label: str
    ) -> None:
        """Persist acknowledged dispatch check-ins."""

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
        """Persist campaign recipients and the retry set in one draw write."""

    @abc.abstractmethod
    async def record_dispatch_status(
        self,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
        email_draw_id: str | None = None,
    ) -> EncryptedEntry:
        """Stage a participant's gift dispatch answer."""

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
        """Start the periodic commit worker."""

    @abc.abstractmethod
    async def stop_background_sync(self) -> None:
        """Stop the worker, commit staged changes and release buffer resources."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Release buffer resources."""


class RecoveryQueueRepository(abc.ABC):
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
        """Separate active draws and environments even in a shared database."""
        key = f"{self.environment}:{manifest.draw_id}:{manifest.recovery_scope}"
        return hashlib.sha256(key.encode()).hexdigest()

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


class DatabaseDriver(abc.ABC):
    """What a plugin package provides: committed storage, a queue and one connection."""

    @property
    @abc.abstractmethod
    def committed_store(self) -> LegacyCommittedManifestStore:
        """Return the legacy envelope store while plugins migrate to focused operations."""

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


class DatabasePlugin(abc.ABC):
    """The single active persistence plugin the application talks to."""

    @property
    @abc.abstractmethod
    def manifests(self) -> ManifestRepository:
        """Return the staged draw and signup repository."""

    @property
    @abc.abstractmethod
    def environment_settings(self) -> LegacyCommittedManifestStore:
        """Return the durable environment settings store."""

    @property
    @abc.abstractmethod
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the participant email queue."""

    @abc.abstractmethod
    async def connect(self) -> None:
        """Open the database and start the commit worker."""

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Commit staged changes, then release every connection."""


@dataclass(frozen=True)
class DatabasePluginSpec:
    """Exported as PLUGIN_SPEC by each plugin package."""

    name: DatabasePluginName
    validate_url: Callable[[str], None]
    build_driver: Callable[[AppSettings], DatabaseDriver]
