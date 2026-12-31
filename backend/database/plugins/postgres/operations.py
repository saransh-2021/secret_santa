"""SQL statements for the postgres plugin; each runs inside the caller's transaction."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Text, case, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    SETTINGS_REVISION_KEY,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database.plugins.postgres.models import (
    DrawRecord,
    EmailRecord,
    EnvironmentRecord,
    GuessGameRecord,
    ParticipantRecord,
    RecoveryRequestRecord,
    RecoveryWorkerRecord,
    RelationalRegistrationRecord,
    ThankYouRecord,
)
from backend.models.domain import CampaignDelivery

_SQLITE_DIALECT = "sqlite"


def _insert(conn: AsyncConnection, model: type[Any]) -> Any:
    """Dialect insert supporting ON CONFLICT; SQLite is used only by offline tests."""
    builder = sqlite_insert if conn.dialect.name == _SQLITE_DIALECT else postgres_insert
    return builder(model)


async def notify_change(conn: AsyncConnection, channel: str, domain: str) -> None:
    """Emit a transactional PostgreSQL NOTIFY when executing on PostgreSQL."""
    if conn.dialect.name == _SQLITE_DIALECT:
        return
    await conn.execute(select(func.pg_notify(channel, domain)))


# Runtime environment settings


async def read_environment_settings(conn: AsyncConnection) -> list[dict[str, Any]]:
    """Return all typed settings rows, including the revision row."""
    result = await conn.execute(select(EnvironmentRecord.__table__).order_by(EnvironmentRecord.key))
    return [dict(row) for row in result.mappings()]


async def read_setting_value(conn: AsyncConnection, key: str) -> Any:
    """Return one setting value, or None when the row does not exist."""
    return await conn.scalar(select(EnvironmentRecord.value).where(EnvironmentRecord.key == key))


async def write_environment_settings(
    conn: AsyncConnection,
    rows: Sequence[dict[str, Any]],
    *,
    expected_updated_at: object,
) -> bool:
    """Atomically replace every setting row after CAS on the shared revision row."""
    revision = next(row for row in rows if row["key"] == SETTINGS_REVISION_KEY)
    if expected_updated_at is None:
        await conn.execute(_insert(conn, EnvironmentRecord).values(list(rows)))
        return True
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(
            EnvironmentRecord.key == SETTINGS_REVISION_KEY,
            EnvironmentRecord.updated_at == expected_updated_at,
        )
        .values(value=revision["value"], updated_at=revision["updated_at"])
        .returning(EnvironmentRecord.key)
    )
    if result.scalar_one_or_none() is None:
        return False
    for row in rows:
        if row["key"] == SETTINGS_REVISION_KEY:
            continue
        await conn.execute(
            _insert(conn, EnvironmentRecord)
            .values(**row)
            .on_conflict_do_update(
                index_elements=[EnvironmentRecord.key],
                set_={"value": row["value"], "updated_at": row["updated_at"]},
            )
        )
    return True


# Relational draw creation and activation


async def read_active_draw_id(conn: AsyncConnection) -> str | None:
    """Return the active draw id from the active_draw_id setting row."""
    value = await read_setting_value(conn, "active_draw_id")
    return str(value) if value else None


def _active_draw_matches(draw_id: str) -> ColumnElement[bool]:
    """Return a cross-dialect predicate for the serialized active-draw JSON value."""
    return cast(EnvironmentRecord.value, Text) == json.dumps(draw_id)


async def lock_active_draw(conn: AsyncConnection, draw_id: str) -> bool:
    """Lock the active-draw row when it still names the requested draw."""
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(
            EnvironmentRecord.key == "active_draw_id",
            _active_draw_matches(draw_id),
        )
        .values(updated_at=EnvironmentRecord.updated_at)
        .returning(EnvironmentRecord.key)
    )
    return result.scalar_one_or_none() is not None


async def read_guess_game_record(
    conn: AsyncConnection, environment: str, draw_id: str
) -> dict[str, Any] | None:
    """Read one guessing-game row only while its draw is active."""
    active_draw_exists = (
        select(EnvironmentRecord.key)
        .where(
            EnvironmentRecord.key == "active_draw_id",
            _active_draw_matches(draw_id),
        )
        .exists()
    )
    result = await conn.execute(
        select(GuessGameRecord.__table__).where(
            GuessGameRecord.environment == environment,
            GuessGameRecord.draw_id == draw_id,
            active_draw_exists,
        )
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def write_guess_game_record(
    conn: AsyncConnection,
    *,
    environment: str,
    draw_id: str,
    revision: int,
    state_ciphertext: str,
    updated_at: datetime,
    expected_revision: int | None,
) -> bool:
    """Insert or compare-and-swap one environment's guessing-game row."""
    if expected_revision is None:
        statement = (
            _insert(conn, GuessGameRecord)
            .values(
                environment=environment,
                draw_id=draw_id,
                revision=revision,
                state_ciphertext=state_ciphertext,
                updated_at=updated_at,
            )
            .on_conflict_do_nothing(
                index_elements=[GuessGameRecord.environment, GuessGameRecord.draw_id]
            )
        )
    else:
        statement = (
            update(GuessGameRecord)
            .where(
                GuessGameRecord.environment == environment,
                GuessGameRecord.draw_id == draw_id,
                GuessGameRecord.revision == expected_revision,
            )
            .values(
                revision=revision,
                state_ciphertext=state_ciphertext,
                updated_at=updated_at,
            )
        )
    result = await conn.execute(statement.returning(GuessGameRecord.draw_id))
    return result.scalar_one_or_none() is not None


