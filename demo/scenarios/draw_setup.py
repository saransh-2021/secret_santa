"""Draw and pairing-setup starting points for the local demo."""

from __future__ import annotations

from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    set_event_dates,
)

_GROUP = "2. Draw & pairing setup"


async def _draw_ready(context: SeedContext) -> None:
    """Seed a verified draw with every participant pending."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    await initialize_draw(context)


async def _adjust_pairings(context: SeedContext) -> None:
    """Seed a verified draw whose pending pairings can be edited."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    await initialize_draw(context)


SCENARIOS = (
    ScenarioSpec(
        "draw-ready",
        "Verified draw ready",
        _GROUP,
        "A verified draw exists. All six participants are pending and no dispatch request is open.",
        "Inspect the proof in Activity, then open Actions to queue invitations or download drafts.",
        ScenarioAction("Open organizer activity", "/activity"),
        _draw_ready,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.INVITE,),
    ),
    ScenarioSpec(
        "adjust-pairings",
        "Adjust pending pairings",
        _GROUP,
        "A verified draw exists and all six pending givers are eligible for a three-way rotation.",
        "Preview a rotation, confirm it, and check the updated proof and unchanged PINs.",
        ScenarioAction("Open pairing editor", "/pairing-editor"),
        _adjust_pairings,
    ),
)
