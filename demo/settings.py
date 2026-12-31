"""Explicit-only settings for one disposable local demo session."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pyotp
from pydantic import SecretStr
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from backend.constants import AppEnv, OutlookMode
from backend.database import registry as _database_registry
from backend.models.domain import EnvironmentSettings
from backend.security.crypto import generate_base62_pin
from backend.settings import AppSettings
from demo.constants import LOOPBACK_HOST, MAX_PORT, MIN_PORT


class DemoSettings(AppSettings):
    """Ignore ambient configuration and accept only values supplied by the launcher."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Use explicit constructor values as the only settings source."""
        del cls, settings_cls, env_settings, dotenv_settings, file_secret_settings
        return (init_settings,)

    @property
    def effective_self_ping_base_url(self) -> str:
        """Return only the explicit demo app URL, never ambient Render configuration."""
        return self.app_url.strip()


def build_demo_settings(*, port: int) -> DemoSettings:
    """Create fresh loopback-only settings for one demo process."""
    if not MIN_PORT <= port <= MAX_PORT:
        raise ValueError(f"Demo port must be between {MIN_PORT} and {MAX_PORT}.")
    today = datetime.now(UTC).date()
    runtime_defaults = EnvironmentSettings.defaults(AppEnv.TEST)
    return DemoSettings(
        _env_file=None,
        app_env=AppEnv.TEST,
        database_plugin=None,
        database_url=SecretStr(""),
        master_encryption_key=SecretStr(secrets.token_urlsafe(48)),
        admin_secret_path=f"/demo-organizer/{secrets.token_urlsafe(16)}",
        admin_pin=SecretStr(generate_base62_pin()),
        admin_pin_hash=SecretStr(""),
        admin_mfa_secret=SecretStr(pyotp.random_base32()),
        admin_session_secret=SecretStr(secrets.token_urlsafe(48)),
        email_worker_poll_seconds=runtime_defaults.email_worker_poll_seconds,
        trust_proxy_headers=False,
        event_name="Secret Santa Demo",
        event_budget=runtime_defaults.event_budget,
        event_currency=runtime_defaults.event_currency,
        dispatch_date=today + timedelta(days=7),
        reveal_date=today + timedelta(days=14),
        dispatch_email_max_age_seconds=runtime_defaults.dispatch_email_max_age_seconds,
        receipt_email_max_age_seconds=runtime_defaults.receipt_email_max_age_seconds,
        receipt_min_dispatched_percent=runtime_defaults.receipt_min_dispatched_percent,
        pin_recovery_minutes=runtime_defaults.pin_recovery_minutes,
        recovery_email_cooldown_seconds=runtime_defaults.recovery_email_cooldown_seconds,
        recovery_ip_max_requests=runtime_defaults.recovery_ip_max_requests,
        event_title="",
        budget_label="",
        dispatch_date_label="",
        reveal_date_label="",
        portal_base_url=f"http://{LOOPBACK_HOST}:{port}",
        app_url="",
        google_script_webhook_url="",
        google_script_secret=SecretStr(""),
        deterministic_seed=None,
        outlook_mode=OutlookMode.NONE,
        test_safe_recipient_override="",
    )
