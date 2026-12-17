"""In-memory doubles for the database plugin contract, Redis and sample draws."""

from __future__ import annotations

import copy
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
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
from backend.database.exceptions import CLAIM_LOST_MESSAGE
from backend.database.interface import pin_digest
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
_MONGO_ID = "_id"
_FAKE_MONGO_VERSION = "7.0.0"


def _mongo_matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    """Equality plus the $in/$lt/$lte/$gt operators the mongodb plugin uses."""
    for field, condition in query.items():
        value = document.get(field)
        if not isinstance(condition, dict):
            if value != condition:
                return False
            continue
        for operator, operand in condition.items():
            if operator == "$in" and value not in operand:
                return False
            if value is None and operator in {"$lt", "$lte", "$gt"}:
                return False
            if operator == "$lt" and not value < operand:
                return False
            if operator == "$lte" and not value <= operand:
                return False
            if operator == "$gt" and not value > operand:
                return False
    return True


@dataclass(frozen=True)
class _FakeUpdateResult:
    matched_count: int


class FakeAsyncMongoCursor:
    """find() cursor supporting sort, limit and async iteration."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self._documents = documents

    def sort(self, keys: list[tuple[str, int]]) -> FakeAsyncMongoCursor:
        for field, direction in reversed(keys):
            self._documents.sort(key=lambda doc: doc[field], reverse=direction < 0)
        return self

    def limit(self, count: int) -> FakeAsyncMongoCursor:
        self._documents = self._documents[:count]
        return self

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        for document in self._documents:
            yield copy.deepcopy(document)


class FakeAsyncMongoCollection:
    """Single-process stand-in for an AsyncCollection; each call is atomic."""

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}
        self.created_indexes: list[Any] = []

    async def index_information(self) -> dict[str, Any]:
        return {"_id_": {"key": [(_MONGO_ID, 1)]}}

    async def create_indexes(self, indexes: list[Any]) -> list[str]:
        self.created_indexes.extend(indexes)
        return [index.document["name"] for index in indexes]

    def _matching(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return [doc for doc in self.documents.values() if _mongo_matches(doc, query)]

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        found = self._matching(query)
        return copy.deepcopy(found[0]) if found else None

    def find(self, query: dict[str, Any]) -> FakeAsyncMongoCursor:
        return FakeAsyncMongoCursor(self._matching(query))

    async def insert_one(self, document: dict[str, Any]) -> None:
        if document[_MONGO_ID] in self.documents:
            raise DuplicateKeyError("E11000 duplicate key", 11000)
        self.documents[document[_MONGO_ID]] = copy.deepcopy(document)

    async def replace_one(
        self, query: dict[str, Any], document: dict[str, Any], *, upsert: bool = False
    ) -> _FakeUpdateResult:
        found = self._matching(query)
        if found or upsert:
            self.documents[document[_MONGO_ID]] = copy.deepcopy(document)
        return _FakeUpdateResult(len(found[:1]))

    async def update_one(
        self, query: dict[str, Any], update: dict[str, Any], *, upsert: bool = False
    ) -> _FakeUpdateResult:
        found = self._matching(query)
        if found:
            found[0].update(copy.deepcopy(update["$set"]))
        elif upsert:
            self.documents[query[_MONGO_ID]] = {**query, **copy.deepcopy(update["$set"])}
        return _FakeUpdateResult(len(found[:1]))

    async def find_one_and_update(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        return_document: bool = ReturnDocument.BEFORE,
    ) -> dict[str, Any] | None:
        found = self._matching(query)
        if not found:
            return None
        before = copy.deepcopy(found[0])
        found[0].update(copy.deepcopy(update["$set"]))
        return copy.deepcopy(found[0]) if return_document else before

    async def delete_many(self, query: dict[str, Any]) -> None:
        for document in self._matching(query):
            del self.documents[document[_MONGO_ID]]


class _FakeMongoClient:
    def append_metadata(self, metadata: object) -> None:
        _ = metadata


class FakeAsyncMongoDatabase:
    """Just enough of an AsyncDatabase for init_beanie and the mongodb plugin."""

    def __init__(self) -> None:
        self.client = _FakeMongoClient()
        self.collections: dict[str, FakeAsyncMongoCollection] = {}

    def __getitem__(self, name: str) -> FakeAsyncMongoCollection:
        return self.collections.setdefault(name, FakeAsyncMongoCollection())

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        _ = command
        return {"version": _FAKE_MONGO_VERSION}

    async def list_collection_names(self, **_: object) -> list[str]:
        return list(self.collections)


class InMemoryAsyncRedisClient:
    """In-memory async Redis double: get, set, delete, rpush, llen, lrange, ltrim, aclose."""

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

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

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
        rows: list[tuple[str, str, int, int]] = []
        for (row_scope, _, kind), row in self.requests.items():
            if row_scope != scope or row.expires_at <= now:
                continue
            state = row.state
            if state == RecoveryState.SENDING and row.ready_at <= now:
                state = RecoveryState.FAILED
            rows.append((kind, state, 1, row.ready_at))
        return QueueSummary.from_rows(rows, now=now, checked_at=self.checked.get(scope))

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
                    row.pin_digest = pin_digest(token)
                    row.pin_until = pin_until
                return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        self._require_available()
        now = int(time.time())
        digest = pin_digest(token)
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
        store: InMemoryCommittedStore | None = None,
        queue: RecoveryQueueRepository | None = None,
    ) -> None:
        self.store = store or InMemoryCommittedStore()
        self.queue = queue or InMemoryRecoveryQueue(
            environment=environment, cooldown_seconds=TEST_COOLDOWN_SECONDS
        )
        self.open_calls = 0
        self.close_calls = 0

    def fresh_repository(self) -> InMemoryStagedRepository:
        """A new staged repository over the shared store, as a separate process would see."""
        return InMemoryStagedRepository(self.store)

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
    flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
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
    """Fully in-memory DatabasePlugin for route, service and contract tests.

    Several plugins built on one driver behave like separate processes sharing a database.
    """

    def __init__(
        self,
        *,
        driver: InMemoryDriver | None = None,
        manifests: ManifestRepository | None = None,
        redis_client: InMemoryAsyncRedisClient | None = None,
        flush_interval_seconds: float = STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    ) -> None:
        self.driver = driver or InMemoryDriver()
        super().__init__(
            self.driver,
            manifests
            or make_staged_repository(
                self.driver.store,
                redis_client=redis_client,
                flush_interval_seconds=flush_interval_seconds,
            ),
        )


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
