"""Gift dispatch starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    mark_fallback,
    reveal_participants,
    seed_campaign_history,
    send_campaign,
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
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, False])


async def _in_progress(context: SeedContext) -> None:
    """Seed mixed reveal, fallback and dispatch progress."""
    set_event_dates(context, dispatch_after=3, reveal_after=8)
    manifest = await initialize_draw(context)
    await reveal_participants(context, 3)
    await mark_fallback(context, 3)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await set_dispatch_answers(context, [True, True])


async def _dispatch_delivered(context: SeedContext) -> None:
    """Deliver six standalone dispatch check-in emails."""
    set_event_dates(context, dispatch_after=4, reveal_after=11)
    manifest = await initialize_draw(context)
    await send_campaign(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
    )


async def _sent(context: SeedContext) -> None:
    """Seed a draw where every participant has dispatched their gift."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await reveal_participants(context, 6)
    await set_dispatch_answers(context, [True, True, True, True, True, True])


SCENARIOS = (
    ScenarioSpec(
        "first-dispatch-request",
        "Before the first dispatch request",
        _GROUP,
        "One participant has revealed; no dispatch request or participant check-in exists yet.",
        "Queue dispatch mail or download .zip .eml drafts; the .zip alone does not open check-in.",
        ScenarioAction("Open organizer actions", "/actions"),
        _first_request,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
    ),
    ScenarioSpec(
        "dispatch-emails-delivered",
        "Dispatch email links delivered",
        _GROUP,
        "Six standalone dispatch check-in emails are preloaded for participant magic links.",
        "Open one link, preview the check-in, submit it, and test the renewal path after reuse.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _dispatch_delivered,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.DISPATCH,),
        highlighted_giver_ids=("p_001",),
    ),
    ScenarioSpec(
        "dispatch-progress",
        "Dispatch answers in progress",
        _GROUP,
        "All six revealed: three answered Yes, one answered No, and two have not answered.",
        "Try a manual update in Activity for an offline confirmation, then queue reminders or "
        "download .zip drafts; the organizer update skips redundant mail for confirmed "
        "participants.",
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
        "All six participants revealed and confirmed dispatch. Receipt check-ins are "
        "not open yet, and pairings remain hidden until opened.",
        "Confirm every gift is dispatched, then open receipt requests as the next phase.",
        ScenarioAction("Open organizer overview", ""),
        _sent,
    ),
)
