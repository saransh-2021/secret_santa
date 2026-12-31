"""Tests for the connected Secret Santa exchange stage rail."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Final

import pytest

from backend.constants import (
    DISPATCH_KINDS,
    EmailCampaignKind,
    ExchangeStage,
    ExchangeStageState,
)
from backend.event import ResolvedExchangeStage, resolve_exchange_stages
from backend.models.domain import CampaignDelivery, CheckInRequest, DrawManifest
from backend.settings import AppSettings
from backend.tests.fakes import sample_manifest

DRAW_AT: Final = "2027-12-05T10:00"
DISPATCH_DATE: Final = date(2027, 12, 12)
ARRIVAL_DATE: Final = date(2027, 12, 18)
REVEAL_DATE: Final = date(2027, 12, 22)
SENT_DELIVERY: Final = CampaignDelivery(
    recorded_at="2027-12-01T00:00:00+00:00",
    sent=("p_001",),
    failed=(),
)
CHECK_IN_REQUEST: Final = CheckInRequest(
    sent_at="2027-12-01T00:00:00+00:00",
    arrival_date_label="Dec 18th",
)


def _settings(
    *,
    automation_enabled: bool,
    dispatch_date: date = DISPATCH_DATE,
    arrival_date: date | None = ARRIVAL_DATE,
    reveal_date: date = REVEAL_DATE,
    draw_at: str | None = DRAW_AT,
) -> AppSettings:
    """Build equivalent settings for either automation mode."""
    return AppSettings(
        event_timezone="Asia/Kolkata",
        dispatch_date=dispatch_date,
        arrival_date=arrival_date,
        reveal_date=reveal_date,
        draw_at=draw_at,
        automation_enabled=automation_enabled,
    )


def _assert_stage(
    expected: ExchangeStage,
    *,
    manifest: DrawManifest | None,
    now: datetime,
    registration_open: bool = True,
    draw_at: str | None = DRAW_AT,
    dispatch_date: date = DISPATCH_DATE,
    arrival_date: date | None = ARRIVAL_DATE,
) -> tuple[ResolvedExchangeStage, ...]:
    """Resolve one scenario in both automation modes and assert the rail invariant."""
    results: list[tuple[ResolvedExchangeStage, ...]] = []
    for automation_enabled in (False, True):
        stages = resolve_exchange_stages(
            _settings(
                automation_enabled=automation_enabled,
                dispatch_date=dispatch_date,
                arrival_date=arrival_date,
                draw_at=draw_at,
            ),
            manifest=manifest,
            registration_open=registration_open,
            now=now,
        )
        assert tuple(stage.stage for stage in stages) == tuple(ExchangeStage)
        assert [stage.label for stage in stages] == [
            "Registration",
            "Match & Unwrap",
            "Send Gift",
            "Receive Gift",
            "Reveal Day",
        ]
        assert sum(stage.state == ExchangeStageState.CURRENT for stage in stages) == 1
        current_stage = next(
            stage.stage for stage in stages if stage.state == ExchangeStageState.CURRENT
        )
        assert current_stage == expected
        assert [stage.state for stage in stages] == [
            *(ExchangeStageState.COMPLETED for _ in range(tuple(ExchangeStage).index(expected))),
            ExchangeStageState.CURRENT,
            *(
                ExchangeStageState.UPCOMING
                for _ in range(len(tuple(ExchangeStage)) - tuple(ExchangeStage).index(expected) - 1)
            ),
        ]
        results.append(stages)

    assert results[0] == results[1]
    return results[0]


def test_pre_draw_open_registration_is_current() -> None:
    """Keep all later stages upcoming while registration remains open before the draw."""
    _assert_stage(
        ExchangeStage.REGISTRATION,
        manifest=None,
        now=datetime(2027, 12, 1, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("registration_open", "now"),
    [
        (False, datetime(2027, 12, 1, 0, tzinfo=UTC)),
        (True, datetime(2027, 12, 5, 5, tzinfo=UTC)),
    ],
)
def test_pre_draw_registration_closed_or_cutoff_passed_is_matching(
    registration_open: bool,
    now: datetime,
) -> None:
    """Move to matching after registration closes or the local draw cutoff passes."""
    _assert_stage(
        ExchangeStage.MATCHING,
        manifest=None,
        registration_open=registration_open,
        now=now,
    )


def test_active_draw_before_dispatch_stays_matching() -> None:
    """Keep a newly completed draw on matching before any check-in or date window."""
    _assert_stage(
        ExchangeStage.MATCHING,
        manifest=sample_manifest(),
        now=datetime(2027, 12, 8, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize("trigger", ["check_in", "date"])
def test_active_draw_dispatch_starts_early_or_when_date_reached(trigger: str) -> None:
    """Move to dispatch for an organizer check-in or the configured dispatch date."""
    manifest = sample_manifest()
    if trigger == "check_in":
        entry = manifest.entries[0].model_copy(update={"dispatch_request": CHECK_IN_REQUEST})
        manifest = manifest.model_copy(update={"entries": [entry, *manifest.entries[1:]]})
        now = datetime(2027, 12, 8, 0, tzinfo=UTC)
    else:
        now = datetime(2027, 12, 12, 0, tzinfo=UTC)

    _assert_stage(ExchangeStage.DISPATCH, manifest=manifest, now=now)


def test_equal_arrival_and_reveal_dates_do_not_advance_dispatch_early() -> None:
    """Do not infer a receipt window when arrival falls back to Reveal Day itself."""
    _assert_stage(
        ExchangeStage.DISPATCH,
        manifest=sample_manifest(),
        arrival_date=None,
        now=datetime(2027, 12, 20, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize("trigger", ["check_in", "date"])
def test_active_draw_receipt_starts_or_arrival_window_reached(trigger: str) -> None:
    """Move to delivery for a receipt check-in or a distinct arrival window."""
    manifest = sample_manifest()
    if trigger == "check_in":
        entry = manifest.entries[0].model_copy(update={"receipt_request": CHECK_IN_REQUEST})
        manifest = manifest.model_copy(update={"entries": [entry, *manifest.entries[1:]]})
        now = datetime(2027, 12, 8, 0, tzinfo=UTC)
    else:
        now = datetime(2027, 12, 18, 0, tzinfo=UTC)

    _assert_stage(ExchangeStage.DELIVERY, manifest=manifest, now=now)


@pytest.mark.parametrize("trigger", ["unlock", "campaign"])
def test_active_draw_reveal_day_unlock_or_campaign_is_final_stage(trigger: str) -> None:
    """Move to Reveal Day when the instant passes or its campaign sends."""
    manifest = sample_manifest()
    if trigger == "campaign":
        manifest = manifest.model_copy(
            update={
                "deliveries": {EmailCampaignKind.REVEAL_DAY: SENT_DELIVERY},
            }
        )
        now = datetime(2027, 12, 20, 0, tzinfo=UTC)
    else:
        now = datetime(2027, 12, 21, 18, 30, tzinfo=UTC)

    _assert_stage(ExchangeStage.REVEAL_DAY, manifest=manifest, now=now)


def test_dispatch_campaign_also_opens_dispatch_stage() -> None:
    """Treat a sent dispatch campaign as an early dispatch check-in."""
    manifest = sample_manifest().model_copy(
        update={"deliveries": {next(iter(DISPATCH_KINDS)): SENT_DELIVERY}}
    )

    _assert_stage(
        ExchangeStage.DISPATCH,
        manifest=manifest,
        now=datetime(2027, 12, 8, 0, tzinfo=UTC),
    )
