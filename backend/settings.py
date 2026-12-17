"""Typed, fail-closed environment configuration for TEST and LIVE modes."""

from __future__ import annotations

import base64
import binascii
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache

from pydantic import Field, HttpUrl, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.constants import (
    ADMIN_SESSION_MAX_AGE_SECONDS,
    API_PREFIX,
    DEFAULT_ADMIN_SECRET_PATH,
    DEFAULT_ADMIN_SESSION_IDLE_SECONDS,
    DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS,
    DEFAULT_DISPATCH_MONTH_DAY,
    DEFAULT_EVENT_BUDGET,
    DEFAULT_EVENT_CURRENCY,
    DEFAULT_EVENT_NAME,
    DEFAULT_MONGODB_DATABASE,
    DEFAULT_PIN_RECOVERY_MINUTES,
    DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    DEFAULT_RECOVERY_IP_MAX_REQUESTS,
    DEFAULT_REVEAL_MONTH_DAY,
    FORBIDDEN_ADMIN_PATHS,
    GITHUB_API_BASE_URL,
    MAX_PIN_RECOVERY_MINUTES,
    MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    MAX_RECOVERY_REQUESTS_PER_CLIENT,
    MIN_ADMIN_PIN_LENGTH,
    MIN_MFA_SECRET_BASE32_LENGTH,
    MIN_SECRET_LENGTH,
    MIN_WEBHOOK_SECRET_LENGTH,
    RENDER_EXTERNAL_URL_ENV,
    SELF_PING_INTERVAL_SECONDS,
    SHA256_HEX_LENGTH,
    STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
    TEST_PORTAL_BASE_URL,
    AppEnv,
    DatabasePluginName,
    OutlookMode,
    StorageBackend,
)
from backend.event import arrival_label, budget_label, event_date_label
from backend.models.domain import DrawManifest
from backend.security.sanitize import validate_https_webhook_url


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

    # Pluggable primary storage backend & optional Redis transaction buffer
    storage_backend: StorageBackend = Field(default=StorageBackend.GIST)
    database_plugin: DatabasePluginName | None = Field(default=None)
    database_url: SecretStr = Field(default=SecretStr(""))
    mongodb_uri: SecretStr = Field(default=SecretStr(""))
    mongodb_database: str = Field(default=DEFAULT_MONGODB_DATABASE)
    redis_url: SecretStr = Field(default=SecretStr(""))
    storage_flush_interval_seconds: float = Field(
        default=STORAGE_BATCH_FLUSH_INTERVAL_SECONDS,
        gt=0.0,
    )

    # GitHub Gist configuration (TEST uses GITHUB_GIST_ID_TEST; LIVE uses GITHUB_GIST_ID_LIVE)
    github_api_base_url: str = Field(default=GITHUB_API_BASE_URL)
    github_token: SecretStr = Field(default=SecretStr(""))
    github_gist_id_test: str = Field(default="")
    github_gist_id_live: str = Field(default="")

    # Cryptographic master key for organizer unrevealed fallback & PIN vault decryption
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
    admin_session_idle_seconds: int = Field(
        default=DEFAULT_ADMIN_SESSION_IDLE_SECONDS, gt=0, le=ADMIN_SESSION_MAX_AGE_SECONDS
    )
    reveal_day_pairings_enabled: bool = Field(default=False)
    pairing_swaps_enabled: bool = Field(default=False)
    trust_proxy_headers: bool = Field(default=False)

    # Event metadata, portal link & Render keep-alive self-ping
    event_name: str = Field(default=DEFAULT_EVENT_NAME, pattern=r"\S")
    event_budget: Decimal = Field(default=Decimal(DEFAULT_EVENT_BUDGET), gt=0, max_digits=12)
    event_currency: str = Field(default=DEFAULT_EVENT_CURRENCY)
    dispatch_date: date | None = None
    reveal_date: date | None = None
    event_title: str = ""
    budget_label: str = ""
    dispatch_date_label: str = ""
    dispatch_email_max_age_seconds: int = Field(
        default=DEFAULT_DISPATCH_EMAIL_MAX_AGE_SECONDS, gt=0
    )
    reveal_date_label: str = ""
    pin_recovery_minutes: int = Field(
        default=DEFAULT_PIN_RECOVERY_MINUTES, gt=0, le=MAX_PIN_RECOVERY_MINUTES
    )
    recovery_email_cooldown_seconds: int = Field(
        default=DEFAULT_RECOVERY_EMAIL_COOLDOWN_SECONDS,
        gt=0,
        le=MAX_RECOVERY_EMAIL_COOLDOWN_SECONDS,
    )
    recovery_ip_max_requests: int = Field(
        default=DEFAULT_RECOVERY_IP_MAX_REQUESTS, gt=0, le=MAX_RECOVERY_REQUESTS_PER_CLIENT
    )
    portal_base_url: str = ""
    app_url: str = Field(default="")
    self_ping_interval_seconds: float = Field(
        default=SELF_PING_INTERVAL_SECONDS,
        gt=0.0,
    )

    # Optional Google Apps Script HTTPS mail relay (port 443)
    google_script_webhook_url: str = Field(default="")
    google_script_secret: SecretStr = Field(default=SecretStr(""))

    # Optional deterministic seed (strictly TEST only)
    deterministic_seed: int | None = Field(default=None)

    # Local CLI Desktop Outlook settings (never used on Render)
    outlook_mode: OutlookMode = Field(default=OutlookMode.NONE)
    outlook_recovery_enabled: bool = False
    test_safe_recipient_override: str = Field(default="")

    @model_validator(mode="after")
    def validate_outlook_queue(self) -> AppSettings:
        """The portal and local sender need the same persistent database."""
        if self.outlook_recovery_enabled:
            url = self.database_url.get_secret_value().strip()
            if not url or ":memory:" in url or url.endswith("://"):
                raise ValueError("Outlook recovery requires a persistent DATABASE_URL.")
        return self

    @field_validator("dispatch_date", "reveal_date", mode="before")
    @classmethod
    def parse_event_date(cls, value: object) -> date | None:
        """Accept dates or ISO calendar strings, not timestamps."""
        if value is None or type(value) is date:
            return value
        if isinstance(value, str):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        raise ValueError("Event dates must use YYYY-MM-DD.")

    @model_validator(mode="after")
    def resolve_event(self) -> AppSettings:
        """Prefer typed settings; keep legacy labels for existing installations."""
        supplied = self.model_fields_set.copy()
        year = (self.reveal_date or self.dispatch_date or datetime.now(UTC).date()).year
        self.dispatch_date = self.dispatch_date or date(year, *DEFAULT_DISPATCH_MONTH_DAY)
        self.reveal_date = self.reveal_date or date(year, *DEFAULT_REVEAL_MONTH_DAY)
        if self.dispatch_date > self.reveal_date:
            raise ValueError("DISPATCH_DATE must be on or before REVEAL_DATE.")
        self.event_currency = self.event_currency.strip().upper()
        if not self.event_title or supplied.intersection({"event_name", "reveal_date"}):
            self.event_title = f"{self.event_name.strip()} {year}"
        if not self.budget_label or supplied.intersection({"event_budget", "event_currency"}):
            self.budget_label = budget_label(self.event_budget, self.event_currency)
        if not self.dispatch_date_label or "dispatch_date" in supplied:
            self.dispatch_date_label = event_date_label(self.dispatch_date)
        if not self.reveal_date_label or "reveal_date" in supplied:
            self.reveal_date_label = event_date_label(self.reveal_date)
        return self

    def for_draw(self, manifest: DrawManifest | None) -> AppSettings:
        """Use the event saved with a draw, retaining the current deployment settings."""
        if manifest is None:
            return self
        return self.model_copy(
            update={
                "event_title": manifest.event_title,
                "budget_label": manifest.budget_label,
                "dispatch_date_label": manifest.dispatch_date_label,
                "reveal_date_label": manifest.reveal_date_label,
            }
        )

    @model_validator(mode="after")
    def resolve_portal_url(self) -> AppSettings:
        """Keep the public email origin independent from the optional self-ping URL."""
        base = self.portal_base_url.strip() or os.environ.get(RENDER_EXTERNAL_URL_ENV, "").strip()
        if not base and self.is_test:
            base = TEST_PORTAL_BASE_URL
        self.portal_base_url = base
        if base:
            self.portal_base_url = self.email_portal_base()
        return self

    def email_portal_base(self) -> str:
        """Require a public HTTPS origin for live participant links."""
        try:
            base = HttpUrl(self.portal_base_url)
        except ValidationError:
            raise ValueError("A valid portal base URL is required for participant links.") from None
        if (
            base.username is not None
            or base.password is not None
            or base.query is not None
            or base.fragment is not None
            or (self.is_live and base.scheme != "https")
        ):
            raise ValueError("Invalid portal base URL for participant links.")
        return str(base).rstrip("/")

    @property
    def pin_recovery_seconds(self) -> float:
        """Use the same duration for redemption and the participant notice."""
        return timedelta(minutes=self.pin_recovery_minutes).total_seconds()

    def target_arrival(self, override: str | None = None) -> str:
        """Default the delivery deadline to reveal day, not the shipping deadline."""
        cleaned = (override or "").strip()
        if not cleaned:
            return self.reveal_date_label
        assert self.reveal_date is not None
        return arrival_label(cleaned, year=self.reveal_date.year)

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
        if (
            lowered in FORBIDDEN_ADMIN_PATHS
            or lowered == API_PREFIX
            or lowered.startswith(("/admin/", API_PREFIX + "/"))
        ):
            msg = "ADMIN_SECRET_PATH cannot use reserved or predictable paths."
            raise ValueError(msg)
        return cleaned

    @field_validator("google_script_webhook_url")
    @classmethod
    def validate_webhook_url_syntax(cls, value: str) -> str:
        """Validate optional Google Apps Script webhook URL against SSRF in all environments."""
        cleaned = value.strip()
        if not cleaned:
            return ""
        return validate_https_webhook_url(cleaned)

    def _validate_live_storage_and_webhook(self) -> None:
        """Validate primary storage backend and optional HTTPS webhook in LIVE mode."""
        if self.storage_backend == StorageBackend.GIST:
            if not self.github_token.get_secret_value().strip():
                msg = "GITHUB_TOKEN is required in LIVE mode when STORAGE_BACKEND=gist."
                raise ValueError(msg)
            if not self.github_gist_id_live.strip():
                msg = "GITHUB_GIST_ID_LIVE is required in LIVE mode when STORAGE_BACKEND=gist."
                raise ValueError(msg)
        elif self.storage_backend == StorageBackend.SQL:
            if not self.database_url.get_secret_value().strip():
                msg = "DATABASE_URL is required in LIVE mode when STORAGE_BACKEND=sql."
                raise ValueError(msg)
        elif self.storage_backend == StorageBackend.MONGODB:
            if not self.mongodb_uri.get_secret_value().strip():
                msg = "MONGODB_URI is required in LIVE mode when STORAGE_BACKEND=mongodb."
                raise ValueError(msg)
            if not self.mongodb_database.strip():
                msg = "MONGODB_DATABASE is required in LIVE mode when STORAGE_BACKEND=mongodb."
                raise ValueError(msg)

        if self.google_script_webhook_url and (
            len(self.google_script_secret.get_secret_value().strip()) < MIN_WEBHOOK_SECRET_LENGTH
        ):
            msg = (
                f"GOOGLE_SCRIPT_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} "
                "characters when GOOGLE_SCRIPT_WEBHOOK_URL is configured in LIVE mode."
            )
            raise ValueError(msg)

    @model_validator(mode="after")
    def validate_live_mode_invariants(self) -> AppSettings:
        """Enforce strict fail-closed security invariants when running in LIVE mode."""
        if self.app_env == AppEnv.LIVE:
            if self.deterministic_seed is not None:
                msg = "deterministic_seed is strictly forbidden in LIVE mode."
                raise ValueError(msg)
            self._validate_live_storage_and_webhook()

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
            if len(mfa_val) < MIN_MFA_SECRET_BASE32_LENGTH:
                msg = (
                    "ADMIN_MFA_SECRET must be a valid >=128-bit Base32 secret "
                    f"(at least {MIN_MFA_SECRET_BASE32_LENGTH} characters)."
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
