"""Atomic MongoDB operations on the plugin's Beanie-managed collections."""

from __future__ import annotations

from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from backend.constants import RECOVERY_BATCH_SIZE, RecoveryKind, RecoveryState
from backend.database.plugins.mongodb.models import (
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


# Recovery queue


def _ready(now: int, retry_failed: bool) -> dict[str, Any]:
    """Match unexpired requests that are due now, optionally including failed ones."""
    states = [RecoveryState.PENDING.value]
    if retry_failed:
        states.extend((RecoveryState.FAILED.value, RecoveryState.SENDING.value))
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
