"""Typed, fail-closed environment configuration for TEST and LIVE modes."""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Self, cast

from dotenv import dotenv_values
from pydantic import (
    Field,
    HttpUrl,
    PrivateAttr,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.constants import (
    ADMIN_SESSION_MAX_AGE_SECONDS,
    API_PREFIX,
    DATABASE_PLUGIN_CHOICES,
    DEFAULT_ADMIN_SECRET_PATH,
    DEFAULT_ADMIN_SESSION_IDLE_SECONDS,
    DEFAULT_ADMIN_USERNAME,
    DEFAULT_DISPATCH_MONTH_DAY,
    DEFAULT_EMAIL_QUEUE_RETENTION_HOURS,
    DEFAULT_REVEAL_MONTH_DAY,
    DEFAULT_SMTP_PORT,
    FORBIDDEN_ADMIN_PATHS,
    MAX_EMAIL_QUEUE_RETENTION_HOURS,
    MIN_ADMIN_PIN_LENGTH,
    MIN_EMAIL_QUEUE_RETENTION_HOURS,
    MIN_MFA_SECRET_BASE32_LENGTH,
    MIN_SECRET_LENGTH,
    MIN_WEBHOOK_SECRET_LENGTH,
    RENDER_EXTERNAL_URL_ENV,
    SELF_PING_INTERVAL_SECONDS,
    SHA256_HEX_LENGTH,
    TEST_PORTAL_BASE_URL,
    AppEnv,
    AutomationMilestone,
    DatabasePluginName,
    EmailWorkerPlugin,
    EnvironmentSettingName,
    OutlookMode,
)
from backend.event import arrival_label, budget_label, event_date_label
from backend.models.domain import AutomationStepRecord, DrawManifest, EnvironmentSettings
from backend.security.organizer_credentials import normalize_organizer_username
from backend.security.sanitize import (
    validate_and_normalize_email,
    validate_https_webhook_url,
    validate_smtp_settings,
)

_MISSING = object()


def _resolve_setting_value(
    field_name: str,
    env_name: str,
    explicit_values: Mapping[str, object],
    env_map: Mapping[str, str],
    dotenv_values: Mapping[str, str | None],
) -> object:
    """Resolve one setting using explicit, process, then dotenv precedence."""
    if field_name in explicit_values:
        return explicit_values[field_name]
    env_value = env_map.get(env_name)
    if env_value is not None and env_value != "":
        return env_value
    dotenv_value = dotenv_values.get(env_name)
    if dotenv_value:
        return dotenv_value
    return _MISSING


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

    # The one primary database plugin (no default: deploys fail closed)
    database_plugin: DatabasePluginName | None = Field(default=None)
    database_url: SecretStr = Field(default=SecretStr(""))

    # Cryptographic master key for organizer unrevealed fallback & PIN vault decryption
    master_encryption_key: SecretStr = Field(
        default=SecretStr("test-only-master-encryption-key-placeholder-32b")
    )

    # Stealth Admin Portal configuration
    admin_secret_path: str = Field(default=DEFAULT_ADMIN_SECRET_PATH)
    admin_username: str = Field(default=DEFAULT_ADMIN_USERNAME)
    admin_pin: SecretStr = Field(default=SecretStr(""))
    admin_pin_hash: SecretStr = Field(default=SecretStr(""))
    admin_mfa_secret: SecretStr = Field(default=SecretStr("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"))
    admin_session_secret: SecretStr = Field(
        default=SecretStr("test-only-admin-session-secret-placeholder-32b")
    )
    admin_session_idle_seconds: int = Field(
        default=DEFAULT_ADMIN_SESSION_IDLE_SECONDS, gt=0, le=ADMIN_SESSION_MAX_AGE_SECONDS
    )
    trust_proxy_headers: bool = Field(default=False)

    # Portal address & Render keep-alive self-ping
    portal_base_url: str = ""
    app_url: str = Field(default="")
    self_ping_interval_seconds: float = Field(
        default=SELF_PING_INTERVAL_SECONDS,
        gt=0.0,
    )

    # Optional Apps Script queue consumer identity and shared credential.
    google_script_webhook_url: str = Field(default="")
    google_script_secret: SecretStr = Field(default=SecretStr(""))

    # Direct SMTP credentials remain deployment-local and never move to the database.
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=DEFAULT_SMTP_PORT, ge=1, le=65535)
    smtp_sender_email: str = Field(default="")
    smtp_app_password: SecretStr = Field(default=SecretStr(""))
    email_queue_retention_hours: int = Field(
        default=DEFAULT_EMAIL_QUEUE_RETENTION_HOURS,
        ge=MIN_EMAIL_QUEUE_RETENTION_HOURS,
        le=MAX_EMAIL_QUEUE_RETENTION_HOURS,
    )

    # Optional deterministic seed (strictly TEST only)
    deterministic_seed: int | None = Field(default=None)

    # Local CLI Desktop Outlook settings (never used on Render)
    outlook_mode: OutlookMode = Field(default=OutlookMode.NONE)
    test_safe_recipient_override: str = Field(default="")

    _runtime_environment: EnvironmentSettings = PrivateAttr()
    _event_title_override: str = PrivateAttr(default="")
    _budget_label_override: str = PrivateAttr(default="")
    _dispatch_date_label_override: str = PrivateAttr(default="")
    _arrival_date_label_override: str = PrivateAttr(default="")
    _reveal_date_label_override: str = PrivateAttr(default="")

    def __init__(self, **values: object) -> None:
        """Load bootstrap settings, keeping runtime values in a typed private row."""
        env_file_value = values.pop("_env_file", self.model_config.get("env_file"))
        env_file = cast(str | Path | Sequence[str | Path] | None, env_file_value)
        file_values: dict[str, str | None] = {}
        env_paths = [env_file] if isinstance(env_file, (str, Path)) else list(env_file or ())
        for env_path in env_paths:
            file_values.update(dotenv_values(env_path))
        runtime_values: dict[str, object] = {}
        for setting_name in EnvironmentSettingName:
            field_name = setting_name.value
            resolved = _resolve_setting_value(
                field_name,
                field_name.upper(),
                values,
                os.environ,
                file_values,
            )
            if field_name in values:
                values.pop(field_name)
            if resolved is not _MISSING:
                runtime_values[field_name] = resolved
        label_values: dict[str, str] = {}
        for field_name in (
            "event_title",
            "budget_label",
            "dispatch_date_label",
            "arrival_date_label",
            "reveal_date_label",
        ):
            resolved = _resolve_setting_value(
                field_name,
                field_name.upper(),
                values,
                os.environ,
                file_values,
            )
            if field_name in values:
                values.pop(field_name)
            if resolved is not _MISSING:
                label_values[field_name] = str(resolved)
        super().__init__(_env_file=env_file, **cast(dict[str, Any], values))
        self._runtime_environment = EnvironmentSettings.model_validate(
            {"environment": self.app_env, **runtime_values}
        )
        self._event_title_override = str(label_values.get("event_title", ""))
        self._budget_label_override = str(label_values.get("budget_label", ""))
        self._dispatch_date_label_override = str(label_values.get("dispatch_date_label", ""))
        self._reveal_date_label_override = str(label_values.get("reveal_date_label", ""))
        self._arrival_date_label_override = str(
            label_values.get("arrival_date_label", self._reveal_date_label_override)
        )

    def _has_database(self) -> bool:
        """Report whether both a database plugin and a database URL are set."""
        return self.database_plugin is not None and bool(
            self.database_url.get_secret_value().strip()
        )

    def _set_runtime_value(self, name: EnvironmentSettingName, value: object) -> None:
        """Validate and replace one value in the private runtime row."""
        values = self._runtime_environment.model_dump()
        values[name.value] = value
        self._runtime_environment = EnvironmentSettings.model_validate(values)

    @property
    def email_worker_poll_seconds(self) -> int:
        """Return the active worker poll interval in seconds."""
        return self._runtime_environment.email_worker_poll_seconds

    @email_worker_poll_seconds.setter
    def email_worker_poll_seconds(self, value: int) -> None:
        """Set the active worker poll interval in runtime settings."""
        self._set_runtime_value(EnvironmentSettingName.EMAIL_WORKER_POLL_SECONDS, value)

    @property
    def email_queue_retention_seconds(self) -> int:
        """Return the configured queue retention converted to seconds."""
        return int(timedelta(hours=self.email_queue_retention_hours).total_seconds())

    @property
    def email_worker_plugin(self) -> EmailWorkerPlugin | None:
        """Return the active worker's last registered plugin, if any."""
        return self._runtime_environment.email_worker_plugin

    @property
    def email_worker_checked_at(self) -> datetime | None:
        """Return the active worker's latest heartbeat time, if any."""
        return self._runtime_environment.email_worker_checked_at

    @property
    def event_name(self) -> str:
        """Return the configured event name."""
        return self._runtime_environment.event_name

    @event_name.setter
    def event_name(self, value: str) -> None:
        """Validate and update the configured event name."""
        self._set_runtime_value(EnvironmentSettingName.EVENT_NAME, value)

    @property
    def event_budget(self) -> Decimal:
        """Return the configured gift budget."""
        return self._runtime_environment.event_budget

    @event_budget.setter
    def event_budget(self, value: Decimal) -> None:
        """Validate and update the configured gift budget."""
        self._set_runtime_value(EnvironmentSettingName.EVENT_BUDGET, value)

    @property
    def event_currency(self) -> str:
        """Return the normalized event currency code."""
        return self._runtime_environment.event_currency

    @event_currency.setter
    def event_currency(self, value: str) -> None:
        """Validate and update the event currency code."""
        self._set_runtime_value(EnvironmentSettingName.EVENT_CURRENCY, value)

    @property
    def dispatch_date(self) -> date:
        """Return the configured dispatch date or the typed seasonal default."""
        if self._runtime_environment.dispatch_date is not None:
            return self._runtime_environment.dispatch_date
        return date(self._event_year, *DEFAULT_DISPATCH_MONTH_DAY)

    @dispatch_date.setter
    def dispatch_date(self, value: date | None) -> None:
        """Validate and update the optional dispatch date."""
        self._set_runtime_value(EnvironmentSettingName.DISPATCH_DATE, value)

    @property
    def arrival_date(self) -> date:
        """Return the arrival deadline, falling back to Reveal Day."""
        return self._runtime_environment.arrival_date or self.reveal_date

    @arrival_date.setter
    def arrival_date(self, value: date | None) -> None:
        """Validate and update the optional arrival deadline."""
        self._set_runtime_value(EnvironmentSettingName.ARRIVAL_DATE, value)

    @property
    def reveal_date(self) -> date:
        """Return the configured Reveal Day or the typed seasonal default."""
        if self._runtime_environment.reveal_date is not None:
            return self._runtime_environment.reveal_date
        return date(self._event_year, *DEFAULT_REVEAL_MONTH_DAY)

    @reveal_date.setter
    def reveal_date(self, value: date | None) -> None:
        """Validate and update the optional Reveal Day."""
        self._set_runtime_value(EnvironmentSettingName.REVEAL_DATE, value)

    @property
    def automation_enabled(self) -> bool:
        """Return whether the autonomous lifecycle is enabled."""
        return self._runtime_environment.automation_enabled

    @automation_enabled.setter
    def automation_enabled(self, value: bool) -> None:
        """Validate and update the autonomous lifecycle flag."""
        self._set_runtime_value(EnvironmentSettingName.AUTOMATION_ENABLED, value)

    @property
    def event_timezone(self) -> str:
        """Return the IANA timezone for all local lifecycle schedules."""
        return self._runtime_environment.event_timezone

    @event_timezone.setter
    def event_timezone(self, value: str) -> None:
        """Validate and update the event IANA timezone."""
        self._set_runtime_value(EnvironmentSettingName.EVENT_TIMEZONE, value)

    @property
    def draw_at(self) -> str | None:
        """Return the local auto-draw schedule, if configured."""
        return self._runtime_environment.draw_at

    @draw_at.setter
    def draw_at(self, value: str | None) -> None:
        """Validate and update the local auto-draw schedule."""
        self._set_runtime_value(EnvironmentSettingName.DRAW_AT, value)

    @property
    def reveal_reminder_at(self) -> str | None:
        """Return the local reveal-reminder schedule, if configured."""
        return self._runtime_environment.reveal_reminder_at

    @reveal_reminder_at.setter
    def reveal_reminder_at(self, value: str | None) -> None:
        """Validate and update the reveal-reminder schedule."""
        self._set_runtime_value(EnvironmentSettingName.REVEAL_REMINDER_AT, value)

    @property
    def direct_reveal_at(self) -> str | None:
        """Return the local direct-reveal schedule, if configured."""
        return self._runtime_environment.direct_reveal_at

    @direct_reveal_at.setter
    def direct_reveal_at(self, value: str | None) -> None:
        """Validate and update the direct-reveal schedule."""
        self._set_runtime_value(EnvironmentSettingName.DIRECT_REVEAL_AT, value)

    @property
    def dispatch_request_at(self) -> str | None:
        """Return the local dispatch-request schedule, if configured."""
        return self._runtime_environment.dispatch_request_at

    @dispatch_request_at.setter
    def dispatch_request_at(self, value: str | None) -> None:
        """Validate and update the dispatch-request schedule."""
        self._set_runtime_value(EnvironmentSettingName.DISPATCH_REQUEST_AT, value)

    @property
    def dispatch_reminder_at(self) -> str | None:
        """Return the local dispatch-reminder schedule, if configured."""
        return self._runtime_environment.dispatch_reminder_at

    @dispatch_reminder_at.setter
    def dispatch_reminder_at(self, value: str | None) -> None:
        """Validate and update the dispatch-reminder schedule."""
        self._set_runtime_value(EnvironmentSettingName.DISPATCH_REMINDER_AT, value)

    @property
    def receipt_request_at(self) -> str | None:
        """Return the local receipt-request schedule, if configured."""
        return self._runtime_environment.receipt_request_at

    @receipt_request_at.setter
    def receipt_request_at(self, value: str | None) -> None:
        """Validate and update the receipt-request schedule."""
        self._set_runtime_value(EnvironmentSettingName.RECEIPT_REQUEST_AT, value)

    @property
    def receipt_reminder_at(self) -> str | None:
        """Return the local receipt-reminder schedule, if configured."""
        return self._runtime_environment.receipt_reminder_at

    @receipt_reminder_at.setter
    def receipt_reminder_at(self, value: str | None) -> None:
        """Validate and update the receipt-reminder schedule."""
        self._set_runtime_value(EnvironmentSettingName.RECEIPT_REMINDER_AT, value)

    @property
    def reveal_day_at(self) -> str | None:
        """Return the local Reveal Day announcement schedule."""
        return self._runtime_environment.reveal_day_at

    @reveal_day_at.setter
    def reveal_day_at(self, value: str | None) -> None:
        """Validate and update the Reveal Day announcement schedule."""
        self._set_runtime_value(EnvironmentSettingName.REVEAL_DAY_AT, value)

    @property
    def thank_you_at(self) -> str | None:
        """Return the local closing thank-you schedule."""
        return self._runtime_environment.thank_you_at

    @thank_you_at.setter
    def thank_you_at(self, value: str | None) -> None:
        """Validate and update the closing thank-you schedule."""
        self._set_runtime_value(EnvironmentSettingName.THANK_YOU_AT, value)

    @property
    def automation_state(self) -> dict[AutomationMilestone, AutomationStepRecord]:
        """Return an independent copy of the scheduler milestone ledger."""
        return dict(self._runtime_environment.automation_state)

    @property
    def _event_year(self) -> int:
        """Return the stored event year, or the current UTC year when no date is stored."""
        stored = (
            self._runtime_environment.reveal_date
            or self._runtime_environment.arrival_date
            or self._runtime_environment.dispatch_date
        )
        return (stored or datetime.now(UTC).date()).year

    @property
    def dispatch_email_max_age_seconds(self) -> int:
        """Return the dispatch-link maximum age in seconds."""
        return self._runtime_environment.dispatch_email_max_age_seconds

    @dispatch_email_max_age_seconds.setter
    def dispatch_email_max_age_seconds(self, value: int) -> None:
        """Validate and update the dispatch-link maximum age."""
        self._set_runtime_value(EnvironmentSettingName.DISPATCH_EMAIL_MAX_AGE_SECONDS, value)

    @property
    def receipt_email_max_age_seconds(self) -> int:
        """Return the receipt-link maximum age in seconds."""
        return self._runtime_environment.receipt_email_max_age_seconds

    @receipt_email_max_age_seconds.setter
    def receipt_email_max_age_seconds(self, value: int) -> None:
        """Validate and update the receipt-link maximum age."""
        self._set_runtime_value(EnvironmentSettingName.RECEIPT_EMAIL_MAX_AGE_SECONDS, value)

    @property
    def receipt_min_dispatched_percent(self) -> int:
        """Return the dispatched percentage required to open receipt campaigns."""
        return self._runtime_environment.receipt_min_dispatched_percent

    @receipt_min_dispatched_percent.setter
    def receipt_min_dispatched_percent(self, value: int) -> None:
        """Validate and update the dispatched percentage required for receipt mail."""
        self._set_runtime_value(EnvironmentSettingName.RECEIPT_MIN_DISPATCHED_PERCENT, value)

    @property
    def pin_recovery_minutes(self) -> int:
        """Return PIN recovery link lifetime in minutes."""
        return self._runtime_environment.pin_recovery_minutes

    @pin_recovery_minutes.setter
    def pin_recovery_minutes(self, value: int) -> None:
        """Validate and update PIN recovery link lifetime."""
        self._set_runtime_value(EnvironmentSettingName.PIN_RECOVERY_MINUTES, value)

    @property
    def recovery_email_cooldown_seconds(self) -> int:
        """Return the recovery email cooldown in seconds."""
        return self._runtime_environment.recovery_email_cooldown_seconds

    @recovery_email_cooldown_seconds.setter
    def recovery_email_cooldown_seconds(self, value: int) -> None:
        """Validate and update the recovery email cooldown."""
        self._set_runtime_value(EnvironmentSettingName.RECOVERY_EMAIL_COOLDOWN_SECONDS, value)

    @property
    def recovery_ip_max_requests(self) -> int:
        """Return the maximum recovery requests per client window."""
        return self._runtime_environment.recovery_ip_max_requests

    @recovery_ip_max_requests.setter
    def recovery_ip_max_requests(self, value: int) -> None:
        """Validate and update the per-client recovery request limit."""
        self._set_runtime_value(EnvironmentSettingName.RECOVERY_IP_MAX_REQUESTS, value)

    @property
    def event_title(self) -> str:
        """Return the current or snapped event title."""
        return self._event_title_override or f"{self.event_name.strip()} {self._event_year}"

    @event_title.setter
    def event_title(self, value: str) -> None:
        """Set a temporary snapped event title for an active draw."""
        self._event_title_override = value

    @property
    def budget_label(self) -> str:
        """Return the current or snapped localized budget label."""
        return self._budget_label_override or budget_label(self.event_budget, self.event_currency)

    @budget_label.setter
    def budget_label(self, value: str) -> None:
        """Set a temporary snapped budget label for an active draw."""
        self._budget_label_override = value

    @property
    def dispatch_date_label(self) -> str:
        """Return the current or snapped dispatch-date label."""
        return self._dispatch_date_label_override or event_date_label(self.dispatch_date)

    @dispatch_date_label.setter
    def dispatch_date_label(self, value: str) -> None:
        """Set a temporary snapped dispatch-date label."""
        self._dispatch_date_label_override = value

    @property
    def arrival_date_label(self) -> str:
        """Return the current or snapped arrival-date label."""
        return self._arrival_date_label_override or event_date_label(self.arrival_date)

    @arrival_date_label.setter
    def arrival_date_label(self, value: str) -> None:
        """Set a temporary snapped arrival-date label."""
        self._arrival_date_label_override = value

    @property
    def reveal_date_label(self) -> str:
        """Return the current or snapped Reveal Day label."""
        return self._reveal_date_label_override or event_date_label(self.reveal_date)

    @reveal_date_label.setter
    def reveal_date_label(self, value: str) -> None:
        """Set a temporary snapped Reveal Day label."""
        self._reveal_date_label_override = value

    def apply_environment_settings(self, environment: EnvironmentSettings) -> AppSettings:
        """Overlay one validated database row on this settings object in place."""
        if environment.environment != self.app_env:
            raise ValueError("Environment settings do not match APP_ENV.")
        self._runtime_environment = environment.model_copy(deep=True)
        self._event_title_override = ""
        self._budget_label_override = ""
        self._dispatch_date_label_override = ""
        self._arrival_date_label_override = ""
        self._reveal_date_label_override = ""
        return self

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Copy runtime and label properties through their typed private storage."""
        incoming = dict(update or {})
        runtime_updates = {
            name.value: incoming.pop(name.value)
            for name in EnvironmentSettingName
            if name.value in incoming
        }
        label_updates = {
            name: incoming.pop(name)
            for name in (
                "event_title",
                "budget_label",
                "dispatch_date_label",
                "arrival_date_label",
                "reveal_date_label",
            )
            if name in incoming
        }
        result = super().model_copy(update=incoming, deep=deep)
        if runtime_updates:
            values = result._runtime_environment.model_dump()
            for name, value in runtime_updates.items():
                values[name] = value
            result._runtime_environment = EnvironmentSettings.model_validate(values)
        for label_name, label_value in label_updates.items():
            setattr(result, label_name, str(label_value))
        return result

    def for_draw(self, manifest: DrawManifest | None) -> AppSettings:
        """Use labels saved with a draw while retaining the current runtime settings."""
        if manifest is None:
            return self
        result = self.model_copy(deep=True)
        result.event_title = manifest.event_title
        result.budget_label = manifest.budget_label
        result.dispatch_date_label = manifest.dispatch_date_label
        result.arrival_date_label = manifest.arrival_date_label
        result.reveal_date_label = manifest.reveal_date_label
        return result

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

    def email_portal_url(self, route: str) -> str:
        """Build a participant link to a portal page under the validated public origin."""
        return self.email_portal_base() + route

    @property
    def pin_recovery_seconds(self) -> float:
        """Use the same duration for redemption and the participant notice."""
        return timedelta(minutes=self.pin_recovery_minutes).total_seconds()

    def target_arrival(self, override: str | None = None) -> str:
        """Default the delivery deadline to reveal day, not the shipping deadline."""
        cleaned = (override or "").strip()
        if not cleaned:
            return self.arrival_date_label
        assert self.reveal_date is not None
        return arrival_label(cleaned, year=self.reveal_date.year)

    @field_validator("admin_username", mode="before")
    @classmethod
    def validate_admin_username(cls, value: object) -> str:
        """Return a normalized username, or raise ValueError for missing or invalid input."""
        if value is None:
            raise ValueError("ADMIN_USERNAME is required.")
        try:
            raw_username = value if isinstance(value, str) else str(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("ADMIN_USERNAME must be a valid string.") from exc
        return normalize_organizer_username(raw_username)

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

    @field_validator("smtp_sender_email")
    @classmethod
    def validate_smtp_sender(cls, value: str) -> str:
        """Normalize the optional SMTP sender and reject header control characters."""
        return validate_and_normalize_email(value) if value.strip() else ""

    @model_validator(mode="after")
    def validate_smtp_configuration(self) -> AppSettings:
        """Validate optional SMTP values without requiring the local plugin everywhere."""
        validated = validate_smtp_settings(
            smtp_host=self.smtp_host,
            smtp_port=self.smtp_port,
            smtp_sender_email=self.smtp_sender_email,
            smtp_app_password=self.smtp_app_password.get_secret_value(),
            live=self.is_live,
            require_complete=False,
        )
        self.smtp_host = validated.smtp_host
        self.smtp_sender_email = validated.smtp_sender_email
        self.smtp_app_password = SecretStr(validated.smtp_app_password)
        return self

    def _validate_live_storage_and_webhook(self) -> None:
        """Require a database plugin and validate the optional HTTPS webhook in LIVE mode."""
        # Full URL checks need the plugin package; registry.validate_plugin_settings does them.
        if self.database_plugin is None:
            msg = f"DATABASE_PLUGIN must be one of: {DATABASE_PLUGIN_CHOICES} in LIVE mode."
            raise ValueError(msg)
        if not self.database_url.get_secret_value().strip():
            raise ValueError("DATABASE_URL is required in LIVE mode.")

        consumer_secret = self.google_script_secret.get_secret_value().strip()
        if consumer_secret and len(consumer_secret) < MIN_WEBHOOK_SECRET_LENGTH:
            msg = (
                f"GOOGLE_SCRIPT_SECRET must be at least {MIN_WEBHOOK_SECRET_LENGTH} "
                "characters when the Apps Script queue consumer is enabled in LIVE mode."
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
