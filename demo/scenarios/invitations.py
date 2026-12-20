"""Invitation and PIN-recovery starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    initialize_draw,
    send_campaign,
    set_event_dates,
)

_GROUP = "3. Invitations & PIN recovery"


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
        "PIN recovery ready to request",
        _GROUP,
        "A verified draw exists and Participant 1 can request a one-time PIN recovery email.",
        "Choose Forgot PIN, request Participant 1's address, then check the inbox.",
        ScenarioAction("Open participant portal", "/forgot-pin"),
        _recovery_ready,
        inbox_mode=DemoInboxMode.PARTICIPANT,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
    ),
)
