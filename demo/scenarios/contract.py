"""Typed contracts and shared helpers for local demo scenarios."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TypedDict

from backend.constants import (
    DISPATCH_KINDS,
    RECEIPT_KINDS,
    ROUTE_CHECK_IN_EMAIL,
    CheckInPurpose,
    EmailCampaignKind,
    RecoveryKind,
)
from backend.event import event_date_label
from backend.models.domain import DrawManifest, ParticipantInput
from backend.security.check_in_email import CheckInUpdateClaim, _serializer
from backend.security.crypto import decrypt_participant_pin
from backend.services.campaigns import build_campaign_batch, enforce_receipt_campaign_gate
from backend.services.email_worker import EmailQueueWorker, EmailWorkerCounts
from backend.services.mailer import PreparedEmail
from backend.services.matcher import generate_verified_draw
from backend.services.recovery import RecoveryMailer, prepare_recovery_message
from demo.database import DemoDatabase, DemoRecoveryQueue, build_demo_database
from demo.email import DemoEmailCategory, DemoEmailPlugin, DemoInboxMode
from demo.settings import DemoSettings, build_demo_settings


class ScenarioActionPayload(TypedDict):
    """One short first action shown by a scenario."""

    label: str
    path: str


@dataclass(frozen=True, slots=True)
class ScenarioAction:
    """A visitor action associated with one starting point."""

    label: str
    path: str

    def to_payload(self) -> ScenarioActionPayload:
        """Return a JSON-safe representation."""
        return {"label": self.label, "path": self.path}


class ScenarioPayload(TypedDict):
    """Public scenario metadata served by the demo controls."""

    id: str
    title: str
    group: str
    summary: str
    try_text: str
    sample_workbook: bool
    action: ScenarioActionPayload
    inbox_mode: str
    inbox_categories: list[str]
    auto_process: bool
    highlighted_giver_ids: list[str]


SeedFunction = Callable[["SeedContext"], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """One registered demo starting point and its asynchronous seeder."""

    scenario_id: str
    title: str
    group: str
    summary: str
    try_text: str
    action: ScenarioAction
    seed: SeedFunction
    sample_workbook: bool = False
    is_default: bool = False
    inbox_mode: DemoInboxMode = DemoInboxMode.EMPTY
    inbox_categories: tuple[DemoEmailCategory, ...] = ()
    auto_process: bool = True
    highlighted_giver_ids: tuple[str, ...] = ()

    def to_payload(self) -> ScenarioPayload:
        """Return zero-secret metadata for the demo scenario API."""
        return {
            "id": self.scenario_id,
            "title": self.title,
            "group": self.group,
            "summary": self.summary,
            "try_text": self.try_text,
            "sample_workbook": self.sample_workbook,
            "action": self.action.to_payload(),
            "inbox_mode": self.inbox_mode.value,
            "inbox_categories": [category.value for category in self.inbox_categories],
            "auto_process": self.auto_process,
            "highlighted_giver_ids": list(self.highlighted_giver_ids),
        }


class ParticipantPass(TypedDict):
    """A fictional participant's contact email and PIN pass without pairings."""

    giver_id: str
    name: str
    email: str
    pin: str


@dataclass(slots=True)
class SeedContext:
    """Owned database, settings, roster and extension state for one scenario seed."""

    settings: DemoSettings
    database: DemoDatabase
    participants: tuple[ParticipantInput, ...]
    today: date
    pbkdf2_iterations: int
    extra: dict[str, object] = field(default_factory=dict)

    async def participant_passes(
        self,
        manifest: DrawManifest | None = None,
    ) -> list[ParticipantPass]:
        """Decrypt only participant PIN blobs from the supplied or current draw."""
        manifest = manifest or await self.database.manifests.fetch_manifest()
        if manifest is None:
            return []
        master_key = self.settings.master_encryption_key.get_secret_value()

        async def decrypt(entry_index: int) -> ParticipantPass:
            """Decrypt one participant PIN entry for the pass list."""
            entry = manifest.entries[entry_index]
            if entry.pin_encrypted_blob is None:
                raise RuntimeError("The demo participant PIN vault is unavailable.")
            pin = await asyncio.to_thread(
                decrypt_participant_pin,
                entry.pin_encrypted_blob,
                master_key,
                draw_id=manifest.draw_id,
                giver_id=entry.giver_id,
                iterations=self.pbkdf2_iterations,
            )
            return {
                "giver_id": entry.giver_id,
                "name": entry.giver_name,
                "email": entry.giver_email,
                "pin": pin,
            }

        return list(
            await asyncio.gather(*(decrypt(index) for index in range(len(manifest.entries))))
        )


