"""Contract tests for explicit-only local demo settings."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.constants import AppEnv
from demo.settings import build_demo_settings


def test_demo_settings_ignore_environment_and_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Hostile ambient settings cannot switch the demo away from local in-memory mode."""
    (tmp_path / ".env").write_text(
        "DATABASE_PLUGIN=postgres\nDATABASE_URL=postgresql://external.invalid/demo\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_PLUGIN", "mongodb")
    monkeypatch.setenv("DATABASE_URL", "mongodb://external.invalid/demo")
    monkeypatch.setenv("REDIS_URL", "redis://external.invalid/demo")
    monkeypatch.setenv("GOOGLE_SCRIPT_WEBHOOK_URL", "https://external.invalid/hook")
    monkeypatch.setenv("DETERMINISTIC_SEED", "7")
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://external.invalid")

    settings = build_demo_settings(port=54321)

    assert settings.app_env is AppEnv.TEST
    assert settings.database_plugin is None
    assert settings.database_url.get_secret_value() == ""
    assert settings.redis_url.get_secret_value() == ""
    assert settings.google_script_webhook_url == ""
    assert settings.reveal_day_pairings_enabled is True
    assert settings.pairing_swaps_enabled is True
    assert settings.outlook_recovery_enabled is True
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
