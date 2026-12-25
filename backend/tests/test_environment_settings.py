"""Tests for typed database-backed runtime settings."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

import backend.services.environment_settings as environment_settings_service
from backend.constants import (
    SETTINGS_REVISION_KEY,
    AppEnv,
    EmailWorkerPlugin,
    EnvironmentSettingName,
)
from backend.database import ManifestOverwriteError, ManifestStorageError
from backend.database.relational import (
    assemble_settings,
    prepare_settings_write,
    settings_rows,
)
from backend.models.domain import EnvironmentSettings
from backend.services.environment_settings import (
    EnvironmentSettingsPermissionError,
    load_runtime_environment_settings,
    refresh_runtime_settings,
    save_runtime_environment_settings,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin
from cli import main


def _environment_defaults() -> EnvironmentSettings:
    """Build one valid environment row from the current application defaults."""
    return EnvironmentSettings.from_app_settings(AppSettings(app_env=AppEnv.TEST))


@pytest.mark.parametrize("identity_key", ["key", "_id"])
@pytest.mark.parametrize("existing_revision", [None, 7])
def test_settings_write_preparation_preserves_revision_contract(
    identity_key: str, existing_revision: int | None
) -> None:
    """Characterize provider-neutral settings rows before consolidating preparation."""
    expected = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    current = _environment_defaults().model_copy(update={"updated_at": expected})
    desired = current.model_copy(update={"event_name": "Winter Exchange"})
    existing_rows: list[dict[str, object]] = [
        dict(row)
        for row in (
            settings_rows(current, existing_revision) if existing_revision is not None else []
        )
    ]
    if identity_key == "_id":
        existing_rows = [
            {("_id" if key == "key" else key): value for key, value in row.items()}
            for row in existing_rows
        ]
    prepared = prepare_settings_write(
        desired,
        existing_rows,
        expected_updated_at=expected if existing_revision is not None else None,
    )
    prepared_rows = list(prepared.rows)
    expected_timestamp = (
        expected + timedelta(milliseconds=1) if existing_revision is not None else expected
    )

    assert prepared.canonical.updated_at == expected_timestamp
    assert prepared.expected_updated_at == (expected if existing_revision is not None else None)
    assert prepared.next_revision == (existing_revision or 0) + 1
    assert {row["updated_at"] for row in prepared_rows} == {expected_timestamp}
    assert sum(row["key"] == SETTINGS_REVISION_KEY for row in prepared_rows) == 1
    assert next(row["value"] for row in prepared_rows if row["key"] == SETTINGS_REVISION_KEY) == (
        (existing_revision or 0) + 1
    )
    assert assemble_settings(prepared_rows, environment=AppEnv.TEST) == prepared.canonical


def test_environment_setting_names_are_fixed_and_complete() -> None:
    """Only the approved runtime settings are accepted."""
    assert {name.value for name in EnvironmentSettingName} == {
        "email_worker_poll_seconds",
        "event_name",
        "event_budget",
        "event_currency",
        "dispatch_date",
        "arrival_date",
        "reveal_date",
        "automation_enabled",
        "event_timezone",
        "draw_at",
        "reveal_reminder_at",
        "direct_reveal_at",
        "dispatch_request_at",
        "dispatch_reminder_at",
        "receipt_request_at",
        "receipt_reminder_at",
        "reveal_day_at",
        "thank_you_at",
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


async def test_refresh_runtime_settings_updates_the_existing_object_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One stored row refresh applies to the same object exactly once."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST, email_worker_poll_seconds=60)
    row = _environment_defaults().model_copy(
        update={
            "email_worker_poll_seconds": 120,
            "recovery_email_cooldown_seconds": 90,
            "updated_at": datetime.now(UTC),
        }
    )
    await database.environment_settings.write_environment_settings(row)
    read_settings = AsyncMock(wraps=database.environment_settings.read_environment_settings)
    monkeypatch.setattr(
        database.environment_settings,
        "read_environment_settings",
        read_settings,
    )

    effective = await refresh_runtime_settings(settings, database)

    read_settings.assert_awaited_once_with()
    assert effective is settings
    assert settings.email_worker_poll_seconds == 120
    assert database.recovery_queue.cooldown_seconds == 90


async def test_refresh_runtime_settings_leaves_bootstrap_values_when_no_row_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing stored row is a no-op and does not replace bootstrap settings."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST, event_name="Bootstrap Exchange")
    original_environment = settings._runtime_environment
    original_cooldown = database.recovery_queue.cooldown_seconds
    read_settings = AsyncMock(wraps=database.environment_settings.read_environment_settings)
    defaults_constructor = Mock(side_effect=AssertionError("defaults allocated on no-row refresh"))
    snapshot_constructor = Mock(side_effect=AssertionError("snapshot allocated on no-row refresh"))
    monkeypatch.setattr(
        database.environment_settings,
        "read_environment_settings",
        read_settings,
    )
    monkeypatch.setattr(EnvironmentSettings, "defaults", defaults_constructor)
    monkeypatch.setattr(
        environment_settings_service,
        "RuntimeEnvironmentSettingsSnapshot",
        snapshot_constructor,
    )

    effective = await refresh_runtime_settings(settings, database)

    read_settings.assert_awaited_once_with()
    defaults_constructor.assert_not_called()
    snapshot_constructor.assert_not_called()
    assert effective is settings
    assert settings._runtime_environment is original_environment
    assert settings.event_name == "Bootstrap Exchange"
    assert database.recovery_queue.cooldown_seconds == original_cooldown


async def test_refresh_runtime_settings_propagates_storage_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refresh read error stays visible instead of being treated as no stored row."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST)
    error = ManifestStorageError("refresh read failed")
    monkeypatch.setattr(
        database.environment_settings,
        "read_environment_settings",
        AsyncMock(side_effect=error),
    )

    with pytest.raises(ManifestStorageError, match="refresh read failed") as raised:
        await refresh_runtime_settings(settings, database)

    assert raised.value is error


async def test_load_runtime_environment_settings_marks_defaults_and_stored_values() -> None:
    """A snapshot exposes the effective row, defaults, and one version for writes."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()

    empty = await load_runtime_environment_settings(settings, database)

    expected_defaults = EnvironmentSettings.defaults(AppEnv.TEST)
    assert empty.current.model_dump(exclude={"updated_at"}) == expected_defaults.model_dump(
        exclude={"updated_at"}
    )
    assert empty.stored is None
    assert empty.version is None
    assert empty.is_default(EnvironmentSettingName.EVENT_NAME)

    stored = _environment_defaults().model_copy(update={"event_name": "Winter Exchange"})
    await database.environment_settings.write_environment_settings(stored)
    loaded = await load_runtime_environment_settings(settings, database)

    assert loaded.current == stored
    assert loaded.stored == stored
    assert loaded.version == stored.updated_at
    assert not loaded.is_default(EnvironmentSettingName.EVENT_NAME)


