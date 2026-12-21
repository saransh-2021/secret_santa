"""Gift-receipt and check-in starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    seed_campaign_history,
    send_campaign,
    send_check_in_update,
    send_expired_check_in_link,
    set_dispatch_answers,
    set_event_dates,
    set_receipt_answers,
)

_GROUP = "7. Gift receipt & check-ins"


async def _receipt_gate_locked(context: SeedContext) -> None:
    """Seed one dispatch confirmation, below the receipt campaign threshold."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await set_dispatch_answers(context, [True])


async def _receipt_ready(context: SeedContext) -> None:
    """Seed exactly the dispatch confirmations required to unlock receipts."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await set_dispatch_answers(context, [True, True])


async def _receipt_delivered(context: SeedContext) -> None:
    """Deliver only receipt requests to the inbox after meeting the gate."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await seed_campaign_history(
        context,
        EmailCampaignKind.DISPATCH_REQUEST,
        [entry.giver_id for entry in manifest.entries],
    )
    await set_dispatch_answers(context, [True, True])
    await send_campaign(
        context,
        EmailCampaignKind.RECEIPT_REQUEST,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
    )


async def _receipt_progress(context: SeedContext) -> None:
    """Seed delivered receipts and mixed gift-receipt answers."""
    set_event_dates(context, dispatch_after=-2, reveal_after=5)
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await set_dispatch_answers(context, [True, True])
    await send_campaign(
        context,
        EmailCampaignKind.RECEIPT_REQUEST,
        giver_ids=tuple(giver_ids),
    )
    await set_receipt_answers(context, [True, True, False])


async def _forced_early(context: SeedContext) -> None:
    """Force receipt mail early after only one dispatch confirmation."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    giver_ids = tuple(entry.giver_id for entry in manifest.entries)
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await set_dispatch_answers(context, [True])
    await send_campaign(
        context,
        EmailCampaignKind.RECEIPT_REQUEST,
        giver_ids=giver_ids,
        force_early=True,
    )


async def _reminders_ready(context: SeedContext) -> None:
    """Seed historical receipt mail with four participants eligible for reminders."""
    set_event_dates(context, dispatch_after=-3, reveal_after=4)
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await set_dispatch_answers(context, [True, True])
    await seed_campaign_history(context, EmailCampaignKind.RECEIPT_REQUEST, giver_ids)
    await set_receipt_answers(context, [True, True, False])


async def _combined_check_ins(context: SeedContext) -> None:
    """Open dispatch and receipt together for the combined update-email flow."""
    set_event_dates(context, dispatch_after=-1, reveal_after=6)
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await set_dispatch_answers(context, [True, True], start_at=1)
    await seed_campaign_history(context, EmailCampaignKind.RECEIPT_REQUEST, giver_ids)
    await send_check_in_update(context, giver_ids[0])


async def _expired_link(context: SeedContext) -> None:
    """Preload one expired combined check-in link with open renewal choices."""
    set_event_dates(context, dispatch_after=-1, reveal_after=6)
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await seed_campaign_history(context, EmailCampaignKind.DISPATCH_REQUEST, giver_ids)
    await set_dispatch_answers(context, [True, True], start_at=1)
    await seed_campaign_history(context, EmailCampaignKind.RECEIPT_REQUEST, giver_ids)
    await send_expired_check_in_link(context, giver_ids[0])


SCENARIOS = (
    ScenarioSpec(
        "receipt-gate-locked",
        "Receipt send blocked: 1 confirmed",
        _GROUP,
        "Participant 1 has confirmed dispatch. The 30% receipt rule requires 2 "
        "confirmations, so the gate is still blocked.",
        "Open receipt requests: 1 confirmed, 2 required. The force option is an "
        "explicit override, not progress.",
        ScenarioAction("Open organizer actions", "/actions"),
        _receipt_gate_locked,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "receipt-forced-early",
        "Receipt request forced early",
        _GROUP,
        "One participant confirmed dispatch, and the organizer explicitly forced receipt mail.",
        "Inspect Latest Results, then open one receipt link and verify the force override.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _forced_early,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "receipt-request-ready",
        "Receipt send unlocked: 2 of 2",
        _GROUP,
        "Participants 1 and 2 confirmed dispatch, exactly meeting the 30% receipt gate.",
        "Send the receipt request to the demo inbox; no force override is needed.",
        ScenarioAction("Open organizer actions", "/actions"),
        _receipt_ready,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "receipt-emails-delivered",
        "Receipt emails received",
        _GROUP,
        "Six receipt check-ins are preloaded after exactly 2 dispatch confirmations "
        "unlocked the gate.",
        "Open one receipt email, follow its link, and confirm or defer receipt without a PIN.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _receipt_delivered,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "receipt-progress",
        "Receipt follow-up in progress",
        _GROUP,
        "Six receipt emails are preloaded: 2 received, 1 not received, and 3 unanswered.",
        "Compare a manual offline confirmation in Activity with the participant email flow; "
        "a submitted thank-you keeps the receipt status locked at Yes.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _receipt_progress,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "receipt-reminders-ready",
        "Receipt reminders ready to send",
        _GROUP,
        "Six receipt requests went out: 2 received, 1 not received, and 3 unanswered.",
        "Send receipt reminders in Actions and verify only the 4 unresolved recipients are queued.",
        ScenarioAction("Open organizer actions", "/actions"),
        _reminders_ready,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "combined-check-in-ready",
        "Combined check-in email received",
        _GROUP,
        "Participants 1 and 2 dispatched, then all six received a receipt request; "
        "Participant 1 also has one combined update email.",
        "Open the combined email: submit one check-in, then reopen the link for the "
        "remaining step.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _combined_check_ins,
        is_default=True,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.COMBINED,),
    ),
    ScenarioSpec(
        "expired-check-in-link",
        "Expired check-in link ready to renew",
        _GROUP,
        "Participant 1 has an expired combined check-in email while both updates remain open.",
        "Open the expired email, request renewal, and follow the fresh combined check-in link.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _expired_link,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.COMBINED,),
        highlighted_giver_ids=("p_001",),
    ),
)
