"""Draw initialization and initial invitation delivery for organizer commands."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from backend.cli.context import DatabaseBuilder, managed_database, managed_repository
from backend.cli.delivery import (
    CliUsageError,
    EmailPluginBuilder,
    OutlookDispatcher,
    ResolvedCliDelivery,
    announce_consumer_readiness,
    deliver_campaign_batch,
    resolve_init_draw_delivery,
)
from backend.constants import (
    INVITE_DIR,
    PBKDF2_ITERATIONS,
    CliInitDrawAction,
    CliMailTransport,
    EmailCampaignKind,
)
from backend.database import DatabasePlugin, ManifestRepository
from backend.email import EmailPlugin, OutlookAppFactory
from backend.services.campaigns import build_campaign_batch, enqueue_campaign_for_manifest
from backend.services.excel_io import generate_sample_template_bytes, read_participants_excel
from backend.services.matcher import DrawGenerationBundle, generate_verified_draw
from backend.services.progress import announce
from backend.settings import AppSettings


@dataclass(frozen=True, slots=True)
class InitDrawResult:
    """Draw identity, size, and delivery counts returned after initialization."""

    draw_id: str
    manifest_hash: str
    participant_count: int
    drafted_count: int = 0
    outlook_count: int = 0
    smtp_count: int = 0
    queued_count: int = 0


def validate_init_draw_options(
    *,
    delivery: ResolvedCliDelivery,
    output_dir: Path | None,
) -> None:
    """Raise for an output directory incompatible with queue or no-mail delivery."""
    if output_dir is not None and (delivery.is_queue or delivery.is_none):
        raise CliUsageError("--output-dir cannot be combined with queue or none delivery.")


async def _queue_initial_invites(
    *,
    bundle: DrawGenerationBundle,
    settings: AppSettings,
    force_reinitialize: bool,
    database: DatabasePlugin | None,
    repository: ManifestRepository | None,
    database_builder: DatabaseBuilder | None,
) -> InitDrawResult:
    if repository is not None and database is None:
        raise CliUsageError("Queue delivery requires a full database plugin.")
    async with managed_database(
        settings,
        database,
        database_builder=database_builder,
    ) as active_db:
        manifest = await active_db.manifests.initialize_manifest(
            bundle.manifest,
            force_reinitialize=force_reinitialize,
        )
        queued = await enqueue_campaign_for_manifest(
            manifest=manifest,
            queue=active_db.recovery_queue,
            kind=EmailCampaignKind.INVITES,
            settings=settings,
        )
    announce(f"Queued {queued.queued_count} invitation emails.")
    announce_consumer_readiness(settings)
    return InitDrawResult(
        draw_id=manifest.draw_id,
        manifest_hash=manifest.manifest_hash,
        participant_count=len(manifest.entries),
        queued_count=queued.queued_count,
    )


async def _deliver_initial_invites(
    *,
    bundle: DrawGenerationBundle,
    settings: AppSettings,
    delivery: ResolvedCliDelivery,
    output_dir: Path | None,
    force_reinitialize: bool,
    pbkdf2_iterations: int,
    database: DatabasePlugin | None,
    repository: ManifestRepository | None,
    database_builder: DatabaseBuilder | None,
    outlook_app_factory: OutlookAppFactory | None,
    email_plugin: EmailPlugin | None,
    email_plugin_builder: EmailPluginBuilder | None,
    outlook_dispatcher: OutlookDispatcher | None,
) -> InitDrawResult:
    async with managed_repository(
        settings,
        repository,
        database=database,
        database_builder=database_builder,
    ) as active_repository:
        manifest = await active_repository.initialize_manifest(
            bundle.manifest,
            force_reinitialize=force_reinitialize,
        )
        batch = await build_campaign_batch(
            manifest=manifest,
            kind=EmailCampaignKind.INVITES,
            settings=settings,
            pins_override=bundle.pins_by_giver_id,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        counts = await deliver_campaign_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=active_repository,
            output_dir=output_dir or INVITE_DIR,
            settings=settings,
            delivery=delivery,
            outlook_app_factory=outlook_app_factory,
            email_plugin=email_plugin,
            email_plugin_builder=email_plugin_builder,
            outlook_dispatcher=outlook_dispatcher,
        )
    announce(
        f"Invitation delivery complete: drafted={counts.drafted_count}, "
        f"outlook={counts.outlook_count}, smtp={counts.smtp_count}."
    )
    return InitDrawResult(
        draw_id=manifest.draw_id,
        manifest_hash=manifest.manifest_hash,
        participant_count=len(manifest.entries),
        drafted_count=counts.drafted_count,
        outlook_count=counts.outlook_count,
        smtp_count=counts.smtp_count,
    )


async def run_init_draw(
    *,
    excel_path: Path,
    settings: AppSettings,
    output_dir: Path | None = None,
    sheet_name: str | None = None,
    force: bool = False,
    force_reinitialize: bool = False,
    action: CliInitDrawAction | None = None,
    via: CliMailTransport | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    database: DatabasePlugin | None = None,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    email_plugin: EmailPlugin | None = None,
    database_builder: DatabaseBuilder | None = None,
    email_plugin_builder: EmailPluginBuilder | None = None,
    outlook_dispatcher: OutlookDispatcher | None = None,
) -> InitDrawResult:
    """Create a verified draw, apply invitation delivery, and return resulting counts."""
    effective_force = force or force_reinitialize
    delivery = resolve_init_draw_delivery(action=action, via=via, settings=settings)
    participants = await asyncio.to_thread(
        read_participants_excel,
        excel_path,
        sheet_name=sheet_name,
    )
    bundle = await asyncio.to_thread(
        generate_verified_draw,
        participants,
        settings,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    if delivery.is_queue:
        return await _queue_initial_invites(
            bundle=bundle,
            settings=settings,
            force_reinitialize=effective_force,
            database=database,
            repository=repository,
            database_builder=database_builder,
        )
    if delivery.is_none:
        async with managed_repository(
            settings,
            repository,
            database=database,
            database_builder=database_builder,
        ) as active_repository:
            manifest = await active_repository.initialize_manifest(
                bundle.manifest,
                force_reinitialize=effective_force,
            )
        return InitDrawResult(
            draw_id=manifest.draw_id,
            manifest_hash=manifest.manifest_hash,
            participant_count=len(manifest.entries),
        )
    return await _deliver_initial_invites(
        bundle=bundle,
        settings=settings,
        delivery=delivery,
        output_dir=output_dir,
        force_reinitialize=effective_force,
        pbkdf2_iterations=pbkdf2_iterations,
        database=database,
        repository=repository,
        database_builder=database_builder,
        outlook_app_factory=outlook_app_factory,
        email_plugin=email_plugin,
        email_plugin_builder=email_plugin_builder,
        outlook_dispatcher=outlook_dispatcher,
    )


def run_generate_template(out_path: Path) -> Path:
    """Write the participant workbook template and return the written path."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(generate_sample_template_bytes())
    announce(f"Participant template: {out_path}")
    return out_path
