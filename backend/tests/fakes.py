"""In-memory doubles for the database plugin contract, Redis and sample draws."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    DatabasePluginName,
    RecoveryKind,
    RecoveryState,
)
from backend.database import (
    CommittedManifestStore,
    DatabaseConfigurationError,
    DatabaseDriver,
    DatabasePluginSpec,
    EmailRequest,
    ManifestOverwriteError,
    ManifestRepository,
    QueueSummary,
    QueueUnavailableError,
    RecoveryQueueRepository,
    StagedDatabase,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.buffer.redis_stage import RedisStagedRepository
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ParticipantInput,
    ProofReport,
    compute_manifest_hash,
)
from backend.settings import AppSettings

MEMORY_DATABASE_URL = "memory://secret-santa"
TEST_MASTER_KEY = "m" * 48
TEST_PBKDF2_ITERATIONS = 1_000
TEST_COOLDOWN_SECONDS = 300


class InMemoryAsyncRedisClient:
    """In-memory async Redis double supporting get, set, delete, rpush, lrange, ltrim, aclose."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.closed = False

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str) -> bool:
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                deleted += 1
            if k in self.lists:
                del self.lists[k]
                deleted += 1
        return deleted

    async def rpush(self, key: str, *values: str) -> int:
        bucket = self.lists.setdefault(key, [])
        bucket.extend(values)
        return len(bucket)

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        bucket = self.lists.get(key, [])
        if not bucket:
            return []
        if end == -1:
            return list(bucket[start:])
        return list(bucket[start : end + 1])

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        bucket = self.lists.get(key, [])
        if not bucket:
            return True
        if start > len(bucket) or (end != -1 and start > end):
            self.lists[key] = []
        elif end == -1:
            self.lists[key] = bucket[start:]
        else:
            self.lists[key] = bucket[start : end + 1]
        return True

    async def aclose(self) -> None:
        self.closed = True


def sample_manifest(draw_id: str = "draw-redis-001", count: int = 5) -> DrawManifest:
    """Build a structurally valid manifest with synthetic ciphertext."""
    entries: list[EncryptedEntry] = []
    for idx in range(count):
        gid = f"p_{idx + 1:03d}"
        entries.append(
            EncryptedEntry(
                giver_id=gid,
                giver_name=f"Participant {idx + 1}",
                giver_email=f"user{idx + 1}@example.com",
                user_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 1:032x}",
                    nonce_hex=f"{idx + 1:024x}",
                    ciphertext_hex="aa" * 64,
                ),
                fallback_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 101:032x}",
                    nonce_hex=f"{idx + 101:024x}",
                    ciphertext_hex="bb" * 64,
                ),
                pin_encrypted_blob=EncryptedBlob(
                    salt_hex=f"{idx + 401:032x}",
                    nonce_hex=f"{idx + 401:024x}",
                    ciphertext_hex="cc" * 16,
                ),
                commitment_salt_hex=f"{idx + 201:032x}",
                match_commitment_hash=f"{idx + 301:064x}",
            )
        )
    proof = ProofReport(
        participant_count=count,
        bijection_verified=True,
        zero_self_matches=True,
        zero_mutual_swaps=True,
        single_cycle_verified=True,
        cycle_length=count,
        user_pin_decrypt_verified=True,
        fallback_key_decrypt_verified=True,
        commitment_hashes_verified=True,
        verified_at="2026-12-01T10:00:00+00:00",
    )
    manifest_hash = compute_manifest_hash(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        entries=entries,
    )
    return DrawManifest(
        draw_id=draw_id,
        environment=AppEnv.TEST,
        created_at="2026-12-01T10:00:00+00:00",
        event_title="Secret Santa 2026",
        budget_label="Rs 500/-",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=proof,
        entries=entries,
        manifest_hash=manifest_hash,
    )


