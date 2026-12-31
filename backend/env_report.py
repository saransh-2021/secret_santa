"""List each setting as present or absent, showing values only for non-secret kinds."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from types import NoneType
from typing import NamedTuple, get_args

from dotenv import dotenv_values
from pydantic import ValidationError

from backend.constants import AppEnv, AutomationMilestone, EnvironmentSettingName
from backend.database import DatabaseConfigurationError, validate_plugin_settings
from backend.models.domain import EnvironmentSettings
from backend.settings import AppSettings

ENV_FILE = Path(str(AppSettings.model_config.get("env_file")))
# Only these kinds are safe to print; every other field (secrets, URLs, paths, emails) is hidden.
_SHOWN_KINDS = (bool, int, float, Decimal, date, Enum)
_SHOWN_TEXT_FIELDS = frozenset(
    {"event_name", "event_currency", "event_timezone", "event_title", "budget_label"}
    | {"dispatch_date_label", "arrival_date_label", "reveal_date_label"}
    | {milestone.value for milestone in AutomationMilestone}
)
_SOURCE_ENVIRONMENT = "environment"
_SOURCE_DEFAULT = "default"
_SOURCE_DATABASE = "database-backed default"
_DATABASE_BACKED_FIELDS = frozenset(setting.value for setting in EnvironmentSettingName)
REPORT_COLUMNS = ("SETTING", "VALUE", "NEEDED", "USED BY")
_NEED_COLUMN = REPORT_COLUMNS.index("NEEDED")
_APP_ENV_KEY = "app_env".upper()
_OVERRIDE_KEY = "test_safe_recipient_override".upper()
LIVE_IGNORES_OVERRIDE = (
    f"{_OVERRIDE_KEY} is ignored in live; all mail goes to participants. "
    f"Remove it, or use {_APP_ENV_KEY}={AppEnv.TEST.value}."
)


class Need(StrEnum):
    """How much a deployment needs a setting."""

    REQUIRED = "required"
    LIVE = "required for live"
    PIN_OR_HASH = "live: PIN or hash"
    OPTIONAL = "optional"


class UsedBy(StrEnum):
    """Which program reads a setting: the hosted web portal, the local organizer CLI or all."""

    PORTAL = "web portal"
    CLI = "organizer CLI"
    ALL = "all"


class Setting(NamedTuple):
    """One setting's field name, how much it is needed and which program reads it."""

    name: str
    need: Need
    used_by: UsedBy


