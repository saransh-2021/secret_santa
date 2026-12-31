"""Atomic MongoDB operations on the plugin's Beanie-managed collections."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError

from backend.constants import (
    DISPATCH_KINDS,
    RECEIPT_KINDS,
    RECOVERY_BATCH_SIZE,
    SETTINGS_REVISION_KEY,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database.exceptions import (
    ManifestOverwriteError,
    ManifestStorageError,
    TargetedWriteUnavailableError,
)
from backend.database.plugins.mongodb.models import (
    DrawDocument,
    EmailDocument,
    EmailDocumentId,
    EnvironmentDocument,
    GuessGameDocument,
    ParticipantDocument,
    RecoveryRequestDocument,
    RecoveryWorkerDocument,
    RelationalRegistrationDocument,
    ThankYouDocument,
    request_id,
)
from backend.models.domain import CampaignDelivery

_ID = "_id"
Collection = AsyncCollection[dict[str, Any]]


def _collection(model: type[Any]) -> Collection:
    """Return the raw PyMongo collection that backs a Beanie document."""
    collection: Collection = model.get_pymongo_collection()
    return collection


async def _run_transaction[TransactionResult](
    collection: Collection,
    *,
    callback: Callable[[AsyncClientSession | None], Awaitable[TransactionResult]],
    unsupported_message: str,
) -> TransactionResult:
    """Use a real replica-set or mongos transaction, or the explicit fake fallback."""
    database = collection.database
    client = database.client
    if not hasattr(client, "start_session"):
        return await callback(None)
    hello = await database.command({"hello": 1})
    if not hello.get("setName") and hello.get("msg") != "isdbgrid":
        raise ManifestStorageError(unsupported_message, retryable=False)
    async with client.start_session() as session:
        return await session.with_transaction(callback)


# Runtime environment settings


async def read_environment_settings() -> list[dict[str, Any]]:
    """Return every typed setting document, including the revision row."""
    cursor = _collection(EnvironmentDocument).find({}).sort([(_ID, ASCENDING)])
    return [raw async for raw in cursor]


class _SettingsOverwriteError(Exception):
    """Abort a transaction when the settings revision changed."""


async def _apply_environment_settings(
    documents: list[EnvironmentDocument],
    *,
    expected_updated_at: datetime | None,
    session: AsyncClientSession | None,
) -> None:
    """Replace a complete settings row set inside one transaction session."""
    collection = _collection(EnvironmentDocument)
    revision = next(document for document in documents if document.id == SETTINGS_REVISION_KEY)
    if expected_updated_at is None:
        for document in documents:
            await collection.insert_one(document.model_dump(by_alias=True), session=session)
        return
    result = await collection.update_one(
        {_ID: SETTINGS_REVISION_KEY, "updated_at": expected_updated_at},
        {"$set": revision.model_dump(by_alias=True)},
        session=session,
    )
    if result.matched_count != 1:
        raise _SettingsOverwriteError
    for document in documents:
        if document.id == SETTINGS_REVISION_KEY:
            continue
        await collection.replace_one(
            {_ID: document.id},
            document.model_dump(by_alias=True),
            upsert=True,
            session=session,
        )


async def write_environment_settings(
    documents: list[EnvironmentDocument], *, expected_updated_at: datetime | None
) -> bool:
    """Atomically replace every setting row, or fail clearly without transaction support."""

    async def commit(session: AsyncClientSession | None) -> None:
        await _apply_environment_settings(
            documents,
            expected_updated_at=expected_updated_at,
            session=session,
        )

    try:
        await _run_transaction(
            _collection(EnvironmentDocument),
            callback=commit,
            unsupported_message=(
                "MongoDB multi-row settings updates require replica-set transaction support."
            ),
        )
    except (_SettingsOverwriteError, DuplicateKeyError):
        return False
    return True


# Relational draw creation and activation


async def read_active_draw_id(*, session: AsyncClientSession | None = None) -> str | None:
    """Return the active draw id from its setting row."""
    raw = await _collection(EnvironmentDocument).find_one({_ID: "active_draw_id"}, session=session)
    return str(raw["value"]) if raw and raw.get("value") else None


async def ensure_environment_documents(documents: list[EnvironmentDocument]) -> None:
    """Create the complete settings row set only when it has never been initialized."""
    if await _collection(EnvironmentDocument).find_one({}):
        return
    await write_environment_settings(documents, expected_updated_at=None)


async def insert_draw_documents(
    draw: DrawDocument, participants: list[ParticipantDocument]
) -> None:
    """Insert one inactive draw and all participant documents without activating it."""
    await _collection(DrawDocument).insert_one(draw.model_dump(by_alias=True))
    for participant in participants:
        await _collection(ParticipantDocument).insert_one(participant.model_dump(by_alias=True))


async def activate_draw(
    draw_id: str,
    *,
    expected_active_draw_id: str | None,
) -> bool:
    """Atomically publish one draw through a revision-guarded settings save."""
    raw_rows = await read_environment_settings()
    if not raw_rows:
        return False
    by_key = {str(row["_id"]): row for row in raw_rows}
    if by_key.get("active_draw_id", {}).get("value") != expected_active_draw_id:
        return False
    revision_row = by_key[SETTINGS_REVISION_KEY]
    updated_at = max(
        bson_datetime(datetime.now(UTC)),
        revision_row["updated_at"] + timedelta(milliseconds=1),
    )
    documents = [EnvironmentDocument.model_validate(row) for row in raw_rows]
    next_revision = int(revision_row["value"]) + 1
    replacements = {
        SETTINGS_REVISION_KEY: next_revision,
        "active_draw_id": draw_id,
        "registration_open": False,
    }
    updated_documents = [
        EnvironmentDocument(
            id=document.id,
            value=replacements.get(document.id, document.value),
            updated_at=updated_at,
        )
        for document in documents
    ]
    return await write_environment_settings(
        updated_documents, expected_updated_at=revision_row["updated_at"]
    )


async def read_draw_document(draw_id: str) -> dict[str, Any] | None:
    """Read one target draw document by id."""
    return await _collection(DrawDocument).find_one({_ID: draw_id})


async def read_relational_registrations() -> list[dict[str, Any]]:
    """Read all signup documents in stable organizer order."""
    cursor = _collection(RelationalRegistrationDocument).find({}).sort([("_id", ASCENDING)])
    return [raw async for raw in cursor]


async def read_registration_metadata() -> list[tuple[str, datetime]]:
    """Read plaintext signup identifiers and timestamps without sealed contact blobs."""
    cursor = (
        _collection(RelationalRegistrationDocument)
        .find({}, {_ID: 1, "registered_at": 1})
        .sort([(_ID, ASCENDING)])
    )
    return [(str(raw[_ID]), raw["registered_at"]) async for raw in cursor]


async def replace_relational_registrations(
    documents: list[RelationalRegistrationDocument],
    giver_ids: set[str],
    *,
    session: AsyncClientSession | None = None,
) -> None:
    """Upsert the reviewed signup set and remove rows no longer present."""
    collection = _collection(RelationalRegistrationDocument)
    for document in documents:
        raw = document.model_dump(by_alias=True)
        await collection.replace_one({_ID: document.id}, raw, upsert=True, session=session)
    if giver_ids:
        await collection.delete_many(
            {_ID: {"$nin": list(giver_ids)}},
            session=session,
        )
    else:
        await collection.delete_many({}, session=session)


async def replace_relational_registrations_transactional(
    *,
    documents: list[RelationalRegistrationDocument],
    giver_ids: set[str],
    settings_documents: list[EnvironmentDocument],
    expected_updated_at: datetime | None,
) -> bool:
    """Replace signups and the registration setting in one MongoDB transaction."""

    async def commit(session: AsyncClientSession | None) -> None:
        try:
            await _apply_environment_settings(
                settings_documents,
                expected_updated_at=expected_updated_at,
                session=session,
            )
        except DuplicateKeyError as exc:
            raise _SettingsOverwriteError from exc
        await replace_relational_registrations(documents, giver_ids, session=session)

    try:
        await _run_transaction(
            _collection(RelationalRegistrationDocument),
            callback=commit,
            unsupported_message=(
                "MongoDB registration updates require replica-set transaction support."
            ),
        )
    except _SettingsOverwriteError:
        return False
    return True


async def read_participant_document(draw_id: str, giver_id: str) -> dict[str, Any] | None:
    """Read one participant document by its focused compound key."""
    return await _collection(ParticipantDocument).find_one(
        {_ID: _participant_id(draw_id, giver_id)}
    )


async def read_participant_documents(draw_id: str) -> list[dict[str, Any]]:
    """Read all participant documents for one draw in stable manifest order."""
    cursor = (
        _collection(ParticipantDocument).find({"draw_id": draw_id}).sort([("giver_id", ASCENDING)])
    )
    return [raw async for raw in cursor]


async def read_campaign_documents(draw_id: str) -> list[dict[str, Any]]:
    """Read target email outcome documents for one draw."""
    cursor = _collection(EmailDocument).find({"draw_id": draw_id})
    return [raw async for raw in cursor]


# Relational pairing swaps


async def _apply_pairing_swap(
    *,
    draw_id: str,
    expected_manifest_hash: str,
    selected: list[tuple[dict[str, Any], dict[str, Any]]],
    draw_updates: dict[str, Any],
    session: AsyncClientSession | None,
) -> None:
    """Apply all selected participant changes and the draw seal under one session."""
    participants = _collection(ParticipantDocument)
    for expected, updated in selected:
        result = await participants.update_one(expected, {"$set": updated}, session=session)
        if result.matched_count != 1:
            raise ManifestOverwriteError("The draw changed. Preview again.")
    result = await _collection(DrawDocument).update_one(
        {"_id": draw_id, "manifest_hash": expected_manifest_hash},
        {"$set": draw_updates},
        session=session,
    )
    if result.matched_count != 1:
        raise ManifestOverwriteError("The draw changed. Preview again.")


async def swap_pairings_transactional(
    *,
    draw_id: str,
    expected_manifest_hash: str,
    selected: list[tuple[dict[str, Any], dict[str, Any]]],
    draw_updates: dict[str, Any],
) -> None:
    """Run the four-write swap in one Mongo transaction, or fail clearly if unavailable."""

    async def commit(session: AsyncClientSession | None) -> None:
        await _apply_pairing_swap(
            draw_id=draw_id,
            expected_manifest_hash=expected_manifest_hash,
            selected=selected,
            draw_updates=draw_updates,
            session=session,
        )

    await _run_transaction(
        _collection(DrawDocument),
        callback=commit,
        unsupported_message="MongoDB pairing swaps require replica-set transaction support.",
    )


# Targeted participant and campaign writes


def _participant_id(draw_id: str, giver_id: str) -> dict[str, str]:
    """Build the exact compound MongoDB participant key."""
    return {"draw_id": draw_id, "giver_id": giver_id}


async def participant_ids_exist(
    draw_id: str,
    giver_ids: list[str],
    *,
    session: AsyncClientSession | None = None,
) -> bool:
    """Return True only when every requested participant document exists."""
    for giver_id in set(giver_ids):
        if (
            await _collection(ParticipantDocument).find_one(
                {_ID: _participant_id(draw_id, giver_id)},
                session=session,
            )
            is None
        ):
            return False
    return True


async def record_participant_reveal(draw_id: str, giver_id: str, revealed_at: datetime) -> bool:
    """Atomically increment one reveal count and its independent timestamps."""
    result = await _collection(ParticipantDocument).update_one(
        {_ID: _participant_id(draw_id, giver_id)},
        [
            {
                "$set": {
                    "status": ParticipantStatus.REVEALED.value,
                    "first_revealed_at": {"$ifNull": ["$first_revealed_at", revealed_at]},
                    "last_revealed_at": revealed_at,
                }
            },
            {"$set": {"reveal_count": {"$add": ["$reveal_count", 1]}}},
        ],
    )
    return result.matched_count == 1


async def mark_fallback_participants_sent(
    draw_id: str, giver_ids: list[str], sent_at: datetime
) -> None:
    """Mark only still-pending selected participants as fallback sent."""
    selected = set(giver_ids)
    for raw in await read_participant_documents(draw_id):
        if raw["giver_id"] not in selected or raw["status"] != ParticipantStatus.PENDING.value:
            continue
        await _collection(ParticipantDocument).update_one(
            {_ID: raw[_ID]},
            {
                "$set": {
                    "status": ParticipantStatus.FALLBACK_SENT.value,
                    "last_revealed_at": sent_at,
                }
            },
        )


async def reset_participant_status(
    draw_id: str,
    *,
    giver_ids: list[str] | None,
    only_fallback_sent: bool,
) -> None:
    """Reset selected status fields while preserving immutable pairing fields."""
    query: dict[str, Any] = {"draw_id": draw_id}
    if giver_ids is not None:
        query["giver_id"] = {"$in": giver_ids}
    if only_fallback_sent:
        query["status"] = ParticipantStatus.FALLBACK_SENT.value
    for raw in await read_participant_documents(draw_id):
        if giver_ids is not None and raw["giver_id"] not in giver_ids:
            continue
        if only_fallback_sent and raw["status"] != ParticipantStatus.FALLBACK_SENT.value:
            continue
        values: dict[str, Any] = {
            "status": ParticipantStatus.PENDING.value,
            "first_revealed_at": None,
            "last_revealed_at": None,
            "reveal_count": 0,
        }
        if (
            raw["status"] != ParticipantStatus.PENDING.value
            or int(raw["reveal_count"]) > 0
            or raw.get("dispatched") is True
        ):
            values["previously_disclosed"] = True
        if not only_fallback_sent:
            values["dispatched"] = None
            values["dispatched_at"] = None
        await _collection(ParticipantDocument).update_one({_ID: raw[_ID]}, {"$set": values})


async def record_participant_dispatch(
    draw_id: str,
    giver_id: str,
    *,
    dispatched: bool | None,
    updated_at: datetime | None,
) -> bool:
    """Update one dispatch answer and use ``None`` for both cleared fields."""
    result = await _collection(ParticipantDocument).update_one(
        {_ID: _participant_id(draw_id, giver_id)},
        {"$set": {"dispatched": dispatched, "dispatched_at": updated_at}},
    )
    return result.matched_count == 1


async def record_participant_receipt(
    draw_id: str,
    giver_id: str,
    *,
    received: bool | None,
    updated_at: datetime | None,
) -> bool:
    """Update one receipt answer and use ``None`` for both cleared fields."""
    result = await _collection(ParticipantDocument).update_one(
        {_ID: _participant_id(draw_id, giver_id)},
        {"$set": {"received": received, "received_at": updated_at}},
    )
    return result.matched_count == 1


async def read_thank_you_record(draw_id: str, recipient_giver_id: str) -> dict[str, Any] | None:
    """Read one encrypted aggregate from its dedicated collection."""
    return await _collection(ThankYouDocument).find_one(
        {
            _ID: {
                "draw_id": draw_id,
                "recipient_giver_id": recipient_giver_id,
            }
        }
    )


async def read_guess_game_record(environment: str, draw_id: str) -> dict[str, Any] | None:
    """Read one encrypted guessing-game state by its environment and draw."""
    return await _collection(GuessGameDocument).find_one(
        {_ID: {"environment": environment, "draw_id": draw_id}}
    )


async def write_guess_game_record(
    document: GuessGameDocument, *, expected_revision: int | None
) -> bool:
    """Insert or CAS one game for the active draw; reads hide rows of replaced draws."""

    async def commit(session: AsyncClientSession | None) -> bool:
        if await read_active_draw_id(session=session) != document.draw_id:
            return False
        collection = _collection(GuessGameDocument)
        if expected_revision is None:
            await collection.insert_one(document.model_dump(by_alias=True), session=session)
            return True
        result = await collection.update_one(
            {
                _ID: document.id.model_dump(),
                "revision": expected_revision,
            },
            {
                "$set": {
                    "revision": document.revision,
                    "state_ciphertext": document.state_ciphertext,
                    "updated_at": document.updated_at,
                }
            },
            session=session,
        )
        return result.matched_count == 1

    try:
        return await _run_transaction(
            _collection(GuessGameDocument),
            callback=commit,
            unsupported_message=(
                "MongoDB guess-game updates require replica-set transaction support."
            ),
        )
    except DuplicateKeyError:
        return False


async def _apply_positive_receipt_thank_you(
    *,
    draw_id: str,
    giver_id: str,
    thank_you_document: ThankYouDocument,
    updated_at: datetime,
    queued_at: int,
    scope: str,
    expires_at: int,
    session: AsyncClientSession | None,
) -> bool:
    """Idempotently create thank-you content and queue intent with receipt set to Yes."""
    if await read_thank_you_record(draw_id, giver_id) is not None:
        return False
    row = await read_participant_document(draw_id, giver_id)
    if row is None:
        return False
    receipt_at = row.get("received_at") if row.get("received") is True else updated_at
    result = await _collection(ParticipantDocument).update_one(
        {_ID: _participant_id(draw_id, giver_id)},
        {"$set": {"received": True, "received_at": receipt_at}},
        session=session,
    )
    if result.matched_count != 1:
        return False
    await _collection(ThankYouDocument).insert_one(
        thank_you_document.model_dump(by_alias=True), session=session
    )
    kind = RecoveryKind.THANK_YOU.value
    request = RecoveryRequestDocument(
        id=request_id(scope, giver_id, kind),
        scope=scope,
        giver_id=giver_id,
        kind=kind,
        state=RecoveryState.PENDING.value,
        ready_at=queued_at,
        expires_at=expires_at,
    )
    await _collection(RecoveryRequestDocument).insert_one(
        request.model_dump(by_alias=True), session=session
    )
    return True


async def record_positive_receipt_thank_you(
    *,
    draw_id: str,
    giver_id: str,
    thank_you_document: ThankYouDocument,
    updated_at: datetime,
    queued_at: int,
    scope: str,
    expires_at: int,
) -> bool:
    """Commit positive receipt, content and queue intent with replica-set transactions."""
    created = False

    async def commit(session: AsyncClientSession | None) -> None:
        nonlocal created
        created = await _apply_positive_receipt_thank_you(
            draw_id=draw_id,
            giver_id=giver_id,
            thank_you_document=thank_you_document,
            updated_at=updated_at,
            queued_at=queued_at,
            scope=scope,
            expires_at=expires_at,
            session=session,
        )

    await _run_transaction(
        _collection(ParticipantDocument),
        callback=commit,
        unsupported_message=(
            "MongoDB thank-you submissions require replica-set transaction support."
        ),
    )
    return created


def bson_datetime(value: datetime) -> datetime:
    """Normalize Python datetimes to MongoDB's millisecond precision."""
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


