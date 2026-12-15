"""Typed, fail-closed environment configuration for TEST and LIVE modes."""

from __future__ import annotations

import base64
import binascii
import os
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.constants import (
    DEFAULT_ADMIN_SECRET_PATH,
    DEFAULT_BUDGET_LABEL,
    DEFAULT_DISPATCH_DATE,
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_EVENT_TITLE,
    DEFAULT_PORTAL_BASE_URL,
    DEFAULT_REVEAL_DATE,
    FORBIDDEN_ADMIN_PATHS,
    GIST_BATCH_FLUSH_INTERVAL_SECONDS,
    GITHUB_API_BASE_URL,
    MIN_ADMIN_PIN_LENGTH,
    MIN_SECRET_LENGTH,
    RENDER_EXTERNAL_URL_ENV,
    SELF_PING_INTERVAL_SECONDS,
    SHA256_HEX_LENGTH,
    AppEnv,
    OutlookMode,
)


class AppSettings(BaseSettings):
    """Centralized typed application settings loaded from environment or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        case_sensitive=False,
        extra="ignore",
    )

    app_env: AppEnv = Field(default=AppEnv.TEST)

    # GitHub Gist configuration (TEST uses GITHUB_GIST_ID_TEST; LIVE uses GITHUB_GIST_ID_LIVE)
    github_api_base_url: str = Field(default=GITHUB_API_BASE_URL)
    github_token: SecretStr = Field(default=SecretStr(""))
    github_gist_id_test: str = Field(default="")
    github_gist_id_live: str = Field(default="")
    gist_flush_interval_seconds: float = Field(
        default=GIST_BATCH_FLUSH_INTERVAL_SECONDS,
        gt=0.0,
    )

    # Cryptographic master key for organizer unrevealed fallback decryption
    master_encryption_key: SecretStr = Field(
        default=SecretStr("test-only-master-encryption-key-placeholder-32b")
    )

    # Stealth Admin Portal configuration
    admin_secret_path: str = Field(default=DEFAULT_ADMIN_SECRET_PATH)
    admin_pin: SecretStr = Field(default=SecretStr(""))
    admin_pin_hash: SecretStr = Field(default=SecretStr(""))
    admin_mfa_secret: SecretStr = Field(default=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"))
    admin_session_secret: SecretStr = Field(
        default=SecretStr("test-only-admin-session-secret-placeholder-32b")
    )
    reveal_day_pairings_enabled: bool = Field(default=False)

    # Event metadata, portal link & Render keep-alive self-ping
    event_title: str = Field(default=DEFAULT_EVENT_TITLE)
    budget_label: str = Field(default=DEFAULT_BUDGET_LABEL)
    dispatch_date_label: str = Field(default=DEFAULT_DISPATCH_DATE)
    dispatch_email_max_age_seconds: int = Field(
        default=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS, gt=0
    )
    reveal_date_label: str = Field(default=DEFAULT_REVEAL_DATE)
    portal_base_url: str = Field(default=DEFAULT_PORTAL_BASE_URL)
    app_url: str = Field(default="")
    self_ping_interval_seconds: float = Field(
        default=SELF_PING_INTERVAL_SECONDS,
        gt=0.0,
    )

    # Optional deterministic seed (strictly TEST only)
    deterministic_seed: int | None = Field(default=None)

    # Local CLI Desktop Outlook settings (never used on Render)
    outlook_mode: OutlookMode = Field(default=OutlookMode.NONE)
    test_safe_recipient_override: str = Field(default="")

    @field_validator("admin_secret_path")
    @classmethod
    def validate_admin_secret_path(cls, value: str) -> str:
        """Ensure the stealth admin path starts with '/' and is not a standard/obvious route."""
        cleaned = value.strip()
        if not cleaned.startswith("/"):
            msg = "ADMIN_SECRET_PATH must start with '/'."
            raise ValueError(msg)
        if len(cleaned) > 1:
            cleaned = cleaned.rstrip("/")
        lowered = cleaned.lower()
        if lowered in FORBIDDEN_ADMIN_PATHS or lowered.startswith("/admin/"):
            msg = "ADMIN_SECRET_PATH cannot use reserved or predictable paths."
            raise ValueError(msg)
        return cleaned

    @model_validator(mode="after")
    def validate_live_mode_invariants(self) -> AppSettings:
        """Enforce strict fail-closed security invariants when running in LIVE mode."""
        if self.app_env == AppEnv.LIVE:
            if self.deterministic_seed is not None:
                msg = "deterministic_seed is strictly forbidden in LIVE mode."
                raise ValueError(msg)
            if not self.github_token.get_secret_value().strip():
                msg = "GITHUB_TOKEN is required in LIVE mode."
                raise ValueError(msg)
            if not self.github_gist_id_live.strip():
                msg = "GITHUB_GIST_ID_LIVE is required in LIVE mode."
                raise ValueError(msg)

            master_val = self.master_encryption_key.get_secret_value()
            if len(master_val) < MIN_SECRET_LENGTH or master_val.startswith("test-only-"):
                msg = (
                    f"MASTER_ENCRYPTION_KEY must be a non-default secret of at least "
                    f"{MIN_SECRET_LENGTH} characters in LIVE mode."
                )
                raise ValueError(msg)

            session_val = self.admin_session_secret.get_secret_value()
            if len(session_val) < MIN_SECRET_LENGTH or session_val.startswith("test-only-"):
                msg = (
                    f"ADMIN_SESSION_SECRET must be a non-default secret of at least "
                    f"{MIN_SECRET_LENGTH} characters in LIVE mode."
                )
                raise ValueError(msg)

            pin_val = self.admin_pin.get_secret_value().strip()
            pin_hash_val = self.admin_pin_hash.get_secret_value().strip()
            has_valid_pin = len(pin_val) >= MIN_ADMIN_PIN_LENGTH
            has_valid_hash = len(pin_hash_val) == SHA256_HEX_LENGTH and all(
                ch in "0123456789abcdefABCDEF" for ch in pin_hash_val
            )
            if not (has_valid_pin or has_valid_hash):
                msg = (
                    f"Either ADMIN_PIN (min {MIN_ADMIN_PIN_LENGTH} chars) or a valid 64-hex "
                    "ADMIN_PIN_HASH must be configured in LIVE mode."
                )
                raise ValueError(msg)

            mfa_val = self.admin_mfa_secret.get_secret_value().strip().replace(" ", "")
            if len(mfa_val) < 26:
                msg = (
                    "ADMIN_MFA_SECRET must be a valid >=128-bit Base32 secret "
                    "(at least 26 characters)."
                )
                raise ValueError(msg)
            try:
                padding = "=" * ((8 - len(mfa_val) % 8) % 8)
                base64.b32decode(mfa_val + padding, casefold=True)
            except binascii.Error as exc:
                msg = "ADMIN_MFA_SECRET is not valid Base32."
                raise ValueError(msg) from exc

        return self

    @property
    def is_live(self) -> bool:
        """Return True when operating in LIVE production mode."""
        return self.app_env == AppEnv.LIVE

    @property
    def is_test(self) -> bool:
        """Return True when operating in TEST sandbox mode."""
        return self.app_env == AppEnv.TEST

    @property
    def active_gist_id(self) -> str:
        """Return the active GitHub Gist ID for the configured environment."""
        return self.github_gist_id_live if self.is_live else self.github_gist_id_test

    @property
    def effective_self_ping_base_url(self) -> str:
        """Return explicit APP_URL if set, falling back to Render's RENDER_EXTERNAL_URL."""
        explicit = self.app_url.strip()
        if explicit:
            return explicit
        return os.environ.get(RENDER_EXTERNAL_URL_ENV, "").strip()


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return cached application settings instance."""
    return AppSettings()
