"""In-memory doubles for focused database contracts and sample draws."""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from backend.constants import (
    DISPATCH_KINDS,
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TTL_SECONDS,
    AppEnv,
    DatabasePluginName,
    EmailCampaignKind,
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
    RelationalDatabase,
)
from backend.database.exceptions import CLAIM_LOST_MESSAGE
from backend.database.interface import pin_digest
from backend.database.mutations import (
    apply_dispatch_status_mutation,
    apply_fallback_sent_mutation,
    apply_reset_status_mutation,
    apply_reveal_mutation,
    validate_update_preserves_immutability,
)
from backend.database.relational import canonical_settings_write
from backend.database.repository import RelationalManifestRepository
from backend.models.domain import (
    CampaignDelivery,
    DispatchRequest,
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    EnvironmentSettings,
    ParticipantInput,
    ProofReport,
    canonical_storage_datetime,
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
    """Equality plus the query operators the MongoDB plugin uses."""
    for field, condition in query.items():
        value = document.get(field)
        if not isinstance(condition, dict) or not any(key.startswith("$") for key in condition):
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
        self.database: FakeAsyncMongoDatabase
        self.documents: dict[str, dict[str, Any]] = {}
        self.created_indexes: list[Any] = []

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

    @staticmethod
    def _key(document_id: object) -> str:
        """Return a hashable representation for string or compound MongoDB ids."""
        return repr(document_id)

    @staticmethod
    def _set_field(document: dict[str, Any], field: str, value: object) -> None:
        """Set a dotted MongoDB field path without changing the containing object."""
        target = document
        parts = field.split(".")
        for part in parts[:-1]:
            nested = target.get(part)
            if not isinstance(nested, dict):
                nested = {}
                target[part] = nested
            target = nested
        target[parts[-1]] = copy.deepcopy(value)

    async def insert_one(self, document: dict[str, Any], *, session: object | None = None) -> None:
        """Imitate insert_one: store a copy, or raise DuplicateKeyError if _id exists."""
        key = self._key(document[_MONGO_ID])
        if key in self.documents:
            raise DuplicateKeyError("E11000 duplicate key", 11000)
        self.documents[key] = copy.deepcopy(document)

    async def replace_one(
        self,
        query: dict[str, Any],
        document: dict[str, Any],
        *,
        upsert: bool = False,
        session: object | None = None,
    ) -> _FakeUpdateResult:
        """Imitate replace_one: replace the match, or insert when upsert is set."""
        found = self._matching(query)
        if found or upsert:
            self.documents[self._key(document[_MONGO_ID])] = copy.deepcopy(document)
        return _FakeUpdateResult(len(found[:1]))

    async def update_one(
        self,
        query: dict[str, Any],
        update: dict[str, Any] | list[dict[str, Any]],
        *,
        upsert: bool = False,
        session: object | None = None,
    ) -> _FakeUpdateResult:
        """Imitate focused $set/$inc and pipeline updates atomically."""
        found = self._matching(query)
        if found:
            target = found[0]
            if isinstance(update, list):
                for stage in update:
                    values = stage["$set"]
                    for field, expression in values.items():
                        if isinstance(expression, dict) and "$ifNull" in expression:
                            target[field] = target.get(field) or expression["$ifNull"][1]
                        elif isinstance(expression, dict) and "$add" in expression:
                            first, second = expression["$add"]
                            left = target.get(field, 0) if first.startswith("$") else first
                            right = (
                                target.get(second[1:], 0)
                                if isinstance(second, str) and second.startswith("$")
                                else second
                            )
                            target[field] = left + right
                        else:
                            self._set_field(target, field, expression)
            else:
                for field, value in update.get("$set", {}).items():
                    self._set_field(target, field, value)
                for field, amount in update.get("$inc", {}).items():
                    target[field] = target.get(field, 0) + amount
        elif upsert:
            values = update if isinstance(update, dict) else {}
            self.documents[self._key(query[_MONGO_ID])] = {
                **query,
                **copy.deepcopy(values.get("$set", {})),
            }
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
            del self.documents[self._key(document[_MONGO_ID])]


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
        collection = self.collections.setdefault(name, FakeAsyncMongoCollection())
        collection.database = self
        return collection

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        """Imitate db.command: ignore the command and report a fixed server version."""
        _ = command
        return {"version": _FAKE_MONGO_VERSION}

    async def list_collection_names(self, **_: object) -> list[str]:
        """Imitate list_collection_names: return the names created so far."""
        return list(self.collections)


def sample_manifest(draw_id: str = "draw-direct-001", count: int = 5) -> DrawManifest:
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
    """Committed storage double with focused relational operations."""

    def __init__(self) -> None:
        """Start with no persisted rows and zero write counts."""
        self.manifest: DrawManifest | None = None
        self.registrations: list[ParticipantInput] = []
        self.registration_open: bool | None = None
        self.environment_settings: EnvironmentSettings | None = None
        self.relational_draws: dict[str, DrawManifest] = {}
        self.active_draw_id: str | None = None
        self.manifest_writes = 0
        self.registration_writes = 0
        self.settings_writes = 0
        self._row_lock = asyncio.Lock()

    async def read_active_draw(self) -> DrawManifest | None:
        """Assemble the active relational draw without exposing inactive rows."""
        if self.active_draw_id is None:
            return None
        stored = self.relational_draws.get(self.active_draw_id)
        return stored.model_copy(deep=True) if stored is not None else None

    async def create_draw(
        self, manifest: DrawManifest, *, force_reinitialize: bool = False
    ) -> None:
        """Insert all draw rows, then activate them in one final state change."""
        expected_active_draw_id = self.active_draw_id
        if expected_active_draw_id is not None and not force_reinitialize:
            raise ManifestOverwriteError("Active DrawManifest already exists.")
        self.relational_draws[manifest.draw_id] = manifest.model_copy(deep=True)
        await self._activate_draw(manifest.draw_id, expected_active_draw_id=expected_active_draw_id)
        self.manifest = manifest.model_copy(deep=True)

    async def _activate_draw(self, draw_id: str, *, expected_active_draw_id: str | None) -> None:
        """Conditionally publish one inactive draw as active."""
        if self.active_draw_id != expected_active_draw_id:
            raise ManifestOverwriteError("The active draw changed before activation.")
        self.active_draw_id = draw_id

    async def mark_fallback_sent(
        self, draw_id: str, giver_ids: Sequence[str], sent_at_iso: str
    ) -> None:
        """Mark selected pending participants as fallback sent."""
        async with self._row_lock:
            current = await self.read_active_draw()
            if current is None or current.draw_id != draw_id:
                raise ManifestOverwriteError("The active draw changed before the status write.")
            updated = apply_fallback_sent_mutation(current, giver_ids, sent_at_iso)
            self.relational_draws[draw_id] = updated.model_copy(deep=True)
            self.manifest = updated.model_copy(deep=True)

    async def reset_participant_status(
        self,
        draw_id: str,
        *,
        giver_ids: Sequence[str] | None,
        only_fallback_sent: bool,
    ) -> None:
        """Reset selected participant status fields without changing pairings."""
        async with self._row_lock:
            current = await self.read_active_draw()
            if current is None or current.draw_id != draw_id:
                raise ManifestOverwriteError("The active draw changed before the status reset.")
            updated = apply_reset_status_mutation(
                current, giver_ids=giver_ids, only_fallback_sent=only_fallback_sent
            )
            self.relational_draws[draw_id] = updated.model_copy(deep=True)
            self.manifest = updated.model_copy(deep=True)

    async def record_reveal(
        self, draw_id: str, giver_id: str, revealed_at_iso: str
    ) -> EncryptedEntry:
        """Apply and conditionally persist one reveal."""
        async with self._row_lock:
            current = await self.read_active_draw()
            if current is None or current.draw_id != draw_id:
                raise ManifestOverwriteError("The active draw changed before the reveal write.")
            updated, entry = apply_reveal_mutation(current, giver_id, revealed_at_iso)
            self.manifest = updated
            self.relational_draws[draw_id] = updated.model_copy(deep=True)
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
        async with self._row_lock:
            current = await self.read_active_draw()
            if current is None or current.draw_id != draw_id:
                raise ManifestOverwriteError("The active draw changed before the dispatch write.")
            updated, entry = apply_dispatch_status_mutation(
                current,
                giver_id,
                dispatched=dispatched,
                updated_at_iso=updated_at_iso,
            )
            if updated is not current:
                self.manifest = updated
                self.relational_draws[draw_id] = updated.model_copy(deep=True)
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
        async with self._row_lock:
            current = await self.read_active_draw()
            if current is None or current.draw_id != draw_id:
                raise ManifestOverwriteError("The active draw changed before the campaign write.")
            if previous is not None and current.deliveries.get(kind) != previous:
                raise ManifestOverwriteError("The campaign changed before the result write.")
            targets = set(delivery.sent)
            if not targets.union(delivery.failed).issubset(
                entry.giver_id for entry in current.entries
            ):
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
            self.manifest = updated
            self.relational_draws[draw_id] = updated.model_copy(deep=True)

    async def swap_pairings(
        self,
        original: DrawManifest,
        updated: DrawManifest,
        selected: Sequence[str],
    ) -> None:
        """Atomically publish a verified rotation only from the exact reviewed state."""
        async with self._row_lock:
            current = await self.read_active_draw()
            if current != original:
                raise ManifestOverwriteError("The draw changed. Preview again.")
            self.relational_draws[original.draw_id] = updated.model_copy(deep=True)
            self.manifest = updated.model_copy(deep=True)

    async def read_registrations(self) -> tuple[list[ParticipantInput], bool | None]:
        """Return independent copies of signup rows and the open flag."""
        return list(self.registrations), self.registration_open

    async def write_registrations(
        self, participants: Sequence[ParticipantInput], *, registration_open: bool
    ) -> None:
        """Replace signup rows and the open flag."""
        self.registrations = list(participants)
        self.registration_open = registration_open
        self.registration_writes += 1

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
        expected_version = (
            canonical_storage_datetime(expected_updated_at)
            if expected_updated_at is not None
            else None
        )
        if self.environment_settings is not None and (
            expected_version is None or self.environment_settings.updated_at != expected_version
        ):
            raise ManifestOverwriteError("Environment settings changed concurrently.")
        if expected_updated_at is not None and self.environment_settings is None:
            raise ManifestOverwriteError("Environment settings changed concurrently.")
        canonical = canonical_settings_write(settings, expected_updated_at)
        self.environment_settings = canonical.model_copy(deep=True)
        self.settings_writes += 1


@dataclass
class _QueuedRequest:
    """One queued email request with its state, timing, claim and PIN data."""

    state: RecoveryState
    ready_at: int
    expires_at: int
    claim: str | None = None
    pin_digest: str | None = None
    pin_until: int | None = None


class InMemoryRecoveryQueue(RecoveryQueueRepository):
    """Recovery queue double following the same claim, cooldown and consume rules."""

    def __init__(self, *, environment: AppEnv, cooldown_seconds: int) -> None:
        """Set up empty request, check-in and availability state."""
        super().__init__(environment=environment, cooldown_seconds=cooldown_seconds)
        self.requests: dict[tuple[str, str, RecoveryKind], _QueuedRequest] = {}
        self.checked: dict[str, int] = {}
        self.available = True

    def _require_available(self) -> None:
        """Raise QueueUnavailableError while the simulated outage flag is on."""
        if not self.available:
            raise QueueUnavailableError("Email queue unavailable (test outage).")

    def _expire(self, now: int) -> None:
        """Drop requests whose expiry time has passed."""
        self.requests = {k: v for k, v in self.requests.items() if v.expires_at > now}

    @staticmethod
    def _ready(row: _QueuedRequest, now: int, retry_failed: bool) -> bool:
        """Tell whether a request can be picked up now, given the retry setting."""
        states = {RecoveryState.PENDING}
        if retry_failed:
            states |= {RecoveryState.FAILED, RecoveryState.SENDING}
        return row.state in states and row.ready_at <= now < row.expires_at

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record that a worker checked in for this draw, and forget old check-ins."""
        self._require_available()
        now = int(time.time())
        self.checked = {
            k: v for k, v in self.checked.items() if v >= now - RECOVERY_QUEUE_TTL_SECONDS
        }
        self.checked[self.scope(manifest)] = now

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Build the queue summary for this draw, treating stale sending rows as failed."""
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
        fresh = _QueuedRequest(RecoveryState.PENDING, now, now + RECOVERY_QUEUE_TTL_SECONDS)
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
            if row_scope == scope and self._ready(row, now, retry_failed)
        )
        return [EmailRequest(scope, giver, kind) for _, giver, kind in ready][:RECOVERY_BATCH_SIZE]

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

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        """Settle a claimed request as sent or failed; raise if the claim is gone."""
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
            environment=environment, cooldown_seconds=TEST_COOLDOWN_SECONDS
        )
        self.open_calls = 0
        self.close_calls = 0

    def fresh_repository(self) -> RelationalManifestRepository:
        """A fresh direct repository over the shared relational store."""
        return RelationalManifestRepository(self.store)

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


def make_staged_repository(store: CommittedManifestStore) -> ManifestRepository:
    """Build a direct relational repository."""
    return RelationalManifestRepository(store)


class InMemoryDatabasePlugin(RelationalDatabase):
    """Fully in-memory DatabasePlugin for route, service and contract tests.

    Several plugins built on one driver behave like separate processes sharing a database.
    """

    def __init__(
        self,
        *,
        driver: InMemoryDriver | None = None,
        manifests: ManifestRepository | None = None,
    ) -> None:
        """Build the driver and a staged repository over its store unless one is given."""
        self.driver = driver or InMemoryDriver()
        super().__init__(
            self.driver,
            manifests or make_staged_repository(self.driver.store),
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