def build_seed_context(
    *,
    port: int,
    pbkdf2_iterations: int,
    today: date | None = None,
    scenario: ScenarioSpec | None = None,
) -> SeedContext:
    """Build one isolated context with the shared fictional six-person roster."""
    settings = build_demo_settings(port=port)
    email = DemoEmailPlugin(
        settings.portal_base_url,
        scenario_title=scenario.title if scenario else "Demo scenario",
        inbox_mode=scenario.inbox_mode if scenario else DemoInboxMode.EMPTY,
        inbox_categories=scenario.inbox_categories if scenario else (),
    )
    return SeedContext(
        settings=settings,
        database=build_demo_database(settings, pbkdf2_iterations=pbkdf2_iterations),
        participants=shared_roster(),
        today=today or datetime.now(UTC).date(),
        pbkdf2_iterations=pbkdf2_iterations,
        extra={"email": email},
    )


def shared_roster() -> tuple[ParticipantInput, ...]:
    """Return one fictional roster with varied gift hints and stable identities."""
    interests = (
        "Books and tea",
        "Music and puzzles",
        "Plants and stationery",
        "Board games and chocolate",
        "Sketching and coffee",
        "Travel guides and cooking",
    )
    avoid = ("Strong scents", "", "Breakable items", "", "Mugs", "Nuts")
    return tuple(
        ParticipantInput(
            giver_id=f"p_{index:03d}",
            name=f"Participant {index}",
            email=f"johndoe{index}@example.com",
            address=f"{100 + index} Example Street",
            phone=f"+91 90000 {index:05d}",
            interests=interests[index - 1],
            please_avoid=avoid[index - 1],
        )
        for index in range(1, 7)
    )


def set_event_dates(context: SeedContext, *, dispatch_after: int, reveal_after: int) -> None:
    """Set relative dates and refresh every derived event label before draw generation."""
    dispatch_date = context.today + timedelta(days=dispatch_after)
    reveal_date = context.today + timedelta(days=reveal_after)
    context.settings.dispatch_date = dispatch_date
    context.settings.reveal_date = reveal_date
    context.settings.event_title = f"{context.settings.event_name} {reveal_date.year}"
    context.settings.dispatch_date_label = event_date_label(dispatch_date)
    context.settings.reveal_date_label = event_date_label(reveal_date)


async def seed_registrations(context: SeedContext, *, registration_open: bool) -> None:
    """Persist the shared roster and chosen registration-open state."""
    repository = context.database.manifests
    await repository.set_registration_open(True)
    for participant in context.participants:
        await repository.add_registration(
            name=participant.name,
            email=participant.email,
            address=participant.address,
            phone=participant.phone,
            interests=participant.interests,
            please_avoid=participant.please_avoid,
        )
    await repository.set_registration_open(registration_open)


async def initialize_draw(context: SeedContext) -> DrawManifest:
    """Generate, verify and initialize a real encrypted draw."""
    bundle = await asyncio.to_thread(
        generate_verified_draw,
        context.participants,
        context.settings,
        pbkdf2_iterations=context.pbkdf2_iterations,
    )
    await context.database.manifests.initialize_manifest(bundle.manifest)
    return await _require_active_draw(context, "draw initialization")


def _scenario_timestamp(context: SeedContext, offset: int = 0) -> str:
    """Return a UTC timestamp relative to the scenario's fixed calendar day."""
    started = datetime.combine(context.today, datetime.min.time(), UTC)
    return (started + timedelta(seconds=offset)).isoformat()


async def _require_active_draw(context: SeedContext, operation: str) -> DrawManifest:
    """Return the active draw or fail explicitly when an operation requires one."""
    manifest = await context.database.manifests.fetch_manifest()
    if manifest is None:
        raise RuntimeError(f"The scenario requires an active draw for {operation}.")
    return manifest


