"""Invitation and participant starting points for the local demo."""

from __future__ import annotations

from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    request_dispatch,
    reveal_participants,
    set_event_dates,
)

_GROUP = "Invitations and participants"


async def _draw_ready(context: SeedContext) -> None:
    """Seed a verified draw with every participant pending."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    await initialize_draw(context)


async def _ready_to_unwrap(context: SeedContext) -> None:
    """Seed an open dispatch check-in with every participant pending."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])


async def _return_visit(context: SeedContext) -> None:
    """Seed a draw after one participant has unwrapped their match."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await reveal_participants(context, 1)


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
        "Check the proof, then download and inspect the invitation drafts in Actions.",
        ScenarioAction("Open organizer actions", "/actions"),
        _draw_ready,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.INVITE,),
    ),
    ScenarioSpec(
        "ready-to-unwrap",
        "Ready to unwrap and dispatch",
        _GROUP,
        "A verified draw exists. All six participants are pending and dispatch check-in is open.",
        "Copy a participant PIN, unwrap the match, and confirm gift dispatch.",
        ScenarioAction("Open participant portal", "/"),
        _ready_to_unwrap,
        is_default=True,
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "return-visit",
        "Return after first unwrap",
        _GROUP,
        "One participant has unwrapped once; dispatch check-in is open for all six.",
        "Open Participant 1 with the same PIN and confirm the reveal count increases.",
        ScenarioAction("Open participant portal", "/"),
        _return_visit,
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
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
