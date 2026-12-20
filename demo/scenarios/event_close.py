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
)

_GROUP = "9. Event close & Reveal Day"


async def _reveal_day(context: SeedContext) -> None:
    """Seed the completed Reveal Day board for today."""
    set_event_dates(context, dispatch_after=-7, reveal_after=0)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, True, True, True])


SCENARIOS = (
    ScenarioSpec(
        "reveal-day",
        "Reveal Day is today",
        _GROUP,
        "The reveal date is today. Every participant revealed and confirmed gift dispatch.",
        "Open the board, reveal one row, reveal all, and export names without delivery addresses.",
        ScenarioAction("Open Reveal Day board", "/pairings"),
        _reveal_day,
    ),
)
