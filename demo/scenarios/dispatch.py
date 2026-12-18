"""Gift dispatch starting points for the local demo."""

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
        "First dispatch request",
        _GROUP,
        "One participant revealed; no dispatch request exists yet.",
        "Unwrap again, then verify downloading drafts alone does not open dispatch check-in.",
        ScenarioAction("Open organizer actions", "/"),
        _first_request,
    ),
    ScenarioSpec(
        "dispatch-progress",
        "Dispatch progress & reminders",
        _GROUP,
        "Three answered Yes, one No, and two are unanswered.",
        "Change one answer, then download dispatch reminder drafts for the three without Yes.",
        ScenarioAction("Open participant portal", "/"),
        _progress,
    ),
)