async def campaign_result_matches_previous(
    draw_id: str,
    kind: EmailCampaignKind,
    previous: CampaignDelivery,
    *,
    session: AsyncClientSession | None = None,
) -> bool:
    """Check that all previously recorded participant outcomes still match."""
    expected = dict.fromkeys(previous.sent, RecoveryState.SENT)
    expected.update(dict.fromkeys(previous.failed, RecoveryState.FAILED))
    for giver_id, state in expected.items():
        document_id = EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind.value)
        raw = await _collection(EmailDocument).find_one(
            {_ID: document_id.model_dump()},
            session=session,
        )
        if (
            raw is None
            or raw.get("state") != state.value
            or raw.get("sent_at") != bson_datetime(datetime.fromisoformat(previous.recorded_at))
        ):
            return False
    return True


async def upsert_campaign_result(
    *,
    draw_id: str,
    kind: EmailCampaignKind,
    giver_id: str,
    state: RecoveryState,
    sent_at: datetime,
    arrival_date_label: str,
    expected_state: RecoveryState | None = None,
    expected_sent_at: datetime | None = None,
    session: AsyncClientSession | None = None,
) -> bool:
    """Insert or replace one participant campaign outcome document."""
    document_id = EmailDocumentId(draw_id=draw_id, giver_id=giver_id, kind=kind.value)
    condition: dict[str, Any] = {_ID: document_id.model_dump()}
    if expected_state is not None and expected_sent_at is not None:
        condition.update(
            {
                "state": expected_state.value,
                "sent_at": bson_datetime(expected_sent_at),
            }
        )
    result = await _collection(EmailDocument).update_one(
        condition,
        {
            "$set": {
                "draw_id": draw_id,
                "giver_id": giver_id,
                "kind": kind.value,
                "state": state.value,
                "sent_at": bson_datetime(sent_at),
                "arrival_date_label": arrival_date_label or None,
                "updated_at": bson_datetime(sent_at),
            },
            "$setOnInsert": {
                "queued_at": bson_datetime(sent_at),
                "ready_at": bson_datetime(sent_at),
                "include_revealed": False,
            },
        },
        upsert=expected_state is None,
        session=session,
    )
    return result.matched_count == 1


