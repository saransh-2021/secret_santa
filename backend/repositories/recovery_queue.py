"""Shared SQL mailbox for the portal and desktop sender, independent of draw storage."""

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Column,
    MetaData,
    String,
    Table,
    case,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql import ColumnElement

from backend.constants import (
    RECOVERY_BATCH_SIZE,
    RECOVERY_CLAIM_SECONDS,
    RECOVERY_QUEUE_TABLE,
    RECOVERY_QUEUE_TTL_SECONDS,
    RECOVERY_WORKER_TABLE,
    SHA256_HEX_LENGTH,
    RecoveryKind,
    RecoveryState,
)
from backend.models.domain import DrawManifest
from backend.repositories.sql_store import build_sql_connect_args, normalize_sql_database_url
from backend.settings import AppSettings

_requests = Table(
    RECOVERY_QUEUE_TABLE,
    MetaData(),
    Column("scope", String(SHA256_HEX_LENGTH), primary_key=True),
    Column("giver_id", String, primary_key=True),
    Column("kind", String, primary_key=True),
    Column("state", String, nullable=False),
    Column("ready_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("claim", String),
    Column("pin_digest", String(SHA256_HEX_LENGTH)),
    Column("pin_until", BigInteger),
)

_worker = Table(
    RECOVERY_WORKER_TABLE,
    _requests.metadata,
    Column("scope", String(SHA256_HEX_LENGTH), primary_key=True),
    Column("checked_at", BigInteger, nullable=False),
)


@dataclass(frozen=True)
class QueueSummary:
    """Current request states, not cumulative delivery totals."""

    counts: dict[RecoveryKind, dict[RecoveryState, int]]
    oldest_pending: timedelta | None
    checked_at: str | None

    def total(self, state: RecoveryState) -> int:
        """Return the backlog across both request types."""
        return sum(row[state] for row in self.counts.values())


class QueueUnavailableError(RuntimeError):
    """Queue storage could not confirm the requested operation."""


@dataclass(frozen=True)
class EmailRequest:
    """A pending job identified without storing a mailbox, PIN or link."""

    scope: str
    giver_id: str
    kind: RecoveryKind


class RecoveryQueue:
    """Use short transactions; never hold a database lock while calling Outlook."""

    def __init__(self, settings: AppSettings) -> None:
        url = normalize_sql_database_url(settings.database_url.get_secret_value())
        self._engine = create_async_engine(
            url, connect_args=build_sql_connect_args(url), poolclass=NullPool, hide_parameters=True
        )
        self._environment = settings.app_env
        self._cooldown = settings.recovery_email_cooldown_seconds
        self._schema_lock = asyncio.Lock()
        self._initialized = False

    def scope(self, manifest: DrawManifest) -> str:
        """Separate active draws and environments even in a shared database."""
        key = f"{self._environment}:{manifest.draw_id}:{manifest.recovery_scope}"
        return hashlib.sha256(key.encode()).hexdigest()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncConnection]:
        try:
            if not self._initialized:
                async with self._schema_lock:
                    if not self._initialized:
                        async with self._engine.begin() as conn:
                            await conn.run_sync(_requests.metadata.create_all)
                        self._initialized = True
            async with self._engine.begin() as conn:
                yield conn
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            message = f"Email queue unavailable ({type(exc).__name__})."
            raise QueueUnavailableError(message) from None

    async def check_in(self, manifest: DrawManifest) -> None:
        """Record an idle or busy poll independently of individual request lifetimes."""
        now = int(time.time())
        async with self._transaction() as conn:
            await conn.execute(
                delete(_worker).where(_worker.c.checked_at < now - RECOVERY_QUEUE_TTL_SECONDS)
            )
            insert = sqlite_insert if conn.dialect.name == "sqlite" else pg_insert
            await conn.execute(
                insert(_worker)
                .values(scope=self.scope(manifest), checked_at=now)
                .on_conflict_do_update(index_elements=[_worker.c.scope], set_={"checked_at": now})
            )

    async def summary(self, manifest: DrawManifest) -> QueueSummary:
        """Report expired claims as needing attention, never as ongoing work."""
        now = int(time.time())
        scope = self.scope(manifest)
        fields = _requests.c
        state = case(
            (
                (fields.state == RecoveryState.SENDING) & (fields.ready_at <= now),
                RecoveryState.FAILED.value,
            ),
            else_=fields.state,
        ).label("effective_state")
        counts = {kind: dict.fromkeys(RecoveryState, 0) for kind in RecoveryKind}
        oldest: int | None = None
        async with self._transaction() as conn:
            result = await conn.execute(
                select(fields.kind, state, func.count(), func.min(fields.ready_at))
                .where(fields.scope == scope, fields.expires_at > now)
                .group_by(fields.kind, state)
            )
            for kind, status, count, first in result:
                counts[RecoveryKind(kind)][RecoveryState(status)] = count
                if status == RecoveryState.PENDING:
                    oldest = first if oldest is None else min(oldest, first)
            checked_at = await conn.scalar(
                select(_worker.c.checked_at).where(_worker.c.scope == scope)
            )
        return QueueSummary(
            counts,
            timedelta(seconds=max(0, now - oldest)) if oldest is not None else None,
            datetime.fromtimestamp(checked_at, UTC).isoformat() if checked_at is not None else None,
        )

    async def enqueue(
        self, manifest: DrawManifest, giver_id: str | None, kind: RecoveryKind
    ) -> bool:
        """Check storage for every address, but only persist eligible, unique requests."""
        now = int(time.time())
        fields = _requests.c
        values = {
            "state": RecoveryState.PENDING,
            "ready_at": now,
            "expires_at": now + RECOVERY_QUEUE_TTL_SECONDS,
        }
        async with self._transaction() as conn:
            await conn.execute(delete(_requests).where(fields.expires_at <= now))
            if giver_id is None:
                return False
            insert = sqlite_insert if conn.dialect.name == "sqlite" else pg_insert
            statement = insert(_requests).values(
                scope=self.scope(manifest), giver_id=giver_id, kind=kind, **values
            )
            result = await conn.execute(
                statement.on_conflict_do_update(
                    index_elements=list(_requests.primary_key.columns),
                    set_=values,
                    where=(fields.state == RecoveryState.SENT) & (fields.ready_at <= now),
                ).returning(fields.giver_id)
            )
            return result.scalar_one_or_none() is not None

    @staticmethod
    def _ready(now: int, retry_failed: bool) -> ColumnElement[bool]:
        fields = _requests.c
        states = [RecoveryState.PENDING]
        if retry_failed:
            states.extend((RecoveryState.FAILED, RecoveryState.SENDING))
        return fields.state.in_(states) & (fields.ready_at <= now) & (fields.expires_at > now)

    async def pending(self, manifest: DrawManifest, *, retry_failed: bool) -> list[EmailRequest]:
        """Only explicit manual retries may pick up failed or abandoned sends."""
        fields = _requests.c
        scope = self.scope(manifest)
        async with self._transaction() as conn:
            result = await conn.execute(
                select(fields.giver_id, fields.kind)
                .where(fields.scope == scope, self._ready(int(time.time()), retry_failed))
                .order_by(fields.ready_at, fields.giver_id, fields.kind)
                .limit(RECOVERY_BATCH_SIZE)
            )
            return [EmailRequest(scope, row.giver_id, RecoveryKind(row.kind)) for row in result]

    async def claim(self, job: EmailRequest, *, retry_failed: bool) -> str | None:
        """Atomically reserve a still-eligible job for a single worker."""
        now = int(time.time())
        fields = _requests.c
        claim = uuid4().hex
        async with self._transaction() as conn:
            result = await conn.execute(
                update(_requests)
                .where(
                    fields.scope == job.scope,
                    fields.giver_id == job.giver_id,
                    fields.kind == job.kind,
                    self._ready(now, retry_failed),
                )
                .values(
                    state=RecoveryState.SENDING,
                    claim=claim,
                    ready_at=now + RECOVERY_CLAIM_SECONDS,
                )
                .returning(fields.claim)
            )
            return claim if result.scalar_one_or_none() is not None else None

    async def finish(self, claim: str, *, sent: bool, token: str = "", pin_until: int = 0) -> None:
        """Publish only the digest of a successfully submitted one-time link."""
        now = int(time.time())
        statement = (
            update(_requests)
            .where(_requests.c.claim == claim)
            .values(
                state=RecoveryState.SENT if sent else RecoveryState.FAILED,
                claim=None,
                ready_at=now + self._cooldown,
                expires_at=now + RECOVERY_QUEUE_TTL_SECONDS,
            )
        )
        if sent and token:
            statement = statement.values(
                pin_digest=hashlib.sha256(token.encode()).hexdigest(), pin_until=pin_until
            )
        async with self._transaction() as conn:
            result = await conn.execute(statement.returning(_requests.c.giver_id))
            if result.scalar_one_or_none() is None:
                raise QueueUnavailableError("Email request ownership changed.")

    async def consume(self, manifest: DrawManifest, token: str) -> str | None:
        """Only one portal request can consume an unexpired digest from this draw."""
        fields = _requests.c
        async with self._transaction() as conn:
            result = await conn.execute(
                update(_requests)
                .where(
                    fields.scope == self.scope(manifest),
                    fields.kind == RecoveryKind.PIN,
                    fields.pin_digest == hashlib.sha256(token.encode()).hexdigest(),
                    fields.pin_until > int(time.time()),
                )
                .values(pin_digest=None, pin_until=None)
                .returning(fields.giver_id)
            )
            giver_id = result.scalar_one_or_none()
            return str(giver_id) if giver_id is not None else None
