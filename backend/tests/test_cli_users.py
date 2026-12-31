"""Contract tests for organizer-user CLI provisioning and lifecycle operations."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

import cli
from backend.constants import AppEnv, OrganizerCommand, OrganizerRole
from backend.models.domain import OrganizerUser
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin


def _patch_cli(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    database: InMemoryDatabasePlugin,
) -> None:
    """Route one CLI invocation through typed test settings and in-memory storage."""
    monkeypatch.setattr("cli.get_settings", lambda: settings)
    monkeypatch.setattr("cli.build_database", lambda _settings: database)
    monkeypatch.setattr("cli.PBKDF2_ITERATIONS", 1_000)


def _get_user(database: InMemoryDatabasePlugin, username: str) -> OrganizerUser | None:
    """Read one organizer identity through the shared repository contract."""
    return asyncio.run(database.organizer_users.get_by_username(username))


def test_users_command_name_is_defined() -> None:
    """The organizer command enum exposes the users namespace."""
    assert OrganizerCommand.USERS.value == "users"


def test_managed_database_disconnects_after_connect_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partially opened CLI database is closed even when connect raises."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    connect = AsyncMock(side_effect=RuntimeError("connect failed"))
    disconnect = AsyncMock()
    monkeypatch.setattr(database, "connect", connect)
    monkeypatch.setattr(database, "disconnect", disconnect)
    monkeypatch.setattr(cli, "build_database", lambda _settings: database)

    async def enter_managed_database() -> None:
        async with cli._managed_database(settings):
            pytest.fail("A failed connect must not yield the database.")

    with pytest.raises(RuntimeError, match="connect failed"):
        asyncio.run(enter_managed_database())

    disconnect.assert_awaited_once_with()


def test_users_list_prints_bootstrap_and_created_users(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """List reports the bootstrap identity and identities created through the CLI."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "event_ops", "--role", "admin", "--pin", "StrongPin#99"]) == 0
    )
    capsys.readouterr()

    assert cli.main(["users", "list"]) == 0
    output = capsys.readouterr().out

    assert "superadmin" in output
    assert "event_ops" in output
    assert _get_user(database, "event_ops") is not None


def test_users_create_admin_prints_mfa_provisioning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Admin creation stores credentials and prints an MFA provisioning URI."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    result = cli.main(["users", "create", "event_ops", "--role", "admin", "--pin", "StrongPin#99"])
    output = capsys.readouterr().out
    user = _get_user(database, "event_ops")

    assert result == 0
    assert user is not None
    assert user.username == "event_ops"
    assert user.role == OrganizerRole.ADMIN
    assert "event_ops" in output
    assert "admin" in output
    assert "StrongPin#99" in output
    assert "Generated Base32 Secret:" in output or "MFA Secret:" in output
    assert "Provisioning URI: otpauth://" in output


def test_users_create_revealer_is_pin_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reveal-host creation stores no MFA state and prints no provisioning URI."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    result = cli.main(
        ["users", "create", "party_host", "--role", "revealer", "--pin", "HostPin#2026"]
    )
    output = capsys.readouterr().out
    user = _get_user(database, "party_host")

    assert result == 0
    assert user is not None
    assert user.role == OrganizerRole.REVEALER
    assert user.sealed_mfa_secret is None
    assert user.last_totp_counter is None
    assert "HostPin#2026" in output
    assert "otpauth://" not in output


def test_users_create_refuses_reserved_superadmin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bootstrap username cannot be replaced through normal user creation."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "superadmin", "--role", "admin", "--pin", "StrongPin#99"]) == 1
    )
    assert _get_user(database, "superadmin") is None


def test_users_set_role_promotes_revealer_with_mfa(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Promoting a revealer creates MFA state and prints fresh provisioning details."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "party_host", "--role", "revealer", "--pin", "HostPin#2026"])
        == 0
    )
    capsys.readouterr()

    assert cli.main(["users", "set-role", "party_host", "--role", "coordinator"]) == 0
    output = capsys.readouterr().out
    user = _get_user(database, "party_host")

    assert user is not None
    assert user.role == OrganizerRole.COORDINATOR
    assert user.sealed_mfa_secret is not None
    assert "Generated Base32 Secret:" in output or "MFA Secret:" in output
    assert "Provisioning URI: otpauth://" in output


def test_users_reset_pin_updates_revision(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """PIN reset increments the credential revision and prints the replacement PIN."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "event_ops", "--role", "admin", "--pin", "StrongPin#99"]) == 0
    )
    capsys.readouterr()

    assert cli.main(["users", "reset-pin", "event_ops", "--pin", "ResetPin#123"]) == 0
    output = capsys.readouterr().out
    user = _get_user(database, "event_ops")

    assert user is not None
    assert user.credential_revision == 2
    assert "ResetPin#123" in output


def test_users_rotate_mfa_for_admin_and_reject_revealer(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """MFA rotation replaces admin state and refuses reveal-host users."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "event_ops", "--role", "admin", "--pin", "StrongPin#99"]) == 0
    )
    old_user = _get_user(database, "event_ops")
    assert old_user is not None
    capsys.readouterr()

    assert cli.main(["users", "rotate-mfa", "event_ops"]) == 0
    output = capsys.readouterr().out
    new_user = _get_user(database, "event_ops")

    assert new_user is not None
    assert new_user.sealed_mfa_secret != old_user.sealed_mfa_secret
    assert "Provisioning URI: otpauth://" in output

    assert (
        cli.main(["users", "create", "party_host", "--role", "revealer", "--pin", "HostPin#2026"])
        == 0
    )
    capsys.readouterr()

    assert cli.main(["users", "rotate-mfa", "party_host"]) == 1


def test_users_disable_enable_and_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disable and enable toggle state; delete removes ordinary users only."""
    settings = AppSettings(_env_file=None)
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    assert (
        cli.main(["users", "create", "event_ops", "--role", "admin", "--pin", "StrongPin#99"]) == 0
    )

    assert cli.main(["users", "disable", "event_ops"]) == 0
    disabled = _get_user(database, "event_ops")
    assert disabled is not None
    assert disabled.enabled is False

    assert cli.main(["users", "enable", "event_ops"]) == 0
    enabled = _get_user(database, "event_ops")
    assert enabled is not None
    assert enabled.enabled is True

    assert cli.main(["users", "delete", "event_ops"]) == 0
    assert _get_user(database, "event_ops") is None

    assert cli.main(["users", "delete", "superadmin"]) == 1


def test_live_users_mutations_require_explicit_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIVE mutations stay unchanged unless the same invocation confirms LIVE mode."""
    settings = AppSettings(
        app_env=AppEnv.LIVE,
        database_plugin="postgres",
        database_url=SecretStr("postgresql://johndoe:password@db.example.com/santa"),
        admin_pin=SecretStr("StrongAdminPin#99"),
        admin_mfa_secret=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"),
        admin_session_secret=SecretStr("s" * 40),
        master_encryption_key=SecretStr("m" * 40),
        _env_file=None,
    )
    database = InMemoryDatabasePlugin()
    _patch_cli(monkeypatch, settings, database)

    result = cli.main(["users", "create", "live_ops", "--role", "admin", "--pin", "StrongPin#99"])

    assert result == 1
    assert _get_user(database, "live_ops") is None

    assert (
        cli.main(
            [
                "users",
                "create",
                "live_ops",
                "--role",
                "admin",
                "--pin",
                "StrongPin#99",
                "--env",
                "live",
            ]
        )
        == 0
    )
    assert _get_user(database, "live_ops") is not None