# Section titles and order shared by this report and .env.example; tests keep both complete.
SETTING_SECTIONS: dict[str, tuple[Setting, ...]] = {
    "Environment": (Setting("app_env", Need.REQUIRED, UsedBy.ALL),),
    "Database and storage": (
        Setting("database_plugin", Need.REQUIRED, UsedBy.ALL),
        Setting("database_url", Need.REQUIRED, UsedBy.ALL),
    ),
    "Encryption and organizer sign-in": (
        Setting("master_encryption_key", Need.LIVE, UsedBy.ALL),
        Setting("admin_secret_path", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("admin_username", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("admin_pin", Need.PIN_OR_HASH, UsedBy.PORTAL),
        Setting("admin_pin_hash", Need.PIN_OR_HASH, UsedBy.PORTAL),
        Setting("admin_mfa_secret", Need.LIVE, UsedBy.PORTAL),
        Setting("admin_session_secret", Need.LIVE, UsedBy.PORTAL),
        Setting("admin_session_idle_seconds", Need.OPTIONAL, UsedBy.PORTAL),
    ),
    "Portal address and network": (
        Setting("portal_base_url", Need.OPTIONAL, UsedBy.ALL),
        Setting("app_url", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("self_ping_interval_seconds", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("trust_proxy_headers", Need.OPTIONAL, UsedBy.PORTAL),
    ),
    "Email delivery": (
        Setting("google_script_webhook_url", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("google_script_secret", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("smtp_host", Need.OPTIONAL, UsedBy.CLI),
        Setting("smtp_port", Need.OPTIONAL, UsedBy.CLI),
        Setting("smtp_sender_email", Need.OPTIONAL, UsedBy.CLI),
        Setting("smtp_app_password", Need.OPTIONAL, UsedBy.CLI),
        Setting("email_queue_retention_hours", Need.OPTIONAL, UsedBy.ALL),
        Setting("outlook_mode", Need.OPTIONAL, UsedBy.CLI),
        Setting("test_safe_recipient_override", Need.OPTIONAL, UsedBy.ALL),
        Setting("email_worker_poll_seconds", Need.OPTIONAL, UsedBy.ALL),
    ),
    "Event details": (
        Setting("event_name", Need.OPTIONAL, UsedBy.ALL),
        Setting("event_budget", Need.OPTIONAL, UsedBy.ALL),
        Setting("event_currency", Need.OPTIONAL, UsedBy.ALL),
        Setting("dispatch_date", Need.OPTIONAL, UsedBy.ALL),
        Setting("arrival_date", Need.OPTIONAL, UsedBy.ALL),
        Setting("reveal_date", Need.OPTIONAL, UsedBy.ALL),
        Setting("automation_enabled", Need.OPTIONAL, UsedBy.ALL),
        Setting("event_timezone", Need.OPTIONAL, UsedBy.ALL),
        *(Setting(milestone.value, Need.OPTIONAL, UsedBy.ALL) for milestone in AutomationMilestone),
    ),
    "Email links and recovery limits": (
        Setting("dispatch_email_max_age_seconds", Need.OPTIONAL, UsedBy.ALL),
        Setting("pin_recovery_minutes", Need.OPTIONAL, UsedBy.ALL),
        Setting("receipt_email_max_age_seconds", Need.OPTIONAL, UsedBy.ALL),
        Setting("receipt_min_dispatched_percent", Need.OPTIONAL, UsedBy.ALL),
        Setting("recovery_email_cooldown_seconds", Need.OPTIONAL, UsedBy.PORTAL),
        Setting("recovery_ip_max_requests", Need.OPTIONAL, UsedBy.PORTAL),
    ),
    "Testing only": (Setting("deterministic_seed", Need.OPTIONAL, UsedBy.ALL),),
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


Row = tuple[str, str, str, str]


@dataclass(frozen=True)
class SettingsReport:
    """Table rows per section, problems by setting name, and .env keys the app never reads."""

    sections: dict[str, list[Row]]
    problems: list[str]
    unused_keys: list[str]


def _describe(
    setting: Setting,
    settings: AppSettings | None,
    sources: dict[str, tuple[str, str]],
    *,
    database_loaded: bool,
) -> Row:
    """Return one report row: values for safe kinds, only present or absent for the rest."""
    field = (
        AppSettings.model_fields.get(setting.name) or EnvironmentSettings.model_fields[setting.name]
    )
    key = setting.name.upper()
    raw, source = sources.get(key, ("", _SOURCE_DEFAULT))
    if not _is_shown(setting.name, field.annotation):
        state = f"present ({source})" if raw else "absent"
    elif settings is None and raw:
        state = f"{raw} ({source}, not validated)"
    else:
        value = getattr(settings, setting.name) if settings is not None else field.default
        if setting.name in _DATABASE_BACKED_FIELDS and (database_loaded or not raw):
            source = "database" if database_loaded else _SOURCE_DATABASE
        state = f"{_display(value)} ({source})"
    return key, state, str(setting.need), str(setting.used_by)


def format_report(report: SettingsReport, env_file: Path = ENV_FILE) -> str:
    """Render each section as an aligned | table, then unused keys and problems."""
    rows = [row for section in report.sections.values() for row in section]
    widths = [
        max(len(cell) for cell in column) for column in zip(REPORT_COLUMNS, *rows, strict=False)
    ]

    def table(cells: list[Row], keep: list[int]) -> list[str]:
        """Return the header, divider and rows using only the kept columns."""

        def line(row: Row) -> str:
            return "| " + " | ".join(row[i].ljust(widths[i]) for i in keep) + " |"

        divider = "|" + "|".join("-" * (widths[i] + 2) for i in keep) + "|"
        return [line(REPORT_COLUMNS), divider, *(line(row) for row in cells)]

    output: list[str] = []
    for title, section in report.sections.items():
        keep = list(range(len(REPORT_COLUMNS)))
        if all(row[_NEED_COLUMN] == Need.OPTIONAL for row in section):
            title = f"{title} (all optional)"
            keep.remove(_NEED_COLUMN)
        output += [title, *table(section, keep), "", ""]
    if report.unused_keys:
        output += [f"Not used by the app (left unchanged in {env_file}):"]
        output += [f"  - {key}" for key in report.unused_keys] + [""]
    if report.problems:
        output += ["Problems:", *(f"  - {item}" for item in report.problems)]
    else:
        output.append("Settings are valid.")
    return "\n".join(output)


def settings_report(
    env_file: Path = ENV_FILE,
    *,
    effective_settings: AppSettings | None = None,
    database_loaded: bool = False,
) -> SettingsReport:
    """Describe bootstrap and database-backed settings without printing secrets."""
    file_values = dotenv_values(env_file) if env_file.is_file() else {}
    sources = _sources(file_values, env_file)
    if effective_settings is None:
        settings, problems = _load(env_file)
    else:
        settings, problems = effective_settings, []
    app_env = settings.app_env.value if settings else sources.get(_APP_ENV_KEY, ("", ""))[0]
    if app_env.strip().lower() == AppEnv.LIVE.value and _OVERRIDE_KEY in sources:
        problems.append(LIVE_IGNORES_OVERRIDE)
    sections = {
        title: [
            _describe(setting, settings, sources, database_loaded=database_loaded)
            for setting in group
        ]
        for title, group in SETTING_SECTIONS.items()
    }
    keys = {name.upper() for name in (*AppSettings.model_fields, *_DATABASE_BACKED_FIELDS)}
    unused = sorted(key for key in file_values if key.upper() not in keys)
    return SettingsReport(sections, problems, unused)
