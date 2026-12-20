"""Invitation and PIN-recovery starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    deliver_pin_recovery,
    demo_recovery_queue,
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


async def _recovery_delivered(context: SeedContext) -> None:
    """Deliver one real PIN recovery email for Participant 1."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await deliver_pin_recovery(context, manifest.entries[0].giver_id)


async def _recovery_expired(context: SeedContext) -> None:
    """Deliver an expired PIN link while leaving its recipient cooldown active."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    giver_id = manifest.entries[0].giver_id
    await deliver_pin_recovery(context, giver_id)
    await demo_recovery_queue(context).expire_pin_token(manifest, giver_id)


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
    ScenarioSpec(
        "pin-recovery-delivered",
        "PIN recovery email delivered",
        _GROUP,
        "Participant 1 has a one-time PIN recovery email in the local inbox.",
        "Open the recovery link, then reopen it to verify the same token cannot be used twice.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _recovery_delivered,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
        highlighted_giver_ids=("p_001",),
    ),
    ScenarioSpec(
        "pin-recovery-expired-and-cooldown",
        "Expired PIN link with active cooldown",
        _GROUP,
        "Participant 1 has an expired recovery link and a live request cooldown.",
        "Open the expired link, inspect the refusal, then wait or reset before "
        "requesting a new one.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _recovery_expired,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.PIN_RECOVERY,),
        highlighted_giver_ids=("p_001",),
    ),
)
