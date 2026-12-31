"""Organizer CLI for draw initialization, targeted unrevealed fallback drafts, and MFA setup."""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pyotp
from pydantic import ValidationError

from backend.constants import (
    BOOTSTRAP_ORGANIZER_USER_ID,
    DRAFT_STEMS,
    DRAFTS_DIR,
    INVITE_DIR,
    PARTICIPANT_TEMPLATE_PATH,
    PBKDF2_ITERATIONS,
    REMINDER_DIR,
    TOTP_ISSUER_NAME,
    UNREVEALED_DIR,
    AdminCheckInState,
    AppEnv,
    CheckInPurpose,
    DispatchCampaign,
    EmailCampaignKind,
    EmailPluginName,
    EmailWorkerPlugin,
    EnvironmentSettingName,
    OrganizerCommand,
    OrganizerRole,
    OutlookMode,
    ReceiptCampaign,
)
from backend.database import (
    DatabaseConfigurationError,
    DatabasePlugin,
    ManifestOverwriteError,
    ManifestRepository,
    ManifestStorageError,
    OrganizerUserConflictError,
    OrganizerUserExistsError,
    OrganizerUserNotFoundError,
    QueueUnavailableError,
    build_database,
)
from backend.email import (
    EmailConfigurationError,
    EmailTransportError,
    build_email_plugin,
)
from backend.env_report import SettingsReport, format_report, settings_report
from backend.models.domain import DrawManifest, EncryptedEntry, EnvironmentSettings
from backend.security.crypto import CryptoDecryptionError
from backend.security.organizer_credentials import normalize_organizer_username
from backend.services.campaigns import (
    CampaignBatch,
    ReceiptCampaignGateError,
    build_campaign_batch,
    build_retry_batch,
    enforce_receipt_campaign_gate,
    validate_unrevealed_rows_for_manifest,
)
from backend.services.email_worker import EmailQueueWorker
from backend.services.environment_settings import (
    load_runtime_environment_settings,
    refresh_runtime_settings,
    runtime_setting_value,
    save_runtime_environment_settings,
)
from backend.services.excel_io import (
    generate_sample_template_bytes,
    read_participants_excel,
    read_unrevealed_excel,
)
from backend.services.mailer import (
    OutlookAppFactory,
    PartialDeliveryError,
    SeedBlocksMailError,
    dispatch_messages_via_outlook,
    ensure_mail_allowed,
    safe_filename_slug,
    write_prepared_eml_files,
)
from backend.services.matcher import (
    UnsafeTestSeedError,
    ZeroKnowledgeProofError,
    generate_verified_draw,
)
from backend.services.organizer_users import (
    OrganizerOnboardingBundle,
    OrganizerSelfLockoutError,
    OrganizerUserValidationError,
    change_organizer_user_role,
    create_organizer_user,
    delete_organizer_user,
    list_organizer_users,
    reset_organizer_user_pin,
    rotate_organizer_user_mfa,
    set_organizer_user_enabled,
)
from backend.services.pairing_swaps import SwapError, confirm_swap, pairing_rows, plan_reroll
from backend.services.progress import announce, cli_progress, report
from backend.settings import AppSettings, get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InitDrawResult:
    """Non-sensitive summary of an init-draw execution."""

    draw_id: str
    manifest_hash: str
    participant_count: int
    drafted_count: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class SendRemindersResult:
    """Non-sensitive summary of an individualistic send-reminders execution."""

    draw_id: str
    drafted_count: int
    skipped_revealed_count: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class SendDispatchRemindersResult:
    """Non-sensitive summary of an urgent send-dispatch-reminders execution."""

    draw_id: str
    drafted_count: int
    skipped_dispatched_count: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class SendReceiptRemindersResult:
    """Non-sensitive summary of a gift-receipt campaign execution."""

    draw_id: str
    drafted_count: int
    skipped_received_count: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class _SendCheckInCampaignResult:
    """Internal result shared by dispatch and receipt command wrappers."""

    draw_id: str
    drafted_count: int
    skipped_count: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class SendUnrevealedResult:
    """Non-sensitive summary of a targeted send-unrevealed execution."""

    draw_id: str
    drafted_count: int
    skipped_already_revealed: int
    outlook_count: int = 0
    smtp_count: int = 0


@dataclass(frozen=True)
class SendCampaignResult:
    """Non-sensitive summary for one manual event campaign execution."""

    draw_id: str
    kind: EmailCampaignKind
    drafted_count: int
    outlook_count: int = 0
    smtp_count: int = 0


def _resolve_outlook_mode(
    explicit_mode: OutlookMode | None,
    settings: AppSettings,
    *,
    draft_only: bool,
) -> OutlookMode:
    """Pick the Outlook mode: none for draft-only, else the flag, else the setting."""
    if draft_only:
        return OutlookMode.NONE
    mode = explicit_mode if explicit_mode is not None else settings.outlook_mode
    if mode == OutlookMode.SEND:
        ensure_mail_allowed(settings)
    return mode


def _resolve_cli_outlook_mode(
    explicit_mode: OutlookMode | None,
    settings: AppSettings,
    *,
    draft_only: bool,
    smtp_send: bool,
) -> OutlookMode:
    """Resolve one mutually exclusive direct transport mode for organizer commands."""
    if smtp_send:
        if draft_only or explicit_mode is not None:
            raise ValueError("Choose exactly one email delivery mode.")
        ensure_mail_allowed(settings)
        return OutlookMode.NONE
    return _resolve_outlook_mode(explicit_mode, settings, draft_only=draft_only)


@asynccontextmanager
async def _managed_database(settings: AppSettings) -> AsyncGenerator[DatabasePlugin, None]:
    """Connect the configured plugin and always commit and disconnect on exit."""
    database = build_database(settings)
    try:
        await database.connect()
        await refresh_runtime_settings(settings, database)
        yield database
    finally:
        await database.disconnect()


@asynccontextmanager
async def _managed_repository(
    settings: AppSettings,
    repository: ManifestRepository | None,
) -> AsyncGenerator[ManifestRepository, None]:
    """Yield the caller's repository, or the configured plugin's for the command."""
    if repository is not None:
        yield repository
        return
    async with _managed_database(settings) as database:
        yield database.manifests