async def ensure_environment_rows(conn: AsyncConnection, rows: Sequence[dict[str, Any]]) -> None:
    """Create the complete settings row set only when it has never been initialized."""
    if await conn.scalar(select(func.count()).select_from(EnvironmentRecord)):
        return
    await conn.execute(_insert(conn, EnvironmentRecord).values(list(rows)))


async def insert_draw_rows(
    conn: AsyncConnection,
    *,
    draw: dict[str, Any],
    participants: Sequence[dict[str, Any]],
) -> None:
    """Insert one inactive draw and all participant rows in a short transaction."""
    await conn.execute(_insert(conn, DrawRecord).values(**draw))
    if participants:
        await conn.execute(_insert(conn, ParticipantRecord).values(list(participants)))


def _storage_now() -> datetime:
    """Return a canonical timestamp that survives database and domain-model round trips."""
    current = datetime.now(UTC)
    return current.replace(microsecond=(current.microsecond // 1000) * 1000)


async def activate_draw(
    conn: AsyncConnection,
    draw_id: str,
    *,
    expected_active_draw_id: str | None,
) -> bool:
    """Conditionally publish one fully inserted draw through the singleton settings version."""
    revision_result = await conn.execute(
        select(EnvironmentRecord.__table__).where(EnvironmentRecord.key == SETTINGS_REVISION_KEY)
    )
    revision = revision_result.mappings().one_or_none()
    if revision is None or await read_active_draw_id(conn) != expected_active_draw_id:
        return False
    previous_updated_at = revision["updated_at"]
    if previous_updated_at.tzinfo is None:
        previous_updated_at = previous_updated_at.replace(tzinfo=UTC)
    updated_at = max(_storage_now(), previous_updated_at + timedelta(milliseconds=1))
    changed_revision = int(revision["value"]) + 1
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(
            EnvironmentRecord.key == SETTINGS_REVISION_KEY,
            EnvironmentRecord.updated_at == revision["updated_at"],
        )
        .values(value=changed_revision, updated_at=updated_at)
        .returning(EnvironmentRecord.key)
    )
    if result.scalar_one_or_none() is None:
        return False
    changes = {"active_draw_id": draw_id, "registration_open": False}
    for key, value in changes.items():
        await conn.execute(
            _insert(conn, EnvironmentRecord)
            .values(key=key, value=value, updated_at=updated_at)
            .on_conflict_do_update(
                index_elements=[EnvironmentRecord.key],
                set_={"value": value, "updated_at": updated_at},
            )
        )
    return True


async def read_draw_row(conn: AsyncConnection, draw_id: str) -> dict[str, Any] | None:
    """Read one target draw row by id."""
    result = await conn.execute(select(DrawRecord.__table__).where(DrawRecord.draw_id == draw_id))
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def read_relational_registrations(conn: AsyncConnection) -> list[dict[str, Any]]:
    """Read all signup rows in stable organizer order."""
    result = await conn.execute(
        select(RelationalRegistrationRecord.__table__).order_by(
            RelationalRegistrationRecord.giver_id
        )
    )
    return [dict(row) for row in result.mappings()]


async def read_registration_metadata(conn: AsyncConnection) -> list[tuple[str, datetime]]:
    """Read plaintext signup identifiers and timestamps without sealed contact blobs."""
    result = await conn.execute(
        select(
            RelationalRegistrationRecord.giver_id,
            RelationalRegistrationRecord.registered_at,
        ).order_by(RelationalRegistrationRecord.giver_id)
    )
    return [(str(giver_id), registered_at) for giver_id, registered_at in result.all()]


async def replace_relational_registrations(
    conn: AsyncConnection, rows: Sequence[dict[str, Any]]
) -> None:
    """Replace the complete pre-draw signup set in one transaction."""
    await conn.execute(delete(RelationalRegistrationRecord))
    if rows:
        await conn.execute(_insert(conn, RelationalRegistrationRecord).values(list(rows)))


async def read_participant_row(
    conn: AsyncConnection, draw_id: str, giver_id: str
) -> dict[str, Any] | None:
    """Read one participant row by its focused relational key."""
    result = await conn.execute(
        select(ParticipantRecord.__table__).where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id == giver_id,
        )
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def read_participant_rows(conn: AsyncConnection, draw_id: str) -> list[dict[str, Any]]:
    """Read all target participant rows for one draw in stable manifest order."""
    result = await conn.execute(
        select(ParticipantRecord.__table__)
        .where(ParticipantRecord.draw_id == draw_id)
        .order_by(ParticipantRecord.giver_id)
    )
    return [dict(row) for row in result.mappings()]


async def read_campaign_rows(conn: AsyncConnection, draw_id: str) -> list[dict[str, Any]]:
    """Read target email outcome rows for one draw."""
    result = await conn.execute(select(EmailRecord.__table__).where(EmailRecord.draw_id == draw_id))
    return [dict(row) for row in result.mappings()]


# Targeted participant and campaign writes


async def participant_ids_exist(
    conn: AsyncConnection, draw_id: str, giver_ids: Sequence[str]
) -> bool:
    """Return True only when every requested participant row exists in the draw."""
    unique_ids = set(giver_ids)
    if not unique_ids:
        return True
    result = await conn.scalar(
        select(func.count())
        .select_from(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id.in_(unique_ids),
        )
    )
    return int(result or 0) == len(unique_ids)


async def compare_and_swap_pairing(
    conn: AsyncConnection,
    *,
    draw_id: str,
    giver_id: str,
    expected: dict[str, Any],
    updated: dict[str, Any],
) -> bool:
    """Replace only pairing fields if the selected participant row is still unchanged."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id == giver_id,
            *(getattr(ParticipantRecord, field) == value for field, value in expected.items()),
        )
        .values(**updated)
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def compare_and_swap_draw_seal(
    conn: AsyncConnection,
    *,
    draw_id: str,
    expected_manifest_hash: str,
    updated: dict[str, Any],
) -> bool:
    """Replace proof and seal fields only if the old manifest hash still matches."""
    result = await conn.execute(
        update(DrawRecord)
        .where(
            DrawRecord.draw_id == draw_id,
            DrawRecord.manifest_hash == expected_manifest_hash,
        )
        .values(**updated)
        .returning(DrawRecord.draw_id)
    )
    return result.scalar_one_or_none() is not None


async def record_participant_reveal(
    conn: AsyncConnection, draw_id: str, giver_id: str, revealed_at: datetime
) -> bool:
    """Atomically increment one reveal count and its independent timestamps."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(ParticipantRecord.draw_id == draw_id, ParticipantRecord.giver_id == giver_id)
        .values(
            status=ParticipantStatus.REVEALED.value,
            reveal_count=ParticipantRecord.reveal_count + 1,
            first_revealed_at=func.coalesce(ParticipantRecord.first_revealed_at, revealed_at),
            last_revealed_at=revealed_at,
        )
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def mark_fallback_participants_sent(
    conn: AsyncConnection,
    draw_id: str,
    giver_ids: Sequence[str],
    sent_at: datetime,
) -> None:
    """Mark only still-pending selected participants as fallback sent."""
    await conn.execute(
        update(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id.in_(set(giver_ids)),
            ParticipantRecord.status == ParticipantStatus.PENDING.value,
        )
        .values(status=ParticipantStatus.FALLBACK_SENT.value, last_revealed_at=sent_at)
    )


async def reset_participant_status(
    conn: AsyncConnection,
    draw_id: str,
    *,
    giver_ids: Sequence[str] | None,
    only_fallback_sent: bool,
) -> None:
    """Reset selected status fields while preserving immutable pairing fields."""
    condition = ParticipantRecord.draw_id == draw_id
    if giver_ids is not None:
        condition &= ParticipantRecord.giver_id.in_(set(giver_ids))
    if only_fallback_sent:
        condition &= ParticipantRecord.status == ParticipantStatus.FALLBACK_SENT.value
    values: dict[str, Any] = {
        "previously_disclosed": case(
            (
                (ParticipantRecord.status != ParticipantStatus.PENDING.value)
                | (ParticipantRecord.reveal_count > 0)
                | (ParticipantRecord.dispatched.is_(True)),
                True,
            ),
            else_=ParticipantRecord.previously_disclosed,
        ),
        "status": ParticipantStatus.PENDING.value,
        "first_revealed_at": None,
        "last_revealed_at": None,
        "reveal_count": 0,
    }
    if not only_fallback_sent:
        values["dispatched"] = None
        values["dispatched_at"] = None
    await conn.execute(update(ParticipantRecord).where(condition).values(**values))


async def record_participant_dispatch(
    conn: AsyncConnection,
    draw_id: str,
    giver_id: str,
    *,
    dispatched: bool | None,
    updated_at: datetime | None,
) -> bool:
    """Update one dispatch answer and use ``None`` for both cleared columns."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(ParticipantRecord.draw_id == draw_id, ParticipantRecord.giver_id == giver_id)
        .values(dispatched=dispatched, dispatched_at=updated_at)
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def record_participant_receipt(
    conn: AsyncConnection,
    draw_id: str,
    giver_id: str,
    *,
    received: bool | None,
    updated_at: datetime | None,
) -> bool:
    """Update one receipt answer and use ``None`` for both cleared columns."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(ParticipantRecord.draw_id == draw_id, ParticipantRecord.giver_id == giver_id)
        .values(received=received, received_at=updated_at)
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def record_first_positive_receipt(
    conn: AsyncConnection,
    draw_id: str,
    giver_id: str,
    *,
    updated_at: datetime,
) -> bool:
    """Set receipt Yes while retaining the timestamp of an existing manual Yes."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(ParticipantRecord.draw_id == draw_id, ParticipantRecord.giver_id == giver_id)
        .values(
            received=True,
            received_at=case(
                (ParticipantRecord.received.is_(True), ParticipantRecord.received_at),
                else_=updated_at,
            ),
        )
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def read_thank_you_record(
    conn: AsyncConnection, draw_id: str, recipient_giver_id: str
) -> dict[str, Any] | None:
    """Read one encrypted aggregate from its dedicated table."""
    result = await conn.execute(
        select(ThankYouRecord.__table__).where(
            ThankYouRecord.draw_id == draw_id,
            ThankYouRecord.recipient_giver_id == recipient_giver_id,
        )
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def insert_thank_you_record(conn: AsyncConnection, values: dict[str, object]) -> None:
    """Insert one immutable encrypted aggregate inside the caller's transaction."""
    await conn.execute(_insert(conn, ThankYouRecord).values(**values))


async def insert_thank_you_queue_intent(
    conn: AsyncConnection,
    *,
    scope: str,
    giver_id: str,
    ready_at: int,
    expires_at: int,
) -> None:
    """Insert one unique provider-neutral thank-you queue request atomically."""
    await conn.execute(
        _insert(conn, RecoveryRequestRecord).values(
            scope=scope,
            giver_id=giver_id,
            kind=RecoveryKind.THANK_YOU.value,
            state=RecoveryState.PENDING.value,
            ready_at=ready_at,
            expires_at=expires_at,
        )
    )


async def campaign_result_matches_previous(
    conn: AsyncConnection,
    draw_id: str,
    kind: EmailCampaignKind,
    previous: CampaignDelivery,
) -> bool:
    """Check that all previously recorded participant outcomes still match."""
    expected = dict.fromkeys(previous.sent, RecoveryState.SENT)
    expected.update(dict.fromkeys(previous.failed, RecoveryState.FAILED))
    if not expected:
        return True
    rows = await conn.execute(
        select(EmailRecord.giver_id, EmailRecord.state, EmailRecord.sent_at).where(
            EmailRecord.draw_id == draw_id,
            EmailRecord.kind == kind.value,
            EmailRecord.giver_id.in_(expected),
        )
    )
    found = {row.giver_id: (row.state, row.sent_at) for row in rows}
    expected_sent_at = datetime.fromisoformat(previous.recorded_at)

    def current_sent_at(giver_id: str) -> datetime | None:
        """Normalize SQLite's timezone-less timestamp to the canonical UTC value."""
        value = found[giver_id][1]
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    return set(found) == set(expected) and all(
        found[giver_id][0] == expected[giver_id].value
        and current_sent_at(giver_id) == expected_sent_at
        for giver_id in expected
    )


async def upsert_campaign_result(
    conn: AsyncConnection,
    *,
    draw_id: str,
    kind: EmailCampaignKind,
    giver_id: str,
    state: RecoveryState,
    sent_at: datetime,
    arrival_date_label: str,
) -> None:
    """Insert or replace one participant campaign outcome row."""
    values = {
        "draw_id": draw_id,
        "giver_id": giver_id,
        "kind": kind.value,
        "state": state.value,
        "queued_at": sent_at,
        "ready_at": sent_at,
        "sent_at": sent_at,
        "arrival_date_label": arrival_date_label or None,
        "updated_at": sent_at,
    }
    statement = _insert(conn, EmailRecord).values(**values)
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=[EmailRecord.draw_id, EmailRecord.giver_id, EmailRecord.kind],
            set_={
                "state": state.value,
                "sent_at": sent_at,
                "arrival_date_label": arrival_date_label or None,
                "updated_at": sent_at,
            },
        )
    )


