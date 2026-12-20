"""Gift dispatch starting points for the local demo."""

from __future__ import annotations

from demo.email import DemoEmailCategory, DemoInboxMode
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

_GROUP = "Gift dispatch"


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
)
