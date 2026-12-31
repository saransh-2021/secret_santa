"""Consistent event labels and timezone-safe automation timestamp helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from babel import Locale
from babel.dates import format_date
from babel.numbers import UnknownCurrencyError, format_currency, validate_currency

from backend.constants import (
    DISPATCH_KINDS,
    EXCHANGE_STAGE_LABELS,
    RECEIPT_KINDS,
    EmailCampaignKind,
    ExchangeStage,
    ExchangeStageState,
)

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


class ExchangeSchedule(RevealSchedule, Protocol):
    """Settings surface needed to resolve the connected exchange rail."""

    @property
    def dispatch_date(self) -> date | None:
        """Return the configured gift dispatch date, if set."""
        ...

    @property
    def arrival_date(self) -> date | None:
        """Return the configured gift arrival date, if set."""
        ...

    @property
    def reveal_date(self) -> date | None:
        """Return the configured Reveal Day date, if set."""
        ...

    @property
    def event_timezone(self) -> str:
        """Return the IANA timezone used for local event instants."""
        ...

    @property
    def draw_at(self) -> str | None:
        """Return the configured local draw cutoff, if set."""
        ...


class _StageManifestEntry(Protocol):
    """Manifest entry fields that can start dispatch or receipt activity."""

    @property
    def dispatch_request(self) -> object | None:
        """Return the dispatch check-in request, if opened."""
        ...

    @property
    def dispatched(self) -> bool | None:
        """Return the participant's dispatch response, if recorded."""
        ...

    @property
    def receipt_request(self) -> object | None:
        """Return the receipt check-in request, if opened."""
        ...

    @property
    def received(self) -> bool | None:
        """Return the participant's receipt response, if recorded."""
        ...


class _StageCampaignDelivery(Protocol):
    """Campaign delivery fields that can advance the exchange rail."""

    @property
    def sent(self) -> Sequence[object]:
        """Return the participant IDs with a successful delivery."""
        ...


class StageManifest(Protocol):
    """Structural manifest surface used by exchange-stage resolution."""

    @property
    def entries(self) -> Sequence[_StageManifestEntry]:
        """Return the participant entries in the active draw."""
        ...

    @property
    def deliveries(self) -> Mapping[EmailCampaignKind, _StageCampaignDelivery]:
        """Return recorded campaign deliveries keyed by kind."""
        ...


@dataclass(frozen=True)
class ResolvedExchangeStage:
    """One resolved exchange stage with its display label and rail state."""

    stage: ExchangeStage
    label: str
    state: ExchangeStageState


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


def resolve_exchange_stages(
    settings: ExchangeSchedule,
    *,
    manifest: StageManifest | None = None,
    draw_ready: bool | None = None,
    registration_open: bool = True,
    now: datetime | None = None,
) -> tuple[ResolvedExchangeStage, ...]:
    """Resolve the current top-level exchange stage and the connected rail states."""
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    zone = validate_event_timezone(settings.event_timezone)
    local_today = current_now.astimezone(zone).date()
    has_draw = manifest is not None or bool(draw_ready)

    if not has_draw:
        cutoff_passed = settings.draw_at is not None and current_now >= parse_local_schedule(
            settings.draw_at, settings.event_timezone
        )
        current_stage = (
            ExchangeStage.MATCHING
            if not registration_open or cutoff_passed
            else ExchangeStage.REGISTRATION
        )
    else:
        reveal_campaign_sent = manifest is not None and any(
            kind in manifest.deliveries and bool(manifest.deliveries[kind].sent)
            for kind in (EmailCampaignKind.REVEAL_DAY, EmailCampaignKind.EVENT_THANK_YOU)
        )
        reveal_unlock = reveal_unlock_at_utc(settings)
        reveal_time_reached = reveal_unlock is not None and current_now >= reveal_unlock
        if reveal_campaign_sent or reveal_time_reached:
            current_stage = ExchangeStage.REVEAL_DAY
        else:
            receipt_started = manifest is not None and (
                any(
                    entry.receipt_request is not None or entry.received is not None
                    for entry in manifest.entries
                )
                or any(
                    kind in manifest.deliveries and bool(manifest.deliveries[kind].sent)
                    for kind in RECEIPT_KINDS
                )
            )
            arrival_window_reached = (
                settings.arrival_date is not None
                and settings.reveal_date is not None
                and settings.arrival_date < settings.reveal_date
                and local_today >= settings.arrival_date
            )
            if receipt_started or arrival_window_reached:
                current_stage = ExchangeStage.DELIVERY
            else:
                dispatch_started = manifest is not None and (
                    any(
                        entry.dispatch_request is not None or entry.dispatched is not None
                        for entry in manifest.entries
                    )
                    or any(
                        kind in manifest.deliveries and bool(manifest.deliveries[kind].sent)
                        for kind in DISPATCH_KINDS
                    )
                )
                dispatch_window_reached = (
                    settings.dispatch_date is not None and local_today >= settings.dispatch_date
                )
                if dispatch_started or dispatch_window_reached:
                    current_stage = ExchangeStage.DISPATCH
                else:
                    current_stage = ExchangeStage.MATCHING

    current_index = tuple(ExchangeStage).index(current_stage)
    return tuple(
        ResolvedExchangeStage(
            stage=stage,
            label=EXCHANGE_STAGE_LABELS[stage],
            state=(
                ExchangeStageState.COMPLETED
                if index < current_index
                else ExchangeStageState.CURRENT
                if index == current_index
                else ExchangeStageState.UPCOMING
            ),
        )
        for index, stage in enumerate(ExchangeStage)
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
