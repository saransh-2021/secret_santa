"""Email inbox and gift-receipt starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    request_dispatch,
    request_receipt,
    send_campaign,
    send_check_in_update,
    set_dispatch_answers,
    set_event_dates,
    set_receipt_answers,
)

_GROUP = "Email and gift receipt"


async def _invites_delivered(context: SeedContext) -> None:
    """Send the full invitation campaign into the built-in demo inbox."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await send_campaign(
        context,
        EmailCampaignKind.INVITES,
        giver_ids=tuple(entry.giver_id for entry in manifest.entries),
    )


async def _recovery_ready(context: SeedContext) -> None:
    """Prepare a draw whose participant can request a PIN email."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    await initialize_draw(context)


async def _receipt_gate_locked(context: SeedContext) -> None:
    """Seed one dispatch confirmation, below the receipt campaign threshold."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await set_dispatch_answers(context, [True])


async def _receipt_ready(context: SeedContext) -> None:
    """Seed exactly the dispatch confirmations required to unlock receipts."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
    await set_dispatch_answers(context, [True, True])


async def _receipt_delivered(context: SeedContext) -> None:
    """Deliver only receipt requests to the inbox after meeting the gate."""
    set_event_dates(context, dispatch_after=0, reveal_after=7)
    manifest = await initialize_draw(context)
    await request_dispatch(context, [entry.giver_id for entry in manifest.entries])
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
    await request_dispatch(context, giver_ids)
    await set_dispatch_answers(context, [True, True])
    await send_campaign(
        context,
        EmailCampaignKind.RECEIPT_REQUEST,
        giver_ids=tuple(giver_ids),
    )
    await set_receipt_answers(context, [True, True, False])


async def _combined_check_ins(context: SeedContext) -> None:
    """Open dispatch and receipt together for the combined update-email flow."""
    set_event_dates(context, dispatch_after=-1, reveal_after=6)
    manifest = await initialize_draw(context)
    giver_ids = [entry.giver_id for entry in manifest.entries]
    await request_dispatch(context, giver_ids)
    await request_receipt(context, giver_ids)
    await send_check_in_update(context, giver_ids[0])


SCENARIOS = (
    ScenarioSpec(
        "invitation-emails-delivered",
        "Invitation emails delivered",
        _GROUP,
        "Six real invite emails are waiting in the local demo inbox with participant PINs.",
        "Open the demo inbox, inspect one invitation, then use its PIN in the participant portal.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _invites_delivered,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.INVITE,),
    ),
    ScenarioSpec(
        "pin-recovery-email-ready",
        "PIN recovery email ready",
        _GROUP,
        "A verified draw exists and Participant 1 can request a one-time PIN recovery email.",
        "Choose Forgot PIN, request Participant 1's address, then check the inbox.",
        ScenarioAction("Open participant portal", "/forgot-pin"),
        _recovery_ready,
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
    ),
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
        "Open an unanswered email and compare the Activity counts after confirming.",
        ScenarioAction("Open participant portal", "/"),
        _receipt_progress,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.RECEIPT,),
    ),
    ScenarioSpec(
        "combined-check-in-ready",
        "Combined check-in email received",
        _GROUP,
        "Participant 1 has one combined dispatch-and-receipt update email; other mail is excluded.",
        "Open the combined email and follow its single update link through both check-ins.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _combined_check_ins,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.COMBINED,),
    ),
)
