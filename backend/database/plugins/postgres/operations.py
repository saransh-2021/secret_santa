"""SQL statements for the postgres plugin; each runs inside the caller's transaction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from backend.constants import RECOVERY_BATCH_SIZE, RecoveryKind, RecoveryState
from backend.database.plugins.postgres.models import (
    EnvironmentRecord,
    ManifestRecord,
    RecoveryRequestRecord,
    RecoveryWorkerRecord,
    RegistrationRecord,
)

_SQLITE_DIALECT = "sqlite"


def _insert(conn: AsyncConnection, model: type[Any]) -> Any:
    """Dialect insert supporting ON CONFLICT; SQLite is used only by offline tests."""
    builder = sqlite_insert if conn.dialect.name == _SQLITE_DIALECT else postgres_insert
    return builder(model)


# Runtime environment settings


async def read_environment_settings(
    conn: AsyncConnection, environment: str
) -> dict[str, Any] | None:
    """Return the stored environment settings row mapping, or None."""
    result = await conn.execute(
        select(EnvironmentRecord.__table__).where(EnvironmentRecord.environment == environment)
    )
    row = result.mappings().one_or_none()
    return dict(row) if row is not None else None


async def write_environment_settings(
    conn: AsyncConnection,
    values: dict[str, Any],
    *,
    expected_updated_at: object,
) -> bool:
    """Insert or conditionally update one environment settings row."""
    statement = _insert(conn, EnvironmentRecord).values(**values)
    if expected_updated_at is None:
        statement = statement.on_conflict_do_nothing(index_elements=[EnvironmentRecord.environment])
    else:
        changes = {key: value for key, value in values.items() if key != "environment"}
        statement = statement.on_conflict_do_update(
            index_elements=[EnvironmentRecord.environment],
            set_=changes,
            where=EnvironmentRecord.updated_at == expected_updated_at,
        )
    result = await conn.execute(statement.returning(EnvironmentRecord.environment))
    return result.scalar_one_or_none() is not None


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
