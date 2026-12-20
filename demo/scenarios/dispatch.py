"""Gift dispatch starting points for the local demo."""

from __future__ import annotations

from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    mark_fallback,
    request_dispatch,
    reveal_participants,
    set_dispatch_answers,
    set_event_dates,
)

_GROUP = "6. Gift dispatch"


async def _first_request(context: SeedContext) -> None:
    """Seed one reveal with no dispatch request yet."""
    set_event_dates(context, dispatch_after=4, reveal_after=11)
    await initialize_draw(context)
    await reveal_participants(context, 1)


async def _progress(context: SeedContext) -> None:
    """Seed mixed dispatch answers after every participant unwraps."""
    set_event_dates(context, dispatch_after=4, reveal_after=11)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, False])


async def _in_progress(context: SeedContext) -> None:
    """Seed mixed reveal, fallback and dispatch progress."""
    set_event_dates(context, dispatch_after=3, reveal_after=8)
    manifest = await initialize_draw(context)
    await reveal_participants(context, 3)
    await mark_fallback(context, 3)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await set_dispatch_answers(context, [True, True])


async def _sent(context: SeedContext) -> None:
    """Seed a draw where every participant has dispatched their gift."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, True, True, True])


SCENARIOS = (
    ScenarioSpec(
        "first-dispatch-request",
        "Before the first dispatch request",
        _GROUP,
        "One participant has revealed; no dispatch request or participant check-in exists yet.",
        "Unwrap again, then verify that downloading dispatch drafts alone does not open check-in.",
        ScenarioAction("Open participant portal", "/"),
        _first_request,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "dispatch-progress",
        "Dispatch answers in progress",
        _GROUP,
        "All six revealed: three answered Yes, one answered No, and two have not answered.",
        "Change one answer, then download reminders for the participants without a Yes answer.",
        ScenarioAction("Open participant portal", "/"),
        _progress,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "in-progress",
        "Mixed event progress",
        _GROUP,
        "Three revealed, two pending, one fallback sent, and two participants confirmed dispatch.",
        "Compare the overview totals with the unrevealed and undispatched exports.",
        ScenarioAction("Open organizer overview", ""),
        _in_progress,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "all-gifts-sent",
        "All gifts confirmed sent",
        _GROUP,
        "All six participants revealed and confirmed dispatch. Pairings remain hidden "
        "until opened.",
        "Check zero outstanding totals and confirm Actions has no eligible reminders.",
        ScenarioAction("Open organizer overview", ""),
        _sent,
    ),
)