async def mark_campaign_dispatch_requested(
    draw_id: str,
    giver_ids: list[str],
    *,
    sent_at: datetime,
    arrival_date_label: str,
    session: AsyncClientSession | None = None,
) -> None:
    """Set only dispatch request fields for acknowledged recipients."""
    for giver_id in giver_ids:
        await _collection(ParticipantDocument).update_one(
            {_ID: _participant_id(draw_id, giver_id)},
            {
                "$set": {
                    "dispatch_requested_at": sent_at,
                    "dispatch_arrival_label": arrival_date_label,
                }
            },
            session=session,
        )


async def mark_campaign_receipt_requested(
    draw_id: str,
    giver_ids: list[str],
    *,
    sent_at: datetime,
    arrival_date_label: str,
    session: AsyncClientSession | None = None,
) -> None:
    """Set only receipt request fields for acknowledged recipients."""
    for giver_id in giver_ids:
        await _collection(ParticipantDocument).update_one(
            {_ID: _participant_id(draw_id, giver_id)},
            {
                "$set": {
                    "receipt_requested_at": sent_at,
                    "receipt_arrival_label": arrival_date_label,
                }
            },
            session=session,
        )


async def mark_campaign_fallback_sent(
    draw_id: str,
    giver_ids: list[str],
    sent_at: datetime,
    *,
    session: AsyncClientSession | None = None,
) -> None:
    """Mark only still-pending fallback participants."""
    for giver_id in giver_ids:
        await _collection(ParticipantDocument).update_one(
            {
                _ID: _participant_id(draw_id, giver_id),
                "status": ParticipantStatus.PENDING.value,
            },
            {
                "$set": {
                    "status": ParticipantStatus.FALLBACK_SENT.value,
                    "last_revealed_at": sent_at,
                }
            },
            session=session,
        )


