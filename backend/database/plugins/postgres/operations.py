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
    EmailRecord,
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


async def check_email_worker_in(
    conn: AsyncConnection,
    environment: str,
    plugin: str,
    checked_at: Any,
) -> bool:
    """Atomically refresh the environment worker plugin and heartbeat timestamp."""
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(EnvironmentRecord.environment == environment)
        .values(
            email_worker_plugin=plugin,
            email_worker_checked_at=checked_at,
            updated_at=checked_at,
        )
        .returning(EnvironmentRecord.environment)
    )
    return result.scalar_one_or_none() is not None


async def refresh_email_worker(conn: AsyncConnection, environment: str, now: Any) -> None:
    """Refresh an existing worker heartbeat as email rows finish."""
    await conn.execute(
        update(EnvironmentRecord)
        .where(EnvironmentRecord.environment == environment)
        .values(email_worker_checked_at=now, updated_at=now)
    )


async def check_email_worker_out(conn: AsyncConnection, environment: str, now: Any) -> bool:
    """Atomically clear a graceful worker heartbeat without changing its plugin name."""
    result = await conn.execute(
        update(EnvironmentRecord)
        .where(EnvironmentRecord.environment == environment)
        .values(email_worker_checked_at=None, updated_at=now)
        .returning(EnvironmentRecord.environment)
    )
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


# Unified email queue and legacy recovery compatibility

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
            func.bool_or(_CAMPAIGNS.include_revealed),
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
