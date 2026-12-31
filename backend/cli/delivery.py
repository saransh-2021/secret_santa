"""Resolve organizer delivery choices and execute direct campaign batches."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from backend.constants import (
    CliInitDrawAction,
    CliMailAction,
    CliMailTransport,
    EmailPluginName,
    OutlookMode,
)
from backend.database import ManifestRepository
from backend.email import EmailPlugin, OutlookAppFactory, PartialDeliveryError
from backend.email.registry import build_email_plugin, resolve_portal_email_state
from backend.services.campaigns import CampaignBatch
from backend.services.mailer import (
    PreparedEmail,
    dispatch_messages_via_outlook,
    ensure_mail_allowed,
    safe_filename_slug,
    write_prepared_eml_files,
)
from backend.services.progress import announce, report
from backend.settings import AppSettings

EmailPluginBuilder = Callable[[EmailPluginName, AppSettings], EmailPlugin]
ConfirmPrompt = Callable[[str], bool]


def confirm_repeat_campaign(prompt: str) -> bool:
    """Prompt on standard input and accept only y or yes (default No)."""
    try:
        answer = input(prompt)
    except (EOFError, OSError):
        return False
    return answer.strip().lower() in {"y", "yes"}


class OutlookDispatcher(Protocol):
    """Dispatch prepared messages through configured Outlook automation."""

    async def __call__(
        self,
        messages: Sequence[PreparedEmail],
        *,
        settings: AppSettings,
        mode: OutlookMode,
        app_factory: OutlookAppFactory | None = None,
    ) -> int: ...


class CliUsageError(ValueError):
    """Raised for an invalid CLI option combination before state changes."""


@dataclass(frozen=True, slots=True)
class ResolvedCliDelivery:
    """Normalized action, transport, and Outlook mode for one CLI delivery."""

    action: CliMailAction | CliInitDrawAction
    via: CliMailTransport | None
    outlook_mode: OutlookMode

    @property
    def is_queue(self) -> bool:
        """Return whether delivery is durable queue submission."""
        return self.action in (CliMailAction.QUEUE, CliInitDrawAction.QUEUE)

    @property
    def is_none(self) -> bool:
        """Return whether mail delivery was explicitly disabled."""
        return self.action == CliInitDrawAction.NONE

    @property
    def smtp_send(self) -> bool:
        """Return whether this choice sends immediately through SMTP."""
        return (
            self.action in (CliMailAction.SEND, CliInitDrawAction.SEND)
            and self.via == CliMailTransport.SMTP
        )


@dataclass(frozen=True, slots=True)
class DirectDeliveryCounts:
    """Draft, Outlook, and SMTP counts returned by one direct delivery."""

    drafted_count: int = 0
    outlook_count: int = 0
    smtp_count: int = 0


def _resolve_default_delivery(settings: AppSettings) -> ResolvedCliDelivery:
    if settings.outlook_mode == OutlookMode.NONE:
        return ResolvedCliDelivery(
            CliInitDrawAction.DRAFT,
            CliMailTransport.LOCAL,
            OutlookMode.NONE,
        )
    if settings.outlook_mode == OutlookMode.DRAFTS:
        return ResolvedCliDelivery(
            CliInitDrawAction.DRAFT,
            CliMailTransport.OUTLOOK,
            OutlookMode.DRAFTS,
        )
    ensure_mail_allowed(settings)
    return ResolvedCliDelivery(
        CliInitDrawAction.SEND,
        CliMailTransport.OUTLOOK,
        OutlookMode.SEND,
    )


def _resolve_explicit_delivery(
    action: CliMailAction | CliInitDrawAction,
    via: CliMailTransport | None,
    settings: AppSettings,
) -> ResolvedCliDelivery:
    if action in (CliMailAction.DRAFT, CliInitDrawAction.DRAFT):
        if via in (None, CliMailTransport.LOCAL):
            return ResolvedCliDelivery(action, CliMailTransport.LOCAL, OutlookMode.NONE)
        if via == CliMailTransport.OUTLOOK:
            return ResolvedCliDelivery(action, CliMailTransport.OUTLOOK, OutlookMode.DRAFTS)
        raise CliUsageError("--action draft cannot use --via smtp.")

    if action in (CliMailAction.SEND, CliInitDrawAction.SEND):
        if via == CliMailTransport.OUTLOOK:
            ensure_mail_allowed(settings)
            return ResolvedCliDelivery(action, CliMailTransport.OUTLOOK, OutlookMode.SEND)
        if via == CliMailTransport.SMTP:
            ensure_mail_allowed(settings)
            return ResolvedCliDelivery(action, CliMailTransport.SMTP, OutlookMode.NONE)
        raise CliUsageError("--action send requires --via outlook or --via smtp.")

    if action in (CliMailAction.QUEUE, CliInitDrawAction.QUEUE):
        if via is not None:
            raise CliUsageError("--action queue cannot be combined with --via.")
        ensure_mail_allowed(settings)
        return ResolvedCliDelivery(action, None, OutlookMode.NONE)

    if via is not None:
        raise CliUsageError("--action none cannot be combined with --via.")
    return ResolvedCliDelivery(action, None, OutlookMode.NONE)


def resolve_mail_delivery(
    *,
    action: CliMailAction | None,
    via: CliMailTransport | None,
    settings: AppSettings,
) -> ResolvedCliDelivery:
    """Resolve campaign delivery or raise for an incompatible action and transport."""
    if action is None:
        if via is not None:
            raise CliUsageError("Specify --action when providing --via.")
        return _resolve_default_delivery(settings)
    return _resolve_explicit_delivery(action, via, settings)


def resolve_init_draw_delivery(
    *,
    action: CliInitDrawAction | None,
    via: CliMailTransport | None,
    settings: AppSettings,
) -> ResolvedCliDelivery:
    """Resolve invitation delivery, including the explicit no-mail draw path."""
    if action is None:
        if via is not None:
            raise CliUsageError("Specify --action when providing --via.")
        return _resolve_default_delivery(settings)
    return _resolve_explicit_delivery(action, via, settings)


async def deliver_campaign_batch(
    batch: CampaignBatch,
    *,
    draw_id: str,
    repository: ManifestRepository,
    output_dir: Path,
    settings: AppSettings,
    delivery: ResolvedCliDelivery,
    outlook_app_factory: OutlookAppFactory | None = None,
    email_plugin: EmailPlugin | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    outlook_dispatcher: OutlookDispatcher | None = None,
) -> DirectDeliveryCounts:
    """Write audit drafts, send when selected, record outcomes, and return counts."""
    if not batch.named_emails:
        if batch.previous is not None:
            await batch.record_delivery(repository, draw_id, 0)
        announce("No eligible recipients. No drafts written.")
        return DirectDeliveryCounts()

    run = f"{batch.kind}_{datetime.now(UTC):%Y%m%dT%H%M%SZ}_{uuid4().hex[:8]}"
    directory = output_dir / safe_filename_slug(draw_id) / run
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=False)
    drafted = await write_prepared_eml_files(batch.named_emails, directory)
    announce(f"Drafts: {directory}")

    outlook_count = 0
    smtp_count = 0
    if delivery.smtp_send:
        report("Connecting to SMTP")
        plugin = email_plugin or (email_plugin_builder or build_email_plugin)(
            EmailPluginName.SMTP,
            settings,
        )
        try:
            smtp_count = await plugin.send_messages(
                [prepared for _, prepared in batch.named_emails]
            )
        except PartialDeliveryError as partial:
            await batch.record_delivery(repository, draw_id, partial.sent, partial.failed)
            raise
        await batch.record_delivery(repository, draw_id, smtp_count)
    elif delivery.outlook_mode != OutlookMode.NONE:
        report("Connecting to Outlook")
        try:
            outlook_count = await (outlook_dispatcher or dispatch_messages_via_outlook)(
                [prepared for _, prepared in batch.named_emails],
                settings=settings,
                mode=delivery.outlook_mode,
                app_factory=outlook_app_factory,
            )
        except PartialDeliveryError as partial:
            await batch.record_delivery(repository, draw_id, partial.sent, partial.failed)
            raise
        if delivery.outlook_mode == OutlookMode.SEND:
            await batch.record_delivery(repository, draw_id, outlook_count)

    return DirectDeliveryCounts(len(drafted), outlook_count, smtp_count)


def consumer_readiness_hint(settings: AppSettings) -> str | None:
    """Return queue-consumer guidance when configured, otherwise return none."""
    return resolve_portal_email_state(settings).provider_note


def announce_consumer_readiness(settings: AppSettings) -> None:
    """Announce queue-consumer guidance when the active configuration provides it."""
    hint = consumer_readiness_hint(settings)
    if hint is not None:
        announce(hint)
