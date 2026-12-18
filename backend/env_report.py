"""List each setting as present or absent, showing values only for non-secret kinds."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import NoneType
from typing import get_args

from dotenv import dotenv_values
from pydantic import ValidationError

from backend.database import DatabaseConfigurationError, validate_plugin_settings
from backend.settings import AppSettings

ENV_FILE = Path(str(AppSettings.model_config.get("env_file")))
# Only these kinds are safe to print; every other field (secrets, URLs, paths, emails) is hidden.
_SHOWN_KINDS = (bool, int, float, Decimal, date, Enum)
_SHOWN_TEXT_FIELDS = frozenset(
    {"event_name", "event_currency", "event_title", "budget_label"}
    | {"dispatch_date_label", "reveal_date_label"}
)
_SOURCE_ENVIRONMENT = "environment"
_SOURCE_DEFAULT = "default"
_KEY_WIDTH = 34
# Section titles and order shared by this report and .env.example; tests keep both complete.
SETTING_SECTIONS: dict[str, tuple[str, ...]] = {
    "Environment": ("app_env",),
    "Database and storage": (
        "database_plugin",
        "database_url",
        "redis_url",
        "storage_flush_interval_seconds",
    ),
    "Encryption and organizer sign-in": (
        "master_encryption_key",
        "admin_secret_path",
        "admin_pin",
        "admin_pin_hash",
        "admin_mfa_secret",
        "admin_session_secret",
        "admin_session_idle_seconds",
    ),
    "Feature flags": ("reveal_day_pairings_enabled", "pairing_swaps_enabled"),
    "Portal address and network": (
        "portal_base_url",
        "app_url",
        "self_ping_interval_seconds",
        "trust_proxy_headers",
    ),
    "Email delivery": (
        "google_script_webhook_url",
        "google_script_secret",
        "outlook_mode",
        "outlook_recovery_enabled",
        "test_safe_recipient_override",
    ),
    "Event details": (
        "event_name",
        "event_budget",
        "event_currency",
        "dispatch_date",
        "reveal_date",
        "event_title",
        "budget_label",
        "dispatch_date_label",
        "reveal_date_label",
    ),
    "Email links and recovery limits": (
        "dispatch_email_max_age_seconds",
        "pin_recovery_minutes",
        "recovery_email_cooldown_seconds",
        "recovery_ip_max_requests",
    ),
    "Testing only": ("deterministic_seed",),
}


def _is_shown(name: str, annotation: object) -> bool:
    """Report whether a setting's declared type is safe to print."""
    kinds = [kind for kind in get_args(annotation) or (annotation,) if kind is not NoneType]
    return name in _SHOWN_TEXT_FIELDS or all(
        isinstance(kind, type) and issubclass(kind, _SHOWN_KINDS) for kind in kinds
    )


def _display(value: object) -> str:
    """Render a non-secret value the way it is written in .env."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, Enum):
        return str(value.value)
    return "not set" if value in (None, "") else str(value)


def _sources(file_values: Mapping[str, str | None], env_file: Path) -> dict[str, tuple[str, str]]:
    """Map each upper-case setting name to its raw value and where it came from."""
    found = {key.upper(): (value, str(env_file)) for key, value in file_values.items() if value}
    for key, value in os.environ.items():
        if value:
            found[key.upper()] = (value, _SOURCE_ENVIRONMENT)
    return found


def _load(env_file: Path) -> tuple[AppSettings | None, list[str]]:
    """Build the settings and list problems by setting name, never by value."""
    try:
        settings = AppSettings(_env_file=env_file)
    except ValidationError as exc:
        return None, [
            f"{'.'.join(str(part) for part in error['loc']).upper() or 'SETTINGS'}: {error['msg']}"
            for error in exc.errors()
        ]
    try:
        validate_plugin_settings(settings)
    except DatabaseConfigurationError as exc:
        return settings, [str(exc)]
    return settings, []


@dataclass(frozen=True)
class SettingsReport:
    """Setting lines per section, problems by setting name, and .env keys the app never reads."""

    sections: dict[str, list[str]]
    problems: list[str]
    unused_keys: list[str]


def _describe(name: str, settings: AppSettings | None, sources: dict[str, tuple[str, str]]) -> str:
    """Return one report line: values for safe kinds, only present or absent for the rest."""
    field = AppSettings.model_fields[name]
    key = name.upper()
    raw, source = sources.get(key, ("", _SOURCE_DEFAULT))
    if not _is_shown(name, field.annotation):
        state = f"present ({source})" if raw else "absent"
    elif settings is None and raw:
        state = f"{raw} ({source}, not validated)"
    else:
        value = getattr(settings, name) if settings is not None else field.default
        state = f"{_display(value)} ({source})"
    return f"{key:<{_KEY_WIDTH}} {state}"


def settings_report(env_file: Path = ENV_FILE) -> SettingsReport:
    """Describe the current settings by section without printing any secret value."""
    file_values = dotenv_values(env_file) if env_file.is_file() else {}
    sources = _sources(file_values, env_file)
    settings, problems = _load(env_file)
    sections = {
        title: [_describe(name, settings, sources) for name in names]
        for title, names in SETTING_SECTIONS.items()
    }
    keys = {name.upper() for name in AppSettings.model_fields}
    unused = sorted(key for key in file_values if key.upper() not in keys)
    return SettingsReport(sections, problems, unused)
