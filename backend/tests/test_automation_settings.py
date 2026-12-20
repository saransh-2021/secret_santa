"""Tests for the automated lifecycle settings and schedule ledger."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.constants import (
    DEFAULT_EVENT_TIMEZONE,
    AppEnv,
    AutomationMilestone,
    AutomationStepStatus,
    EnvironmentSettingName,
)
from backend.database import ManifestOverwriteError
from backend.event import parse_local_schedule, reveal_unlock_at_utc
from backend.models.domain import AutomationStepRecord, EnvironmentSettings
from backend.services.environment_settings import (
    record_automation_step,
    save_runtime_environment_settings,
)
from backend.settings import AppSettings
from backend.tests.fakes import InMemoryDatabasePlugin, sample_manifest


def test_arrival_date_defaults_to_reveal_day_and_respects_date_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Arrival defaults to reveal day and must remain between shipping and reveal."""
    monkeypatch.chdir(str(tmp_path))
    settings = AppSettings(
        dispatch_date=date(2026, 12, 15),
        arrival_date=date(2026, 12, 19),
        reveal_date=date(2026, 12, 22),
    )

    assert settings.arrival_date == date(2026, 12, 19)
    assert settings.arrival_date_label == "Dec 19th"
    assert settings.target_arrival() == "Dec 19th"
    assert AppSettings(reveal_date=date(2026, 12, 22)).arrival_date == date(2026, 12, 22)

    with pytest.raises(ValidationError, match="arrival_date"):
        AppSettings(
            dispatch_date=date(2026, 12, 20),
            arrival_date=date(2026, 12, 19),
            reveal_date=date(2026, 12, 22),
        )


def test_local_schedule_uses_strict_iana_timezone_and_rejects_dst_gap() -> None:
    """Only canonical wall-clock values in a real IANA zone resolve to UTC."""
    assert parse_local_schedule("2026-12-10T18:00", "Asia/Kolkata") == datetime(
        2026, 12, 10, 12, 30, tzinfo=UTC
    )
    assert DEFAULT_EVENT_TIMEZONE == "UTC"

    for invalid in (
        "2026-12-10 18:00",
        "2026-12-10T18:00:00",
        "2026-12-10T18:00+05:30",
        "2026-2-01T08:00",
    ):
        with pytest.raises(ValueError, match="YYYY-MM-DDTHH:MM"):
            parse_local_schedule(invalid, "UTC")
    with pytest.raises(ValueError, match="timezone"):
        parse_local_schedule("2026-12-10T18:00", "Invalid/Timezone")
    with pytest.raises(ValueError, match="does not exist"):
        parse_local_schedule("2026-03-08T02:30", "America/New_York")


def test_reveal_unlock_uses_reveal_date_not_announcement_time() -> None:
    """Admin reveal unlock starts at local midnight on reveal_date."""
    settings = EnvironmentSettings(
        environment=AppEnv.TEST,
        event_timezone="Asia/Kolkata",
        reveal_date=date(2026, 12, 22),
        reveal_day_at="2026-12-21T18:00",
    )

    assert reveal_unlock_at_utc(settings) == datetime(2026, 12, 21, 18, 30, tzinfo=UTC)
    assert (
        reveal_unlock_at_utc(
            EnvironmentSettings(environment=AppEnv.TEST, event_timezone="Asia/Kolkata")
        )
        is None
    )


def test_schedule_validation_requires_chronology_and_automation_prerequisites() -> None:
    """Configured milestones advance in UTC and automation fails safely when incomplete."""
    valid = {
        "environment": AppEnv.TEST,
        "active_draw_id": "draw-1",
        "automation_enabled": True,
        "event_timezone": "Asia/Kolkata",
        "reveal_date": date(2026, 12, 22),
        "draw_at": "2026-12-10T18:00",
        "reveal_reminder_at": "2026-12-11T18:00",
        "direct_reveal_at": "2026-12-12T18:00",
        "dispatch_request_at": "2026-12-13T18:00",
        "dispatch_reminder_at": "2026-12-14T18:00",
        "receipt_request_at": "2026-12-15T18:00",
        "receipt_reminder_at": "2026-12-16T18:00",
        "reveal_day_at": "2026-12-21T18:00",
        "thank_you_at": "2026-12-23T18:00",
    }
    EnvironmentSettings.model_validate(valid)

    with pytest.raises(ValidationError, match="draw_at"):
        EnvironmentSettings.model_validate({**valid, "active_draw_id": None, "draw_at": None})
    with pytest.raises(ValidationError, match="reveal_date"):
        EnvironmentSettings.model_validate({**valid, "reveal_date": None})
    with pytest.raises(ValidationError, match="chronological"):
        EnvironmentSettings.model_validate({**valid, "direct_reveal_at": "2026-12-11T17:00"})
    with pytest.raises(ValidationError, match="reveal_day_at"):
        EnvironmentSettings.model_validate(
            {**valid, "reveal_day_at": "2026-12-23T18:00", "thank_you_at": "2026-12-24T18:00"}
        )