class InMemoryCommittedStore(CommittedManifestStore):
    """Committed storage double that counts primary reads and writes."""

    def __init__(self) -> None:
        self.manifest: DrawManifest | None = None
        self.registrations: list[ParticipantInput] = []
        self.registration_open: bool | None = None
        self.manifest_writes = 0
        self.registration_writes = 0

    async def read_committed_manifest(self) -> DrawManifest | None:
        return self.manifest.model_copy(deep=True) if self.manifest is not None else None

    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        current = self.manifest
        if expected_draw_id is not None and expected_manifest_hash is not None:
            if (
                current is None
                or current.draw_id != expected_draw_id
                or current.manifest_hash != expected_manifest_hash
            ):
                raise ManifestOverwriteError("Active DrawManifest changed concurrently.")
        elif current is not None and not allow_overwrite:
            raise ManifestOverwriteError("Active DrawManifest already exists.")
        self.manifest = manifest.model_copy(deep=True)
        self.manifest_writes += 1

    async def read_committed_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        return list(self.registrations), self.registration_open

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        self.registrations = list(participants)
        self.registration_open = registration_open
        self.registration_writes += 1


@dataclass
class _QueuedRequest:
    state: RecoveryState
    ready_at: int
    expires_at: int
    claim: str | None = None
    pin_digest: str | None = None
    pin_until: int | None = None


