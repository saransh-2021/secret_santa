"""Queued and direct campaign delivery for an existing verified draw."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from backend.cli.context import (
    DatabaseBuilder,
    managed_database,
    managed_repository,
    require_manifest,
)
from backend.cli.delivery import (
    CliUsageError,
    EmailPluginBuilder,
    OutlookDispatcher,
    ResolvedCliDelivery,
    announce_consumer_readiness,
    deliver_campaign_batch,
    resolve_mail_delivery,
)
from backend.constants import (
    ARRIVAL_CAMPAIGN_KINDS,
    CAMPAIGN_DRAFT_DIRS,
    INVITE_DIR,
    PBKDF2_ITERATIONS,
    RECEIPT_KINDS,
    RETRY_DRAFTS_DIR,
    CliMailAction,
    CliMailTransport,
    EmailCampaignKind,
)
from backend.database import DatabasePlugin, ManifestRepository
from backend.email import EmailPlugin, OutlookAppFactory
from backend.models.domain import DrawManifest, UnrevealedExportRow
from backend.services.campaigns import (
    CampaignBatch,
    build_campaign_batch,
    build_retry_batch,
    enforce_receipt_campaign_gate,
    enqueue_campaign_for_manifest,
    retry_queued_campaign,
    validate_unrevealed_rows_for_manifest,
)
from backend.services.excel_io import read_unrevealed_excel
from backend.services.progress import announce
from backend.settings import AppSettings


@dataclass(frozen=True, slots=True)
class MailRunResult:
    """Campaign identity and draft, send, queue, and skip counts for one run."""

    draw_id: str
    kind: EmailCampaignKind
    action: CliMailAction
    via: CliMailTransport | None
    drafted_count: int = 0
    outlook_count: int = 0
    smtp_count: int = 0
    queued_count: int = 0
    skipped_count: int = 0


def validate_mail_options(
    *,
    kind: EmailCampaignKind,
    delivery: ResolvedCliDelivery,
    retry: bool = False,
    arrival_date: str | None = None,
    include_revealed: bool = False,
    force: bool = False,
    unrevealed_excel_path: Path | None = None,
    invites_dir: Path | None = None,
    output_dir: Path | None = None,
) -> None:
    """Raise when campaign, retry, path, or delivery options are incompatible."""
    if arrival_date is not None and (kind not in ARRIVAL_CAMPAIGN_KINDS or retry):
        raise CliUsageError("--arrival-date is not valid for this campaign.")
    if include_revealed and (kind != EmailCampaignKind.REMINDERS or retry):
        raise CliUsageError("--include-revealed is valid only for a new reminder campaign.")
    if force and kind not in RECEIPT_KINDS:
        raise CliUsageError("--force is valid only for gift-receipt campaigns.")
    if unrevealed_excel_path is not None and (
        kind not in {EmailCampaignKind.REMINDERS, EmailCampaignKind.UNREVEALED_FALLBACK} or retry
    ):
        raise CliUsageError("--unrevealed-file is not valid for this campaign.")
    if invites_dir is not None and (
        kind not in {EmailCampaignKind.INVITES, EmailCampaignKind.REMINDERS}
        or delivery.is_queue
        or retry
    ):
        raise CliUsageError("--invites-dir is not valid for this campaign.")
    if output_dir is not None and delivery.is_queue:
        raise CliUsageError("--output-dir cannot be combined with queue delivery.")


def _resolve_unrevealed_targets(
    imported_rows: Sequence[UnrevealedExportRow] | None,
    manifest: DrawManifest,
) -> tuple[set[str] | None, Sequence[str] | None]:
    if imported_rows is None:
        return None, None
    ordered_ids = validate_unrevealed_rows_for_manifest(imported_rows, manifest)
    return set(ordered_ids), ordered_ids


async def _run_queued_mail(
    *,
    kind: EmailCampaignKind,
    settings: AppSettings,
    delivery: ResolvedCliDelivery,
    retry: bool,
    arrival_date: str | None,
    include_revealed: bool,
    force: bool,
    imported_rows: Sequence[UnrevealedExportRow] | None,
    database: DatabasePlugin | None,
    repository: ManifestRepository | None,
    database_builder: DatabaseBuilder | None,
) -> MailRunResult:
    if repository is not None and database is None:
        raise CliUsageError("Queue delivery requires a full database plugin.")
    async with managed_database(
        settings,
        database,
        database_builder=database_builder,
    ) as active_db:
        manifest = await require_manifest(active_db.manifests, refresh=True)
        if retry:
            queued = await retry_queued_campaign(
                manifest=manifest,
                queue=active_db.recovery_queue,
                kind=kind,
                settings=settings,
                retry_at=None,
                force_early=force,
            )
        else:
            candidate_ids, ordered_ids = _resolve_unrevealed_targets(imported_rows, manifest)
            queued = await enqueue_campaign_for_manifest(
                manifest=manifest,
                queue=active_db.recovery_queue,
                kind=kind,
                settings=settings,
                arrival_date=arrival_date,
                include_revealed=include_revealed,
                force_early=force,
                candidate_giver_ids=candidate_ids,
                ordered_giver_ids=ordered_ids,
            )
    announce(f"Queued {queued.queued_count} '{kind.value}' emails.")
    announce_consumer_readiness(settings)
    return MailRunResult(
        draw_id=manifest.draw_id,
        kind=kind,
        action=CliMailAction(delivery.action.value),
        via=delivery.via,
        queued_count=queued.queued_count,
        skipped_count=queued.skipped_count,
    )


async def _build_direct_mail_batch(
    *,
    manifest: DrawManifest,
    kind: EmailCampaignKind,
    settings: AppSettings,
    retry: bool,
    arrival_date: str | None,
    include_revealed: bool,
    imported_rows: Sequence[UnrevealedExportRow] | None,
    invites_dir: Path | None,
    pbkdf2_iterations: int,
) -> CampaignBatch | None:
    if retry:
        return await build_retry_batch(
            manifest,
            kind,
            settings,
            pbkdf2_iterations=pbkdf2_iterations,
        )
    candidate_ids, ordered_ids = _resolve_unrevealed_targets(imported_rows, manifest)
    resolved_invites_dir = (
        invites_dir
        if invites_dir is not None
        else (
            INVITE_DIR if kind in {EmailCampaignKind.INVITES, EmailCampaignKind.REMINDERS} else None
        )
    )
    return await build_campaign_batch(
        manifest=manifest,
        kind=kind,
        settings=settings,
        arrival_date_label=arrival_date,
        include_revealed=include_revealed,
        invites_dir=resolved_invites_dir,
        candidate_giver_ids=candidate_ids,
        ordered_giver_ids=ordered_ids,
        pbkdf2_iterations=pbkdf2_iterations,
    )


async def _run_direct_mail(
    *,
    kind: EmailCampaignKind,
    settings: AppSettings,
    delivery: ResolvedCliDelivery,
    retry: bool,
    arrival_date: str | None,
    include_revealed: bool,
    force: bool,
    imported_rows: Sequence[UnrevealedExportRow] | None,
    invites_dir: Path | None,
    output_dir: Path | None,
    pbkdf2_iterations: int,
    database: DatabasePlugin | None,
    repository: ManifestRepository | None,
    outlook_app_factory: OutlookAppFactory | None,
    email_plugin: EmailPlugin | None,
    database_builder: DatabaseBuilder | None,
    email_plugin_builder: EmailPluginBuilder | None,
    outlook_dispatcher: OutlookDispatcher | None,
) -> MailRunResult:
    effective_action = CliMailAction(delivery.action.value)
    async with managed_repository(
        settings,
        repository,
        database=database,
        database_builder=database_builder,
    ) as active_repository:
        manifest = await require_manifest(active_repository, refresh=retry)
        if kind in RECEIPT_KINDS:
            enforce_receipt_campaign_gate(
                manifest,
                percent=settings.receipt_min_dispatched_percent,
                force=force,
            )
        target_dir = (
            output_dir
            if output_dir is not None
            else (RETRY_DRAFTS_DIR if retry else CAMPAIGN_DRAFT_DIRS[kind])
        )
        batch = await _build_direct_mail_batch(
            manifest=manifest,
            kind=kind,
            settings=settings,
            retry=retry,
            arrival_date=arrival_date,
            include_revealed=include_revealed,
            imported_rows=imported_rows,
            invites_dir=invites_dir,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        if batch is None:
            announce("No recorded failures for this campaign.")
            return MailRunResult(
                draw_id=manifest.draw_id,
                kind=kind,
                action=effective_action,
                via=delivery.via,
            )
        counts = await deliver_campaign_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=active_repository,
            output_dir=target_dir,
            settings=settings,
            delivery=delivery,
            outlook_app_factory=outlook_app_factory,
            email_plugin=email_plugin,
            email_plugin_builder=email_plugin_builder,
            outlook_dispatcher=outlook_dispatcher,
        )
    announce(
        f"Campaign complete: drafted={counts.drafted_count}, "
        f"outlook={counts.outlook_count}, smtp={counts.smtp_count}, "
        f"skipped={batch.skipped_count}."
    )
    return MailRunResult(
        draw_id=manifest.draw_id,
        kind=kind,
        action=effective_action,
        via=delivery.via,
        drafted_count=counts.drafted_count,
        outlook_count=counts.outlook_count,
        smtp_count=counts.smtp_count,
        skipped_count=batch.skipped_count,
    )


async def run_mail(
    *,
    kind: EmailCampaignKind,
    settings: AppSettings,
    action: CliMailAction | None = None,
    via: CliMailTransport | None = None,
    retry: bool = False,
    arrival_date: str | None = None,
    include_revealed: bool = False,
    force: bool = False,
    unrevealed_excel_path: Path | None = None,
    invites_dir: Path | None = None,
    output_dir: Path | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    database: DatabasePlugin | None = None,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    email_plugin: EmailPlugin | None = None,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    outlook_dispatcher: OutlookDispatcher | None = None,
) -> MailRunResult:
    """Run one queued or direct campaign and return its delivery counts."""
    delivery = resolve_mail_delivery(action=action, via=via, settings=settings)
    validate_mail_options(
        kind=kind,
        delivery=delivery,
        retry=retry,
        arrival_date=arrival_date,
        include_revealed=include_revealed,
        force=force,
        unrevealed_excel_path=unrevealed_excel_path,
        invites_dir=invites_dir,
        output_dir=output_dir,
    )
    imported_rows = (
        await asyncio.to_thread(read_unrevealed_excel, unrevealed_excel_path)
        if unrevealed_excel_path is not None
        else None
    )
    if delivery.is_queue:
        return await _run_queued_mail(
            kind=kind,
            settings=settings,
            delivery=delivery,
            retry=retry,
            arrival_date=arrival_date,
            include_revealed=include_revealed,
            force=force,
            imported_rows=imported_rows,
            database=database,
            repository=repository,
            database_builder=database_builder,
        )
    return await _run_direct_mail(
        kind=kind,
        settings=settings,
        delivery=delivery,
        retry=retry,
        arrival_date=arrival_date,
        include_revealed=include_revealed,
        force=force,
        imported_rows=imported_rows,
        invites_dir=invites_dir,
        output_dir=output_dir,
        pbkdf2_iterations=pbkdf2_iterations,
        database=database,
        repository=repository,
        outlook_app_factory=outlook_app_factory,
        email_plugin=email_plugin,
        database_builder=database_builder,
        email_plugin_builder=email_plugin_builder,
        outlook_dispatcher=outlook_dispatcher,
    )
