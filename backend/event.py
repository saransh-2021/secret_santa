"""Consistent English event labels for participant pages and messages."""

from datetime import date
from decimal import Decimal

from babel import Locale
from babel.dates import format_date
from babel.numbers import UnknownCurrencyError, format_currency, validate_currency

ENGLISH = Locale.parse("en")
ORDINAL_SUFFIXES = {"one": "st", "two": "nd", "few": "rd", "other": "th"}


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
