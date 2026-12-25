"""Participant unwrap starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    reveal_participants,
    seed_campaign_history,
    set_event_dates,
)

_GROUP = "4. Participant unwrap"


async def _ready_to_unwrap(context: SeedContext) -> None:
    """Seed an open dispatch check-in with every participant pending."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )


async def _return_visit(context: SeedContext) -> None:
    """Seed a draw after one participant has unwrapped their match."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await reveal_participants(context, 1)


SCENARIOS = (
    ScenarioSpec(
        "ready-to-unwrap",
        "Unwrap your gift and confirm delivery",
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
        highlighted_giver_ids=("p_001",),
    ),
)
