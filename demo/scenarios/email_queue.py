"""Email queue and delivery-review starting points for the local demo."""

from __future__ import annotations

from backend.constants import EmailCampaignKind
from demo.email import DemoEmailCategory, DemoEmailPlugin, DemoInboxMode
from demo.scenarios.contract import (
    ScenarioAction,
    ScenarioSpec,
    SeedContext,
    demo_recovery_queue,
    initialize_draw,
    queue_campaign,
    reveal_participants,
    run_email_worker,
    set_event_dates,
)

_GROUP = "8. Email queue & delivery review"


async def _pending_worker_pass(context: SeedContext) -> None:
    """Queue six invitations behind a fresh but paused worker heartbeat."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await queue_campaign(context, EmailCampaignKind.INVITES)
    await context.database.recovery_queue.check_in(manifest)


async def _offline_worker(context: SeedContext) -> None:
    """Queue six invitations with an intentionally stale worker heartbeat."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await queue_campaign(context, EmailCampaignKind.INVITES)
    await demo_recovery_queue(context).age_worker_check(manifest, seconds=10_000)


async def _skipped_after_unwrap(context: SeedContext) -> None:
    """Queue reminders, then reveal Participant 1 before send-time eligibility."""
    set_event_dates(context, dispatch_after=5, reveal_after=10)
    await initialize_draw(context)
    await queue_campaign(context, EmailCampaignKind.REMINDERS)
    await reveal_participants(context, 1)


async def _partial_failure(context: SeedContext) -> None:
    """Deliver four invitation jobs and retain two confirmed worker failures."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await queue_campaign(context, EmailCampaignKind.INVITES)
    email = context.extra.get("email")
    if not isinstance(email, DemoEmailPlugin):
        raise RuntimeError("The scenario requires the built-in demo email inbox.")
    failed = {entry.giver_email for entry in manifest.entries[-2:]}
    for recipient in failed:
        email.set_failure(recipient, enabled=True)
    try:
        result = await run_email_worker(context)
    finally:
        for recipient in failed:
            email.set_failure(recipient, enabled=False)
    if result.sent != 4 or result.failed != 2:
        raise RuntimeError("The partial campaign outcome did not match the scenario.")


async def _needs_review(context: SeedContext) -> None:
    """Expire one claimed invitation lease into organizer review state."""
    set_event_dates(context, dispatch_after=7, reveal_after=14)
    manifest = await initialize_draw(context)
    await queue_campaign(
        context,
        EmailCampaignKind.INVITES,
        giver_ids=(manifest.entries[0].giver_id,),
    )
    jobs = await context.database.recovery_queue.ready_jobs(manifest, retry_failed=False)
    if len(jobs) != 1:
        raise RuntimeError("The review scenario requires exactly one queued invitation.")
    claim = await context.database.recovery_queue.claim(jobs[0], retry_failed=False)
    if claim is None:
        raise RuntimeError("The invitation review lease could not be claimed.")
    await demo_recovery_queue(context).expire_claim(claim)


SCENARIOS = (
    ScenarioSpec(
        "queue-pending-worker-pass",
        "Queue ready for one worker pass",
        _GROUP,
        "Six invitation jobs are pending behind a fresh worker heartbeat.",
        "Inspect the pending queue, then run one worker pass from the demo inbox.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _pending_worker_pass,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.INVITE,),
        auto_process=False,
    ),
    ScenarioSpec(
        "queue-worker-offline",
        "Queue waiting on a stale worker",
        _GROUP,
        "Six invitation jobs are pending and the last worker check-in is stale.",
        "Open Actions to inspect the offline warning, then run one worker pass.",
        ScenarioAction("Open organizer actions", "/actions"),
        _offline_worker,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.INVITE,),
        auto_process=False,
    ),
    ScenarioSpec(
        "queue-skipped-after-unwrap",
        "Queued reminder becomes ineligible",
        _GROUP,
        "A reminder batch is pending; Participant 1 unwraps before the worker runs.",
        "Run the worker pass and verify Participant 1 is skipped while five receive reminders.",
        ScenarioAction("Open demo inbox", "/__demo/inbox"),
        _skipped_after_unwrap,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.UNWRAP_REMINDER,),
        auto_process=False,
        highlighted_giver_ids=("p_001",),
    ),
    ScenarioSpec(
        "campaign-partial-failure-retry",
        "Partial invitation failure with retry",
        _GROUP,
        "Four invitation emails were delivered and two are confirmed failed.",
        "Inspect the failed targets, then retry the failed campaign pass in Actions or the inbox.",
        ScenarioAction("Open organizer actions", "/actions"),
        _partial_failure,
        inbox_mode=DemoInboxMode.PRELOADED,
        inbox_categories=(DemoEmailCategory.INVITE,),
        auto_process=False,
    ),
    ScenarioSpec(
        "email-outcome-needs-review",
        "Email outcome needs organizer review",
        _GROUP,
        "One invitation lease expired after send, so the outcome needs a mark-sent or "
        "retry decision.",
        "Open Actions and resolve the uncertain outcome without automatically resending it.",
        ScenarioAction("Open organizer actions", "/actions"),
        _needs_review,
        inbox_mode=DemoInboxMode.ORGANIZER,
        inbox_categories=(DemoEmailCategory.INVITE,),
        auto_process=False,
        highlighted_giver_ids=("p_001",),
    ),
)