async def record_campaign_result_transactional(
    draw_id: str,
    kind: EmailCampaignKind,
    delivery: CampaignDelivery,
    *,
    previous: CampaignDelivery | None = None,
) -> None:
    """Atomically store one acknowledged campaign result after delivery completes."""
    giver_ids = list(dict.fromkeys((*delivery.sent, *delivery.failed)))
    recorded_at = datetime.fromisoformat(delivery.recorded_at)

    async def commit(session: AsyncClientSession | None) -> None:
        if not await participant_ids_exist(draw_id, giver_ids, session=session):
            raise TargetedWriteUnavailableError("Relational participant documents are unavailable.")
        if previous is not None and not await campaign_result_matches_previous(
            draw_id,
            kind,
            previous,
            session=session,
        ):
            raise ManifestOverwriteError("The campaign changed before the result write.")
        for giver_id in delivery.sent:
            expected_state = (
                RecoveryState.SENT
                if previous is not None and giver_id in previous.sent
                else (
                    RecoveryState.FAILED
                    if previous is not None and giver_id in previous.failed
                    else None
                )
            )
            written = await upsert_campaign_result(
                draw_id=draw_id,
                kind=kind,
                giver_id=giver_id,
                state=RecoveryState.SENT,
                sent_at=recorded_at,
                arrival_date_label=delivery.arrival_date_label,
                expected_state=expected_state,
                expected_sent_at=(
                    datetime.fromisoformat(previous.recorded_at)
                    if expected_state is not None and previous is not None
                    else None
                ),
                session=session,
            )
            if expected_state is not None and not written:
                raise ManifestOverwriteError("The campaign changed before the result write.")
        for giver_id in delivery.failed:
            expected_state = (
                RecoveryState.FAILED
                if previous is not None and giver_id in previous.failed
                else (
                    RecoveryState.SENT
                    if previous is not None and giver_id in previous.sent
                    else None
                )
            )
            written = await upsert_campaign_result(
                draw_id=draw_id,
                kind=kind,
                giver_id=giver_id,
                state=RecoveryState.FAILED,
                sent_at=recorded_at,
                arrival_date_label=delivery.arrival_date_label,
                expected_state=expected_state,
                expected_sent_at=(
                    datetime.fromisoformat(previous.recorded_at)
                    if expected_state is not None and previous is not None
                    else None
                ),
                session=session,
            )
            if expected_state is not None and not written:
                raise ManifestOverwriteError("The campaign changed before the result write.")
        if kind in DISPATCH_KINDS:
            await mark_campaign_dispatch_requested(
                draw_id,
                list(delivery.sent),
                sent_at=recorded_at,
                arrival_date_label=delivery.arrival_date_label,
                session=session,
            )
        if kind in RECEIPT_KINDS:
            await mark_campaign_receipt_requested(
                draw_id,
                list(delivery.sent),
                sent_at=recorded_at,
                arrival_date_label=delivery.arrival_date_label,
                session=session,
            )
        if kind == EmailCampaignKind.UNREVEALED_FALLBACK:
            await mark_campaign_fallback_sent(
                draw_id,
                list(delivery.sent),
                recorded_at,
                session=session,
            )

    await _run_transaction(
        _collection(EmailDocument),
        callback=commit,
        unsupported_message=(
            "MongoDB campaign result updates require replica-set transaction support."
        ),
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


async def campaign_targets_since(draw_id: str, kind: str, started_at: datetime) -> tuple[str, ...]:
    """Return exact campaign targets queued after one scheduler claim started."""
    cursor = (
        _collection(EmailDocument)
        .find({"draw_id": draw_id, "kind": kind, "queued_at": {"$gt": started_at}})
        .sort([("giver_id", ASCENDING)])
    )
    targets = [str(raw["giver_id"]) async for raw in cursor]
    return tuple(targets)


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
    """Requeue unchanged confirmed-failure campaign rows only."""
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
