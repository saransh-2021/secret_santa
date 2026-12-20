"""Contract tests for shared MongoDB transaction execution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from pymongo.asynchronous.client_session import AsyncClientSession

from backend.database import ManifestStorageError
from backend.database.plugins.mongodb import operations
from backend.database.plugins.mongodb.models import ThankYouDocument


class _OfflineClient:
    """Client double without a transaction coordinator."""


class _TransactionSession:
    """Session double that records transaction callback execution."""

    def __init__(self) -> None:
        self.callback_count = 0

    async def __aenter__(self) -> _TransactionSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def with_transaction(
        self, callback: Callable[[AsyncClientSession], Awaitable[object]]
    ) -> object:
        self.callback_count += 1
        return await callback(cast(AsyncClientSession, self))


class _TransactionClient:
    """Client double exposing one transaction session."""

    def __init__(self) -> None:
        self.session = _TransactionSession()

    def start_session(self) -> _TransactionSession:
        return self.session


class _TransactionDatabase:
    """Database double with configurable hello capability."""

    def __init__(self, client: object, hello: dict[str, Any]) -> None:
        self.client = client
        self._hello = hello

    async def command(self, command: dict[str, Any]) -> dict[str, Any]:
        assert command == {"hello": 1}
        return self._hello


class _TransactionCollection:
    """Collection double exposing only the database used by the runner."""

    def __init__(self, database: _TransactionDatabase) -> None:
        self.database = database


def _collection(database: _TransactionDatabase) -> operations.Collection:
    return cast(operations.Collection, _TransactionCollection(database))


async def test_transaction_runner_uses_offline_fallback() -> None:
    """A client without sessions runs the callback once with no session."""
    collection = _collection(_TransactionDatabase(_OfflineClient(), {}))
    observed: list[AsyncClientSession | None] = []

    async def callback(session: AsyncClientSession | None) -> str:
        observed.append(session)
        return "completed"

    result = await operations._run_transaction(
        collection,
        callback=callback,
        unsupported_message="transaction support required",
    )

    assert result == "completed"
    assert observed == [None]


async def test_transaction_runner_uses_with_transaction_once() -> None:
    """A capable client runs the callback through exactly one transaction boundary."""
    client = _TransactionClient()
    collection = _collection(_TransactionDatabase(client, {"version": "7.0.0", "setName": "rs0"}))
    observed: list[AsyncClientSession] = []

    async def callback(session: AsyncClientSession | None) -> str:
        assert session is not None
        observed.append(session)
        return "committed"

    result = await operations._run_transaction(
        collection,
        callback=callback,
        unsupported_message="transaction support required",
    )

    assert result == "committed"
    assert client.session.callback_count == 1
    assert observed == [cast(AsyncClientSession, client.session)]


async def test_transaction_runner_rejects_standalone_client_before_callback() -> None:
    """A real-client-shaped standalone database fails before any operation starts."""
    collection = _collection(_TransactionDatabase(_TransactionClient(), {"version": "7.0.0"}))
    callback_calls = 0

    async def callback(session: AsyncClientSession | None) -> None:
        nonlocal callback_calls
        callback_calls += 1
        assert session is not None

    with pytest.raises(ManifestStorageError, match="transaction support required") as caught:
        await operations._run_transaction(
            collection,
            callback=callback,
            unsupported_message="transaction support required",
        )

    assert caught.value.retryable is False
    assert callback_calls == 0


async def test_existing_transaction_operations_keep_specific_failure_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings, pairing, and thank-you boundaries retain operation-specific errors."""
    collection = _collection(_TransactionDatabase(_TransactionClient(), {"version": "7.0.0"}))
    monkeypatch.setattr(operations, "_collection", lambda _: collection)

    with pytest.raises(ManifestStorageError, match="multi-row settings updates"):
        await operations.write_environment_settings([], expected_updated_at=None)
    with pytest.raises(ManifestStorageError, match="pairing swaps"):
        await operations.swap_pairings_transactional(
            draw_id="draw-id",
            expected_manifest_hash="hash",
            selected=[],
            draw_updates={},
        )
    with pytest.raises(ManifestStorageError, match="thank-you submissions"):
        await operations.record_positive_receipt_thank_you(
            draw_id="draw-id",
            giver_id="p_001",
            thank_you_document=cast(ThankYouDocument, object()),
            updated_at=datetime.now(UTC),
            queued_at=0,
            scope="scope",
            expires_at=1,
        )
