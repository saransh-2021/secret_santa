"""Explicit-only settings for one disposable local demo session."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pyotp
from pydantic import SecretStr
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from backend.constants import AppEnv, OutlookMode
from backend.security.crypto import generate_base62_pin
from backend.settings import AppSettings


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
    if not 1 <= port <= 65535:
        raise ValueError("Demo port must be between 1 and 65535.")
    today = datetime.now(UTC).date()
    return DemoSettings(
        app_env=AppEnv.TEST,
        database_plugin=None,
        database_url=SecretStr(""),
        redis_url=SecretStr(""),
        master_encryption_key=SecretStr(secrets.token_urlsafe(48)),
        admin_secret_path=f"/demo-organizer/{secrets.token_urlsafe(16)}",
        admin_pin=SecretStr(generate_base62_pin()),
        admin_pin_hash=SecretStr(""),
        admin_mfa_secret=SecretStr(pyotp.random_base32()),
        admin_session_secret=SecretStr(secrets.token_urlsafe(48)),
        reveal_day_pairings_enabled=False,
        pairing_swaps_enabled=False,
        trust_proxy_headers=False,
        event_name="Secret Santa Demo",
        dispatch_date=today + timedelta(days=7),
        reveal_date=today + timedelta(days=14),
        portal_base_url=f"http://127.0.0.1:{port}",
        app_url="",
        google_script_webhook_url="",
        google_script_secret=SecretStr(""),
        deterministic_seed=None,
        outlook_mode=OutlookMode.NONE,
        outlook_recovery_enabled=False,
        test_safe_recipient_override="",
    )
