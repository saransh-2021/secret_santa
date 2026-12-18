"""In-memory doubles for the database plugin contract, Redis and sample draws."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from backend.constants import (
    DISPATCH_KINDS,
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    AppEnv,
    DatabasePluginName,
    EmailCampaignKind,
    EmailDeliveryMode,
    EmailReviewAction,
    EmailWorkerPlugin,
    RecoveryKind,
    RecoveryState,
)
from backend.database import (
    CampaignConflictError,
    CommittedManifestStore,
    DatabaseConfigurationError,
    DatabaseDriver,
    DatabasePluginSpec,
    EmailRequest,
    LegacyCommittedManifestStore,
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    QueueSummary,
    QueueUnavailableError,
    RecoveryQueueRepository,
    StagedDatabase,
)
from backend.database.buffer.in_memory import InMemoryStagedRepository
from backend.database.buffer.redis_stage import RedisStagedRepository
from backend.database.exceptions import CLAIM_LOST_MESSAGE
from backend.database.interface import EmailJobKind, pin_digest, utc_now_milliseconds
from backend.database.mutations import (
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.email import EmailPlugin, PartialDeliveryError
from backend.models.domain import (
    CampaignDelivery,
    DispatchRequest,
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    EnvironmentSettings,
    ParticipantInput,
    ProofReport,
    compute_manifest_hash,
)
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings

MEMORY_DATABASE_URL = "memory://secret-santa"
TEST_MASTER_KEY = "m" * 48
TEST_PBKDF2_ITERATIONS = 1_000
TEST_COOLDOWN_SECONDS = 300
_MONGO_ID = "_id"
_FAKE_MONGO_VERSION = "7.0.0"


class InMemoryEmailPlugin(EmailPlugin):
    """In-memory immediate email double recording each submitted batch."""

    name = "memory"
    label = "In-memory email"
    action_label = "Send via in-memory email"
    delivery_mode = EmailDeliveryMode.WEBHOOK

    def __init__(self, *, failed_indexes: Sequence[int] = ()) -> None:
        """Start with an optional stable list of failed zero-based indexes."""
        self.failed_indexes = tuple(failed_indexes)
        self.sent_batches: list[tuple[PreparedEmail, ...]] = []

    async def send_messages(self, messages: Sequence[PreparedEmail]) -> int:
        """Record a batch and return or partially fail deterministically."""
        batch = tuple(messages)
        self.sent_batches.append(batch)
        failed = [index for index in self.failed_indexes if 0 <= index < len(batch)]
        if failed:
            raise PartialDeliveryError(len(batch), failed)
        return len(batch)


def _mongo_matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    """Match the MongoDB query operators exercised by the storage contract."""
    for field, condition in query.items():
        if field == "$or":
            if not any(_mongo_matches(document, branch) for branch in condition):
                return False
            continue
        if field == "$and":
            if not all(_mongo_matches(document, branch) for branch in condition):
                return False
            continue
        value = document.get(field)
        if not isinstance(condition, dict) or not any(
            str(key).startswith("$") for key in condition
        ):
            if value != condition:
                return False
            continue
        for operator, operand in condition.items():
            if operator == "$in" and value not in operand:
                return False
            if operator == "$nin" and value in operand:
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
    """Imitate a pymongo update result: only the matched count is kept."""

    matched_count: int


class FakeAsyncMongoCursor:
    """find() cursor supporting sort, limit and async iteration."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        """Hold the matching documents this cursor will return."""
        self._documents = documents

    def sort(self, keys: list[tuple[str, int]]) -> FakeAsyncMongoCursor:
        """Imitate cursor.sort: order the documents by each (field, direction) pair."""
        for field, direction in reversed(keys):
            self._documents.sort(key=lambda doc: doc[field], reverse=direction < 0)
        return self

    def limit(self, count: int) -> FakeAsyncMongoCursor:
        """Imitate cursor.limit: keep only the first count documents."""
        self._documents = self._documents[:count]
        return self

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        """Yield a copy of each document so callers cannot change the stored ones."""
        for document in self._documents:
            yield copy.deepcopy(document)


class FakeAsyncMongoCollection:
    """Single-process stand-in for an AsyncCollection; each call is atomic."""

    def __init__(self) -> None:
        """Start with no documents and no recorded index requests."""
        self.documents: dict[str, dict[str, Any]] = {}
        self.created_indexes: list[Any] = []

    @staticmethod
    def _document_key(value: object) -> str:
        """Canonicalize string and compound MongoDB _id values for the in-memory map."""
        if isinstance(value, dict):
            return json.dumps(value, sort_keys=True, separators=(",", ":"))
        return str(value)

    async def index_information(self) -> dict[str, Any]:
        """Imitate index_information: report only the default _id index."""
        return {"_id_": {"key": [(_MONGO_ID, 1)]}}

    async def create_indexes(self, indexes: list[Any]) -> list[str]:
        """Imitate create_indexes: record the models and return their names."""
        self.created_indexes.extend(indexes)
        return [index.document["name"] for index in indexes]

    def _matching(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the stored documents (not copies) that match the query."""
        return [doc for doc in self.documents.values() if _mongo_matches(doc, query)]

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        """Imitate find_one: return a copy of the first match, or None."""
        found = self._matching(query)
        return copy.deepcopy(found[0]) if found else None

    def find(self, query: dict[str, Any]) -> FakeAsyncMongoCursor:
        """Imitate find: return a cursor over the matching documents."""
        return FakeAsyncMongoCursor(self._matching(query))

    async def insert_one(self, document: dict[str, Any]) -> None:
        """Imitate insert_one: store a copy, or raise DuplicateKeyError if _id exists."""
        key = self._document_key(document[_MONGO_ID])
        if key in self.documents:
            raise DuplicateKeyError("E11000 duplicate key", 11000)
        self.documents[key] = copy.deepcopy(document)

    async def replace_one(
        self, query: dict[str, Any], document: dict[str, Any], *, upsert: bool = False
    ) -> _FakeUpdateResult:
        """Imitate replace_one: replace the match, or insert when upsert is set."""
        found = self._matching(query)
        if found or upsert:
            self.documents[self._document_key(document[_MONGO_ID])] = copy.deepcopy(document)
        return _FakeUpdateResult(len(found[:1]))

    async def update_one(
        self, query: dict[str, Any], update: dict[str, Any], *, upsert: bool = False
    ) -> _FakeUpdateResult:
        """Imitate update_one with $set: update the first match, or upsert a new one."""
        found = self._matching(query)
        if found:
            found[0].update(copy.deepcopy(update["$set"]))
        elif upsert:
            key = self._document_key(query[_MONGO_ID])
            self.documents[key] = {**query, **copy.deepcopy(update["$set"])}
        return _FakeUpdateResult(len(found[:1]))

    async def find_one_and_update(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        *,
        return_document: bool = ReturnDocument.BEFORE,
    ) -> dict[str, Any] | None:
        """Imitate find_one_and_update with $set: return the document before or after."""
        found = self._matching(query)
        if not found:
            return None
        before = copy.deepcopy(found[0])
        found[0].update(copy.deepcopy(update["$set"]))
        return copy.deepcopy(found[0]) if return_document else before

    async def delete_many(self, query: dict[str, Any]) -> None:
        """Imitate delete_many: remove every document that matches the query."""
        for document in self._matching(query):
            del self.documents[self._document_key(document[_MONGO_ID])]