async def reveal_participants(
    context: SeedContext,
    count: int,
    *,
    repeat_first: bool = False,
) -> DrawManifest:
    """Reveal the first participants, initializing a draw and optionally repeating the first."""
    manifest = await context.database.manifests.fetch_manifest()
    if manifest is None:
        manifest = await initialize_draw(context)
    target_ids = [entry.giver_id for entry in manifest.entries[:count]]
    if repeat_first and target_ids:
        target_ids.insert(0, target_ids[0])
    for index, giver_id in enumerate(target_ids):
        await context.database.manifests.record_reveal(
            giver_id,
            _scenario_timestamp(context, index),
        )
    saved = await context.database.manifests.fetch_manifest()
    if saved is None:
        raise RuntimeError("The scenario draw was not initialized.")
    return saved


async def seed_campaign_history(
    context: SeedContext,
    kind: EmailCampaignKind,
    giver_ids: Sequence[str],
) -> None:
    """Record acknowledged campaign provenance without retaining historical inbox mail."""
    manifest = await _require_active_draw(context, "campaign history")
    if kind in DISPATCH_KINDS:
        await context.database.manifests.mark_dispatch_requested(
            draw_id=manifest.draw_id,
            giver_ids=giver_ids,
            arrival_date_label=context.settings.reveal_date_label,
        )
        return
    if kind in RECEIPT_KINDS:
        await context.database.manifests.mark_receipt_requested(
            draw_id=manifest.draw_id,
            giver_ids=giver_ids,
            arrival_date_label=context.settings.reveal_date_label,
        )
        return
    raise ValueError(f"Campaign kind '{kind.value}' has no check-in provenance write.")


async def set_dispatch_answers(
    context: SeedContext,
    answers: Sequence[bool],
    *,
    start_at: int = 0,
) -> None:
    """Persist participant Yes/No answers from one stable roster offset."""
    manifest = await _require_active_draw(context, "dispatch answers")
    for index, answer in enumerate(answers, start=start_at):
        await context.database.manifests.record_dispatch_status(
            manifest.entries[index].giver_id,
            dispatched=answer,
            updated_at_iso=_scenario_timestamp(context, index),
        )


async def set_receipt_answers(context: SeedContext, answers: Sequence[bool]) -> None:
    """Persist participant gift-received answers through the direct repository."""
    manifest = await _require_active_draw(context, "receipt answers")
    for index, answer in enumerate(answers):
        await context.database.manifests.record_receipt_status(
            manifest.entries[index].giver_id,
            received=answer,
            updated_at_iso=_scenario_timestamp(context, index),
        )


async def send_check_in_update(context: SeedContext, giver_id: str) -> None:
    """Send one real combined dispatch/receipt refresh through the demo inbox."""
    manifest = await _require_active_draw(context, "combined check-in email")
    entry = next((item for item in manifest.entries if item.giver_id == giver_id), None)
    if entry is None:
        raise RuntimeError("The combined check-in participant is unavailable.")
    email = context.extra.get("email")
    if not isinstance(email, DemoEmailPlugin):
        raise RuntimeError("The scenario requires the built-in demo email inbox.")
    recovery = RecoveryMailer(context.settings, queue=None, email=email)
    sent = await recovery.resend_check_in_updates(manifest, entry, RecoveryKind.CHECK_IN)
    if not sent:
        raise RuntimeError("The combined check-in email was not sent.")


async def send_campaign(
    context: SeedContext,
    kind: EmailCampaignKind,
    *,
    giver_ids: Sequence[str] | None = None,
    include_revealed: bool = False,
    force_early: bool = False,
) -> None:
    """Send one campaign, enforcing the receipt gate unless force-early is set."""
    manifest = await _require_active_draw(context, "email campaign")
    if kind in RECEIPT_KINDS:
        enforce_receipt_campaign_gate(
            manifest,
            percent=context.settings.receipt_min_dispatched_percent,
            force=force_early,
        )
    email = context.extra.get("email")
    if not isinstance(email, DemoEmailPlugin):
        raise RuntimeError("The scenario requires the built-in demo email inbox.")
    batch = await build_campaign_batch(
        manifest=manifest,
        kind=kind,
        settings=context.settings,
        include_revealed=include_revealed,
        ordered_giver_ids=giver_ids,
        pbkdf2_iterations=context.pbkdf2_iterations,
    )
    sent_count = await email.send_messages([prepared for _, prepared in batch.named_emails])
    await batch.record_delivery(context.database.manifests, manifest.draw_id, sent_count)


