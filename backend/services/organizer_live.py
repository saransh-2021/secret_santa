"""Zero-polling organizer live-update digest calculation and SSE fan-out hub."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from backend.constants import (
    MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
    MAX_ORGANIZER_LIVE_QUEUE_SIZE,
    ORGANIZER_DIGEST_HEX_LENGTH,
    RECEIPT_KINDS,
    RECOVERY_CLAIM_SECONDS,
    WORKER_MIN_ACTIVE_WINDOW_SECONDS,
    WORKER_STALE_MULTIPLIER,
    DatabaseChangeDomain,
    EmailCampaignKind,
    EnvironmentSettingName,
    OrganizerTabKey,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database import (
    DatabaseConfigurationError,
    DatabasePlugin,
    ManifestImmutabilityError,
    ManifestStorageError,
    OrganizerStateFingerprint,
    QueueUnavailableError,
)
from backend.email import email_consumer_active, email_worker_active
from backend.services.campaigns import required_receipt_dispatched_count
from backend.settings import AppSettings

logger = logging.getLogger(__name__)


class OrganizerStreamLimitError(RuntimeError):
    """Raised when one admin session exceeds its concurrent SSE connection cap."""


@dataclass(frozen=True)
class OrganizerLiveSnapshot:
    """Initial opaque tab revision map sent when an organizer SSE stream connects."""

    revisions: dict[str, str]
    server_time: str


@dataclass(frozen=True)
class OrganizerLiveUpdate:
    """Incremental revision map carrying only tabs whose semantic digest changed."""

    revisions: dict[str, str]
    server_time: str


@dataclass(frozen=True)
class SessionEndedSignal:
    """Sentinel delivered to open streams when an admin session logs out or shuts down."""


@dataclass(frozen=True)
class OrganizerLiveUnavailableSignal:
    """Signal a database listener or digest failure and require client reconnection."""

    server_time: str


type LiveStreamItem = OrganizerLiveUpdate | OrganizerLiveUnavailableSignal | SessionEndedSignal


@dataclass(frozen=True)
class OrganizerSubscription:
    """Active subscriber handle pairing the initial snapshot with its bounded queue."""

    initial: OrganizerLiveSnapshot
    queue: asyncio.Queue[LiveStreamItem]


@dataclass(eq=False)
class _Subscriber:
    """Internal per-connection subscriber record keyed by hashed session token."""

    session_key: bytes
    queue: asyncio.Queue[LiveStreamItem]


def _digest_payload(payload: object) -> str:
    """Return a compact deterministic SHA-256 hex digest for JSON-compatible tuples."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:ORGANIZER_DIGEST_HEX_LENGTH]


def _session_digest(token: str) -> bytes:
    """Hash a signed session cookie so raw tokens are never held in hub structures."""
    return hashlib.sha256(token.encode("utf-8")).digest()


def _effective_settings(
    fingerprint: OrganizerStateFingerprint,
    settings: AppSettings,
) -> AppSettings:
    """Apply persisted environment overrides to the active organizer settings."""
    if (
        fingerprint.environment_settings is not None
        and fingerprint.environment_settings.environment == settings.app_env
    ):
        return settings.model_copy(deep=True).apply_environment_settings(
            fingerprint.environment_settings
        )
    return settings


def next_organizer_state_transition_seconds(
    fingerprint: OrganizerStateFingerprint,
    *,
    settings: AppSettings,
    now: datetime | None = None,
) -> float | None:
    """Return the exact delay to the next worker-stale or claim-review transition."""
    observed = now or datetime.now(UTC)
    effective_settings = _effective_settings(fingerprint, settings)
    deadlines: list[datetime] = []
    has_pending_email = any(
        bool(item.get("queued_count", 0)) or bool(item.get("sending_count", 0))
        for item in fingerprint.campaign_progress.values()
    )
    if has_pending_email:
        active_window = max(
            WORKER_MIN_ACTIVE_WINDOW_SECONDS,
            WORKER_STALE_MULTIPLIER * effective_settings.email_worker_poll_seconds,
        )
        active_deadlines = []
        if fingerprint.queue_summary and fingerprint.queue_summary.checked_at:
            active_deadlines.append(
                datetime.fromisoformat(fingerprint.queue_summary.checked_at)
                + timedelta(seconds=active_window)
            )
        if (
            effective_settings.email_worker_plugin is not None
            and effective_settings.email_worker_checked_at is not None
        ):
            active_deadlines.append(
                effective_settings.email_worker_checked_at + timedelta(seconds=active_window)
            )
        future_active_deadlines = [deadline for deadline in active_deadlines if deadline > observed]
        if future_active_deadlines:
            deadlines.append(max(future_active_deadlines))
    for progress in fingerprint.campaign_progress.values():
        if not progress.get("sending_count", 0):
            continue
        recorded_at = progress.get("recorded_at")
        if not isinstance(recorded_at, str):
            continue
        claim_deadline = datetime.fromisoformat(recorded_at) + timedelta(
            seconds=RECOVERY_CLAIM_SECONDS
        )
        if claim_deadline > observed:
            deadlines.append(claim_deadline)
    if not deadlines:
        return None
    return max(0.0, (min(deadlines) - observed).total_seconds())


