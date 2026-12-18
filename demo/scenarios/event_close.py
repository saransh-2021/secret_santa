"""Event-close starting points for the local demo."""

from __future__ import annotations

from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    request_dispatch,
    reveal_participants,
    set_dispatch_answers,
    set_event_dates,
)

_GROUP = "Event close"


async def _sent(context: SeedContext) -> None:
    """Seed a draw where every participant has dispatched their gift."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, True, True, True])


async def _reveal_day(context: SeedContext) -> None:
    """Seed the completed Reveal Day board for today."""
    set_event_dates(context, dispatch_after=-7, reveal_after=0)
    context.settings.reveal_day_pairings_enabled = True
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, True, True, True])


SCENARIOS = (
    ScenarioSpec(
        "all-gifts-sent",
        "All gifts sent",
        _GROUP,
        "Everyone revealed and dispatched while pairings remain hidden.",
        "Check zero outstanding counts and empty reminder eligibility.",
        ScenarioAction("Open organizer overview", "/"),
        _sent,
    ),
    ScenarioSpec(
        "reveal-day",
        "Reveal Day",
        _GROUP,
        "Every gift is sent and the Reveal Day board is enabled for today.",
        "Reveal one row, reveal all, and export pairings without delivery addresses.",
        ScenarioAction("Open Reveal Day board", "/"),
        _reveal_day,
    ),
)
