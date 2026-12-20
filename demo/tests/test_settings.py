"""Contract tests for explicit-only local demo settings."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.constants import (
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_EMAIL_WORKER_POLL_SECONDS,
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_PIN_RECOVERY_MINUTES,
    DEFAULT_RECEIPT_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_RECEIPT_MIN_DISPATCHED_PERCENT,
    DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    DEFAULT_RECOVERY_IP_MAX_REQUESTS,
    AppEnv,
)
from demo.settings import build_demo_settings


def test_demo_settings_ignore_environment_and_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Hostile ambient settings cannot switch the demo away from local in-memory mode."""
    hostile_values = {
        "REVEAL_DAY_PAIRINGS_ENABLED": "false",
        "PAIRING_SWAPS_ENABLED": "false",
        "EMAIL_WORKER_POLL_SECONDS": "1",
        "EVENT_NAME": "Hostile event",
        "EVENT_BUDGET": "999999.99",
        "EVENT_CURRENCY": "USD",
        "DISPATCH_DATE": "2099-01-10",
        "REVEAL_DATE": "2099-01-20",
        "DISPATCH_EMAIL_MAX_AGE_SECONDS": "1",
        "RECEIPT_EMAIL_MAX_AGE_SECONDS": "2",
        "RECEIPT_MIN_DISPATCHED_PERCENT": "99",
        "PIN_RECOVERY_MINUTES": "1",
        "RECOVERY_EMAIL_COOLDOWN_SECONDS": "1",
        "RECOVERY_IP_MAX_REQUESTS": "1",
        "EVENT_TITLE": "Hostile title",
        "BUDGET_LABEL": "Hostile budget",
        "DISPATCH_DATE_LABEL": "Hostile dispatch date",
        "REVEAL_DATE_LABEL": "Hostile reveal date",
        "DATABASE_PLUGIN": "postgres",
        "DATABASE_URL": "postgresql://external.invalid/demo",
        "GOOGLE_SCRIPT_WEBHOOK_URL": "https://external.invalid/hook",
        "DETERMINISTIC_SEED": "7",
        "RENDER_EXTERNAL_URL": "https://external.invalid",
        "REDIS_URL": "redis://external.invalid/demo",
    }
    (tmp_path / ".env").write_text(
        "".join(f"{name}={value}\n" for name, value in hostile_values.items()),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for name, value in hostile_values.items():
        monkeypatch.setenv(name, value)

    settings = build_demo_settings(port=54321)

    assert settings.app_env is AppEnv.TEST
    assert settings.database_plugin is None
    assert settings.database_url.get_secret_value() == ""
    assert not hasattr(settings, "redis_url")
    assert settings.google_script_webhook_url == ""
    assert settings.reveal_day_pairings_enabled is True
    assert settings.pairing_swaps_enabled is True
    assert settings.email_worker_poll_seconds == DEFAULT_EMAIL_WORKER_POLL_SECONDS
    assert settings.event_name == "Secret Santa Demo"
    assert settings.event_budget == DEFAULT_EVENT_BUDGET
    assert settings.event_currency == DEFAULT_EVENT_CURRENCY
    assert settings.dispatch_email_max_age_seconds == DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS
    assert settings.receipt_email_max_age_seconds == DEFAULT_RECEIPT_EMAIL_MAX_AGE_SECONDS
    assert settings.receipt_min_dispatched_percent == DEFAULT_RECEIPT_MIN_DISPATCHED_PERCENT
    assert settings.pin_recovery_minutes == DEFAULT_PIN_RECOVERY_MINUTES
    assert settings.recovery_email_cooldown_seconds == DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS
    assert settings.recovery_ip_max_requests == DEFAULT_RECOVERY_IP_MAX_REQUESTS
    assert settings.event_title == f"Secret Santa Demo {settings.reveal_date.year}"
    assert settings.budget_label != "Hostile budget"
    assert settings.dispatch_date_label != "Hostile dispatch date"
    assert settings.reveal_date_label != "Hostile reveal date"
    assert settings.email_worker_plugin is None
    assert settings.deterministic_seed is None
    assert settings.portal_base_url == "http://127.0.0.1:54321"
    assert settings.app_url == ""
    assert settings.effective_self_ping_base_url == ""


def test_demo_sessions_get_fresh_authentication_material() -> None:
    """Every session rotates the secrets and organizer route that authorize writes."""
    first = build_demo_settings(port=54321)
    second = build_demo_settings(port=54321)

    assert first.model_fields_set
    assert first.admin_secret_path != second.admin_secret_path
    assert first.admin_pin != second.admin_pin
    assert first.admin_mfa_secret != second.admin_mfa_secret
    assert first.master_encryption_key != second.master_encryption_key
    assert first.admin_session_secret != second.admin_session_secret


def test_demo_settings_add_no_app_settings_fields() -> None:
    """The demo remains a subclass rather than a second production settings schema."""
    from backend.settings import AppSettings
    from demo.settings import DemoSettings

    assert set(DemoSettings.model_fields) == set(AppSettings.model_fields)
