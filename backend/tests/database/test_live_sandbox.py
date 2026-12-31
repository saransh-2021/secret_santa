"""Live-server sandboxes only ever match names this suite created."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pymongo.errors import OperationFailure

from backend.tests.database.conftest import (
    DEFAULT_SANDBOX_PREFIX,
    SANDBOX_MAX_AGE_SECONDS,
    SANDBOX_MAX_NAME_BYTES,
    SANDBOX_PREFIX,
    TEST_SANDBOX_PREFIX_ENV,
    _validate_sandbox_prefix,
    drop_mongo_database_quietly,
    is_stale_sandbox,
    new_sandbox_name,
)

NOW = 2_000_000_000.0
REAL = {"public", "secret_santa"}
CUSTOM_SANDBOX_PREFIX = "ss_rbac_"


def test_new_names_are_unique_and_not_yet_stale() -> None:
    """Each new sandbox name is unique and fresh."""
    first = new_sandbox_name(real_names=REAL, now=NOW)
    second = new_sandbox_name(real_names=REAL, now=NOW)
    assert first != second
    assert re.fullmatch(rf"{SANDBOX_PREFIX}{int(NOW)}_[0-9a-f]{{12}}", first)
    assert not is_stale_sandbox(first, NOW)


def test_custom_prefix_names_are_valid_unique_and_isolated() -> None:
    """A custom prefix creates only names owned by that prefix."""
    first = new_sandbox_name(real_names=REAL, now=NOW, prefix=CUSTOM_SANDBOX_PREFIX)
    second = new_sandbox_name(real_names=REAL, now=NOW, prefix=CUSTOM_SANDBOX_PREFIX)

    assert first != second
    assert re.fullmatch(rf"{CUSTOM_SANDBOX_PREFIX}{int(NOW)}_[0-9a-f]{{12}}", first)
    assert len(first.encode()) <= SANDBOX_MAX_NAME_BYTES
    assert not first.startswith(DEFAULT_SANDBOX_PREFIX)
    assert first not in REAL
    assert not is_stale_sandbox(first, NOW)
    assert is_stale_sandbox(
        first,
        NOW + SANDBOX_MAX_AGE_SECONDS + 1,
        prefix=CUSTOM_SANDBOX_PREFIX,
    )


def test_custom_prefix_configuration_is_explicit() -> None:
    """The supported prefix override and safe default have one public definition."""
    assert TEST_SANDBOX_PREFIX_ENV == "TEST_SANDBOX_PREFIX"
    assert DEFAULT_SANDBOX_PREFIX == "ss_pytest_"
    assert _validate_sandbox_prefix(CUSTOM_SANDBOX_PREFIX) == CUSTOM_SANDBOX_PREFIX


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "public",
        "secret_santa",
        "ss_",
        "ss_a_",
        "ss_rbac",
        "SS_rbac_",
        "ss-rbac_",
        "ss_abcdefghijklmn_",
    ],
)
def test_rejects_unsafe_sandbox_prefixes(prefix: str) -> None:
    """Prefixes outside the constrained throwaway namespace are rejected."""
    with pytest.raises(RuntimeError, match=TEST_SANDBOX_PREFIX_ENV):
        _validate_sandbox_prefix(prefix)


def test_old_sandboxes_are_stale() -> None:
    """A sandbox older than the age limit counts as stale."""
    old = new_sandbox_name(real_names=REAL, now=NOW - SANDBOX_MAX_AGE_SECONDS - 1)
    assert is_stale_sandbox(old, NOW)


def test_refuses_a_name_that_is_a_real_database() -> None:
    """A new name that matches a real database is refused."""
    with patch("secrets.token_hex", return_value="0" * 12):
        clash = f"{SANDBOX_PREFIX}{int(NOW)}_{'0' * 12}"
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
