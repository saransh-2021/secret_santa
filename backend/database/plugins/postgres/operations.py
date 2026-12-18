"""SQL statements for the postgres plugin; each runs inside the caller's transaction."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    SETTINGS_DOCUMENT_ID,
    EmailCampaignKind,
    ParticipantStatus,
    RecoveryKind,
    RecoveryState,
)
from backend.database.plugins.postgres.models import (
    DrawRecord,
    EmailRecord,
    EnvironmentRecord,
    ManifestRecord,
    ParticipantRecord,
    RecoveryRequestRecord,
    RecoveryWorkerRecord,
    RegistrationRecord,
    RelationalRegistrationRecord,
)
from backend.models.domain import CampaignDelivery

_SQLITE_DIALECT = "sqlite"


def _insert(conn: AsyncConnection, model: type[Any]) -> Any:
    """Dialect insert supporting ON CONFLICT; SQLite is used only by offline tests."""
    builder = sqlite_insert if conn.dialect.name == _SQLITE_DIALECT else postgres_insert
    return builder(model)


# Runtime environment settings


async def read_environment_settings(conn: AsyncConnection) -> dict[str, Any] | None:
    """Return the singleton runtime value map and version, or None."""
    result = await conn.execute(
        select(EnvironmentRecord.__table__).where(EnvironmentRecord.id == SETTINGS_DOCUMENT_ID)
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def write_environment_settings(
    conn: AsyncConnection,
    values: dict[str, Any],
    *,
    expected_updated_at: object,
) -> bool:
    """Insert or conditionally replace the singleton runtime value map."""
    statement = _insert(conn, EnvironmentRecord).values(**values)
    if expected_updated_at is None:
        statement = statement.on_conflict_do_nothing(index_elements=[EnvironmentRecord.id])
    else:
        statement = statement.on_conflict_do_update(
            index_elements=[EnvironmentRecord.id],
            set_={"values": values["values"], "updated_at": values["updated_at"]},
            where=EnvironmentRecord.updated_at == expected_updated_at,
        )
    result = await conn.execute(statement.returning(EnvironmentRecord.id))
    return result.scalar_one_or_none() is not None


# Relational draw creation and activation


async def read_active_draw_id(conn: AsyncConnection) -> str | None:
    """Return the active draw id from the singleton runtime value map."""
    row = await read_environment_settings(conn)
    if not row or not row["values"].get("active_draw_id"):
        return None
    return str(row["values"]["active_draw_id"])


async def ensure_environment_row(conn: AsyncConnection, values: dict[str, Any]) -> None:
    """Create the singleton runtime value map when settings have not initialized it yet."""
    await conn.execute(
        _insert(conn, EnvironmentRecord)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[EnvironmentRecord.id])
    )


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
    row = await read_environment_settings(conn)
    if row is None or row["values"].get("active_draw_id") != expected_active_draw_id:
        return False
    values = dict(row["values"])
    values["active_draw_id"] = draw_id
    values["registration_open"] = False
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(
            EnvironmentRecord.id == SETTINGS_DOCUMENT_ID,
            EnvironmentRecord.updated_at == row["updated_at"],
        )
        .values(values=values, updated_at=_storage_now())
        .returning(EnvironmentRecord.id)
    )
    return result.scalar_one_or_none() is not None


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
    dispatched: bool,
    updated_at: datetime,
) -> bool:
    """Atomically update only one participant's dispatch answer columns."""
    result = await conn.execute(
        update(ParticipantRecord)
        .where(ParticipantRecord.draw_id == draw_id, ParticipantRecord.giver_id == giver_id)
        .values(dispatched=dispatched, dispatched_at=updated_at)
        .returning(ParticipantRecord.giver_id)
    )
    return result.scalar_one_or_none() is not None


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
        "sent_at": sent_at,
        "arrival_date_label": arrival_date_label or None,
    }
    statement = _insert(conn, EmailRecord).values(**values)
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=[EmailRecord.draw_id, EmailRecord.giver_id, EmailRecord.kind],
            set_={
                "state": state.value,
                "sent_at": sent_at,
                "arrival_date_label": arrival_date_label or None,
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


# Draws


async def read_manifest_envelope(conn: AsyncConnection, environment: str) -> str | None:
    """Return the stored draw envelope for the environment."""
    return await conn.scalar(
        select(ManifestRecord.encrypted_envelope).where(ManifestRecord.environment == environment)
    )


async def insert_manifest(conn: AsyncConnection, values: dict[str, str]) -> None:
    """Insert the first draw; raises IntegrityError if one already exists."""
    await conn.execute(_insert(conn, ManifestRecord).values(**values))


async def upsert_manifest(conn: AsyncConnection, values: dict[str, str]) -> None:
    """Insert or replace the draw for the environment."""
    statement = _insert(conn, ManifestRecord).values(**values)
    changes = {key: value for key, value in values.items() if key != "environment"}
    await conn.execute(
        statement.on_conflict_do_update(index_elements=[ManifestRecord.environment], set_=changes)
    )


async def compare_and_set_manifest(
    conn: AsyncConnection,
    values: dict[str, str],
    *,
    expected_draw_id: str,
    expected_manifest_hash: str,
    expected_envelope: str | None,
) -> bool:
    """Write only if the stored draw still matches; return False on a lost race."""
    condition = (
        (ManifestRecord.environment == values["environment"])
        & (ManifestRecord.draw_id == expected_draw_id)
        & (ManifestRecord.manifest_hash == expected_manifest_hash)
    )
    if expected_envelope is not None:
        condition &= ManifestRecord.encrypted_envelope == expected_envelope
    result = await conn.execute(
        update(ManifestRecord)
        .where(condition)
        .values(
            manifest_hash=values["manifest_hash"],
            encrypted_envelope=values["encrypted_envelope"],
            updated_at=values["updated_at"],
        )
        .returning(ManifestRecord.environment)
    )
    return result.scalar_one_or_none() is not None


# Registrations


async def read_registrations_envelope(conn: AsyncConnection, environment: str) -> str | None:
    """Return the stored signups envelope for the environment."""
    return await conn.scalar(
        select(RegistrationRecord.encrypted_envelope).where(
            RegistrationRecord.environment == environment
        )
    )


async def upsert_registrations(conn: AsyncConnection, values: dict[str, str]) -> None:
    """Insert or replace the signups envelope for the environment."""
    statement = _insert(conn, RegistrationRecord).values(**values)
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=[RegistrationRecord.environment],
            set_={
                "encrypted_envelope": values["encrypted_envelope"],
                "updated_at": values["updated_at"],
            },
        )
    )


# Recovery queue

_REQUESTS = RecoveryRequestRecord


def _ready(now: int, retry_failed: bool) -> ColumnElement[bool]:
    """Match unexpired requests that are due now, optionally including failed ones."""
    states = [RecoveryState.PENDING]
    if retry_failed:
        states.extend((RecoveryState.FAILED, RecoveryState.SENDING))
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
            RecoveryState.FAILED.value,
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
