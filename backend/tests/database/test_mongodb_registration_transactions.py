"""Atomicity contract for MongoDB registration and settings writes."""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from pymongo.asynchronous.client_session import AsyncClientSession

from backend.constants import AppEnv
from backend.database import ManifestStorageError
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import (
    EnvironmentDocument,
    RelationalRegistrationDocument,
)
from backend.database.relational import settings_rows
from backend.models.domain import EnvironmentSettings
from backend.tests.database.conftest import mongo_driver
from backend.tests.fakes import FakeAsyncMongoDatabase

_CREATED_AT = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


class _RollbackSession:
    """Transaction double that restores fake collections when a callback fails."""

    def __init__(self, database: FakeAsyncMongoDatabase) -> None:
        self._database = database
        self._snapshot: dict[str, dict[str, dict[str, Any]]] = {}
        self.callback_count = 0

    async def __aenter__(self) -> _RollbackSession:
        self._snapshot = copy.deepcopy(
            {name: collection.documents for name, collection in self._database.collections.items()}
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def with_transaction(
        self, callback: Callable[[AsyncClientSession], Awaitable[None]]
    ) -> None:
        self.callback_count += 1
        try:
            await callback(cast(AsyncClientSession, self))
        except BaseException:
            for name, documents in self._snapshot.items():
                self._database[name].documents = copy.deepcopy(documents)
            raise


class _TransactionClient:
    """Client double exposing the rollback-capable session."""

    def __init__(self, database: FakeAsyncMongoDatabase) -> None:
        self.session = _RollbackSession(database)

    def append_metadata(self, metadata: object) -> None:
        del metadata

    def start_session(self) -> _RollbackSession:
        return self.session


class _TransactionDatabase(FakeAsyncMongoDatabase):
    """Fake MongoDB reporting configurable transaction support."""

    def __init__(self, *, supports_transactions: bool = True) -> None:
        super().__init__()
        self._supports_transactions = supports_transactions
        self.client = _TransactionClient(self)

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        del command
        if self._supports_transactions:
            return {"version": "7.0.0", "setName": "rs0"}
        return {"version": "7.0.0"}


def _registration(giver_id: str, *, name: str) -> RelationalRegistrationDocument:
    """Build one synthetic encrypted signup document."""
    return RelationalRegistrationDocument(
        id=giver_id,
        name=name,
        email=f"{giver_id}@example.invalid",
        sealed_contact=b"encrypted-contact",
        registered_at=_CREATED_AT,
    )


def _settings_documents(settings: EnvironmentSettings, revision: int) -> list[EnvironmentDocument]:
    """Serialize one complete settings revision for MongoDB."""
    return [
        EnvironmentDocument(
            id=row["key"],
            value=row["value"],
            updated_at=cast(datetime, row["updated_at"]),
        )
        for row in settings_rows(settings, revision)
    ]


async def _seed(database: FakeAsyncMongoDatabase) -> tuple[datetime, list[EnvironmentDocument]]:
    """Seed one old signup and an initialized settings set."""
    driver = mongo_driver(database)
    await driver.open()
    await database[RelationalRegistrationDocument.Settings.name].insert_one(
        _registration("p_old", name="Old Signup").model_dump(by_alias=True)
    )
    current = EnvironmentSettings.defaults(AppEnv.TEST).model_copy(
        update={"registration_open": True, "updated_at": _CREATED_AT}
    )
    documents = _settings_documents(current, 1)
    for document in documents:
        await database[EnvironmentDocument.Settings.name].insert_one(
            document.model_dump(by_alias=True)
        )
    return current.updated_at, documents


async def _stored_registrations(database: FakeAsyncMongoDatabase) -> list[dict[str, Any]]:
    """Return the current synthetic signup set in stable id order."""
    cursor = database[RelationalRegistrationDocument.Settings.name].find({}).sort([("_id", 1)])
    return [row async for row in cursor]


async def _stored_settings(database: FakeAsyncMongoDatabase) -> list[dict[str, Any]]:
    """Return the current settings rows in stable id order."""
    cursor = database[EnvironmentDocument.Settings.name].find({}).sort([("_id", 1)])
    return [row async for row in cursor]


async def test_registration_and_settings_roll_back_after_signup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after signup replacement restores both old signup and settings rows."""
    database = _TransactionDatabase()
    expected_updated_at, old_settings = await _seed(database)
    old_registrations = await _stored_registrations(database)
    desired = EnvironmentSettings.defaults(AppEnv.TEST).model_copy(
        update={
            "registration_open": False,
            "updated_at": expected_updated_at + timedelta(milliseconds=1),
        }
    )
    actual = operations.replace_relational_registrations

    async def fail_after_signup_write(
        documents: list[RelationalRegistrationDocument],
        giver_ids: set[str],
        *,
        session: AsyncClientSession | None = None,
    ) -> None:
        await actual(documents, giver_ids, session=session)
        raise ManifestStorageError("Injected signup failure.", retryable=False)

    monkeypatch.setattr(operations, "replace_relational_registrations", fail_after_signup_write)

    with pytest.raises(ManifestStorageError, match="Injected signup failure"):
        await operations.replace_relational_registrations_transactional(
            documents=[_registration("p_new", name="New Signup")],
            giver_ids={"p_new"},
            settings_documents=_settings_documents(desired, 2),
            expected_updated_at=expected_updated_at,
        )

    assert await _stored_registrations(database) == old_registrations
    assert await _stored_settings(database) == [
        document.model_dump(by_alias=True)
        for document in sorted(old_settings, key=lambda row: row.id)
    ]


async def test_registration_and_settings_roll_back_after_settings_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after settings replacement restores signup and settings state."""
    database = _TransactionDatabase()
    expected_updated_at, old_settings = await _seed(database)
    old_registrations = await _stored_registrations(database)
    desired = EnvironmentSettings.defaults(AppEnv.TEST).model_copy(
        update={
            "registration_open": False,
            "updated_at": expected_updated_at + timedelta(milliseconds=1),
        }
    )
    actual = operations._apply_environment_settings

    async def fail_after_settings_write(
        documents: list[EnvironmentDocument],
        *,
        expected_updated_at: datetime | None,
        session: AsyncClientSession | None,
    ) -> None:
        await actual(
            documents,
            expected_updated_at=expected_updated_at,
            session=session,
        )
        raise ManifestStorageError("Injected settings failure.", retryable=False)

    monkeypatch.setattr(operations, "_apply_environment_settings", fail_after_settings_write)

    with pytest.raises(ManifestStorageError, match="Injected settings failure"):
        await operations.replace_relational_registrations_transactional(
            documents=[_registration("p_new", name="New Signup")],
            giver_ids={"p_new"},
            settings_documents=_settings_documents(desired, 2),
            expected_updated_at=expected_updated_at,
        )

    assert await _stored_registrations(database) == old_registrations
    assert await _stored_settings(database) == [
        document.model_dump(by_alias=True)
        for document in sorted(old_settings, key=lambda row: row.id)
    ]


async def test_registration_cas_conflict_rolls_back_signup_changes() -> None:
    """A stale settings version aborts the signup replacement as one transaction."""
    database = _TransactionDatabase()
    expected_updated_at, old_settings = await _seed(database)
    old_registrations = await _stored_registrations(database)
    desired = EnvironmentSettings.defaults(AppEnv.TEST).model_copy(
        update={
            "registration_open": False,
            "updated_at": expected_updated_at + timedelta(milliseconds=1),
        }
    )

    written = await operations.replace_relational_registrations_transactional(
        documents=[_registration("p_new", name="New Signup")],
        giver_ids={"p_new"},
        settings_documents=_settings_documents(desired, 2),
        expected_updated_at=expected_updated_at - timedelta(milliseconds=1),
    )

    assert written is False
    assert await _stored_registrations(database) == old_registrations
    assert await _stored_settings(database) == [
        document.model_dump(by_alias=True)
        for document in sorted(old_settings, key=lambda row: row.id)
    ]


async def test_registration_standalone_fails_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone MongoDB fails before the multi-collection callback starts."""
    database = _TransactionDatabase(supports_transactions=False)
    expected_updated_at, _ = await _seed(database)
    callback_calls = 0

    async def count_signup_write(*args: object, **kwargs: object) -> None:
        nonlocal callback_calls
        callback_calls += 1
        del args, kwargs

    monkeypatch.setattr(operations, "replace_relational_registrations", count_signup_write)

    with pytest.raises(ManifestStorageError, match=r"registration updates.*replica-set"):
        await operations.replace_relational_registrations_transactional(
            documents=[_registration("p_new", name="New Signup")],
            giver_ids={"p_new"},
            settings_documents=[],
            expected_updated_at=expected_updated_at,
        )

    assert callback_calls == 0