async def _require_manifest(repo: ManifestRepository) -> DrawManifest:
    """Fetch the active draw, or fail when none has been initialized."""
    manifest = await repo.fetch_manifest()
    if manifest is None:
        msg = "No active DrawManifest found in repository."
        raise RuntimeError(msg)
    return manifest


async def _deliver_cli_batch(
    batch: CampaignBatch,
    *,
    draw_id: str,
    repository: ManifestRepository,
    output_dir: Path,
    settings: AppSettings,
    effective_outlook: OutlookMode,
    outlook_app_factory: OutlookAppFactory | None,
    smtp_send: bool,
) -> tuple[int, int, int]:
    """Write .eml drafts, then optionally send through Outlook or SMTP."""
    if not batch.named_emails:
        if batch.previous is not None:
            await batch.record_delivery(repository, draw_id, 0)
        announce("No eligible recipients. No drafts written.")
        return 0, 0, 0
    run = f"{batch.kind}_{datetime.now(UTC):%Y%m%dT%H%M%SZ}_{uuid4().hex[:8]}"
    directory = output_dir / safe_filename_slug(draw_id) / run
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=False)
    drafted = await write_prepared_eml_files(batch.named_emails, directory)
    announce(f"Drafts: {directory}")
    outlook_count = 0
    smtp_count = 0
    if smtp_send:
        report("Connecting to SMTP")
        plugin = build_email_plugin(EmailPluginName.SMTP, settings)
        try:
            smtp_count = await plugin.send_messages(
                [prepared for _, prepared in batch.named_emails]
            )
        except PartialDeliveryError as partial:
            await batch.record_delivery(repository, draw_id, partial.sent, partial.failed)
            raise
        await batch.record_delivery(repository, draw_id, smtp_count)
    elif effective_outlook != OutlookMode.NONE:
        report("Connecting to Outlook")
        try:
            outlook_count = await dispatch_messages_via_outlook(
                [prepared for _, prepared in batch.named_emails],
                settings=settings,
                mode=effective_outlook,
                app_factory=outlook_app_factory,
            )
        except PartialDeliveryError as partial:
            await batch.record_delivery(repository, draw_id, partial.sent, partial.failed)
            raise
        if effective_outlook == OutlookMode.SEND:
            await batch.record_delivery(repository, draw_id, outlook_count)
    return len(drafted), outlook_count, smtp_count