async def queue_campaign(
    context: SeedContext,
    kind: EmailCampaignKind,
    *,
    giver_ids: Sequence[str] | None = None,
    include_revealed: bool = False,
) -> int:
    """Queue a real campaign without running a worker pass."""
    manifest = await _require_active_draw(context, "queued email campaign")
    targets = giver_ids or tuple(entry.giver_id for entry in manifest.entries)
    return await context.database.recovery_queue.enqueue_campaign(
        manifest,
        giver_ids=targets,
        kind=kind,
        arrival_date_label=context.settings.reveal_date_label,
        include_revealed=include_revealed,
    )


async def run_email_worker(
    context: SeedContext, *, retry_failed: bool = False
) -> EmailWorkerCounts:
    """Run one production worker pass into the scenario's bounded demo sink."""
    email = context.extra.get("email")
    if not isinstance(email, DemoEmailPlugin):
        raise RuntimeError("The scenario requires the built-in demo email inbox.")
    worker = EmailQueueWorker(
        context.settings,
        database=context.database,
        email=email,
        pbkdf2_iterations=context.pbkdf2_iterations,
    )
    return await worker.process(retry_failed=retry_failed)


async def deliver_pin_recovery(context: SeedContext, giver_id: str) -> None:
    """Queue and deliver one real one-time PIN recovery email."""
    manifest = await _require_active_draw(context, "PIN recovery delivery")
    if not await context.database.recovery_queue.enqueue(manifest, giver_id, RecoveryKind.PIN):
        raise RuntimeError("The PIN recovery intent could not be queued.")
    result = await run_email_worker(context)
    if result.sent != 1:
        raise RuntimeError("The PIN recovery email was not delivered.")


def demo_recovery_queue(context: SeedContext) -> DemoRecoveryQueue:
    """Return the concrete in-memory queue used by deterministic scenario aging."""
    queue = context.database.recovery_queue
    if not isinstance(queue, DemoRecoveryQueue):
        raise RuntimeError("The demo scenario requires the in-memory recovery queue.")
    return queue


async def send_expired_check_in_link(context: SeedContext, giver_id: str) -> None:
    """Render a production combined email with one deliberately expired signed link."""
    manifest = await _require_active_draw(context, "expired check-in email")
    entry = next((item for item in manifest.entries if item.giver_id == giver_id), None)
    if entry is None:
        raise RuntimeError("The expired check-in participant is unavailable.")
    original = prepare_recovery_message(
        context.settings,
        manifest,
        entry,
        RecoveryKind.CHECK_IN,
    )
    purposes = (CheckInPurpose.DISPATCH, CheckInPurpose.RECEIPT)
    claim = CheckInUpdateClaim(
        giver_id=giver_id,
        purposes=purposes,
        expires_at=int(time.time()) - 1,
    )
    token = _serializer(context.settings, manifest.draw_id).dumps(claim.model_dump(mode="json"))
    expired_link = f"{context.settings.email_portal_url(ROUTE_CHECK_IN_EMAIL)}#{token}"
    pattern = re.compile(r"https?://[^\s<>\"]+#[A-Za-z0-9_.-]+")
    if not pattern.search(original.plain_body):
        raise RuntimeError("The combined check-in template did not contain a signed link.")
    email = context.extra.get("email")
    if not isinstance(email, DemoEmailPlugin):
        raise RuntimeError("The scenario requires the built-in demo email inbox.")
    expired = PreparedEmail(
        to=original.to,
        subject=original.subject,
        plain_body=pattern.sub(expired_link, original.plain_body),
        html_body=pattern.sub(expired_link, original.html_body),
    )
    if await email.send_messages([expired]) != 1:
        raise RuntimeError("The expired check-in email was not delivered.")


async def mark_fallback(context: SeedContext, index: int) -> None:
    """Mark one participant as manually delivered through the repository commit path."""
    manifest = await _require_active_draw(context, "fallback delivery")
    await context.database.manifests.mark_fallback_sent(
        [manifest.entries[index].giver_id],
        _scenario_timestamp(context),
    )