class InMemoryRecoveryQueue(RecoveryQueueRepository):
    """Recovery queue double following the same claim, cooldown and consume rules."""

    def __init__(self, *, environment: AppEnv, cooldown_seconds: int) -> None:
        super().__init__(environment=environment, cooldown_seconds=cooldown_seconds)
        self.requests: dict[tuple[str, str, RecoveryKind], _QueuedRequest] = {}
        self.checked: dict[str, int] = {}
        self.available = True

    def _require_available(self) -> None:
        if not self.available:
            raise QueueUnavailableError("Email queue unavailable (test outage).")

    def _expire(self, now: int) -> None:
        self.requests = {k: v for k, v in self.requests.items() if v.expires_at > now}

    @staticmethod
    def _ready(row: _QueuedRequest, now: int, retry_failed: bool) -> bool:
        states = {RecoveryState.PENDING}
        if retry_failed:
            states |= {RecoveryState.FAILED, RecoveryState.SENDING}
        return row.state in states and row.ready_at <= now < row.expires_at

    async def check_in(self, manifest: DrawManifest) -> None:
        self._require_available()
        now = int(time.time())
        self.checked = {
            k: v for k, v in self.checked.items() if v >= now - RECOVERY_QUEUE_TTL_SECONDS
        }
        self.checked[self.scope(manifest)] = now

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        counts = {kind: dict.fromkeys(RecoveryState, 0) for kind in RecoveryKind}
        oldest: int | None = None
        for (row_scope, _, kind), row in self.requests.items():
            if row_scope != scope or row.expires_at <= now:
                continue
            state = row.state
            if state == RecoveryState.SENDING and row.ready_at <= now:
                state = RecoveryState.FAILED
            counts[kind][state] += 1
            if state == RecoveryState.PENDING:
                oldest = row.ready_at if oldest is None else min(oldest, row.ready_at)
        checked_at = self.checked.get(scope)
        return QueueSummary(
            counts,
            timedelta(seconds=max(0, now - oldest)) if oldest is not None else None,
            datetime.fromtimestamp(checked_at, UTC).isoformat() if checked_at is not None else None,
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        self._require_available()
        now = int(time.time())
        self._expire(now)
        if giver_id is None:
            return False
        key = (self.scope(manifest), giver_id, kind)
        row = self.requests.get(key)
        if row is not None and not (row.state == RecoveryState.SENT and row.ready_at <= now):
            return False
        fresh = _QueuedRequest(RecoveryState.PENDING, now, now + RECOVERY_QUEUE_TTL_SECONDS)
        if row is not None:
            fresh.pin_digest, fresh.pin_until = row.pin_digest, row.pin_until
        self.requests[key] = fresh
        return True

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        ready = sorted(
            (row.ready_at, giver_id, kind)
            for (row_scope, giver_id, kind), row in self.requests.items()
            if row_scope == scope and self._ready(row, now, retry_failed)
        )
        return [EmailRequest(scope, giver, kind) for _, giver, kind in ready][:RECOVERY_BATCH_SIZE]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        self._require_available()
        now = int(time.time())
        row = self.requests.get((job.scope, job.giver_id, job.kind))
        if row is None or not self._ready(row, now, retry_failed):
            return None
        row.state = RecoveryState.SENDING
        row.claim = uuid4().hex
        row.ready_at = now + RECOVERY_CLAIM_SECONDS
        return row.claim

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        self._require_available()
        now = int(time.time())
        for row in self.requests.values():
            if row.claim == claim:
                row.state = RecoveryState.SENT if sent else RecoveryState.FAILED
                row.claim = None
                row.ready_at = now + self.cooldown_seconds
                row.expires_at = now + RECOVERY_QUEUE_TTL_SECONDS
                if sent and token:
                    row.pin_digest = hashlib.sha256(token.encode()).hexdigest()
                    row.pin_until = pin_until
                return
        raise QueueUnavailableError("Email request ownership changed.")

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        self._require_available()
        now = int(time.time())
        digest = hashlib.sha256(token.encode()).hexdigest()
        scope = self.scope(manifest)
        for (row_scope, giver_id, kind), row in self.requests.items():
            if (
                row_scope == scope
                and kind == RecoveryKind.PIN
                and row.pin_digest == digest
                and row.pin_until is not None
                and row.pin_until > now
            ):
                row.pin_digest = None
                row.pin_until = None
                return giver_id
        return None


class InMemoryDriver(DatabaseDriver):
    """Driver double holding committed state in process memory."""

    def __init__(
        self,
        *,
        environment: AppEnv = AppEnv.TEST,
        queue: RecoveryQueueRepository | None = None,
    ) -> None:
        self.store = InMemoryCommittedStore()
        self.queue = queue or InMemoryRecoveryQueue(
            environment=environment, cooldown_seconds=TEST_COOLDOWN_SECONDS
        )
        self.open_calls = 0
        self.close_calls = 0

    @property
    def committed_store(self) -> InMemoryCommittedStore:
        return self.store

    @property
    def recovery_queue(self) -> RecoveryQueueRepository:
        return self.queue

    async def open(self) -> None:
        self.open_calls += 1

    async def close(self) -> None:
        self.close_calls += 1


def make_staged_repository(
    store: CommittedManifestStore,
    *,
    redis_client: InMemoryAsyncRedisClient | None = None,
    flush_interval_seconds: float = 180.0,
) -> ManifestRepository:
    """Wrap a committed store with the Redis or in-memory stage buffer."""
    if redis_client is None:
        return InMemoryStagedRepository(store, flush_interval_seconds=flush_interval_seconds)
    return RedisStagedRepository(
        store,
        redis_url="redis://test",
        environment=AppEnv.TEST,
        master_encryption_key=TEST_MASTER_KEY,
        redis_client=redis_client,
        pbkdf2_iterations=TEST_PBKDF2_ITERATIONS,
        flush_interval_seconds=flush_interval_seconds,
    )


class InMemoryDatabasePlugin(StagedDatabase):
    """Fully in-memory DatabasePlugin for route, service and contract tests."""

    def __init__(
        self,
        *,
        driver: InMemoryDriver | None = None,
        redis_client: InMemoryAsyncRedisClient | None = None,
        flush_interval_seconds: float = 180.0,
    ) -> None:
        self.driver = driver or InMemoryDriver()
        super().__init__(
            self.driver,
            make_staged_repository(
                self.driver.store,
                redis_client=redis_client,
                flush_interval_seconds=flush_interval_seconds,
            ),
        )


def database_with(
    manifests: ManifestRepository, queue: RecoveryQueueRepository | None = None
) -> StagedDatabase:
    """Serve an existing repository (and optional queue) through the DatabasePlugin API."""
    return StagedDatabase(InMemoryDriver(queue=queue), manifests)


def _validate_memory_url(url: str) -> None:
    if url != MEMORY_DATABASE_URL:
        raise DatabaseConfigurationError("DATABASE_URL is not a memory:// URL.")


def _build_memory_driver(settings: AppSettings) -> DatabaseDriver:
    return InMemoryDriver(environment=settings.app_env)


PLUGIN_SPEC = DatabasePluginSpec(
    name=DatabasePluginName.POSTGRES,
    validate_url=_validate_memory_url,
    build_driver=_build_memory_driver,
)
