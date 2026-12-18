"""Invitation and participant starting points for the local demo."""

from __future__ import annotations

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
    """Enable pairing edits and seed a verified draw."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    context.settings.pairing_swaps_enabled = True
    await initialize_draw(context)


SCENARIOS = (
    ScenarioSpec(
        "draw-ready",
        "Draw ready to announce",
        _GROUP,
        "A verified draw has six pending participants.",
        "Check the proof and download invitation drafts.",
        ScenarioAction("Open organizer actions", "/"),
        _draw_ready,
    ),
    ScenarioSpec(
        "ready-to-unwrap",
        "Ready to unwrap",
        _GROUP,
        "Six participants are pending and dispatch check-in is open.",
        "Copy a participant PIN, unwrap the match, and confirm gift dispatch.",
        ScenarioAction("Open participant portal", "/"),
        _ready_to_unwrap,
        is_default=True,
    ),
    ScenarioSpec(
        "return-visit",
        "Return visit",
        _GROUP,
        "One participant has already unwrapped once.",
        "Open the same match again and compare the updated reveal count.",
        ScenarioAction("Open participant portal", "/"),
        _return_visit,
    ),
    ScenarioSpec(
        "adjust-pairings",
        "Adjust pairings",
        _GROUP,
        "A verified draw is eligible for a three-giver rotation.",
        "Preview and confirm a pairing rotation, then check the new proof.",
        ScenarioAction("Open pairing editor", "/"),
        _adjust_pairings,
    ),
)