async def test_save_runtime_environment_settings_preserves_unmanaged_state() -> None:
    """A typed update preserves draw, registration, and worker state in the same row."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    original = _environment_defaults().model_copy(
        update={
            "active_draw_id": "draw-1",
            "registration_open": False,
            "email_worker_plugin": EmailWorkerPlugin.SMTP,
            "email_worker_checked_at": datetime.now(UTC),
        }
    )
    await database.environment_settings.write_environment_settings(original)
    snapshot = await load_runtime_environment_settings(settings, database)
    assert snapshot.stored is not None

    updated = await save_runtime_environment_settings(
        settings,
        database,
        changes={EnvironmentSettingName.EVENT_BUDGET: "750.00"},
        reset_names=(),
        expected_updated_at=snapshot.version,
    )

    assert updated.event_budget == snapshot.stored.event_budget + 250
    assert updated.active_draw_id == snapshot.stored.active_draw_id
    assert updated.registration_open is snapshot.stored.registration_open
    assert updated.email_worker_plugin is snapshot.stored.email_worker_plugin
    assert updated.email_worker_checked_at == snapshot.stored.email_worker_checked_at
    assert settings.event_budget == updated.event_budget
    assert database.recovery_queue.cooldown_seconds == updated.recovery_email_cooldown_seconds


async def test_save_runtime_environment_settings_restores_one_default() -> None:
    """Restoring one setting does not reset any other stored value."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    original = _environment_defaults().model_copy(
        update={"event_name": "Winter Exchange", "event_budget": Decimal("900")}
    )
    await database.environment_settings.write_environment_settings(original)
    snapshot = await load_runtime_environment_settings(settings, database)

    updated = await save_runtime_environment_settings(
        settings,
        database,
        changes={},
        reset_names=(EnvironmentSettingName.EVENT_NAME,),
        expected_updated_at=snapshot.version,
    )

    assert updated.event_name == snapshot.defaults.event_name
    assert updated.event_budget == original.event_budget