class _FakeMongoClient:
    """Imitate the pymongo client that init_beanie touches."""

    def append_metadata(self, metadata: object) -> None:
        """Imitate append_metadata: accept the driver metadata and ignore it."""
        _ = metadata


class FakeAsyncMongoDatabase:
    """Just enough of an AsyncDatabase for init_beanie and the mongodb plugin."""

    def __init__(self) -> None:
        """Start with a fake client and no collections."""
        self.client = _FakeMongoClient()
        self.collections: dict[str, FakeAsyncMongoCollection] = {}

    def __getitem__(self, name: str) -> FakeAsyncMongoCollection:
        """Return the named collection, creating an empty one on first use."""
        return self.collections.setdefault(name, FakeAsyncMongoCollection())

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        """Imitate db.command: ignore the command and report a fixed server version."""
        _ = command
        return {"version": _FAKE_MONGO_VERSION}

    async def list_collection_names(self, **_: object) -> list[str]:
        """Imitate list_collection_names: return the names created so far."""
        return list(self.collections)


class InMemoryAsyncRedisClient:
    """In-memory async Redis double: get, set, delete, rpush, llen, lrange, ltrim, aclose."""

    def __init__(self) -> None:
        """Start with empty key-value and list stores, not closed."""
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.closed = False

    async def get(self, key: str) -> str | None:
        """Imitate Redis GET: return the stored string, or None."""
        return self.kv.get(key)

    async def set(self, key: str, value: str) -> bool:
        """Imitate Redis SET: store the string and report success."""
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        """Imitate Redis DEL: remove the keys and return how many were removed."""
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
        """Imitate Redis RPUSH: append the values and return the new list length."""
        bucket = self.lists.setdefault(key, [])
        bucket.extend(values)
        return len(bucket)

    async def llen(self, key: str) -> int:
        """Imitate Redis LLEN: return the length of the list, or 0."""
        return len(self.lists.get(key, []))

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        """Imitate Redis LRANGE: return the inclusive slice; end -1 means to the end."""
        bucket = self.lists.get(key, [])
        if not bucket:
            return []
        if end == -1:
            return list(bucket[start:])
        return list(bucket[start : end + 1])

    async def ltrim(self, key: str, start: int, end: int) -> bool:
        """Imitate Redis LTRIM: keep only the inclusive slice; end -1 means to the end."""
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
        """Imitate aclose: mark the client as closed."""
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