def compute_organizer_tab_digests(
    fingerprint: OrganizerStateFingerprint,
    *,
    settings: AppSettings,
) -> dict[OrganizerTabKey, str]:
    """Compute the organizer tab digests from plaintext metadata only."""
    effective_settings = _effective_settings(fingerprint, settings)

    manifest = fingerprint.manifest
    draw_id = manifest.draw_id if manifest is not None else None
    manifest_hash = manifest.manifest_hash if manifest is not None else None
    entries = manifest.entries if manifest is not None else []

    dispatched_yes = sum(1 for entry in entries if entry.dispatched is True)
    counts = {
        "total": len(entries),
        "revealed": sum(1 for entry in entries if entry.status == ParticipantStatus.REVEALED),
        "pending": sum(1 for entry in entries if entry.status == ParticipantStatus.PENDING),
        "fallback": sum(1 for entry in entries if entry.status == ParticipantStatus.FALLBACK_SENT),
        "dispatched_yes": dispatched_yes,
        "dispatched_no": sum(1 for entry in entries if entry.dispatched is False),
        "not_dispatched": sum(1 for entry in entries if entry.dispatched is not True),
        "received_yes": sum(1 for entry in entries if entry.received is True),
        "received_no": sum(1 for entry in entries if entry.received is False),
        "not_received": sum(1 for entry in entries if entry.received is not True),
    }

    progress = fingerprint.campaign_progress
    summary = fingerprint.queue_summary
    has_pending_email = bool(progress) and any(
        bool(item.get("queued_count", 0)) or bool(item.get("sending_count", 0))
        for item in progress.values()
    )
    queue_checked_at = (
        datetime.fromisoformat(summary.checked_at) if summary and summary.checked_at else None
    )
    consumer_active = email_consumer_active(
        effective_settings, queue_checked_at
    ) or email_worker_active(effective_settings)
    worker_stale = bool(has_pending_email) and not consumer_active

    overview_campaigns: list[object] = []
    action_campaigns: list[object] = []
    for kind in EmailCampaignKind:
        historical = manifest.deliveries.get(kind) if manifest is not None else None
        active = progress.get(kind, {})
        needs_review = cast(list[str], active.get("needs_review", []))
        failed_active = cast(list[str], active.get("failed", []))
        overview_campaigns.append(
            [
                kind.value,
                len(historical.sent) if historical is not None else 0,
                len(historical.failed) if historical is not None else 0,
                historical.arrival_date_label if historical is not None else "",
                int(cast(int, active.get("queued_count", 0))),
                int(cast(int, active.get("sending_count", 0))),
                int(cast(int, active.get("skipped_count", 0))),
                len(needs_review),
                len(failed_active),
            ]
        )
        action_campaigns.append(
            [
                kind.value,
                list(historical.sent) if historical is not None else [],
                list(historical.failed) if historical is not None else [],
                historical.arrival_date_label if historical is not None else "",
                int(cast(int, active.get("queued_count", 0))),
                int(cast(int, active.get("sending_count", 0))),
                int(cast(int, active.get("skipped_count", 0))),
                list(needs_review),
                list(failed_active),
                bool(active.get("include_revealed", False)),
                str(active.get("arrival_date_label", "")),
            ]
        )

    queue_counts = (
        [
            [
                recovery_kind.value,
                [[state.value, summary.counts[recovery_kind][state]] for state in RecoveryState],
            ]
            for recovery_kind in RecoveryKind
        ]
        if summary is not None
        else []
    )
    review_jobs = (
        [[job.giver_id, job.kind.value, job.draw_id] for job in summary.review_jobs]
        if summary is not None
        else []
    )
    event_view = effective_settings.for_draw(manifest)
    event_meta = [
        event_view.event_title,
        event_view.budget_label,
        event_view.dispatch_date_label,
        event_view.reveal_date_label,
    ]

    receipt_gate: object = 0
    if manifest is not None:
        receipt_sent = any(
            kind in manifest.deliveries and bool(manifest.deliveries[kind].sent)
            for kind in RECEIPT_KINDS
        ) or any(entry.receipt_request is not None for entry in entries)
        min_percent = effective_settings.receipt_min_dispatched_percent
        required_dispatched = required_receipt_dispatched_count(manifest, min_percent)
        if not receipt_sent and dispatched_yes < required_dispatched:
            receipt_gate = [dispatched_yes, required_dispatched, min_percent]

    activity_rows = [
        [
            entry.giver_id,
            entry.status.value,
            entry.reveal_count,
            entry.first_revealed_at,
            entry.last_revealed_at,
            entry.dispatched,
            entry.dispatched_at,
            entry.received,
            entry.received_at,
            entry.dispatch_request.model_dump() if entry.dispatch_request is not None else None,
            entry.receipt_request.model_dump() if entry.receipt_request is not None else None,
        ]
        for entry in entries
    ]

    return {
        OrganizerTabKey.OVERVIEW: _digest_payload(
            [
                draw_id,
                manifest_hash,
                event_meta,
                fingerprint.registration_open,
                len(fingerprint.registration_rows),
                counts,
                overview_campaigns,
                queue_counts,
                len(review_jobs),
                worker_stale,
            ]
        ),
        OrganizerTabKey.ACTIVITY: _digest_payload(
            [
                draw_id,
                manifest_hash,
                activity_rows,
            ]
        ),
        OrganizerTabKey.SETUP: _digest_payload(
            [
                draw_id,
                fingerprint.registration_open,
                len(fingerprint.registration_rows),
                fingerprint.registration_rows,
            ]
        ),
        OrganizerTabKey.EMAIL: _digest_payload(
            [
                draw_id,
                receipt_gate,
                action_campaigns,
                queue_counts,
                review_jobs,
                worker_stale,
            ]
        ),
        OrganizerTabKey.ACTIONS: _digest_payload(
            [
                draw_id,
                manifest_hash,
                [entry.giver_id for entry in entries if entry.status == ParticipantStatus.PENDING],
                [
                    entry.giver_id
                    for entry in entries
                    if entry.status == ParticipantStatus.FALLBACK_SENT
                ],
            ]
        ),
        OrganizerTabKey.SETTINGS: _digest_payload(
            [
                [name.value, str(getattr(effective_settings, name.value, ""))]
                for name in EnvironmentSettingName
            ]
        ),
        OrganizerTabKey.PAIRINGS: _digest_payload([draw_id, manifest_hash]),
        OrganizerTabKey.PAIRING_EDITOR: _digest_payload(
            [
                draw_id,
                manifest_hash,
                [[entry.giver_id, entry.swap_eligible] for entry in entries],
            ]
        ),
        OrganizerTabKey.USERS: _digest_payload(
            {"organizer_users": list(fingerprint.organizer_user_rows)}
        ),
    }