async def test_save_runtime_environment_settings_rejects_stale_version() -> None:
    """A worker heartbeat written after the read blocks the organizer's old version."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    original = _environment_defaults()
    await database.environment_settings.write_environment_settings(original)
    snapshot = await load_runtime_environment_settings(settings, database)
    assert snapshot.stored is not None
    newer = snapshot.stored.model_copy(
        update={
            "email_worker_checked_at": datetime.now(UTC),
            "updated_at": snapshot.stored.updated_at + timedelta(microseconds=1),
        }
    )
    await database.environment_settings.write_environment_settings(
        newer,
        expected_updated_at=snapshot.stored.updated_at,
    )
    persisted_newer = await database.environment_settings.read_environment_settings()

    with pytest.raises(ManifestOverwriteError):
        await save_runtime_environment_settings(
            settings,
            database,
            changes={EnvironmentSettingName.EVENT_NAME: "Winter Exchange"},
            reset_names=(),
            expected_updated_at=snapshot.version,
        )

    assert await database.environment_settings.read_environment_settings() == persisted_newer


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (EnvironmentSettingName.EVENT_NAME, "   "),
        (EnvironmentSettingName.EVENT_BUDGET, "0"),
        (EnvironmentSettingName.EVENT_CURRENCY, "BADCODE"),
        (EnvironmentSettingName.DISPATCH_DATE, "2026-12-23"),
        (EnvironmentSettingName.RECEIPT_MIN_DISPATCHED_PERCENT, "101"),
    ],
)
async def test_save_runtime_environment_settings_reuses_model_validation(
    name: EnvironmentSettingName,
    value: str,
) -> None:
    """Service writes reject invalid values through EnvironmentSettings."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    current = _environment_defaults().model_copy(update={"reveal_date": date(2026, 12, 22)})
    await database.environment_settings.write_environment_settings(current)

    with pytest.raises(ValidationError):
        await save_runtime_environment_settings(
            settings,
            database,
            changes={name: value},
            reset_names=(),
            expected_updated_at=current.updated_at,
        )


async def test_save_runtime_environment_settings_requires_explicit_live_environment() -> None:
    """LIVE changes refuse to proceed unless the caller repeats LIVE explicitly."""
    settings = AppSettings(
        app_env=AppEnv.LIVE,
        database_plugin="postgres",
        database_url="postgresql://johndoe@example.com/santa",
        admin_pin="StrongAdminPin#99",
        admin_mfa_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        admin_session_secret="s" * 40,
        master_encryption_key="m" * 40,
    )
    database = InMemoryDatabasePlugin()
    snapshot = await load_runtime_environment_settings(settings, database)

    with pytest.raises(EnvironmentSettingsPermissionError):
        await save_runtime_environment_settings(
            settings,
            database,
            changes={EnvironmentSettingName.EVENT_NAME: "Winter Exchange"},
            reset_names=(),
            expected_updated_at=snapshot.version,
        )


async def test_runtime_environment_settings_storage_failures_are_not_empty() -> None:
    """Read and write failures remain explicit storage failures for callers to handle."""
    settings = AppSettings(app_env=AppEnv.TEST)
    database = InMemoryDatabasePlugin()
    read_error = ManifestStorageError("read failed")
    write_error = ManifestStorageError("write failed")
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            database.environment_settings,
            "read_environment_settings",
            AsyncMock(side_effect=read_error),
        )
        with pytest.raises(ManifestStorageError, match="read failed"):
            await load_runtime_environment_settings(settings, database)
        monkeypatch.undo()

        snapshot = await load_runtime_environment_settings(settings, database)
        monkeypatch.setattr(
            database.environment_settings,
            "write_environment_settings",
            AsyncMock(side_effect=write_error),
        )
        with pytest.raises(ManifestStorageError, match="write failed"):
            await save_runtime_environment_settings(
                settings,
                database,
                changes={EnvironmentSettingName.EVENT_NAME: "Winter Exchange"},
                reset_names=(),
                expected_updated_at=snapshot.version,
            )
    finally:
        monkeypatch.undo()