async def mark_campaign_dispatch_requested(
    conn: AsyncConnection,
    draw_id: str,
    giver_ids: Sequence[str],
    *,
    sent_at: datetime,
    arrival_date_label: str,
) -> None:
    """Set only dispatch request fields for acknowledged recipients."""
    if not giver_ids:
        return
    await conn.execute(
        update(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id.in_(giver_ids),
        )
        .values(
            dispatch_requested_at=sent_at,
            dispatch_arrival_label=arrival_date_label,
        )
    )


async def mark_campaign_receipt_requested(
    conn: AsyncConnection,
    draw_id: str,
    giver_ids: Sequence[str],
    *,
    sent_at: datetime,
    arrival_date_label: str,
) -> None:
    """Set only receipt request fields for acknowledged recipients."""
    if not giver_ids:
        return
    await conn.execute(
        update(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id.in_(giver_ids),
        )
        .values(
            receipt_requested_at=sent_at,
            receipt_arrival_label=arrival_date_label,
        )
    )


async def mark_campaign_fallback_sent(
    conn: AsyncConnection, draw_id: str, giver_ids: Sequence[str], sent_at: datetime
) -> None:
    """Mark only still-pending fallback participants without changing other status fields."""
    if not giver_ids:
        return
    await conn.execute(
        update(ParticipantRecord)
        .where(
            ParticipantRecord.draw_id == draw_id,
            ParticipantRecord.giver_id.in_(giver_ids),
            ParticipantRecord.status == ParticipantStatus.PENDING.value,
        )
        .values(status=ParticipantStatus.FALLBACK_SENT.value, last_revealed_at=sent_at)
    )


