"""Organizer follow-up starting points for the local demo."""

from __future__ import annotations

from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    mark_fallback,
    reveal_participants,
    set_event_dates,
)

_GROUP = "5. Unwrap follow-up & fallback"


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
        "Queue reminders or download .zip .eml drafts in Actions; the .zip download sends nothing.",
        ScenarioAction("Open organizer actions", "/actions"),
        _reminders,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.UNWRAP_REMINDER,),
    ),
    ScenarioSpec(
        "manual-direct-reveal",
        "Manual fallback handoff",
        _GROUP,
        "Four participants revealed and two remain pending with no fallback sent yet.",
        "Queue a direct reveal or download .zip .eml drafts, then record one handoff explicitly.",
        ScenarioAction("Open organizer actions", "/actions"),
        _manual,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DIRECT_REVEAL,),
    ),
    ScenarioSpec(
        "deadline-fallback",
        "Dispatch deadline today",
        _GROUP,
        "Dispatch is due today. Five participants revealed and one remains pending.",
        "Queue a direct reveal or download .zip .eml drafts; a .zip alone changes no status.",
        ScenarioAction("Open organizer actions", "/actions"),
        _deadline,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DIRECT_REVEAL,),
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