@pytest.mark.parametrize(
    ("name", "input_value", "display_value", "default_display"),
    [
        (EnvironmentSettingName.EMAIL_WORKER_POLL_SECONDS, "90", "90", "60"),
        (EnvironmentSettingName.EVENT_NAME, "Winter Exchange", "Winter Exchange", "Secret Santa"),
        (EnvironmentSettingName.EVENT_BUDGET, "750.00", "750.00", "500"),
        (EnvironmentSettingName.EVENT_CURRENCY, "usd", "USD", "INR"),
        (EnvironmentSettingName.DISPATCH_DATE, "2026-12-15", "2026-12-15", "not set"),
        (EnvironmentSettingName.ARRIVAL_DATE, "2026-12-19", "2026-12-19", "not set"),
        (EnvironmentSettingName.REVEAL_DATE, "2026-12-22", "2026-12-22", "not set"),
        (EnvironmentSettingName.AUTOMATION_ENABLED, "true", "true", "false"),
        (EnvironmentSettingName.EVENT_TIMEZONE, "Asia/Kolkata", "Asia/Kolkata", "UTC"),
        (EnvironmentSettingName.DRAW_AT, "2026-12-10T18:00", "2026-12-10T18:00", "not set"),
        (
            EnvironmentSettingName.REVEAL_REMINDER_AT,
            "2026-12-11T18:00",
            "2026-12-11T18:00",
            "not set",
        ),
        (
            EnvironmentSettingName.DIRECT_REVEAL_AT,
            "2026-12-12T18:00",
            "2026-12-12T18:00",
            "not set",
        ),
        (
            EnvironmentSettingName.DISPATCH_REQUEST_AT,
            "2026-12-13T18:00",
            "2026-12-13T18:00",
            "not set",
        ),
        (
            EnvironmentSettingName.DISPATCH_REMINDER_AT,
            "2026-12-14T18:00",
            "2026-12-14T18:00",
            "not set",
        ),
        (
            EnvironmentSettingName.RECEIPT_REQUEST_AT,
            "2026-12-15T18:00",
            "2026-12-15T18:00",
            "not set",
        ),
        (
            EnvironmentSettingName.RECEIPT_REMINDER_AT,
            "2026-12-16T18:00",
            "2026-12-16T18:00",
            "not set",
        ),
        (EnvironmentSettingName.REVEAL_DAY_AT, "2026-12-21T18:00", "2026-12-21T18:00", "not set"),
        (EnvironmentSettingName.THANK_YOU_AT, "2026-12-23T18:00", "2026-12-23T18:00", "not set"),
        (EnvironmentSettingName.DISPATCH_EMAIL_MAX_AGE_SECONDS, "120", "120", "604800"),
        (EnvironmentSettingName.RECEIPT_EMAIL_MAX_AGE_SECONDS, "240", "240", "604800"),
        (EnvironmentSettingName.RECEIPT_MIN_DISPATCHED_PERCENT, "50", "50", "30"),
        (EnvironmentSettingName.PIN_RECOVERY_MINUTES, "30", "30", "60"),
        (EnvironmentSettingName.RECOVERY_EMAIL_COOLDOWN_SECONDS, "45", "45", "300"),
        (EnvironmentSettingName.RECOVERY_IP_MAX_REQUESTS, "5", "5", "10"),
    ],
)
def test_settings_cli_parity_for_every_runtime_field(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: EnvironmentSettingName,
    input_value: str,
    display_value: str,
    default_display: str,
) -> None:
    """Every web-editable field retains CLI set, show, and restore behavior."""
    database = InMemoryDatabasePlugin()
    database.driver.store.environment_settings = EnvironmentSettings(
        environment=AppEnv.TEST,
        active_draw_id="draw-cli-parity",
        reveal_date=date(2026, 12, 22),
    )
    monkeypatch.setattr("cli.build_database", lambda _settings: database)
    monkeypatch.setattr("cli.get_settings", lambda: AppSettings(app_env=AppEnv.TEST))

    assert main(["settings", "set", name.value, input_value]) == 0
    assert f"{name.value}=\t{display_value}" in capsys.readouterr().out
    assert main(["settings", "show"]) == 0
    assert f"{name.value}=\t{display_value}\tstored" in capsys.readouterr().out
    assert main(["settings", "del", name.value]) == 0
    assert f"{name.value}=\t{default_display}" in capsys.readouterr().out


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

    assert main(["settings", "set", "email_worker_poll_seconds", "120"]) == 0
    assert "email_worker_poll_seconds=\t120" in capsys.readouterr().out
    assert main(["settings", "show"]) == 0
    assert "email_worker_poll_seconds=\t120\tstored" in capsys.readouterr().out
    assert main(["settings", "del", "email_worker_poll_seconds"]) == 0
    assert "email_worker_poll_seconds=\t60" in capsys.readouterr().out
    assert any(
        "Runtime setting changed: name=email_worker_poll_seconds" in record.getMessage()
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
    assert main(["settings", "set", "email_worker_poll_seconds", "120"]) == 1