# Unified email queue

_REQUESTS = RecoveryRequestRecord
_CAMPAIGNS = EmailRecord


async def active_campaign_exists(
    conn: AsyncConnection,
    draw_id: str,
    giver_ids: Sequence[str],
    kind: str,
    now: Any,
) -> bool:
    """Return whether a requested campaign has a pending or active leased row."""
    result = await conn.scalar(
        select(_CAMPAIGNS.giver_id)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.kind == kind,
            _CAMPAIGNS.giver_id.in_(giver_ids),
            ((_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now)),
            (_CAMPAIGNS.state == RecoveryState.PENDING)
            | ((_CAMPAIGNS.state == RecoveryState.SENDING) & (_CAMPAIGNS.ready_at > now)),
        )
        .limit(1)
    )
    return result is not None


async def enqueue_campaign_request(
    conn: AsyncConnection,
    *,
    draw_id: str,
    giver_id: str,
    kind: str,
    now: Any,
    expires_at: Any,
    arrival_date_label: str,
    include_revealed: bool,
) -> bool:
    """Insert or refresh one campaign intent only while no active row exists."""
    values = {
        "draw_id": draw_id,
        "giver_id": giver_id,
        "kind": kind,
        "state": RecoveryState.PENDING.value,
        "queued_at": now,
        "ready_at": now,
        "expires_at": expires_at,
        "claim": None,
        "token_digest": None,
        "token_until": None,
        "arrival_date_label": arrival_date_label,
        "include_revealed": include_revealed,
        "sent_at": None,
        "updated_at": now,
    }
    statement = _insert(conn, EmailRecord).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=[EmailRecord.draw_id, EmailRecord.giver_id, EmailRecord.kind],
        set_={
            name: value
            for name, value in values.items()
            if name not in {"draw_id", "giver_id", "kind"}
        },
        where=~(
            ((EmailRecord.expires_at.is_(None)) | (EmailRecord.expires_at > now))
            & (
                (EmailRecord.state == RecoveryState.PENDING)
                | ((EmailRecord.state == RecoveryState.SENDING) & (EmailRecord.ready_at > now))
            )
        ),
    ).returning(EmailRecord.giver_id)
    result = await conn.execute(statement)
    return result.scalar_one_or_none() is not None


