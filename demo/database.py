"""Encrypted, disposable in-memory database plugin for the local demo."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    RecoveryKind,
    RecoveryState,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.envelope_store import (
    EnvelopeManifestStore,
    ManifestValues,
    RegistrationValues,
)
from backend.database.envelopes import EnvelopeCodec
from backend.database.exceptions import (
    CLAIM_LOST_MESSAGE,
    ManifestOverwriteError,
    QueueUnavailableError,
)
from backend.database.interface import (
    DatabaseDriver,
    EmailRequest,
    QueueSummary,
    RecoveryQueueRepository,
    pin_digest,
)
from backend.database.registry import StagedDatabase
from backend.models.domain import DrawManifest, EnvironmentSettings
from backend.settings import AppSettings


class DemoCommittedStore(EnvelopeManifestStore):
    """Keep encrypted draw and signup envelopes in process memory only."""

    def __init__(self, settings: AppSettings, *, pbkdf2_iterations: int) -> None:
        """Bind one isolated store to the demo environment and session key."""
        super().__init__(
            settings.app_env,
            EnvelopeCodec(
                settings.master_encryption_key.get_secret_value(),
                iterations=pbkdf2_iterations,
            ),
        )
        self._lock = asyncio.Lock()
        self._manifest: ManifestValues | None = None
        self._registrations: RegistrationValues | None = None
        self._environment_settings: EnvironmentSettings | None = None

    @property
    def manifest_envelope(self) -> str | None:
        """Expose the stored envelope for encryption contract tests."""
        return self._manifest.encrypted_envelope if self._manifest else None

    async def _read_manifest_envelope(self) -> str | None:
        """Return the stored encrypted draw row."""
        async with self._lock:
            return self._manifest.encrypted_envelope if self._manifest else None

    async def _insert_manifest(self, values: ManifestValues) -> None:
        """Insert the first draw or refuse a silent replacement."""
        async with self._lock:
            if self._manifest is not None:
                raise ManifestOverwriteError("Active DrawManifest already exists.")
            self._manifest = values

    async def _upsert_manifest(self, values: ManifestValues) -> None:
        """Replace the active encrypted draw."""
        async with self._lock:
            self._manifest = values

    async def _compare_and_set_manifest(
        self,
        values: ManifestValues,
        *,
        expected_draw_id: str,
        expected_manifest_hash: str,
        expected_envelope: str | None,
    ) -> bool:
        """Replace the row only when its draw id, hash and changed envelope still match."""
        async with self._lock:
            current = self._manifest
            if (
                current is None
                or current.draw_id != expected_draw_id
                or current.manifest_hash != expected_manifest_hash
                or (
                    expected_envelope is not None
                    and current.encrypted_envelope != expected_envelope
                )
            ):
                return False
            self._manifest = values
            return True

    async def _read_registrations_envelope(self) -> str | None:
        """Return the stored encrypted signup row."""
        async with self._lock:
            return self._registrations.encrypted_envelope if self._registrations else None

    async def _upsert_registrations(self, values: RegistrationValues) -> None:
        """Replace the encrypted signup row and registration-open flag."""
        async with self._lock:
            self._registrations = values

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Return the latest runtime settings row, when one has been stored."""
        async with self._lock:
            return self._environment_settings

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Persist a settings row, refusing a compare-and-set update after it changed."""
        async with self._lock:
            current = self._environment_settings
            if (
                expected_updated_at is not None
                and current is not None
                and current.updated_at != expected_updated_at
            ):
                raise ManifestOverwriteError(
                    "Environment settings changed concurrently; refusing stale write."
                )
            self._environment_settings = settings


@dataclass(slots=True)
class _QueueRow:
    """One bounded recovery intent row."""

    scope: str
    giver_id: str
    kind: RecoveryKind
    state: RecoveryState
    ready_at: int
    expires_at: int
    claim: str | None = None
    token_digest: str | None = None
    pin_until: int | None = None


class DemoRecoveryQueue(RecoveryQueueRepository):
    """Atomic in-memory recovery queue with the production lifecycle contract."""

    def __init__(self, settings: AppSettings) -> None:
        """Start with an empty queue bound to this demo environment."""
        super().__init__(
            environment=settings.app_env,
            cooldown_seconds=settings.recovery_email_cooldown_seconds,
        )
        self._lock = asyncio.Lock()
        self._rows: dict[tuple[str, str, RecoveryKind], _QueueRow] = {}
        self._worker_checks: dict[str, int] = {}

    @staticmethod
    def _ready(row: _QueueRow, now: int, *, retry_failed: bool) -> bool:
        """Return whether one request is ready for the requested worker mode."""
        if row.expires_at <= now or row.ready_at > now:
            return False
        return row.state is RecoveryState.PENDING or (
            retry_failed and row.state in {RecoveryState.FAILED, RecoveryState.SENDING}
        )

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record a worker poll for this draw."""
        now = int(time.time())
        async with self._lock:
            self._worker_checks[self.scope(manifest)] = now

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Group active rows by kind and effective state."""
        now = int(time.time())
        scope = self.scope(manifest)
        grouped: dict[tuple[RecoveryKind, RecoveryState], list[int]] = {}
        async with self._lock:
            for row in self._rows.values():
                if row.scope != scope or row.expires_at <= now:
                    continue
                effective = row.state
                if row.state is RecoveryState.SENDING and row.ready_at <= now:
                    effective = RecoveryState.FAILED
                bucket = grouped.setdefault((row.kind, effective), [])
                bucket.append(row.ready_at)
            checked_at = self._worker_checks.get(scope)
        rows = (
            (kind.value, state.value, len(ready_times), min(ready_times))
            for (kind, state), ready_times in grouped.items()
        )
        return QueueSummary.from_rows(rows, now=now, checked_at=checked_at)

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Insert a new intent or requeue a sent intent after its cooldown."""
        if giver_id is None:
            return False
        now = int(time.time())
        scope = self.scope(manifest)
        key = (scope, giver_id, kind)
        async with self._lock:
            self._rows = {
                row_key: row for row_key, row in self._rows.items() if row.expires_at > now
            }
            existing = self._rows.get(key)
            if existing is not None and (
                existing.state is not RecoveryState.SENT or existing.ready_at > now
            ):
                return False
            self._rows[key] = _QueueRow(
                scope=scope,
                giver_id=giver_id,
                kind=kind,
                state=RecoveryState.PENDING,
                ready_at=now,
                expires_at=now + RECOVERY_QUEUE_TTL_SECONDS,
            )
            return True

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return one oldest-first batch of ready request identifiers."""
        now = int(time.time())
        scope = self.scope(manifest)
        async with self._lock:
            ready = [
                row
                for row in self._rows.values()
                if row.scope == scope and self._ready(row, now, retry_failed=retry_failed)
            ]
            ready.sort(key=lambda row: (row.ready_at, row.giver_id, row.kind.value))
            return [
                EmailRequest(row.scope, row.giver_id, row.kind)
                for row in ready[:RECOVERY_BATCH_SIZE]
            ]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Atomically reserve a ready job for one worker."""
        now = int(time.time())
        key = (job.scope, job.giver_id, job.kind)
        async with self._lock:
            row = self._rows.get(key)
            if row is None or not self._ready(row, now, retry_failed=retry_failed):
                return None
            claim = uuid4().hex
            row.state = RecoveryState.SENDING
            row.claim = claim
            row.ready_at = now + RECOVERY_CLAIM_SECONDS
            return claim

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        """Release one owned claim, retaining only a sent token digest."""
        now = int(time.time())
        values = self.finish_values(sent=sent, token=token, pin_until=pin_until, now=now)
        async with self._lock:
            row = next((item for item in self._rows.values() if item.claim == claim), None)
            if row is None:
                raise QueueUnavailableError(CLAIM_LOST_MESSAGE)
            ready_at = values["ready_at"]
            expires_at = values["expires_at"]
            if not isinstance(ready_at, int) or not isinstance(expires_at, int):
                raise TypeError("Recovery queue timing values must be integers.")
            row.state = RecoveryState(str(values["state"]))
            row.claim = None
            row.ready_at = ready_at
            row.expires_at = expires_at
            digest = values.get("pin_digest")
            row.token_digest = str(digest) if isinstance(digest, str) else None
            until = values.get("pin_until")
            row.pin_until = int(until) if isinstance(until, int) else None

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use an unexpired PIN token digest exactly once."""
        now = int(time.time())
        digest = pin_digest(token)
        scope = self.scope(manifest)
        async with self._lock:
            for row in self._rows.values():
                if (
                    row.scope == scope
                    and row.kind is RecoveryKind.PIN
                    and row.token_digest == digest
                    and row.pin_until is not None
                    and row.pin_until > now
                ):
                    row.token_digest = None
                    row.pin_until = None
                    return row.giver_id
        return None


class DemoDatabaseDriver(DatabaseDriver):
    """Own the committed envelope store and recovery queue for one demo process."""

    def __init__(self, settings: AppSettings, *, pbkdf2_iterations: int) -> None:
        """Create one in-memory store and queue using session-owned settings."""
        self._store = DemoCommittedStore(settings, pbkdf2_iterations=pbkdf2_iterations)
        self._queue = DemoRecoveryQueue(settings)
        self.closed = False

    @property
    def committed_store(self) -> DemoCommittedStore:
        """Return the encrypted committed row store."""
        return self._store

    @property
    def recovery_queue(self) -> DemoRecoveryQueue:
        """Return the in-memory participant request queue."""
        return self._queue

    async def open(self) -> None:
        """Open the in-memory driver."""
        self.closed = False

    async def close(self) -> None:
        """Release the in-memory driver; process memory is disposable."""
        self.closed = True


class DemoStagedDatabase(StagedDatabase):
    """Expose the staged repository plus its session-owned settings store."""

    @property
    def is_closed(self) -> bool:
        """Report whether the session-owned driver has completed shutdown."""
        driver = self._driver
        if not isinstance(driver, DemoDatabaseDriver):
            return False
        return driver.closed

    @property
    def environment_settings(self) -> DemoCommittedStore:
        """Return the durable settings rows owned by the demo driver."""
        driver = self._driver
        if not isinstance(driver, DemoDatabaseDriver):
            raise TypeError("Demo database requires DemoDatabaseDriver.")
        return driver.committed_store


def build_demo_database(settings: AppSettings, *, pbkdf2_iterations: int) -> DemoStagedDatabase:
    """Compose the production stage buffer over the isolated in-memory driver."""
    driver = DemoDatabaseDriver(settings, pbkdf2_iterations=pbkdf2_iterations)
    manifests = InMemoryStagedRepository(
        driver.committed_store,
        flush_interval_seconds=settings.storage_flush_interval_seconds,
    )
    return DemoStagedDatabase(driver, manifests)
