"""Event-close starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    reveal_participants,
    seed_campaign_history,
    set_dispatch_answers,
    set_event_dates,
    set_receipt_answers,
)

_GROUP = "9. Event close & Reveal Day"


async def _completed_event(context: SeedContext) -> None:
    """Seed zero outstanding unwrap, dispatch and receipt totals."""
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True] * 6)
    await seed_campaign_history(context, EmailCampaignKind.RECEIPT_REQUEST, giver_ids)
    await set_receipt_answers(context, [True] * 6)


async def _all_received(context: SeedContext) -> None:
    """Prepare a completed event before Reveal Day."""
    set_event_dates(context, dispatch_after=-7, reveal_after=1)
    await _completed_event(context)


async def _reveal_day(context: SeedContext) -> None:
    """Seed a fully completed Reveal Day board for today."""
    set_event_dates(context, dispatch_after=-7, reveal_after=0)
    await _completed_event(context)


SCENARIOS = (
    ScenarioSpec(
        "all-gifts-received",
        "All gifts received",
        _GROUP,
        "Every participant revealed, dispatched, and confirmed receipt; all phase totals are zero.",
        "Verify every .xlsx export is available and no participant remains outstanding.",
        ScenarioAction("Open organizer overview", ""),
        _all_received,
    ),
    ScenarioSpec(
        "reveal-day",
        "Reveal Day is today",
        _GROUP,
        "The reveal date is today. Every participant revealed, dispatched, and confirmed receipt.",
        "Open the board, reveal one row, reveal all, and export names without delivery addresses.",
        ScenarioAction("Open Reveal Day board", "/pairings"),
        _reveal_day,
    ),
)