async def run_init_draw(
    *,
    excel_path: Path,
    output_dir: Path,
    settings: AppSettings,
    sheet_name: str | None = None,
    force_reinitialize: bool = False,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> InitDrawResult:
    """Read Excel, run single-loop matcher + ZK self-test, save manifest, and draft/send mails."""
    report("Reading participants")
    participants = await asyncio.to_thread(
        read_participants_excel,
        excel_path,
        sheet_name=sheet_name,
    )
    report("Generating and verifying draw")
    effective_outlook = _resolve_cli_outlook_mode(
        outlook_mode, settings, draft_only=draft_only, smtp_send=smtp_send
    )
    bundle = await asyncio.to_thread(
        generate_verified_draw,
        participants,
        settings,
        pbkdf2_iterations=pbkdf2_iterations,
    )

    report("Saving draw")
    async with _managed_repository(settings, repository) as repo:
        await repo.initialize_manifest(bundle.manifest, force_reinitialize=force_reinitialize)

        batch = await build_campaign_batch(
            manifest=bundle.manifest,
            kind=EmailCampaignKind.INVITES,
            settings=settings,
            pins_override=bundle.pins_by_giver_id,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        drafted_count, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=bundle.manifest.draw_id,
            repository=repo,
            output_dir=output_dir,
            settings=settings,
            effective_outlook=effective_outlook,
            outlook_app_factory=outlook_app_factory,
            smtp_send=smtp_send,
        )

    announce(
        f"Initialized draw '{bundle.manifest.draw_id}' ({settings.app_env.value}) "
        f"for {len(participants)} participants | ZK Proof: PASSED | "
        f"Drafted {drafted_count} .eml files | "
        f"Outlook ({effective_outlook.value}): {outlook_count} | SMTP: {smtp_count}."
    )
    return InitDrawResult(
        draw_id=bundle.manifest.draw_id,
        manifest_hash=bundle.manifest.manifest_hash,
        participant_count=len(participants),
        drafted_count=drafted_count,
        outlook_count=outlook_count,
        smtp_count=smtp_count,
    )


async def run_send_campaign(
    *,
    output_dir: Path,
    kind: EmailCampaignKind,
    settings: AppSettings,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> SendCampaignResult:
    """Draft or send one Reveal Day announcement or grouped closing campaign."""
    if kind not in {EmailCampaignKind.REVEAL_DAY, EmailCampaignKind.EVENT_THANK_YOU}:
        raise ValueError("send-campaign supports only reveal_day and event_thank_you.")
    async with _managed_repository(settings, repository) as repo:
        manifest = await _require_manifest(repo)
        batch = await build_campaign_batch(
            manifest=manifest,
            kind=kind,
            settings=settings,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        effective_outlook = _resolve_cli_outlook_mode(
            outlook_mode, settings, draft_only=draft_only, smtp_send=smtp_send
        )
        drafted_count, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=repo,
            output_dir=output_dir,
            settings=settings,
            effective_outlook=effective_outlook,
            outlook_app_factory=outlook_app_factory,
            smtp_send=smtp_send,
        )
    announce(
        f"Processed {kind.value} for draw '{manifest.draw_id}': "
        f"drafted={drafted_count}, outlook_{effective_outlook.value}={outlook_count}, "
        f"smtp={smtp_count}."
    )
    return SendCampaignResult(
        draw_id=manifest.draw_id,
        kind=kind,
        drafted_count=drafted_count,
        outlook_count=outlook_count,
        smtp_count=smtp_count,
    )


async def run_send_unrevealed(
    *,
    unrevealed_excel_path: Path,
    output_dir: Path,
    settings: AppSettings,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
) -> SendUnrevealedResult:
    """Decrypt still-PENDING rows from unrevealed .xlsx and draft/send direct-reveal mails."""
    imported_rows = await asyncio.to_thread(read_unrevealed_excel, unrevealed_excel_path)
    async with _managed_repository(settings, repository) as repo:
        manifest = await _require_manifest(repo)
        ordered_ids = validate_unrevealed_rows_for_manifest(imported_rows, manifest)
        batch = await build_campaign_batch(
            manifest=manifest,
            kind=EmailCampaignKind.UNREVEALED_FALLBACK,
            settings=settings,
            ordered_giver_ids=ordered_ids,
            pbkdf2_iterations=pbkdf2_iterations,
        )

        effective_outlook = _resolve_cli_outlook_mode(
            outlook_mode, settings, draft_only=draft_only, smtp_send=smtp_send
        )
        drafted_count, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=repo,
            output_dir=output_dir,
            settings=settings,
            effective_outlook=effective_outlook,
            outlook_app_factory=outlook_app_factory,
            smtp_send=smtp_send,
        )

    announce(
        f"Processed unrevealed fallback for draw '{manifest.draw_id}': "
        f"drafted={drafted_count}, outlook_{effective_outlook.value}={outlook_count}, "
        f"smtp={smtp_count}, skipped_already_revealed={batch.skipped_count}."
    )
    return SendUnrevealedResult(
        draw_id=manifest.draw_id,
        drafted_count=drafted_count,
        skipped_already_revealed=batch.skipped_count,
        outlook_count=outlook_count,
        smtp_count=smtp_count,
    )


async def run_send_reminders(
    *,
    output_dir: Path,
    settings: AppSettings,
    unrevealed_excel_path: Path | None = None,
    invites_dir: Path | None = INVITE_DIR,
    include_revealed: bool = False,
    arrival_date_label: str | None = None,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SendRemindersResult:
    """Draft/send individualistic reminder emails without decrypting matches or altering status."""
    async with _managed_repository(settings, repository) as repo:
        manifest = await _require_manifest(repo)
        candidate_ids: set[str] | None = None
        if unrevealed_excel_path is not None:
            imported_rows = await asyncio.to_thread(read_unrevealed_excel, unrevealed_excel_path)
            candidate_ids = set(validate_unrevealed_rows_for_manifest(imported_rows, manifest))

        batch = await build_campaign_batch(
            manifest=manifest,
            kind=EmailCampaignKind.REMINDERS,
            settings=settings,
            arrival_date_label=arrival_date_label,
            include_revealed=include_revealed,
            invites_dir=invites_dir,
            candidate_giver_ids=candidate_ids,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        effective_outlook = _resolve_cli_outlook_mode(
            outlook_mode, settings, draft_only=draft_only, smtp_send=smtp_send
        )
        drafted_count, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=repo,
            output_dir=output_dir,
            settings=settings,
            effective_outlook=effective_outlook,
            outlook_app_factory=outlook_app_factory,
            smtp_send=smtp_send,
        )

    announce(
        f"Processed individualistic reminders for draw '{manifest.draw_id}': "
        f"drafted={drafted_count}, outlook_{effective_outlook.value}={outlook_count}, "
        f"smtp={smtp_count}, skipped_non_pending={batch.skipped_count}."
    )
    return SendRemindersResult(
        draw_id=manifest.draw_id,
        drafted_count=drafted_count,
        skipped_revealed_count=batch.skipped_count,
        outlook_count=outlook_count,
        smtp_count=smtp_count,
    )


async def _run_send_check_in_campaign(
    *,
    output_dir: Path,
    settings: AppSettings,
    campaign_kind: EmailCampaignKind,
    campaign_name: str,
    purpose: CheckInPurpose,
    initial: bool,
    force_early: bool = False,
    arrival_date_label: str | None = None,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> _SendCheckInCampaignResult:
    """Run one purpose-scoped organizer check-in campaign."""
    async with _managed_repository(settings, repository) as repo:
        manifest = await _require_manifest(repo)
        if purpose == CheckInPurpose.RECEIPT:
            enforce_receipt_campaign_gate(
                manifest,
                percent=settings.receipt_min_dispatched_percent,
                force=force_early,
            )
        batch = await build_campaign_batch(
            manifest=manifest,
            kind=campaign_kind,
            settings=settings,
            arrival_date_label=arrival_date_label,
            pbkdf2_iterations=pbkdf2_iterations,
        )
        effective_draft_only = draft_only or (initial and outlook_mode is None and not smtp_send)
        effective_outlook = _resolve_cli_outlook_mode(
            outlook_mode,
            settings,
            draft_only=effective_draft_only,
            smtp_send=smtp_send,
        )
        drafted_count, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=repo,
            output_dir=output_dir,
            settings=settings,
            effective_outlook=effective_outlook,
            outlook_app_factory=outlook_app_factory,
            smtp_send=smtp_send,
        )

    skipped_label = "dispatched" if purpose == CheckInPurpose.DISPATCH else "received"
    announce(
        f"Processed {campaign_name} for draw '{manifest.draw_id}': "
        f"drafted={drafted_count}, outlook_{effective_outlook.value}={outlook_count}, "
        f"smtp={smtp_count}, skipped_already_{skipped_label}={batch.skipped_count}."
    )
    return _SendCheckInCampaignResult(
        draw_id=manifest.draw_id,
        drafted_count=drafted_count,
        skipped_count=batch.skipped_count,
        outlook_count=outlook_count,
        smtp_count=smtp_count,
    )


async def run_send_dispatch_reminders(
    *,
    output_dir: Path,
    settings: AppSettings,
    campaign: DispatchCampaign = DispatchCampaign.REMINDERS,
    invites_dir: Path | None = INVITE_DIR,
    arrival_date_label: str | None = None,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SendDispatchRemindersResult:
    """Draft dispatch requests or follow-ups. Legacy invites_dir is accepted but never read."""
    del invites_dir
    result = await _run_send_check_in_campaign(
        output_dir=output_dir,
        settings=settings,
        campaign_kind=campaign.kind,
        campaign_name=campaign.value,
        purpose=CheckInPurpose.DISPATCH,
        initial=campaign == DispatchCampaign.REQUEST,
        arrival_date_label=arrival_date_label,
        outlook_mode=outlook_mode,
        draft_only=draft_only,
        smtp_send=smtp_send,
        repository=repository,
        outlook_app_factory=outlook_app_factory,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    return SendDispatchRemindersResult(
        draw_id=result.draw_id,
        drafted_count=result.drafted_count,
        skipped_dispatched_count=result.skipped_count,
        outlook_count=result.outlook_count,
        smtp_count=result.smtp_count,
    )


async def run_send_receipt_reminders(
    *,
    output_dir: Path,
    settings: AppSettings,
    campaign: ReceiptCampaign = ReceiptCampaign.REMINDERS,
    arrival_date_label: str | None = None,
    force: bool = False,
    outlook_mode: OutlookMode | None = None,
    draft_only: bool = False,
    smtp_send: bool = False,
    repository: ManifestRepository | None = None,
    outlook_app_factory: OutlookAppFactory | None = None,
    pbkdf2_iterations: int = PBKDF2_ITERATIONS,
) -> SendReceiptRemindersResult:
    """Draft receipt requests or follow-ups after the shared percentage gate."""
    result = await _run_send_check_in_campaign(
        output_dir=output_dir,
        settings=settings,
        campaign_kind=campaign.kind,
        campaign_name=campaign.value,
        purpose=CheckInPurpose.RECEIPT,
        initial=campaign == ReceiptCampaign.REQUEST,
        force_early=force,
        arrival_date_label=arrival_date_label,
        outlook_mode=outlook_mode,
        draft_only=draft_only,
        smtp_send=smtp_send,
        repository=repository,
        outlook_app_factory=outlook_app_factory,
        pbkdf2_iterations=pbkdf2_iterations,
    )
    return SendReceiptRemindersResult(
        draw_id=result.draw_id,
        drafted_count=result.drafted_count,
        skipped_received_count=result.skipped_count,
        outlook_count=result.outlook_count,
        smtp_count=result.smtp_count,
    )


async def _run_email_requests(
    settings: AppSettings,
    *,
    watch: bool,
    retry_failed: bool,
    worker_plugin: EmailWorkerPlugin,
) -> int:
    """Process recovery and campaign intent rows through one active local transport."""
    ensure_mail_allowed(settings)
    plugin_settings = (
        settings.model_copy(update={"outlook_mode": OutlookMode.SEND})
        if worker_plugin == EmailWorkerPlugin.OUTLOOK
        else settings
    )
    email = build_email_plugin(EmailPluginName(worker_plugin.value), plugin_settings)
    async with _managed_database(settings) as database:
        if await database.environment_settings.read_environment_settings() is None:
            await database.environment_settings.write_environment_settings(
                EnvironmentSettings.from_app_settings(settings)
            )
        worker = EmailQueueWorker(settings, database=database, email=email)
        try:
            await database.environment_settings.check_in(worker_plugin)
            while True:
                await database.environment_settings.check_in(worker_plugin)
                try:
                    counts = await worker.process(retry_failed=retry_failed)
                except (ManifestStorageError, QueueUnavailableError):
                    announce(
                        "Cannot process email requests. Check the active draw and queue storage."
                    )
                    if not watch:
                        return 1
                else:
                    announce(
                        f"This pass: sent={counts.sent}, failed={counts.failed}, "
                        f"skipped={counts.skipped}. Queue: pending={counts.pending}, "
                        f"awaiting_retry={counts.awaiting_retry}."
                    )
                    if counts.pending > 0:
                        continue
                    if not watch:
                        return int(bool(counts.failed))
                await refresh_runtime_settings(settings, database)
                report(f"Watching queue (poll every {settings.email_worker_poll_seconds}s)")
                await asyncio.sleep(settings.email_worker_poll_seconds)
        finally:
            await database.environment_settings.check_out()


async def _retry_campaign(
    settings: AppSettings,
    kind: EmailCampaignKind,
    output: Path,
    *,
    smtp_send: bool,
) -> int:
    """Resend only the messages that failed in an earlier campaign; return the exit code."""
    ensure_mail_allowed(settings)
    async with _managed_repository(settings, None) as repo:
        manifest = await repo.refresh_if_clean()
        if manifest is None:
            announce("No active draw.")
            return 1
        batch = await build_retry_batch(manifest, kind, settings)
        if batch is None:
            announce("No recorded failures for this campaign.")
            return 0
        _, outlook_count, smtp_count = await _deliver_cli_batch(
            batch,
            draw_id=manifest.draw_id,
            repository=repo,
            output_dir=output,
            settings=settings,
            effective_outlook=OutlookMode.NONE if smtp_send else OutlookMode.SEND,
            outlook_app_factory=None,
            smtp_send=smtp_send,
        )
        sent = outlook_count + smtp_count
        announce(f"Retried {kind}: sent={sent}.")
        return 0


async def _run_pairings(args: argparse.Namespace, settings: AppSettings) -> int:
    """List pairings, or preview and confirm a three-way swap; return the exit code."""
    if args.reroll is None and (
        args.recipients or args.again is not None or args.confirm is not None
    ):
        announce("Choose one giver with --reroll GIVER_ID.")
        return 1
    if args.confirm is not None and not args.exclusive:
        announce("Stop the portal and other writers, then confirm with --exclusive.")
        return 1
    if args.exclusive and args.confirm is None:
        announce("Use --exclusive only with --confirm PREVIEW_CODE.")
        return 1
    try:
        async with _managed_database(settings) as database:
            repo = database.manifests
            manifest = await repo.refresh_if_clean()
            if manifest is None:
                raise SwapError("No active draw.")
            if args.reroll is None:
                rows = await pairing_rows(manifest, settings, pbkdf2_iterations=PBKDF2_ITERATIONS)
                announce("Secret Santa -> Recipient")
                for row in rows:
                    print(
                        f"{row.giver_id}  {row.giver} -> {row.recipient}  "
                        f"[{'eligible' if row.eligible else 'locked'}]"
                    )
                return 0
            plan = await plan_reroll(
                manifest,
                args.reroll,
                settings,
                recipients=tuple(args.recipients) if args.recipients is not None else None,
                confirmation=args.confirm,
                previous=args.again,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
            )
            if args.confirm is None:
                announce("Preview only: current recipient -> new recipient")
                for row, recipient in plan.changes:
                    print(f"{row.giver_id}  {row.giver}: {row.recipient} -> {recipient}")
                if plan.confirmation == args.again:
                    print("Only one rotation is possible for this selection.")
                print("Keep the same giver and shortlist. Choose one action:")
                print(f"  New preview: --again {plan.confirmation}")
                print(
                    f"  Stop other writers, then apply: --confirm {plan.confirmation} --exclusive"
                )
                return 0
            if await database.recovery_queue.has_active_campaign(
                manifest, EmailCampaignKind.UNREVEALED_FALLBACK
            ):
                announce("A direct reveal campaign is still pending or sending.")
                return 1
            await confirm_swap(
                repo, manifest, plan, args.confirm, settings, pbkdf2_iterations=PBKDF2_ITERATIONS
            )
            announce("Three assignments updated. PINs unchanged. No email sent.")
            return 0
    except SwapError as exc:
        announce(str(exc))
    except ManifestOverwriteError:
        announce("Draw or selection changed. Preview again.")
    except (
        ManifestStorageError,
        QueueUnavailableError,
        CryptoDecryptionError,
        ZeroKnowledgeProofError,
    ):
        announce("Could not verify or save the draw. Check assignments before retrying.")
    return 1


async def run_set_check_in(
    *,
    settings: AppSettings,
    repository: ManifestRepository | None = None,
    giver_id: str,
    purpose: CheckInPurpose,
    status: AdminCheckInState,
) -> EncryptedEntry:
    """Persist one organizer-confirmed tri-state check-in status.

    Raise ``ManifestStorageError`` for unavailable or stale storage, and ``KeyError`` for an
    unknown participant. A submitted receipt thank-you is protected by the repository.
    """
    async with _managed_repository(settings, repository) as repo:
        manifest = await repo.refresh_if_clean()
        if manifest is None:
            raise ManifestStorageError("No active draw is available.", retryable=False)
        return await repo.record_check_in_status(
            giver_id,
            answer=status.answer,
            updated_at_iso=datetime.now(UTC).isoformat(),
            purpose=purpose,
            expected_draw_id=manifest.draw_id,
        )


def _build_parser() -> argparse.ArgumentParser:
    """Build the organizer command-line parser with all sub-commands."""
    parser = argparse.ArgumentParser(
        description="Zero-Knowledge Secret Santa Organizer CLI (local .eml drafting by default)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser(
        OrganizerCommand.INIT_DRAW, help="Generate single-loop draw and draft invite .emls"
    )
    init_cmd.add_argument("--excel", type=Path, required=True, help="Path to team .xlsx file")
    init_cmd.add_argument("--sheet", type=str, default=None, help="Optional worksheet name")
    init_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=INVITE_DIR,
        help="Directory for generated .eml drafts",
    )
    init_cmd.add_argument(
        "--force-reinitialize",
        action="store_true",
        help="Explicitly replace an existing active DrawManifest",
    )
    init_outlook = init_cmd.add_mutually_exclusive_group()
    init_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate ready-to-send items inside Desktop Outlook Drafts folder",
    )
    init_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send all invite emails via signed-in Desktop Outlook (MFA friendly)",
    )
    init_outlook.add_argument(
        "--smtp-send",
        action="store_true",
        help="Send invite emails over direct TLS SMTP",
    )
    init_outlook.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking an email transport",
    )

    reminder_cmd = sub.add_parser(
        OrganizerCommand.SEND_REMINDERS,
        help="Draft/send individualistic reminder emails (re-includes PIN & keeps PENDING status)",
    )
    reminder_cmd.add_argument(
        "--unrevealed-file",
        type=Path,
        default=None,
        help="Optional downloaded unrevealed .xlsx file (if omitted, reads the active database)",
    )
    reminder_cmd.add_argument(
        "--invites-dir",
        type=Path,
        default=INVITE_DIR,
        help="Directory containing initial invite .emls to re-attach each user's Private PIN",
    )
    reminder_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=REMINDER_DIR,
        help="Directory for generated reminder .eml drafts",
    )
    reminder_cmd.add_argument(
        "--arrival-date",
        type=str,
        default=None,
        help="Optional arrival date (YYYY-MM-DD); defaults to the draw's reveal date",
    )
    reminder_cmd.add_argument(
        "--include-revealed",
        action="store_true",
        help="Also send a personalized ordering reminder to participants who already revealed",
    )
    rem_outlook = reminder_cmd.add_mutually_exclusive_group()
    rem_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate reminder items inside Desktop Outlook Drafts folder",
    )
    rem_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send reminder emails via signed-in Desktop Outlook",
    )
    rem_outlook.add_argument(
        "--smtp-send",
        action="store_true",
        help="Send reminder emails over direct TLS SMTP",
    )
    rem_outlook.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking an email transport",
    )

    for campaign in (*DispatchCampaign, *ReceiptCampaign):
        is_receipt = isinstance(campaign, ReceiptCampaign)
        initial = campaign in {DispatchCampaign.REQUEST, ReceiptCampaign.REQUEST}
        status = "receipt" if is_receipt else "dispatch"
        audience = "everyone" if initial else f"participants without a confirmed {status}"
        folder = f"{DRAFT_STEMS[campaign.kind]}s"
        check_in = sub.add_parser(campaign.value, help=f"Prepare {status} emails for {audience}")
        if not initial:
            check_in.add_argument("--invites-dir", type=Path, help=argparse.SUPPRESS)
        check_in.add_argument("--output-dir", type=Path, default=DRAFTS_DIR / folder)
        check_in.add_argument("--arrival-date")
        if is_receipt:
            check_in.add_argument("--force", action="store_true")
        delivery = check_in.add_mutually_exclusive_group()
        delivery.add_argument("--outlook-drafts", action="store_true")
        delivery.add_argument("--outlook-send", action="store_true")
        delivery.add_argument("--smtp-send", action="store_true")
        delivery.add_argument("--draft-only", action="store_true")

    fallback_cmd = sub.add_parser(
        OrganizerCommand.SEND_UNREVEALED,
        help="Draft/send direct reveal emails ONLY for unrevealed participants from exported .xlsx",
    )
    fallback_cmd.add_argument(
        "--unrevealed-file",
        type=Path,
        required=True,
        help="Path to downloaded unrevealed .xlsx file",
    )
    fallback_cmd.add_argument(
        "--output-dir",
        type=Path,
        default=UNREVEALED_DIR,
        help="Directory for generated direct-reveal .eml drafts",
    )
    fb_outlook = fallback_cmd.add_mutually_exclusive_group()
    fb_outlook.add_argument(
        "--outlook-drafts",
        action="store_true",
        help="Also populate direct-reveal items inside Desktop Outlook Drafts folder",
    )
    fb_outlook.add_argument(
        "--outlook-send",
        action="store_true",
        help="Automatically send direct-reveal emails via signed-in Desktop Outlook",
    )
    fb_outlook.add_argument(
        "--smtp-send",
        action="store_true",
        help="Send direct-reveal emails over direct TLS SMTP",
    )
    fb_outlook.add_argument(
        "--draft-only",
        action="store_true",
        help="Write .eml files only without invoking an email transport",
    )

    send_campaign = sub.add_parser(
        OrganizerCommand.SEND_CAMPAIGN,
        help="Draft or send a Reveal Day announcement or grouped closing thank-you",
    )
    send_campaign.add_argument(
        "--kind",
        choices=(EmailCampaignKind.REVEAL_DAY, EmailCampaignKind.EVENT_THANK_YOU),
        required=True,
    )
    send_campaign.add_argument("--output-dir", type=Path, default=DRAFTS_DIR / "campaigns")
    send_campaign_delivery = send_campaign.add_mutually_exclusive_group()
    send_campaign_delivery.add_argument("--outlook-drafts", action="store_true")
    send_campaign_delivery.add_argument("--outlook-send", action="store_true")
    send_campaign_delivery.add_argument("--smtp-send", action="store_true")
    send_campaign_delivery.add_argument("--draft-only", action="store_true")

    retry = sub.add_parser(OrganizerCommand.RETRY_CAMPAIGN, help="Retry only failed recipients")
    retry.add_argument("--kind", choices=list(EmailCampaignKind), required=True)
    retry_delivery = retry.add_mutually_exclusive_group()
    retry_delivery.add_argument("--outlook-send", action="store_true")
    retry_delivery.add_argument("--smtp-send", action="store_true")
    retry.add_argument("--output-dir", type=Path, default=DRAFTS_DIR / "retries")

    for command, help_text in (
        (OrganizerCommand.PROCESS_EMAIL_REQUESTS, "Send one batch of queued participant emails"),
        (OrganizerCommand.WATCH_EMAIL_REQUESTS, "Poll for queued participant emails until stopped"),
    ):
        requests = sub.add_parser(command, help=help_text)
        worker_delivery = requests.add_mutually_exclusive_group(required=True)
        worker_delivery.add_argument("--outlook-send", action="store_true")
        worker_delivery.add_argument("--smtp-send", action="store_true")
        if command == OrganizerCommand.PROCESS_EMAIL_REQUESTS:
            requests.add_argument(
                "--retry-failed", action="store_true", help="Include failed and abandoned sends"
            )

    check_in = sub.add_parser(
        OrganizerCommand.SET_CHECK_IN,
        help="Manually set one participant dispatch or receipt check-in status",
    )
    check_in.add_argument("--giver-id", required=True)
    check_in.add_argument("--purpose", choices=list(CheckInPurpose), required=True)
    check_in.add_argument("--status", choices=list(AdminCheckInState), required=True)

    pairings = sub.add_parser(OrganizerCommand.PAIRINGS, help="Review private organizer pairings")
    pairings.add_argument(
        "--reroll", metavar="GIVER_ID", help="Preview a new recipient for one giver"
    )
    pairings.add_argument(
        "--recipients",
        nargs="+",
        metavar="RECIPIENT_ID",
        help="Restrict the new recipient to these participant IDs",
    )
    action = pairings.add_mutually_exclusive_group()
    action.add_argument("--again", metavar="PREVIEW", help="Try a different valid rotation")
    action.add_argument("--confirm", metavar="PREVIEW", help="Apply the reviewed preview")
    pairings.add_argument(
        "--exclusive", action="store_true", help="Confirm other writers are stopped"
    )

    mfa_cmd = sub.add_parser(
        OrganizerCommand.SETUP_MFA, help="Generate a fresh TOTP MFA secret and URI"
    )
    mfa_cmd.add_argument("--account", type=str, default="organizer", help="TOTP account label")

    sub.add_parser(
        OrganizerCommand.CHECK_ENV,
        help="List which settings are set; secrets and URLs show only present or absent",
    )

    settings_cmd = sub.add_parser(
        OrganizerCommand.SETTINGS, help="Show or change database-backed runtime settings"
    )
    settings_cmd.add_argument("--env", choices=list(AppEnv), default=None)
    settings_action = settings_cmd.add_subparsers(dest="settings_action", required=True)
    show_cmd = settings_action.add_parser(
        "show", help="Show each setting and whether it is the default"
    )
    show_cmd.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    set_cmd = settings_action.add_parser("set", help="Validate and save one setting")
    set_cmd.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    set_cmd.add_argument("name", choices=list(EnvironmentSettingName))
    set_cmd.add_argument("value")
    del_cmd = settings_action.add_parser("del", help="Restore one setting to its built-in default")
    del_cmd.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    del_cmd.add_argument("name", choices=list(EnvironmentSettingName))

    users_cmd = sub.add_parser(
        OrganizerCommand.USERS, help="Manage organizer portal accounts and roles"
    )
    users_cmd.add_argument("--env", choices=list(AppEnv), default=None)
    users_action = users_cmd.add_subparsers(dest="users_action", required=True)
    users_list = users_action.add_parser("list")
    users_list.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    users_create = users_action.add_parser("create")
    users_create.add_argument("username")
    users_create.add_argument("--role", choices=list(OrganizerRole), required=True)
    users_create.add_argument("--pin", default=None)
    users_create.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    users_set_role = users_action.add_parser("set-role")
    users_set_role.add_argument("username")
    users_set_role.add_argument("--role", choices=list(OrganizerRole), required=True)
    users_set_role.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    users_reset_pin = users_action.add_parser("reset-pin")
    users_reset_pin.add_argument("username")
    users_reset_pin.add_argument("--pin", default=None)
    users_reset_pin.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)
    for user_action_name in ("rotate-mfa", "enable", "disable", "delete"):
        action_parser = users_action.add_parser(user_action_name)
        action_parser.add_argument("username")
        action_parser.add_argument("--env", choices=list(AppEnv), default=argparse.SUPPRESS)

    tpl_cmd = sub.add_parser(
        OrganizerCommand.GENERATE_TEMPLATE, help="Generate a blank sample .xlsx workbook"
    )
    tpl_cmd.add_argument(
        "--out",
        type=Path,
        default=PARTICIPANT_TEMPLATE_PATH,
        help="Output path for sample template",
    )

    return parser


