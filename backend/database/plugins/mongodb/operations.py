"""Atomic MongoDB operations on the plugin's Beanie-managed collections."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from backend.constants import RECOVERY_BATCH_SIZE, RecoveryKind, RecoveryState
from backend.database.plugins.mongodb.models import (
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    ManifestDocument,
    RecoveryRequestDocument,
    RecoveryWorkerDocument,
    RegistrationDocument,
    request_id,
)

_ID = "_id"
Collection = AsyncCollection[dict[str, Any]]


def _collection(model: type[Any]) -> Collection:
    """Return the raw PyMongo collection that backs a Beanie document."""
    collection: Collection = model.get_pymongo_collection()
    return collection


# Runtime environment settings


async def read_environment_settings(environment: str) -> EnvironmentDocument | None:
    """Return the stored environment settings document, or None."""
    raw = await _collection(EnvironmentDocument).find_one({_ID: environment})
    return EnvironmentDocument.model_validate(raw) if raw else None


async def write_environment_settings(
    document: EnvironmentDocument, *, expected_updated_at: Any
) -> bool:
    """Insert or conditionally replace one environment settings document."""
    query: dict[str, Any] = {_ID: document.id}
    if expected_updated_at is None:
        try:
            await _collection(EnvironmentDocument).insert_one(document.model_dump(by_alias=True))
        except DuplicateKeyError:
            return False
        return True
    query["updated_at"] = expected_updated_at
    result = await _collection(EnvironmentDocument).replace_one(
        query, document.model_dump(by_alias=True), upsert=False
    )
    return result.matched_count == 1


async def check_email_worker_in(environment: str, plugin: str, checked_at: Any) -> bool:
    """Atomically refresh the environment worker plugin and heartbeat timestamp."""
    result = await _collection(EnvironmentDocument).update_one(
        {_ID: environment},
        {
            "$set": {
                "email_worker_plugin": plugin,
                "email_worker_checked_at": checked_at,
                "updated_at": checked_at,
            }
        },
    )
    return result.matched_count == 1


async def refresh_email_worker(environment: str, now: Any) -> None:
    """Refresh an existing worker heartbeat as email rows finish."""
    await _collection(EnvironmentDocument).update_one(
        {_ID: environment}, {"$set": {"email_worker_checked_at": now, "updated_at": now}}
    )


async def check_email_worker_out(environment: str, now: Any) -> bool:
    """Atomically clear the worker heartbeat without changing other environment fields."""
    result = await _collection(EnvironmentDocument).update_one(
        {_ID: environment}, {"$set": {"email_worker_checked_at": None, "updated_at": now}}
    )
    return result.matched_count == 1


# Draws


async def read_manifest(environment: str) -> ManifestDocument | None:
    """Return the stored draw document for the environment."""
    raw = await _collection(ManifestDocument).find_one({_ID: environment})
    return ManifestDocument.model_validate(raw) if raw else None


async def insert_manifest(document: ManifestDocument) -> None:
    """Insert the first draw; raises DuplicateKeyError if one already exists."""
    await _collection(ManifestDocument).insert_one(document.model_dump(by_alias=True))


async def upsert_manifest(document: ManifestDocument) -> None:
    """Insert or replace the draw for the environment."""
    await _collection(ManifestDocument).replace_one(
        {_ID: document.id}, document.model_dump(by_alias=True), upsert=True
    )


async def compare_and_set_manifest(
    document: ManifestDocument,
    *,
    expected_draw_id: str,
    expected_manifest_hash: str,
    expected_envelope: str | None,
) -> bool:
    """Write only if the stored draw still matches; return False on a lost race."""
    condition: dict[str, Any] = {
        _ID: document.id,
        "draw_id": expected_draw_id,
        "manifest_hash": expected_manifest_hash,
    }
    if expected_envelope is not None:
        condition["encrypted_envelope"] = expected_envelope
    result = await _collection(ManifestDocument).update_one(
        condition,
        {
            "$set": {
                "manifest_hash": document.manifest_hash,
                "encrypted_envelope": document.encrypted_envelope,
                "updated_at": document.updated_at,
            }
        },
    )
    return result.matched_count == 1


# Registrations


async def read_registrations(environment: str) -> RegistrationDocument | None:
    """Return the stored signups document for the environment."""
    raw = await _collection(RegistrationDocument).find_one({_ID: environment})
    return RegistrationDocument.model_validate(raw) if raw else None


async def upsert_registrations(document: RegistrationDocument) -> None:
    """Insert or replace the signups document for the environment."""
    await _collection(RegistrationDocument).replace_one(
        {_ID: document.id}, document.model_dump(by_alias=True), upsert=True
    )


# Unified email queue and legacy recovery compatibility


async def read_email_request(draw_id: str, giver_id: str, kind: str) -> EmailDocument | None:
    """Read one normalized email intent row by compound identity."""
    identity = EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind)
    raw = await _collection(EmailDocument).find_one({_ID: identity.model_dump()})
    return EmailDocument.model_validate(raw) if raw else None


async def enqueue_email_request(document: EmailDocument) -> bool:
    """Insert or conditionally replace a campaign row without overwriting a newer race."""
    identity = document.id.model_dump()
    serialized = document.model_dump(by_alias=True)
    current = await read_email_request(document.draw_id, document.giver_id, document.kind)
    if current is None:
        try:
            await _collection(EmailDocument).insert_one(serialized)
        except DuplicateKeyError:
            return False
        return True
    changes = {name: value for name, value in serialized.items() if name != _ID}
    result = await _collection(EmailDocument).update_one(
        {_ID: identity, "updated_at": current.updated_at},
        {"$set": changes},
    )
    return result.matched_count == 1


async def ready_email_requests(
    draw_id: str, now: Any, *, retry_failed: bool
) -> list[EmailDocument]:
    """Return one bounded batch of normalized campaign rows, oldest first."""
    states = [RecoveryState.PENDING.value]
    if retry_failed:
        states.append(RecoveryState.FAILED.value)
    cursor = (
        _collection(EmailDocument)
        .find(
            {
                "draw_id": draw_id,
                "state": {"$in": states},
                "ready_at": {"$lte": now},
                "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
            }
        )
        .sort([("ready_at", ASCENDING), ("giver_id", ASCENDING), ("kind", ASCENDING)])
        .limit(RECOVERY_BATCH_SIZE)
    )
    return [EmailDocument.model_validate(raw) async for raw in cursor]


async def claim_email_request(
    *,
    draw_id: str,
    giver_id: str,
    kind: str,
    claim: str,
    now: Any,
    lease_until: Any,
    retry_failed: bool,
) -> bool:
    """Atomically lease one normalized campaign row."""
    states = [RecoveryState.PENDING.value]
    if retry_failed:
        states.append(RecoveryState.FAILED.value)
    raw = await _collection(EmailDocument).find_one_and_update(
        {
            "_id": EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind).model_dump(),
            "state": {"$in": states},
            "ready_at": {"$lte": now},
            "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
        },
        {
            "$set": {
                "state": RecoveryState.SENDING.value,
                "claim": claim,
                "ready_at": lease_until,
                "updated_at": now,
            }
        },
    )
    return raw is not None


async def finish_email_request(claim: str, values: dict[str, Any]) -> bool:
    """Release one owned normalized campaign claim."""
    result = await _collection(EmailDocument).update_one({"claim": claim}, {"$set": values})
    return result.matched_count == 1


async def review_email_requests(draw_id: str, now: Any) -> list[EmailDocument]:
    """Return unexpired campaign rows whose lease outcome needs review."""
    cursor = _collection(EmailDocument).find(
        {
            "draw_id": draw_id,
            "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
            "$and": [
                {
                    "$or": [
                        {"state": RecoveryState.NEEDS_REVIEW.value},
                        {
                            "state": RecoveryState.SENDING.value,
                            "ready_at": {"$lte": now},
                        },
                    ]
                }
            ],
        }
    )
    return [EmailDocument.model_validate(raw) async for raw in cursor]


async def claim_review_email_request(
    *,
    draw_id: str,
    giver_id: str,
    kind: str,
    claim: str,
    now: Any,
    lease_until: Any,
) -> bool:
    """Reserve one uncertain campaign row for an organizer decision."""
    raw = await _collection(EmailDocument).find_one_and_update(
        {
            "_id": EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind).model_dump(),
            "$or": [{"expires_at": None}, {"expires_at": {"$gt": now}}],
            "$and": [
                {
                    "$or": [
                        {"state": RecoveryState.NEEDS_REVIEW.value},
                        {
                            "state": RecoveryState.SENDING.value,
                            "ready_at": {"$lte": now},
                        },
                    ]
                }
            ],
        },
        {
            "$set": {
                "state": RecoveryState.SENDING.value,
                "claim": claim,
                "ready_at": lease_until,
                "updated_at": now,
            }
        },
    )
    return raw is not None


async def campaign_retry_timestamp(draw_id: str, kind: str) -> Any | None:
    """Return the newest campaign update timestamp."""
    cursor = _collection(EmailDocument).find({"draw_id": draw_id, "kind": kind})
    updates = [raw["updated_at"] async for raw in cursor]
    return max(updates) if updates else None


async def campaign_progress_documents(draw_id: str, now: Any) -> list[EmailDocument]:
    """Return current queue state and retained campaign history for one draw."""
    cursor = _collection(EmailDocument).find(
        {
            "draw_id": draw_id,
            "$or": [
                {"state": {"$nin": [RecoveryState.PENDING, RecoveryState.SENDING]}},
                {"expires_at": None},
                {"expires_at": {"$gt": now}},
            ],
        }
    )
    return [EmailDocument.model_validate(raw) async for raw in cursor]


async def has_active_campaign(draw_id: str, kind: str, now: Any) -> bool:
    """Return whether one campaign has pending or active leased rows."""
    cursor = _collection(EmailDocument).find({"draw_id": draw_id, "kind": kind})
    async for raw in cursor:
        document = EmailDocument.model_validate(raw)
        unexpired = document.expires_at is None or document.expires_at > now
        if document.state == RecoveryState.PENDING.value and unexpired:
            return True
        if (
            document.state == RecoveryState.SENDING.value
            and document.ready_at is not None
            and document.ready_at > now
            and unexpired
        ):
            return True
    return False


async def failed_campaign_targets(draw_id: str, kind: str, now: Any) -> tuple[str, ...]:
    """Return confirmed failed campaign IDs in stable order."""
    cursor = _collection(EmailDocument).find({"draw_id": draw_id, "kind": kind})
    targets: list[str] = []
    async for raw in cursor:
        document = EmailDocument.model_validate(raw)
        unexpired = document.expires_at is None or document.expires_at > now
        if unexpired and document.state == RecoveryState.FAILED.value:
            targets.append(document.giver_id)
    return tuple(sorted(targets))


async def retry_email_requests(
    *,
    draw_id: str,
    kind: str,
    giver_ids: Sequence[str],
    retry_at: Any,
    now: Any,
    expires_at: Any,
) -> int:
    """Requeue unchanged failed or expired campaign rows only."""
    matched = 0
    for giver_id in giver_ids:
        identity = EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind).model_dump()
        document = await read_email_request(draw_id, giver_id, kind)
        if document is None or document.updated_at > retry_at:
            continue
        unexpired = document.expires_at is None or document.expires_at > now
        if not unexpired or document.state != RecoveryState.FAILED.value:
            continue
        result = await _collection(EmailDocument).update_one(
            {"_id": identity, "updated_at": document.updated_at},
            {
                "$set": {
                    "state": RecoveryState.PENDING.value,
                    "claim": None,
                    "ready_at": now,
                    "expires_at": expires_at,
                    "sent_at": None,
                    "updated_at": now,
                }
            },
        )
        matched += int(result.matched_count == 1)
    return matched


def _ready(now: int, retry_failed: bool) -> dict[str, Any]:
    """Match unexpired requests that are due now, optionally including failed ones."""
    states = [RecoveryState.PENDING.value]
    if retry_failed:
        states.append(RecoveryState.FAILED.value)
    return {"state": {"$in": states}, "ready_at": {"$lte": now}, "expires_at": {"$gt": now}}


async def record_check_in(scope: str, now: int, ttl: int) -> None:
    """Expire old heartbeats and record this poll."""
    workers = _collection(RecoveryWorkerDocument)
    await workers.delete_many({"checked_at": {"$lt": now - ttl}})
    await workers.update_one({_ID: scope}, {"$set": {"checked_at": now}}, upsert=True)


async def scope_requests(scope: str, now: int) -> list[RecoveryRequestDocument]:
    """Return unexpired requests for one draw scope (bounded by participants x kinds)."""
    cursor = _collection(RecoveryRequestDocument).find({"scope": scope, "expires_at": {"$gt": now}})
    return [RecoveryRequestDocument.model_validate(raw) async for raw in cursor]


async def worker_checked_at(scope: str) -> int | None:
    """Return the last worker poll time for the scope."""
    raw = await _collection(RecoveryWorkerDocument).find_one({_ID: scope})
    return RecoveryWorkerDocument.model_validate(raw).checked_at if raw else None


async def delete_expired_requests(now: int) -> None:
    """Remove requests past their lifetime."""
    await _collection(RecoveryRequestDocument).delete_many({"expires_at": {"$lte": now}})


async def insert_request(document: RecoveryRequestDocument) -> None:
    """Insert a new request; raises DuplicateKeyError if it already exists."""
    await _collection(RecoveryRequestDocument).insert_one(document.model_dump(by_alias=True))


async def revive_sent_request(document_id: str, now: int, expires_at: int) -> bool:
    """Requeue a sent request only after its cooldown; return True if requeued."""
    result = await _collection(RecoveryRequestDocument).update_one(
        {_ID: document_id, "state": RecoveryState.SENT.value, "ready_at": {"$lte": now}},
        {
            "$set": {
                "state": RecoveryState.PENDING.value,
                "ready_at": now,
                "expires_at": expires_at,
            }
        },
    )
    return result.matched_count == 1


async def ready_requests(
    scope: str, now: int, *, retry_failed: bool
) -> list[tuple[str, RecoveryKind]]:
    """Return up to one batch of ready (giver_id, kind) pairs, oldest first."""
    cursor = (
        _collection(RecoveryRequestDocument)
        .find({"scope": scope, **_ready(now, retry_failed)})
        .sort([("ready_at", ASCENDING), ("giver_id", ASCENDING), ("kind", ASCENDING)])
        .limit(RECOVERY_BATCH_SIZE)
    )
    return [(str(raw["giver_id"]), RecoveryKind(raw["kind"])) async for raw in cursor]


async def claim_request(
    scope: str, giver_id: str, kind: str, claim: str, now: int, lease_until: int, *, retry: bool
) -> bool:
    """Atomically reserve a still-ready request for one worker."""
    claimed = await _collection(RecoveryRequestDocument).find_one_and_update(
        {_ID: request_id(scope, giver_id, kind), **_ready(now, retry)},
        {"$set": {"state": RecoveryState.SENDING.value, "claim": claim, "ready_at": lease_until}},
    )
    return claimed is not None


async def finish_request(claim: str, values: dict[str, Any]) -> bool:
    """Release a claim with its outcome; return False if the claim was lost."""
    result = await _collection(RecoveryRequestDocument).update_one(
        {"claim": claim}, {"$set": values}
    )
    return result.matched_count == 1


async def store_claim_token(claim: str, digest: str, pin_until: int) -> bool:
    """Persist a one-time PIN digest on its owned recovery claim."""
    result = await _collection(RecoveryRequestDocument).update_one(
        {"claim": claim, "kind": RecoveryKind.PIN.value},
        {"$set": {"pin_digest": digest, "pin_until": pin_until}},
    )
    return result.matched_count == 1


async def review_recovery_requests(scope: str, now: int) -> list[RecoveryRequestDocument]:
    """Return unexpired recovery rows whose sending lease has become uncertain."""
    cursor = _collection(RecoveryRequestDocument).find(
        {
            "scope": scope,
            "expires_at": {"$gt": now},
            "$or": [
                {"state": RecoveryState.NEEDS_REVIEW.value},
                {"state": RecoveryState.SENDING.value, "ready_at": {"$lte": now}},
            ],
        }
    )
    return [RecoveryRequestDocument.model_validate(raw) async for raw in cursor]


async def claim_review_request(
    scope: str,
    giver_id: str,
    kind: str,
    claim: str,
    now: int,
    lease_until: int,
) -> bool:
    """Reserve one uncertain recovery row for an organizer decision."""
    raw = await _collection(RecoveryRequestDocument).find_one_and_update(
        {
            "scope": scope,
            "giver_id": giver_id,
            "kind": kind,
            "expires_at": {"$gt": now},
            "$or": [
                {"state": RecoveryState.NEEDS_REVIEW.value},
                {"state": RecoveryState.SENDING.value, "ready_at": {"$lte": now}},
            ],
        },
        {
            "$set": {
                "state": RecoveryState.SENDING.value,
                "claim": claim,
                "ready_at": lease_until,
            }
        },
    )
    return raw is not None


async def consume_pin_digest(scope: str, digest: str, now: int) -> str | None:
    """Clear an unexpired one-time digest exactly once and return its giver_id."""
    raw = await _collection(RecoveryRequestDocument).find_one_and_update(
        {
            "scope": scope,
            "kind": RecoveryKind.PIN.value,
            "pin_digest": digest,
            "pin_until": {"$gt": now},
        },
        {"$set": {"pin_digest": None, "pin_until": None}},
        return_document=ReturnDocument.BEFORE,
    )
    return str(raw["giver_id"]) if raw else None