async def ready_campaign_requests(
    conn: AsyncConnection,
    draw_id: str,
    now: Any,
    *,
    retry_failed: bool,
) -> list[Any]:
    """Return one bounded batch of campaign intent rows, oldest first."""
    states = [RecoveryState.PENDING]
    if retry_failed:
        states.append(RecoveryState.FAILED)
    result = await conn.execute(
        select(
            _CAMPAIGNS.giver_id,
            _CAMPAIGNS.kind,
            _CAMPAIGNS.arrival_date_label,
            _CAMPAIGNS.include_revealed,
        )
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.state.in_(states),
            _CAMPAIGNS.ready_at <= now,
            (_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now),
        )
        .order_by(_CAMPAIGNS.ready_at, _CAMPAIGNS.giver_id, _CAMPAIGNS.kind)
        .limit(RECOVERY_BATCH_SIZE)
    )
    return list(result.all())


async def claim_campaign_request(
    conn: AsyncConnection,
    *,
    draw_id: str,
    giver_id: str,
    kind: str,
    claim: str,
    now: Any,
    lease_until: Any,
    retry_failed: bool,
) -> bool:
    """Atomically lease one still-ready campaign row."""
    states = [RecoveryState.PENDING]
    if retry_failed:
        states.append(RecoveryState.FAILED)
    result = await conn.execute(
        update(_CAMPAIGNS)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.giver_id == giver_id,
            _CAMPAIGNS.kind == kind,
            _CAMPAIGNS.state.in_(states),
            _CAMPAIGNS.ready_at <= now,
            (_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now),
        )
        .values(
            state=RecoveryState.SENDING.value,
            claim=claim,
            ready_at=lease_until,
            updated_at=now,
        )
        .returning(_CAMPAIGNS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def finish_campaign_request(
    conn: AsyncConnection, claim: str, values: dict[str, Any]
) -> bool:
    """Release one owned campaign claim with a final delivery state."""
    result = await conn.execute(
        update(_CAMPAIGNS)
        .where(_CAMPAIGNS.claim == claim)
        .values(**values)
        .returning(_CAMPAIGNS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def review_campaign_requests(conn: AsyncConnection, draw_id: str, now: Any) -> list[Any]:
    """Return unexpired campaign rows whose lease outcome needs review."""
    result = await conn.execute(
        select(
            _CAMPAIGNS.giver_id,
            _CAMPAIGNS.kind,
            _CAMPAIGNS.arrival_date_label,
            _CAMPAIGNS.include_revealed,
        )
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            ((_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now)),
            (_CAMPAIGNS.state == RecoveryState.NEEDS_REVIEW)
            | ((_CAMPAIGNS.state == RecoveryState.SENDING) & (_CAMPAIGNS.ready_at <= now)),
        )
        .order_by(_CAMPAIGNS.updated_at, _CAMPAIGNS.giver_id)
    )
    return list(result.all())


async def claim_review_campaign_request(
    conn: AsyncConnection,
    *,
    draw_id: str,
    giver_id: str,
    kind: str,
    claim: str,
    now: Any,
    lease_until: Any,
) -> bool:
    """Reserve one review campaign row with a new organizer claim."""
    result = await conn.execute(
        update(_CAMPAIGNS)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.giver_id == giver_id,
            _CAMPAIGNS.kind == kind,
            ((_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now)),
            (_CAMPAIGNS.state == RecoveryState.NEEDS_REVIEW)
            | ((_CAMPAIGNS.state == RecoveryState.SENDING) & (_CAMPAIGNS.ready_at <= now)),
        )
        .values(
            state=RecoveryState.SENDING.value,
            claim=claim,
            ready_at=lease_until,
            updated_at=now,
        )
        .returning(_CAMPAIGNS.claim)
    )
    return result.scalar_one_or_none() is not None


async def finish_review_campaign_request(
    conn: AsyncConnection, claim: str, values: dict[str, Any]
) -> bool:
    """Apply one organizer decision to an owned campaign review claim."""
    result = await conn.execute(
        update(_CAMPAIGNS)
        .where(_CAMPAIGNS.claim == claim)
        .values(**values)
        .returning(_CAMPAIGNS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def finish_review_recovery_request(
    conn: AsyncConnection, claim: str, values: dict[str, Any]
) -> bool:
    """Apply one organizer decision to an owned recovery review claim."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(_REQUESTS.claim == claim)
        .values(**values)
        .returning(_REQUESTS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def campaign_retry_timestamp(conn: AsyncConnection, draw_id: str, kind: str) -> Any | None:
    """Return the newest update timestamp for one campaign kind."""
    return await conn.scalar(
        select(func.max(_CAMPAIGNS.updated_at)).where(
            _CAMPAIGNS.draw_id == draw_id, _CAMPAIGNS.kind == kind
        )
    )


async def campaign_targets_since(
    conn: AsyncConnection, draw_id: str, kind: str, started_at: datetime
) -> tuple[str, ...]:
    """Return exact campaign targets queued after one scheduler claim started."""
    result = await conn.execute(
        select(_CAMPAIGNS.giver_id)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.kind == kind,
            _CAMPAIGNS.queued_at > started_at,
        )
        .order_by(_CAMPAIGNS.giver_id)
    )
    return tuple(str(value) for value in result.scalars())


async def has_active_campaign(conn: AsyncConnection, draw_id: str, kind: str, now: Any) -> bool:
    """Return whether one campaign has pending or active leased rows."""
    value = await conn.scalar(
        select(_CAMPAIGNS.giver_id)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.kind == kind,
            ((_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now)),
            (_CAMPAIGNS.state == RecoveryState.PENDING)
            | ((_CAMPAIGNS.state == RecoveryState.SENDING) & (_CAMPAIGNS.ready_at > now)),
        )
        .limit(1)
    )
    return value is not None


async def campaign_progress_rows(conn: AsyncConnection, draw_id: str, now: Any) -> list[Any]:
    """Return grouped campaign states, counts, and latest option snapshots."""
    effective_state = case(
        (
            (_CAMPAIGNS.state == RecoveryState.SENDING) & (_CAMPAIGNS.ready_at <= now),
            RecoveryState.NEEDS_REVIEW.value,
        ),
        else_=_CAMPAIGNS.state,
    ).label("effective_state")
    result = await conn.execute(
        select(
            _CAMPAIGNS.kind,
            effective_state,
            func.count(),
            func.max(_CAMPAIGNS.updated_at),
            func.max(_CAMPAIGNS.arrival_date_label),
            func.max(case((_CAMPAIGNS.include_revealed.is_(True), 1), else_=0)),
        )
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            (_CAMPAIGNS.state.not_in((RecoveryState.PENDING, RecoveryState.SENDING)))
            | (_CAMPAIGNS.expires_at.is_(None))
            | (_CAMPAIGNS.expires_at > now),
        )
        .group_by(_CAMPAIGNS.kind, effective_state)
    )
    return list(result.all())


async def failed_campaign_targets(
    conn: AsyncConnection, draw_id: str, kind: str, now: Any
) -> list[str]:
    """Return confirmed failed campaign recipient IDs in stable order."""
    result = await conn.execute(
        select(_CAMPAIGNS.giver_id)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.kind == kind,
            (_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now),
            _CAMPAIGNS.state == RecoveryState.FAILED,
        )
        .order_by(_CAMPAIGNS.giver_id)
    )
    return [str(value) for value in result.scalars().all()]


async def retry_campaign_requests(
    conn: AsyncConnection,
    *,
    draw_id: str,
    kind: str,
    giver_ids: Sequence[str],
    retry_at: Any,
    now: Any,
    expires_at: Any,
) -> int:
    """Requeue unchanged confirmed-failure campaign rows only."""
    result = await conn.execute(
        update(_CAMPAIGNS)
        .where(
            _CAMPAIGNS.draw_id == draw_id,
            _CAMPAIGNS.kind == kind,
            _CAMPAIGNS.giver_id.in_(giver_ids),
            _CAMPAIGNS.updated_at <= retry_at,
            (_CAMPAIGNS.expires_at.is_(None)) | (_CAMPAIGNS.expires_at > now),
            _CAMPAIGNS.state == RecoveryState.FAILED,
        )
        .values(
            state=RecoveryState.PENDING.value,
            claim=None,
            ready_at=now,
            expires_at=expires_at,
            sent_at=None,
            updated_at=now,
        )
        .returning(_CAMPAIGNS.giver_id)
    )
    return len(result.scalars().all())


def _ready(now: int, retry_failed: bool) -> ColumnElement[bool]:
    """Match unexpired requests that are due now, optionally including failed ones."""
    states = [RecoveryState.PENDING]
    if retry_failed:
        states.append(RecoveryState.FAILED)
    return _REQUESTS.state.in_(states) & (_REQUESTS.ready_at <= now) & (_REQUESTS.expires_at > now)


async def record_check_in(conn: AsyncConnection, scope: str, now: int, ttl: int) -> None:
    """Expire old heartbeats and record this poll."""
    await conn.execute(
        delete(RecoveryWorkerRecord).where(RecoveryWorkerRecord.checked_at < now - ttl)
    )
    await conn.execute(
        _insert(conn, RecoveryWorkerRecord)
        .values(scope=scope, checked_at=now)
        .on_conflict_do_update(
            index_elements=[RecoveryWorkerRecord.scope], set_={"checked_at": now}
        )
    )


async def summary_rows(
    conn: AsyncConnection, scope: str, now: int
) -> tuple[Sequence[Any], int | None]:
    """Return (kind, effective state, count, oldest ready_at) rows and the last check-in."""
    effective_state = case(
        (
            (_REQUESTS.state == RecoveryState.SENDING) & (_REQUESTS.ready_at <= now),
            RecoveryState.NEEDS_REVIEW.value,
        ),
        else_=_REQUESTS.state,
    ).label("effective_state")
    result = await conn.execute(
        select(_REQUESTS.kind, effective_state, func.count(), func.min(_REQUESTS.ready_at))
        .where(_REQUESTS.scope == scope, _REQUESTS.expires_at > now)
        .group_by(_REQUESTS.kind, effective_state)
    )
    checked_at = await conn.scalar(
        select(RecoveryWorkerRecord.checked_at).where(RecoveryWorkerRecord.scope == scope)
    )
    return result.all(), checked_at


async def delete_expired_requests(conn: AsyncConnection, now: int) -> None:
    """Remove requests past their lifetime."""
    await conn.execute(delete(_REQUESTS).where(_REQUESTS.expires_at <= now))


async def enqueue_request(
    conn: AsyncConnection, key: dict[str, str], now: int, expires_at: int
) -> bool:
    """Insert, or revive a sent request after its cooldown; return True if queued."""
    values = {"state": RecoveryState.PENDING.value, "ready_at": now, "expires_at": expires_at}
    result = await conn.execute(
        _insert(conn, _REQUESTS)
        .values(**key, **values)
        .on_conflict_do_update(
            index_elements=[_REQUESTS.scope, _REQUESTS.giver_id, _REQUESTS.kind],
            set_=values,
            where=(_REQUESTS.state == RecoveryState.SENT) & (_REQUESTS.ready_at <= now),
        )
        .returning(_REQUESTS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def ready_requests(
    conn: AsyncConnection, scope: str, now: int, *, retry_failed: bool
) -> list[tuple[str, RecoveryKind]]:
    """Return up to one batch of ready (giver_id, kind) pairs, oldest first."""
    result = await conn.execute(
        select(_REQUESTS.giver_id, _REQUESTS.kind)
        .where(_REQUESTS.scope == scope, _ready(now, retry_failed))
        .order_by(_REQUESTS.ready_at, _REQUESTS.giver_id, _REQUESTS.kind)
        .limit(RECOVERY_BATCH_SIZE)
    )
    return [(row.giver_id, RecoveryKind(row.kind)) for row in result]


async def store_claim_token(conn: AsyncConnection, claim: str, digest: str, pin_until: int) -> bool:
    """Persist a one-time PIN digest on its owned recovery claim."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(_REQUESTS.claim == claim, _REQUESTS.kind == RecoveryKind.PIN.value)
        .values(pin_digest=digest, pin_until=pin_until)
        .returning(_REQUESTS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def review_recovery_requests(
    conn: AsyncConnection, scope: str, now: int
) -> list[tuple[str, RecoveryKind]]:
    """Return unexpired recovery rows whose sending lease has become uncertain."""
    result = await conn.execute(
        select(_REQUESTS.giver_id, _REQUESTS.kind).where(
            _REQUESTS.scope == scope,
            _REQUESTS.expires_at > now,
            (_REQUESTS.state == RecoveryState.NEEDS_REVIEW)
            | ((_REQUESTS.state == RecoveryState.SENDING) & (_REQUESTS.ready_at <= now)),
        )
    )
    return [(str(giver_id), RecoveryKind(kind)) for giver_id, kind in result.all()]


async def claim_review_request(
    conn: AsyncConnection,
    key: dict[str, str],
    claim: str,
    now: int,
    lease_until: int,
) -> bool:
    """Reserve one expired recovery lease for an organizer decision."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(
            _REQUESTS.scope == key["scope"],
            _REQUESTS.giver_id == key["giver_id"],
            _REQUESTS.kind == key["kind"],
            _REQUESTS.expires_at > now,
            (_REQUESTS.state == RecoveryState.NEEDS_REVIEW)
            | ((_REQUESTS.state == RecoveryState.SENDING) & (_REQUESTS.ready_at <= now)),
        )
        .values(state=RecoveryState.SENDING.value, claim=claim, ready_at=lease_until)
        .returning(_REQUESTS.claim)
    )
    return result.scalar_one_or_none() is not None


async def claim_request(
    conn: AsyncConnection,
    key: dict[str, str],
    claim: str,
    now: int,
    lease_until: int,
    *,
    retry_failed: bool,
) -> bool:
    """Atomically reserve a still-ready request for one worker."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(
            _REQUESTS.scope == key["scope"],
            _REQUESTS.giver_id == key["giver_id"],
            _REQUESTS.kind == key["kind"],
            _ready(now, retry_failed),
        )
        .values(state=RecoveryState.SENDING.value, claim=claim, ready_at=lease_until)
        .returning(_REQUESTS.claim)
    )
    return result.scalar_one_or_none() is not None


async def finish_request(conn: AsyncConnection, claim: str, values: dict[str, Any]) -> bool:
    """Release a claim with its outcome; return False if the claim was lost."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(_REQUESTS.claim == claim)
        .values(**values)
        .returning(_REQUESTS.giver_id)
    )
    return result.scalar_one_or_none() is not None


async def consume_pin_digest(
    conn: AsyncConnection, scope: str, digest: str, now: int
) -> str | None:
    """Clear an unexpired one-time digest exactly once and return its giver_id."""
    result = await conn.execute(
        update(_REQUESTS)
        .where(
            _REQUESTS.scope == scope,
            _REQUESTS.kind == RecoveryKind.PIN.value,
            _REQUESTS.pin_digest == digest,
            _REQUESTS.pin_until > now,
        )
        .values(pin_digest=None, pin_until=None)
        .returning(_REQUESTS.giver_id)
    )
    giver_id = result.scalar_one_or_none()
    return str(giver_id) if giver_id is not None else None
