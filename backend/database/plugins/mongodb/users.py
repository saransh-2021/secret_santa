"""MongoDB persistence for authenticated organizer users."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import Any, cast

from pydantic import ValidationError
from pymongo import ASCENDING
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import (
    ConfigurationError,
    DuplicateKeyError,
    OperationFailure,
    PyMongoError,
)
from pymongo.results import DeleteResult, UpdateResult

from backend.constants import DatabaseChangeDomain, OrganizerRole
from backend.database.exceptions import (
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    translate_storage_errors,
)
from backend.database.interface import OrganizerUserRepository, next_organizer_user_timestamp
from backend.database.plugins.mongodb.models import OrganizerUserDocument
from backend.models.domain import OrganizerUser, canonical_storage_datetime

_ID = "_id"
Collection = AsyncCollection[dict[str, Any]]
_storage_errors = partial(
    translate_storage_errors,
    "MongoDB",
    transient=(PyMongoError, OSError, TimeoutError),
    permanent=(ConfigurationError, OperationFailure),
    duplicate=(),
)


def _collection() -> Collection:
    """Return the raw PyMongo collection backing organizer-user documents."""
    collection: Collection = OrganizerUserDocument.get_pymongo_collection()
    return collection


def _document(user: OrganizerUser) -> dict[str, Any]:
    """Serialize one validated organizer user for MongoDB storage."""
    document = OrganizerUserDocument(
        id=user.user_id,
        username=user.username,
        role=user.role.value,
        pin_verifier=user.pin_verifier,
        sealed_mfa_secret=user.sealed_mfa_secret,
        last_totp_counter=user.last_totp_counter,
        enabled=user.enabled,
        credential_revision=user.credential_revision,
        created_at=canonical_storage_datetime(user.created_at),
        updated_at=canonical_storage_datetime(user.updated_at),
    )
    return cast(dict[str, Any], document.model_dump(by_alias=True))


def _domain_user(raw: dict[str, Any]) -> OrganizerUser:
    """Validate and normalize one persisted organizer-user document."""
    try:
        document = OrganizerUserDocument.model_validate(raw)
        return OrganizerUser(
            user_id=document.id,
            username=document.username,
            role=OrganizerRole(document.role),
            pin_verifier=bytes(document.pin_verifier),
            sealed_mfa_secret=(
                bytes(document.sealed_mfa_secret)
                if document.sealed_mfa_secret is not None
                else None
            ),
            last_totp_counter=document.last_totp_counter,
            enabled=document.enabled,
            credential_revision=document.credential_revision,
            created_at=canonical_storage_datetime(document.created_at),
            updated_at=canonical_storage_datetime(document.updated_at),
        )
    except ValidationError:
        raise ManifestStorageError(
            "MongoDB organizer-user data is invalid.",
            retryable=False,
        ) from None


def _modified(result: UpdateResult) -> bool:
    """Return whether one row changed, including the reduced offline fake result."""
    modified_count = cast(int | None, getattr(result, "modified_count", None))
    return (result.matched_count if modified_count is None else modified_count) == 1


async def _username_exists(
    collection: Collection,
    username: str,
    *,
    excluding_user_id: str | None = None,
) -> bool:
    """Check username uniqueness for fakes that do not enforce secondary indexes."""
    existing = await collection.find_one({"username": username})
    if existing is None:
        return False
    return excluding_user_id is None or existing.get(_ID) != excluding_user_id


async def _delete_matching(collection: Collection, query: dict[str, Any]) -> int:
    """Delete one exact match, with a narrow fallback for the offline fake."""
    delete_one = getattr(collection, "delete_one", None)
    if callable(delete_one):
        deleter = cast(Callable[[dict[str, Any]], Awaitable[DeleteResult]], delete_one)
        result = await deleter(query)
        return result.deleted_count
    if await collection.find_one(query) is None:
        return 0
    await collection.delete_many(query)
    return 1


class MongoOrganizerUserRepository(OrganizerUserRepository):
    """Durable organizer users stored in the Beanie-managed collection."""

    async def list_users(self) -> list[OrganizerUser]:
        """Return users ordered by creation time and username."""
        async with _storage_errors():
            cursor = (
                _collection().find({}).sort([("created_at", ASCENDING), ("username", ASCENDING)])
            )
            raw_users = [raw async for raw in cursor]
        return [_domain_user(raw) for raw in raw_users]

    async def get_by_id(self, user_id: str) -> OrganizerUser | None:
        """Return one organizer user by identifier."""
        async with _storage_errors():
            raw = await _collection().find_one({_ID: user_id})
        return _domain_user(raw) if raw is not None else None

    async def get_by_username(self, username: str) -> OrganizerUser | None:
        """Return one organizer user by canonical username."""
        async with _storage_errors():
            raw = await _collection().find_one({"username": username})
        return _domain_user(raw) if raw is not None else None

    async def create_user(self, user: OrganizerUser) -> OrganizerUser:
        """Insert one unique organizer user and notify listeners after commit."""
        collection = _collection()
        async with _storage_errors():
            if await _username_exists(collection, user.username):
                raise OrganizerUserExistsError()
            try:
                await collection.insert_one(_document(user))
            except DuplicateKeyError as exc:
                raise OrganizerUserExistsError() from exc
        self._notify_change(DatabaseChangeDomain.USERS)
        return user

    async def update_user(
        self,
        user: OrganizerUser,
        *,
        expected_updated_at: datetime,
    ) -> OrganizerUser:
        """Replace one user only when its expected version is still current."""
        collection = _collection()
        expected = canonical_storage_datetime(expected_updated_at)
        updated_at = next_organizer_user_timestamp(expected)
        updated = user.model_copy(update={"updated_at": updated_at})
        serialized = _document(updated)
        serialized.pop(_ID)
        async with _storage_errors():
            if await _username_exists(
                collection,
                user.username,
                excluding_user_id=user.user_id,
            ):
                raise OrganizerUserExistsError()
            try:
                result = await collection.update_one(
                    {_ID: user.user_id, "updated_at": expected},
                    {"$set": serialized},
                )
            except DuplicateKeyError as exc:
                raise OrganizerUserExistsError() from exc
            if not _modified(result):
                if await collection.find_one({_ID: user.user_id}) is None:
                    raise OrganizerUserNotFoundError()
                raise OrganizerUserConflictError()
        self._notify_change(DatabaseChangeDomain.USERS)
        return updated

    async def delete_user(
        self,
        user_id: str,
        *,
        expected_updated_at: datetime,
    ) -> None:
        """Delete one organizer user only from the expected version."""
        collection = _collection()
        expected = canonical_storage_datetime(expected_updated_at)
        query = {_ID: user_id, "updated_at": expected}
        async with _storage_errors():
            deleted = await _delete_matching(collection, query)
            if deleted != 1:
                if await collection.find_one({_ID: user_id}) is None:
                    raise OrganizerUserNotFoundError()
                raise OrganizerUserConflictError()
        self._notify_change(DatabaseChangeDomain.USERS)

    async def advance_totp_counter(
        self,
        user_id: str,
        *,
        matched_counter: int,
        expected_credential_revision: int,
    ) -> bool:
        """Atomically persist a newer counter without changing the user version."""
        collection = _collection()
        revealer = OrganizerRole.REVEALER.value
        async with _storage_errors():
            if await collection.find_one({_ID: user_id, "role": revealer}) is not None:
                return False
            result = await collection.update_one(
                {
                    _ID: user_id,
                    "enabled": True,
                    "role": {"$ne": revealer},
                    "credential_revision": expected_credential_revision,
                    "$or": [
                        {"last_totp_counter": None},
                        {"last_totp_counter": {"$lt": matched_counter}},
                    ],
                },
                {"$set": {"last_totp_counter": matched_counter}},
            )
        return _modified(result)
