"""Consistent event labels and timezone-safe automation timestamp helpers."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel import Locale
from babel.dates import format_date
from babel.numbers import UnknownCurrencyError, format_currency, validate_currency

ENGLISH = Locale.parse("en")
LOCAL_SCHEDULE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")


class RevealSchedule(Protocol):
    """Settings surface needed to compute the Reveal Day unlock instant."""

    @property
    def reveal_date(self) -> date | None:
        """Return the configured Reveal Day date, if set."""
        ...

    @property
    def event_timezone(self) -> str:
        """Return the IANA timezone used for local event instants."""
        ...


ORDINAL_SUFFIXES = {"one": "st", "two": "nd", "few": "rd", "other": "th"}


def validate_event_timezone(value: str) -> ZoneInfo:
    """Return a real IANA timezone or fail with a stable validation message."""
    cleaned = value.strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("event_timezone must name a valid IANA timezone.") from exc


def parse_local_schedule(value: str, event_timezone: str) -> datetime:
    """Parse one canonical event-local minute and resolve it to an exact UTC instant."""
    if not LOCAL_SCHEDULE_PATTERN.fullmatch(value):
        raise ValueError("Schedule values must use YYYY-MM-DDTHH:MM.")
    try:
        local = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise ValueError("Schedule values must use YYYY-MM-DDTHH:MM.") from exc
    zone = validate_event_timezone(event_timezone)
    candidates = []
    for fold in (0, 1):
        candidate = local.replace(tzinfo=zone, fold=fold)
        utc_value = candidate.astimezone(UTC)
        if utc_value.astimezone(zone).replace(tzinfo=None) == local:
            candidates.append(utc_value)
    unique_candidates = sorted(set(candidates))
    if not unique_candidates:
        raise ValueError("The scheduled local time does not exist in event_timezone.")
    if len(unique_candidates) > 1:
        raise ValueError("The scheduled local time is ambiguous in event_timezone.")
    return unique_candidates[0]


def local_schedule_label(value: str, event_timezone: str) -> str:
    """Format one validated local wall-clock schedule for display."""
    parse_local_schedule(value, event_timezone)
    local = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    return f"{event_date_label(local.date())} at {local:%H:%M} {event_timezone}"


def reveal_unlock_at_utc(settings: RevealSchedule) -> datetime | None:
    """Resolve local Reveal Day midnight without coupling it to the announcement email."""
    if settings.reveal_date is None:
        return None
    return parse_local_schedule(
        f"{settings.reveal_date.isoformat()}T00:00", settings.event_timezone
    )


def event_date_label(value: date) -> str:
    """Format a calendar date with the English ordinal for its day."""
    suffix = ORDINAL_SUFFIXES[ENGLISH.ordinal_form(value.day)]
    return format_date(value, "MMM d", locale=ENGLISH) + suffix


def arrival_label(value: str, *, year: int) -> str:
    """Format ISO and month-first dates while retaining existing free-text labels."""
    if value[:1].isdigit() and "-" in value:
        return event_date_label(date.fromisoformat(value))
    month, _, day = value.partition(" ")
    if day.isdecimal():
        for width in ("abbreviated", "wide"):
            for number, name in ENGLISH.months["format"][width].items():
                if month.casefold() == name.casefold():
                    return event_date_label(date(year, number, int(day)))
    return value


def budget_label(amount: Decimal, currency: str) -> str:
    """Use the currency's symbol and precision without unnecessary zero decimals."""
    try:
        validate_currency(currency)
    except UnknownCurrencyError as exc:
        raise ValueError("EVENT_CURRENCY must be a recognized currency code.") from exc
    formatted = format_currency(amount, currency, locale="en_IN", decimal_quantization=False)
    return formatted.rstrip("0").rstrip(".") if "." in formatted else formatted
