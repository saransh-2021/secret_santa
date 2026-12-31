"""Disposable direct relational database and email queue for the local demo."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from backend.constants import (
    DISPATCH_KINDS,
    RECEIPT_KINDS,
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    CheckInPurpose,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EmailReviewAction,
    EmailWorkerPlugin,
    OrganizerRole,
    RecoveryKind,
    RecoveryState,
)
from backend.database.exceptions import (
    CLAIM_LOST_MESSAGE,
    CampaignConflictError,
    ManifestOverwriteError,
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    QueueUnavailableError,
    ThankYouAlreadySubmittedError,
)
from backend.database.interface import (
    CommittedManifestStore,
    DatabaseDriver,
    EmailJobKind,
    EmailRequest,
    OrganizerUserRepository,
    QueueSummary,
    RecoveryQueueRepository,
    next_organizer_user_timestamp,
    pin_digest,
    utc_now_milliseconds,
)
from backend.database.mutations import (
    apply_check_in_status_mutation,
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reset_status_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.database.registry import RelationalDatabase
from backend.database.relational import _deliveries, canonical_settings_write
from backend.database.repository import RelationalManifestRepository
from backend.models.domain import (
    CampaignDelivery,
    CheckInRequest,
    DrawManifest,
    EncryptedEntry,
    EncryptedThankYouRecord,
    EnvironmentSettings,
    OrganizerUser,
    ParticipantInput,
    ThankYouSubmissionResult,
    canonical_storage_datetime,
)
from backend.settings import AppSettings


class DemoCommittedStore(CommittedManifestStore):
    """Keep focused relational draw rows and encrypted fields in process memory."""

    def __init__(self, settings: AppSettings, *, pbkdf2_iterations: int) -> None:
        """Create an empty store, accepting PBKDF2 iterations only for interface parity."""
        del pbkdf2_iterations
        self._lock = asyncio.Lock()
        self._default_environment_settings = EnvironmentSettings.from_app_settings(settings)
        self._manifest: DrawManifest | None = None
        self._campaign_rows: dict[tuple[str, EmailCampaignKind, str], dict[str, object]] = {}
        self._thank_you_records: dict[tuple[str, str], EncryptedThankYouRecord] = {}
        self._registrations: list[ParticipantInput] = []
        self._registration_timestamps: dict[str, str] = {}
        self._registration_open: bool | None = None
        self._environment_settings: EnvironmentSettings | None = None
        self._thank_you_queue_sink: object | None = None

    def bind_thank_you_queue_sink(self, sink: object) -> None:
        """Bind the queue insertion callback after the driver creates both stores."""
        self._thank_you_queue_sink = sink

    async def read_active_draw(self) -> DrawManifest | None:
        """Return an independent copy of the active draw."""
        async with self._lock:
            return self._assembled_manifest()

    async def create_draw(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> None:
        """Store a new active draw and seed environment settings when none exist."""
        async with self._lock:
            if self._manifest is not None and not force_reinitialize:
                raise ManifestOverwriteError("Active DrawManifest already exists.")
            self._manifest = manifest.model_copy(deep=True)
            self._campaign_rows = self._campaign_rows_from_manifest(manifest)
            self._thank_you_records.clear()
            current = self._environment_settings or self._default_environment_settings
            self._environment_settings = current.model_copy(
                update={
                    "active_draw_id": manifest.draw_id,
                    "registration_open": False,
                    "updated_at": utc_now_milliseconds(),
                },
                deep=True,
            )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def mark_fallback_sent(
        self, draw_id: str, giver_ids: Sequence[str], sent_at_iso: str
    ) -> None:
        """Persist fallback status for selected pending participants."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            self._manifest = apply_fallback_sent_mutation(current, giver_ids, sent_at_iso)
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def reset_participant_status(
        self,
        draw_id: str,
        *,
        giver_ids: Sequence[str] | None,
        only_fallback_sent: bool,
    ) -> None:
        """Reset selected participant status without changing pairing material."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            self._manifest = apply_reset_status_mutation(
                current, giver_ids=giver_ids, only_fallback_sent=only_fallback_sent
            )
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Apply and commit one participant reveal."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            updated, entry = apply_reveal_mutation(current, giver_id, revealed_at_iso)
            self._manifest = updated
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        return entry.model_copy(deep=True)

    async def record_dispatch(
        self,
        draw_id: str,
        giver_id: str,
        *,
        dispatched: bool | None,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Apply and commit one dispatch answer."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            updated, entry = apply_dispatch_status_mutation(
                current,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
            )
            if updated is not current:
                self._manifest = updated
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        return entry.model_copy(deep=True)

    async def record_receipt(
        self,
        draw_id: str,
        giver_id: str,
        *,
        received: bool | None,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Apply a receipt answer unless submitted thank-you content locks it at Yes."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            if received is not True and (draw_id, giver_id) in self._thank_you_records:
                raise ThankYouAlreadySubmittedError()
            updated, entry = apply_check_in_status_mutation(
                current,
                giver_id,
                answer=received,
                updated_at_iso=updated_at_iso,
                purpose=CheckInPurpose.RECEIPT,
            )
            if updated is not current:
                self._manifest = updated
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        return entry.model_copy(deep=True)

    async def record_positive_receipt_thank_you(
        self,
        draw_id: str,
        giver_id: str,
        *,
        thank_you: EncryptedThankYouRecord,
        updated_at_iso: str,
        queue_scope: str,
    ) -> ThankYouSubmissionResult:
        """Idempotently commit the first thank-you and queue row with receipt set to Yes."""
        if thank_you.draw_id != draw_id or thank_you.recipient_giver_id != giver_id:
            raise ManifestStorageError(
                "The thank-you content does not belong to this participant and draw.",
                retryable=False,
            )
        async with self._lock:
            current = self._required_manifest(draw_id)
            updated, entry = apply_check_in_status_mutation(
                current,
                giver_id,
                answer=True,
                updated_at_iso=updated_at_iso,
                email_draw_id=draw_id,
                purpose=CheckInPurpose.RECEIPT,
            )
            if (draw_id, giver_id) in self._thank_you_records:
                return ThankYouSubmissionResult(receipt=entry, created=False)
            if self._thank_you_queue_sink is None:
                raise QueueUnavailableError("The demo thank-you queue is unavailable.")
            queue_sink = cast(Callable[..., None], self._thank_you_queue_sink)
            if updated is not current:
                self._manifest = updated
            self._thank_you_records[(draw_id, giver_id)] = thank_you.model_copy(deep=True)
            queue_sink(scope=queue_scope, giver_id=giver_id, draw_id=draw_id)
        self._notify_change(DatabaseChangeDomain.MANIFEST)
        self._notify_change(DatabaseChangeDomain.QUEUE)
        return ThankYouSubmissionResult(receipt=entry.model_copy(deep=True), created=True)

    async def read_thank_you(
        self, draw_id: str, recipient_giver_id: str
    ) -> EncryptedThankYouRecord | None:
        """Return an independent encrypted aggregate for one demo recipient and draw."""
        async with self._lock:
            record = self._thank_you_records.get((draw_id, recipient_giver_id))
            return record.model_copy(deep=True) if record is not None else None

    async def record_campaign_result(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Record campaign outcomes; accept and ignore the manual flag."""
        del manual
        async with self._lock:
            current = self._required_manifest(draw_id)
            if previous is not None and current.deliveries.get(kind) != previous:
                raise ManifestOverwriteError("The campaign changed before the result write.")
            targets = set(delivery.sent).union(delivery.failed)
            if not targets.issubset(entry.giver_id for entry in current.entries):
                raise ManifestOverwriteError("The campaign audience changed.")
            updated = (
                apply_fallback_sent_mutation(current, delivery.sent, delivery.recorded_at)
                if kind == EmailCampaignKind.UNREVEALED_FALLBACK
                else current.model_copy(deep=True)
            )
            if kind in DISPATCH_KINDS or kind in RECEIPT_KINDS:
                request = CheckInRequest(
                    sent_at=delivery.recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
                for entry in updated.entries:
                    if entry.giver_id in delivery.sent:
                        if kind in DISPATCH_KINDS:
                            entry.dispatch_request = request
                        else:
                            entry.receipt_request = request
            validate_update_preserves_immutability(current, updated)
            self._upsert_campaign_delivery(draw_id, kind, delivery)
            self._manifest = updated
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def stage_campaign_rows(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        giver_ids: Sequence[str],
        *,
        state: RecoveryState,
        recorded_at: datetime,
        arrival_date_label: str,
    ) -> None:
        """Validate and stage one complete campaign audience under one store lock."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            if not set(giver_ids).issubset(entry.giver_id for entry in current.entries):
                raise ManifestOverwriteError("The campaign audience changed.")
            for giver_id in giver_ids:
                self._campaign_rows[(draw_id, kind, giver_id)] = self._campaign_row(
                    draw_id,
                    kind,
                    giver_id,
                    state=state,
                    sent_at=recorded_at if state == RecoveryState.SENT else None,
                    arrival_date_label=arrival_date_label,
                )

    async def settle_campaign_row(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        giver_id: str,
        *,
        state: RecoveryState,
        recorded_at: datetime,
        arrival_date_label: str,
    ) -> None:
        """Mirror one queue settlement into the draw's relational campaign rows."""
        async with self._lock:
            current = self._required_manifest(draw_id)
            if not any(entry.giver_id == giver_id for entry in current.entries):
                raise ManifestOverwriteError("The campaign audience changed.")
            self._campaign_rows[(draw_id, kind, giver_id)] = self._campaign_row(
                draw_id,
                kind,
                giver_id,
                state=state,
                sent_at=recorded_at if state == RecoveryState.SENT else None,
                arrival_date_label=arrival_date_label,
            )

    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Publish reviewed pairings; accept and ignore the selected-giver list."""
        del selected
        async with self._lock:
            if self._assembled_manifest() != original:
                raise ManifestOverwriteError("The draw changed. Preview again.")
            self._manifest = updated.model_copy(deep=True)
        self._notify_change(DatabaseChangeDomain.MANIFEST)

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Return independent copies of signup rows and the registration-open flag."""
        async with self._lock:
            participants = [
                participant.model_copy(deep=True) for participant in self._registrations
            ]
            return participants, self._registration_open

    async def read_registration_metadata(
        self,
    ) -> tuple[tuple[tuple[str, str], ...], bool | None]:
        """Return plaintext signup identities and timestamps without decrypting contacts."""
        async with self._lock:
            rows = tuple(
                sorted(
                    (
                        participant.giver_id,
                        self._registration_timestamps.get(participant.giver_id, ""),
                    )
                    for participant in self._registrations
                )
            )
            return rows, self._registration_open

    async def write_registrations(
        self,
        participants: Sequence[ParticipantInput],
        *,
        registration_open: bool,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Replace signup rows and registration state against the environment version."""
        async with self._lock:
            expected = (
                canonical_storage_datetime(expected_updated_at)
                if expected_updated_at is not None
                else None
            )
            current = self._environment_settings
            if current is not None and expected is not None and current.updated_at != expected:
                raise ManifestOverwriteError("Environment settings changed concurrently.")
            if current is not None:
                desired = current.model_copy(
                    update={
                        "registration_open": registration_open,
                        "updated_at": datetime.now(UTC),
                    }
                )
                self._environment_settings = canonical_settings_write(
                    desired,
                    expected or current.updated_at,
                )
            self._registrations = [
                participant.model_copy(deep=True) for participant in participants
            ]
            registered_at = utc_now_milliseconds().isoformat()
            self._registration_timestamps = {
                participant.giver_id: self._registration_timestamps.get(
                    participant.giver_id, registered_at
                )
                for participant in participants
            }
            self._registration_open = registration_open
        self._notify_change(DatabaseChangeDomain.REGISTRATIONS)

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Return an independent copy of runtime settings, when present."""
        async with self._lock:
            current = self._environment_settings
            return current.model_copy(deep=True) if current is not None else None

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Persist typed runtime settings with compare-and-set version checks."""
        async with self._lock:
            current = self._environment_settings
            expected = (
                canonical_storage_datetime(expected_updated_at)
                if expected_updated_at is not None
                else None
            )
            if current is not None and (expected is None or current.updated_at != expected):
                raise ManifestOverwriteError("Environment settings changed concurrently.")
            if expected_updated_at is not None and current is None:
                raise ManifestOverwriteError("Environment settings changed concurrently.")
            self._environment_settings = canonical_settings_write(
                settings, expected_updated_at
            ).model_copy(deep=True)
        self._notify_change(DatabaseChangeDomain.SETTINGS)

    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the in-memory email worker heartbeat."""
        current = await self.read_environment_settings()
        if current is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        desired = current.model_copy(
            update={
                "email_worker_plugin": plugin,
                "email_worker_checked_at": utc_now_milliseconds(),
            }
        )
        await self.write_environment_settings(desired, expected_updated_at=current.updated_at)

    async def check_out(self) -> None:
        """Clear the in-memory email worker heartbeat."""
        current = await self.read_environment_settings()
        if current is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        desired = current.model_copy(update={"email_worker_checked_at": None})
        await self.write_environment_settings(desired, expected_updated_at=current.updated_at)

    def _assembled_manifest(self) -> DrawManifest | None:
        """Assemble one independent manifest from focused rows."""
        if self._manifest is None:
            return None
        current = self._manifest.model_copy(deep=True)
        rows = [
            row
            for (draw_id, _, _), row in self._campaign_rows.items()
            if draw_id == current.draw_id
        ]
        current.deliveries = _deliveries(rows, tuple(entry.giver_id for entry in current.entries))
        return current

    def _required_manifest(self, draw_id: str) -> DrawManifest:
        """Return the active manifest copy or fail a stale write."""
        current = self._assembled_manifest()
        if current is None or current.draw_id != draw_id:
            raise ManifestOverwriteError("The active draw changed before the status write.")
        return current

    @staticmethod
    def _campaign_rows_from_manifest(
        manifest: DrawManifest,
    ) -> dict[tuple[str, EmailCampaignKind, str], dict[str, object]]:
        """Expand a supplied manifest's delivery aggregates into relational rows."""
        rows: dict[tuple[str, EmailCampaignKind, str], dict[str, object]] = {}
        for kind, delivery in manifest.deliveries.items():
            recorded_at = datetime.fromisoformat(delivery.recorded_at)
            failed = set(delivery.failed)
            for giver_id in dict.fromkeys((*delivery.sent, *delivery.failed)):
                state = RecoveryState.FAILED if giver_id in failed else RecoveryState.SENT
                rows[(manifest.draw_id, kind, giver_id)] = DemoCommittedStore._campaign_row(
                    manifest.draw_id,
                    kind,
                    giver_id,
                    state=state,
                    sent_at=recorded_at,
                    arrival_date_label=delivery.arrival_date_label,
                )
        return rows

    def _upsert_campaign_delivery(
        self, draw_id: str, kind: EmailCampaignKind, delivery: CampaignDelivery
    ) -> None:
        """Upsert one campaign outcome per recipient without concatenating duplicates."""
        recorded_at = datetime.fromisoformat(delivery.recorded_at)
        failed = set(delivery.failed)
        for giver_id in dict.fromkeys((*delivery.sent, *delivery.failed)):
            state = RecoveryState.FAILED if giver_id in failed else RecoveryState.SENT
            self._campaign_rows[(draw_id, kind, giver_id)] = self._campaign_row(
                draw_id,
                kind,
                giver_id,
                state=state,
                sent_at=recorded_at,
                arrival_date_label=delivery.arrival_date_label,
            )

    @staticmethod
    def _campaign_row(
        draw_id: str,
        kind: EmailCampaignKind,
        giver_id: str,
        *,
        state: RecoveryState,
        sent_at: datetime | None,
        arrival_date_label: str,
    ) -> dict[str, object]:
        """Build one relational campaign row with canonical field values."""
        return {
            "draw_id": draw_id,
            "kind": kind.value,
            "giver_id": giver_id,
            "state": state.value,
            "sent_at": sent_at,
            "arrival_date_label": arrival_date_label,
        }


@dataclass(slots=True)
class _QueueRow:
    """One disposable email intent with claim, timing and safe token data."""

    state: RecoveryState
    ready_at: int
    expires_at: int | None
    claim: str | None = None
    pin_digest: str | None = None
    pin_until: int | None = None
    queued_at: int = 0
    updated_at: int = 0
    arrival_date_label: str = ""
    include_revealed: bool = False
    sent_at: int | None = None
    draw_id: str = ""


class DemoRecoveryQueue(RecoveryQueueRepository):
    """Follow the production recovery and campaign queue contract in memory."""

    def __init__(self, settings: AppSettings, store: DemoCommittedStore) -> None:
        """Start with an empty queue bound to one disposable environment."""
        super().__init__(
            environment=settings.app_env,
            cooldown_seconds=settings.recovery_email_cooldown_seconds,
            retention_seconds=lambda: settings.email_queue_retention_seconds,
        )
        self._store = store
        self._rows: dict[tuple[str, str, EmailJobKind], _QueueRow] = {}
        self._worker_checks: dict[str, int] = {}
        store.bind_thank_you_queue_sink(self._insert_thank_you_intent)

    def _insert_thank_you_intent(self, *, scope: str, giver_id: str, draw_id: str) -> None:
        """Insert a thank-you queue row while the committed store lock is held."""
        now = int(time.time())
        self._rows[(scope, giver_id, RecoveryKind.THANK_YOU)] = _QueueRow(
            state=RecoveryState.PENDING,
            ready_at=now,
            expires_at=now + self.retention_seconds,
            queued_at=now,
            updated_at=now,
            draw_id=draw_id,
        )

    def _expire(self, now: int) -> None:
        """Drop jobs after their bounded retention window."""
        self._rows = {
            key: row
            for key, row in self._rows.items()
            if row.expires_at is None or row.expires_at > now
        }

    @staticmethod
    def _ready(row: _QueueRow, now: int, retry_failed: bool) -> bool:
        """Return whether a row is ready for the requested worker mode."""
        states = {RecoveryState.PENDING}
        if retry_failed:
            states.add(RecoveryState.FAILED)
        unexpired = row.expires_at is None or now < row.expires_at
        return row.state in states and row.ready_at <= now and unexpired

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record a worker poll independently of individual jobs."""
        now = int(time.time())
        self._worker_checks = {
            key: checked
            for key, checked in self._worker_checks.items()
            if checked >= now - self.retention_seconds
        }
        self._worker_checks[self.scope(manifest)] = now
        self._notify_change(DatabaseChangeDomain.QUEUE)

    async def age_worker_check(self, manifest: DrawManifest, *, seconds: int) -> None:
        """Seed one intentionally stale worker heartbeat for demo inspection."""
        if seconds <= 0:
            raise ValueError("Worker heartbeat age must be positive.")
        await self.check_in(manifest)
        self._worker_checks[self.scope(manifest)] = int(time.time()) - seconds

    async def expire_claim(self, claim: str) -> None:
        """Advance one owned lease into the organizer-review state."""
        for row in self._rows.values():
            if row.claim == claim:
                row.ready_at = int(time.time()) - 1
                row.updated_at = int(time.time()) - 1
                return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def expire_pin_token(self, manifest: DrawManifest, giver_id: str) -> None:
        """Expire one delivered PIN digest while preserving its cooldown row."""
        row = self._rows.get((self.scope(manifest), giver_id, RecoveryKind.PIN))
        if row is None or row.pin_until is None:
            raise QueueUnavailableError("The delivered PIN recovery row is unavailable.")
        row.pin_until = int(time.time()) - 1
        row.updated_at = int(time.time())

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Group current recovery states and uncertain review jobs."""
        now = int(time.time())
        scope = self.scope(manifest)
        rows: list[tuple[str, str, int, int]] = []
        for (row_scope, _, kind), row in self._rows.items():
            if not isinstance(kind, RecoveryKind):
                continue
            if row_scope != scope or (row.expires_at is not None and row.expires_at <= now):
                continue
            state = row.state
            if state == RecoveryState.SENDING and row.ready_at <= now:
                state = RecoveryState.NEEDS_REVIEW
            rows.append((kind.value, state.value, 1, row.ready_at))
        summary = QueueSummary.from_rows(rows, now=now, checked_at=self._worker_checks.get(scope))
        return QueueSummary(
            counts=summary.counts,
            oldest_pending=summary.oldest_pending,
            checked_at=summary.checked_at,
            review_jobs=tuple(await self.review_jobs(manifest)),
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Queue one recovery request unless a live intent already exists."""
        now = int(time.time())
        self._expire(now)
        if giver_id is None:
            return False
        key = (self.scope(manifest), giver_id, kind)
        existing = self._rows.get(key)
        if existing is not None and not (
            existing.state == RecoveryState.SENT and existing.ready_at <= now
        ):
            return False
        fresh = _QueueRow(
            state=RecoveryState.PENDING,
            ready_at=now,
            expires_at=now + self.retention_seconds,
            queued_at=now,
            updated_at=now,
        )
        if existing is not None:
            fresh.pin_digest = existing.pin_digest
            fresh.pin_until = existing.pin_until
        self._rows[key] = fresh
        self._notify_change(DatabaseChangeDomain.QUEUE)
        return True

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """List ready recovery jobs in stable oldest-first order."""
        now = int(time.time())
        scope = self.scope(manifest)
        ready = sorted(
            (row.ready_at, giver_id, kind)
            for (row_scope, giver_id, kind), row in self._rows.items()
            if row_scope == scope
            and isinstance(kind, RecoveryKind)
            and self._ready(row, now, retry_failed)
        )
        return [
            EmailRequest(scope, giver_id, kind, draw_id=manifest.draw_id)
            for _, giver_id, kind in ready[:RECOVERY_BATCH_SIZE]
        ]

    async def enqueue_campaign(
        self,
        manifest: DrawManifest,
        *,
        giver_ids: Sequence[str],
        kind: EmailCampaignKind,
        arrival_date_label: str = "",
        include_revealed: bool = False,
    ) -> int:
        """Queue a fresh campaign and refuse active duplicate rows."""
        now = int(time.time())
        self._expire(now)
        scope = self.scope(manifest)
        targets = self.campaign_targets(manifest, giver_ids)
        for giver_id in targets:
            row = self._rows.get((scope, giver_id, kind))
            unexpired = row is not None and (row.expires_at is None or row.expires_at > now)
            active_sending = (
                row is not None and row.state == RecoveryState.SENDING and row.ready_at > now
            )
            if (
                unexpired
                and row is not None
                and (row.state == RecoveryState.PENDING or active_sending)
            ):
                raise CampaignConflictError("Campaign delivery is already pending.")
        await self._store.stage_campaign_rows(
            manifest.draw_id,
            kind,
            targets,
            state=RecoveryState.PENDING,
            recorded_at=datetime.fromtimestamp(now, UTC),
            arrival_date_label=arrival_date_label,
        )
        for giver_id in targets:
            self._rows[(scope, giver_id, kind)] = _QueueRow(
                state=RecoveryState.PENDING,
                ready_at=now,
                expires_at=now + self.retention_seconds,
                queued_at=now,
                updated_at=now,
                arrival_date_label=arrival_date_label,
                include_revealed=include_revealed,
                draw_id=manifest.draw_id,
            )
        if targets:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return len(targets)

    async def ready_jobs(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return recovery jobs first, then bounded campaign jobs."""
        recovery = await self.pending(manifest, retry_failed=retry_failed)
        if len(recovery) >= RECOVERY_BATCH_SIZE:
            return recovery
        now = int(time.time())
        scope = self.scope(manifest)
        campaigns = sorted(
            (row.ready_at, giver_id, kind, row)
            for (row_scope, giver_id, kind), row in self._rows.items()
            if row_scope == scope
            and isinstance(kind, EmailCampaignKind)
            and self._ready(row, now, retry_failed)
        )
        jobs = [
            EmailRequest(
                scope,
                giver_id,
                kind,
                draw_id=manifest.draw_id,
                arrival_date_label=row.arrival_date_label,
                include_revealed=row.include_revealed,
            )
            for _, giver_id, kind, row in campaigns
        ]
        return [*recovery, *jobs[: RECOVERY_BATCH_SIZE - len(recovery)]]

    async def campaign_retry_at(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> datetime | None:
        """Return the latest campaign update timestamp for stale-write retries."""
        updates = [
            row.updated_at
            for (row_scope, _, row_kind), row in self._rows.items()
            if row_scope == self.scope(manifest) and row_kind == kind
        ]
        return datetime.fromtimestamp(max(updates), UTC) if updates else None

    async def campaign_targets_since(
        self,
        manifest: DrawManifest,
        kind: EmailCampaignKind,
        started_at: datetime,
    ) -> tuple[str, ...]:
        """Return exact giver targets queued after one scheduler claim boundary."""
        scope = self.scope(manifest)
        return tuple(
            sorted(
                giver_id
                for (row_scope, giver_id, row_kind), row in self._rows.items()
                if row_scope == scope
                and row_kind == kind
                and datetime.fromtimestamp(row.queued_at, UTC) > started_at
            )
        )

    async def failed_campaign_targets(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[str, ...]:
        """Return confirmed failed campaign targets in stable order."""
        now = int(time.time())
        scope = self.scope(manifest)
        targets = [
            giver_id
            for (row_scope, giver_id, row_kind), row in self._rows.items()
            if row_scope == scope
            and row_kind == kind
            and (row.expires_at is None or row.expires_at > now)
            and row.state == RecoveryState.FAILED
        ]
        return tuple(sorted(targets))

    async def has_active_campaign(self, manifest: DrawManifest, kind: EmailCampaignKind) -> bool:
        """Return whether a pending or active lease blocks campaign writes."""
        now = int(time.time())
        scope = self.scope(manifest)
        return any(
            row_scope == scope
            and row_kind == kind
            and (row.expires_at is None or row.expires_at > now)
            and (
                row.state == RecoveryState.PENDING
                or (row.state == RecoveryState.SENDING and row.ready_at > now)
            )
            for (row_scope, _, row_kind), row in self._rows.items()
        )

    async def campaign_progress(
        self, manifest: DrawManifest
    ) -> dict[EmailCampaignKind, dict[str, object]]:
        """Group active campaign jobs into UI-safe progress counts."""
        scope = self.scope(manifest)
        now = int(time.time())
        progress: dict[EmailCampaignKind, dict[str, object]] = {}
        for (row_scope, _, row_kind), row in self._rows.items():
            if row_scope != scope or not isinstance(row_kind, EmailCampaignKind):
                continue
            if row.expires_at is not None and row.expires_at <= now:
                continue
            item = progress.setdefault(
                row_kind,
                {
                    "queued_count": 0,
                    "sending_count": 0,
                    "skipped_count": 0,
                    "arrival_date_label": row.arrival_date_label,
                    "include_revealed": row.include_revealed,
                    "recorded_at": datetime.fromtimestamp(row.updated_at, UTC).isoformat(),
                },
            )
            state = row.state
            if state == RecoveryState.SENDING and row.ready_at <= now:
                state = RecoveryState.NEEDS_REVIEW
            if state == RecoveryState.PENDING:
                item["queued_count"] = cast(int, item["queued_count"]) + 1
            elif state == RecoveryState.SENDING:
                item["sending_count"] = cast(int, item["sending_count"]) + 1
            elif state == RecoveryState.SKIPPED:
                item["skipped_count"] = cast(int, item["skipped_count"]) + 1
        review_jobs = await self.review_jobs(manifest)
        for kind in progress:
            progress[kind]["needs_review"] = [
                job.giver_id
                for job in review_jobs
                if job.kind == kind and job.draw_id == manifest.draw_id
            ]
            progress[kind]["failed"] = list(await self.failed_campaign_targets(manifest, kind))
        return progress

    async def retry_campaign(
        self,
        manifest: DrawManifest,
        *,
        kind: EmailCampaignKind,
        giver_ids: Sequence[str],
        retry_at: datetime,
    ) -> int:
        """Requeue selected failed rows unchanged since the supplied retry time."""
        now = int(time.time())
        retry_timestamp = retry_at.timestamp()
        scope = self.scope(manifest)
        matched = 0
        for giver_id in self.campaign_targets(manifest, giver_ids):
            row = self._rows.get((scope, giver_id, kind))
            if row is None or row.updated_at > retry_timestamp:
                continue
            if row.expires_at is not None and row.expires_at <= now:
                continue
            if row.state != RecoveryState.FAILED:
                continue
            row.state = RecoveryState.PENDING
            row.claim = None
            row.ready_at = now
            row.expires_at = now + self.retention_seconds
            row.updated_at = now
            await self._store.settle_campaign_row(
                row.draw_id,
                kind,
                giver_id,
                state=row.state,
                recorded_at=datetime.fromtimestamp(now, UTC),
                arrival_date_label=row.arrival_date_label,
            )
            matched += 1
        if matched:
            self._notify_change(DatabaseChangeDomain.QUEUE)
        return matched

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Lease a ready job and return its claim token."""
        now = int(time.time())
        row = self._rows.get((job.scope, job.giver_id, job.kind))
        if row is None or not self._ready(row, now, retry_failed):
            return None
        row.state = RecoveryState.SENDING
        row.claim = uuid4().hex
        row.ready_at = now + RECOVERY_CLAIM_SECONDS
        row.updated_at = now
        self._notify_change(DatabaseChangeDomain.QUEUE)
        return row.claim

    async def finish(
        self,
        claim: str,
        *,
        sent: bool,
        state: RecoveryState | None = None,
        token: str = "",
        pin_until: int = 0,
    ) -> None:
        """Settle a claimed job as sent, failed or skipped."""
        now = int(time.time())
        for (_, giver_id, kind), row in self._rows.items():
            if row.claim != claim:
                continue
            row.state = state or (RecoveryState.SENT if sent else RecoveryState.FAILED)
            row.claim = None
            row.ready_at = now + self.cooldown_seconds
            row.updated_at = now
            row.sent_at = now if row.state == RecoveryState.SENT else None
            row.expires_at = now + self.retention_seconds
            row.pin_digest = pin_digest(token) if sent and token else None
            row.pin_until = pin_until if sent and token else None
            if isinstance(kind, EmailCampaignKind):
                await self._store.settle_campaign_row(
                    row.draw_id,
                    kind,
                    giver_id,
                    state=row.state,
                    recorded_at=datetime.fromtimestamp(now, UTC),
                    arrival_date_label=row.arrival_date_label,
                )
            self._notify_change(DatabaseChangeDomain.QUEUE)
            return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest on an owned send claim."""
        for row in self._rows.values():
            if row.claim == claim:
                row.pin_digest = pin_digest(token)
                row.pin_until = pin_until
                self._notify_change(DatabaseChangeDomain.QUEUE)
                return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def review_jobs(self, manifest: DrawManifest) -> list[EmailRequest]:
        """Return unexpired jobs whose send result needs organizer review."""
        now = int(time.time())
        scope = self.scope(manifest)
        return [
            EmailRequest(
                scope,
                giver_id,
                kind,
                draw_id=manifest.draw_id if isinstance(kind, EmailCampaignKind) else None,
                arrival_date_label=row.arrival_date_label,
                include_revealed=row.include_revealed,
            )
            for (row_scope, giver_id, kind), row in self._rows.items()
            if row_scope == scope
            and (row.expires_at is None or row.expires_at > now)
            and (
                row.state == RecoveryState.NEEDS_REVIEW
                or (row.state == RecoveryState.SENDING and row.ready_at <= now)
            )
        ]

    async def claim_review(self, job: EmailRequest) -> str | None:
        """Reserve one uncertain job for an organizer decision."""
        now = int(time.time())
        row = self._rows.get((job.scope, job.giver_id, job.kind))
        if row is None or (row.expires_at is not None and row.expires_at <= now):
            return None
        uncertain = row.state == RecoveryState.NEEDS_REVIEW or (
            row.state == RecoveryState.SENDING and row.ready_at <= now
        )
        if not uncertain:
            return None
        row.state = RecoveryState.SENDING
        row.claim = uuid4().hex
        row.ready_at = now + RECOVERY_CLAIM_SECONDS
        row.updated_at = now
        self._notify_change(DatabaseChangeDomain.QUEUE)
        return row.claim

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an owned organizer review as sent or explicitly retried."""
        now = int(time.time())
        for (_, giver_id, kind), row in self._rows.items():
            if row.claim != claim:
                continue
            if action == EmailReviewAction.MARK_SENT:
                row.state = RecoveryState.SENT
                row.ready_at = now + self.cooldown_seconds
                row.sent_at = now
            else:
                row.state = RecoveryState.PENDING
                row.ready_at = now
                row.sent_at = None
                row.pin_digest = None
                row.pin_until = None
            row.claim = None
            row.expires_at = now + self.retention_seconds
            row.updated_at = now
            if isinstance(kind, EmailCampaignKind):
                await self._store.settle_campaign_row(
                    row.draw_id,
                    kind,
                    giver_id,
                    state=row.state,
                    recorded_at=datetime.fromtimestamp(now, UTC),
                    arrival_date_label=row.arrival_date_label,
                )
            self._notify_change(DatabaseChangeDomain.QUEUE)
            return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use a valid PIN recovery token exactly once."""
        now = int(time.time())
        digest = pin_digest(token)
        scope = self.scope(manifest)
        for (row_scope, giver_id, kind), row in self._rows.items():
            if (
                row_scope == scope
                and kind == RecoveryKind.PIN
                and row.pin_digest == digest
                and row.pin_until is not None
                and row.pin_until > now
            ):
                row.pin_digest = None
                row.pin_until = None
                self._notify_change(DatabaseChangeDomain.QUEUE)
                return giver_id
        return None


class DemoOrganizerUserRepository(OrganizerUserRepository):
    """Atomic organizer-user storage owned by one disposable demo process."""

    def __init__(self) -> None:
        """Start with no organizer identities and one mutation lock."""
        self._users: dict[str, OrganizerUser] = {}
        self._lock = asyncio.Lock()

    async def list_users(self) -> list[OrganizerUser]:
        """Return independent copies ordered by creation time and username."""
        async with self._lock:
            ordered = sorted(self._users.values(), key=lambda row: (row.created_at, row.username))
            return [row.model_copy(deep=True) for row in ordered]

    async def get_by_id(self, user_id: str) -> OrganizerUser | None:
        """Return one independent organizer-user value by identifier."""
        async with self._lock:
            row = self._users.get(user_id)
            return row.model_copy(deep=True) if row is not None else None

    async def get_by_username(self, username: str) -> OrganizerUser | None:
        """Return one independent organizer-user value by username."""
        async with self._lock:
            row = next((item for item in self._users.values() if item.username == username), None)
            return row.model_copy(deep=True) if row is not None else None

    async def create_user(self, user: OrganizerUser) -> OrganizerUser:
        """Create one unique organizer user and emit the users domain."""
        canonical = OrganizerUser.model_validate(user.model_dump())
        async with self._lock:
            username_exists = any(
                row.username == canonical.username for row in self._users.values()
            )
            if canonical.user_id in self._users or username_exists:
                raise OrganizerUserExistsError()
            stored = canonical.model_copy(deep=True)
            self._users[stored.user_id] = stored
        self._notify_change(DatabaseChangeDomain.USERS)
        return stored.model_copy(deep=True)

    async def update_user(
        self,
        user: OrganizerUser,
        *,
        expected_updated_at: datetime,
    ) -> OrganizerUser:
        """Conditionally replace one organizer user with a monotonic version."""
        canonical = OrganizerUser.model_validate(user.model_dump())
        expected = canonical_storage_datetime(expected_updated_at)
        async with self._lock:
            current = self._users.get(canonical.user_id)
            if current is None:
                raise OrganizerUserNotFoundError()
            if current.updated_at != expected:
                raise OrganizerUserConflictError()
            username_exists = any(
                row.user_id != canonical.user_id and row.username == canonical.username
                for row in self._users.values()
            )
            if username_exists:
                raise OrganizerUserExistsError()
            stored = OrganizerUser.model_validate(
                canonical.model_dump() | {"updated_at": next_organizer_user_timestamp(expected)}
            )
            self._users[stored.user_id] = stored.model_copy(deep=True)
        self._notify_change(DatabaseChangeDomain.USERS)
        return stored.model_copy(deep=True)

    async def delete_user(
        self,
        user_id: str,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """Conditionally delete one organizer user and emit the users domain."""
        expected = canonical_storage_datetime(expected_updated_at)
        async with self._lock:
            current = self._users.get(user_id)
            if current is None:
                raise OrganizerUserNotFoundError()
            if current.updated_at != expected:
                raise OrganizerUserConflictError()
            del self._users[user_id]
        self._notify_change(DatabaseChangeDomain.USERS)

    async def advance_totp_counter(
        self,
        user_id: str,
        *,
        matched_counter: int,
        expected_credential_revision: int,
    ) -> bool:
        """Atomically store a newer counter without changing the user version."""
        async with self._lock:
            current = self._users.get(user_id)
            if (
                current is None
                or not current.enabled
                or current.role is OrganizerRole.REVEALER
                or current.credential_revision != expected_credential_revision
                or matched_counter < 0
                or (
                    current.last_totp_counter is not None
                    and current.last_totp_counter >= matched_counter
                )
            ):
                return False
            self._users[user_id] = current.model_copy(
                update={"last_totp_counter": matched_counter}, deep=True
            )
            return True


class DemoDatabaseDriver(DatabaseDriver):
    """Own the direct committed store and email queue for one demo process."""

    def __init__(self, settings: AppSettings, *, pbkdf2_iterations: int) -> None:
        """Create one disposable in-memory store and queue."""
        self._store = DemoCommittedStore(settings, pbkdf2_iterations=pbkdf2_iterations)
        self._queue = DemoRecoveryQueue(settings, self._store)
        self._organizer_users = DemoOrganizerUserRepository()
        self.closed = False

    @property
    def committed_store(self) -> DemoCommittedStore:
        """Return the focused in-memory committed row store."""
        return self._store

    @property
    def recovery_queue(self) -> DemoRecoveryQueue:
        """Return the in-memory email request queue."""
        return self._queue

    @property
    def organizer_users(self) -> DemoOrganizerUserRepository:
        """Return the in-memory organizer-user repository."""
        return self._organizer_users

    async def open(self) -> None:
        """Open the disposable in-memory driver."""
        self.closed = False

    async def close(self) -> None:
        """Close the driver and release its disposable process state."""
        self.closed = True


class DemoDatabase(RelationalDatabase):
    """Expose the direct relational repository over one session-owned driver."""

    @property
    def is_closed(self) -> bool:
        """Return whether the demo driver completed shutdown."""
        driver = self._driver
        return isinstance(driver, DemoDatabaseDriver) and driver.closed


def build_demo_database(settings: AppSettings, *, pbkdf2_iterations: int) -> DemoDatabase:
    """Compose the production repository over an isolated in-memory driver."""
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=pbkdf2_iterations)
    return DemoDatabase(driver, RelationalManifestRepository(driver.committed_store))