def test_reveal_date_rejects_an_ambiguous_local_midnight() -> None:
    """Reveal Day cannot silently select one side of a repeated local midnight."""
    with pytest.raises(ValidationError, match="ambiguous"):
        EnvironmentSettings(
            environment=AppEnv.TEST,
            event_timezone="America/Havana",
            reveal_date=date(2026, 11, 1),
        )


def test_environment_bootstrap_preserves_unset_raw_dates() -> None:
    """Derived display defaults never masquerade as explicitly stored event dates."""
    environment = EnvironmentSettings.from_app_settings(AppSettings(app_env=AppEnv.TEST))

    assert environment.dispatch_date is None
    assert environment.arrival_date is None
    assert environment.reveal_date is None


def test_manifest_uses_legacy_reveal_label_as_arrival_fallback() -> None:
    """Old draw details without arrival use the saved reveal label."""
    payload = sample_manifest().model_dump(mode="json")
    payload.pop("arrival_date_label", None)

    restored = type(sample_manifest()).model_validate(payload)

    assert restored.arrival_date_label == restored.reveal_date_label


async def test_settings_save_preserves_ledger_and_rearms_only_moved_future_step() -> None:
    """Editable saves retain completed ledger entries except the moved milestone."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST)
    completed = AutomationStepRecord(
        scheduled_for=datetime(2027, 12, 10, 18, 0, tzinfo=UTC),
        draw_id="draw-1",
        status=AutomationStepStatus.COMPLETED,
        executed_at=datetime(2027, 12, 10, 18, 1, tzinfo=UTC),
        queued_count=5,
    )
    other = completed.model_copy(
        update={"scheduled_for": datetime(2027, 12, 11, 18, 0, tzinfo=UTC)}
    )
    original = EnvironmentSettings(
        environment=AppEnv.TEST,
        active_draw_id="draw-1",
        draw_at="2027-12-10T18:00",
        reveal_reminder_at="2027-12-11T18:00",
        automation_state={
            AutomationMilestone.DRAW: completed,
            AutomationMilestone.REVEAL_REMINDER: other,
        },
    )
    await database.environment_settings.write_environment_settings(original)

    updated = await save_runtime_environment_settings(
        settings,
        database,
        changes={EnvironmentSettingName.DRAW_AT: "2027-12-10T19:00"},
        reset_names=(),
        expected_updated_at=original.updated_at,
    )

    assert AutomationMilestone.DRAW not in updated.automation_state
    assert updated.automation_state[AutomationMilestone.REVEAL_REMINDER] == other


@pytest.mark.parametrize("change_timezone", [True, False])
async def test_schedule_state_rearms_when_timezone_changes_or_schedule_resets(
    change_timezone: bool,
) -> None:
    """Changing the instant or clearing a schedule cannot retain a completed entry."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST)
    record = AutomationStepRecord(
        scheduled_for=datetime(2027, 12, 10, 18, tzinfo=UTC),
        draw_id="draw-1",
        status=AutomationStepStatus.COMPLETED,
    )
    original = EnvironmentSettings(
        environment=AppEnv.TEST,
        active_draw_id="draw-1",
        draw_at="2027-12-10T18:00",
        automation_state={AutomationMilestone.DRAW: record},
    )
    await database.environment_settings.write_environment_settings(original)

    updated = await save_runtime_environment_settings(
        settings,
        database,
        changes={EnvironmentSettingName.EVENT_TIMEZONE: "Asia/Kolkata"} if change_timezone else {},
        reset_names=() if change_timezone else (EnvironmentSettingName.DRAW_AT,),
        expected_updated_at=original.updated_at,
    )

    assert AutomationMilestone.DRAW not in updated.automation_state


async def test_automation_step_write_uses_cas_and_preserves_unrelated_state() -> None:
    """Ledger writes reject stale versions and update only one milestone."""
    database = InMemoryDatabasePlugin()
    settings = AppSettings(app_env=AppEnv.TEST)
    original = EnvironmentSettings(
        environment=AppEnv.TEST,
        event_name="Winter Exchange",
        active_draw_id="draw-1",
    )
    await database.environment_settings.write_environment_settings(original)
    record = AutomationStepRecord(
        scheduled_for=datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
        draw_id="draw-1",
        status=AutomationStepStatus.ENQUEUING,
        started_at=datetime.now(UTC),
    )

    updated = await record_automation_step(
        settings,
        database,
        milestone=AutomationMilestone.DRAW,
        record=record,
        expected_updated_at=original.updated_at,
    )

    assert updated.automation_state == {AutomationMilestone.DRAW: record}
    assert updated.event_name == "Winter Exchange"
    assert settings.automation_state == {AutomationMilestone.DRAW: record}

    with pytest.raises(ManifestOverwriteError):
        await record_automation_step(
            settings,
            database,
            milestone=AutomationMilestone.DRAW,
            record=record.model_copy(update={"detail": "stale"}),
            expected_updated_at=original.updated_at - timedelta(microseconds=1),
        )