def _display_runtime_value(value: object) -> str:
    """Render a safe runtime setting for CLI output."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "not set" if value is None else str(value)


async def _run_settings_command(args: argparse.Namespace, settings: AppSettings) -> int:
    """Run CLI settings show/set/delete through the shared typed CAS service."""
    if settings.is_live and args.env != AppEnv.LIVE:
        announce("LIVE settings changes require --env live.")
        return 1
    if args.env is not None and args.env != settings.app_env:
        announce("--env must match APP_ENV.")
        return 1
    async with _managed_database(settings) as database:
        snapshot = await load_runtime_environment_settings(settings, database)
        action = args.settings_action
        if action == "show":
            for setting_name in EnvironmentSettingName:
                value = snapshot.value(setting_name)
                marker = "default" if snapshot.is_default(setting_name) else "stored"
                print(f"{setting_name.value}=\t{_display_runtime_value(value)}\t{marker}")
            return 0

        setting_name = EnvironmentSettingName(args.name)
        old_value = snapshot.value(setting_name)
        updated = await save_runtime_environment_settings(
            settings,
            database,
            changes={setting_name: args.value} if action == "set" else {},
            reset_names=(setting_name,) if action == "del" else (),
            expected_updated_at=snapshot.version,
            confirmed_environment=args.env,
        )
        logger.info(
            "Runtime setting changed: name=%s old=%s new=%s at=%s",
            setting_name.value,
            _display_runtime_value(old_value),
            _display_runtime_value(runtime_setting_value(updated, setting_name)),
            updated.updated_at.isoformat(),
        )
        print(
            f"{setting_name.value}=\t"
            f"{_display_runtime_value(runtime_setting_value(updated, setting_name))}"
        )
        return 0


def _print_onboarding_bundle(bundle: OrganizerOnboardingBundle) -> None:
    """Print one organizer identity and any one-time onboarding credentials."""
    print(f"User: {bundle.user.username} ({bundle.user.role.value}) [{bundle.user.user_id}]")
    if bundle.plaintext_pin is not None:
        print(f"PIN: {bundle.plaintext_pin}")
    if bundle.mfa_secret is not None:
        print(f"Generated Base32 Secret: {bundle.mfa_secret}")
    if bundle.provisioning_uri is not None:
        print(f"Provisioning URI: {bundle.provisioning_uri}")


async def _resolve_organizer_user_target(
    username: str,
    settings: AppSettings,
    database: DatabasePlugin,
) -> tuple[str, datetime]:
    """Return a CAS target, rejecting invalid or unknown organizer usernames.

    The username normalizer raises ValueError; an absent database user raises not-found.
    """
    normalized = normalize_organizer_username(username)
    if normalized == settings.admin_username:
        return BOOTSTRAP_ORGANIZER_USER_ID, datetime.now(UTC)
    target = await database.organizer_users.get_by_username(normalized)
    if target is None:
        raise OrganizerUserNotFoundError(f"Organizer user '{normalized}' was not found.")
    return target.user_id, target.updated_at


async def _run_users_command(args: argparse.Namespace, settings: AppSettings) -> int:
    """Return 0 after a user action, 1 for environment rejection, or propagate service errors."""
    if args.env is not None and args.env != settings.app_env:
        announce("--env must match APP_ENV.")
        return 1
    action: str = args.users_action
    if action != "list" and settings.is_live and args.env != AppEnv.LIVE:
        announce("LIVE user changes require --env live.")
        return 1

    async with _managed_database(settings) as database:
        if action == "list":
            summaries = await list_organizer_users(settings, database)
            for summary in summaries:
                print(
                    "\t".join(
                        (
                            summary.user_id,
                            summary.username,
                            summary.role.value,
                            "enabled" if summary.enabled else "disabled",
                            "mfa" if summary.mfa_required else "pin-only",
                            "bootstrap" if summary.is_bootstrap else "database",
                        )
                    )
                )
            return 0

        if action == "create":
            bundle = await create_organizer_user(
                settings,
                database,
                username=args.username,
                role=OrganizerRole(args.role),
                pin=args.pin,
                confirmed_environment=args.env,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
            )
            _print_onboarding_bundle(bundle)
            return 0

        user_id, expected_updated_at = await _resolve_organizer_user_target(
            args.username, settings, database
        )
        if action == "set-role":
            bundle = await change_organizer_user_role(
                settings,
                database,
                user_id=user_id,
                new_role=OrganizerRole(args.role),
                expected_updated_at=expected_updated_at,
                confirmed_environment=args.env,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
            )
            _print_onboarding_bundle(bundle)
        elif action == "reset-pin":
            bundle = await reset_organizer_user_pin(
                settings,
                database,
                user_id=user_id,
                new_pin=args.pin,
                expected_updated_at=expected_updated_at,
                confirmed_environment=args.env,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
            )
            _print_onboarding_bundle(bundle)
        elif action == "rotate-mfa":
            bundle = await rotate_organizer_user_mfa(
                settings,
                database,
                user_id=user_id,
                expected_updated_at=expected_updated_at,
                confirmed_environment=args.env,
                pbkdf2_iterations=PBKDF2_ITERATIONS,
            )
            _print_onboarding_bundle(bundle)
        elif action == "enable" or action == "disable":
            await set_organizer_user_enabled(
                settings,
                database,
                user_id=user_id,
                enabled=action == "enable",
                expected_updated_at=expected_updated_at,
                confirmed_environment=args.env,
            )
        elif action == "delete":
            await delete_organizer_user(
                settings,
                database,
                user_id=user_id,
                expected_updated_at=expected_updated_at,
                confirmed_environment=args.env,
            )
        else:
            raise ValueError(f"Unknown organizer user action: {action}.")
        return 0


async def _load_settings_report() -> SettingsReport:
    """Build a report from bootstrap settings plus the configured database row."""
    static = settings_report()
    if static.problems:
        return static
    settings = get_settings()
    async with _managed_database(settings) as database:
        await refresh_runtime_settings(settings, database)
        stored = await database.environment_settings.read_environment_settings()
        return settings_report(
            effective_settings=settings,
            database_loaded=stored is not None,
        )


def _print_settings_report() -> int:
    """Print bootstrap and database settings, returning 1 for any unsafe failure."""
    try:
        found = asyncio.run(_load_settings_report())
    except (DatabaseConfigurationError, ManifestStorageError):
        found = settings_report()
        found.problems.append("DATABASE SETTINGS: unavailable; check the configured database.")
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Redirected Windows output may lack symbols such as the rupee sign in BUDGET_LABEL.
        sys.stdout.reconfigure(errors="replace")
    print(format_report(found))
    return 1 if found.problems else 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for organizer CLI operations."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == OrganizerCommand.SETUP_MFA:
        secret = pyotp.random_base32()
        uri = pyotp.totp.TOTP(secret).provisioning_uri(
            name=args.account,
            issuer_name=TOTP_ISSUER_NAME,
        )
        print(f"Generated Base32 Secret: {secret}")
        print(f"Provisioning URI: {uri}")
        return 0

    if args.command == OrganizerCommand.GENERATE_TEMPLATE:
        out_path: Path = args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(generate_sample_template_bytes())
        print(f"Wrote sample Excel template to '{out_path}'.")
        return 0

    if args.command == OrganizerCommand.CHECK_ENV:
        return _print_settings_report()

    if args.command == OrganizerCommand.SETTINGS:
        try:
            return asyncio.run(_run_settings_command(args, get_settings()))
        except (DatabaseConfigurationError, ManifestStorageError, ValidationError) as exc:
            announce(str(exc))
            return 1

    if args.command == OrganizerCommand.USERS:
        try:
            return asyncio.run(_run_users_command(args, get_settings()))
        except (
            OrganizerUserValidationError,
            OrganizerSelfLockoutError,
            OrganizerUserExistsError,
            OrganizerUserNotFoundError,
            OrganizerUserConflictError,
            ValueError,
        ) as exc:
            announce(str(exc))
            return 1
        except (DatabaseConfigurationError, ManifestStorageError) as exc:
            announce(str(exc))
            return 1

    with cli_progress():
        report("Loading settings and draw")
        try:
            return _run_command(args, get_settings())
        except (
            DatabaseConfigurationError,
            EmailConfigurationError,
            EmailTransportError,
            UnsafeTestSeedError,
            SeedBlocksMailError,
            ReceiptCampaignGateError,
        ) as exc:
            announce(str(exc))
            return 1
        except PartialDeliveryError as partial:
            announce(f"{partial} Check sent mail before using {OrganizerCommand.RETRY_CAMPAIGN}.")
            return 1


def _run_command(args: argparse.Namespace, settings: AppSettings) -> int:
    """Run the chosen sub-command and return its process exit code."""
    if args.command == OrganizerCommand.SET_CHECK_IN:
        try:
            asyncio.run(
                run_set_check_in(
                    settings=settings,
                    giver_id=args.giver_id,
                    purpose=CheckInPurpose(args.purpose),
                    status=AdminCheckInState(args.status),
                )
            )
        except KeyError:
            announce(f"Participant Giver ID '{args.giver_id}' was not found.")
            return 1
        except ManifestStorageError:
            announce("Could not update participant check-in status. Check storage and retry.")
            return 1
        announce(f"Updated {args.purpose} status for '{args.giver_id}' to {args.status}.")
        return 0
    if args.command == OrganizerCommand.PAIRINGS:
        return asyncio.run(_run_pairings(args, settings))
    if args.command == OrganizerCommand.RETRY_CAMPAIGN:
        if (
            not args.outlook_send
            and not args.smtp_send
            and settings.outlook_mode != OutlookMode.SEND
        ):
            announce("Choose --outlook-send or --smtp-send for retry-campaign.")
            return 1
        return asyncio.run(
            _retry_campaign(
                settings,
                EmailCampaignKind(args.kind),
                args.output_dir,
                smtp_send=bool(args.smtp_send),
            )
        )
    if args.command in (
        OrganizerCommand.PROCESS_EMAIL_REQUESTS,
        OrganizerCommand.WATCH_EMAIL_REQUESTS,
    ):
        selected_protocol = EmailWorkerPlugin.SMTP if args.smtp_send else EmailWorkerPlugin.OUTLOOK
        try:
            return asyncio.run(
                _run_email_requests(
                    settings,
                    watch=args.command == OrganizerCommand.WATCH_EMAIL_REQUESTS,
                    retry_failed=getattr(args, "retry_failed", False),
                    worker_plugin=selected_protocol,
                )
            )
        except KeyboardInterrupt:
            return 130

    cli_outlook_mode: OutlookMode | None = None
    if getattr(args, "outlook_drafts", False):
        cli_outlook_mode = OutlookMode.DRAFTS
    elif getattr(args, "outlook_send", False):
        cli_outlook_mode = OutlookMode.SEND

    if args.command == OrganizerCommand.INIT_DRAW:
        asyncio.run(
            run_init_draw(
                excel_path=args.excel,
                output_dir=args.output_dir,
                settings=settings,
                sheet_name=args.sheet,
                force_reinitialize=bool(args.force_reinitialize),
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    if args.command == OrganizerCommand.SEND_CAMPAIGN:
        asyncio.run(
            run_send_campaign(
                output_dir=args.output_dir,
                kind=EmailCampaignKind(args.kind),
                settings=settings,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    if args.command == OrganizerCommand.SEND_REMINDERS:
        asyncio.run(
            run_send_reminders(
                output_dir=args.output_dir,
                settings=settings,
                unrevealed_excel_path=args.unrevealed_file,
                invites_dir=args.invites_dir,
                include_revealed=bool(args.include_revealed),
                arrival_date_label=args.arrival_date,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    if args.command in DispatchCampaign:
        asyncio.run(
            run_send_dispatch_reminders(
                output_dir=args.output_dir,
                settings=settings,
                campaign=DispatchCampaign(args.command),
                arrival_date_label=args.arrival_date,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    if args.command in ReceiptCampaign:
        asyncio.run(
            run_send_receipt_reminders(
                output_dir=args.output_dir,
                settings=settings,
                campaign=ReceiptCampaign(args.command),
                arrival_date_label=args.arrival_date,
                force=bool(args.force),
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    if args.command == OrganizerCommand.SEND_UNREVEALED:
        asyncio.run(
            run_send_unrevealed(
                unrevealed_excel_path=args.unrevealed_file,
                output_dir=args.output_dir,
                settings=settings,
                outlook_mode=cli_outlook_mode,
                draft_only=bool(args.draft_only),
                smtp_send=bool(args.smtp_send),
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
