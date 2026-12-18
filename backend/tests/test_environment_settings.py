"""Tests for typed database-backed runtime settings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from http import HTTPStatus

import httpx
import pytest
from pydantic import ValidationError

from backend.constants import AppEnv, EnvironmentSettingName
from backend.main import create_app
from backend.models.domain import EnvironmentSettings
from backend.services.environment_settings import refresh_runtime_settings
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin
from cli import main


def _environment_defaults() -> EnvironmentSettings:
    """Build one valid environment row from the current application defaults."""
    return EnvironmentSettings.from_app_settings(AppSettings(app_env=AppEnv.TEST))


def test_environment_setting_names_are_fixed_and_complete() -> None:
    """Only the approved dispatch and receipt movable settings are accepted."""
    assert {name.value for name in EnvironmentSettingName} == {
        "reveal_day_pairings_enabled",
        "pairing_swaps_enabled",
        "email_worker_poll_seconds",
        "event_name",
        "event_budget",
        "event_currency",
        "dispatch_date",
        "reveal_date",
        "dispatch_email_max_age_seconds",
        "receipt_email_max_age_seconds",
        "receipt_min_dispatched_percent",
        "pin_recovery_minutes",
        "recovery_email_cooldown_seconds",
        "recovery_ip_max_requests",
    }
    assert {name.value for name in EnvironmentSettingName}.isdisjoint(AppSettings.model_fields)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_name", "   "),
        ("event_budget", "0"),
        ("event_currency", "BADCODE"),
        ("dispatch_email_max_age_seconds", 0),
        ("receipt_email_max_age_seconds", 0),
        ("receipt_min_dispatched_percent", -1),
        ("receipt_min_dispatched_percent", 101),
        ("pin_recovery_minutes", 0),
        ("pin_recovery_minutes", 241),
        ("recovery_email_cooldown_seconds", 0),
        ("recovery_email_cooldown_seconds", 3601),
        ("recovery_ip_max_requests", 0),
        ("recovery_ip_max_requests", 101),
        ("email_worker_poll_seconds", 4),
        ("email_worker_poll_seconds", 3601),
    ],
)
def test_environment_settings_reuse_runtime_range_validation(field: str, value: object) -> None:
    """Invalid database values are rejected with the same constraints as old .env values."""
    defaults = _environment_defaults().model_dump()
    defaults[field] = value
    with pytest.raises(ValidationError):
        EnvironmentSettings.model_validate(defaults)


async def test_refresh_runtime_settings_updates_the_existing_object_without_restart() -> None:
    """A database update takes effect in place on the next settings refresh."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST, pairing_swaps_enabled=False)
    row = _environment_defaults().model_copy(
        update={
            "pairing_swaps_enabled": True,
            "updated_at": datetime.now(UTC),
        }
    )
    await database.environment_settings.write_environment_settings(row)

    effective = await refresh_runtime_settings(settings, database)

    assert effective is settings
    assert settings.pairing_swaps_enabled is True


def test_settings_cli_set_show_and_delete_without_restart(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI changes one typed value, reports it, and restores its default."""
    database = InMemoryDatabasePlugin()
    monkeypatch.setattr("cli.build_database", lambda _settings: database)
    monkeypatch.setattr("cli.get_settings", lambda: AppSettings(app_env=AppEnv.TEST))
    caplog.set_level("INFO")

    assert main(["settings", "set", "pairing_swaps_enabled", "true"]) == 0
    assert "pairing_swaps_enabled=\ttrue" in capsys.readouterr().out
    assert main(["settings", "show"]) == 0
    assert "pairing_swaps_enabled=\ttrue\tstored" in capsys.readouterr().out
    assert main(["settings", "del", "pairing_swaps_enabled"]) == 0
    assert "pairing_swaps_enabled=\tfalse" in capsys.readouterr().out
    assert any(
        "Runtime setting changed: name=pairing_swaps_enabled" in record.getMessage()
        for record in caplog.records
    )


def test_settings_cli_refuses_live_without_explicit_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIVE mutations require the operator to repeat the environment explicitly."""
    settings = AppSettings(
        app_env=AppEnv.LIVE,
        database_plugin="postgres",
        database_url="postgresql://johndoe@example.com/santa",
        admin_pin="StrongAdminPin#99",
        admin_mfa_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        admin_session_secret="s" * 40,
        master_encryption_key="m" * 40,
    )
    monkeypatch.setattr("cli.get_settings", lambda: settings)
    assert main(["settings", "set", "pairing_swaps_enabled", "true"]) == 1


async def test_pairing_route_reflects_database_flag_without_recreating_app() -> None:
    """A flag write changes route availability on the next request without app restart."""
    settings = AppSettings(app_env=AppEnv.TEST, pairing_swaps_enabled=False)
    database = InMemoryDatabasePlugin()
    row = EnvironmentSettings.from_app_settings(settings)
    await database.environment_settings.write_environment_settings(row)
    app = create_app(settings=settings, database=database)
    headers = {"X-Requested-With": "XMLHttpRequest"}
    path = f"{settings.admin_secret_path}/api/pairing-editor"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as client:
        assert (await client.get(path)).status_code == HTTPStatus.NOT_FOUND
        await database.environment_settings.write_environment_settings(
            row.model_copy(
                update={
                    "pairing_swaps_enabled": True,
                    "updated_at": row.updated_at + timedelta(microseconds=1),
                }
            ),
            expected_updated_at=row.updated_at,
        )
        assert (await client.get(path)).status_code == HTTPStatus.UNAUTHORIZED