class InMemoryCommittedStore(CommittedManifestStore, LegacyCommittedManifestStore):
    """Committed storage double with focused operations and legacy compatibility."""

    def __init__(self) -> None:
        """Start with no persisted rows and zero write counts."""
        self.manifest: DrawManifest | None = None
        self.registrations: list[ParticipantInput] = []
        self.registration_open: bool | None = None
        self.environment_settings: EnvironmentSettings | None = None
        self.manifest_writes = 0
        self.registration_writes = 0
        self.settings_writes = 0

    async def read_active_draw(self) -> DrawManifest | None:
        """Assemble the active draw from its committed rows."""
        return await self.read_committed_manifest()

    async def create_draw(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> None:
        """Create the active draw, allowing replacement only when requested."""
        await self.write_committed_manifest(manifest, allow_overwrite=force_reinitialize)

    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Apply and conditionally persist one reveal."""
        current = await self.read_committed_manifest()
        if current is None or current.draw_id != draw_id:
            raise ManifestOverwriteError("The active draw changed before the reveal write.")
        updated, entry = apply_reveal_mutation(current, giver_id, revealed_at_iso)
        await self.write_committed_manifest(
            updated,
            expected_draw_id=current.draw_id,
            expected_manifest_hash=current.manifest_hash,
        )
        return entry

    async def record_dispatch(
        self,
        draw_id: str,
        giver_id: str,
        *,
        dispatched: bool,
        updated_at_iso: str,
    ) -> EncryptedEntry:
        """Apply and conditionally persist one dispatch answer."""
        current = await self.read_committed_manifest()
        if current is None or current.draw_id != draw_id:
            raise ManifestOverwriteError("The active draw changed before the dispatch write.")
        updated, entry = apply_dispatch_status_mutation(
            current,
            giver_id,
            dispatched=dispatched,
            updated_at_iso=updated_at_iso,
            email_draw_id=draw_id,
        )
        if updated is not current:
            await self.write_committed_manifest(
                updated,
                expected_draw_id=current.draw_id,
                expected_manifest_hash=current.manifest_hash,
            )
        return entry

    async def record_campaign_result(
        self,
        draw_id: str,
        kind: EmailCampaignKind,
        delivery: CampaignDelivery,
        *,
        previous: CampaignDelivery | None = None,
        manual: bool = False,
    ) -> None:
        """Persist campaign outcomes and the participant fields they control."""
        current = await self.read_committed_manifest()
        if current is None or current.draw_id != draw_id:
            raise ManifestOverwriteError("The active draw changed before the campaign write.")
        if previous is not None and current.deliveries.get(kind) != previous:
            raise ManifestOverwriteError("The campaign changed before the result write.")
        targets = set(delivery.sent)
        if not targets.union(delivery.failed).issubset(entry.giver_id for entry in current.entries):
            raise ManifestOverwriteError("The campaign audience changed.")
        if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
            updated = apply_fallback_sent_mutation(current, delivery.sent, delivery.recorded_at)
        else:
            updated = current.model_copy(deep=True)
        if kind in DISPATCH_KINDS:
            request = DispatchRequest(
                sent_at=delivery.recorded_at,
                arrival_date_label=delivery.arrival_date_label,
            )
            for entry in updated.entries:
                if entry.giver_id in targets:
                    entry.dispatch_request = request
        if not manual:
            if previous is not None:
                delivery = delivery.model_copy(update={"sent": previous.sent + delivery.sent})
            updated.deliveries[kind] = delivery
        validate_update_preserves_immutability(current, updated)
        await self.write_committed_manifest(
            updated,
            expected_draw_id=current.draw_id,
            expected_manifest_hash=current.manifest_hash,
        )

    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Conditionally publish one verified pairing rotation."""
        del selected
        await self.write_committed_manifest(
            updated,
            expected_draw_id=original.draw_id,
            expected_manifest_hash=original.manifest_hash,
        )

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Return independent copies of signup rows and the open flag."""
        participants, is_open = await self.read_committed_registrations()
        return list(participants), is_open

    async def write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Replace signup rows and the open flag."""
        await self.write_committed_registrations(participants, registration_open=registration_open)

    async def read_environment_settings(self) -> EnvironmentSettings | None:
        """Return an independent environment-settings value, if one exists."""
        return (
            self.environment_settings.model_copy(deep=True)
            if self.environment_settings is not None
            else None
        )

    async def write_environment_settings(
        self,
        settings: EnvironmentSettings,
        *,
        expected_updated_at: datetime | None = None,
    ) -> None:
        """Store one typed environment-settings value, honoring compare-and-set."""
        if self.environment_settings is not None and (
            expected_updated_at is None
            or self.environment_settings.updated_at != expected_updated_at
        ):
            raise ManifestOverwriteError("Environment settings changed concurrently.")
        if expected_updated_at is not None and self.environment_settings is None:
            raise ManifestOverwriteError("Environment settings changed concurrently.")
        self.environment_settings = settings.model_copy(deep=True)
        self.settings_writes += 1

    async def check_in(self, plugin: EmailWorkerPlugin) -> None:
        """Refresh the in-memory environment worker heartbeat."""
        if self.environment_settings is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        self.environment_settings = self.environment_settings.model_copy(
            update={
                "email_worker_plugin": plugin,
                "email_worker_checked_at": utc_now_milliseconds(),
                "updated_at": utc_now_milliseconds(),
            }
        )
        self.settings_writes += 1

    async def check_out(self) -> None:
        """Clear the in-memory environment worker heartbeat."""
        if self.environment_settings is None:
            raise ManifestStorageError("Environment settings are unavailable.")
        self.environment_settings = self.environment_settings.model_copy(
            update={"email_worker_checked_at": None, "updated_at": utc_now_milliseconds()}
        )
        self.settings_writes += 1

    async def read_committed_manifest(self) -> DrawManifest | None:
        """Return a copy of the stored manifest, or None."""
        return self.manifest.model_copy(deep=True) if self.manifest is not None else None

    async def write_committed_manifest(
        self,
        manifest: DrawManifest,
        *,
        expected_draw_id: str | None = None,
        expected_manifest_hash: str | None = None,
        allow_overwrite: bool = True,
    ) -> None:
        """Store a copy of the manifest, enforcing the overwrite checks, and count it."""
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
        """Return the stored participants and the registration-open flag."""
        return list(self.registrations), self.registration_open

    async def write_committed_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Store the participants and the registration-open flag, and count the write."""
        self.registrations = list(participants)
        self.registration_open = registration_open
        self.registration_writes += 1


@dataclass
class _QueuedRequest:
    """One queued email request with lifecycle, timing, claim and safe options."""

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


class InMemoryRecoveryQueue(RecoveryQueueRepository):
    """Recovery queue double following the same claim, cooldown and consume rules."""

    def __init__(
        self,
        *,
        environment: AppEnv,
        cooldown_seconds: int,
        store: InMemoryCommittedStore | None = None,
        retention_seconds: int | Callable[[], int] = RECOVERY_QUEUE_TTL_SECONDS,
    ) -> None:
        """Set up empty request, check-in and availability state."""
        super().__init__(
            environment=environment,
            cooldown_seconds=cooldown_seconds,
            retention_seconds=retention_seconds,
        )
        self._store = store
        self.requests: dict[tuple[str, str, EmailJobKind], _QueuedRequest] = {}
        self.checked: dict[str, int] = {}
        self.available = True

    def _require_available(self) -> None:
        """Raise QueueUnavailableError while the simulated outage flag is on."""
        if not self.available:
            raise QueueUnavailableError("Email queue unavailable (test outage).")

    def _expire(self, now: int) -> None:
        """Drop recovery rows whose expiry time has passed."""
        self.requests = {
            key: row
            for key, row in self.requests.items()
            if row.expires_at is None or row.expires_at > now
        }

    @staticmethod
    def _ready(row: _QueuedRequest, now: int, retry_failed: bool) -> bool:
        """Tell whether a request can be picked up now, given the retry setting."""
        states = {RecoveryState.PENDING}
        if retry_failed:
            states.add(RecoveryState.FAILED)
        unexpired = row.expires_at is None or now < row.expires_at
        return row.state in states and row.ready_at <= now and unexpired

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that a worker checked in for this draw, and forget old check-ins."""
        self._require_available()
        now = int(time.time())
        self.checked = {k: v for k, v in self.checked.items() if v >= now - self.retention_seconds}
        self.checked[self.scope(manifest)] = now

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Build the queue summary for this draw, treating stale sending rows as failed."""
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        rows: list[tuple[str, str, int, int]] = []
        for (row_scope, _, kind), row in self.requests.items():
            if not isinstance(kind, RecoveryKind):
                continue
            if row_scope != scope or (row.expires_at is not None and row.expires_at <= now):
                continue
            state = row.state
            if state == RecoveryState.SENDING and row.ready_at <= now:
                state = RecoveryState.NEEDS_REVIEW
            rows.append((kind, state, 1, row.ready_at))
        summary = QueueSummary.from_rows(rows, now=now, checked_at=self.checked.get(scope))
        return QueueSummary(
            counts=summary.counts,
            oldest_pending=summary.oldest_pending,
            checked_at=summary.checked_at,
            review_jobs=tuple(await self.review_jobs(manifest)),
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Queue a request unless a live one exists; return whether it was queued."""
        self._require_available()
        now = int(time.time())
        self._expire(now)
        if giver_id is None:
            return False
        key = (self.scope(manifest), giver_id, kind)
        row = self.requests.get(key)
        if row is not None and not (row.state == RecoveryState.SENT and row.ready_at <= now):
            return False
        fresh = _QueuedRequest(
            RecoveryState.PENDING,
            now,
            now + self.retention_seconds,
            queued_at=now,
            updated_at=now,
        )
        if row is not None:
            fresh.pin_digest, fresh.pin_until = row.pin_digest, row.pin_until
        self.requests[key] = fresh
        return True

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """List ready requests for this draw, oldest first, up to the batch size."""
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        ready = sorted(
            (row.ready_at, giver_id, kind)
            for (row_scope, giver_id, kind), row in self.requests.items()
            if row_scope == scope
            and isinstance(kind, RecoveryKind)
            and self._ready(row, now, retry_failed)
        )
        return [
            EmailRequest(scope, giver, kind, draw_id=manifest.draw_id) for _, giver, kind in ready
        ][:RECOVERY_BATCH_SIZE]

    async def enqueue_campaign(
        self,
        manifest: DrawManifest,
        *,
        giver_ids: Sequence[str],
        kind: EmailCampaignKind,
        arrival_date_label: str = "",
        include_revealed: bool = False,
    ) -> int:
        """Queue a fresh campaign unless any requested row is pending or actively sending."""
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        unique_ids = self.campaign_targets(manifest, giver_ids)
        for giver_id in unique_ids:
            row = self.requests.get((scope, giver_id, kind))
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
        for giver_id in unique_ids:
            self.requests[(scope, giver_id, kind)] = _QueuedRequest(
                state=RecoveryState.PENDING,
                ready_at=now,
                expires_at=now + self.retention_seconds,
                queued_at=now,
                updated_at=now,
                arrival_date_label=arrival_date_label,
                include_revealed=include_revealed,
            )
        return len(unique_ids)

    async def ready_jobs(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Return recovery jobs first, then campaigns, up to one bounded batch."""
        recovery = await self.pending(manifest, retry_failed=retry_failed)
        if len(recovery) >= RECOVERY_BATCH_SIZE:
            return recovery
        now = int(time.time())
        scope = self.scope(manifest)
        campaigns = sorted(
            (row.ready_at, giver_id, kind, row)
            for (row_scope, giver_id, kind), row in self.requests.items()
            if row_scope == scope
            and isinstance(kind, EmailCampaignKind)
            and self._ready(row, now, retry_failed)
        )
        jobs = [
            EmailRequest(
                scope,
                giver,
                kind,
                draw_id=manifest.draw_id,
                arrival_date_label=row.arrival_date_label,
                include_revealed=row.include_revealed,
            )
            for _, giver, kind, row in campaigns
        ]
        return [*recovery, *jobs[: RECOVERY_BATCH_SIZE - len(recovery)]]

    async def campaign_retry_at(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> datetime | None:
        """Return the newest campaign update timestamp for stale-write retries."""
        scope = self.scope(manifest)
        updates = [
            row.updated_at
            for (row_scope, _, row_kind), row in self.requests.items()
            if row_scope == scope and row_kind == kind
        ]
        return datetime.fromtimestamp(max(updates), UTC) if updates else None

    async def failed_campaign_targets(
        self, manifest: DrawManifest, kind: EmailCampaignKind
    ) -> tuple[str, ...]:
        """Return confirmed failed campaign targets in stable order."""
        self._require_available()
        now = int(time.time())
        scope = self.scope(manifest)
        targets: list[str] = []
        for (row_scope, giver_id, row_kind), row in self.requests.items():
            if row_scope != scope or row_kind != kind:
                continue
            unexpired = row.expires_at is None or row.expires_at > now
            if unexpired and row.state == RecoveryState.FAILED:
                targets.append(giver_id)
        return tuple(sorted(targets))

    async def has_active_campaign(self, manifest: DrawManifest, kind: EmailCampaignKind) -> bool:
        """Return whether a pending or active lease blocks pairing writes."""
        self._require_available()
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
            for (row_scope, _, row_kind), row in self.requests.items()
        )

    async def campaign_progress(
        self, manifest: DrawManifest
    ) -> dict[EmailCampaignKind, dict[str, object]]:
        """Group in-memory campaign rows into UI-safe progress counts."""
        scope = self.scope(manifest)
        now = int(time.time())
        progress: dict[EmailCampaignKind, dict[str, object]] = {}
        for (row_scope, _, row_kind), row in self.requests.items():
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
        """Requeue only selected failed or expired rows unchanged since retry_at."""
        self._require_available()
        now = int(time.time())
        retry_timestamp = retry_at.timestamp()
        scope = self.scope(manifest)
        matched = 0
        for giver_id in self.campaign_targets(manifest, giver_ids):
            row = self.requests.get((scope, giver_id, kind))
            if row is None or row.updated_at > retry_timestamp:
                continue
            unexpired = row.expires_at is None or row.expires_at > now
            if not unexpired or row.state != RecoveryState.FAILED:
                continue
            row.state = RecoveryState.PENDING
            row.claim = None
            row.ready_at = now
            row.expires_at = now + self.retention_seconds
            row.updated_at = now
            matched += 1
        return matched

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Mark a ready request as sending and return its claim, or None."""
        self._require_available()
        now = int(time.time())
        row = self.requests.get((job.scope, job.giver_id, job.kind))
        if row is None or not self._ready(row, now, retry_failed):
            return None
        row.state = RecoveryState.SENDING
        row.claim = uuid4().hex
        row.ready_at = now + RECOVERY_CLAIM_SECONDS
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
        """Settle a claimed job as sent, failed or skipped; raise if the claim is gone."""
        self._require_available()
        now = int(time.time())
        for row in self.requests.values():
            if row.claim == claim:
                row.state = state or (RecoveryState.SENT if sent else RecoveryState.FAILED)
                row.claim = None
                row.ready_at = now + self.cooldown_seconds
                row.updated_at = now
                row.sent_at = now if row.state == RecoveryState.SENT else None
                if row.expires_at is not None:
                    row.expires_at = now + self.retention_seconds
                row.pin_digest = pin_digest(token) if sent and token else None
                row.pin_until = pin_until if sent and token else None
                if self._store is not None and self._store.environment_settings is not None:
                    heartbeat = utc_now_milliseconds()
                    self._store.environment_settings = self._store.environment_settings.model_copy(
                        update={
                            "email_worker_checked_at": heartbeat,
                            "updated_at": heartbeat,
                        }
                    )
                return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def store_claim_token(self, claim: str, token: str, pin_until: int) -> None:
        """Persist a one-time PIN digest on an owned pending send claim."""
        self._require_available()
        for row in self.requests.values():
            if row.claim == claim:
                row.pin_digest = pin_digest(token)
                row.pin_until = pin_until
                return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def review_jobs(self, manifest: DrawManifest) -> list[EmailRequest]:
        """Return unexpired recovery and campaign jobs with uncertain outcomes."""
        self._require_available()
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
            for (row_scope, giver_id, kind), row in self.requests.items()
            if row_scope == scope
            and (row.expires_at is None or row.expires_at > now)
            and (
                row.state == RecoveryState.NEEDS_REVIEW
                or (row.state == RecoveryState.SENDING and row.ready_at <= now)
            )
        ]

    async def claim_review(self, job: EmailRequest) -> str | None:
        """Reserve one uncertain job for an organizer decision."""
        self._require_available()
        now = int(time.time())
        row = self.requests.get((job.scope, job.giver_id, job.kind))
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
        return row.claim

    async def finish_review(self, claim: str, action: EmailReviewAction) -> None:
        """Settle an organizer review as sent or explicitly requeued."""
        self._require_available()
        now = int(time.time())
        for row in self.requests.values():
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
            return
        raise QueueUnavailableError(CLAIM_LOST_MESSAGE)

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Use up a valid PIN token once and return the giver it belongs to, or None."""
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
        """Use the given store and queue, or build in-memory ones, and zero the counters."""
        self.store = store or InMemoryCommittedStore()
        self.queue = queue or InMemoryRecoveryQueue(
            environment=environment,
            cooldown_seconds=TEST_COOLDOWN_SECONDS,
            store=self.store,
        )
        self.open_calls = 0
        self.close_calls = 0

    def fresh_repository(self) -> InMemoryStagedRepository:
        """A new staged repository over the shared store, as a separate process would see."""
        return InMemoryStagedRepository(self.store)

    @property
    def committed_store(self) -> InMemoryCommittedStore:
        """Return the in-memory committed store."""
        return self.store

    @property
    def recovery_queue(self) -> RecoveryQueueRepository:
        """Return the recovery queue."""
        return self.queue

    async def open(self) -> None:
        """Count one open call."""
        self.open_calls += 1

    async def close(self) -> None:
        """Count one close call."""
        self.close_calls += 1


def make_staged_repository(
    store: LegacyCommittedManifestStore,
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
        """Build the driver and a staged repository over its store unless one is given."""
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
    """Accept only the fixed memory:// test URL."""
    if url != MEMORY_DATABASE_URL:
        raise DatabaseConfigurationError("DATABASE_URL is not a memory:// URL.")


def _build_memory_driver(settings: AppSettings) -> DatabaseDriver:
    """Build an in-memory driver for the configured environment."""
    return InMemoryDriver(environment=settings.app_env)


PLUGIN_SPEC = DatabasePluginSpec(
    name=DatabasePluginName.POSTGRES,
    validate_url=_validate_memory_url,
    build_driver=_build_memory_driver,
)
