"""PostgreSQL persistence for authenticated organizer users."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy import delete, insert, or_, select, update
from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from backend.constants import (
    POSTGRES_CHANGE_CHANNEL_PREFIX,
    AppEnv,
    DatabaseChangeDomain,
    OrganizerRole,
)
from backend.database.exceptions import (
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    translate_storage_errors,
)
from backend.database.interface import OrganizerUserRepository, next_organizer_user_timestamp
from backend.database.plugins.postgres import operations
from backend.database.plugins.postgres.models import OrganizerUserRecord
from backend.models.domain import OrganizerUser, canonical_storage_datetime

_storage_errors = partial(
    translate_storage_errors,
    "PostgreSQL",
    transient=(SQLAlchemyError, asyncpg.PostgresError, OSError, TimeoutError),
    permanent=(DataError, ProgrammingError),
    duplicate=(),
)


@asynccontextmanager
async def _transaction(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Translate organizer-user driver errors and commit as one short transaction."""
    try:
        async with _storage_errors(), engine.begin() as connection:
            yield connection
    except ManifestStorageError:
        raise


def _values(user: OrganizerUser) -> dict[str, object]:
    """Serialize one validated organizer user for relational storage."""
    return {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role.value,
        "pin_verifier": user.pin_verifier,
        "sealed_mfa_secret": user.sealed_mfa_secret,
        "last_totp_counter": user.last_totp_counter,
        "enabled": user.enabled,
        "credential_revision": user.credential_revision,
        "created_at": canonical_storage_datetime(user.created_at),
        "updated_at": canonical_storage_datetime(user.updated_at),
    }


def _domain_user(row: Mapping[Any, Any]) -> OrganizerUser:
    """Validate and normalize one persisted organizer-user row."""
    return OrganizerUser.model_validate(dict(row))


class PostgresOrganizerUserRepository(OrganizerUserRepository):
    """Durable organizer-user storage backed by PostgreSQL or offline SQLite."""

    def __init__(self, engine: AsyncEngine, environment: AppEnv) -> None:
        """Bind organizer users to the shared engine and notification channel."""
        self._engine = engine
        self._channel = f"{POSTGRES_CHANGE_CHANNEL_PREFIX}{environment.value}"

    async def list_users(self) -> list[OrganizerUser]:
        """Return users ordered by creation time and username."""
        async with _transaction(self._engine) as connection:
            result = await connection.execute(
                select(OrganizerUserRecord.__table__).order_by(
                    OrganizerUserRecord.created_at,
                    OrganizerUserRecord.username,
                )
            )
            rows = result.mappings().all()
        return [_domain_user(row) for row in rows]

    async def get_by_id(self, user_id: str) -> OrganizerUser | None:
        """Return one organizer user by identifier."""
        async with _transaction(self._engine) as connection:
            result = await connection.execute(
                select(OrganizerUserRecord.__table__).where(OrganizerUserRecord.user_id == user_id)
            )
            row = result.mappings().one_or_none()
        return _domain_user(row) if row is not None else None

    async def get_by_username(self, username: str) -> OrganizerUser | None:
        """Return one organizer user by canonical username."""
        async with _transaction(self._engine) as connection:
            result = await connection.execute(
                select(OrganizerUserRecord.__table__).where(
                    OrganizerUserRecord.username == username
                )
            )
            row = result.mappings().one_or_none()
        return _domain_user(row) if row is not None else None

    async def create_user(self, user: OrganizerUser) -> OrganizerUser:
        """Insert one unique organizer user and notify listeners after commit."""
        values = _values(user)
        async with _transaction(self._engine) as connection:
            try:
                await connection.execute(insert(OrganizerUserRecord).values(**values))
            except IntegrityError as exc:
                raise OrganizerUserExistsError() from exc
            await operations.notify_change(
                connection, self._channel, DatabaseChangeDomain.USERS.value
            )
        self._notify_change(DatabaseChangeDomain.USERS)
        return _domain_user(values)

    async def update_user(
        self,
        user: OrganizerUser,
        *,
        expected_updated_at: datetime,
    ) -> OrganizerUser:
        """Replace one user only when its expected version is still current."""
        expected = canonical_storage_datetime(expected_updated_at, require_timezone=True)
        updated_at = next_organizer_user_timestamp(expected)
        updated = user.model_copy(update={"updated_at": updated_at})
        async with _transaction(self._engine) as connection:
            try:
                result = await connection.execute(
                    update(OrganizerUserRecord)
                    .where(
                        OrganizerUserRecord.user_id == user.user_id,
                        OrganizerUserRecord.updated_at == expected,
                    )
                    .values(**_values(updated))
                )
            except IntegrityError as exc:
                raise OrganizerUserExistsError() from exc
            if result.rowcount != 1:
                exists = await connection.scalar(
                    select(OrganizerUserRecord.user_id).where(
                        OrganizerUserRecord.user_id == user.user_id
                    )
                )
                if exists is None:
                    raise OrganizerUserNotFoundError()
                raise OrganizerUserConflictError()
            await operations.notify_change(
                connection, self._channel, DatabaseChangeDomain.USERS.value
            )
        self._notify_change(DatabaseChangeDomain.USERS)
        return updated

    async def delete_user(
        self,
        user_id: str,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """Delete one organizer user only from the expected version."""
        expected = canonical_storage_datetime(expected_updated_at, require_timezone=True)
        async with _transaction(self._engine) as connection:
            result = await connection.execute(
                delete(OrganizerUserRecord).where(
                    OrganizerUserRecord.user_id == user_id,
                    OrganizerUserRecord.updated_at == expected,
                )
            )
            if result.rowcount != 1:
                exists = await connection.scalar(
                    select(OrganizerUserRecord.user_id).where(
                        OrganizerUserRecord.user_id == user_id
                    )
                )
                if exists is None:
                    raise OrganizerUserNotFoundError()
                raise OrganizerUserConflictError()
            await operations.notify_change(
                connection, self._channel, DatabaseChangeDomain.USERS.value
            )
        self._notify_change(DatabaseChangeDomain.USERS)

    async def advance_totp_counter(
        self,
        user_id: str,
        *,
        matched_counter: int,
        expected_credential_revision: int,
    ) -> bool:
        """Atomically persist a newer counter without changing the user version."""
        async with _transaction(self._engine) as connection:
            result = await connection.execute(
                update(OrganizerUserRecord)
                .where(
                    OrganizerUserRecord.user_id == user_id,
                    OrganizerUserRecord.enabled.is_(True),
                    OrganizerUserRecord.role != OrganizerRole.REVEALER.value,
                    OrganizerUserRecord.credential_revision == expected_credential_revision,
                    or_(
                        OrganizerUserRecord.last_totp_counter.is_(None),
                        OrganizerUserRecord.last_totp_counter < matched_counter,
                    ),
                )
                .values(last_totp_counter=matched_counter)
            )
        return result.rowcount == 1
