"""Live-server sandboxes only ever match names this suite created."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pymongo.errors import OperationFailure

from backend.tests.database.conftest import (
    SANDBOX_MAX_AGE_SECONDS,
    SANDBOX_MAX_NAME_BYTES,
    TEST_SANDBOX_PREFIX_ENV,
    drop_mongo_database_quietly,
    is_stale_sandbox,
    new_sandbox_name,
    resolve_sandbox_prefix,
)

NOW = 2_000_000_000.0
REAL = {"public", "secret_santa"}


def test_new_names_are_unique_and_not_yet_stale() -> None:
    """Each new sandbox name is unique and fresh."""
    prefix = resolve_sandbox_prefix()
    first = new_sandbox_name(real_names=REAL, now=NOW)
    second = new_sandbox_name(real_names=REAL, now=NOW)
    assert first != second
    assert re.fullmatch(rf"{prefix}{int(NOW)}_[0-9a-f]{{12}}", first)
    assert not is_stale_sandbox(first, NOW)


def test_old_sandboxes_are_stale() -> None:
    """A sandbox older than the age limit counts as stale."""
    old = new_sandbox_name(real_names=REAL, now=NOW - SANDBOX_MAX_AGE_SECONDS - 1)
    assert is_stale_sandbox(old, NOW)


def test_refuses_a_name_that_is_a_real_database() -> None:
    """A new name that matches a real database is refused."""
    prefix = resolve_sandbox_prefix()
    with patch("secrets.token_hex", return_value="0" * 12):
        clash = f"{prefix}{int(NOW)}_{'0' * 12}"
        with pytest.raises(RuntimeError, match="non-throwaway"):
            new_sandbox_name(real_names={clash}, now=NOW)


@pytest.mark.parametrize("code", [215, 26])
async def test_drop_ignores_already_dropping_or_gone(code: int) -> None:
    """Dropping a database that is gone or already dropping is not an error."""
    client = Mock(drop_database=AsyncMock(side_effect=OperationFailure("gone", code)))
    await drop_mongo_database_quietly(client, "name")


async def test_drop_raises_other_failures() -> None:
    """Any other drop failure is raised."""
    client = Mock(drop_database=AsyncMock(side_effect=OperationFailure("denied", 13)))
    with pytest.raises(OperationFailure):
        await drop_mongo_database_quietly(client, "name")


@pytest.mark.parametrize(
    "name",
    [
        "public",
        "secret_santa",
        "admin",
        "test",
        "test_data",
        "test_2000000000_0123456789ab",
        "secret_santa_pytest_123_abcd",
        "secret_santa_pytest_1_zzzzzzzzzzzz",
        "secret_santa_pytest_1_0123456789abcd",
        "my_secret_santa_pytest_1_0123456789ab",
    ],
)
def test_real_or_foreign_names_are_never_dropped(name: str) -> None:
    """Only names this suite created can ever count as stale."""
    assert not is_stale_sandbox(name, NOW)


def test_custom_portal_prefix_produces_a_36_byte_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The portal prefix fits the live sandbox name limit and remains throwaway."""
    monkeypatch.setenv(TEST_SANDBOX_PREFIX_ENV, "ss_portal_ui_")
    name = new_sandbox_name(real_names={"public", "ss_pytest_admin", "ss_guessgame_admin"}, now=NOW)
    assert len(name.encode()) == 36
    assert len(name.encode()) <= SANDBOX_MAX_NAME_BYTES
    assert re.fullmatch(r"ss_portal_ui_[0-9]+_[0-9a-f]{12}", name)


@pytest.mark.parametrize("prefix", ["public_", ""])
def test_custom_prefix_rejects_invalid_names(
    prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Foreign and empty prefixes are refused before any server object is named."""
    monkeypatch.setenv(TEST_SANDBOX_PREFIX_ENV, prefix)
    with pytest.raises(RuntimeError, match="TEST_SANDBOX_PREFIX"):
        new_sandbox_name(real_names={"public"}, now=NOW)


def test_portal_prefix_never_drops_other_suites(monkeypatch: pytest.MonkeyPatch) -> None:
    """Active portal sandboxes do not consider pytest or guess-game sandboxes stale."""
    monkeypatch.setenv(TEST_SANDBOX_PREFIX_ENV, "ss_portal_ui_")
    old = int(NOW - SANDBOX_MAX_AGE_SECONDS - 1)
    assert not is_stale_sandbox(f"ss_pytest_{old}_0123456789ab", NOW)
    assert not is_stale_sandbox(f"ss_guessgame_{old}_0123456789ab", NOW)
    assert not is_stale_sandbox("public", NOW)
