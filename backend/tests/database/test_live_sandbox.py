"""Live-server sandboxes only ever match names this suite created."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pymongo.errors import OperationFailure

from backend.tests.database.conftest import (
    SANDBOX_MAX_AGE_SECONDS,
    SANDBOX_PREFIX,
    TEST_SANDBOX_PREFIX_ENV,
    active_sandbox_prefix,
    drop_mongo_database_quietly,
    is_stale_sandbox,
    new_sandbox_name,
)

NOW = 2_000_000_000.0
REAL = {"public", "secret_santa"}


def test_new_names_are_unique_and_not_yet_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each new sandbox name is unique and fresh."""
    monkeypatch.delenv(TEST_SANDBOX_PREFIX_ENV, raising=False)
    first = new_sandbox_name(real_names=REAL, now=NOW)
    second = new_sandbox_name(real_names=REAL, now=NOW)
    assert first != second
    assert re.fullmatch(rf"{SANDBOX_PREFIX}{int(NOW)}_[0-9a-f]{{12}}", first)
    assert not is_stale_sandbox(first, NOW)


def test_old_sandboxes_are_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sandbox older than the age limit counts as stale."""
    monkeypatch.delenv(TEST_SANDBOX_PREFIX_ENV, raising=False)
    old = new_sandbox_name(real_names=REAL, now=NOW - SANDBOX_MAX_AGE_SECONDS - 1)
    assert is_stale_sandbox(old, NOW)


def test_refuses_a_name_that_is_a_real_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new name that matches a real database is refused."""
    monkeypatch.delenv(TEST_SANDBOX_PREFIX_ENV, raising=False)
    with patch("secrets.token_hex", return_value="0" * 12):
        clash = f"{SANDBOX_PREFIX}{int(NOW)}_{'0' * 12}"
        with pytest.raises(RuntimeError, match="non-throwaway"):
            new_sandbox_name(real_names={clash}, now=NOW)


def test_custom_sandbox_prefix_drives_generated_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The configured prefix controls both the active prefix and generated names."""
    monkeypatch.setenv(TEST_SANDBOX_PREFIX_ENV, "ss_regmgmt_")
    assert active_sandbox_prefix() == "ss_regmgmt_"
    name = new_sandbox_name(real_names=REAL, now=NOW)
    assert re.fullmatch(r"ss_regmgmt_2000000000_[0-9a-f]{12}", name)


def test_custom_prefix_never_marks_default_or_real_names_as_stale() -> None:
    """A custom prefix cannot select public or another run's prefix for cleanup."""
    old_stamp = int(NOW - SANDBOX_MAX_AGE_SECONDS - 1)
    default_name = f"{SANDBOX_PREFIX}{old_stamp}_{'0' * 12}"
    assert is_stale_sandbox("public", NOW, prefix="ss_regmgmt_") is False
    assert is_stale_sandbox(default_name, NOW, prefix="ss_regmgmt_") is False


@pytest.mark.parametrize("prefix", ["public", "bad_prefix"])
def test_unsafe_sandbox_prefixes_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    """Unsafe environment prefixes fail closed before a sandbox is used."""
    monkeypatch.setenv(TEST_SANDBOX_PREFIX_ENV, prefix)
    with pytest.raises(RuntimeError, match="unsafe test sandbox prefix"):
        active_sandbox_prefix()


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