class OrganizerLiveHub:
    """Coordinate autonomous database push notifications across organizer SSE streams."""

    def __init__(
        self,
        *,
        database: DatabasePlugin,
        settings: AppSettings,
        max_connections_per_session: int = MAX_ADMIN_SSE_CONNECTIONS_PER_SESSION,
    ) -> None:
        """Bind the hub to the active database plugin without opening idle listeners."""
        self._database = database
        self._settings = settings
        self._max_per_session = max_connections_per_session
        self._lock = asyncio.Lock()
        self._subscribers: set[_Subscriber] = set()
        self._by_session: dict[bytes, set[_Subscriber]] = {}
        self._reserved_by_session: dict[bytes, int] = {}
        self._last_revisions: dict[OrganizerTabKey, str] | None = None
        self._change_event = asyncio.Event()
        self._driver_stop = asyncio.Event()
        self._driver_ready = asyncio.Event()
        self._driver_task: asyncio.Task[None] | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._next_wakeup_at: float | None = None

    async def read_organizer_digest(self) -> dict[OrganizerTabKey, str]:
        """Read plaintext metadata and schedule the next known semantic deadline."""
        fingerprint = await self._database.read_organizer_state_fingerprint()
        delay = next_organizer_state_transition_seconds(fingerprint, settings=self._settings)
        self._next_wakeup_at = (
            asyncio.get_running_loop().time() + delay if delay is not None else None
        )
        return compute_organizer_tab_digests(fingerprint, settings=self._settings)

    def _on_database_change(self, _domain: DatabaseChangeDomain) -> None:
        """Signal the coalescing pump task whenever a durable database write occurs."""
        self._change_event.set()

    @staticmethod
    def _enqueue_update(subscriber: _Subscriber, item: OrganizerLiveUpdate) -> None:
        """Deliver an incremental update, merging older unread revisions if at capacity."""
        if not subscriber.queue.full():
            subscriber.queue.put_nowait(item)
            return
        merged: dict[str, str] = {}
        terminal: OrganizerLiveUnavailableSignal | SessionEndedSignal | None = None
        while not subscriber.queue.empty():
            queued = subscriber.queue.get_nowait()
            if isinstance(queued, OrganizerLiveUpdate):
                merged.update(queued.revisions)
            else:
                terminal = queued
        if terminal is not None:
            subscriber.queue.put_nowait(terminal)
            return
        merged.update(item.revisions)
        subscriber.queue.put_nowait(
            OrganizerLiveUpdate(revisions=merged, server_time=item.server_time)
        )

    @staticmethod
    def _enqueue_session_ended(subscriber: _Subscriber) -> None:
        """Replace unread updates with immediate session termination."""
        while not subscriber.queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(SessionEndedSignal())

    def _broadcast_unavailable(self) -> None:
        """Terminate every subscriber visibly while preserving earlier logout signals."""
        unavailable = OrganizerLiveUnavailableSignal(server_time=datetime.now(UTC).isoformat())
        for subscriber in tuple(self._subscribers):
            terminal: OrganizerLiveUnavailableSignal | SessionEndedSignal = unavailable
            while not subscriber.queue.empty():
                queued = subscriber.queue.get_nowait()
                if isinstance(queued, SessionEndedSignal):
                    terminal = queued
            subscriber.queue.put_nowait(terminal)

    async def _run_driver_listener(self) -> None:
        """Hold the single shared database subscription while >=1 organizer is connected."""
        try:
            async with self._database.subscribe_changes(self._on_database_change):
                self._driver_ready.set()
                await self._driver_stop.wait()
        except (
            ManifestStorageError,
            QueueUnavailableError,
            DatabaseConfigurationError,
            OSError,
            TimeoutError,
        ):
            self._driver_ready.set()
            logger.warning(
                "Database change listener terminated unexpectedly.",
                exc_info=True,
            )
            self._broadcast_unavailable()
        finally:
            self._driver_ready.set()

    async def _run_pump_loop(self) -> None:
        """Wake on durable changes or one exact semantic deadline, then coalesce digests."""
        while not self._driver_stop.is_set():
            deadline = self._next_wakeup_at
            if deadline is None:
                await self._change_event.wait()
            else:
                delay = max(0.0, deadline - asyncio.get_running_loop().time())
                if delay == 0:
                    await asyncio.sleep(0)
                else:
                    try:
                        async with asyncio.timeout(delay):
                            await self._change_event.wait()
                    except TimeoutError:
                        pass
            if self._driver_stop.is_set():
                break
            await asyncio.sleep(0)
            self._change_event.clear()
            try:
                current = await self.read_organizer_digest()
            except (
                ManifestStorageError,
                ManifestImmutabilityError,
                QueueUnavailableError,
                DatabaseConfigurationError,
            ):
                logger.warning(
                    "Transient storage error while computing organizer live digest.",
                    exc_info=True,
                )
                self._next_wakeup_at = None
                self._broadcast_unavailable()
                continue
            previous = self._last_revisions
            self._last_revisions = dict(current)
            if previous is None:
                continue
            changed = {
                tab.value: digest for tab, digest in current.items() if previous.get(tab) != digest
            }
            if not changed:
                continue
            update = OrganizerLiveUpdate(
                revisions=changed,
                server_time=datetime.now(UTC).isoformat(),
            )
            for subscriber in tuple(self._subscribers):
                self._enqueue_update(subscriber, update)

    async def _stop_background_tasks(self) -> None:
        """Cancel and await the shared listener and pump tasks."""
        self._driver_stop.set()
        self._change_event.set()
        tasks = [task for task in (self._pump_task, self._driver_task) if task is not None]
        self._pump_task = None
        self._driver_task = None
        self._last_revisions = None
        self._next_wakeup_at = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @asynccontextmanager
    async def subscribe(self, session_token: str) -> AsyncIterator[OrganizerSubscription]:
        """Yield a subscriber for a caller-validated session, or reject excess streams.

        Storage errors from the initial read propagate; reserved and active state is cleaned up.
        """
        session_key = _session_digest(session_token)
        reservation_owned = False
        registered = False
        async with self._lock:
            active = len(self._by_session.get(session_key, ()))
            reserved = self._reserved_by_session.get(session_key, 0)
            if active + reserved >= self._max_per_session:
                raise OrganizerStreamLimitError("Too many concurrent organizer live streams.")
            self._reserved_by_session[session_key] = reserved + 1
            reservation_owned = True

        try:
            initial_digests = await self.read_organizer_digest()
            subscriber = _Subscriber(
                session_key=session_key,
                queue=asyncio.Queue(maxsize=MAX_ORGANIZER_LIVE_QUEUE_SIZE),
            )
            async with self._lock:
                self._reserved_by_session[session_key] -= 1
                if self._reserved_by_session[session_key] == 0:
                    del self._reserved_by_session[session_key]
                reservation_owned = False
                session_set = self._by_session.setdefault(session_key, set())
                was_empty = not self._subscribers
                self._subscribers.add(subscriber)
                session_set.add(subscriber)
                registered = True
                if was_empty:
                    self._last_revisions = dict(initial_digests)
                    self._change_event = asyncio.Event()
                    self._driver_stop = asyncio.Event()
                    self._driver_ready = asyncio.Event()
                    self._driver_task = asyncio.create_task(self._run_driver_listener())
                    self._pump_task = asyncio.create_task(self._run_pump_loop())
                elif self._last_revisions is None:
                    self._last_revisions = dict(initial_digests)

            try:
                await self._driver_ready.wait()
                latest_digests = await self.read_organizer_digest()
                async with self._lock:
                    current_revisions = self._last_revisions or dict(latest_digests)
                    if current_revisions == dict(initial_digests):
                        current_revisions = dict(latest_digests)
                        self._last_revisions = current_revisions
                    changed = {
                        tab.value: digest
                        for tab, digest in current_revisions.items()
                        if initial_digests.get(tab) != digest
                    }
                    if changed:
                        self._enqueue_update(
                            subscriber,
                            OrganizerLiveUpdate(
                                revisions=changed,
                                server_time=datetime.now(UTC).isoformat(),
                            ),
                        )
                yield OrganizerSubscription(
                    initial=OrganizerLiveSnapshot(
                        revisions={tab.value: digest for tab, digest in initial_digests.items()},
                        server_time=datetime.now(UTC).isoformat(),
                    ),
                    queue=subscriber.queue,
                )
            finally:
                should_stop = False
                async with self._lock:
                    if registered:
                        self._subscribers.discard(subscriber)
                        owned = self._by_session.get(session_key)
                        if owned is not None:
                            owned.discard(subscriber)
                            if not owned:
                                del self._by_session[session_key]
                        registered = False
                    should_stop = not self._subscribers
                if should_stop:
                    await self._stop_background_tasks()
        finally:
            if reservation_owned:
                async with self._lock:
                    remaining = self._reserved_by_session.get(session_key, 0) - 1
                    if remaining > 0:
                        self._reserved_by_session[session_key] = remaining
                    else:
                        self._reserved_by_session.pop(session_key, None)

    def end_session_streams(self, session_token: str | None) -> None:
        """Signal every open SSE stream belonging to a signed-out admin session."""
        if not session_token:
            return
        session_key = _session_digest(session_token)
        self.end_session_digests((session_key,))

    def end_session_digests(self, session_keys: Iterable[bytes]) -> None:
        """Signal open SSE streams for the supplied session digest keys."""
        for session_key in session_keys:
            for subscriber in tuple(self._by_session.get(session_key, ())):
                self._enqueue_session_ended(subscriber)

    async def shutdown(self) -> None:
        """Close all open streams and stop background database listeners on app exit."""
        for subscriber in tuple(self._subscribers):
            self._enqueue_session_ended(subscriber)
        async with self._lock:
            self._subscribers.clear()
            self._by_session.clear()
            self._reserved_by_session.clear()
        await self._stop_background_tasks()
