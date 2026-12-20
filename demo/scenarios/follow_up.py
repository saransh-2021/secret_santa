"""Organizer follow-up starting points for the local demo."""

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

_GROUP = "Organizer follow-up"


async def _reminders(context: SeedContext) -> None:
    """Seed four reveals with two participants left for reminders."""
    set_event_dates(context, dispatch_after=5, reveal_after=10)
    await initialize_draw(context)
    await reveal_participants(context, 4)


async def _deadline(context: SeedContext) -> None:
    """Seed a dispatch deadline with one participant still pending."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    await initialize_draw(context)
    await reveal_participants(context, 5)


async def _manual(context: SeedContext) -> None:
    """Seed a draw ready for direct-reveal fallback."""
    set_event_dates(context, dispatch_after=2, reveal_after=9)
    await initialize_draw(context)
    await reveal_participants(context, 4)


async def _progress(context: SeedContext) -> None:
    """Seed mixed reveal, fallback and dispatch progress."""
    set_event_dates(context, dispatch_after=3, reveal_after=8)
    manifest = await initialize_draw(context)
    await reveal_participants(context, 3)
    await mark_fallback(context, 3)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await set_dispatch_answers(context, [True, True])


async def _correct(context: SeedContext) -> None:
    """Seed reveal and fallback states that can be corrected."""
    set_event_dates(context, dispatch_after=3, reveal_after=8)
    await initialize_draw(context)
    await reveal_participants(context, 1, repeat_first=True)
    await mark_fallback(context, 1)


SCENARIOS = (
    ScenarioSpec(
        "unwrap-reminders",
        "Two unwraps still pending",
        _GROUP,
        "Four participants have revealed their match and two remain pending.",
        "Download reminder drafts in Actions and verify only the two pending people are included.",
        ScenarioAction("Open organizer actions", "/actions"),
        _reminders,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.UNWRAP_REMINDER,),
    ),
    ScenarioSpec(
        "deadline-fallback",
        "Dispatch deadline today",
        _GROUP,
        "Dispatch is due today. Five participants revealed and one remains pending.",
        "Download the pending participant's direct-reveal draft or record a manual handoff.",
        ScenarioAction("Open organizer actions", "/actions"),
        _deadline,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DIRECT_REVEAL,),
    ),
    ScenarioSpec(
        "manual-direct-reveal",
        "Manual fallback handoff",
        _GROUP,
        "Four participants revealed and two remain pending with no fallback sent yet.",
        "Download the direct-reveal drafts, then record one manual fallback handoff in Actions.",
        ScenarioAction("Open organizer actions", "/actions"),
        _manual,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DIRECT_REVEAL,),
    ),
    ScenarioSpec(
        "in-progress",
        "Mixed event progress",
        _GROUP,
        "Three revealed, two pending, one fallback sent, and two participants confirmed dispatch.",
        "Compare the overview totals with the unrevealed and undispatched exports.",
        ScenarioAction("Open organizer overview", ""),
        _progress,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "correct-a-status",
        "Correct reveal or fallback status",
        _GROUP,
        "Participant 1 has revealed twice and Participant 2 has a sent fallback.",
        "Reset one reveal or revert the fallback in Actions without changing pairings or PINs.",
        ScenarioAction("Open organizer actions", "/actions"),
        _correct,
    ),
)
